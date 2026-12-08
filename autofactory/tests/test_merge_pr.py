"""Tests for the deterministic PR-merge executor (pipeline/merge.py).

A real local git remote stands in for GitHub; ``gh`` is a stub whose ``pr view``
reports the fixture branch tip, so a push is visible to the next view. Every
multi-step scenario the operator's Merge button must survive, plus the check
rollup classifier that decides green/red/pending.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory.config import GitHubConfig
from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.pipeline.merge import _rollup_verdict, run_merge_stage
from tests.test_workspace import _git, _init_bare_and_source


def _write_fake_gh(
    path: Path,
    payload: dict,
    *,
    bare: Path | None = None,
    branch: str = "",
    marker: Path | None = None,
    merge_rc: int = 0,
) -> Path:
    """Python gh stub: `pr view` prints ``payload``; `pr merge` records the call."""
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
        f"payload = {payload!r}\n"
        "args = sys.argv[1:]\n"
        "available = frozenset(\n"
        '    "additions assignees author autoMergeRequest baseRefName baseRefOid body "\n'
        '    "changedFiles closed closedAt closingIssuesReferences comments commits "\n'
        '    "createdAt deletions files fullDatabaseId headRefName headRefOid "\n'
        '    "headRepository headRepositoryOwner id isCrossRepository isDraft labels "\n'
        '    "latestReviews maintainerCanModify mergeCommit mergeStateStatus mergeable "\n'
        '    "mergedAt mergedBy milestone number potentialMergeCommit projectCards "\n'
        '    "projectItems reactionGroups reviewDecision reviewRequests reviews state "\n'
        '    "statusCheckRollup title updatedAt url".split()\n'
        ")\n"
        'if args[:2] == ["pr", "view"]:\n'
        '    if "--json" in args:\n'
        '        listed = args[args.index("--json") + 1]\n'
        '        for name in listed.split(","):\n'
        "            if name and name not in available:\n"
        "                print('Unknown JSON field: \"' + name + '\"', file=sys.stderr)\n"
        "                sys.exit(1)\n"
        f"{head_line}"
        "    print(json.dumps(payload))\n"
        "    sys.exit(0)\n"
        'if args[:2] == ["pr", "merge"]:\n'
        f"{marker_line}"
        f"    sys.exit({merge_rc})\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class MergePrTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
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
            "headRepositoryOwner": {"login": "example"},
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
        self.assertEqual(merge["fix_item_id"], "item-merge-fix-pr-1")
        fixes = self._maintenance()
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0].title, "Rebase PR #1")
        self.assertEqual(fixes[0].spec["merge_fix"]["paths"], ["README.md"])
        self.assertTrue(fixes[0].spec["merge_fix"]["output"])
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
        # gh no longer reports the base repository; the origin remote is the anchor.
        fake = _write_fake_gh(
            self.tmp / "gh",
            self._payload(
                isCrossRepository=False,
                headRepository={"nameWithOwner": "someone/fork"},
                headRepositoryOwner={"login": "someone"},
            ),
            marker=self.marker,
        )
        with mock.patch(
            "autofactory.pipeline.merge._origin_slug", return_value="example/repo"
        ):
            outcome = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")

        item = self._item()
        self.assertTrue(outcome.ok)
        self.assertIs(item.status, ItemStatus.BLOCKED)
        self.assertIn("fork", item.spec["merge"]["blocked_reason"])
        self.assertIn("someone/fork", item.spec["merge"]["blocked_reason"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._maintenance(), [], "a fork is not a technical fix")

    def test_requeued_blocked_item_reruns_and_merges(self) -> None:
        self._advance_main()
        fake = _write_fake_gh(
            self.tmp / "gh", self._payload(), bare=self.bare,
            branch="autofactory/item-1", marker=self.marker,
        )
        red = ("red", "gate: build failed", ["https://ci/run/9"])
        green = ("green", "all checks green", ["https://ci/run/10"])
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", return_value=(True, "")
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", side_effect=[red, green]
        ):
            first = run_merge_stage(self.db, self._cfg(fake), self.running, actor="test")
            blocked = self._item()
            self.assertIs(blocked.status, ItemStatus.BLOCKED)
            self.assertEqual(blocked.spec["merge"]["state"], "blocked")
            # A rerun on the still-blocked item is a no-op: exactly one fix item.
            noop = run_merge_stage(self.db, self._cfg(fake), blocked, actor="test")
            self.assertEqual(noop.exec_status, "blocked")
            self.assertEqual(len(self._maintenance()), 1)
            # Retry now: the API requeues (BLOCKED -> QUEUED), the scheduler
            # dispatches (QUEUED -> RUNNING); the stale spec must not suppress it.
            self.db.transition_item(
                self.job_id,
                to_status=ItemStatus.QUEUED,
                expected_version=self._item().version,
                actor="operator",
            )
            requeued = self.db.transition_item(
                self.job_id,
                to_status=ItemStatus.RUNNING,
                expected_status=ItemStatus.QUEUED,
                actor="scheduler",
            )
            second = run_merge_stage(self.db, self._cfg(fake), requeued, actor="test")

        item = self._item()
        self.assertTrue(first.ok)
        self.assertTrue(second.ok)
        self.assertIs(item.stage, Stage.DONE)
        self.assertIs(item.status, ItemStatus.DONE)
        self.assertEqual(item.spec["merge"]["state"], "merged")
        self.assertTrue(self.marker.exists(), "the requeued run merges on green checks")
        self.assertEqual(len(self._maintenance()), 1)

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


if __name__ == "__main__":
    unittest.main()
