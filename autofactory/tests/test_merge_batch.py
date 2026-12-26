"""Tests for intelligent merge-queue batching (pipeline/merge_batch.py)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory.config import GitHubConfig, MergeBatchConfig
from autofactory.db import FactoryDB
from autofactory.models import ItemStatus, Stage
from autofactory.pipeline import merge as merge_mod
from autofactory.pipeline import merge_batch
from autofactory.pipeline.merge import run_merge_stage
from tests.test_workspace import _git, _init_bare_and_source

_GATE_RULES = {
    "type": "required_status_checks",
    "parameters": {"required_status_checks": [{"context": "gate"}]},
}


def _write_multi_gh(path: Path, fixture_path: Path) -> Path:
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, re, subprocess, sys\n"
        f"FIXTURE = {str(fixture_path)!r}\n"
        "fixture = json.load(open(FIXTURE, encoding='utf-8'))\n"
        "args = sys.argv[1:]\n"
        "prs = fixture.get('prs') or {}\n"
        "bare = str(fixture['bare'])\n"
        "trace = str(fixture['trace'])\n"
        "def record(line):\n"
        "    with open(trace, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(line + '\\n')\n"
        "def tip(branch):\n"
        "    proc = subprocess.run(['git', '--git-dir', bare, 'rev-parse', "
        "'refs/heads/' + branch], capture_output=True, text=True)\n"
        "    return proc.stdout.strip() if proc.returncode == 0 else ''\n"
        "def repo_obj():\n"
        "    entries = fixture.get('queue_entries') or []\n"
        "    nodes = []\n"
        "    for number, pr in sorted(prs.items(), key=lambda kv: int(kv[0])):\n"
        "        nodes.append({'number': int(number), 'isInMergeQueue': bool(pr.get('in_queue')), "
        "'headRefOid': tip(pr['branch']), "
        "'autoMergeRequest': ({'enabledAt': 'x'} if pr.get('auto') else None)})\n"
        "    return {'pullRequests': {'nodes': nodes}, "
        "'mergeQueue': {'configuration': fixture.get('queue_config') or {}, "
        "'entries': {'nodes': entries}}}\n"
        "if args[:2] == ['pr', 'view']:\n"
        "    number = int(args[2])\n"
        "    pr = prs.get(str(number)) or {}\n"
        "    state = pr.get('state', 'OPEN')\n"
        "    rollup = pr.get('rollup')\n"
        "    if rollup is None:\n"
        "        rollup = [{'__typename': 'CheckRun', 'name': 'gate', "
        "'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]\n"
        "    payload = {\n"
        "        'state': state,\n"
        "        'url': 'https://github.com/example/repo/pull/%d' % number,\n"
        "        'baseRefName': 'main',\n"
        "        'baseRefOid': tip('main'),\n"
        "        'headRefName': pr.get('branch', ''),\n"
        "        'headRefOid': tip(pr.get('branch', '')),\n"
        "        'isDraft': bool(pr.get('draft', False)),\n"
        "        'isCrossRepository': bool(pr.get('fork', False)),\n"
        "        'headRepository': {'nameWithOwner': "
        "('fork/repo' if pr.get('fork') else 'example/repo')},\n"
        "        'headRepositoryOwner': {'login': "
        "('someone' if pr.get('fork') else 'example')},\n"
        "        'mergeable': pr.get('mergeable', 'MERGEABLE'),\n"
        "        'mergeStateStatus': pr.get('merge_state', 'CLEAN'),\n"
        "        'autoMergeRequest': ({'enabledBy': {'login': 'autofactory'}} "
        "if pr.get('auto') else None),\n"
        "        'statusCheckRollup': rollup,\n"
        "        'body': pr.get('body', ''),\n"
        "        'mergeCommit': ({'oid': pr.get('merge_oid') or ('merge-%d' % number)} "
        "if state == 'MERGED' else None),\n"
        "    }\n"
        "    if state == 'MERGED' and pr.get('merge_oid') == '':\n"
        "        payload['mergeCommit'] = None\n"
        "    print(json.dumps(payload))\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['pr', 'merge']:\n"
        "    number = int(args[2])\n"
        "    record('pr merge ' + ' '.join(args[2:]))\n"
        "    if '--auto' in args and (fixture.get('refuse_auto') "
        "or number in (fixture.get('refuse_pr') or [])):\n"
        "        print('auto merge refused for PR %d' % number, file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    sys.exit(0)\n"
        "if args[:2] == ['api', 'graphql']:\n"
        "    query = ' '.join(a for a in args if a.startswith('query='))\n"
        "    if fixture.get('graphql_fail'):\n"
        "        print('graphql down', file=sys.stderr)\n"
        "        sys.exit(1)\n"
        "    if 'dequeuePullRequest' in query:\n"
        "        record('graphql ' + query)\n"
        "        print(json.dumps({'data': {'dequeuePullRequest': "
        "{'mergeQueueEntry': {'id': 'E'}}}}))\n"
        "        sys.exit(0)\n"
        "    match = re.search(r'pullRequest\\(number:(\\d+)\\)', query)\n"
        "    if match:\n"
        "        number = int(match.group(1))\n"
        "        pr = prs.get(str(number)) or {}\n"
        "        entry = pr.get('entry')\n"
        "        if pr.get('in_queue') and entry is None:\n"
        "            entry = {'state': pr.get('entry_state', 'AWAITING_CHECKS'), "
        "'position': pr.get('position', 1), 'enqueuedAt': '2026-12-19T00:00:00Z', "
        "'solo': False, 'headCommit': {'oid': pr.get('group_head', 'g' * 40)}, "
        "'baseCommit': {'oid': tip('main')}}\n"
        "        repo = repo_obj()\n"
        "        repo['pullRequest'] = {'id': 'PR_node_%d' % number, "
        "'isInMergeQueue': bool(pr.get('in_queue')), "
        "'headRefOid': tip(pr.get('branch', '')), "
        "'autoMergeRequest': ({'enabledAt': 'x'} if pr.get('auto') else None), "
        "'mergeQueueEntry': entry}\n"
        "        print(json.dumps({'data': {'repository': repo}}))\n"
        "        sys.exit(0)\n"
        "    print(json.dumps({'data': {'repository': repo_obj()}}))\n"
        "    sys.exit(0)\n"
        "if args[:1] == ['api']:\n"
        "    endpoint = args[1] if len(args) > 1 else ''\n"
        "    if '/rules/branches/' in endpoint:\n"
        "        if fixture.get('rules') is None:\n"
        "            print('rules unreadable', file=sys.stderr)\n"
        "            sys.exit(1)\n"
        "        print(json.dumps(fixture.get('rules') or []))\n"
        "        sys.exit(0)\n"
        "    if '/check-runs' in endpoint:\n"
        "        runs = fixture.get('check_runs')\n"
        "        if runs is None:\n"
        "            runs = [{'name': 'gate', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]\n"
        "        print(json.dumps({'check_runs': runs}))\n"
        "        sys.exit(0)\n"
        "    if '/timeline' in endpoint:\n"
        "        print(json.dumps(fixture.get('timeline') or []))\n"
        "        sys.exit(0)\n"
        "    if '/actions/runs' in endpoint:\n"
        "        print(json.dumps({'workflow_runs': fixture.get('workflow_runs') or []}))\n"
        "        sys.exit(0)\n"
        "    print(json.dumps(fixture.get('api_fallback') or {}))\n"
        "    sys.exit(0)\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class MergeBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db = FactoryDB(self.tmp / "factory.db")
        self.db.initialize()
        self.bare, self.repo = _init_bare_and_source(self.tmp)
        self.main_sha = _git(self.bare, "rev-parse", "refs/heads/main")
        self.rules = [
            _GATE_RULES,
            {
                "type": "merge_queue",
                "parameters": {
                    "max_entries_to_merge": 3,
                    "min_entries_to_merge": 1,
                },
            },
        ]
        self.fixture: dict = {
            "bare": str(self.bare),
            "trace": str(self.tmp / "gh.trace"),
            "rules": self.rules,
            "prs": {},
            "queue_config": {
                "maximumEntriesToMerge": 3,
                "minimumEntriesToMerge": 1,
            },
            "workflow_runs": [],
        }
        self.fixture_path = self.tmp / "fixture.json"
        self.stub = _write_multi_gh(self.tmp / "gh", self.fixture_path)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _cfg(
        self,
        *,
        depth: int = 20,
        batch_size: int = 0,
        enabled: bool = True,
    ) -> SimpleNamespace:
        paths = SimpleNamespace(
            repo_dir=self.repo,
            state_dir=self.tmp / "state",
            workspaces_dir=self.tmp / "state" / "workspaces",
        )
        scheduler = SimpleNamespace(
            merge_queue_depth=depth,
            merge_batch=MergeBatchConfig(enabled=enabled, batch_size=batch_size),
        )
        app = SimpleNamespace(
            paths=paths,
            github=GitHubConfig(gh_binary=str(self.stub)),
            scheduler=scheduler,
        )
        return SimpleNamespace(app=app)

    def _write_fixture(self) -> None:
        self.fixture_path.write_text(json.dumps(self.fixture), encoding="utf-8")

    def _add_pr(
        self,
        number: int,
        path: str,
        content: str,
        *,
        branch: str = "",
        fork: bool = False,
        requester: str = "operator",
        owner_kwargs: dict | None = None,
    ) -> str:
        branch = branch or f"autofactory/item-{number}"
        work = self.tmp / f"work-{number}"
        _git(self.tmp, "clone", str(self.bare), str(work))
        _git(work, "checkout", "-b", branch, "main")
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(work, "add", path)
        _git(
            work,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@local",
            "commit",
            "-m",
            f"pr {number}: {path}",
        )
        _git(work, "push", "-u", "origin", branch)
        tip = _git(work, "rev-parse", "HEAD")
        pr_url = f"https://github.com/example/repo/pull/{number}"
        owner = self.db.create_item(
            kind="model",
            title=f"Arm {number}",
            pr_url=pr_url,
            pr_branch=branch,
            actor="test",
            **(owner_kwargs or {}),
        )
        self.db.request_pr_merge(
            number, requester=requester, source_item_id=owner.id
        )
        self.fixture["prs"][str(number)] = {
            "branch": branch,
            "fork": fork,
        }
        self._write_fixture()
        return tip

    def _run(
        self,
        leader_number: int,
        *,
        gate=None,
        checks=None,
        cfg: SimpleNamespace | None = None,
    ) -> object:
        job_id = f"item-merge-pr-{leader_number}"
        item = self.db.transition_item(
            job_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            actor="test",
        )
        gate_patch = gate or mock.Mock(return_value=(True, "gate ok"))
        checks_patch = checks or mock.Mock(return_value=("green", "ok", []))
        with mock.patch(
            "autofactory.pipeline.merge._run_local_gate", gate_patch
        ), mock.patch(
            "autofactory.pipeline.merge._wait_for_checks", checks_patch
        ):
            outcome = run_merge_stage(
                self.db, cfg or self._cfg(), item, actor="test"
            )
        return outcome, gate_patch, checks_patch

    def _trace_lines(self) -> list[str]:
        trace = Path(self.fixture["trace"])
        if not trace.exists():
            return []
        return trace.read_text(encoding="utf-8").splitlines()

    def _enqueue_lines(self) -> list[str]:
        return [
            line
            for line in self._trace_lines()
            if line.startswith("pr merge ") and "--auto" in line
        ]

    def _job(self, number: int):
        return self.db.get_item(f"item-merge-pr-{number}")

    def _branch_tip(self, branch: str) -> str:
        return _git(self.bare, "rev-parse", f"refs/heads/{branch}")

    def test_batch_rebases_chains_gates_and_enqueues_in_order(self) -> None:
        first = self._add_pr(1, "a.txt", "alpha\n")
        second = self._add_pr(2, "b.txt", "beta\n")
        outcome, gate, checks = self._run(1)

        self.assertTrue(outcome.ok, outcome.error)
        self.assertTrue(outcome.deferred)
        job1 = self._job(1)
        job2 = self._job(2)
        merge1 = merge_mod._merge_state(job1)
        merge2 = merge_mod._merge_state(job2)
        for merge in (merge1, merge2):
            self.assertEqual(merge["state"], "armed")
            self.assertEqual(merge["mode"], "queue")
            self.assertEqual(merge["owner"], "github")
            self.assertTrue(merge["batch_id"].startswith("batch-"))
            self.assertEqual(merge["batch_base"], self.main_sha)
        self.assertEqual(merge1["batch_position"], 1)
        self.assertEqual(merge2["batch_position"], 2)
        self.assertEqual(merge1["batch_role"], "leader")
        self.assertEqual(merge2["batch_role"], "member")
        self.assertEqual(merge1["batch_id"], merge2["batch_id"])
        self.assertEqual(merge1["batch_tip"], merge2["armed_head"])
        self.assertNotEqual(merge2["armed_head"], second)
        self.assertEqual(self._branch_tip("autofactory/item-1"), merge1["armed_head"])
        self.assertEqual(self._branch_tip("autofactory/item-2"), merge2["armed_head"])
        ancestor = subprocess.run(
            [
                "git",
                "--git-dir",
                str(self.bare),
                "merge-base",
                "--is-ancestor",
                merge1["armed_head"],
                merge2["armed_head"],
            ]
        )
        self.assertEqual(ancestor.returncode, 0)
        files = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only", merge2["armed_head"]],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertTrue({"a.txt", "b.txt"}.issubset(set(files)))

        enqueued = self._enqueue_lines()
        self.assertEqual(len(enqueued), 2)
        self.assertIn("pr merge 1 --merge --auto --match-head-commit " + merge1["armed_head"], enqueued[0])
        self.assertIn("pr merge 2 --merge --auto --match-head-commit " + merge2["armed_head"], enqueued[1])
        self.assertGreaterEqual(gate.call_count, 1)
        self.assertEqual(checks.call_count, 2)

        states = merge_batch.merge_batch_states(self.db)
        record = states[merge1["batch_id"]]
        self.assertEqual(record["state"], "enqueued")
        self.assertEqual(
            [member["pr_number"] for member in record["members"]], [1, 2]
        )
        events = self.db.list_recent_events(
            entity_type="merge_batch", limit=100
        )
        self.assertTrue(any(e.event_type == "merge_batch.planned" for e in events))
        self.assertTrue(any(e.event_type == "merge_batch.prepared" for e in events))
        self.assertTrue(any(e.event_type == "merge_batch.enqueued" for e in events))
        queue_events = self.db.list_recent_events(
            entity_type="pr", event_type="pr.merge_queue_enqueued", limit=100
        )
        self.assertEqual(len(queue_events), 2)
        self.assertTrue(all(e.payload["source"] == "merge_batch" for e in queue_events))
        self.assertFalse(any("--disable-auto" in line for line in self._trace_lines()))

    def test_queue_maximum_entries_governs_batch_size(self) -> None:
        self.fixture["queue_config"] = {
            "maximumEntriesToMerge": 2,
            "minimumEntriesToMerge": 1,
        }
        self.rules[1]["parameters"]["max_entries_to_merge"] = 2
        self._write_fixture()
        self._add_pr(1, "a.txt", "alpha\n")
        self._add_pr(2, "b.txt", "beta\n")
        third = self._add_pr(3, "c.txt", "gamma\n")
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        job1 = self._job(1)
        job2 = self._job(2)
        job3 = self._job(3)
        self.assertTrue(merge_mod._merge_state(job1).get("batch_id"))
        self.assertEqual(merge_mod._merge_state(job1)["batch_position"], 1)
        self.assertEqual(merge_mod._merge_state(job2)["batch_position"], 2)
        self.assertEqual(merge_mod._merge_state(job2)["batch_id"], merge_mod._merge_state(job1)["batch_id"])
        self.assertEqual(merge_mod._merge_state(job3)["state"], "queued")
        self.assertFalse(merge_mod._merge_state(job3).get("batch_id"))
        self.assertEqual(self._branch_tip("autofactory/item-3"), third)
        self.assertEqual(len(self._enqueue_lines()), 2)

    def test_small_batch_enqueues_immediately_even_below_minimum(self) -> None:
        self.fixture["queue_config"] = {
            "maximumEntriesToMerge": 5,
            "minimumEntriesToMerge": 5,
        }
        self.rules[1]["parameters"].update(
            {"max_entries_to_merge": 5, "min_entries_to_merge": 5}
        )
        self._write_fixture()
        self._add_pr(1, "a.txt", "alpha\n")
        self._add_pr(2, "b.txt", "beta\n")
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        self.assertTrue(outcome.deferred)
        self.assertEqual(len(self._enqueue_lines()), 2)
        job1 = self._job(1)
        self.assertEqual(merge_mod._merge_state(job1)["state"], "armed")
        self.assertEqual(merge_mod._merge_state(job1)["batch_position"], 1)

    def test_operator_merge_button_eligible_and_fork_refused(self) -> None:
        self._add_pr(1, "operator.txt", "op\n", branch="operator-fix")
        third = self._add_pr(3, "auto.txt", "auto\n")
        fork = self._add_pr(2, "fork.txt", "fork\n", branch="fork-fix", fork=True)
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        job1 = self._job(1)
        job2 = self._job(2)
        job3 = self._job(3)
        self.assertEqual(merge_mod._merge_state(job1)["state"], "armed")
        self.assertEqual(merge_mod._merge_state(job1)["batch_position"], 1)
        self.assertEqual(merge_mod._merge_state(job3)["state"], "armed")
        self.assertEqual(merge_mod._merge_state(job3)["batch_position"], 2)
        self.assertEqual(merge_mod._merge_state(job2)["state"], "queued")
        self.assertFalse(merge_mod._merge_state(job2).get("batch_id"))
        self.assertEqual(self._branch_tip("fork-fix"), fork)
        self.assertNotEqual(self._branch_tip("autofactory/item-3"), third)
        enqueued = self._enqueue_lines()
        self.assertEqual(len(enqueued), 2)
        self.assertFalse(any("pr merge 2 " in line for line in enqueued))

    def test_conflicting_candidate_is_dropped_and_branch_untouched(self) -> None:
        self._add_pr(1, "shared.txt", "one\n")
        second = self._add_pr(2, "shared.txt", "two\n")
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        job1 = self._job(1)
        job2 = self._job(2)
        merge1 = merge_mod._merge_state(job1)
        merge2 = merge_mod._merge_state(job2)
        self.assertEqual(merge1["state"], "armed")
        self.assertEqual(merge1["batch_position"], 1)
        self.assertEqual(merge2["state"], "queued")
        self.assertFalse(merge2.get("batch_id"))
        self.assertEqual(self._branch_tip("autofactory/item-2"), second)
        events = self.db.list_recent_events(
            entity_type="merge_batch", limit=100
        )
        planned = [e for e in events if e.event_type == "merge_batch.planned"]
        self.assertTrue(planned)
        self.assertEqual(
            [m["pr_number"] for m in planned[0].payload["members"]], [1]
        )
        rejected = planned[0].payload.get("rejected") or []
        self.assertEqual(rejected[0]["pr_number"], 2)
        self.assertIn("conflict", rejected[0]["reason"])

    def test_conflicting_view_candidate_is_kept_when_rebase_succeeds(self) -> None:
        self._add_pr(1, "a.txt", "alpha\n")
        self._add_pr(2, "b.txt", "beta\n")
        self.fixture["prs"]["2"].update(
            mergeable="CONFLICTING", merge_state="DIRTY"
        )
        self._write_fixture()
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        job2 = self._job(2)
        merge2 = merge_mod._merge_state(job2)
        self.assertEqual(merge2["state"], "armed")
        self.assertEqual(merge2["batch_position"], 2)
        self.assertEqual(len(self._enqueue_lines()), 2)

    def _gate_after_advancing_main(self):
        def gate(_tree: Path):
            if not self.fixture.get("advanced"):
                self.fixture["advanced"] = True
                self._advance_main("main-race.txt", "race\n")
            return True, "gate ok"

        return mock.Mock(side_effect=gate)

    def _advance_main(self, path: str, content: str) -> None:
        work = self.tmp / "advance-work"
        if work.exists():
            subprocess.run(["rm", "-rf", str(work)], check=True)
        _git(self.tmp, "clone", str(self.bare), str(work))
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        _git(work, "add", path)
        _git(
            work,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@local",
            "commit",
            "-m",
            "advance main",
        )
        _git(work, "push", "origin", "main")

    def test_base_moved_during_batch_gate_aborts_without_push(self) -> None:
        first = self._add_pr(1, "a.txt", "alpha\n")
        second = self._add_pr(2, "b.txt", "beta\n")
        outcome, _gate, _checks = self._run(1, gate=self._gate_after_advancing_main())
        self.assertTrue(outcome.ok, outcome.error)
        self.assertTrue(outcome.deferred)
        self.assertFalse(self._enqueue_lines())
        self.assertEqual(self._branch_tip("autofactory/item-1"), first)
        self.assertEqual(self._branch_tip("autofactory/item-2"), second)
        job1 = self._job(1)
        self.assertEqual(merge_mod._merge_state(job1)["state"], "queued")
        self.assertIn("base moved during batch gate", outcome.detail)

    def test_gate_bisect_blocks_culprit_and_enqueues_green_prefix(self) -> None:
        self._add_pr(1, "a.txt", "alpha\n")
        self._add_pr(2, "b.txt", "broken\n")

        def gate(tree: Path):
            if (tree / "b.txt").exists():
                return False, "local gate is red: b.txt broken"
            return True, "gate ok"

        outcome, gate_mock, _checks = self._run(1, gate=mock.Mock(side_effect=gate))
        self.assertTrue(outcome.ok, outcome.error)
        job1 = self._job(1)
        job2 = self._job(2)
        merge1 = merge_mod._merge_state(job1)
        merge2 = merge_mod._merge_state(job2)
        self.assertEqual(merge1["state"], "armed")
        self.assertEqual(merge1["batch_position"], 1)
        self.assertIs(job2.status, ItemStatus.BLOCKED)
        self.assertEqual(merge2["state"], "blocked")
        self.assertTrue(merge2["fix_item_id"])
        fix = self.db.get_item(merge2["fix_item_id"])
        self.assertIsNotNone(fix)
        self.assertIn("#2", fix.title)
        enqueued = self._enqueue_lines()
        self.assertEqual(len(enqueued), 1)
        self.assertIn("pr merge 1 ", enqueued[0])
        self.assertGreaterEqual(gate_mock.call_count, 3)

    def test_gate_interaction_aborts_to_resolver_case(self) -> None:
        self._add_pr(1, "a.txt", "alpha\n")
        self._add_pr(2, "b.txt", "beta\n")

        def gate(tree: Path):
            if (tree / "a.txt").exists() and (tree / "b.txt").exists():
                return False, "local gate is red: only together"
            return True, "gate ok"

        outcome, _gate, _checks = self._run(1, gate=mock.Mock(side_effect=gate))
        self.assertTrue(outcome.ok, outcome.error)
        self.assertTrue(outcome.deferred)
        self.assertFalse(self._enqueue_lines())
        job1 = self._job(1)
        merge1 = merge_mod._merge_state(job1)
        self.assertEqual(merge1["state"], "queued")
        self.assertGreater(merge1["batch_cooldown_until"], time.time())
        events = self.db.list_recent_events(entity_type="merge_batch", limit=100)
        aborted = [e for e in events if e.event_type == "merge_batch.aborted"]
        self.assertTrue(aborted)
        self.assertIn("only together", aborted[0].payload["detail"])
        cases = [
            item
            for item in self.db.list_items()
            if item.spec.get("resolver_case", {}).get("family")
            == "merge_batch_interaction"
        ]
        self.assertEqual(len(cases), 1)
        self.assertEqual(aborted[0].payload.get("resolver_case"), cases[0].id)

    def test_abort_after_push_restores_branches_and_later_merge_has_no_peer_commits(self) -> None:
        first = self._add_pr(1, "a.txt", "alpha\n")
        second = self._add_pr(2, "b.txt", "beta\n")
        outcome, _gate, _checks = self._run(
            1, checks=mock.Mock(return_value=("red", "checks failed", []))
        )
        self.assertTrue(outcome.ok, outcome.error)
        self.assertTrue(outcome.deferred)
        self.assertFalse(self._enqueue_lines())
        self.assertEqual(self._branch_tip("autofactory/item-1"), first)
        self.assertEqual(self._branch_tip("autofactory/item-2"), second)
        self.assertEqual(merge_mod._merge_state(self._job(1))["state"], "queued")
        self.assertEqual(merge_mod._merge_state(self._job(2))["state"], "queued")
        events = self.db.list_recent_events(entity_type="merge_batch", limit=100)
        aborted = [e for e in events if e.event_type == "merge_batch.aborted"]
        self.assertTrue(aborted)
        self.assertEqual(aborted[-1].payload.get("restored_branches"), [1, 2])
        self.assertEqual(aborted[-1].payload.get("branch_restore_errors"), [])
        files = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only",
             self._branch_tip("autofactory/item-2")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertIn("b.txt", files)
        self.assertNotIn("a.txt", files, "PR #2 still carried the peer's stacked commit")
        retained = subprocess.run(
            ["git", "-C", str(self.repo), "for-each-ref", "--format=%(refname)",
             "refs/autofactory/merge-batch"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(retained, "")
        later, _later_gate, _later_checks = self._run(2, cfg=self._cfg(enabled=False))
        self.assertTrue(later.ok, later.error)
        merged_head = self._branch_tip("autofactory/item-2")
        merged_files = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only",
             merged_head],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertIn("b.txt", merged_files)
        self.assertNotIn("a.txt", merged_files)

    def test_mid_batch_refusal_keeps_valid_prefix_armed(self) -> None:
        self.fixture["refuse_pr"] = [2]
        self._write_fixture()
        self._add_pr(1, "a.txt", "alpha\n")
        second = self._add_pr(2, "b.txt", "beta\n")
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        self.assertTrue(outcome.deferred)
        job1 = self._job(1)
        job2 = self._job(2)
        merge1 = merge_mod._merge_state(job1)
        merge2 = merge_mod._merge_state(job2)
        self.assertEqual(merge1["state"], "armed")
        self.assertTrue(merge1.get("batch_id"))
        self.assertEqual(
            self._branch_tip("autofactory/item-1"), merge1["armed_head"]
        )
        self.assertEqual(self._branch_tip("autofactory/item-2"), second)
        self.assertEqual(merge2["state"], "queued")
        self.assertFalse(merge2.get("batch_id"))
        recorded = [
            line for line in self._trace_lines()
            if line.startswith("pr merge ")
        ]
        self.assertTrue(any(line.startswith("pr merge 1 ") for line in recorded))
        self.assertTrue(any(line.startswith("pr merge 2 ") for line in recorded))
        events = self.db.list_recent_events(entity_type="merge_batch", limit=100)
        enqueued = [
            e for e in events
            if e.event_type == "merge_batch.enqueued"
            or (
                e.event_type == "merge_batch.aborted"
                and e.payload.get("enqueued")
            )
        ]
        self.assertTrue(enqueued)
        self.assertEqual(enqueued[-1].payload.get("enqueued"), [1])
        self.assertEqual(enqueued[-1].payload.get("state"), "aborted")
        self.assertEqual(enqueued[-1].payload.get("restored_branches"), [2])

    def test_batched_member_waits_and_lease_expiry_replans(self) -> None:
        self._add_pr(1, "a.txt", "alpha\n")
        item = self._job(1)
        merge = merge_mod._merge_state(item)
        merge.update(
            {
                "state": "batched",
                "batch_id": "batch-wait",
                "batch_position": 1,
                "batch_leader": item.id,
            }
        )
        self.db.update_item(
            item.id,
            actor="test",
            spec={**item.spec, "merge": merge},
            expected_version=item.version,
        )
        merge_batch._emit_batch_event(
            self.db,
            "batch-wait",
            "planned",
            {
                "batch_id": "batch-wait",
                "leader_item_id": item.id,
                "members": [
                    {"pr_number": 1, "item_id": item.id, "position": 1}
                ],
            },
            actor="test",
        )
        current = self._job(1)
        outcome = run_merge_stage(self.db, self._cfg(), current, actor="test")
        self.assertTrue(outcome.deferred)
        self.assertEqual(merge_mod._merge_state(self._job(1))["state"], "batched")
        self.assertFalse(self._enqueue_lines())

        # A stale batch lease expires and clears membership so the job re-plans.
        stale_item = self._job(1)
        self.db.append_event(
            "merge_batch",
            "batch-wait",
            "merge_batch.planned",
            actor="test",
            payload={
                "batch_id": "batch-wait",
                "state": "planned",
                "at": time.time() - merge_mod.BATCH_LEASE_S - 60,
                "leader_item_id": current.id,
                "members": [
                    {"pr_number": 1, "item_id": current.id, "position": 1}
                ],
            },
        )
        outcome = run_merge_stage(self.db, self._cfg(), stale_item, actor="test")
        self.assertTrue(outcome.deferred)
        cleared = merge_mod._merge_state(self._job(1))
        self.assertEqual(cleared["state"], "queued")
        self.assertFalse(cleared.get("batch_id"))

    def test_ejection_suffix_cancel_dequeues_later_members(self) -> None:
        first = self._add_pr(1, "a.txt", "alpha\n")
        second = self._add_pr(2, "b.txt", "beta\n")
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        job1 = self._job(1)
        job2 = self._job(2)
        merge1 = merge_mod._merge_state(job1)
        merge2 = merge_mod._merge_state(job2)
        self.assertEqual(merge2["state"], "armed")
        self.assertNotEqual(self._branch_tip("autofactory/item-2"), second)
        self.fixture["prs"]["2"]["in_queue"] = True
        self.fixture["prs"]["2"]["auto"] = True
        self._write_fixture()
        merge_batch.note_member_ejection(
            self.db,
            self._cfg(),
            job1,
            merge1,
            evidence={
                "class": "conflict",
                "reason": "merge state BEHIND",
                "evidence": {},
            },
            actor="test",
        )
        later = merge_mod._merge_state(self._job(2))
        self.assertEqual(later["state"], "queued")
        self.assertFalse(later.get("batch_id"))
        self.assertEqual(self._branch_tip("autofactory/item-1"), first)
        self.assertEqual(self._branch_tip("autofactory/item-2"), second)
        files = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only",
             self._branch_tip("autofactory/item-2")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertIn("b.txt", files)
        self.assertNotIn("a.txt", files)
        trace = "\n".join(self._trace_lines())
        self.assertIn("pr merge 2 --disable-auto", trace)
        self.assertIn("dequeuePullRequest", trace)
        states = merge_batch.merge_batch_states(self.db, merge1["batch_id"])
        self.assertEqual(states[merge1["batch_id"]]["state"], "ejected")
        ejected = [
            e for e in self.db.list_recent_events(entity_type="merge_batch", limit=100)
            if e.event_type == "merge_batch.ejected"
        ]
        self.assertTrue(ejected)
        self.assertEqual(ejected[-1].payload.get("restored_branches"), [1, 2])
        self.assertEqual(ejected[-1].payload.get("branch_restore_errors"), [])
        retained = subprocess.run(
            ["git", "-C", str(self.repo), "for-each-ref", "--format=%(refname)",
             "refs/autofactory/merge-batch"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(retained, "")
        later_outcome, _later_gate, _later_checks = self._run(
            2, cfg=self._cfg(enabled=False)
        )
        self.assertTrue(later_outcome.ok, later_outcome.error)
        merged_files = subprocess.run(
            ["git", "--git-dir", str(self.bare), "ls-tree", "-r", "--name-only",
             self._branch_tip("autofactory/item-2")],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        self.assertIn("b.txt", merged_files)
        self.assertNotIn("a.txt", merged_files)

    def test_completion_event_after_all_members_merge(self) -> None:
        self._add_pr(1, "a.txt", "alpha\n")
        self._add_pr(2, "b.txt", "beta\n")
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        batch_id = merge_mod._merge_state(self._job(1))["batch_id"]
        first = self._job(1)
        merge1 = {**merge_mod._merge_state(first), "state": "merged"}
        self.db.update_item(
            first.id,
            actor="test",
            spec={**first.spec, "merge": merge1},
            expected_version=first.version,
        )
        first = self._job(1)
        merge_batch.note_member_merged(
            self.db, first, merge_mod._merge_state(first), actor="test"
        )
        self.assertEqual(
            merge_batch.merge_batch_states(self.db, batch_id)[batch_id]["state"],
            "enqueued",
        )
        second = self._job(2)
        merge2 = {**merge_mod._merge_state(second), "state": "merged"}
        self.db.update_item(
            second.id,
            actor="test",
            spec={**second.spec, "merge": merge2},
            expected_version=second.version,
        )
        second = self._job(2)
        merge_batch.note_member_merged(
            self.db, second, merge_mod._merge_state(second), actor="test"
        )
        self.assertEqual(
            merge_batch.merge_batch_states(self.db, batch_id)[batch_id]["state"],
            "completed",
        )

    def test_batch_ledger_rebase_resolves_allowlisted_conflict(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        (self.repo / "tools").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            repo_root / "tools" / "recipe-census.py",
            self.repo / "tools" / "recipe-census.py",
        )
        shutil.copy2(
            repo_root / "tools" / "ledger-policy.json",
            self.repo / "tools" / "ledger-policy.json",
        )
        pkg = self.repo / "tools" / "registry_lib"
        pkg.mkdir(parents=True, exist_ok=True)
        for name in ("__init__.py", "recipe_census.py", "recipe_index.py"):
            shutil.copy2(
                repo_root / "tools" / "registry_lib" / name,
                pkg / name,
            )
        (self.repo / "recipes" / "qwen4" / "arm.yaml").write_text(
            "model: org/Test-Model\n"
            "runtime: sglang\n"
            "served_model_name: test-model\n"
            "container: ghcr.io/example/test:latest\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", ".")
        _git(
            self.repo,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "seed ledger tools",
        )
        _git(self.repo, "push", "origin", "main")
        base = _git(self.repo, "rev-parse", "HEAD")
        readme = self.repo / "recipes" / "qwen4" / "README.md"
        original = readme.read_text(encoding="utf-8")
        _git(self.repo, "checkout", "-b", "pr-ledger")
        readme.write_text(original + "- side arm\n", encoding="utf-8")
        _git(self.repo, "add", "recipes/qwen4/README.md")
        _git(
            self.repo,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "side row",
        )
        side_head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-u", "origin", "pr-ledger")
        _git(self.repo, "checkout", "main")
        readme.write_text(original + "- main arm\n", encoding="utf-8")
        _git(self.repo, "add", "recipes/qwen4/README.md")
        _git(
            self.repo,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "main row",
        )
        main_head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "origin", "main")
        tree = self.tmp / "ledger-batch-tree"
        _git(self.tmp, "clone", "--no-hardlinks", str(self.bare), str(tree))
        _git(tree, "fetch", "origin", "+refs/heads/*:refs/remotes/origin/*")
        candidate = merge_batch._Candidate(
            pr_number=90,
            item_id="item-merge-pr-90",
            item=mock.Mock(),
            merge={},
            view={},
            branch="pr-ledger",
            orig_head=side_head,
        )
        ok, detail = merge_batch._rebase_candidate(
            tree, "origin", candidate, main_head, self.repo
        )
        self.assertTrue(ok, detail)
        self.assertEqual(candidate.orig_head, side_head)
        self.assertTrue(candidate.rebased_head)
        self.assertNotEqual(candidate.rebased_head, base)
        merged_text = (tree / "recipes" / "qwen4" / "README.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("- side arm", merged_text)
        self.assertIn("- main arm", merged_text)

    def test_batch_rebase_non_ledger_conflict_still_blocks(self) -> None:
        path = self.repo / "code.py"
        path.write_text("x = 1\n", encoding="utf-8")
        _git(self.repo, "add", "code.py")
        _git(
            self.repo,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "base code",
        )
        _git(self.repo, "push", "origin", "main")
        _git(self.repo, "checkout", "-b", "pr-code")
        path.write_text("x = 2\n", encoding="utf-8")
        _git(self.repo, "add", "code.py")
        _git(
            self.repo,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "side code",
        )
        side_head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "-u", "origin", "pr-code")
        _git(self.repo, "checkout", "main")
        path.write_text("x = 3\n", encoding="utf-8")
        _git(self.repo, "add", "code.py")
        _git(
            self.repo,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "main code",
        )
        main_head = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "push", "origin", "main")
        tree = self.tmp / "conflict-batch-tree"
        _git(self.tmp, "clone", "--no-hardlinks", str(self.bare), str(tree))
        _git(tree, "fetch", "origin", "+refs/heads/*:refs/remotes/origin/*")
        candidate = merge_batch._Candidate(
            pr_number=91,
            item_id="item-merge-pr-91",
            item=mock.Mock(),
            merge={},
            view={},
            branch="pr-code",
            orig_head=side_head,
        )
        ok, detail = merge_batch._rebase_candidate(
            tree, "origin", candidate, main_head, self.repo
        )
        self.assertFalse(ok)
        self.assertIn("code.py", detail)
        self.assertEqual(candidate.rebased_head, "")

    def test_batch_member_landing_waits_for_each_pr_merge(self) -> None:
        self._add_pr(
            1,
            "a.txt",
            "alpha\n",
            owner_kwargs={
                "track": "support",
                "stage": "verifying",
                "status": "awaiting_merge",
                "spec": {
                    "landing": {
                        "state": "awaiting_merge",
                        "pr_number": 1,
                        "pr_url": "https://github.com/example/repo/pull/1",
                    }
                },
            },
        )
        self._add_pr(
            2,
            "b.txt",
            "beta\n",
            owner_kwargs={
                "track": "support",
                "stage": "verifying",
                "status": "awaiting_merge",
                "spec": {
                    "landing": {
                        "state": "awaiting_merge",
                        "pr_number": 2,
                        "pr_url": "https://github.com/example/repo/pull/2",
                    }
                },
            },
        )
        outcome, _gate, _checks = self._run(1)
        self.assertTrue(outcome.ok, outcome.error)
        owner1_id = merge_mod._merge_state(self._job(1))["source_item_id"]
        owner2_id = merge_mod._merge_state(self._job(2))["source_item_id"]
        for owner_id in (owner1_id, owner2_id):
            owner = self.db.get_item(owner_id)
            self.assertIs(owner.status, ItemStatus.AWAITING_MERGE)
            self.assertEqual(owner.shipped_at, "")
        self.db.upsert_pull_request_state(
            "example/repo",
            1,
            state="merged",
            head_branch="autofactory/item-1",
            head_sha=self._branch_tip("autofactory/item-1"),
            item_id=owner1_id,
        )
        report1 = merge_mod.finalize_landing(
            self.db, 1, "m" * 40, repo="example/repo"
        )
        self.assertEqual(report1["finalized"][0]["item_id"], owner1_id)
        owner1 = self.db.get_item(owner1_id)
        owner2 = self.db.get_item(owner2_id)
        self.assertIs(owner1.status, ItemStatus.DONE)
        self.assertTrue(owner1.shipped_at)
        self.assertIs(owner2.status, ItemStatus.AWAITING_MERGE)
        self.assertEqual(owner2.shipped_at, "")
        self.db.upsert_pull_request_state(
            "example/repo",
            2,
            state="merged",
            head_branch="autofactory/item-2",
            head_sha=self._branch_tip("autofactory/item-2"),
            item_id=owner2_id,
        )
        report2 = merge_mod.finalize_landing(
            self.db, 2, "n" * 40, repo="example/repo"
        )
        self.assertEqual(report2["finalized"][0]["item_id"], owner2_id)
        owner2 = self.db.get_item(owner2_id)
        self.assertIs(owner2.status, ItemStatus.DONE)
        self.assertTrue(owner2.shipped_at)


if __name__ == "__main__":
    unittest.main()
