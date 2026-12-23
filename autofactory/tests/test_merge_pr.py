"""Tests for the deterministic PR-merge executor (pipeline/merge.py).

A real local git remote stands in for GitHub; ``gh`` is a stub whose ``pr view``
reports the fixture branch tip, so a push is visible to the next view. The
6 multi-step scenarios the operator's Merge button must survive, plus the check
rollup classifier that decides green/red/pending.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory.config import GitHubConfig
from autofactory.db import FactoryDB, _process_signature, _signature_is_live
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.pipeline.merge import (
    _FAST_VIEW_FIELDS,
    _GH_VIEW_FIELDS,
    _MergeLockHeartbeat,
    _rollup_verdict,
    _run_local_gate,
    GATE_VERSION,
    MERGE_ROUND_BACKOFF_S,
    repair_effectiveness,
    retire_armed_item,
    run_merge_stage,
)
from tests.test_workspace import _git, _init_bare_and_source


# Base-branch rules as the rules API reports them: the ruleset requires the
# gate check, and the queue variant additionally requires the merge queue.
_AUTO_RULES = [
    {
        "type": "required_status_checks",
        "parameters": {
            "required_status_checks": [{"context": "gate"}],
        },
    },
]
_QUEUE_RULES = _AUTO_RULES + [{"type": "merge_queue", "parameters": {}}]


# `gh pr view --json` schema of gh 2.106.1 (the installed binary, captured
# 2026-12-08). The real binary rejects any other field with
# `Unknown JSON field: "<name>"`; a stub that accepts everything let a bogus
# field block every merge for 11 hours.
_GH_VIEW_SCHEMA = frozenset(
    """
    additions assignees author autoMergeRequest baseRefName baseRefOid body
    changedFiles closed closedAt closingIssuesReferences comments commits
    createdAt deletions files fullDatabaseId headRefName headRefOid
    headRepository headRepositoryOwner id isCrossRepository isDraft labels
    latestReviews maintainerCanModify mergeCommit mergeStateStatus mergeable
    mergedAt mergedBy milestone number potentialMergeCommit projectCards
    projectItems reactionGroups reviewDecision reviewRequests reviews state
    statusCheckRollup title updatedAt url
    """.split()
)


def _write_schema_gh(
    path: Path,
    payload: dict,
    *,
    bare: Path | None = None,
    branch: str = "",
    marker: Path | None = None,
) -> Path:
    """gh stub that validates ``--json`` field names exactly like the real binary."""
    head_line = ""
    if bare is not None and branch:
        head_line = (
            "    head = subprocess.run(['git', '--git-dir', %r, 'rev-parse', "
            "'refs/heads/' + %r], capture_output=True, text=True)\n"
            "    if head.returncode == 0:\n"
            "        payload['headRefOid'] = head.stdout.strip()\n" % (str(bare), branch)
        )
    marker_line = (
        "    open(%r, 'w').write('merged')\n" % str(marker) if marker is not None else ""
    )
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        f"allowed = {sorted(_GH_VIEW_SCHEMA)!r}\n"
        f"payload = {payload!r}\n"
        "args = sys.argv[1:]\n"
        'if args[:2] == ["pr", "view"]:\n'
        '    asked = args[args.index("--json") + 1].split(",") if "--json" in args else []\n'
        "    for name in asked:\n"
        "        if name not in allowed:\n"
        '            print(\'Unknown JSON field: "%s"\' % name, file=sys.stderr)\n'
        "            sys.exit(1)\n"
        f"{head_line}"
        "    print(json.dumps(payload))\n"
        "    sys.exit(0)\n"
        'if args[:2] == ["pr", "merge"]:\n'
        f"{marker_line}"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _queue_repo(
    *,
    in_queue: bool = False,
    entry_state: str = "AWAITING_CHECKS",
    position: int | None = 1,
    group_head: str = "",
    pr_id: str = "PR_node_1",
    auto_merge: bool = False,
    configuration: dict | None = None,
    entries: list | None = None,
    head: str = "",
) -> dict:
    entry = (
        {
            "state": entry_state,
            "position": position,
            "enqueuedAt": "2026-12-19T00:00:00Z",
            "estimatedTimeToMerge": 60,
            "solo": False,
            "headCommit": {"oid": group_head},
            "baseCommit": {"oid": ""},
        }
        if in_queue
        else None
    )
    return {
        "pullRequest": {
            "id": pr_id,
            "isInMergeQueue": bool(in_queue),
            "headRefOid": head,
            "autoMergeRequest": {"enabledAt": "x"} if auto_merge else None,
            "mergeQueueEntry": entry,
        },
        "mergeQueue": {
            "configuration": configuration or {},
            "entries": {
                "nodes": [
                    {
                        **entry_row,
                        "pullRequest": {"number": entry_row.get("pr_number")},
                    }
                    for entry_row in (entries or [])
                ]
            },
        },
        "pullRequests": {"nodes": []},
    }


def _write_fake_gh(
    path: Path,
    payload: dict,
    *,
    bare: Path | None = None,
    branch: str = "",
    marker: Path | None = None,
    merge_rc: int = 0,
    later: dict | None = None,
    later_from: int = 0,
    rules: list | None = None,
    refuse_auto: bool = False,
    trace: Path | None = None,
    queue_repo: dict | None = None,
    check_runs: list | None = None,
    timeline: list | None = None,
    workflow_runs: list | None = None,
) -> Path:
    """Python gh stub: `pr view` prints ``payload``; `pr merge` records its argv.

    ``rules`` answers the branch rules endpoint; ``queue_repo`` answers GraphQL
    (``pullRequest``/``mergeQueue``); check-runs/timeline/actions-runs answer
    their REST probes. Absent rules fail the rules probe so nothing arms.
    """
    head_line = ""
    if bare is not None and branch:
        head_line = (
            "    head = subprocess.run(['git', '--git-dir', %r, 'rev-parse', "
            "'refs/heads/' + %r], capture_output=True, text=True)\n"
            "    if head.returncode == 0:\n"
            "        payload['headRefOid'] = head.stdout.strip()\n" % (str(bare), branch)
        )
    marker_line = (
        "    open(%r, 'w').write(' '.join(args))\n" % str(marker) if marker is not None else ""
    )
    trace_line = (
        "open(%r, 'a').write(' '.join(args) + '\\n')\n" % str(trace)
        if trace is not None else ""
    )
    refuse_line = (
        "    if '--auto' in args:\n"
        "        print('auto-merge is not enabled for this repository', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        if refuse_auto else ""
    )
    queue_repo = queue_repo or _queue_repo()
    rules_line = (
        f"rules = {rules!r}\n"
        f"queue_repo = {queue_repo!r}\n"
        f"check_runs = {check_runs or []!r}\n"
        f"timeline = {timeline or []!r}\n"
        f"workflow_runs = {workflow_runs or []!r}\n"
        "if args[:2] == ['api', 'graphql']:\n"
        "    print(json.dumps({'data': {'repository': queue_repo}}))\n"
        "    sys.exit(0)\n"
        "if args[:1] == ['api']:\n"
        "    target = args[1] if len(args) > 1 else ''\n"
        "    if 'actions/runs' in target:\n"
        "        print(json.dumps({'workflow_runs': workflow_runs}))\n"
        "        sys.exit(0)\n"
        "    if 'check-runs' in target:\n"
        "        print(json.dumps({'check_runs': check_runs}))\n"
        "        sys.exit(0)\n"
        "    if 'timeline' in target:\n"
        "        print(json.dumps(timeline))\n"
        "        sys.exit(0)\n"
        "    if rules is not None and 'rules' in target:\n"
        "        print(json.dumps(rules))\n"
        "        sys.exit(0)\n"
        "    sys.exit(1)\n"
    )
    counter = path.with_name(path.name + ".views")
    later_line = (
        "    if seen >= %d:\n        payload.update(%r)\n" % (later_from, later)
        if later is not None else ""
    )
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        f"payload = {payload!r}\n"
        f"counter = {str(counter)!r}\n"
        "args = sys.argv[1:]\n"
        f"{trace_line}"
        'if args[:2] == ["pr", "view"]:\n'
        "    try:\n        seen = int(open(counter).read())\n"
        "    except Exception:\n        seen = 0\n"
        "    open(counter, 'w').write(str(seen + 1))\n"
        f"{head_line}"
        f"{later_line}"
        "    print(json.dumps(payload))\n"
        "    sys.exit(0)\n"
        'if args[:2] == ["pr", "merge"]:\n'
        f"{refuse_line}"
        f"{marker_line}"
        f"    sys.exit({merge_rc})\n"
        f"{rules_line}"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_lagging_gh(
    path: Path,
    payload: dict,
    *,
    bare: Path,
    branch: str,
    stale_sha: str,
    lag_polls: int,
    marker: Path | None = None,
) -> Path:
    """gh stub whose PR record reports ``stale_sha`` for ``lag_polls`` views after
    the first, then the branch tip. Models GitHub's post-force-push lag."""
    counter = path.with_name(path.name + ".count")
    marker_line = (
        "    open(%r, 'w').write('merged')\n" % str(marker) if marker is not None else ""
    )
    bare_arg = str(bare)
    branch_arg = branch
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        f"payload = {payload!r}\n"
        f"lag_polls = {int(lag_polls)}\n"
        f"counter = {str(counter)!r}\n"
        f"stale = {stale_sha!r}\n"
        "args = sys.argv[1:]\n"
        'if args[:2] == ["pr", "view"]:\n'
        "    try:\n"
        "        seen = int(open(counter).read())\n"
        "    except Exception:\n"
        "        seen = 0\n"
        "    open(counter, 'w').write(str(seen + 1))\n"
        f"    head = subprocess.run(['git', '--git-dir', {bare_arg!r}, 'rev-parse', 'refs/heads/' + {branch_arg!r}],\n"
        "                        capture_output=True, text=True)\n"
        "    tip = head.stdout.strip() if head.returncode == 0 else ''\n"
        "    if seen >= 1 and seen <= lag_polls:\n"
        "        payload['headRefOid'] = stale\n"
        "    elif tip:\n"
        "        payload['headRefOid'] = tip\n"
        "    print(json.dumps(payload))\n"
        "    sys.exit(0)\n"
        'if args[:2] == ["pr", "merge"]:\n'
        f"{marker_line}"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_multi_gh(
    path: Path,
    *,
    bare: Path,
    branches: dict[int, str],
    trace: Path | None = None,
) -> Path:
    """gh stub for several PRs at once: each PR's head is its live branch tip."""
    trace_line = (
        f"open({str(trace)!r}, 'a').write(' '.join(args) + '\\n')\n"
        if trace is not None else ""
    )
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        f"bare = {str(bare)!r}\n"
        f"branches = {dict(branches)!r}\n"
        "args = sys.argv[1:]\n"
        f"{trace_line}"
        'if args[:2] == ["pr", "view"]:\n'
        "    number = int(args[2])\n"
        "    head = subprocess.run(['git', '--git-dir', bare, 'rev-parse',\n"
        "                           'refs/heads/' + branches[number]],\n"
        "                          capture_output=True, text=True)\n"
        "    tip = head.stdout.strip() if head.returncode == 0 else ''\n"
        "    print(json.dumps({\n"
        "        'state': 'OPEN',\n"
        "        'url': 'https://github.com/example/repo/pull/%d' % number,\n"
        "        'baseRefName': 'main',\n"
        "        'headRefName': branches[number],\n"
        "        'headRefOid': tip,\n"
        "        'isCrossRepository': False,\n"
        "        'mergeCommit': {'oid': 'merge-%d' % number},\n"
        "        'headRepository': {'nameWithOwner': 'example/repo'},\n"
        "        'headRepositoryOwner': {'login': 'example'},\n"
        "        'statusCheckRollup': [{'__typename': 'CheckRun', 'name': 'gate',\n"
        "            'status': 'COMPLETED', 'conclusion': 'SUCCESS'}],\n"
        "    }))\n"
        "    sys.exit(0)\n"
        'if args[:2] == ["pr", "merge"]:\n'
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class MergePrTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        # File-backed: the lock heartbeat renews from its own thread, which
        # cannot see an in-memory database's tables.
        self.db = FactoryDB(self.tmp / "factory.db")
        self.db.initialize()
        self.bare, self.repo = _init_bare_and_source(self.tmp)
        self.head = self.tmp / "head"
        _git(self.tmp, "clone", str(self.bare), str(self.head))
        _git(self.head, "checkout", "-b", "autofactory/item-1")
        (self.head / "arm.txt").write_text("arm\n", encoding="utf-8")
        _git(self.head, "add", "arm.txt")
        _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "add arm")
        _git(self.head, "push", "-u", "origin", "autofactory/item-1")
        self.head_sha = _git(self.head, "rev-parse", "HEAD")
        self.pr_url = "https://github.com/example/repo/pull/1"
        self.db.create_item(
            kind="model",
            title="Arm",
            pr_url=self.pr_url,
            pr_branch="autofactory/item-1",
            actor="test",
        )
        queued = self.db.request_pr_merge(1, requester="test")
        self.job_id = queued["item_id"]
        self.running = self.db.transition_item(
            self.job_id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED,
            actor="test",
        )
        self.marker = self.tmp / "gh-merge-called"

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _cfg(self, gh_bin: Path) -> SimpleNamespace:
        paths = SimpleNamespace(
            repo_dir=self.repo,
            state_dir=self.tmp / "state",
            workspaces_dir=self.tmp / "state" / "workspaces",
        )
        app = SimpleNamespace(paths=paths, github=GitHubConfig(gh_binary=str(gh_bin)))
        return SimpleNamespace(app=app)

    def _advance_main(self, path: str = "main.txt", content: str = "main\n") -> None:
        work = self.tmp / "main-work"
        if work.exists():
            subprocess.run(["rm", "-rf", str(work)], check=True)
        _git(self.tmp, "clone", str(self.bare), str(work))
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(work, "add", path)
        _git(work, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "advance main")
        _git(work, "push", "origin", "main")

    def _rebranch_with(self, path: str, content: str) -> None:
        """Replace the PR branch with one commit that touches only ``path``."""
        _git(self.head, "reset", "--hard", "main")
        target = self.head / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(self.head, "add", path)
        _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local",
             "commit", "-m", f"pr: {path}")
        _git(self.head, "push", "--force", "origin", "autofactory/item-1")
        self.head_sha = _git(self.head, "rev-parse", "HEAD")

    def _fast_payload(self, **overrides) -> dict:
        """A payload GitHub would report for a mergeable PR with green checks."""
        check = {"__typename": "CheckRun", "name": "gate",
                 "status": "COMPLETED", "conclusion": "SUCCESS"}
        payload = self._payload(
            mergeable="MERGEABLE", mergeStateStatus="CLEAN", statusCheckRollup=[check],
        )
        payload.update(overrides)
        return payload

    def _steps(self) -> list[tuple[str, str, str]]:
        return [
            (str(event.payload.get("step")), str(event.payload.get("status")),
             str(event.payload.get("detail") or ""))
            for event in self.db.list_events(entity_id=self.job_id)
            if event.event_type == "item.merge_step"
        ]

    def _payload(self, **overrides) -> dict:
        payload = {
            "state": "OPEN",
            "url": self.pr_url,
            "baseRefName": "main",
            "headRefName": "autofactory/item-1",
            "headRefOid": self.head_sha,
            "isCrossRepository": False,
            "mergeCommit": {"oid": "merge-sha-1"},
            "headRepository": {"nameWithOwner": "example/repo"},
            "baseRepository": {"nameWithOwner": "example/repo"},
            "headRepositoryOwner": {"login": "example"},
            "baseRepositoryOwner": {"login": "example"},
            "statusCheckRollup": [],
        }
        payload.update(overrides)
        return payload

    def _item(self):
        return self.db.get_item(self.job_id)

    def _branch_tip(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/autofactory/item-1")

    def _maintenance(self):
        return [
            item for item in self.db.list_items()
            if item.kind is ItemKind.MAINTENANCE
        ]

    def _requeue(self):
        """The board's Retry merge button, then the scheduler's queued->running."""
        state = self.db.request_pr_merge(1, requester="test")
        self.assertEqual(state["state"], "queued")
        return self.db.transition_item(
            self.job_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            actor="test",
        )

    def _green_stub(self, name: str) -> Path:
        """gh stub reporting the live branch tip with green checks."""
        return _write_fake_gh(
            self.tmp / name,
            {
                **self._payload(),
                "statusCheckRollup": [
                    {"__typename": "CheckRun", "name": "gate",
                     "status": "COMPLETED", "conclusion": "SUCCESS"},
                ],
            },
            bare=self.bare,
            branch="autofactory/item-1",
        )

    def _cache(self) -> list[tuple[str, str, str, int]]:
        return [
            (str(row[0]), str(row[1]), str(row[2]), int(row[3]))
            for row in self.db._conn().execute(
                "SELECT tree_sha, base_sha, gate_version, pr_number "
                "FROM gate_pass_cache"
            ).fetchall()
        ]

    def _branch_tree(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/autofactory/item-1^{tree}")

    def _main_sha(self) -> str:
        return _git(self.bare, "rev-parse", "refs/heads/main")

    def _empty_main_commit(self) -> None:
        work = self.tmp / "main-empty"
        subprocess.run(["rm", "-rf", str(work)], check=True)
        _git(self.tmp, "clone", str(self.bare), str(work))
        _git(work, "-c", "user.name=t", "-c", "user.email=t@local",
             "commit", "--allow-empty", "-m", "empty main bump")
        _git(work, "push", "origin", "main")

    def _block_after_stale_ci(self, gate: mock.Mock) -> None:
        """Run 1: a green gate, a pushed rebase, then a record that never confirms it."""
        self._advance_main()
        stale = _write_lagging_gh(
            self.tmp / "gh-stale", self._payload(), bare=self.bare,
            branch="autofactory/item-1", stale_sha=self.head_sha, lag_polls=10**9,
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate", gate), mock.patch.multiple(
            "autofactory.pipeline.merge",
            HEAD_POLL_INTERVAL_S=0.01,
            HEAD_CONVERGE_S=0.05,
        ):
            outcome = run_merge_stage(self.db, self._cfg(stale), self.running, actor="test")
        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.BLOCKED)
        self.assertIn(
            "did not confirm the pushed head",
            self._item().spec["merge"]["blocked_reason"],
        )
        self.assertEqual(gate.call_count, 1)

    def _retry(self, gate: mock.Mock, name: str):
        """The Retry merge button and the scheduler, gate and gh both faked."""
        with mock.patch("autofactory.pipeline.merge._run_local_gate", gate):
            return run_merge_stage(
                self.db, self._cfg(self._green_stub(name)), self._requeue(), actor="test"
            )

    def test_clean_merge_pushes_rebased_head_and_records_merge(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", ["https://ci/run/7"]),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.stage, Stage.DONE)
        self.assertIs(item.status, ItemStatus.DONE)
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "merged")
        self.assertEqual(merge["merge_commit"], "merge-sha-1")
        self.assertEqual(merge["checks"], ["https://ci/run/7"])
        self.assertTrue(merge["head_sha"])
        self.assertNotEqual(merge["head_sha"], self.head_sha, "rebased sha was pushed")
        self.assertEqual(self._branch_tip(), merge["head_sha"])
        # main is an ancestor of the branch now: the rebase landed on the remote.
        self.assertEqual(
            subprocess.run(
                ["git", "--git-dir", str(self.bare), "merge-base", "--is-ancestor",
                 "refs/heads/main", "refs/heads/autofactory/item-1"],
                check=False,
            ).returncode,
            0,
        )
        self.assertTrue(self.marker.exists(), "gh pr merge must run on the green path")
        states = [
            event.payload["state"]
            for event in self.db.list_events(entity_id=self.job_id)
            if event.event_type == "item.merge_state"
        ]
        self.assertIn("running", states)
        self.assertIn("merged", states)

    def test_fresh_run_clears_a_stale_conflict_verdict_on_an_open_pr(self) -> None:
        job = self.db.get_item(self.job_id)
        spec = {
            **job.spec,
            "merge": {**job.spec["merge"], "conflict_verdict": True},
        }
        self.db.update_item(self.job_id, actor="test", spec=spec)
        running = self.db.get_item(self.job_id)
        fake = _write_fake_gh(
            self.tmp / "gh-verdict", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), running, actor="test")
        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertNotIn("conflict_verdict", item.spec["merge"])

    def test_fast_path_merges_a_disjoint_pr_without_rebasing(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        seen: dict[str, bool] = {}

        def gate(tree):
            tree = Path(tree)
            seen["pr"] = (tree / "recipes/explore/fast-arm.yaml").exists()
            seen["main"] = (tree / "recipes/other/main-only.yaml").exists()
            return True, ""

        gate_mock = mock.Mock(side_effect=gate)
        with mock.patch("autofactory.pipeline.merge._run_local_gate", gate_mock), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            side_effect=AssertionError("the fast path must not wait for checks"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.stage, Stage.DONE)
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "merged")
        self.assertEqual(merge["merge_commit"], "merge-sha-1")
        self.assertEqual(merge["head_sha"], self.head_sha, "the gated head is unchanged")
        self.assertEqual(self._branch_tip(), self.head_sha, "the fast path never pushes")
        self.assertEqual(gate_mock.call_count, 1)
        self.assertEqual(
            self.db.merge_lock_holder(), "", "the fast path releases the queue lock"
        )
        self.assertEqual(seen, {"pr": True, "main": True},
                         "the gate must see the true merge tree")
        argv = self.marker.read_text(encoding="utf-8")
        self.assertIn("--match-head-commit", argv)
        self.assertIn(self.head_sha, argv)
        statuses = {(step, status) for step, status, _ in self._steps()}
        self.assertIn(("rebase", "skipped"), statuses)
        self.assertIn(("push", "skipped"), statuses)
        self.assertFalse(any("rebased" in detail for _, _, detail in self._steps()))

    def test_fast_path_red_local_gate_records_repair_head(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            return_value=(False, "push-gate failed (rc=1): boom"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("local gate is red", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists(), "a red gate never merges")
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        fix = fixes[0]
        self.assertEqual(fix.spec["merge_fix"]["head_sha"], self.head_sha)
        new_head = "b" * 40
        effective, reason, evidence = repair_effectiveness(
            fix,
            None,
            prober=lambda number: {
                "state": "OPEN",
                "headRefOid": new_head,
                "statusCheckRollup": [
                    {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
                ],
            },
        )
        self.assertNotEqual(reason, "repair_head_unknown")
        self.assertTrue(effective)
        self.assertEqual(reason, "repair_effective")
        self.assertEqual(evidence["old_head"], self.head_sha)
        self.assertEqual(evidence["new_head"], new_head)

    def test_fast_path_refuses_a_coupled_path_on_the_pr(self) -> None:
        self._rebranch_with("autofactory/notes.md", "notes\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        wait = mock.Mock(return_value=("green", "", []))
        with mock.patch("autofactory.pipeline.merge._run_local_gate",
                        return_value=(True, "")), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", wait,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        wait.assert_called_once()
        skipped = [detail for step, status, detail in self._steps()
                   if step == "fast_path" and status == "skipped"]
        self.assertTrue(any("autofactory/notes.md" in detail for detail in skipped), skipped)

    def test_fast_path_falls_back_when_main_moves_after_its_gate(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        trace = self.tmp / "gh-trace"
        fake = _write_fake_gh(
            self.tmp / "gh-fast-moved", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker, trace=trace,
        )
        moves = {"done": False}

        def gate(_tree) -> tuple[bool, str]:
            if not moves["done"]:
                moves["done"] = True
                self._advance_main(content="main after the fast gate\n")
            return True, ""

        gate_mock = mock.Mock(side_effect=gate)
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", gate_mock
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(
            gate_mock.call_count, 2, "the rebase path re-gated against the new base"
        )
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "merged")
        self.assertEqual(merge["gated_base"], self._main_sha())
        self.assertNotEqual(merge["head_sha"], self.head_sha, "the rebased head was pushed")
        self.assertEqual(self._branch_tip(), merge["head_sha"])
        merges = [
            line for line in trace.read_text(encoding="utf-8").splitlines()
            if line.startswith("pr merge")
        ]
        self.assertEqual(len(merges), 1, "no merge on the stale fast-path base")
        self.assertIn("--match-head-commit", merges[0])
        self.assertIn(merge["head_sha"], merges[0])
        self.assertNotIn(self.head_sha, merges[0])
        steps = self._steps()
        self.assertTrue(
            any(
                step == "fast_path" and "after the fast-path gate" in detail
                for step, _, detail in steps
            ),
            steps,
        )
        self.assertTrue(
            any(step == "rebase" and status == "ok" for step, status, _ in steps),
            steps,
        )

    def test_fast_path_refuses_a_coupled_path_moved_on_main(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="tools/push-gate.py", content="#!/usr/bin/env python3\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        wait = mock.Mock(return_value=("green", "", []))
        with mock.patch("autofactory.pipeline.merge._run_local_gate",
                        return_value=(True, "")), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", wait,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        wait.assert_called_once()
        skipped = [detail for step, status, detail in self._steps()
                   if step == "fast_path" and status == "skipped"]
        self.assertTrue(any("tools/push-gate.py" in detail for detail in skipped), skipped)
        self.assertNotEqual(self._branch_tip(), self.head_sha, "the slow path rebased and pushed")

    def test_fast_path_refuses_overlapping_file_sets(self) -> None:
        readme = (self.head / "README.md").read_text(encoding="utf-8")
        self._rebranch_with("README.md", readme + "\npr line\n")
        self._advance_main(path="README.md", content="main line\n\n" + readme)
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        wait = mock.Mock(return_value=("green", "", []))
        with mock.patch("autofactory.pipeline.merge._run_local_gate",
                        return_value=(True, "")), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", wait,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        wait.assert_called_once()
        skipped = [detail for step, status, detail in self._steps()
                   if step == "fast_path" and status == "skipped"]
        self.assertTrue(
            any("README.md" in detail and "both changed" in detail for detail in skipped), skipped
        )
        self.assertNotEqual(self._branch_tip(), self.head_sha)

    def test_fast_path_blocks_when_the_head_moves_between_gate_and_merge(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        moved = "f" * 40
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
            later={"headRefOid": moved}, later_from=2,
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate", return_value=(True, "")):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        reason = item.spec["merge"]["blocked_reason"]
        self.assertIn("head moved from", reason)
        self.assertIn(moved[:12], reason)
        self.assertFalse(self.marker.exists(), "nothing may be merged on a moved head")
        self.assertEqual(self._maintenance(), [], "a moved head is not repair work")

    def test_fast_path_blocks_on_a_red_rollup_after_the_gate(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
            later={"statusCheckRollup": [
                {"__typename": "CheckRun", "name": "gate",
                 "status": "COMPLETED", "conclusion": "FAILURE"},
            ]},
            later_from=2,
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate", return_value=(True, "")):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("CI turned red", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists())
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0].title, "Fix failing CI on PR #1")

    def test_fast_path_falls_back_when_eligibility_checks_are_not_green(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(statusCheckRollup=[]), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        wait = mock.Mock(return_value=("green", "", []))
        with mock.patch("autofactory.pipeline.merge._run_local_gate",
                        return_value=(True, "")), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", wait,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        wait.assert_called_once()
        skipped = [detail for step, status, detail in self._steps()
                   if step == "fast_path" and status == "skipped"]
        self.assertTrue(any("pending" in detail for detail in skipped), skipped)

    def test_fast_path_merge_refusal_is_tooling_without_a_repair_card(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker, merge_rc=1,
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate",
                        return_value=(True, "")), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            side_effect=AssertionError("the fast path must not wait for checks"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("refused", item.spec["merge"]["blocked_reason"])
        self.assertTrue(self.marker.exists(), "the merge was attempted")
        self.assertEqual(self._maintenance(), [], "a refusal is tooling, not repair work")

    def test_fast_view_fields_are_in_the_captured_gh_schema(self) -> None:
        self.assertTrue(
            set(_FAST_VIEW_FIELDS.split(",")) <= _GH_VIEW_SCHEMA,
            "every fast-view field must exist in the captured gh schema",
        )

    def test_conflicted_rebase_blocks_once_and_owns_the_fix(self) -> None:
        # Both main and the PR touch README.md: the rebase cannot be clean.
        (self.head / "README.md").write_text("# Registry\n\nbranch edit\n", encoding="utf-8")
        _git(self.head, "add", "README.md")
        _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "branch edit")
        _git(self.head, "push", "origin", "autofactory/item-1")
        self.head_sha = _git(self.head, "rev-parse", "HEAD")
        self._advance_main(path="README.md", content="# Registry\n\nmain edit\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        gate = mock.Mock(return_value=(True, ""))
        with mock.patch("autofactory.pipeline.merge._run_local_gate", gate):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
            # A rerun on the blocked job is a no-op: still exactly one fix item.
            run_merge_stage(self.db, self._cfg(fake), self._item(), actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "blocked")
        self.assertIn("conflict", merge["blocked_reason"])
        self.assertEqual(merge["block_seq"], 1)
        self.assertEqual(merge["blocker"]["class"], "conflict")
        self.assertEqual(merge["blocker"]["source"], "rebase")
        self.assertEqual(merge["blocker"]["paths"], ["README.md"])
        self.assertTrue(merge["wait_started_at"])
        self.assertEqual(merge["fix_item_id"], "item-merge-fix-pr-1-b1")
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        self.assertIn("Rebase PR #1", fixes[0].title)
        self.assertIn("never hand-merge generated ledgers", fixes[0].title)
        self.assertEqual(fixes[0].spec["merge_fix"]["paths"], ["README.md"])
        self.assertTrue(fixes[0].spec["merge_fix"]["output"])
        # The repair lands on the PR's own branch: no second PR to merge.
        self.assertEqual(fixes[0].spec["merge_fix"]["head_branch"], "autofactory/item-1")
        self.assertEqual(fixes[0].spec["support"]["repair_branch"], "autofactory/item-1")
        self.assertEqual(fixes[0].pr_branch, "autofactory/item-1")
        gate.assert_not_called()
        self.assertFalse(self.marker.exists(), "a conflicted rebase never merges")
        self.assertEqual(self._branch_tip(), self.head_sha, "nothing is pushed on conflict")

    def test_red_ci_blocks_after_push_and_never_merges(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("red", "gate: build failed", ["https://ci/run/9"]),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertEqual(item.spec["merge"]["state"], "blocked")
        self.assertIn("CI is not green", item.spec["merge"]["blocked_reason"])
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0].title, "Fix failing CI on PR #1")
        self.assertFalse(self.marker.exists(), "red CI never merges")
        self.assertNotEqual(self._branch_tip(), self.head_sha, "the rebased head was pushed")

    def test_red_local_gate_blocks_before_push_and_never_merges(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        ci = mock.Mock(return_value=("green", "", []))
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            return_value=(False, "push-gate failed (rc=1):\nstale suite total"),
        ), mock.patch("autofactory.pipeline.merge._wait_for_checks", ci):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("local gate is red", item.spec["merge"]["blocked_reason"])
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0].title, "Fix the local gate on PR #1")
        ci.assert_not_called()
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._branch_tip(), self.head_sha, "red gate never pushes")

    def test_interrupted_local_gate_defers_instead_of_blocking(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        interrupted = mock.Mock(
            return_value=(None, "autofactory suite interrupted (rc=143):\nterm")
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate", interrupted):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        self.assertEqual(outcome.exec_status, "deferred")
        self.assertIs(item.status, ItemStatus.RUNNING, "the runtime requeues it")
        self.assertGreater(item.next_retry_at, 0.0, "the wait backs off")
        self.assertNotEqual(item.spec["merge"]["state"], "blocked")
        self.assertNotIn("local gate is red", item.spec["merge"].get("blocked_reason", ""))
        self.assertEqual(self._maintenance(), [], "an interruption is not repair work")
        self.assertEqual(self._cache(), [], "an interruption writes no gate pass")
        self.assertIn(("local_gate", "deferred"), [(s, st) for s, st, _ in self._steps()])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._branch_tip(), self.head_sha, "interrupted gate never pushes")

    def test_run_local_gate_classifies_interruptions(self) -> None:
        term = subprocess.CompletedProcess(["uv", "run"], 143, "", "terminated")
        with mock.patch("autofactory.pipeline.merge.subprocess.run", return_value=term):
            ok, detail = _run_local_gate(self.tmp)
        self.assertIsNone(ok, "rc=143 is an interruption, not a red gate")
        self.assertIn("interrupted", detail)
        self.assertIn("143", detail)

        killed = subprocess.CompletedProcess(["uv", "run"], -15, "", "")
        with mock.patch("autofactory.pipeline.merge.subprocess.run", return_value=killed):
            ok, _detail = _run_local_gate(self.tmp)
        self.assertIsNone(ok, "a negative returncode is an interruption")

        timed_out = subprocess.TimeoutExpired(["uv", "run"], 1)
        with mock.patch("autofactory.pipeline.merge.subprocess.run", side_effect=timed_out):
            ok, _detail = _run_local_gate(self.tmp)
        self.assertIsNone(ok, "a timeout is an interruption")

        red = subprocess.CompletedProcess(["uv", "run"], 1, "", "boom")
        with mock.patch("autofactory.pipeline.merge.subprocess.run", return_value=red):
            ok, detail = _run_local_gate(self.tmp)
        self.assertIs(ok, False, "rc=1 stays a genuine red gate")
        self.assertIn("failed (rc=1)", detail)

    def test_merged_pr_is_idempotent(self) -> None:
        fake = _write_fake_gh(
            self.tmp / "gh",
            self._payload(state="MERGED", mergeCommit={"oid": "abc123def456"}),
            marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ):
            first = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
            second = run_merge_stage(self.db, self._cfg(fake), self._item(), actor="test")

        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        self.assertEqual(item.spec["merge"]["merge_commit"], "abc123def456")
        self.assertFalse(self.marker.exists(), "a merged PR is never merged twice")
        self.assertFalse((self.tmp / "state" / "workspaces").exists(), "no clone for a merged PR")

    def test_fork_head_repo_is_refused(self) -> None:
        fake = _write_fake_gh(
            self.tmp / "gh",
            self._payload(
                isCrossRepository=True,
                headRepository={"nameWithOwner": "someone/fork"},
                headRepositoryOwner={"login": "someone"},
            ),
            marker=self.marker,
        )
        outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("fork", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._maintenance(), [], "a fork is not a technical fix")
        self.assertFalse((self.tmp / "state" / "workspaces").exists())

    def test_non_cross_fork_head_is_refused(self) -> None:
        # gh reports isCrossRepository=False for a same-name fork; the base repo
        # named in the PR url is the anchor that still refuses it.
        fake = _write_fake_gh(
            self.tmp / "gh",
            self._payload(
                isCrossRepository=False,
                headRepository={"nameWithOwner": "someone/fork"},
                headRepositoryOwner={"login": "someone"},
            ),
            marker=self.marker,
        )
        outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("fork", item.spec["merge"]["blocked_reason"])
        self.assertIn("someone/fork", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._maintenance(), [], "a fork is not a technical fix")
        self.assertFalse((self.tmp / "state" / "workspaces").exists())

    def test_unknown_gh_field_fails_loudly_and_spawns_no_fix(self) -> None:
        self._advance_main()
        fake = _write_schema_gh(self.tmp / "gh", self._payload())
        with mock.patch(
            "autofactory.pipeline.merge._GH_VIEW_FIELDS",
            "state,url,baseRefName,baseRepository",  # the field that blocked 11 PRs
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn(
            'Unknown JSON field: "baseRepository"', item.spec["merge"]["blocked_reason"]
        )
        self.assertEqual(
            self._maintenance(), [], "a gh schema rejection is not repair work for an agent"
        )
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.tmp / "state" / "workspaces").exists())

    def test_shipped_gh_view_fields_pass_the_real_schema(self) -> None:
        # Static pin: every field the merge stage asks for is a real gh field.
        self.assertLessEqual(set(_GH_VIEW_FIELDS.split(",")), _GH_VIEW_SCHEMA)
        # Dynamic control: the same schema-validating stub ends in a merge.
        self._advance_main()
        fake = _write_schema_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertTrue(self.marker.exists())

    def test_two_prepares_cannot_interleave(self) -> None:
        # Simulates a second dispatch landing while the first prepare holds the
        # queue lock (its gate runs here): the DB-held lock defers the second.
        self.db.create_item(
            kind="model",
            title="Arm two",
            item_id="item-2",
            pr_url="https://github.com/example/repo/pull/2",
            pr_branch="autofactory/item-1",
            actor="test",
        )
        second_id = self.db.request_pr_merge(2, requester="test")["item_id"]
        self.db.transition_item(
            second_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            actor="test",
        )
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        nested: dict[str, object] = {}

        def gate(_tree) -> tuple[bool, str]:
            nested["outcome"] = run_merge_stage(
                self.db, self._cfg(fake), self.db.get_item(second_id), actor="test"
            )
            return True, ""

        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", side_effect=gate
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        inner = nested["outcome"]
        self.assertTrue(inner.deferred)
        self.assertEqual(inner.exec_status, "deferred")
        self.assertIs(
            self.db.get_item(second_id).status,
            ItemStatus.RUNNING,
            "the deferral is the runtime's requeue, not the stage's transition",
        )
        self.assertFalse(
            (self.tmp / "state" / "workspaces" / "merge-pr-2").exists(),
            "the deferred merge never cloned or rebased",
        )
        self.assertGreaterEqual(
            self.db.get_item(second_id).next_retry_at - time.time(),
            5.0,
            "a busy prepare defers with its short backoff",
        )
        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertTrue(self.marker.exists())
        self.assertEqual(self.db.merge_lock_holder(), "", "the queue lock is released")

    def _second_branch(self) -> str:
        """A second PR branch with a non-coupled file, pushed from main."""
        head2 = self.tmp / "head2"
        _git(self.tmp, "clone", str(self.bare), str(head2))
        _git(head2, "checkout", "-b", "autofactory/item-2")
        target = head2 / "recipes" / "two" / "second.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("arm: second\n", encoding="utf-8")
        _git(head2, "add", "recipes/two/second.yaml")
        _git(head2, "-c", "user.name=t", "-c", "user.email=t@local",
             "commit", "-m", "add second arm")
        _git(head2, "push", "-u", "origin", "autofactory/item-2")
        self.db.create_item(
            kind="model",
            title="Arm two",
            item_id="item-2",
            pr_url="https://github.com/example/repo/pull/2",
            pr_branch="autofactory/item-2",
            actor="test",
        )
        item_id = self.db.request_pr_merge(2, requester="test")["item_id"]
        self.db.transition_item(
            item_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            actor="test",
        )
        return item_id

    def test_two_ci_waits_overlap_without_the_lock_and_both_merge(self) -> None:
        self._advance_main()
        second_id = self._second_branch()
        trace = self.tmp / "gh-trace"
        fake = _write_multi_gh(
            self.tmp / "gh-multi",
            bare=self.bare,
            branches={1: "autofactory/item-1", 2: "autofactory/item-2"},
            trace=trace,
        )
        lock = threading.Lock()
        p1_waiting = threading.Event()
        both = threading.Event()
        data = {"n": 0}
        holders: list[str] = []

        def wait(*_args, **_kwargs):
            with lock:
                data["n"] += 1
                n = data["n"]
                holders.append(self.db.merge_lock_holder())
            if n == 1:
                # The first job is in its CI wait, holding no lock; the second
                # may now prepare and wait beside it.
                p1_waiting.set()
                if not both.wait(timeout=20):
                    raise AssertionError("the second CI wait never overlapped the first")
            elif n == 2:
                both.set()
            return "green", "all checks green", []

        outcomes: dict[int, str] = {}
        errors: list[BaseException] = []

        def run(number: int, item_id: str) -> None:
            try:
                item = self.db.get_item(item_id)
                outcome = run_merge_stage(self.db, self._cfg(fake), item, actor="test")
                outcomes[number] = outcome.exec_status
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                errors.append(exc)
            finally:
                self.db.close_thread_connection()

        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", side_effect=wait,
        ):
            first = threading.Thread(target=run, args=(1, self.job_id))
            second = threading.Thread(target=run, args=(2, second_id))
            first.start()
            self.assertTrue(
                p1_waiting.wait(timeout=30), "the first job never reached its CI wait"
            )
            second.start()
            for thread in (first, second):
                thread.join(timeout=120)

        self.assertEqual(errors, [])
        self.assertEqual(outcomes, {1: "merged", 2: "merged"})
        self.assertGreaterEqual(data["n"], 2, "both jobs waited on their own checks")
        self.assertEqual(holders[:2], ["", ""], "the CI waits hold no merge lock")
        merges = [
            line for line in trace.read_text(encoding="utf-8").splitlines()
            if line.startswith("pr merge")
        ]
        self.assertEqual(len(merges), 2)
        for line in merges:
            self.assertIn("--match-head-commit", line)
        for item_id, branch in (
            (self.job_id, "autofactory/item-1"),
            (second_id, "autofactory/item-2"),
        ):
            merge = self.db.get_item(item_id).spec["merge"]
            self.assertEqual(merge["state"], "merged")
            self.assertEqual(
                _git(self.bare, "rev-parse", f"refs/heads/{branch}"), merge["head_sha"]
            )
            self.assertEqual(merge["gated_base"], self._main_sha())
        self.assertEqual(self.db.merge_lock_holder(), "")

    def test_a_head_moved_after_checks_blocks_before_the_merge_call(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-moved", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
            later={"headRefOid": "f" * 40}, later_from=2,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("head moved from", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists(), "nothing merged on a moved head")
        self.assertEqual(
            self._maintenance(), [], "a moved head is tooling, not agent work"
        )

    def test_a_base_moved_during_the_gate_re_prepares_and_merges(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-main-moved", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        moves = {"done": False}

        def gate(_tree) -> tuple[bool, str]:
            if not moves["done"]:
                moves["done"] = True
                self._advance_main(content="main after the gate\n")
            return True, ""

        gate_mock = mock.Mock(side_effect=gate)
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", gate_mock
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(gate_mock.call_count, 2, "the first gate saw a main that moved")
        self.assertTrue(self.marker.exists())
        steps = self._steps()
        self.assertTrue(
            any(step == "rebase" and status == "retry" for step, status, _ in steps),
            steps,
        )
        self.assertTrue(
            any("nothing was pushed" in detail for _, _, detail in steps), steps
        )
        self.assertEqual(item.spec["merge"]["gated_base"], self._main_sha())

    def test_a_hot_main_defers_after_three_rounds(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-hot-main", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )

        def gate(_tree) -> tuple[bool, str]:
            self._advance_main(content=f"main {time.time_ns()}\n")
            return True, ""

        gate_mock = mock.Mock(side_effect=gate)
        started = time.time()
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", gate_mock
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            side_effect=AssertionError("no CI wait on a base that moved"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        item = self._item()
        self.assertIs(item.status, ItemStatus.RUNNING)
        self.assertGreater(
            item.next_retry_at, started + MERGE_ROUND_BACKOFF_S - 5.0
        )
        self.assertEqual(gate_mock.call_count, 3 * 2, "two prepares per round")
        self.assertEqual(self._branch_tip(), self.head_sha, "nothing was pushed")
        self.assertFalse(self.marker.exists())
        steps = self._steps()
        self.assertTrue(
            any(
                step == "prepare" and status == "deferred" and "3 round(s)" in detail
                for step, status, detail in steps
            ),
            steps,
        )

    def test_a_base_moved_during_the_ci_wait_starts_the_next_round(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-main-after-ci", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        waits = {"n": 0}

        def wait(*_args, **_kwargs):
            waits["n"] += 1
            if waits["n"] == 1:
                self._advance_main(content="main after the checks\n")
            return "green", "all checks green", []

        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", side_effect=wait,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(waits["n"], 2, "the moved base forced a second wait")
        self.assertTrue(self.marker.exists())
        self.assertTrue(
            any(step == "admit" and status == "retry" for step, status, _ in self._steps()),
            self._steps(),
        )
        self.assertEqual(item.spec["merge"]["gated_base"], self._main_sha())

    def test_a_rogue_push_during_the_gate_fails_the_lease(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-rogue", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )

        def gate(_tree) -> tuple[bool, str]:
            (self.head / "rogue.txt").write_text("rogue\n", encoding="utf-8")
            _git(self.head, "add", "rogue.txt")
            _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local",
                 "commit", "-m", "rogue push")
            _git(self.head, "push", "origin", "autofactory/item-1")
            return True, ""

        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", side_effect=gate
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn(
            "pushing the rebased head failed", item.spec["merge"]["blocked_reason"]
        )
        rogue_sha = _git(self.head, "rev-parse", "HEAD")
        self.assertEqual(
            self._branch_tip(), rogue_sha, "the lease left the rogue push standing"
        )
        self.assertFalse(self.marker.exists(), "nothing merged")
        self.assertEqual(len(self._maintenance()), 1, "the push refusal keeps its repair card")

    def test_a_retired_repair_card_is_replaced_by_a_fresh_one(self) -> None:
        (self.head / "README.md").write_text("# Registry\n\nbranch edit\n", encoding="utf-8")
        _git(self.head, "add", "README.md")
        _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "branch edit")
        _git(self.head, "push", "origin", "autofactory/item-1")
        self.head_sha = _git(self.head, "rev-parse", "HEAD")
        self._advance_main(path="README.md", content="# Registry\n\nmain edit\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare, branch="autofactory/item-1"
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ):
            run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
            first_fix_id = self._item().spec["merge"]["fix_item_id"]
            self.db.transition_item(
                first_fix_id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                expected_status=ItemStatus.QUEUED,
                actor="operator",
            )
            self.db.request_pr_merge(1, requester="operator")
            self.db.transition_item(
                self.job_id,
                to_status=ItemStatus.RUNNING,
                expected_status=ItemStatus.QUEUED,
                actor="test",
            )
            outcome = run_merge_stage(
                self.db, self._cfg(fake), self.db.get_item(self.job_id), actor="test"
            )

        self.assertTrue(outcome.ok)
        merge = self._item().spec["merge"]
        self.assertEqual(merge["state"], "blocked")
        fresh_id = merge["fix_item_id"]
        self.assertNotEqual(fresh_id, first_fix_id)
        self.assertTrue(fresh_id.startswith("item-merge-fix-pr-1-b2"))
        fresh = self.db.get_item(fresh_id)
        self.assertIsNotNone(fresh)
        self.assertIs(fresh.stage, Stage.BACKLOG)
        self.assertIs(fresh.status, ItemStatus.QUEUED)
        self.assertEqual(fresh.spec["merge_fix"]["head_branch"], "autofactory/item-1")
        # The retired card stays retired: the repair is not silently re-run there.
        self.assertIs(self.db.get_item(first_fix_id).stage, Stage.RETIRED)

    def test_merge_defers_while_a_repair_card_is_active(self) -> None:
        self.db.create_item(
            kind="maintenance",
            title="Fix failing CI on PR #1",
            item_id="item-merge-fix-pr-1",
            track="support",
            source="maintenance",
            stage="backlog",
            status="queued",
            actor="test",
        )
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.deferred)
        self.assertEqual(outcome.exec_status, "deferred")
        self.assertIn("item-merge-fix-pr-1", outcome.detail)
        job = self._item()
        self.assertIs(job.status, ItemStatus.RUNNING, "the runtime requeues it")
        self.assertGreater(job.next_retry_at, 0.0, "the wait backs off")
        self.assertEqual(job.spec["merge"]["state"], "queued")
        self.assertFalse((self.tmp / "state" / "workspaces").exists(), "no clone")
        self.assertFalse(self.marker.exists())

    def test_stale_head_reads_are_polled_until_the_pushed_head_appears(self) -> None:
        self._advance_main()
        fake = _write_lagging_gh(
            self.tmp / "gh",
            {
                **self._payload(),
                "statusCheckRollup": [
                    {"__typename": "CheckRun", "name": "gate",
                     "status": "COMPLETED", "conclusion": "SUCCESS"},
                ],
            },
            bare=self.bare, branch="autofactory/item-1",
            stale_sha=self.head_sha, lag_polls=2, marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch.multiple(
            "autofactory.pipeline.merge",
            CI_POLL_INTERVAL_S=0.01,
            HEAD_POLL_INTERVAL_S=0.01,
            HEAD_CONVERGE_S=5.0,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        self.assertNotEqual(item.spec["merge"]["head_sha"], self.head_sha, "rebased")
        self.assertTrue(self.marker.exists(), "the lagging read is not a failure")

    def test_a_pr_record_that_never_confirms_the_push_blocks_as_tooling(self) -> None:
        self._advance_main()
        fake = _write_lagging_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", stale_sha=self.head_sha,
            lag_polls=10**9, marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch.multiple(
            "autofactory.pipeline.merge",
            HEAD_POLL_INTERVAL_S=0.01,
            HEAD_CONVERGE_S=0.05,
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        reason = item.spec["merge"]["blocked_reason"]
        self.assertIn("did not confirm the pushed head", reason)
        self.assertIn("never reported the pushed head", reason)
        self.assertIn(self.head_sha[:12], reason, "the reported sha is named")
        self.assertEqual(
            self._maintenance(), [], "a stale PR record is not repair work"
        )
        self.assertFalse(self.marker.exists())

    def test_a_cached_pass_skips_the_gate_on_retry(self) -> None:
        gate = mock.Mock(return_value=(True, ""))
        self._block_after_stale_ci(gate)
        cached_key = (self._branch_tree(), self._main_sha(), GATE_VERSION, 1)
        self.assertEqual(
            self._cache(), [cached_key],
            "the pass is cached by the exact rebased tree and base",
        )

        outcome = self._retry(gate, "gh-fresh")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertEqual(gate.call_count, 1, "the cached pass was reused, not re-run")
        cached = [detail for _step, _status, detail in self._steps() if "cached pass" in detail]
        self.assertEqual(len(cached), 1)
        self.assertIn(self._branch_tree()[:12], cached[0])
        self.assertEqual(self._cache(), [cached_key], "a hit writes no new row")

    def test_a_changed_tree_reruns_the_gate(self) -> None:
        gate = mock.Mock(return_value=(True, ""))
        self._block_after_stale_ci(gate)
        # A second commit on the PR branch before the retry changes the tree.
        _git(self.head, "fetch", "origin")
        _git(self.head, "reset", "--hard", "origin/autofactory/item-1")
        (self.head / "second.txt").write_text("second\n", encoding="utf-8")
        _git(self.head, "add", "second.txt")
        _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local",
             "commit", "-m", "second commit")
        _git(self.head, "push", "origin", "autofactory/item-1")
        self.head_sha = _git(self.head, "rev-parse", "HEAD")

        outcome = self._retry(gate, "gh-new-tree")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertEqual(gate.call_count, 2, "a changed tree re-runs the gate")

    def test_a_moved_base_reruns_the_gate_with_an_identical_tree(self) -> None:
        gate = mock.Mock(return_value=(True, ""))
        self._block_after_stale_ci(gate)
        tree_before = self._branch_tree()
        main_before = self._main_sha()
        self._empty_main_commit()

        outcome = self._retry(gate, "gh-new-base")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertEqual(gate.call_count, 2, "a changed base re-runs the gate")
        main_after = self._main_sha()
        self.assertNotEqual(main_after, main_before)
        self.assertEqual(self._branch_tree(), tree_before, "the content tree is identical")
        rows = self._cache()
        self.assertEqual(len(rows), 2)
        self.assertEqual({row[0] for row in rows}, {tree_before})
        self.assertEqual({row[1] for row in rows}, {main_before, main_after})

    def test_a_changed_gate_version_reruns_the_gate(self) -> None:
        gate = mock.Mock(return_value=(True, ""))
        self._block_after_stale_ci(gate)

        with mock.patch("autofactory.pipeline.merge._run_local_gate", gate), mock.patch(
            "autofactory.pipeline.merge.GATE_VERSION", "epoch2:test"
        ):
            outcome = run_merge_stage(
                self.db, self._cfg(self._green_stub("gh-new-version")),
                self._requeue(), actor="test",
            )

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertEqual(gate.call_count, 2, "a changed gate version re-runs the gate")
        self.assertIn("epoch2:test", {row[2] for row in self._cache()})

    def test_a_red_gate_is_never_cached(self) -> None:
        red = mock.Mock(return_value=(False, "push-gate failed (rc=1): boom"))
        fake = _write_fake_gh(
            self.tmp / "gh-red", self._payload(), bare=self.bare,
            branch="autofactory/item-1",
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate", red):
            first = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
        self.assertTrue(first.ok)
        self.assertIs(self._item().status, ItemStatus.BLOCKED)
        self.assertIn("local gate is red", self._item().spec["merge"]["blocked_reason"])
        self.assertEqual(self._cache(), [], "a red gate writes nothing")

        # The red gate created the PR's repair card; the merge defers while one
        # is active, so retire it (an operator action) to reach the gate again.
        for item in self._maintenance():
            self.db.transition_item(
                item.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                actor="test",
            )

        with mock.patch("autofactory.pipeline.merge._run_local_gate", red):
            second = run_merge_stage(
                self.db, self._cfg(fake), self._requeue(), actor="test"
            )
        self.assertTrue(second.ok)
        self.assertIs(self._item().status, ItemStatus.BLOCKED)
        self.assertIn("local gate is red", self._item().spec["merge"]["blocked_reason"])
        self.assertEqual(red.call_count, 2, "a red gate always re-runs")
        self.assertEqual(self._cache(), [])

    def test_blocked_job_requeues_on_a_fresh_merge_request(self) -> None:
        (self.head / "README.md").write_text("# Registry\n\nbranch edit\n", encoding="utf-8")
        _git(self.head, "add", "README.md")
        _git(self.head, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "branch edit")
        _git(self.head, "push", "origin", "autofactory/item-1")
        self.head_sha = _git(self.head, "rev-parse", "HEAD")
        self._advance_main(path="README.md", content="# Registry\n\nmain edit\n")
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare, branch="autofactory/item-1"
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ):
            run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
        self.assertIs(self._item().status, ItemStatus.BLOCKED)

        state = self.db.request_pr_merge(1, requester="operator")

        self.assertEqual(state["state"], "queued")
        job = self.db.get_item(self.job_id)
        self.assertIs(job.status, ItemStatus.QUEUED)
        self.assertEqual(job.spec["merge"]["blocked_reason"], "")
        self.assertIn("conflict", job.spec["merge"]["prior_blocked_reason"])

    # ---- Arming: GitHub owns the wait only when its own rules require the gate.

    def _arm_stub(
        self,
        name: str,
        *,
        rules: list | None,
        payload: dict | None = None,
        refuse_auto: bool = False,
        queue_repo: dict | None = None,
        check_runs: list | None = None,
        timeline: list | None = None,
        workflow_runs: list | None = None,
    ) -> tuple[Path, Path]:
        trace = self.tmp / f"{name}.trace"
        stub = _write_fake_gh(
            self.tmp / name,
            payload if payload is not None else self._payload(),
            bare=self.bare,
            branch="autofactory/item-1",
            marker=self.marker,
            rules=rules,
            refuse_auto=refuse_auto,
            trace=trace,
            queue_repo=queue_repo,
            check_runs=check_runs,
            timeline=timeline,
            workflow_runs=workflow_runs,
        )
        return stub, trace

    def _trace_merges(self, trace: Path) -> list[str]:
        if not trace.exists():
            return []
        return [
            line for line in trace.read_text(encoding="utf-8").splitlines()
            if line.startswith("pr merge")
        ]

    def _seed_armed(
        self,
        *,
        head_sha: str = "",
        armed_at: float | None = None,
        mode: str = "auto",
        **extra,
    ) -> None:
        item = self._item()
        merge = dict(item.spec["merge"])
        merge.update(
            {
                "state": "armed",
                "mode": mode,
                "owner": "github",
                "armed_head": head_sha or self.head_sha,
                "armed_at": time.time() if armed_at is None else armed_at,
            }
        )
        merge.update(extra)
        self.db.update_item(
            self.job_id, actor="test", spec={**item.spec, "merge": merge}
        )
        self.running = self._item()

    def test_auto_merge_arms_the_pushed_head_and_defers(self) -> None:
        stub, trace = self._arm_stub("gh-arm", rules=_AUTO_RULES)
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            side_effect=AssertionError("an arm owns the check wait"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        item = self._item()
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "armed")
        self.assertEqual(merge["mode"], "auto")
        self.assertEqual(merge["owner"], "github")
        self.assertEqual(merge["armed_head"], self.head_sha)
        self.assertGreater(item.next_retry_at, time.time() + 30)
        merges = self._trace_merges(trace)
        self.assertEqual(len(merges), 1)
        self.assertIn("--auto", merges[0])
        self.assertIn("--merge", merges[0])
        self.assertIn(f"--match-head-commit {self.head_sha}", merges[0])
        self.assertIn("armed", [step for step, _, _ in self._steps()])
        self.assertEqual(
            self.db.merge_lock_holder(), "", "an armed job releases its lock on the way out"
        )

    def test_queue_mode_arms_with_auto_and_emits_queue_event(self) -> None:
        stub, trace = self._arm_stub("gh-queue", rules=_QUEUE_RULES)
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        item = self._item()
        self.assertEqual(item.spec["merge"]["mode"], "queue")
        self.assertGreater(item.spec["merge"]["queue_wait_budget_s"], 0)
        self.assertGreater(item.spec["merge"]["queue_deadline_at"], time.time())
        merges = self._trace_merges(trace)
        self.assertEqual(len(merges), 1)
        self.assertIn("--auto", merges[0])
        self.assertIn("--merge", merges[0])
        self.assertIn(f"--match-head-commit {self.head_sha}", merges[0])
        events = self.db.list_recent_events(
            entity_type="pr", entity_id="1", event_type="pr.merge_queue_enqueued"
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["head_sha"], self.head_sha)

    def test_a_refused_arm_falls_back_and_merges(self) -> None:
        stub, trace = self._arm_stub(
            "gh-refuse", rules=_AUTO_RULES, refuse_auto=True
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        merges = self._trace_merges(trace)
        self.assertEqual(len(merges), 2, "the refused arm and the real merge")
        self.assertIn("--auto", merges[0])
        self.assertNotIn("--auto", merges[1])
        self.assertIn(
            ("armed", "refused"),
            [(step, status) for step, status, _ in self._steps()],
        )

    def test_no_rules_means_no_arm_and_todays_path_runs(self) -> None:
        trace = self.tmp / "gh-norules.trace"
        stub = _write_fake_gh(
            self.tmp / "gh-norules", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker, trace=trace,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        merges = self._trace_merges(trace)
        self.assertEqual(len(merges), 1)
        self.assertNotIn("--auto", merges[0])
        steps = self._steps()
        self.assertTrue(
            any(step == "armed" and status == "skipped" for step, status, _ in steps),
            steps,
        )

    def test_an_armed_pr_that_merged_finishes_without_rearming(self) -> None:
        self._seed_armed()
        stub, trace = self._arm_stub(
            "gh-armed-merged", rules=_AUTO_RULES, payload=self._payload(state="MERGED")
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            side_effect=AssertionError("a settled arm needs no gate"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        self.assertEqual(item.spec["merge"]["merge_commit"], "merge-sha-1")
        self.assertEqual(self._trace_merges(trace), [], "an armed PR is never re-armed or merged")

    def test_a_moved_head_disables_the_arm_and_falls_back(self) -> None:
        self._seed_armed(head_sha="0" * 40)
        stub, trace = self._arm_stub(
            "gh-moved",
            rules=_AUTO_RULES,
            payload=self._payload(autoMergeRequest={"enabledBy": {"login": "owner"}}),
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        merges = self._trace_merges(trace)
        self.assertTrue(merges)
        self.assertIn("--disable-auto", merges[0], "the stale arm is stopped first")
        self.assertFalse(
            any("--auto" in line and "--disable-auto" not in line for line in merges),
            "the fallback never re-arms",
        )

    def test_a_timeout_disables_the_arm_and_blocks_without_a_card(self) -> None:
        self._seed_armed(armed_at=time.time() - (31 * 60))
        stub, trace = self._arm_stub(
            "gh-timeout",
            rules=_AUTO_RULES,
            payload=self._payload(autoMergeRequest={"enabledBy": {"login": "owner"}}),
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn(
            "not merged within 30 minutes", item.spec["merge"]["blocked_reason"]
        )
        self.assertEqual(self._maintenance(), [], "a timeout is tooling, not agent work")
        self.assertTrue(any("--disable-auto" in line for line in self._trace_merges(trace)))

    def test_queue_mode_entered_poll_emits_entered_and_defers(self) -> None:
        self._seed_armed(mode="queue")
        stub, _trace = self._arm_stub(
            "gh-queue-entered",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(
                in_queue=True,
                entry_state="AWAITING_CHECKS",
                position=2,
                group_head="g" * 40,
                auto_merge=True,
            ),
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        merge = self._item().spec["merge"]
        self.assertEqual(merge["state"], "armed")
        self.assertEqual(merge["queue_state"], "queued")
        self.assertEqual(merge["queue_entered_head"], self.head_sha)
        self.assertEqual(merge["queue_group_head"], "g" * 40)
        entered = self.db.list_recent_events(
            entity_type="pr", entity_id="1", event_type="pr.merge_queue_entered"
        )
        self.assertEqual(len(entered), 1)
        self.assertEqual(entered[0].payload["head_sha"], self.head_sha)

    def test_queue_awaiting_admission_without_auto_merge_does_not_eject(self) -> None:
        self._seed_armed(mode="queue")
        stub, trace = self._arm_stub(
            "gh-queue-no-request",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="BEHIND"),
            queue_repo=_queue_repo(in_queue=False, auto_merge=False),
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        merge = self._item().spec["merge"]
        self.assertEqual(merge["state"], "armed")
        self.assertEqual(int(merge.get("queue_retries") or 0), 0)
        self.assertFalse(
            any("--disable-auto" in line for line in self._trace_merges(trace))
        )
        self.assertFalse(
            self.db.list_recent_events(
                entity_type="pr", entity_id="1", event_type="pr.merge_queue_ejected"
            )
        )

    def test_queue_removal_timeline_classifies_the_ejection(self) -> None:
        self._seed_armed(mode="queue")
        stub, _trace = self._arm_stub(
            "gh-queue-timeline-removed",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(in_queue=False, auto_merge=False),
            timeline=[
                {
                    "event": "removed_from_merge_queue",
                    "reason": "merge queue check failed",
                }
            ],
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        merge = self._item().spec["merge"]
        self.assertEqual(merge["queue_ejection_class"], "red")
        self.assertIn("merge queue check failed", merge["blocked_reason"])
        ejected = self.db.list_recent_events(
            entity_type="pr", entity_id="1", event_type="pr.merge_queue_ejected"
        )
        self.assertEqual(len(ejected), 1)

    def test_queue_ejection_conflict_re_prepares_and_re_arms(self) -> None:
        self._seed_armed(
            mode="queue",
            queue_entered_head=self.head_sha,
            queue_group_head="g" * 40,
        )
        stub, trace = self._arm_stub(
            "gh-queue-conflict",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="BEHIND"),
            queue_repo=_queue_repo(in_queue=False, auto_merge=False),
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            side_effect=AssertionError("a re-armed queue entry owns the check wait"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        item = self._item()
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "armed")
        self.assertEqual(merge["queue_ejections"], 1)
        self.assertEqual(merge["queue_ejection_class"], "conflict")
        self.assertEqual(merge["queue_retries"] if "queue_retries" in merge else 0, 0)
        ejected = self.db.list_recent_events(
            entity_type="pr", entity_id="1", event_type="pr.merge_queue_ejected"
        )
        self.assertEqual(len(ejected), 1)
        self.assertEqual(ejected[0].payload["class"], "conflict")
        merges = self._trace_merges(trace)
        self.assertTrue(any("--disable-auto" in line for line in merges))
        self.assertTrue(
            any("--merge" in line and "--auto" in line and "--disable-auto" not in line for line in merges)
        )

    def test_queue_ejection_flake_retries_bounded_then_opens_resolver_case(self) -> None:
        self._seed_armed(
            mode="queue",
            queue_entered_head=self.head_sha,
            queue_group_head="g" * 40,
            queue_retries=2,
        )
        stub, trace = self._arm_stub(
            "gh-queue-flake",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(in_queue=False, auto_merge=False),
            check_runs=[
                {
                    "name": "gate",
                    "status": "COMPLETED",
                    "conclusion": "CANCELLED",
                }
            ],
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["queue_state"], "exhausted")
        self.assertTrue(merge["queue_resolver_case"])
        self.assertIn("PR stays open", merge["blocked_reason"])
        cases = [
            row for row in self.db.list_items()
            if row.id == merge["queue_resolver_case"]
        ]
        self.assertEqual(len(cases), 1)
        self.assertEqual(
            cases[0].spec.get("resolver_case", {}).get("family"),
            "merge_queue_ejection",
        )
        self.assertEqual(self.db.list_pull_requests(), [])
        self.assertFalse(
            any("pr merge 1 --merge --auto" in line for line in self._trace_merges(trace)),
            "exhausted flake never re-arms; it leaves the PR open",
        )

    def test_queue_ejection_red_blocks_with_a_repair_card(self) -> None:
        self._seed_armed(
            mode="queue",
            queue_entered_head=self.head_sha,
            queue_group_head="g" * 40,
        )
        stub, trace = self._arm_stub(
            "gh-queue-red",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(in_queue=False, auto_merge=False),
            check_runs=[
                {
                    "name": "gate",
                    "status": "COMPLETED",
                    "conclusion": "FAILURE",
                }
            ],
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["queue_ejection_class"], "red")
        self.assertTrue(merge["fix_item_id"])
        fix = self.db.get_item(merge["fix_item_id"])
        self.assertIsNotNone(fix)
        self.assertEqual(fix.spec["merge_fix"]["head_sha"], self.head_sha)
        self.assertIn("merge queue check", merge["blocked_reason"])
        self.assertTrue(any("--disable-auto" in line for line in self._trace_merges(trace)))
        self.assertEqual(self.db.list_pull_requests(), [])

    def test_queue_ejection_flake_retry_defers_then_rearms_same_head(self) -> None:
        main_sha = _git(self.bare, "rev-parse", "refs/heads/main")
        self._seed_armed(
            mode="queue",
            queue_entered_head=self.head_sha,
            queue_group_head="g" * 40,
            gated_base=main_sha,
        )
        stub, trace = self._arm_stub(
            "gh-queue-flake-retry",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(in_queue=False, auto_merge=False),
            check_runs=[
                {
                    "name": "gate",
                    "status": "COMPLETED",
                    "conclusion": "TIMED_OUT",
                }
            ],
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        item = self._item()
        self.assertIsNot(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["state"], "queued")
        self.assertEqual(merge["queue_retries"], 1)
        self.assertEqual(merge["queue_rearm_head"], self.head_sha)
        self.assertGreater(item.next_retry_at, time.time() + 60)
        self.assertEqual(self._maintenance(), [])
        self.assertFalse(any("--auto" in line for line in self._trace_merges(trace)))

        # The retry re-arms the same gated head without re-running the gate.
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            side_effect=AssertionError("same-head flake retry must not re-gate"),
        ):
            retry = run_merge_stage(
                self.db, self._cfg(stub), self._item(), actor="test"
            )
        self.assertTrue(retry.ok)
        self.assertTrue(retry.deferred)
        rearmed = self._item().spec["merge"]
        self.assertEqual(rearmed["state"], "armed")
        self.assertEqual(rearmed["armed_head"], self.head_sha)
        self.assertEqual(rearmed["queue_retries"], 1)
        self.assertTrue(any("--auto" in line for line in self._trace_merges(trace)))
        rearm_events = self.db.list_recent_events(
            entity_type="pr", entity_id="1", event_type="pr.merge_queue_rearmed"
        )
        self.assertEqual(len(rearm_events), 1)

    def test_queue_wait_deadline_rebases_when_measured_drain_drifts(self) -> None:
        now = time.time()
        self._seed_armed(
            mode="queue",
            armed_at=now,
            queue_entered_head=self.head_sha,
            queue_group_head="g" * 40,
            queue_wait_budget_s=100,
            queue_depth=20,
            queue_deadline_at=now + 10,
        )
        stub, _trace = self._arm_stub(
            "gh-queue-drift",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(in_queue=True, auto_merge=True),
            workflow_runs=[
                {
                    "run_started_at": "2026-12-19T00:00:00Z",
                    "updated_at": "2026-12-19T00:10:00Z",
                }
            ],
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        merge = self._item().spec["merge"]
        self.assertEqual(merge["queue_group_seconds"], 600)
        self.assertGreater(merge["queue_wait_budget_s"], 100)
        self.assertGreater(merge["queue_deadline_at"], now + 600)
        rebased = self.db.list_recent_events(
            entity_type="pr", entity_id="1", event_type="pr.merge_queue_wait_rebased"
        )
        self.assertEqual(len(rebased), 1)
        self.assertEqual(rebased[0].payload["group_seconds"], 600)

    def test_queue_wait_timeout_dequeues_and_defers_retry(self) -> None:
        now = time.time()
        self._seed_armed(
            mode="queue",
            armed_at=now - 4000,
            queue_entered_head=self.head_sha,
            queue_group_head="g" * 40,
            queue_wait_budget_s=3720,
            queue_depth=20,
            queue_deadline_at=now - 10,
            queue_pr_id="PR_node_1",
        )
        stub, trace = self._arm_stub(
            "gh-queue-timeout",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN"),
            queue_repo=_queue_repo(in_queue=True, auto_merge=True),
            workflow_runs=[],
        )
        outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        item = self._item()
        merge = item.spec["merge"]
        self.assertEqual(merge["queue_state"], "ejected")
        self.assertEqual(merge["queue_ejection_class"], "timeout")
        self.assertEqual(merge["queue_retries"], 1)
        self.assertEqual(merge["state"], "queued")
        merges = self._trace_merges(trace)
        self.assertTrue(any("--disable-auto" in line for line in merges))
        graphql = trace.read_text(encoding="utf-8")
        self.assertIn("dequeuePullRequest", graphql)

    def test_fast_path_skips_a_queue_base(self) -> None:
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        fake = _write_fake_gh(
            self.tmp / "gh-fast-queue",
            self._fast_payload(),
            bare=self.bare,
            branch="autofactory/item-1",
            marker=self.marker,
            rules=_QUEUE_RULES,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            side_effect=AssertionError("a queue arm owns the check wait"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.deferred)
        self.assertEqual(self._item().spec["merge"]["state"], "armed")
        self.assertTrue(
            any(
                step == "fast_path" and "requires the merge queue" in detail
                for step, _, detail in self._steps()
            ),
            self._steps(),
        )

    def test_a_pr_armed_by_someone_else_blocks(self) -> None:
        stub = _write_fake_gh(
            self.tmp / "gh-foreign",
            self._payload(autoMergeRequest={"enabledBy": {"login": "someone"}}),
            bare=self.bare,
            branch="autofactory/item-1",
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            side_effect=AssertionError("no gate under a foreign arm"),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("already has auto-merge set", item.spec["merge"]["blocked_reason"])
        self.assertEqual(self._maintenance(), [])

    def test_a_second_auto_arm_waits_for_the_first(self) -> None:
        self.db.create_item(
            kind="merge_pr",
            title="Merge PR #99 — other",
            item_id="item-merge-pr-99",
            track="support",
            source="maintenance",
            stage="backlog",
            status="queued",
            pr_url="https://github.com/example/repo/pull/99",
            pr_branch="autofactory/other",
            spec={
                "merge": {
                    "pr_number": 99,
                    "state": "armed",
                    "mode": "auto",
                    "armed_head": "1" * 40,
                }
            },
            actor="test",
        )
        stub, trace = self._arm_stub("gh-second", rules=_AUTO_RULES)
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        merges = self._trace_merges(trace)
        self.assertFalse(any("--auto" in line for line in merges))
        self.assertTrue(
            any(
                step == "armed" and "one arm at a time" in detail
                for step, _, detail in self._steps()
            ),
            self._steps(),
        )

    def test_retiring_an_armed_job_stops_the_arm(self) -> None:
        self._seed_armed()
        stub, trace = self._arm_stub("gh-retire", rules=_AUTO_RULES)
        note = retire_armed_item(
            self.db, self._item(), gh_bin=str(stub), repo_dir=self.repo, actor="test"
        )

        self.assertIn("stopped", note)
        self.assertEqual(self._item().spec["merge"]["state"], "cancelled")
        self.assertTrue(any("--disable-auto" in line for line in self._trace_merges(trace)))

    def test_retiring_a_queued_job_dequeues_it(self) -> None:
        self._seed_armed(
            mode="queue", queue_pr_id="PR_node_1", queue_entered_head=self.head_sha
        )
        stub, trace = self._arm_stub(
            "gh-retire-queue",
            rules=_QUEUE_RULES,
            queue_repo=_queue_repo(in_queue=True, auto_merge=True),
        )
        note = retire_armed_item(
            self.db, self._item(), gh_bin=str(stub), repo_dir=self.repo, actor="test"
        )
        self.assertIn("stopped", note)
        self.assertEqual(self._item().spec["merge"]["state"], "cancelled")
        lines = trace.read_text(encoding="utf-8")
        self.assertIn("--disable-auto", lines)
        self.assertIn("dequeuePullRequest", lines)

    def test_admit_queue_open_after_enqueue_arms_instead_of_merged(self) -> None:
        from autofactory.pipeline.merge import _admit

        main_sha = _git(self.bare, "rev-parse", "refs/heads/main")
        stub, trace = self._arm_stub(
            "gh-admit-queue",
            rules=_QUEUE_RULES,
            payload=self._payload(mergeStateStatus="CLEAN", mergeCommit=None),
            queue_repo=_queue_repo(in_queue=True, auto_merge=True),
        )
        item = self._item()
        merge = {
            **item.spec["merge"],
            "state": "running",
            "head_sha": self.head_sha,
            "head_branch": "autofactory/item-1",
            "gated_base": main_sha,
            "pr_url": self.pr_url,
        }
        item = self.db.update_item(
            item.id, expected_version=item.version,
            spec={**item.spec, "merge": merge}, actor="test",
        )
        admitted = _admit(
            self.db,
            self._cfg(stub),
            item,
            merge,
            pr_number=1,
            head_sha=self.head_sha,
            ci_urls=[],
            actor="test",
        )
        self.assertIsNotNone(admitted.outcome)
        self.assertTrue(admitted.outcome.deferred)
        fresh = self._item()
        self.assertIsNot(fresh.status, ItemStatus.DONE)
        spec = fresh.spec["merge"]
        self.assertEqual(spec["state"], "armed")
        self.assertEqual(spec["mode"], "queue")
        self.assertEqual(spec["armed_head"], self.head_sha)
        self.assertNotEqual(spec.get("merge_commit"), "merged")
        lines = [line for line in self._trace_merges(trace) if "--auto" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("--match-head-commit " + self.head_sha, lines[0])
        events = self.db.list_recent_events(
            entity_type="pr", entity_id="1",
            event_type="pr.merge_queue_enqueued",
        )
        self.assertEqual(len(events), 1)

    def test_own_retained_queue_arm_is_stopped_then_rearmed(self) -> None:
        from autofactory.pipeline.merge import _arm_github_merge

        self._seed_armed(
            mode="queue",
            queue_retries=1,
            queue_pr_id="PR_node_1",
            queue_entered_head=self.head_sha,
        )
        stub, trace = self._arm_stub(
            "gh-own-queue",
            rules=_QUEUE_RULES,
            payload=self._payload(
                autoMergeRequest={"enabledBy": {"login": "autofactory"}}
            ),
            queue_repo=_queue_repo(in_queue=True, auto_merge=True),
        )
        item = self._item()
        outcome = _arm_github_merge(
            self.db,
            item,
            item.spec["merge"],
            gh_bin=str(stub),
            base="main",
            repo_dir=self.repo,
            pr_number=1,
            head_sha=self.head_sha,
            cfg=self._cfg(stub),
            actor="test",
        )
        self.assertIsNotNone(outcome)
        self.assertTrue(outcome.deferred)
        item = self._item()
        self.assertEqual(item.spec["merge"]["state"], "armed")
        self.assertEqual(item.spec["merge"]["owner"], "github")
        lines = trace.read_text(encoding="utf-8")
        self.assertIn("--disable-auto", lines)
        self.assertIn("dequeuePullRequest", lines)
        self.assertIn("--auto", lines)
        self.assertNotIn("already has auto-merge set", item.spec["merge"].get("blocked_reason", ""))

    def test_already_red_checks_are_not_armed(self) -> None:
        stub, trace = self._arm_stub(
            "gh-red",
            rules=_AUTO_RULES,
            payload=self._payload(
                statusCheckRollup=[
                    {"__typename": "CheckRun", "name": "gate",
                     "status": "COMPLETED", "conclusion": "FAILURE"},
                ]
            ),
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("red", "gate failed", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(stub), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("CI is not green", item.spec["merge"]["blocked_reason"])
        self.assertEqual(self._trace_merges(trace), [], "a red PR is never armed")
        self.assertEqual(len(self._maintenance()), 1, "the red check keeps its repair card")

    def test_the_heartbeat_renews_the_lock_through_a_slow_gate(self) -> None:
        fake = _write_fake_gh(
            self.tmp / "gh-slow", self._payload(), bare=self.bare,
            branch="autofactory/item-1",
        )
        probe: dict[str, float] = {}

        def slow_gate(_tree) -> tuple[bool, str]:
            time.sleep(2.6)
            row = self.db._conn().execute(
                "SELECT expires_at FROM merge_lock WHERE id = 1"
            ).fetchone()
            probe["expires_at"] = float(row[0])
            probe["probe_at"] = time.time()
            return True, ""

        with mock.patch.multiple(
            "autofactory.db", MERGE_LOCK_TTL_S=2.0
        ), mock.patch.multiple(
            "autofactory.pipeline.merge", MERGE_LOCK_HEARTBEAT_S=0.3
        ), mock.patch(
            "autofactory.pipeline.merge._run_local_gate", side_effect=slow_gate
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks",
            return_value=("green", "all checks green", []),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        self.assertIs(self._item().status, ItemStatus.DONE)
        self.assertGreater(
            float(probe["expires_at"]),
            probe["probe_at"] + 0.5,
            "the heartbeat renewed the lease inside the gate",
        )
        self.assertEqual(self.db.merge_lock_holder(), "", "the lock is released after the merge")

    def test_a_failed_heartbeat_start_aborts_the_merge(self) -> None:
        fake = _write_fake_gh(
            self.tmp / "gh-nobeat", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch.object(
            _MergeLockHeartbeat, "start", side_effect=RuntimeError("can't start new thread")
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("heartbeat could not start", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists(), "no merge runs without its renewal")
        self.assertEqual(self.db.merge_lock_holder(), "", "the lock is released")
        self.assertEqual(self._maintenance(), [], "a start failure is tooling, not agent work")

    def test_check_rollup_classifier(self) -> None:
        self.assertEqual(_rollup_verdict([])[0], "pending")

        self.assertEqual(
            _rollup_verdict([{"__typename": "CheckRun", "status": "COMPLETED",
                              "conclusion": "SUCCESS"}])[0],
            "green",
        )
        self.assertEqual(
            _rollup_verdict([{"__typename": "CheckRun", "status": "IN_PROGRESS"}])[0],
            "pending",
        )
        self.assertEqual(
            _rollup_verdict([{"__typename": "CheckRun", "status": "COMPLETED",
                              "conclusion": "SKIPPED"}])[0],
            "green",
        )
        self.assertEqual(
            _rollup_verdict([{"__typename": "StatusContext", "state": "FAILURE"}])[0],
            "red",
        )
        self.assertEqual(
            _rollup_verdict([
                {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"},
            ])[0],
            "red",
        )


    def test_gate_rerun_flake_blocks_without_a_repair_card(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-flake", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        gate = mock.Mock(
            side_effect=[
                (False, "autofactory suite failed (rc=1):\nFAIL: tests.test_x"),
                (True, ""),
            ]
        )
        with mock.patch("autofactory.pipeline.merge._run_local_gate", gate):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["blocker"]["class"], "flake")
        self.assertEqual(merge["blocker"]["source"], "local_gate")
        self.assertEqual(merge["blocker"]["attempts"], 2)
        self.assertEqual(merge["fix_item_id"], "")
        self.assertEqual(self._maintenance(), [])
        self.assertEqual(gate.call_count, 2)

    def test_enospc_gate_is_infra_and_never_creates_a_card(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-infra", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            return_value=(False, "bwrap: No space left on device"),
        ) as gate:
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["blocker"]["class"], "infra")
        self.assertEqual(merge["blocker"]["attempts"], 1)
        self.assertEqual(merge["fix_item_id"], "")
        self.assertEqual(self._maintenance(), [])
        self.assertEqual(gate.call_count, 1)
        self.assertFalse(self.marker.exists())

    def test_conservation_failure_creates_gate_policy_card(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh-policy", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        detail = "push-gate failed (rc=1): recipe conservation would be violated by new recipe"
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate",
            return_value=(False, detail),
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
        self.assertTrue(outcome.ok)
        item = self._item()
        self.assertIs(item.status, ItemStatus.BLOCKED)
        merge = item.spec["merge"]
        self.assertEqual(merge["blocker"]["class"], "gate_policy")
        self.assertEqual(merge["blocker"]["source"], "local_gate")
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0].id, merge["fix_item_id"])
        self.assertIn("ranked retirement", fixes[0].title)
        self.assertIn("conservation", fixes[0].spec["merge_fix"]["output"])
        self.assertEqual(fixes[0].spec["merge_fix"]["blocker_class"], "gate_policy")

    def test_merge_finalizes_awaiting_merge_owner(self) -> None:
        owner = next(
            item for item in self.db.list_items() if item.kind is ItemKind.MODEL
        )
        landing = {
            "state": "awaiting_merge",
            "pr_number": 1,
            "pr_url": self.pr_url,
            "head_sha": self.head_sha,
        }
        owner = self.db.update_item(
            owner.id,
            expected_version=owner.version,
            actor="test",
            spec={**(owner.spec or {}), "landing": landing},
        )
        owner = self.db.reassess_item(
            owner.id,
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.AWAITING_MERGE,
            reason="published PR awaits merge",
        )
        self._rebranch_with("recipes/explore/fast-arm.yaml", "arm: fast\n")
        self._advance_main(path="recipes/other/main-only.yaml", content="other: 1\n")
        fake = _write_fake_gh(
            self.tmp / "gh-landing", self._fast_payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
        self.assertTrue(outcome.ok)
        self.assertTrue(self.marker.exists())
        updated = self.db.get_item(owner.id)
        assert updated is not None
        self.assertIs(updated.stage, Stage.DONE)
        self.assertIs(updated.status, ItemStatus.DONE)
        self.assertTrue(updated.shipped_at)
        self.assertEqual(updated.spec["landing"]["state"], "merged")
        self.assertEqual(updated.spec["landing"]["pr_number"], 1)

    def test_closed_unmerged_reverts_awaiting_merge_landing(self) -> None:
        from autofactory.scheduler import reconcile_landing_state

        owner = next(
            item for item in self.db.list_items() if item.kind is ItemKind.MODEL
        )
        owner = self.db.update_item(
            owner.id,
            expected_version=owner.version,
            actor="test",
            spec={
                **(owner.spec or {}),
                "landing": {
                    "state": "awaiting_merge",
                    "pr_number": 1,
                    "pr_url": self.pr_url,
                },
            },
        )
        owner = self.db.reassess_item(
            owner.id,
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.AWAITING_MERGE,
            reason="published PR awaits merge",
        )
        self.db.upsert_pull_request_state(
            "example/repo",
            1,
            state="closed",
            head_branch=owner.pr_branch,
            head_sha=self.head_sha,
            item_id=owner.id,
        )
        report = reconcile_landing_state(self.db)
        self.assertEqual(report["unlanded"][0]["item_id"], owner.id)
        updated = self.db.get_item(owner.id)
        assert updated is not None
        self.assertIs(updated.status, ItemStatus.AWAITING_MERGE)
        self.assertEqual(updated.shipped_at, "")
        self.assertEqual(updated.spec["landing"]["state"], "unlanded")
        self.assertTrue(updated.spec["landing"]["needs_recovery"])


class MergeLockSafetyTests(unittest.TestCase):
    """Merge-lock holder signatures: takeover, live-holder protection, renewal."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "lock.db"
        self.db = FactoryDB(self.path)
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _force(self, **columns) -> None:
        assignments = ", ".join(f"{name} = ?" for name in columns)
        self.db._conn().execute(
            f"UPDATE merge_lock SET {assignments} WHERE id = 1",
            tuple(columns.values()),
        )

    def _lock_events(self, event_type: str) -> list:
        return [
            event
            for event in self.db.list_events(entity_type="merge_queue", entity_id="lock")
            if event.event_type == event_type
        ]

    def _live_signature(self) -> str:
        signature = _process_signature()
        self.assertTrue(signature, "the test host must expose a process signature")
        return signature

    def _dead_signature(self) -> str:
        """This pid with a wrong start time: a reused pid must not pass as live."""
        pid, boot, _start = self._live_signature().split(":", 2)
        return f"{pid}:{boot}:1"

    def test_an_expired_empty_signature_row_is_taken_over_only_after_expiry(self) -> None:
        self.assertTrue(self.db.acquire_merge_lock("a", ttl_s=60, now=1000.0))
        self._force(holder_proc="")
        self.assertFalse(
            self.db.acquire_merge_lock("b", ttl_s=60, now=1030.0),
            "a legacy row keeps its TTL",
        )
        self.assertEqual(self.db.merge_lock_holder(now=1030.0), "a")
        self.assertTrue(self.db.acquire_merge_lock("b", ttl_s=60, now=1061.0))
        taken = self._lock_events("merge.lock_taken_over")
        self.assertEqual(len(taken), 1)
        self.assertEqual(taken[0].payload["prior_holder"], "a")
        self.assertEqual(taken[0].payload["prior_proc"], "")
        self.assertEqual(taken[0].payload["reason"], "expired")
        self.assertFalse(self.db.release_merge_lock("a"), "the prior holder cannot release")
        self.assertTrue(self.db.release_merge_lock("b"))
        self.assertEqual(self.db.merge_lock_holder(now=1061.0), "")

    def test_a_dead_holders_unexpired_lock_is_taken_over_once(self) -> None:
        self.assertTrue(self.db.acquire_merge_lock("a", ttl_s=600, now=1000.0))
        self._force(holder_proc=self._dead_signature())
        self.assertTrue(self.db.acquire_merge_lock("b", ttl_s=600, now=1010.0))
        taken = self._lock_events("merge.lock_taken_over")
        self.assertEqual(len(taken), 1)
        self.assertEqual(taken[0].payload["reason"], "dead-holder")
        self.assertEqual(taken[0].payload["prior_holder"], "a")
        self.assertFalse(
            self.db.acquire_merge_lock("c", ttl_s=600, now=1011.0),
            "only one contender wins; the winner's signature is live",
        )
        self.assertEqual(self.db.merge_lock_holder(now=1011.0), "b")

    def test_a_live_holder_is_not_stolen_even_past_its_ttl(self) -> None:
        self.assertTrue(self.db.acquire_merge_lock("a", ttl_s=60, now=1000.0))
        self.assertFalse(self.db.acquire_merge_lock("b", ttl_s=60, now=9999.0))
        self.assertEqual(self.db.merge_lock_holder(now=9999.0), "a")
        self.assertTrue(self.db.acquire_merge_lock("a", ttl_s=60, now=9999.0))
        self.assertEqual(len(self._lock_events("merge.lock_acquired")), 1, "renewal is quiet")
        self.assertTrue(self.db.release_merge_lock("a"))
        self.assertTrue(self.db.acquire_merge_lock("b", ttl_s=60, now=9999.0))

    def test_signature_liveness_reads_zombies_and_pid_reuse_as_dead(self) -> None:
        live = self._live_signature()
        pid, boot, start = live.split(":", 2)
        self.assertIs(_signature_is_live(live), True)
        self.assertIsNone(_signature_is_live(""))
        self.assertIsNone(_signature_is_live("garbage"))
        self.assertIs(_signature_is_live(f"{pid}:{boot}:1"), False, "pid reuse")
        self.assertIs(_signature_is_live(f"{pid}:other-{boot}:{start}"), False, "other boot")
        self.assertIs(_signature_is_live(f"999999:{boot}:{start}"), False, "gone pid")
        zombie = subprocess.Popen(["/bin/true"])
        try:
            zombie_signature = _process_signature(zombie.pid)
            time.sleep(0.3)
            stat = Path(f"/proc/{zombie.pid}/stat").read_text(
                encoding="ascii", errors="replace"
            )
            self.assertEqual(stat.rpartition(")")[2].split()[0], "Z")
            self.assertIs(_signature_is_live(zombie_signature), False, "a zombie is dead")
        finally:
            zombie.wait()

    def test_the_heartbeat_renews_past_a_short_ttl(self) -> None:
        # The lease floors at one second, so the TTL is one second and the wait
        # is more than twice it: only a renewal keeps the expiry in the future.
        self.assertTrue(self.db.acquire_merge_lock("merge:x", ttl_s=1.0))
        beat = _MergeLockHeartbeat(
            self.db, "merge:x", actor="test", interval_s=0.2, ttl_s=1.0
        )
        beat.start()
        try:
            time.sleep(2.3)
            self.assertFalse(beat.lost.is_set())
            self.assertEqual(self.db.merge_lock_holder(), "merge:x")
            row = self.db._conn().execute(
                "SELECT expires_at FROM merge_lock WHERE id = 1"
            ).fetchone()
            self.assertGreater(
                float(row[0]), time.time() + 0.5, "the lease was renewed past its TTL"
            )
        finally:
            beat.stop()
        self.assertTrue(self.db.release_merge_lock("merge:x"))

    def test_without_renewal_a_legacy_row_expires(self) -> None:
        self.assertTrue(self.db.acquire_merge_lock("merge:y", ttl_s=1.0))
        self._force(holder_proc="")
        time.sleep(1.2)
        self.assertEqual(self.db.merge_lock_holder(), "")
        self.assertTrue(
            self.db.acquire_merge_lock("contender", ttl_s=1.0), "expiry frees a legacy row"
        )


if __name__ == "__main__":
    unittest.main()
