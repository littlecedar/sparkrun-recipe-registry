"""Filling GitHub's merge queue: one pass, many enqueues, bounded by its depth.

Every fixture stubs ``gh`` and records argv; no test talks to GitHub or merges
anything. A mutation control sits in each fixture family so the guard under
test cannot pass vacuously: without the queue read nothing is enqueued, without
the green rollup a red PR is enqueued, and so on.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.models import ItemStatus, Stage
from autofactory.scheduler import (
    PullRequestListError,
    fill_merge_queue,
    merge_queue_states,
    reconcile_open_pull_requests,
)

HEAD = "a" * 40
HEAD2 = "b" * 40
HEAD3 = "c" * 40
GATE_RULES = [
    {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": "gate"}]},
    },
]


def _view(number: int, branch: str, **overrides):
    view = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": branch,
        "url": f"https://github.com/example/repo/pull/{number}",
        "headRefOid": HEAD,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "autoMergeRequest": None,
        "statusCheckRollup": [
            {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ],
        "body": "",
    }
    view.update(overrides)
    return view


def _owner(db: FactoryDB, pr: int, *, status: str = "done"):
    return db.create_item(
        kind="model",
        title=f"Owner of PR #{pr}",
        item_id=f"owner-{pr}",
        track="support",
        stage="done" if status == "done" else "verifying",
        status=status,
        pr_branch=f"autofactory/owner-{pr}",
        pr_url=f"https://github.com/example/repo/pull/{pr}",
        actor="test",
    )


class Gh:
    """A gh stub: records argv, answers the rules/queue probes, refuses nothing."""

    def __init__(
        self,
        *,
        queued=(),
        views=(),
        rules=None,
        arm_rc=0,
        queue_configuration=None,
        queue_entries=(),
    ):
        self.calls: list[list[str]] = []
        self.queued = set(queued)
        self.numbers = sorted({int(view["number"]) for view in views} | self.queued)
        self.rules = GATE_RULES if rules is None else rules
        self.arm_rc = arm_rc
        self.queue_configuration = queue_configuration or {}
        self.queue_entries = list(queue_entries)

    def arm_calls(self) -> list[list[str]]:
        return [call for call in self.calls if call[1:3] == ["pr", "merge"]]

    def __call__(self, argv):
        call = list(argv)
        self.calls.append(call)
        if call[1:3] == ["pr", "merge"]:
            if self.arm_rc:
                return self.arm_rc, "", "arm refused"
            return 0, "", ""
        if call[1:2] == ["api"]:
            target = call[2]
            if target == "graphql":
                nodes = [
                    {"number": number, "isInMergeQueue": number in self.queued}
                    for number in self.numbers
                ]
                repository = {"pullRequests": {"nodes": nodes}}
                if self.queue_configuration or self.queue_entries:
                    repository["mergeQueue"] = {
                        "configuration": self.queue_configuration,
                        "entries": {"nodes": self.queue_entries},
                    }
                return (
                    0,
                    json.dumps({"data": {"repository": repository}}),
                    "",
                )
            if target.startswith("repos/"):
                return 0, json.dumps(self.rules), ""
        return 1, "", f"unexpected call {call[1:3]}"


class MergeQueueFillTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _reconcile(self, views, gh: Gh, **kwargs):
        with mock.patch(
            "autofactory.scheduler._merged_pr_for_head", return_value=0
        ), mock.patch("autofactory.scheduler._head_on_base", return_value=False):
            return reconcile_open_pull_requests(
                self.db,
                views=views,
                lane_cap=1,
                repo_dir=self.root,
                gh_bin="gh",
                gh_run=gh,
                **kwargs,
            )

    def _rows(self, *numbers):
        return [{"pr_number": number, "action": "queue"} for number in numbers]

    def _fill(self, views, gh: Gh, *, depth: int = 20, rows=None):
        rows = rows if rows is not None else [
            {"pr_number": int(view["number"]), "action": "queue"} for view in views
        ]
        return fill_merge_queue(
            self.db,
            rows=rows,
            views=views,
            depth=depth,
            repo_dir=self.root,
            gh_bin="gh",
            gh_run=gh,
        )

    # -- one pass, every eligible PR ---------------------------------------

    def test_one_pass_enqueues_every_eligible_pr_with_auto(self) -> None:
        for number in (5, 6, 7):
            _owner(self.db, number)
        views = [_view(n, f"autofactory/owner-{n}") for n in (5, 6, 7)]
        gh = Gh(views=views)
        report = self._reconcile(views, gh)
        queue = report["merge_queue"]
        self.assertEqual(queue["enqueued_count"], 3)
        self.assertEqual(
            [call[1:5] for call in gh.arm_calls()],
            [
                ["pr", "merge", "5", "--merge"],
                ["pr", "merge", "6", "--merge"],
                ["pr", "merge", "7", "--merge"],
            ],
        )
        self.assertTrue(all(call[-1] == "--auto" for call in gh.arm_calls()))
        # The armed PRs are queued on GitHub; no merge job is queued beside them.
        self.assertEqual(report["queued"], [])
        self.assertIsNone(self.db.get_item("item-merge-pr-5"))
        self.assertEqual(
            [row["reason"] for row in report["rows"]],
            ["merge_queue_armed", "merge_queue_armed", "merge_queue_armed"],
        )

    def test_report_carries_queue_entries_and_configuration(self) -> None:
        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(
            views=views,
            queued={5},
            queue_configuration={
                "maximumEntriesToMerge": 4,
                "minimumEntriesToMerge": 2,
            },
            queue_entries=[
                {
                    "position": 1,
                    "state": "AWAITING_CHECKS",
                    "pullRequest": {"number": 5},
                }
            ],
        )
        report = self._fill(views, gh)
        self.assertEqual(
            report["queue_config"],
            {"maximum_entries_to_merge": 4, "minimum_entries_to_merge": 2},
        )
        self.assertEqual(len(report["queue_entries"]), 1)
        self.assertEqual(report["queue_entries"][0]["pr_number"], 5)
        self.assertEqual(report["queued_before"], 1)

    def test_job_owned_pr_gets_no_observer_events_or_enqueue(self) -> None:
        owner = _owner(self.db, 5)
        self.db.request_pr_merge(5, requester="operator", source_item_id=owner.id)
        # The job already recorded its entry; fill must not duplicate or re-arm.
        self.db.append_event(
            "pr", "5", "pr.merge_queue_entered", actor="test",
            payload={"pr_number": 5, "head_sha": "a" * 40, "at": time.time() - 60},
        )
        before = len(self.db.list_recent_events(entity_type="pr", limit=1000))
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views, queued={5})
        report = self._fill(views, gh)
        self.assertEqual(report["enqueued_count"], 0)
        self.assertEqual(gh.arm_calls(), [])
        after = self.db.list_recent_events(entity_type="pr", limit=1000)
        self.assertEqual(len(after), before, "job-owned PR emits no fill events")

    def test_batching_enabled_reconcile_queues_jobs_not_enqueue(self) -> None:
        from autofactory.config import MergeBatchConfig

        for number in (5, 6):
            _owner(self.db, number)
        views = [_view(n, f"autofactory/owner-{n}") for n in (5, 6)]
        gh = Gh(views=views)
        report = self._reconcile(
            views, gh, merge_batch=MergeBatchConfig(enabled=True)
        )
        self.assertTrue(report["merge_batch"]["enabled"])
        self.assertEqual(gh.arm_calls(), [])
        reasons = [row["reason"] for row in report["merge_queue"]["skipped"]]
        self.assertIn("batching_enabled", reasons)
        self.assertIsNotNone(self.db.get_item("item-merge-pr-5"))
        self.assertTrue(report["queued"])

    def test_batching_disabled_reconcile_keeps_legacy_fill(self) -> None:
        from autofactory.config import MergeBatchConfig

        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views)
        report = self._reconcile(
            views, gh, merge_batch=MergeBatchConfig(enabled=False)
        )
        self.assertFalse(report["merge_batch"]["enabled"])
        self.assertEqual(len(gh.arm_calls()), 1)
        self.assertIsNone(self.db.get_item("item-merge-pr-5"))

    def test_mutation_control_without_the_queue_read_nothing_enqueues(self) -> None:
        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views)
        with mock.patch(
            "autofactory.scheduler._merge_queue_membership",
            side_effect=PullRequestListError("probe failed"),
        ):
            report = self._reconcile(views, gh)
        self.assertEqual(report["merge_queue"]["enqueued_count"], 0)
        self.assertEqual(gh.arm_calls(), [])
        self.assertTrue(report["merge_queue"]["errors"])

    # -- never a second arm for a PR already queued/armed -------------------

    def test_queued_pr_is_not_re_enqueued(self) -> None:
        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views, queued={5})
        report = self._reconcile(views, gh)
        self.assertEqual(gh.arm_calls(), [])
        self.assertEqual(
            [row["reason"] for row in report["merge_queue"]["skipped"]],
            ["in_merge_queue"],
        )
        self.assertEqual(report["merge_queue"]["queued_before"], 1)

    def test_armed_pr_is_not_enqueued_again_and_holds_a_slot(self) -> None:
        _owner(self.db, 5)
        _owner(self.db, 6)
        views = [
            _view(5, "autofactory/owner-5", autoMergeRequest={"enabledAt": "x"}),
            _view(6, "autofactory/owner-6"),
        ]
        gh = Gh(views=views)
        report = self._reconcile(views, gh, merge_queue_depth=1)
        self.assertEqual([call[3] for call in gh.arm_calls()], [])
        reasons = [row["reason"] for row in report["merge_queue"]["skipped"]]
        self.assertIn("already_armed", reasons)
        self.assertIn("merge_queue_full", reasons)
        self.assertEqual(report["merge_queue"]["armed_pending"], 1)
        self.assertEqual(report["merge_queue"]["free_slots"], 0)

    # -- ejection: once, and only after the branch moved --------------------

    def _seed_queue_entry(self, number: int, head: str, *, entered: bool = True) -> None:
        at = time.time() - 120
        self.db.append_event(
            "pr",
            str(number),
            "pr.merge_queue_enqueued",
            payload={"pr_number": number, "head_sha": head, "at": at},
        )
        if entered:
            self.db.append_event(
                "pr",
                str(number),
                "pr.merge_queue_entered",
                payload={"pr_number": number, "head_sha": head, "at": at + 10},
            )

    def test_ejected_pr_waits_for_a_branch_update_then_rearms_once(self) -> None:
        _owner(self.db, 5)
        self._seed_queue_entry(5, HEAD)
        views = [_view(5, "autofactory/owner-5", headRefOid=HEAD)]
        gh = Gh(views=views)
        first = self._fill(views, gh)
        self.assertEqual(gh.arm_calls(), [])
        self.assertEqual([row["pr_number"] for row in first["ejected"]], [5])
        states = merge_queue_states(self.db, [5])
        self.assertEqual(states[5]["state"], "ejected")
        self.assertEqual(states[5]["ejections"], 1)
        self.assertIn("merge state", states[5]["ejection_reason"])

        moved = [_view(5, "autofactory/owner-5", headRefOid=HEAD2)]
        gh2 = Gh(views=moved)
        second = self._fill(moved, gh2)
        self.assertEqual([call[3] for call in gh2.arm_calls()], ["5"])
        self.assertTrue(second["enqueued"][0]["rearmed"])
        self.assertEqual(merge_queue_states(self.db, [5])[5]["state"], "armed")

    def test_reconcile_hands_an_ejection_to_the_merge_job_path(self) -> None:
        """The first ejection is repaired and re-gated by the merge lane."""
        _owner(self.db, 5)
        self._seed_queue_entry(5, HEAD)
        views = [_view(5, "autofactory/owner-5", headRefOid=HEAD)]
        report = self._reconcile(views, Gh(views=views))
        self.assertEqual(report["merge_queue"]["enqueued_count"], 0)
        self.assertEqual([row["pr_number"] for row in report["merge_queue"]["ejected"]], [5])
        self.assertIsNotNone(self.db.get_item("item-merge-pr-5"))

    def test_second_ejection_never_rearms(self) -> None:
        _owner(self.db, 5)
        self._seed_queue_entry(5, HEAD)
        self._fill([_view(5, "autofactory/owner-5", headRefOid=HEAD)], Gh())
        # A fix push moves the PR to HEAD2 and GitHub accepts it into the queue.
        self._fill([_view(5, "autofactory/owner-5", headRefOid=HEAD2)], Gh(queued={5}))
        gh = Gh()
        third = self._fill([_view(5, "autofactory/owner-5", headRefOid=HEAD3)], gh)
        self.assertEqual(gh.arm_calls(), [])
        reasons = [row["reason"] for row in third["skipped"]]
        self.assertIn("merge_queue_ejected_twice", reasons)
        states = merge_queue_states(self.db, [5])
        self.assertEqual(states[5]["ejections"], 2)

    # -- red or unmergeable PRs never enter the queue -----------------------

    def test_red_pr_is_never_enqueued(self) -> None:
        _owner(self.db, 5)
        views = [
            _view(
                5,
                "autofactory/owner-5",
                statusCheckRollup=[
                    {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
                ],
            )
        ]
        gh = Gh(views=views)
        report = self._reconcile(views, gh)
        self.assertEqual(gh.arm_calls(), [])
        self.assertEqual(
            [row["reason"] for row in report["merge_queue"]["skipped"]],
            ["checks_not_green"],
        )

    def test_unmergeable_and_blocked_prs_are_skipped(self) -> None:
        _owner(self.db, 5)
        _owner(self.db, 6)
        views = [
            _view(5, "autofactory/owner-5", mergeable="CONFLICTING"),
            _view(6, "autofactory/owner-6", mergeStateStatus="BLOCKED"),
        ]
        gh = Gh(views=views)
        report = self._reconcile(views, gh)
        self.assertEqual(gh.arm_calls(), [])
        self.assertEqual(
            [row["reason"] for row in report["merge_queue"]["skipped"]],
            ["not_mergeable", "merge_state_not_armable"],
        )

    # -- the configured depth is the cap ------------------------------------

    def test_depth_bounds_the_pass_to_the_free_slots(self) -> None:
        for number in (10, 11, 12):
            _owner(self.db, number)
        views = [_view(n, f"autofactory/owner-{n}") for n in (10, 11, 12)]
        gh = Gh(views=views, queued={1, 2, 3})
        report = self._reconcile(views, gh, merge_queue_depth=5)
        queue = report["merge_queue"]
        self.assertEqual(queue["queued_before"], 3)
        self.assertEqual(queue["free_slots"], 2)
        self.assertEqual([call[3] for call in gh.arm_calls()], ["10", "11"])
        self.assertEqual(queue["skipped"][-1]["reason"], "merge_queue_full")

    def test_a_full_queue_enqueues_nothing(self) -> None:
        _owner(self.db, 9)
        views = [_view(9, "autofactory/owner-9")]
        gh = Gh(views=views, queued={1, 2, 3, 4, 5})
        report = self._reconcile(views, gh, merge_queue_depth=5)
        self.assertEqual(gh.arm_calls(), [])
        self.assertEqual(report["merge_queue"]["free_slots"], 0)
        self.assertEqual(
            [row["reason"] for row in report["merge_queue"]["skipped"]],
            ["merge_queue_full"],
        )

    # -- fail-closed when no required gate check exists ---------------------

    def test_no_required_gate_check_means_no_arm(self) -> None:
        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views, rules=[])
        report = self._reconcile(views, gh)
        self.assertEqual(gh.arm_calls(), [])
        self.assertTrue(report["merge_queue"]["errors"])

    def test_disabled_switch_skips_the_probes(self) -> None:
        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views)
        report = self._reconcile(views, gh, merge_queue_fill=False)
        self.assertEqual(gh.calls, [])
        self.assertFalse(report["merge_queue"]["enabled"])

    def test_refused_arm_is_reported_not_recorded_as_queued(self) -> None:
        _owner(self.db, 5)
        views = [_view(5, "autofactory/owner-5")]
        gh = Gh(views=views, arm_rc=1)
        report = self._reconcile(views, gh)
        self.assertEqual(report["merge_queue"]["enqueued_count"], 0)
        self.assertTrue(report["merge_queue"]["errors"])
        self.assertEqual(merge_queue_states(self.db, [5]), {})

    # -- the board surface reports the states --------------------------------

    def test_pr_surface_reports_queue_state_and_waited(self) -> None:
        _owner(self.db, 5)
        self._seed_queue_entry(5, HEAD)
        views = [_view(5, "autofactory/owner-5", headRefOid=HEAD)]
        self._reconcile(views, Gh(views=views))
        response = FactoryAPI(self.db).handle("GET", "/api/prs")
        self.assertEqual(response.status, 200)
        row = next(
            entry for entry in response.body["prs"] if entry["pr_number"] == 5
        )
        self.assertEqual(row["queue"]["state"], "ejected")
        self.assertEqual(row["queue"]["ejections"], 1)
        self.assertIn("merge state", row["queue"]["ejection_reason"])
        self.assertGreater(row["queue"]["waited_s"], 100)


if __name__ == "__main__":
    unittest.main()
