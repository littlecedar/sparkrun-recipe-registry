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
from unittest import mock

from autofactory.autonomy import AutonomyStore
from autofactory.db import FactoryDB
from autofactory.models import GateStatus, GateType, ItemStatus, Stage
from autofactory.pipeline import merge as merge_mod
from autofactory.pipeline import merge_blockers as mb
from autofactory.pipeline.merge import (
    MergeError,
    linked_pr_number,
    pr_input_state,
    repair_effectiveness,
    repair_supersession,
)
from autofactory.scheduler import (
    MAX_AUTO_MERGE_RETRIES,
    MAX_FLAKE_RETRIES,
    FactoryScheduler,
    auto_queue_merge_jobs,
    auto_retry_blocked_merges,
    classify_open_pull_requests,
)


def _view(number: int, branch: str, **overrides):
    view = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": branch,
        "url": f"https://github.com/example/repo/pull/{number}",
        "headRefOid": "b" * 40,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [
            {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ],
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
        spec={"merge_fix": {"pr_number": pr, "head_branch": branch, "head_sha": "a" * 40}},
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

    def test_draft_closed_and_foreign_orphan_branches_are_never_queued(self) -> None:
        _owner(self.db, 1)
        _owner(self.db, 2)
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
            ["pr_draft", "pr_not_open", "owning_item_unknown"],
        )
        for pr in (1, 2, 3):
            self.assertIsNone(self.db.get_item(f"item-merge-pr-{pr}"))

    def test_non_factory_ready_pr_routes_through_the_merge_system(self) -> None:
        owner = _owner(self.db, 4, branch="feature/operator-change")
        report = auto_queue_merge_jobs(
            self.db,
            views=[_view(4, "feature/operator-change")],
            lane_cap=1,
        )
        self.assertEqual([row["pr_number"] for row in report["queued"]], [4])
        self.assertEqual(report["queued"][0]["basis"], "item_done")
        job = self.db.get_item("item-merge-pr-4")
        self.assertIsNotNone(job)
        self.assertEqual(job.spec["merge"]["source_item_id"], owner.id)
        self.assertEqual(job.spec["merge"]["requester"], "policy")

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
            gate_item.id,
            GateType.SHIP_OR_RETIRE,
            "ship ok",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship?",
            },
            pause_item=True,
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


class RetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _block_job(
        self,
        pr: int,
        *,
        reason: str = "",
        retries: int = 0,
        requester: str = "test",
    ) -> str:
        state = self.db.request_pr_merge(pr, requester=requester)
        job_id = state["item_id"]
        job = self.db.get_item(job_id)
        spec = dict(job.spec if isinstance(job.spec, dict) else {})
        merge = dict(spec.get("merge") or {})
        merge["blocked_reason"] = reason
        if retries:
            merge["auto_retries"] = retries
        self.db.update_item(job_id, actor="test", spec={**spec, "merge": merge})
        self.db.transition_item(
            job_id,
            to_status=ItemStatus.BLOCKED,
            expected_status=ItemStatus.QUEUED,
            actor="test",
            reason=reason or "blocked for the test",
        )
        return job_id

    def _repair_done(
        self, pr: int, branch: str, *, validated_head: str = ""
    ) -> str:
        item = _repair(self.db, pr, branch)
        if validated_head:
            spec = dict(item.spec)
            spec["support"] = {
                "artifacts": {"commit_sha": validated_head},
                "last_validation": {"ok": True},
            }
            item = self.db.update_item(item.id, actor="test", spec=spec)
        self.db.transition_item(
            item.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        return item.id

    def _job(self, pr: int):
        return self.db.get_item(f"item-merge-pr-{pr}")

    def _v2_block(
        self,
        pr: int,
        *,
        reason: str = "local gate is red: tests failed",
        block_seq: int = 1,
        blocker: dict | None = None,
        retries: int = 0,
        wait_started_at: str = "",
    ) -> str:
        job_id = self._block_job(pr, reason=reason, retries=retries)
        job = self.db.get_item(job_id)
        spec = dict(job.spec)
        merge = dict(spec["merge"])
        merge.update(
            {
                "block_seq": block_seq,
                "blocked_at": "2026-12-20T00:00:00Z",
                "wait_started_at": wait_started_at or "2026-12-20T00:00:00Z",
            }
        )
        if blocker is not None:
            merge["blocker"] = blocker
        self.db.update_item(job_id, actor="test", spec={**spec, "merge": merge})
        return job_id

    def _scoped_repair(
        self,
        pr: int,
        branch: str,
        *,
        block_seq: int = 1,
        head: str = "a" * 40,
        item_id: str = "",
        done: bool = True,
    ):
        item = _repair(self.db, pr, branch)
        if item_id:
            item = self.db.create_item(
                kind="maintenance",
                title=f"Fix PR #{pr}",
                item_id=item_id,
                track="support",
                stage="verifying",
                status="running",
                pr_branch=branch,
                pr_url=f"https://github.com/example/repo/pull/{pr}",
                spec={
                    "merge_fix": {
                        "pr_number": pr,
                        "head_branch": branch,
                        "head_sha": head,
                    }
                },
                actor="test",
            )
        spec = dict(item.spec)
        fix = dict(spec.get("merge_fix") or {})
        fix.update(
            {
                "pr_number": pr,
                "head_branch": branch,
                "head_sha": head,
                "block_seq": block_seq,
            }
        )
        item = self.db.update_item(
            item.id, actor="test", spec={**spec, "merge_fix": fix}
        )
        if done:
            item = self.db.transition_item(
                item.id,
                to_stage=Stage.DONE,
                to_status=ItemStatus.DONE,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
        return item

    def _retried_events(self, pr: int) -> list:
        return self.db.list_recent_events(
            entity_type="pr", entity_id=str(pr), event_type="pr.auto_merge_retried", limit=50
        )

    def test_repair_done_after_block_rearms_once(self) -> None:
        owner = _owner(self.db, 20)
        job_id = self._block_job(20)
        repair_id = self._repair_done(20, owner.pr_branch)
        report = auto_retry_blocked_merges(self.db, views=[_view(20, owner.pr_branch)])
        self.assertEqual([row["pr_number"] for row in report["retried"]], [20])
        self.assertEqual(report["retried"][0]["repair_item_id"], repair_id)
        job = self._job(20)
        self.assertEqual(job.status, ItemStatus.QUEUED)
        self.assertEqual(job.spec["merge"]["auto_retries"], 1)
        self.assertEqual(len(self._retried_events(20)), 1)

        again = auto_retry_blocked_merges(self.db, views=[_view(20, owner.pr_branch)])
        self.assertEqual(again["retried"], [])
        self.assertEqual(again["skipped"], [])
        self.assertEqual(self._job(20).status, ItemStatus.QUEUED)
        self.assertEqual(len(self._retried_events(20)), 1)

    def test_repair_done_after_block_rearms_when_owner_retired(self) -> None:
        owner = _owner(self.db, 31, stage="retired", status="retired")
        self._block_job(31)
        repair_id = self._repair_done(31, owner.pr_branch)
        view = _view(31, owner.pr_branch)
        plan = classify_open_pull_requests(self.db, views=[view], lane_cap=None)
        self.assertEqual(plan["rows"][0]["action"], "repair")
        self.assertEqual(plan["rows"][0]["reason"], "retry_pending")
        report = auto_retry_blocked_merges(self.db, views=[view])
        self.assertEqual([row["pr_number"] for row in report["retried"]], [31])
        self.assertEqual(report["retried"][0]["repair_item_id"], repair_id)
        job = self._job(31)
        self.assertEqual(job.status, ItemStatus.QUEUED)
        self.assertEqual(job.spec["merge"]["auto_retries"], 1)
        self.assertEqual(len(self._retried_events(31)), 1)

    def test_repair_done_with_an_unchanged_head_is_not_retried(self) -> None:
        owner = _owner(self.db, 27)
        self._block_job(27)
        self._repair_done(27, owner.pr_branch)
        report = auto_retry_blocked_merges(
            self.db, views=[_view(27, owner.pr_branch, headRefOid="a" * 40)]
        )
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_head_unchanged"]
        )
        self.assertEqual(self._job(27).status, ItemStatus.BLOCKED)
        self.assertEqual(self._retried_events(27), [])

    def test_repair_done_with_a_red_check_is_not_retried(self) -> None:
        owner = _owner(self.db, 28)
        self._block_job(28)
        self._repair_done(28, owner.pr_branch)
        report = auto_retry_blocked_merges(
            self.db,
            views=[
                _view(
                    28,
                    owner.pr_branch,
                    statusCheckRollup=[
                        {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
                    ],
                )
            ],
        )
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_check_not_green"]
        )
        self.assertEqual(self._job(28).status, ItemStatus.BLOCKED)
        self.assertEqual(self._retried_events(28), [])

    def test_repair_done_without_a_recorded_head_is_not_retried(self) -> None:
        owner = _owner(self.db, 29)
        self._block_job(29)
        item = _repair(self.db, 29, owner.pr_branch)
        self.db.update_item(
            item.id,
            actor="test",
            spec={"merge_fix": {"pr_number": 29, "head_branch": owner.pr_branch}},
        )
        self.db.transition_item(
            item.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        report = auto_retry_blocked_merges(self.db, views=[_view(29, owner.pr_branch)])
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_head_unknown"]
        )
        self.assertEqual(self._job(29).status, ItemStatus.BLOCKED)

    def test_repair_still_active_is_not_retried(self) -> None:
        owner = _owner(self.db, 21)
        self._block_job(21)
        _repair(self.db, 21, owner.pr_branch)
        report = auto_retry_blocked_merges(self.db, views=[_view(21, owner.pr_branch)])
        self.assertEqual([row["reason"] for row in report["skipped"]], ["retry_repair_active"])
        self.assertEqual(self._job(21).status, ItemStatus.BLOCKED)
        self.assertEqual(self._retried_events(21), [])

    def test_repair_done_before_the_block_is_not_a_retry_basis(self) -> None:
        owner = _owner(self.db, 22)
        self._repair_done(22, owner.pr_branch)
        self._block_job(22, reason="checks failed: gate")
        report = auto_retry_blocked_merges(self.db, views=[_view(22, owner.pr_branch)])
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_before_block"]
        )
        self.assertEqual(self._job(22).status, ItemStatus.BLOCKED)
        self.assertEqual(self._retried_events(22), [])

    def test_active_owner_blocks_the_retry(self) -> None:
        _owner(self.db, 23, stage="verifying", status="queued")
        self._block_job(23)
        self._repair_done(23, "autofactory/owner-23")
        report = auto_retry_blocked_merges(self.db, views=[_view(23, "autofactory/owner-23")])
        self.assertEqual([row["reason"] for row in report["skipped"]], ["owning_item_active"])
        self.assertEqual(self._job(23).status, ItemStatus.BLOCKED)

    def test_awaiting_merge_repair_head_unblocks_the_retry(self) -> None:
        owner = _owner(
            self.db,
            41,
            stage="verifying",
            status="awaiting_merge",
            spec={
                "support": {
                    "artifacts": {"commit_sha": "a" * 40},
                    "last_validation": {"ok": True},
                }
            },
        )
        self._block_job(41, reason="rebase onto main conflicted; paths: README.md")
        repair = _repair(self.db, 41, owner.pr_branch)
        repair = self.db.update_item(
            repair.id,
            actor="test",
            spec={
                **repair.spec,
                "support": {
                    "artifacts": {"commit_sha": "b" * 40},
                    "last_validation": {"ok": True},
                },
            },
        )
        self.db.transition_item(
            repair.id,
            to_stage=Stage.VERIFYING,
            to_status=ItemStatus.AWAITING_MERGE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        report = auto_retry_blocked_merges(self.db, views=[_view(41, owner.pr_branch)])
        self.assertEqual([row["pr_number"] for row in report["retried"]], [41])
        self.assertEqual(self._job(41).status, ItemStatus.QUEUED)

    def test_operator_merge_button_job_retries_on_a_non_factory_branch(self) -> None:
        owner = _owner(
            self.db,
            40,
            branch="feature/operator-change",
            stage="verifying",
            status="queued",
        )
        self._block_job(40, reason="local gate is red: push-gate failed", requester="operator")
        self._repair_done(40, owner.pr_branch)
        view = _view(40, owner.pr_branch)
        plan = classify_open_pull_requests(self.db, views=[view], lane_cap=None)
        self.assertEqual(plan["rows"][0]["action"], "repair")
        self.assertEqual(plan["rows"][0]["reason"], "retry_pending")
        report = auto_retry_blocked_merges(self.db, views=[view])
        self.assertEqual([row["pr_number"] for row in report["retried"]], [40])
        self.assertEqual(self._job(40).status, ItemStatus.QUEUED)

    def test_draft_operator_job_is_not_retried(self) -> None:
        owner = _owner(self.db, 41, branch="feature/draft-change")
        self._block_job(41, reason="local gate is red", requester="operator")
        self._repair_done(41, owner.pr_branch)
        report = auto_retry_blocked_merges(
            self.db, views=[_view(41, owner.pr_branch, isDraft=True)]
        )
        self.assertEqual([row["reason"] for row in report["skipped"]], ["retry_pr_draft"])
        self.assertEqual(self._job(41).status, ItemStatus.BLOCKED)

    def test_repair_head_unblocks_owner_waiting_on_an_unrelated_gate(self) -> None:
        owner = _owner(
            self.db,
            31,
            stage="verifying",
            status="blocked",
            spec={
                "support": {
                    "artifacts": {"commit_sha": "a" * 40},
                    "last_validation": {"ok": True},
                }
            },
        )
        self._block_job(31, reason="local gate is red: push-gate failed")
        self._repair_done(31, owner.pr_branch, validated_head="b" * 40)
        report = auto_retry_blocked_merges(
            self.db, views=[_view(31, owner.pr_branch)]
        )
        self.assertEqual([row["pr_number"] for row in report["retried"]], [31])
        self.assertEqual(self._job(31).status, ItemStatus.QUEUED)

    def test_unvalidated_later_head_move_does_not_unblock_owner(self) -> None:
        owner = _owner(
            self.db,
            30,
            stage="verifying",
            status="blocked",
            spec={"support": {"artifacts": {"commit_sha": "a" * 40}}},
        )
        self._block_job(30, reason="local gate is red: push-gate failed")
        self._repair_done(30, owner.pr_branch, validated_head="b" * 40)
        report = auto_retry_blocked_merges(
            self.db,
            views=[_view(30, owner.pr_branch, headRefOid="c" * 40)],
        )
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["owning_item_active"]
        )
        self.assertEqual(self._job(30).status, ItemStatus.BLOCKED)

    def test_batch_repair_head_unblocks_non_host_owner(self) -> None:
        owner = _owner(
            self.db,
            32,
            stage="verifying",
            status="blocked",
            spec={"support": {"artifacts": {"commit_sha": "a" * 40}}},
        )
        self._block_job(32, reason="local gate is red: push-gate failed")
        repair = self.db.create_item(
            kind="maintenance",
            title="Repair 2 PRs",
            item_id="item-merge-fix-pr-32",
            track="support",
            stage="verifying",
            status="running",
            pr_branch="autofactory/other-owner",
            pr_url="https://github.com/example/repo/pull/30",
            spec={
                "merge_fix": {
                    "pr_number": 30,
                    "head_branch": "autofactory/other-owner",
                    "head_sha": "a" * 40,
                },
                "merge_fix_batch": {
                    "class": "stated_counts",
                    "members": [
                        {
                            "pr_number": 30,
                            "head_branch": "autofactory/other-owner",
                            "head_sha": "a" * 40,
                        },
                        {
                            "pr_number": 32,
                            "head_branch": owner.pr_branch,
                            "head_sha": "a" * 40,
                            "outcome": "fixed",
                            "commit_sha": "b" * 40,
                        },
                    ],
                },
            },
            actor="test",
        )
        self.db.transition_item(
            repair.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        report = auto_retry_blocked_merges(
            self.db, views=[_view(32, owner.pr_branch)]
        )
        self.assertEqual([row["pr_number"] for row in report["retried"]], [32])
        self.assertEqual(self._job(32).status, ItemStatus.QUEUED)

    def test_rearm_clears_stale_conflict_verdict(self) -> None:
        owner = _owner(self.db, 33)
        job_id = self._block_job(33, reason="conflict")
        job = self.db.get_item(job_id)
        spec = dict(job.spec)
        spec["merge"] = {
            **spec["merge"],
            "conflict_verdict": True,
            "conflict_signature": "f" * 40,
            "previous_conflict_signature": "f" * 40,
        }
        self.db.update_item(job_id, actor="test", spec=spec)
        state = self.db.request_pr_merge(
            33,
            requester="operator",
            source_item_id=owner.id,
            pr_url="https://github.com/example/repo/pull/33",
        )
        self.assertTrue(state["ok"])
        merge = self._job(33).spec["merge"]
        self.assertFalse(merge.get("conflict_verdict"))
        self.assertEqual(merge.get("conflict_signature"), "f" * 40)
        self.assertEqual(merge.get("previous_conflict_signature"), "f" * 40)

    def test_direct_requeue_block_clears_stale_conflict_verdict(self) -> None:
        _owner(self.db, 34)
        job_id = self._block_job(34, reason="conflict")
        job = self.db.get_item(job_id)
        spec = dict(job.spec)
        spec["merge"] = {**spec["merge"], "conflict_verdict": True}
        self.db.update_item(job_id, actor="test", spec=spec)
        self.db.transition_item(
            job_id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.BLOCKED,
            actor="test",
            reason="requeue a parked merge job",
        )
        job = self.db.transition_item(
            job_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            actor="test",
            reason="run the requeued merge job",
        )
        merge_mod._block(
            self.db,
            job,
            dict(job.spec["merge"]),
            "local gate is red: push-gate failed",
            actor="test",
            step="local_gate",
        )
        self.assertFalse(self._job(34).spec["merge"].get("conflict_verdict"))

    def test_dirty_pr_is_not_retried(self) -> None:
        owner = _owner(self.db, 24)
        self._block_job(24)
        self._repair_done(24, owner.pr_branch)
        view = _view(24, owner.pr_branch, mergeable="CONFLICTING")
        report = auto_retry_blocked_merges(self.db, views=[view])
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_pr_not_mergeable"]
        )
        self.assertEqual(self._job(24).status, ItemStatus.BLOCKED)

    def test_retry_limit_stops_the_loop(self) -> None:
        owner = _owner(self.db, 25)
        self._block_job(25, retries=2)
        self._repair_done(25, owner.pr_branch)
        report = auto_retry_blocked_merges(self.db, views=[_view(25, owner.pr_branch)])
        self.assertEqual([row["reason"] for row in report["skipped"]], ["retry_limit"])
        self.assertEqual(self._job(25).status, ItemStatus.BLOCKED)
        self.assertEqual(self._retried_events(25), [])

    def test_red_block_without_a_repair_card_creates_it_and_stays_blocked(self) -> None:
        owner = _owner(self.db, 26)
        self._block_job(26, reason="checks failed: gate")
        views = [_view(26, owner.pr_branch)]
        report = auto_retry_blocked_merges(self.db, views=views)
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_created"]
        )
        fix = self.db.get_item("item-merge-fix-pr-26")
        self.assertIsNotNone(fix)
        self.assertEqual(fix.spec["merge_fix"]["pr_number"], 26)
        self.assertEqual(self._job(26).status, ItemStatus.BLOCKED)
        again = auto_retry_blocked_merges(self.db, views=views)
        self.assertEqual([row["reason"] for row in again["skipped"]], ["retry_repair_active"])
        self.assertEqual(self._job(26).status, ItemStatus.BLOCKED)

    def test_old_done_card_is_not_reused_for_a_new_block(self) -> None:
        owner = _owner(self.db, 40)
        conflict = mb.make_blocker(
            cls="conflict",
            source="rebase",
            reason="rebase conflicted; paths: recipes/x.yaml",
            paths=["recipes/x.yaml"],
            head_sha="a" * 40,
            base_sha="b" * 40,
        )
        self._v2_block(
            40,
            reason="rebase conflicted; paths: recipes/x.yaml",
            block_seq=1,
            blocker=conflict,
        )
        old = self._scoped_repair(40, owner.pr_branch, block_seq=0)
        report = auto_retry_blocked_merges(
            self.db, views=[_view(40, owner.pr_branch, mergeable="MERGEABLE")]
        )
        self.assertEqual(report["retried"], [])
        self.assertEqual(report["skipped"][0]["reason"], "retry_repair_created")
        active = self.db.get_item("item-merge-fix-pr-40-b1")
        self.assertIsNotNone(active)
        self.assertNotEqual(active.id, old.id)
        self.assertEqual(active.spec["merge_fix"]["block_seq"], 1)
        self.assertEqual(
            self._job(40).spec["merge"]["fix_item_id"], "item-merge-fix-pr-40-b1"
        )

    def test_current_block_card_is_not_duplicated(self) -> None:
        owner = _owner(self.db, 41)
        blocker = mb.make_blocker(
            cls="conflict",
            source="rebase",
            reason="rebase conflicted; paths: recipes/x.yaml",
            paths=["recipes/x.yaml"],
            head_sha="a" * 40,
            base_sha="b" * 40,
        )
        self._v2_block(
            41,
            reason="rebase conflicted; paths: recipes/x.yaml",
            block_seq=1,
            blocker=blocker,
        )
        first = auto_retry_blocked_merges(
            self.db, views=[_view(41, owner.pr_branch)]
        )
        self.assertEqual([row["reason"] for row in first["skipped"]], ["retry_repair_created"])
        second = auto_retry_blocked_merges(
            self.db, views=[_view(41, owner.pr_branch)]
        )
        self.assertEqual([row["reason"] for row in second["skipped"]], ["retry_repair_active"])
        cards = [
            item
            for item in self.db.list_items()
            if isinstance((item.spec or {}).get("merge_fix"), dict)
            and int(item.spec["merge_fix"].get("pr_number") or 0) == 41
        ]
        self.assertEqual(len(cards), 1)

    def test_legacy_head_unknown_card_is_recreated(self) -> None:
        owner = _owner(self.db, 42)
        self._v2_block(
            42,
            reason="CI is not green: tests failed",
            block_seq=1,
            blocker=mb.make_blocker(
                cls="code_red", source="ci", reason="CI is not green", head_sha="a" * 40
            ),
        )
        done = self._scoped_repair(42, owner.pr_branch, block_seq=1)
        spec = dict(done.spec)
        fix = dict(spec["merge_fix"])
        fix.pop("head_sha", None)
        self.db.update_item(done.id, actor="test", spec={**spec, "merge_fix": fix})
        report = auto_retry_blocked_merges(
            self.db, views=[_view(42, owner.pr_branch)]
        )
        self.assertEqual(report["retried"], [])
        self.assertEqual(report["skipped"][0]["reason"], "retry_repair_recreated")
        fresh_id = report["skipped"][0]["fix_item_id"]
        self.assertNotEqual(fresh_id, done.id)
        self.assertIsNotNone(self.db.get_item(fresh_id))
        self.assertEqual(self._job(42).status, ItemStatus.BLOCKED)

    def test_unknown_mergeable_probe_retries_only_when_it_resolves(self) -> None:
        owner = _owner(self.db, 43)
        flake = mb.make_blocker(
            cls="flake", source="ci", reason="check cancelled", head_sha="a" * 40
        )
        self._v2_block(43, reason="check cancelled", block_seq=1, blocker=flake)
        unknown_view = _view(43, owner.pr_branch, mergeable="UNKNOWN")
        with mock.patch.object(
            merge_mod, "probe_pr_merge_view", return_value=unknown_view
        ):
            report = auto_retry_blocked_merges(
                self.db, views=[unknown_view], repo_dir=Path("/tmp")
            )
        self.assertEqual(
            [row["reason"] for row in report["skipped"]],
            ["retry_pr_mergeable_unknown"],
        )
        self.assertEqual(self._job(43).status, ItemStatus.BLOCKED)
        resolved = _view(43, owner.pr_branch, mergeable="MERGEABLE")
        with mock.patch.object(
            merge_mod, "probe_pr_merge_view", return_value=resolved
        ):
            retried = auto_retry_blocked_merges(
                self.db, views=[unknown_view], repo_dir=Path("/tmp")
            )
        self.assertEqual([row["pr_number"] for row in retried["retried"]], [43])
        self.assertEqual(retried["retried"][0]["basis"], "transient_cleared")

    def test_flake_and_infra_same_head_green_rearm_without_a_card(self) -> None:
        for number, klass in ((44, "flake"), (45, "infra")):
            with self.subTest(klass=klass):
                owner = _owner(self.db, number)
                reason = (
                    "check cancelled"
                    if klass == "flake"
                    else "No space left on device"
                )
                blocker = mb.make_blocker(
                    cls=klass, source="ci", reason=reason, head_sha="a" * 40
                )
                self._v2_block(
                    number, reason=reason, block_seq=1, blocker=blocker
                )
                report = auto_retry_blocked_merges(
                    self.db,
                    views=[
                        _view(
                            number,
                            owner.pr_branch,
                            headRefOid="a" * 40,
                            statusCheckRollup=[
                                {
                                    "name": "gate",
                                    "status": "COMPLETED",
                                    "conclusion": "SUCCESS",
                                }
                            ],
                        )
                    ],
                )
                self.assertEqual([row["pr_number"] for row in report["retried"]], [number])
                event = report["retried"][0]
                self.assertEqual(event["basis"], "transient_cleared")
                self.assertEqual(event["repair_item_id"], "")
                cards = [
                    item
                    for item in self.db.list_items()
                    if isinstance((item.spec or {}).get("merge_fix"), dict)
                    and int(item.spec["merge_fix"].get("pr_number") or 0) == number
                ]
                self.assertEqual(cards, [])
                self.assertEqual(self._job(number).status, ItemStatus.QUEUED)

    def test_transient_budget_is_bounded_per_block_and_head(self) -> None:
        owner = _owner(self.db, 46)
        blocker = mb.make_blocker(
            cls="flake", source="ci", reason="check cancelled", head_sha="a" * 40
        )
        self._v2_block(46, reason="check cancelled", block_seq=1, blocker=blocker)
        job = self._job(46)
        spec = dict(job.spec)
        merge = dict(spec["merge"])
        merge["flake_retries"] = {f"1:{'a' * 40}": MAX_FLAKE_RETRIES}
        self.db.update_item(job.id, actor="test", spec={**spec, "merge": merge})
        view = _view(46, owner.pr_branch, headRefOid="a" * 40)
        bounded = auto_retry_blocked_merges(self.db, views=[view])
        self.assertEqual(bounded["retried"], [])
        self.assertEqual(bounded["skipped"][0]["reason"], "retry_flake_limit")
        # A new block has its own budget key, so the same head can retry once.
        job = self._job(46)
        spec = dict(job.spec)
        merge = dict(spec["merge"])
        merge["block_seq"] = 2
        self.db.update_item(job.id, actor="test", spec={**spec, "merge": merge})
        next_block = auto_retry_blocked_merges(self.db, views=[view])
        self.assertEqual([row["pr_number"] for row in next_block["retried"]], [46])
        self.assertEqual(next_block["retried"][0]["retry"], 1)

    def test_skip_audit_is_deduplicated_per_block(self) -> None:
        owner = _owner(self.db, 47)
        self._v2_block(
            47,
            reason="CI is not green: tests failed",
            block_seq=1,
            blocker=mb.make_blocker(
                cls="code_red", source="ci", reason="CI is not green", head_sha="a" * 40
            ),
        )
        view = _view(47, owner.pr_branch, mergeable="MERGEABLE")
        auto_retry_blocked_merges(self.db, views=[view])
        self._scoped_repair(47, owner.pr_branch, block_seq=1)
        auto_retry_blocked_merges(self.db, views=[view])
        events = self._retried_events(47)
        skipped = self.db.list_recent_events(
            entity_type="pr",
            entity_id="47",
            event_type="pr.auto_merge_skipped",
            limit=50,
        )
        self.assertEqual(events, [])
        # One skip for the created card, one for its active state per block.
        reasons = [event.payload["reason"] for event in skipped]
        self.assertIn("retry_repair_created", reasons)
        self.assertEqual(reasons.count("retry_repair_active"), 1)
        job = self._job(47)
        spec = dict(job.spec)
        merge = dict(spec["merge"])
        merge["block_seq"] = 2
        merge["blocked_at"] = "2026-12-21T00:00:00Z"
        self.db.update_item(job.id, actor="test", spec={**spec, "merge": merge})
        repair_card = self.db.get_item("item-merge-fix-pr-47")
        fix_spec = dict(repair_card.spec)
        fix = dict(fix_spec["merge_fix"])
        fix["block_seq"] = 2
        self.db.update_item(
            repair_card.id, actor="test", spec={**fix_spec, "merge_fix": fix}
        )
        auto_retry_blocked_merges(self.db, views=[view])
        skipped2 = self.db.list_recent_events(
            entity_type="pr",
            entity_id="47",
            event_type="pr.auto_merge_skipped",
            limit=50,
        )
        reasons2 = [event.payload["reason"] for event in skipped2]
        self.assertEqual(reasons2.count("retry_repair_created"), 2)
        self.assertTrue(
            any(
                event.payload.get("reason") == "retry_repair_created"
                and event.payload.get("block_seq") == 2
                for event in skipped2
            )
        )

    def test_active_owner_pauses_and_resets_wait_clock(self) -> None:
        _owner(self.db, 48, stage="verifying", status="queued")
        self._v2_block(48, reason="local gate is red", block_seq=1)
        self._scoped_repair(48, "autofactory/owner-48", block_seq=1)
        report = auto_retry_blocked_merges(
            self.db, views=[_view(48, "autofactory/owner-48")]
        )
        self.assertEqual([row["reason"] for row in report["skipped"]], ["owning_item_active"])
        merge = self._job(48).spec["merge"]
        self.assertNotEqual(merge["wait_started_at"], "2026-12-20T00:00:00Z")
        self.assertEqual(merge["block_seq"], 1)


