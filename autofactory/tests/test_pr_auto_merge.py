"""Automatic merge-job queueing for eligible factory PRs (``pr_merge`` policy).

The pass presses the board's Merge button for PRs nobody clicked: factory
branches only, owner done (or a done merge-fix branch), no merge job, no active
repair, lane slots only. Every skip is fail-closed and one deduplicated
``pr.auto_merge_skipped`` event; no test merges anything or calls gh.
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from autofactory.autonomy import AutonomyStore
from autofactory.db import FactoryDB
from autofactory.models import GateStatus, GateType, ItemStatus, Stage
from autofactory.scheduler import FactoryScheduler, auto_queue_merge_jobs


def _view(number: int, branch: str, **overrides):
    view = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": branch,
        "url": f"https://github.com/example/repo/pull/{number}",
        "headRefOid": "a" * 40,
        "baseRefName": "main",
    }
    view.update(overrides)
    return view


def _owner(
    db: FactoryDB,
    pr: int,
    *,
    item_id: str | None = None,
    branch: str | None = None,
    stage: str = "done",
    status: str = "done",
    kind: str = "model",
    track: str = "support",
    spec: dict | None = None,
):
    item_id = item_id or f"owner-{pr}"
    return db.create_item(
        kind=kind,
        title=f"Owner of PR #{pr}",
        item_id=item_id,
        track=track,
        stage=stage,
        status=status,
        pr_branch=branch or f"autofactory/{item_id}",
        pr_url=f"https://github.com/example/repo/pull/{pr}",
        spec=spec,
        actor="test",
    )


def _repair(db: FactoryDB, pr: int, branch: str, *, stage: str = "verifying", status: str = "running"):
    return db.create_item(
        kind="maintenance",
        title=f"Fix PR #{pr}",
        item_id=f"item-merge-fix-pr-{pr}",
        track="support",
        stage=stage,
        status=status,
        pr_branch=branch,
        pr_url=f"https://github.com/example/repo/pull/{pr}",
        spec={"merge_fix": {"pr_number": pr, "head_branch": branch}},
        actor="test",
    )


class AutoQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _events(self, number: int, event_type: str) -> list:
        return self.db.list_recent_events(
            entity_type="pr", entity_id=str(number), event_type=event_type, limit=200
        )

    def test_done_owner_queues_once_through_the_board_path(self) -> None:
        owner = _owner(self.db, 5)
        report = auto_queue_merge_jobs(
            self.db, views=[_view(5, owner.pr_branch)], lane_cap=1
        )
        self.assertEqual([row["pr_number"] for row in report["queued"]], [5])
        self.assertEqual(report["queued"][0]["basis"], "item_done")
        job = self.db.get_item("item-merge-pr-5")
        self.assertIsNotNone(job)
        self.assertEqual(job.status, ItemStatus.QUEUED)
        self.assertEqual(job.spec["merge"]["source_item_id"], owner.id)
        self.assertEqual(job.spec["merge"]["requester"], "policy")
        self.assertEqual(len(self._events(5, "pr.auto_merge_queued")), 1)

        again = auto_queue_merge_jobs(
            self.db, views=[_view(5, owner.pr_branch)], lane_cap=1
        )
        self.assertEqual(again["queued"], [])
        self.assertEqual([row["reason"] for row in again["skipped"]], ["merge_job_active"])
        self.assertEqual(len(self._events(5, "pr.auto_merge_queued")), 1)
        self.assertEqual(len(self._events(5, "pr.auto_merge_skipped")), 1)

    def test_draft_closed_and_operator_branches_are_never_queued(self) -> None:
        _owner(self.db, 1)
        _owner(self.db, 2)
        _owner(self.db, 3)
        report = auto_queue_merge_jobs(
            self.db,
            views=[
                _view(1, "autofactory/owner-1", isDraft=True),
                _view(2, "autofactory/owner-2", state="CLOSED"),
                _view(3, "feature/hand-written"),
            ],
            lane_cap=3,
        )
        self.assertEqual(report["queued"], [])
        self.assertEqual(
            [row["reason"] for row in report["skipped"]],
            ["pr_draft", "pr_not_open", "branch_not_factory"],
        )
        for pr in (1, 2, 3):
            self.assertIsNone(self.db.get_item(f"item-merge-pr-{pr}"))

    def test_pr_state_unknown_is_skipped_never_guessed(self) -> None:
        _owner(self.db, 1)
        view = _view(1, "autofactory/owner-1")
        view.pop("isDraft")
        report = auto_queue_merge_jobs(self.db, views=[view], lane_cap=1)
        self.assertEqual([row["reason"] for row in report["skipped"]], ["pr_state_unknown"])
        self.assertIsNone(self.db.get_item("item-merge-pr-1"))

    def test_active_owner_is_skipped_until_it_is_done(self) -> None:
        _owner(self.db, 4, stage="verifying", status="queued")
        report = auto_queue_merge_jobs(
            self.db, views=[_view(4, "autofactory/owner-4")], lane_cap=1
        )
        self.assertEqual([row["reason"] for row in report["skipped"]], ["owning_item_active"])
        self.assertEqual(report["skipped"][0]["stage"], "verifying")
        self.assertIsNone(self.db.get_item("item-merge-pr-4"))

        self.db.transition_item(
            "owner-4",
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.QUEUED,
            actor="test",
        )
        report = auto_queue_merge_jobs(
            self.db, views=[_view(4, "autofactory/owner-4")], lane_cap=1
        )
        self.assertEqual([row["pr_number"] for row in report["queued"]], [4])

    def test_retired_owner_is_skipped(self) -> None:
        _owner(self.db, 4, stage="retired", status="retired")
        report = auto_queue_merge_jobs(
            self.db, views=[_view(4, "autofactory/owner-4")], lane_cap=1
        )
        self.assertEqual([row["reason"] for row in report["skipped"]], ["owning_item_retired"])
        self.assertIsNone(self.db.get_item("item-merge-pr-4"))

    def test_inclusion_retirement_pr_is_eligible(self) -> None:
        _owner(
            self.db,
            12,
            stage="retired",
            status="retired",
            spec={"pr_title": "Retire recipes/explore/x.yaml to attic/explore", "pr_state": "OPEN"},
        )
        report = auto_queue_merge_jobs(
            self.db, views=[_view(12, "autofactory/owner-12")], lane_cap=1
        )
        self.assertEqual([row["basis"] for row in report["queued"]], ["item_retired"])
        self.assertIsNotNone(self.db.get_item("item-merge-pr-12"))

    def test_active_repair_blocks_even_a_done_owner(self) -> None:
        _owner(self.db, 6)
        _repair(self.db, 6, "autofactory/owner-6")
        report = auto_queue_merge_jobs(
            self.db, views=[_view(6, "autofactory/owner-6")], lane_cap=1
        )
        self.assertEqual([row["reason"] for row in report["skipped"]], ["repair_active"])
        self.assertEqual(report["skipped"][0]["fix_item_id"], "item-merge-fix-pr-6")
        self.assertIsNone(self.db.get_item("item-merge-pr-6"))

    def test_done_repair_branch_without_an_owner_still_queues(self) -> None:
        _repair(self.db, 7, "autofactory/item-merge-fix-pr-7", stage="done", status="done")
        report = auto_queue_merge_jobs(
            self.db, views=[_view(7, "autofactory/item-merge-fix-pr-7")], lane_cap=1
        )
        self.assertEqual([row["basis"] for row in report["queued"]], ["merge_fix"])
        self.assertEqual(report["queued"][0]["item_id"], "item-merge-fix-pr-7")

    def test_unknown_owner_skips_with_one_deduplicated_event(self) -> None:
        views = [_view(9, "autofactory/nobody-recorded-this")]
        first = auto_queue_merge_jobs(self.db, views=views, lane_cap=1)
        second = auto_queue_merge_jobs(self.db, views=views, lane_cap=1)
        self.assertEqual([row["reason"] for row in first["skipped"]], ["owning_item_unknown"])
        self.assertEqual([row["reason"] for row in second["skipped"]], ["owning_item_unknown"])
        self.assertIsNone(self.db.get_item("item-merge-pr-9"))
        self.assertEqual(len(self._events(9, "pr.auto_merge_skipped")), 1)

    def test_lane_cap_queues_only_the_free_slots(self) -> None:
        _owner(self.db, 1)
        _owner(self.db, 2)
        _owner(self.db, 3)
        self.db.request_pr_merge(1, requester="operator")
        report = auto_queue_merge_jobs(
            self.db,
            views=[
                _view(1, "autofactory/owner-1"),
                _view(2, "autofactory/owner-2"),
                _view(3, "autofactory/owner-3"),
            ],
            lane_cap=2,
        )
        self.assertEqual([row["pr_number"] for row in report["queued"]], [2])
        self.assertEqual(
            [row["reason"] for row in report["skipped"]],
            ["merge_job_active", "at_merge_lane_limit"],
        )
        self.assertIsNotNone(self.db.get_item("item-merge-pr-2"))
        self.assertIsNone(self.db.get_item("item-merge-pr-3"))

    def test_terminal_merge_job_is_never_recreated(self) -> None:
        _owner(self.db, 8)
        self.db.create_item(
            kind="merge_pr",
            title="Merge PR #8",
            item_id="item-merge-pr-8",
            track="support",
            stage="done",
            status="done",
            pr_branch="autofactory/owner-8",
            pr_url="https://github.com/example/repo/pull/8",
            spec={"merge": {"pr_number": 8, "state": "merged"}},
            actor="test",
        )
        report = auto_queue_merge_jobs(
            self.db, views=[_view(8, "autofactory/owner-8")], lane_cap=1
        )
        self.assertEqual([row["reason"] for row in report["skipped"]], ["merge_job_terminal"])
        self.assertEqual(self._events(8, "pr.auto_merge_queued"), [])


class SchedulerPassTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.dir = Path(self._td.name)
        self.db = FactoryDB(self.dir / "factory.db")
        self.db.initialize()
        self.policy = self.dir / "gate-autonomy.json"
        self.store = AutonomyStore(self.policy)
        self.views: list[dict] = []
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda row: None},
            autonomy_store=self.store,
            pr_list_fn=lambda: self.views,
            clock=lambda: 1000.0,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_switch_off_queues_nothing(self) -> None:
        self.policy.write_text('{"pr_merge": false}', encoding="utf-8")
        _owner(self.db, 1)
        self.views = [_view(1, "autofactory/owner-1")]
        self.scheduler.tick(max_dispatches=2)
        self.assertIsNone(self.db.get_item("item-merge-pr-1"))
        self.assertTrue(self.store.pr_merge() is False)

    def test_one_tick_resolves_a_gate_and_queues_a_merge_without_duplicates(self) -> None:
        gate_item = self.db.create_item(
            kind="model",
            title="Needs fit approval",
            item_id="fit-item",
            track="production",
            stage="fit_assessment",
            status="queued",
            actor="test",
        )
        gate = self.db.open_gate(
            gate_item.id, GateType.POST_FIT, "fit ok", pause_item=True
        )
        _owner(self.db, 2)
        self.views = [_view(2, "autofactory/owner-2")]
        self.scheduler.tick(max_dispatches=2)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertIsNotNone(self.db.get_item("item-merge-pr-2"))
        # No support handler is registered, so the job stays queued for the next
        # real dispatch; the policy pass must not create a second one.
        self.scheduler.tick(max_dispatches=2)
        self.assertEqual(
            len([i for i in self.db.list_items() if i.id == "item-merge-pr-2"]), 1
        )
        self.assertEqual(
            len(self.db.list_recent_events(
                entity_type="pr", entity_id="2",
                event_type="pr.auto_merge_queued", limit=10,
            )),
            1,
        )

    def test_listing_failure_and_cache_never_block_the_tick(self) -> None:
        calls = {"n": 0}

        def flaky() -> list[dict]:
            calls["n"] += 1
            raise RuntimeError("gh auth expired")

        scheduler = FactoryScheduler(
            self.db,
            autonomy_store=self.store,
            pr_list_fn=flaky,
            clock=lambda: 1000.0,
            pr_list_ttl_s=60.0,
        )
        _owner(self.db, 3)
        report = scheduler.tick(max_dispatches=1)
        self.assertFalse(report.errors)
        scheduler.tick(max_dispatches=1)
        self.assertEqual(calls["n"], 1)  # the failure is cached for the TTL window
        self.assertIsNone(self.db.get_item("item-merge-pr-3"))


if __name__ == "__main__":
    unittest.main()
