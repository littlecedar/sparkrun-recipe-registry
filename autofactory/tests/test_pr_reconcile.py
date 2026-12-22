"""Lifecycle reconciliation for open factory PRs: queue, repair, close, wait.

Every fixture depends on one guard; the ``*MutationControl`` test below
neutralises that guard and asserts the opposite outcome, so a fixture cannot
pass vacuously.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory import resolver
from autofactory.autonomy import AutonomyStore
from autofactory.db import FactoryDB
from autofactory.gates import open_gate
from autofactory.models import GateStatus, GateType, ItemStatus, Stage, Track
from autofactory.pipeline import merge_batch
from autofactory.scheduler import (
    FactoryScheduler,
    PullRequestListError,
    auto_retry_blocked_merges,
    classify_open_pull_requests,
    reconcile_landing_state,
    reconcile_open_pull_requests,
)

COMMIT = "a" * 40
OTHER = "b" * 40
ARM_TIMEOUT = (
    "PR #5 was not merged within 30 minutes of queue-arming; the arm was stopped"
)


def _view(number: int, branch: str, **overrides):
    view = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": branch,
        "url": f"https://github.com/example/repo/pull/{number}",
        "headRefOid": COMMIT,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [
            {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ],
        "body": "",
    }
    view.update(overrides)
    return view


def _item(
    db: FactoryDB,
    item_id: str,
    *,
    pr: int | None,
    branch: str,
    status: str = "done",
    stage: str = "done",
    track: str = "support",
    kind: str = "model",
    commit: str = COMMIT,
    validated: bool = True,
    pr_url: str | None = None,
    spec: dict | None = None,
):
    payload = dict(spec or {})
    if pr is not None:
        support = payload.setdefault("support", {})
        support["artifacts"] = {
            "commit_sha": commit,
            "pr_url": f"https://github.com/example/repo/pull/{pr}",
        }
        support["last_validation"] = {"ok": validated}
    return db.create_item(
        kind=kind,
        title=f"Fixture {item_id}",
        item_id=item_id,
        track=track,
        stage=stage,
        status=status,
        pr_branch=branch,
        pr_url=pr_url if pr_url is not None else (
            f"https://github.com/example/repo/pull/{pr}" if pr is not None else ""
        ),
        spec=payload,
        actor="test",
    )


def _job(
    db: FactoryDB,
    pr: int,
    *,
    status: str = "queued",
    reason: str = "",
    **merge_extra,
):
    merge = {"pr_number": pr, "state": "queued", "blocked_reason": reason, **merge_extra}
    job = db.create_item(
        kind="merge_pr",
        title=f"Merge PR #{pr}",
        item_id=f"item-merge-pr-{pr}",
        track="support",
        stage="backlog",
        status="queued",
        pr_branch=f"autofactory/item-{pr}",
        pr_url=f"https://github.com/example/repo/pull/{pr}",
        spec={"merge": merge},
        actor="test",
    )
    if status == "blocked":
        db.update_item(
            job.id,
            actor="test",
            spec={
                **job.spec,
                "merge": {**job.spec["merge"], "state": "blocked", "blocked_reason": reason},
            },
        )
        job = db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            expected_status=ItemStatus.QUEUED,
            actor="test",
            reason=reason or "blocked for the fixture",
        )
    return job


def _repair(db: FactoryDB, pr: int, *, status: str = "queued", head: str = OTHER):
    return db.create_item(
        kind="maintenance",
        title=f"Fix PR #{pr}",
        item_id=f"item-merge-fix-pr-{pr}",
        track="support",
        stage="backlog",
        status=status,
        pr_branch=f"autofactory/item-{pr}",
        pr_url=f"https://github.com/example/repo/pull/{pr}",
        spec={
            "merge_fix": {
                "pr_number": pr,
                "head_branch": f"autofactory/item-{pr}",
                "head_sha": head,
            }
        },
        actor="test",
    )


def _resolver_case(
    db: FactoryDB,
    case_id: str,
    *,
    state: str = "new",
    stage: str = "backlog",
    status: str = "queued",
    affected: tuple[str, ...] = (),
):
    return db.create_item(
        kind="maintenance",
        title="Resolver case",
        item_id=case_id,
        track="support",
        stage=stage,
        status=status,
        spec={
            "resolver_case": {
                "key": f"merge_queue:example/repo:5:{case_id}",
                "family": "merge_queue_ejection",
                "kind": "merge_queue",
                "state": state,
                "affected": list(affected),
                "evidence": [{"merge_item_id": affected[0] if affected else ""}],
            }
        },
        actor="test",
    )


class ReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _classify(self, views, *, lane_cap=1):
        return classify_open_pull_requests(
            self.db, views=views, lane_cap=lane_cap
        )

    def _row(self, report, number):
        return next(row for row in report["rows"] if row["pr_number"] == number)

    # -- clean-eligible (link is the guard) --------------------------------

    def test_clean_done_owner_is_queued_and_applied(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        report = self._classify([_view(5, "autofactory/owner-5")])
        self.assertEqual([row["pr_number"] for row in report["rows"]], [5])
        self.assertEqual(report["rows"][0]["action"], "queue")
        self.assertEqual(report["rows"][0]["reason"], "item_done")
        applied = reconcile_open_pull_requests(
            self.db,
            views=[_view(5, "autofactory/owner-5")],
            lane_cap=1,
        )
        self.assertIsNotNone(self.db.get_item("item-merge-pr-5"))
        self.assertEqual([row["pr_number"] for row in applied["queued"]], [5])

    def test_clean_owner_mutation_control_without_the_link_nothing_queues(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        with mock.patch(
            "autofactory.scheduler._linked_items", return_value=[]
        ):
            report = self._classify([_view(5, "autofactory/owner-5")])
        self.assertEqual(report["rows"][0]["action"], "wait")
        self.assertEqual(report["rows"][0]["reason"], "owning_item_unknown")

    # -- dirty owner-active vs owner-done ----------------------------------

    def test_dirty_owner_active_waits(self) -> None:
        _item(
            self.db,
            "owner-6",
            pr=6,
            branch="autofactory/owner-6",
            status="running",
            stage="verifying",
        )
        report = self._classify(
            [
                _view(
                    6,
                    "autofactory/owner-6",
                    mergeable="CONFLICTING",
                    mergeStateStatus="DIRTY",
                )
            ]
        )
        row = report["rows"][0]
        self.assertEqual(row["action"], "wait")
        self.assertEqual(row["reason"], "owning_item_active")
        self.assertIsNone(self.db.get_item("item-merge-pr-6"))

    def test_dirty_owner_active_mutation_control_without_the_guard_queues(self) -> None:
        _item(
            self.db,
            "owner-6",
            pr=6,
            branch="autofactory/owner-6",
            status="running",
            stage="verifying",
        )
        with mock.patch(
            "autofactory.scheduler._authoring_active", return_value=False
        ):
            report = self._classify(
                [
                    _view(
                        6,
                        "autofactory/owner-6",
                        mergeable="CONFLICTING",
                        mergeStateStatus="DIRTY",
                    )
                ]
            )
        self.assertEqual(report["rows"][0]["action"], "queue")
        self.assertEqual(report["rows"][0]["reason"], "content_final")

    def test_dirty_owner_done_queues_for_the_worker_to_rebase(self) -> None:
        _item(self.db, "owner-7", pr=7, branch="autofactory/owner-7")
        report = self._classify(
            [
                _view(
                    7,
                    "autofactory/owner-7",
                    mergeable="CONFLICTING",
                    mergeStateStatus="DIRTY",
                )
            ]
        )
        self.assertEqual(report["rows"][0]["action"], "queue")
        self.assertEqual(report["rows"][0]["reason"], "item_done")

    # -- owner waiting on an unrelated gate, content final -----------------

    def test_owner_awaiting_gate_but_content_final_is_queued(self) -> None:
        _item(
            self.db,
            "owner-8",
            pr=8,
            branch="autofactory/owner-8",
            status="awaiting_approval",
            stage="authoring",
        )
        report = self._classify([_view(8, "autofactory/owner-8")])
        row = report["rows"][0]
        self.assertEqual(row["action"], "queue")
        self.assertEqual(row["reason"], "content_final")

    def test_content_final_mutation_control_without_the_guard_waits(self) -> None:
        _item(
            self.db,
            "owner-8",
            pr=8,
            branch="autofactory/owner-8",
            status="awaiting_approval",
            stage="authoring",
        )
        with mock.patch(
            "autofactory.scheduler._content_final",
            return_value=(False, "head_moved_since_authored"),
        ):
            report = self._classify([_view(8, "autofactory/owner-8")])
        self.assertEqual(report["rows"][0]["action"], "wait")
        self.assertEqual(report["rows"][0]["reason"], "owning_item_active")

    # -- superseded open PR ------------------------------------------------

    def test_superseded_open_pr_is_closed_with_evidence(self) -> None:
        view = _view(9, "autofactory/orphan-9")
        closed: list[tuple[int, str]] = []
        with mock.patch(
            "autofactory.scheduler._merged_pr_for_head", return_value=77
        ), mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda number, comment, **_: closed.append((number, comment)),
        ):
            report = reconcile_open_pull_requests(
                self.db, views=[view], lane_cap=1
            )
        self.assertEqual([row["pr_number"] for row in report["closed"]], [9])
        self.assertEqual([number for number, _comment in closed], [9])
        self.assertIn("#77", closed[0][1])
        self.assertEqual(self._row(report, 9)["action"], "close")

    def test_classify_marks_an_escalated_pr_wait(self) -> None:
        owner = _item(self.db, "owner-77", pr=77, branch="autofactory/item-77")
        job = _job(
            self.db,
            77,
            status="blocked",
            reason="rebase onto the current base conflicted; paths: a.yaml",
        )
        spec = job.spec
        self.db.update_item(
            job.id,
            actor="test",
            spec={**spec, "merge": {**spec["merge"], "escalated": True}},
        )
        _repair(self.db, 77)
        plan = classify_open_pull_requests(
            self.db, views=[_view(77, owner.pr_branch)], lane_cap=1
        )
        row = plan["rows"][0]
        self.assertEqual((row["action"], row["reason"]), ("wait", "escalated_to_owner"))

    def test_superseded_mutation_control_without_evidence_waits(self) -> None:
        view = _view(9, "autofactory/orphan-9")
        closed: list[int] = []
        with mock.patch(
            "autofactory.scheduler._merged_pr_for_head", return_value=0
        ), mock.patch(
            "autofactory.scheduler._head_on_base", return_value=False
        ), mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda number, comment, **_: closed.append(number),
        ):
            report = reconcile_open_pull_requests(
                self.db, views=[view], lane_cap=1
            )
        self.assertEqual(closed, [])
        # Without supersession evidence the PR is never closed; adoption gives
        # the orphan branch a done owner, so it queues instead of waiting
        # forever on ``owning_item_unknown``.
        self.assertEqual(self._row(report, 9)["action"], "queue")
        self.assertEqual(self._row(report, 9)["reason"], "item_done")
        self.assertIsNotNone(self.db.get_item("item-pr-9"))

    def test_green_pr_with_retired_non_inclusion_owner_closes_with_reason(self) -> None:
        _item(
            self.db,
            "retired-owner",
            pr=81,
            branch="autofactory/retired-owner",
            status="retired",
            stage="retired",
        )
        view = _view(81, "autofactory/retired-owner")
        closed: list[tuple[int, str]] = []
        with mock.patch(
            "autofactory.scheduler._merged_pr_for_head", return_value=0
        ), mock.patch(
            "autofactory.scheduler._head_on_base", return_value=False
        ), mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda number, comment, **_: closed.append((number, comment)),
        ):
            plan = reconcile_open_pull_requests(
                self.db, views=[view], lane_cap=1, dry_run=True
            )
            self.assertEqual(closed, [], "dry-run must not close the PR")
            self.assertEqual(
                (self._row(plan, 81)["action"], self._row(plan, 81)["reason"]),
                ("close", "owning_item_retired"),
            )
            applied = reconcile_open_pull_requests(
                self.db, views=[view], lane_cap=1
            )
        self.assertEqual([number for number, _ in closed], [81])
        self.assertEqual([row["reason"] for row in applied["closed"]], ["owning_item_retired"])
        events = self.db.list_recent_events(
            entity_type="pr", entity_id="81", event_type="pr.superseded_closed", limit=5
        )
        self.assertEqual(events[-1].payload["reason"], "owning_item_retired")

    def test_red_retired_owner_pr_is_not_closed(self) -> None:
        _item(
            self.db,
            "retired-red",
            pr=82,
            branch="autofactory/retired-red",
            status="retired",
            stage="retired",
        )
        view = _view(
            82,
            "autofactory/retired-red",
            statusCheckRollup=[
                {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
            ],
        )
        closed: list[int] = []
        with mock.patch(
            "autofactory.scheduler._merged_pr_for_head", return_value=0
        ), mock.patch(
            "autofactory.scheduler._head_on_base", return_value=False
        ), mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda number, *_a, **_k: closed.append(number),
        ):
            report = reconcile_open_pull_requests(
                self.db, views=[view], lane_cap=1
            )
        self.assertEqual(closed, [])
        self.assertEqual(self._row(report, 82)["reason"], "owning_item_retired")

    def test_inclusion_retirement_pr_keeps_the_merge_path(self) -> None:
        _item(
            self.db,
            "retire-pr",
            pr=83,
            branch="autofactory/retire-pr",
            status="retired",
            stage="retired",
            spec={
                "pr_title": "Retire recipes/explore/x.yaml to attic/explore",
                "pr_state": "OPEN",
            },
        )
        report = reconcile_open_pull_requests(
            self.db, views=[_view(83, "autofactory/retire-pr")], lane_cap=1, dry_run=True
        )
        row = self._row(report, 83)
        self.assertEqual((row["action"], row["reason"]), ("queue", "item_retired"))

    def test_cached_listing_miss_refreshes_once_and_processes_the_row(self) -> None:
        owner = _item(self.db, "listed-owner", pr=30, branch="autofactory/listed-owner")
        view = _view(30, owner.pr_branch)
        self.db.record_published_pr(
            owner.id, view["url"], branch=owner.pr_branch, commit_sha=COMMIT
        )
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("OPEN", "")
        ):
            report = reconcile_open_pull_requests(
                self.db,
                views=[],
                lane_cap=1,
                dry_run=True,
                refresh_views=lambda: [view],
            )
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["listing_refreshed"])
        self.assertEqual([row["pr_number"] for row in report["rows"]], [30])
        self.assertEqual(self._row(report, 30)["reason"], "item_done")

        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("OPEN", "")
        ):
            stale = reconcile_open_pull_requests(
                self.db,
                views=[],
                lane_cap=1,
                dry_run=True,
                refresh_views=lambda: [],
            )
        self.assertEqual(stale["rows"], [])
        self.assertIn("absent from the listing", stale["errors"][0])

    # -- closed target -----------------------------------------------------

    def test_closed_target_job_and_repair_are_retired_not_dispatched(self) -> None:
        _job(self.db, 62, status="blocked", reason="CI is not green")
        _repair(self.db, 62)
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("CLOSED", "")
        ), mock.patch(
            "autofactory.scheduler._merged_pr_for_head", return_value=72
        ):
            report = reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        self.assertEqual(report["closed_pr_states"], {"62": "CLOSED"})
        job = self.db.get_item("item-merge-pr-62")
        repair = self.db.get_item("item-merge-fix-pr-62")
        self.assertEqual(job.stage, Stage.RETIRED)
        self.assertEqual(repair.stage, Stage.RETIRED)
        self.assertEqual(repair.spec["superseded_by_pr"], "72")
        self.assertEqual(
            [row["fix_item_id"] for row in report["retired_repairs"]],
            ["item-merge-fix-pr-62"],
        )

    def test_reconciled_merges_complete_the_batch(self) -> None:
        batch_id = "batch-reconciled"
        _job(self.db, 51, status="queued", batch_id=batch_id, batch_position=1)
        _job(self.db, 52, status="queued", batch_id=batch_id, batch_position=2)
        self.db.append_event(
            "merge_batch",
            batch_id,
            "merge_batch.enqueued",
            actor="test",
            payload={
                "batch_id": batch_id,
                "state": "enqueued",
                "leader_item_id": "item-merge-pr-51",
                "members": [
                    {"item_id": "item-merge-pr-51", "pr_number": 51, "position": 1},
                    {"item_id": "item-merge-pr-52", "pr_number": 52, "position": 2},
                ],
            },
        )
        self.assertEqual(
            merge_batch.merge_batch_states(self.db, batch_id)[batch_id]["state"],
            "enqueued",
        )
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state",
            side_effect=lambda number, **_: ("MERGED", "c" * 40),
        ):
            report = reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        self.assertEqual(report["errors"], [])
        self.assertEqual(
            merge_batch.merge_batch_states(self.db, batch_id)[batch_id]["state"],
            "completed",
        )
        completed = self.db.list_recent_events(
            entity_type="merge_batch",
            entity_id=batch_id,
            event_type="merge_batch.completed",
            limit=10,
        )
        self.assertEqual(len(completed), 1)

    def test_closed_target_mutation_control_open_state_keeps_both(self) -> None:
        _job(self.db, 62, status="blocked", reason="CI is not green")
        _repair(self.db, 62)
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("OPEN", "")
        ):
            report = reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        self.assertEqual(report["retired_repairs"], [])
        self.assertEqual(self.db.get_item("item-merge-pr-62").status, ItemStatus.BLOCKED)
        self.assertEqual(
            self.db.get_item("item-merge-fix-pr-62").status, ItemStatus.QUEUED
        )

    # -- newer attempt of the same work -----------------------------------

    def test_older_variant_waits_for_the_newer_attempt(self) -> None:
        source = {"delegation": {"source_item_id": "source-1"}}
        _item(
            self.db,
            "old-attempt",
            pr=10,
            branch="autofactory/old-attempt",
            spec=dict(source),
        )
        _item(
            self.db,
            "new-attempt",
            pr=None,
            branch="autofactory/new-attempt",
            status="running",
            stage="authoring",
            spec=dict(source),
        )
        report = self._classify([_view(10, "autofactory/old-attempt")])
        row = report["rows"][0]
        self.assertEqual(row["action"], "wait")
        self.assertEqual(row["reason"], "superseded_by_newer_attempt")

    def test_newer_attempt_mutation_control_without_the_guard_queues(self) -> None:
        source = {"delegation": {"source_item_id": "source-1"}}
        _item(
            self.db,
            "old-attempt",
            pr=10,
            branch="autofactory/old-attempt",
            spec=dict(source),
        )
        _item(
            self.db,
            "new-attempt",
            pr=None,
            branch="autofactory/new-attempt",
            status="running",
            stage="authoring",
            spec=dict(source),
        )
        with mock.patch("autofactory.scheduler._newer_attempt", return_value=None):
            report = self._classify([_view(10, "autofactory/old-attempt")])
        self.assertEqual(report["rows"][0]["action"], "queue")

    # -- a support item that lost its top-level PR field -------------------

    def test_orphan_item_is_linked_by_its_artifact_record(self) -> None:
        _item(
            self.db,
            "orphan",
            pr=28,
            branch="autofactory/orphan",
            pr_url="",
            status="blocked",
            stage="verifying",
        )
        report = self._classify([_view(28, "autofactory/orphan")])
        row = report["rows"][0]
        self.assertEqual(row["action"], "queue")
        self.assertEqual(row["reason"], "content_final")
        applied = reconcile_open_pull_requests(
            self.db, views=[_view(28, "autofactory/orphan")], lane_cap=1
        )
        job = self.db.get_item("item-merge-pr-28")
        self.assertIsNotNone(job)
        self.assertEqual(job.spec["merge"]["source_item_id"], "orphan")
        self.assertEqual(
            job.spec["merge"]["pr_url"], "https://github.com/example/repo/pull/28"
        )
        self.assertEqual([row["pr_number"] for row in applied["queued"]], [28])

    # -- bounded lane and priority ----------------------------------------

    def test_lane_limit_reports_the_waiting_rows(self) -> None:
        _item(self.db, "owner-1", pr=1, branch="autofactory/owner-1")
        _item(self.db, "owner-2", pr=2, branch="autofactory/owner-2")
        report = self._classify(
            [
                _view(1, "autofactory/owner-1"),
                _view(2, "autofactory/owner-2"),
            ],
            lane_cap=1,
        )
        self.assertEqual(report["queue"], [1])
        rows = {row["pr_number"]: row for row in report["rows"]}
        self.assertEqual(rows[1]["action"], "queue")
        self.assertEqual(rows[2]["action"], "wait")
        self.assertEqual(rows[2]["reason"], "at_merge_lane_limit")

    def test_clean_pr_wins_the_slot_over_a_dirty_one(self) -> None:
        _item(self.db, "owner-1", pr=1, branch="autofactory/owner-1")
        _item(self.db, "owner-2", pr=2, branch="autofactory/owner-2")
        report = self._classify(
            [
                _view(
                    1,
                    "autofactory/owner-1",
                    mergeable="CONFLICTING",
                    mergeStateStatus="DIRTY",
                ),
                _view(2, "autofactory/owner-2"),
            ],
            lane_cap=1,
        )
        self.assertEqual(report["queue"], [2])
        rows = {row["pr_number"]: row for row in report["rows"]}
        self.assertEqual(rows[1]["reason"], "at_merge_lane_limit")

    def test_dirty_block_without_a_repair_creates_the_rebase_card(self) -> None:
        _item(self.db, "owner-3", pr=3, branch="autofactory/owner-3")
        _job(
            self.db,
            3,
            status="blocked",
            reason="rebase onto the current base conflicted; paths: README.md",
        )
        report = auto_retry_blocked_merges(
            self.db,
            views=[
                _view(
                    3,
                    "autofactory/owner-3",
                    mergeable="CONFLICTING",
                    mergeStateStatus="DIRTY",
                )
            ],
        )
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_created"]
        )
        repair = self.db.get_item("item-merge-fix-pr-3")
        self.assertIsNotNone(repair)
        self.assertEqual(repair.status, ItemStatus.QUEUED)
        self.assertEqual(self.db.get_item("item-merge-pr-3").status, ItemStatus.BLOCKED)

    # -- stale arm-timeout blocks and the repair hold ----------------------

    def test_a_stale_arm_timeout_block_on_a_clean_pr_queues(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _job(self.db, 5, status="blocked", reason=ARM_TIMEOUT)
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "queue")
        self.assertEqual(row["reason"], "stale_merge_block")

    def test_exhausted_queue_ejection_block_waits_while_case_is_active(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _resolver_case(self.db, "item-resolver-1", affected=("item-merge-pr-5",))
        _job(
            self.db,
            5,
            status="blocked",
            reason=(
                "PR #5 left the merge queue (flake: merge queue check flaked: "
                "gate (CANCELLED)) after 2 retries; resolver case item-resolver-1; "
                "PR stays open"
            ),
            queue_resolver_case="item-resolver-1",
            queue_state="exhausted",
        )
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "wait")
        self.assertEqual(row["reason"], "queue_resolver_case")
        self.assertIsNone(self.db.get_item("item-merge-fix-pr-5"))

    def test_retired_queue_resolver_case_releases_the_merge_job(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        case = _resolver_case(self.db, "item-resolver-1", affected=("item-merge-pr-5",))
        _job(
            self.db,
            5,
            status="blocked",
            reason=(
                "PR #5 left the merge queue (flake: merge queue check flaked: "
                "gate (CANCELLED)) after 2 retries; resolver case item-resolver-1; "
                "PR stays open"
            ),
            queue_resolver_case="item-resolver-1",
            queue_state="exhausted",
        )
        resolver._retire_case(
            self.db, self.db.get_item(case.id), reason="owner dismissed", actor="operator"
        )
        job = self.db.get_item("item-merge-pr-5")
        self.assertEqual(job.status, ItemStatus.QUEUED)
        merge = job.spec["merge"]
        self.assertEqual(merge["state"], "queued")
        self.assertNotIn("queue_resolver_case", merge)
        self.assertNotIn("queue_state", merge)
        # Fresh dispatch is possible again: the queued job is lane-active.
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "wait")
        self.assertEqual(row["reason"], "merge_job_active")

    def test_stale_retired_resolver_case_allows_a_fresh_repair(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _resolver_case(
            self.db,
            "item-resolver-1",
            state="resolved",
            stage="retired",
            status="retired",
            affected=("item-merge-pr-5",),
        )
        _job(
            self.db,
            5,
            status="blocked",
            reason=(
                "PR #5 left the merge queue (flake: merge queue check flaked: "
                "gate (CANCELLED)) after 2 retries; resolver case item-resolver-1; "
                "PR stays open"
            ),
            queue_resolver_case="item-resolver-1",
            queue_state="exhausted",
        )
        view = _view(5, "autofactory/owner-5")
        row = self._row(self._classify([view]), 5)
        self.assertEqual(row["action"], "repair")
        self.assertEqual(row["reason"], "repair_pending")
        report = auto_retry_blocked_merges(self.db, views=[view])
        self.assertEqual(
            [row["reason"] for row in report["skipped"]], ["retry_repair_created"]
        )
        self.assertIsNotNone(self.db.get_item("item-merge-fix-pr-5"))

    def test_queue_wait_timeout_with_unavailable_case_is_not_owned(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _job(
            self.db,
            5,
            status="blocked",
            reason=(
                "merge queue wait exceeded 3720s (~62m) while queued; dequeued and "
                "left for repair"
            ),
            queue_state="exhausted",
            queue_resolver_case="unavailable",
        )
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "wait")
        self.assertEqual(row["reason"], "merge_blocked")

    def test_a_stale_arm_timeout_block_with_a_red_check_waits(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _job(self.db, 5, status="blocked", reason=ARM_TIMEOUT)
        view = _view(
            5,
            "autofactory/owner-5",
            statusCheckRollup=[
                {"name": "gate", "status": "COMPLETED", "conclusion": "FAILURE"}
            ],
        )
        row = self._row(self._classify([view]), 5)
        self.assertEqual(row["action"], "wait")
        self.assertEqual(row["reason"], "merge_blocked")

    def test_a_stale_arm_timeout_block_with_a_running_repair_stays_repair(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _job(self.db, 5, status="blocked", reason=ARM_TIMEOUT)
        _repair(self.db, 5, status="running")
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "repair")
        self.assertEqual(row["reason"], "repair_active")

    def test_a_queued_repair_does_not_hold_a_clean_pr(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _job(
            self.db,
            5,
            status="blocked",
            reason="rebase onto the current base conflicted; paths: README.md",
        )
        _repair(self.db, 5, status="queued")
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "queue")
        self.assertEqual(row["reason"], "repair_not_running")

    def test_a_running_repair_holds_a_clean_pr(self) -> None:
        _item(self.db, "owner-5", pr=5, branch="autofactory/owner-5")
        _job(
            self.db,
            5,
            status="blocked",
            reason="rebase onto the current base conflicted; paths: README.md",
        )
        _repair(self.db, 5, status="running")
        row = self._row(self._classify([_view(5, "autofactory/owner-5")]), 5)
        self.assertEqual(row["action"], "repair")
        self.assertEqual(row["reason"], "repair_active")


class MergeRequestSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_explicit_source_without_top_level_url_creates_the_job(self) -> None:
        _item(
            self.db,
            "orphan",
            pr=28,
            branch="autofactory/orphan",
            pr_url="",
            status="blocked",
            stage="verifying",
        )
        state = self.db.request_pr_merge(
            28,
            requester="policy",
            source_item_id="orphan",
            pr_url="https://github.com/example/repo/pull/28",
        )
        self.assertEqual(state["pr_number"], 28)
        job = self.db.get_item("item-merge-pr-28")
        self.assertEqual(job.spec["merge"]["source_item_id"], "orphan")
        self.assertEqual(
            job.pr_url, "https://github.com/example/repo/pull/28"
        )

    def test_explicit_source_recording_another_pr_is_refused(self) -> None:
        _item(self.db, "owner-30", pr=30, branch="autofactory/owner-30")
        with self.assertRaises(Exception):
            self.db.request_pr_merge(31, source_item_id="owner-30")


class DispatchGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _scheduler(self, dispatched: list[str]):
        from autofactory.scheduler import FactoryScheduler

        def handler(item):
            dispatched.append(item.id)

        return FactoryScheduler(
            self.db,
            stage_handlers={Stage.PRE_PRODUCTION: lambda item: None},
            support_handlers={Stage.BACKLOG: handler},
            support_dispatch=True,
            clock=lambda: 1000.0,
        )

    def test_closed_target_repair_is_not_dispatched(self) -> None:
        _repair(self.db, 62)
        dispatched: list[str] = []
        scheduler = self._scheduler(dispatched)
        scheduler._closed_pr_states = {62: "CLOSED"}
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(dispatched, [])
        self.assertEqual(
            report.skipped_reasons.get("item-merge-fix-pr-62"),
            "repair_target_closed",
        )

    def test_dispatch_mutation_control_without_the_guard_it_runs(self) -> None:
        _repair(self.db, 62)
        dispatched: list[str] = []
        scheduler = self._scheduler(dispatched)
        scheduler.tick(max_dispatches=4)
        self.assertEqual(dispatched, ["item-merge-fix-pr-62"])


class HeldCardReconcileTests(unittest.TestCase):
    """A card parked or blocked when its own PR landed must not stay held."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _held(self, item_id: str, *, pr: int, status: str, stage: str):
        _item(
            self.db,
            item_id,
            pr=pr,
            branch=f"autofactory/{item_id}",
            status=status,
            stage=stage,
        )
        return self.db.open_gate(
            item_id,
            GateType.FAILURE_TRIAGE,
            "fixture failure",
            details={"support_class": "technical"},
            actor="test",
            pause_item=False,
        )

    def test_merged_pr_retires_a_held_card_and_voids_its_gate(self) -> None:
        gate = self._held("held-merged", pr=70, status="parked", stage="verifying")
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("MERGED", COMMIT)
        ):
            report = reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        item = self.db.get_item("held-merged")
        self.assertEqual(item.stage, Stage.RETIRED)
        self.assertEqual(item.status, ItemStatus.RETIRED)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.REJECTED)
        self.assertEqual(
            [row["item_id"] for row in report["retired_items"]], ["held-merged"]
        )

    def test_closed_pr_retires_a_blocked_card(self) -> None:
        self._held("held-closed", pr=71, status="blocked", stage="authoring")
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("CLOSED", "")
        ):
            reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        self.assertEqual(self.db.get_item("held-closed").stage, Stage.RETIRED)

    def test_held_card_mutation_control_open_pr_keeps_it_parked(self) -> None:
        gate = self._held("held-open", pr=72, status="parked", stage="verifying")
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("OPEN", "")
        ):
            report = reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        held = self.db.get_item("held-open")
        self.assertEqual(held.stage, Stage.VERIFYING)
        self.assertNotEqual(held.status, ItemStatus.RETIRED)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(report["retired_items"], [])