class RetrySwitchTests(unittest.TestCase):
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
            autonomy_store=self.store,
            pr_list_fn=lambda: self.views,
            clock=lambda: 1000.0,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_switch_off_leaves_a_repairable_blocked_job_alone(self) -> None:
        self.policy.write_text('{"pr_merge": false}', encoding="utf-8")
        owner = _owner(self.db, 27)
        state = self.db.request_pr_merge(27, requester="test")
        self.db.transition_item(
            state["item_id"],
            to_status=ItemStatus.BLOCKED,
            expected_status=ItemStatus.QUEUED,
            actor="test",
            reason="local gate is red",
        )
        repair = _repair(self.db, 27, owner.pr_branch)
        self.db.transition_item(
            repair.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        self.views = [_view(27, owner.pr_branch)]
        self.scheduler.tick(max_dispatches=1)
        self.assertEqual(self.db.get_item("item-merge-pr-27").status, ItemStatus.BLOCKED)
        self.assertEqual(
            self.db.list_recent_events(
                entity_type="pr", entity_id="27",
                event_type="pr.auto_merge_retried", limit=10,
            ),
            [],
        )


class RepairEffectivenessTests(unittest.TestCase):
    def _item(self, *, old_head: str = "a" * 40, output: str = ""):
        db = FactoryDB(":memory:")
        db.initialize()
        self.addCleanup(db.close)
        _repair(db, 30, "autofactory/owner-30")
        item = db.get_item("item-merge-fix-pr-30")
        if old_head != "a" * 40 or output:
            fix = {
                "pr_number": 30,
                "head_branch": item.pr_branch,
                "head_sha": old_head,
            }
            if output:
                fix["output"] = output
            db.update_item(
                item.id,
                actor="test",
                spec={"merge_fix": fix},
            )
            item = db.get_item(item.id)
        return item

    def _probe(self, **overrides):
        view = {
            "state": "OPEN",
            "headRefOid": "b" * 40,
            "statusCheckRollup": [
                {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
            ],
        }
        view.update(overrides)
        return lambda number: view

    def test_effective_when_the_head_moves_and_checks_go_green(self) -> None:
        effective, reason, evidence = repair_effectiveness(
            self._item(), None, prober=self._probe()
        )
        self.assertTrue(effective)
        self.assertEqual(reason, "repair_effective")
        self.assertEqual(evidence["old_head"], "a" * 40)
        self.assertEqual(evidence["new_head"], "b" * 40)
        self.assertEqual(evidence["check_verdict"], "green")

    def test_recorded_pr_state_is_consumed_without_a_probe(self) -> None:
        state = {
            "state": "OPEN",
            "head_sha": "b" * 40,
            "merged": False,
            "check_verdict": "green",
        }

        def probe(number: int) -> dict:
            raise AssertionError("the recorded state must be used instead of a probe")

        effective, reason, evidence = repair_effectiveness(
            self._item(), None, prober=probe, pr_state=state
        )
        self.assertTrue(effective)
        self.assertEqual(reason, "repair_effective")
        self.assertEqual(evidence["check_detail"], "recorded in the verifying input")

    def test_missing_recorded_pr_state_fails_closed(self) -> None:
        # Mutation control: removing `pr` from the verifying input never passes.
        for missing in (None, {}):
            effective, reason, _ = repair_effectiveness(
                self._item(), None, pr_state=missing
            )
            self.assertFalse(effective)
            self.assertEqual(reason, "repair_pr_state_missing")

    def test_pr_input_state_is_the_four_field_record(self) -> None:
        state = pr_input_state(
            {
                "state": "OPEN",
                "headRefOid": "b" * 40,
                "statusCheckRollup": [
                    {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
                ],
            }
        )
        self.assertEqual(
            state,
            {
                "state": "OPEN",
                "head_sha": "b" * 40,
                "merged": False,
                "check_verdict": "green",
            },
        )
        merged = pr_input_state(
            {"state": "MERGED", "headRefOid": "c" * 40, "mergedAt": "2026-12-08T00:00:00Z"}
        )
        self.assertTrue(merged["merged"])
        self.assertIsNone(pr_input_state(None))
        self.assertIsNone(pr_input_state({}))

    def test_linked_pr_number_reads_repair_top_level_and_artifact(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        self.addCleanup(db.close)
        self.assertEqual(linked_pr_number(_repair(db, 31, "autofactory/x")), 31)
        self.assertEqual(linked_pr_number(_owner(db, 12)), 12)
        artifact = db.create_item(
            kind="model",
            title="Artifact PR",
            track="support",
            stage="backlog",
            status="queued",
            spec={
                "support": {
                    "artifacts": {"pr_url": "https://github.com/example/repo/pull/13"}
                }
            },
            actor="test",
        )
        self.assertEqual(linked_pr_number(artifact), 13)

    def test_unchanged_head_is_ineffective(self) -> None:
        effective, reason, evidence = repair_effectiveness(
            self._item(), None, prober=self._probe(headRefOid="a" * 40)
        )
        self.assertFalse(effective)
        self.assertEqual(reason, "repair_head_unchanged")
        self.assertEqual(evidence["new_head"], "a" * 40)

    def test_red_check_on_a_new_head_is_ineffective(self) -> None:
        effective, reason, evidence = repair_effectiveness(
            self._item(),
            None,
            prober=self._probe(
                statusCheckRollup=[
                    {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
                ]
            ),
        )
        self.assertFalse(effective)
        self.assertEqual(reason, "repair_check_red")
        self.assertEqual(evidence["check_verdict"], "red")

    def test_pending_check_on_a_new_head_is_ineffective(self) -> None:
        effective, reason, _ = repair_effectiveness(
            self._item(),
            None,
            prober=self._probe(
                statusCheckRollup=[{"name": "gate", "status": "IN_PROGRESS"}]
            ),
        )
        self.assertFalse(effective)
        self.assertEqual(reason, "repair_check_pending")

    def test_missing_recorded_head_is_ineffective(self) -> None:
        effective, reason, _ = repair_effectiveness(
            self._item(old_head=""), None, prober=self._probe()
        )
        self.assertFalse(effective)
        self.assertEqual(reason, "repair_head_unknown")

    def test_ejection_evidence_recovers_the_missing_baseline(self) -> None:
        item = self._item(
            old_head="",
            output="{'pr_number': 30, 'pr_head': '" + "a" * 40 + "'}",
        )
        effective, reason, evidence = repair_effectiveness(
            item, None, prober=self._probe()
        )
        self.assertTrue(effective)
        self.assertEqual(reason, "repair_effective")
        self.assertEqual(evidence["old_head"], "a" * 40)

    def test_closed_pr_names_the_merged_successor(self) -> None:
        evidence = repair_supersession(
            self._item(),
            None,
            prober=lambda number: {
                "state": "CLOSED",
                "url": "https://github.com/littlecedar/sparkrun-recipe-registry/pull/30",
                "headRefOid": "a" * 40,
            },
            superseder=lambda number, slug, head: [
                {"number": 72, "merged_at": "2026-12-08T13:41:08Z"},
                {"number": 71, "merged_at": None},
            ],
        )
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence["state"], "CLOSED")
        self.assertEqual(evidence["superseded_by_pr"], "72")
        self.assertEqual(evidence["merged_pr_numbers"], [72])

    def test_merged_pr_is_its_own_successor(self) -> None:
        evidence = repair_supersession(
            self._item(),
            None,
            prober=lambda number: {
                "state": "MERGED",
                "headRefOid": "b" * 40,
                "mergedAt": "2026-12-08T13:41:08Z",
            },
        )
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence["superseded_by_pr"], "30")

    def test_open_pr_is_not_superseded(self) -> None:
        self.assertIsNone(
            repair_supersession(
                self._item(), None, prober=lambda number: {"state": "OPEN"}
            )
        )

    def test_probe_error_reads_as_unknown(self) -> None:
        def boom(number: int) -> dict:
            raise MergeError("gh down")

        self.assertIsNone(repair_supersession(self._item(), None, prober=boom))


if __name__ == "__main__":
    unittest.main()