class RepairRetirementProbeTests(unittest.TestCase):
    """A closed/merged target retires a repair card; a broken probe never blocks it.

    The recorded ``head_sha`` of a repair card is often rewritten away by the
    force-push that closed its PR; ``gh api .../commits/<sha>/pulls`` then
    answers 422. That probe is bookkeeping, not a precondition for retirement.
    """

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.repo_dir = Path(self._td.name) / "checkout"
        self.repo_dir.mkdir()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _reconcile(self):
        return reconcile_open_pull_requests(self.db, views=[], lane_cap=1)

    def test_closed_target_retires_when_its_recorded_head_was_rewritten_away(self) -> None:
        _repair(self.db, 84)
        rewritten = PullRequestListError(
            f"api repos/example/repo/commits/{OTHER}/pulls failed (rc=1): "
            f"gh: No commit found for SHA: {OTHER} (HTTP 422)"
        )
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("CLOSED", "")
        ), mock.patch("autofactory.scheduler._run_gh", side_effect=rewritten):
            report = reconcile_open_pull_requests(
                self.db, views=[], lane_cap=1, repo_dir=self.repo_dir, gh_bin="gh"
            )
        self.assertEqual(report["errors"], [])
        card = self.db.get_item("item-merge-fix-pr-84")
        self.assertEqual(card.stage, Stage.RETIRED)
        self.assertEqual(card.spec["merge_fix"]["pr_state"], "closed")
        self.assertEqual(card.spec["merge_fix"]["superseded_by_pr"], "")
        self.assertEqual(
            [row["fix_item_id"] for row in report["retired_repairs"]],
            ["item-merge-fix-pr-84"],
        )

    def test_probe_outage_mutation_control_keeps_the_card_and_names_it(self) -> None:
        _repair(self.db, 84)
        outage = PullRequestListError(
            f"api repos/example/repo/commits/{OTHER}/pulls failed (rc=1): "
            "gh: server error (HTTP 502)"
        )
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("CLOSED", "")
        ), mock.patch("autofactory.scheduler._run_gh", side_effect=outage):
            report = reconcile_open_pull_requests(
                self.db, views=[], lane_cap=1, repo_dir=self.repo_dir, gh_bin="gh"
            )
        self.assertEqual(len(report["errors"]), 1)
        error = report["errors"][0]
        self.assertIn("item-merge-fix-pr-84", error)
        self.assertIn("PullRequestListError", error)
        self.assertIn("HTTP 502", error)
        self.assertEqual(
            self.db.get_item("item-merge-fix-pr-84").status, ItemStatus.QUEUED
        )

    def test_merged_target_retires_the_repair_card_as_its_own_successor(self) -> None:
        _repair(self.db, 90)
        with mock.patch(
            "autofactory.scheduler._fetch_pr_state", return_value=("MERGED", COMMIT)
        ):
            report = self._reconcile()
        card = self.db.get_item("item-merge-fix-pr-90")
        self.assertEqual(card.stage, Stage.RETIRED)
        self.assertEqual(card.spec["superseded_by_pr"], "90")
        self.assertEqual(report["errors"], [])

    def test_reconcile_errors_are_logged_with_the_card_they_belong_to(self) -> None:
        _job(self.db, 94)
        policy = Path(self._td.name) / "gate-autonomy.json"
        scheduler = FactoryScheduler(
            self.db,
            autonomy_store=AutonomyStore(policy),
            pr_list_fn=lambda: [],
            clock=lambda: 1000.0,
            pr_repo_dir=self.repo_dir,
            pr_gh_bin="gh",
        )
        outage = PullRequestListError("gh pr view 94 failed (rc=1): boom")
        with mock.patch("autofactory.scheduler._run_gh", side_effect=outage):
            with self.assertLogs("autofactory.scheduler", level="WARNING") as logs:
                scheduler.tick(max_dispatches=1)
        text = "\n".join(logs.output)
        self.assertIn("item-merge-pr-94", text)
        self.assertIn("PullRequestListError", text)
        self.assertIn("boom", text)


class LandingReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _closed(self, pr: int) -> None:
        self.db.upsert_pull_request_state(
            "example/repo",
            pr,
            state="closed",
            head_branch=f"autofactory/item-{pr}",
            head_sha=COMMIT,
            item_id=f"owner-{pr}",
        )

    def _legacy_done(self, pr: int):
        item = _item(
            self.db,
            f"owner-{pr}",
            pr=pr,
            branch=f"autofactory/item-{pr}",
            status="done",
            stage="done",
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE items SET shipped_at = ? WHERE id = ?",
                ("2026-12-01T00:00:00Z", item.id),
            )
        item = self.db.get_item(item.id)
        assert item is not None and item.shipped_at
        return item

    def test_legacy_done_closed_unmerged_becomes_awaiting_merge_unlanded(self) -> None:
        item = self._legacy_done(50)
        self._closed(50)
        dry = reconcile_landing_state(self.db, dry_run=True)
        self.assertEqual(len(dry["unlanded"]), 1)
        self.assertTrue(dry["unlanded"][0]["dry_run"])
        unchanged = self.db.get_item(item.id)
        assert unchanged is not None
        self.assertIs(unchanged.status, ItemStatus.DONE)
        self.assertTrue(unchanged.shipped_at)
        self.assertNotIn("landing", unchanged.spec or {})
        self.assertEqual(
            self.db.list_recent_events(
                entity_type="item",
                entity_id=item.id,
                event_type="item.landing_reconciled",
                limit=10,
            ),
            [],
        )
        report = reconcile_landing_state(self.db)
        self.assertEqual(len(report["unlanded"]), 1)
        updated = self.db.get_item(item.id)
        assert updated is not None
        self.assertIs(updated.status, ItemStatus.AWAITING_MERGE)
        self.assertIs(updated.stage, Stage.VERIFYING)
        self.assertEqual(updated.shipped_at, "")
        landing = updated.spec["landing"]
        self.assertEqual(landing["state"], "unlanded")
        self.assertTrue(landing["needs_recovery"])
        self.assertEqual(landing["reason"], "closed_unmerged")
        events = self.db.list_recent_events(
            entity_type="item",
            entity_id=item.id,
            event_type="item.landing_reconciled",
            limit=10,
        )
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].payload["shipped_at_cleared"])
        # A second pass is a no-op and does not duplicate the event.
        again = reconcile_landing_state(self.db)
        self.assertEqual(again["unlanded"], [])
        self.assertEqual(len(again["skipped"]), 1)
        self.assertEqual(
            len(
                self.db.list_recent_events(
                    entity_type="item",
                    entity_id=item.id,
                    event_type="item.landing_reconciled",
                    limit=10,
                )
            ),
            1,
        )

    def test_production_legacy_done_returns_to_inclusion_assessment(self) -> None:
        item = _item(
            self.db,
            "owner-52",
            pr=52,
            branch="autofactory/item-52",
            track="production",
            kind="model",
            status="done",
            stage="done",
        )
        self._closed(52)
        reconcile_landing_state(self.db)
        updated = self.db.get_item(item.id)
        assert updated is not None
        self.assertEqual(
            (updated.track, updated.stage, updated.status),
            (Track.PRODUCTION, Stage.INCLUSION_ASSESSMENT, ItemStatus.AWAITING_MERGE),
        )
        self.assertEqual(updated.shipped_at, "")

    def test_awaiting_merge_merged_outside_lane_finalizes_via_reconcile(self) -> None:
        item = _item(
            self.db,
            "owner-51",
            pr=51,
            branch="autofactory/item-51",
            status="awaiting_merge",
            stage="verifying",
            spec={
                "landing": {
                    "state": "awaiting_merge",
                    "pr_number": 51,
                    "pr_url": "https://github.com/example/repo/pull/51",
                    "head_sha": COMMIT,
                }
            },
        )
        self.db.upsert_pull_request_state(
            "example/repo",
            51,
            state="merged",
            head_branch="autofactory/item-51",
            head_sha=COMMIT,
            item_id=item.id,
        )
        report = reconcile_open_pull_requests(self.db, views=[], lane_cap=1)
        self.assertEqual(report["landing"]["landed"][0]["item_id"], item.id)
        updated = self.db.get_item(item.id)
        assert updated is not None
        self.assertIs(updated.stage, Stage.DONE)
        self.assertIs(updated.status, ItemStatus.DONE)
        self.assertTrue(updated.shipped_at)
        self.assertEqual(updated.spec["landing"]["state"], "merged")
        self.assertTrue(
            self.db.list_recent_events(
                entity_type="item",
                entity_id=item.id,
                event_type="item.landed",
                limit=10,
            )
        )

    def test_closed_pr_with_merged_successor_or_head_on_base_finalizes(self) -> None:
        for pr, successor, on_base in ((53, 77, False), (54, 0, True)):
            with self.subTest(pr=pr):
                item = _item(
                    self.db,
                    f"owner-{pr}",
                    pr=pr,
                    branch=f"autofactory/item-{pr}",
                    status="awaiting_merge",
                    stage="verifying",
                    spec={
                        "landing": {
                            "state": "awaiting_merge",
                            "pr_number": pr,
                            "head_sha": COMMIT,
                        }
                    },
                )
                self.db.upsert_pull_request_state(
                    "example/repo",
                    pr,
                    state="closed",
                    head_branch=f"autofactory/item-{pr}",
                    head_sha=COMMIT,
                    item_id=item.id,
                )
                with mock.patch(
                    "autofactory.scheduler._merged_pr_for_head",
                    return_value=successor,
                ), mock.patch(
                    "autofactory.scheduler._head_on_base", return_value=on_base
                ):
                    report = reconcile_landing_state(
                        self.db, repo_dir=Path("/tmp"), gh_bin="gh"
                    )
                self.assertEqual(report["unlanded"], [])
                self.assertTrue(
                    any(row["item_id"] == item.id for row in report["landed"])
                )
                updated = self.db.get_item(item.id)
                assert updated is not None
                self.assertIs(updated.status, ItemStatus.DONE)
                self.assertTrue(updated.shipped_at)
                landing = updated.spec["landing"]
                self.assertEqual(landing["state"], "merged")
                if successor:
                    self.assertEqual(landing["merged_successor_pr"], 77)
                else:
                    self.assertTrue(landing["head_on_base"])

    def test_finalize_landing_prefers_the_merge_job_source_owner(self) -> None:
        first = _item(
            self.db,
            "owner-a",
            pr=55,
            branch="autofactory/item-55",
            status="awaiting_merge",
            stage="verifying",
            spec={"landing": {"state": "awaiting_merge", "pr_number": 55}},
        )
        second = _item(
            self.db,
            "owner-b",
            pr=55,
            branch="autofactory/other-55",
            status="awaiting_merge",
            stage="verifying",
            spec={"landing": {"state": "awaiting_merge", "pr_number": 55}},
        )
        _job(self.db, 55, source_item_id=second.id)
        self.db.upsert_pull_request_state(
            "example/repo",
            55,
            state="merged",
            head_branch=second.pr_branch,
            head_sha=COMMIT,
            item_id=second.id,
        )
        from autofactory.pipeline.merge import finalize_landing

        finalized = finalize_landing(self.db, 55, COMMIT, repo="example/repo")
        self.assertEqual(finalized["finalized"][0]["item_id"], second.id)
        self.assertEqual(
            [row["item_id"] for row in finalized["finalized"]],
            [second.id, first.id],
        )
        for item in (first, second):
            updated = self.db.get_item(item.id)
            assert updated is not None
            self.assertIs(updated.status, ItemStatus.DONE)
            self.assertEqual(updated.spec["landing"]["state"], "merged")


if __name__ == "__main__":
    unittest.main()
