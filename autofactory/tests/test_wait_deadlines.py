"""Slice 2: every waiting state has a deadline and one recorded outcome."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory import waits
from autofactory.budgets import BudgetStore, BudgetsError
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.scheduler import REQUIRED_PIPELINE_STAGES, FactoryScheduler

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
T0 = NOW.timestamp()


def _iso(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


class WaitDeadlineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _stamp(self, item_id: str, seconds_ago: float) -> None:
        stamp = _iso(seconds_ago)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE items SET updated_at = ?, created_at = ? WHERE id = ?",
                (stamp, stamp, item_id),
            )

    def _stamp_gate(self, gate_id: str, seconds_ago: float) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE gates SET requested_at = ? WHERE id = ?",
                (_iso(seconds_ago), gate_id),
            )

    def _item(self, *, stage: Stage = Stage.FIT_ASSESSMENT, **kwargs):
        return self.db.create_item(
            kind=kwargs.pop("kind", ItemKind.MODEL),
            title=kwargs.pop("title", "waiting card"),
            stage=stage,
            status=kwargs.pop("status", ItemStatus.QUEUED),
            **kwargs,
        )

    def _events(self, item_id: str):
        return [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item_id, limit=100)
            if event.event_type == "wait.resolved"
        ]

    def test_every_default_is_at_most_the_72h_ceiling(self) -> None:
        self.assertEqual(waits.CEILING_S, 72 * 3600)
        self.assertTrue(waits.DEFAULT_DURATIONS)
        self.assertTrue(
            all(0 <= seconds <= waits.CEILING_S for seconds in waits.DEFAULT_DURATIONS.values())
        )
        self.assertEqual(set(waits.DEFAULT_DURATIONS), set(waits.WAIT_LABELS))
        with mock.patch.dict(
            waits.DEFAULT_DURATIONS, {"owner_question": 100 * 3600}
        ):
            self.assertEqual(
                waits.resolve_durations()["owner_question"], waits.CEILING_S
            )

    def test_fresh_waits_are_untouched_and_second_sweep_is_idempotent(self) -> None:
        blocked = self._item(status=ItemStatus.BLOCKED)
        self._stamp(blocked.id, 3600)
        parked = self._item(status=ItemStatus.PARKED)
        self._stamp(parked.id, 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(report["resolved"], [])
        self.assertEqual(self._events(blocked.id), [])
        self.assertEqual(self.db.get_item(blocked.id).status, ItemStatus.BLOCKED)
        self.assertEqual(self.db.get_item(parked.id).status, ItemStatus.PARKED)

    def test_discovery_terminal_refusal_retires_on_next_pass(self) -> None:
        item = self._item(
            stage=Stage.INTAKE_NEW,
            track=Track.DISCOVERY,
            spec={
                "intake": {
                    "decision": "refused",
                    "reason": "source_not_selected",
                    "history": [
                        {"at": _iso(10), "decision": "refused", "reason": "source_not_selected"}
                    ],
                }
            },
        )
        self._stamp(item.id, 10)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        saved = self.db.get_item(item.id)
        self.assertEqual((saved.stage, saved.status), (Stage.RETIRED, ItemStatus.RETIRED))
        events = self._events(item.id)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["state"], "discovery_terminal")
        self.assertEqual(events[0].payload["outcome"], "retire")
        self.assertEqual(events[0].payload["reason"], "intake_refused:source_not_selected")
        self.assertIn("deadline", events[0].payload)
        again = waits.sweep(self.db, T0 + 60, "test")
        self.assertEqual(again["resolved"], [])
        self.assertEqual(len(self._events(item.id)), 1)

    def test_discovery_transient_refusal_waits_24h_from_first_decision(self) -> None:
        fresh = self._item(
            stage=Stage.INTAKE_REPIN,
            track=Track.DISCOVERY,
            spec={
                "intake": {
                    "decision": "refused",
                    "reason": "daily_cap",
                    "history": [{"at": _iso(23 * 3600), "decision": "refused", "reason": "daily_cap"}],
                }
            },
        )
        expired = self._item(
            stage=Stage.INTAKE_REPIN,
            track=Track.DISCOVERY,
            spec={
                "intake": {
                    "decision": "refused",
                    "reason": "daily_cap",
                    "history": [
                        {"at": _iso(25 * 3600), "decision": "refused", "reason": "node_capacity"},
                        {"at": _iso(3600), "decision": "refused", "reason": "daily_cap"},
                    ],
                }
            },
        )
        self._stamp(fresh.id, 3600)
        self._stamp(expired.id, 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual([row["item_id"] for row in report["resolved"]], [expired.id])
        self.assertEqual(self.db.get_item(fresh.id).status, ItemStatus.QUEUED)
        saved = self.db.get_item(expired.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        event = self._events(expired.id)[0]
        self.assertEqual(event.payload["state"], "discovery_transient")
        self.assertEqual(event.payload["reason"], "intake_refused:daily_cap")

    def test_owner_question_expires_to_retired_with_no_new_card(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        gate = self.db.open_gate(
            item.id,
            GateType.LICENSE_UNLOCK,
            "Accept the model license",
            details={
                "support_class": "owner",
                "boundary": "license",
                "decision_kind": "license",
                "question": "Accept the model license?",
            },
            actor="operator",
        )
        self._stamp_gate(gate.id, 73 * 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.REJECTED)
        event = self._events(item.id)[0]
        self.assertEqual(event.payload["state"], "owner_question")
        self.assertEqual(event.payload["outcome"], "retire")
        self.assertEqual(
            event.payload["reason"], "owner_no_answer:Accept the model license"
        )
        self.assertEqual(
            self.db.list_gates(item_id=item.id, status=GateStatus.PENDING), []
        )

    def test_technical_wait_retires_by_clock_or_budget_never_asks_owner(self) -> None:
        item = self._item(stage=Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "technical failure",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": "waiting",
                    "started_at": _iso(13 * 3600),
                    "waiting_reason": "delegation timed out",
                },
            },
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="support",
        )
        self._stamp(item.id, 60)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.REJECTED)
        payload = self._events(item.id)[0].payload
        self.assertEqual(payload["state"], "technical_wait")
        self.assertEqual(payload["outcome"], "retire")
        self.assertEqual(payload["reason"], "technical_unresolved:delegation timed out")
        self.assertEqual(
            self.db.list_gates(item_id=item.id, status=GateStatus.PENDING), []
        )

        # Budget spent ends the wait before the clock does.
        spent_item = self._item(
            stage=Stage.PRE_PRODUCTION,
            spec={"budget": {"allowed_usd": 0.5, "allowed_h": 1.0}},
        )
        run = self.db.create_stage_run(
            item_id=spent_item.id,
            stage=Stage.PRE_PRODUCTION,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=1.0)
        fresh_gate = self.db.open_gate(
            spent_item.id,
            GateType.FAILURE_TRIAGE,
            "fresh technical failure",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": "active",
                    "started_at": _iso(1),
                    "waiting_reason": "budget gone",
                },
            },
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="support",
        )
        self._stamp(spent_item.id, 1)
        waits.sweep(self.db, T0, "test")
        self.assertEqual(self.db.get_item(spent_item.id).stage, Stage.RETIRED)
        self.assertIs(self.db.get_gate(fresh_gate.id).status, GateStatus.REJECTED)
        self.assertEqual(
            self._events(spent_item.id)[0].payload["reason"],
            "technical_unresolved:budget gone",
        )

    def test_blocked_wait_proceeds_when_clear_else_retires_with_reason(self) -> None:
        clear = self._item(status=ItemStatus.BLOCKED)
        self._stamp(clear.id, 7 * 3600)
        stuck = self._item(status=ItemStatus.BLOCKED)
        blocker = self._item()
        self.db.add_dependency(blocker.id, stuck.id)
        self.db.update_item(stuck.id, last_error_sig="waiting for build")
        self._stamp(stuck.id, 7 * 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 2)
        self.assertEqual(self.db.get_item(clear.id).status, ItemStatus.QUEUED)
        clear_event = self._events(clear.id)[0].payload
        self.assertEqual(clear_event["state"], "blocked")
        self.assertEqual(clear_event["outcome"], "proceed")
        self.assertEqual(clear_event["reason"], "blockers_cleared")
        saved = self.db.get_item(stuck.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        stuck_event = self._events(stuck.id)[0].payload
        self.assertEqual(stuck_event["outcome"], "retire")
        self.assertEqual(stuck_event["reason"], "blocked_expired:waiting for build")

    def test_queued_without_run_forces_one_turn_or_retires_at_budget(self) -> None:
        item = self._item(stage=Stage.FIT_ASSESSMENT)
        self._stamp(item.id, 7 * 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        saved = self.db.get_item(item.id)
        self.assertEqual(saved.status, ItemStatus.QUEUED)
        self.assertIsInstance(saved.spec.get("wait_force_turn"), dict)
        event = self._events(item.id)[0].payload
        self.assertEqual(event["state"], "queued_no_run")
        self.assertEqual(event["outcome"], "proceed")
        self.assertEqual(event["reason"], "forced_turn_in_budget")

        spent = self._item(
            stage=Stage.PRE_PRODUCTION,
            spec={"budget": {"allowed_usd": 0.5, "allowed_h": 1.0}},
        )
        run = self.db.create_stage_run(
            item_id=spent.id,
            stage=Stage.PRE_PRODUCTION,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=1.0)
        self._stamp(spent.id, 7 * 3600)
        waits.sweep(self.db, T0, "test")
        saved = self.db.get_item(spent.id)
        self.assertEqual(saved.stage, Stage.RETIRED)
        event = self._events(spent.id)[0].payload
        self.assertEqual(event["outcome"], "retire")
        self.assertTrue(event["reason"].startswith("queue_cap:"))

    def test_parked_stays_parked_and_records_review_once(self) -> None:
        item = self._item(status=ItemStatus.PARKED)
        self._stamp(item.id, 73 * 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        saved = self.db.get_item(item.id)
        self.assertEqual(saved.status, ItemStatus.PARKED)
        payload = self._events(item.id)[0].payload
        self.assertEqual(payload["state"], "parked")
        self.assertEqual(payload["outcome"], "parked_review")
        again = waits.sweep(self.db, T0 + 60, "test")
        self.assertEqual(again["resolved"], [])
        self.assertEqual(len(self._events(item.id)), 1)

    def test_blocked_merge_job_closes_with_conflict_verdict_after_4h(self) -> None:
        job = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #41",
            item_id="item-merge-pr-41",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/41",
            pr_branch="autofactory/owner-41",
            spec={
                "merge": {
                    "pr_number": 41,
                    "pr_url": "https://github.com/example/repo/pull/41",
                    "source_item_id": "owner-41",
                    "blocked_reason": "conflict on recipes/x.yaml",
                    "conflict_signature": "f" * 40,
                    "head_sha": "a" * 40,
                    "base_sha": "b" * 40,
                }
            },
        )
        blocked = self.db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            actor="test",
            updates={
                "spec": {
                    "merge": {
                        **job.spec["merge"],
                        "state": "blocked",
                        "blocked_reason": "conflict on recipes/x.yaml",
                    }
                }
            },
        )
        self._stamp(blocked.id, 5 * 3600)
        with mock.patch("autofactory.scheduler._close_pull_request",
                        side_effect=RuntimeError("gh")):
            failed = waits.sweep(self.db, T0, "test", repo_dir=Path("/tmp"))
        self.assertEqual(failed["resolved"], [])
        self.assertFalse(self.db.get_item(job.id).spec["merge"].get("conflict_verdict"))
        closed: list[int] = []
        with mock.patch("autofactory.scheduler._close_pull_request",
                        side_effect=lambda n, c, **_: closed.append(n)):
            report = waits.sweep(self.db, T0, "test", repo_dir=Path("/tmp"))
        self.assertEqual((len(report["resolved"]), closed), (1, [41]))
        saved = self.db.get_item(job.id)
        self.assertIs(saved.stage, Stage.RETIRED)
        self.assertIs(saved.status, ItemStatus.RETIRED)
        self.assertTrue(saved.spec["merge"]["conflict_verdict"])
        self.assertEqual(
            self.db.pull_request("example/repo", 41)["state"], "closed"
        )
        event = self._events(job.id)[0].payload
        self.assertEqual(event["state"], "merge_blocked")
        self.assertEqual(event["outcome"], "retire")
        self.assertEqual(event["reason"], "conflict_verdict")
        verdicts = [
            row
            for row in self.db.list_events(entity_type="pr", entity_id="41", limit=50)
            if row.event_type == "pr.conflict_verdict"
        ]
        self.assertEqual(len(verdicts), 1)
        self.assertEqual(self.db.list_gates(item_id=job.id), [])
        again = waits.sweep(self.db, T0 + 60, "test")
        self.assertEqual(again["resolved"], [])
        for number, state, status in (
            (47, "blocked", ItemStatus.BLOCKED),
            (48, "armed", ItemStatus.QUEUED),
            (49, "blocked", ItemStatus.PARKED),
            (50, "queued", ItemStatus.PARKED),
            (51, "blocked", ItemStatus.PARKED),
            (52, "blocked", ItemStatus.PARKED),
        ):
            url = f"https://github.com/example/repo/pull/{number}"
            self.db.create_item(
                kind=ItemKind.MERGE_PR, title="M", item_id=f"item-merge-pr-{number}",
                status=status, pr_url=url,
                spec={"merge": {"pr_number": number, "pr_url": url, "state": state,
                                "blocked_reason": "conflict" if state == "blocked" else "",
                                "conflict_verdict": True}},
            )
        self.db.upsert_pull_request_state(
            "example/repo", 51, state="green", item_id="item-merge-pr-51"
        )
        self.db.upsert_pull_request_state(
            "example/repo", 52, state="conflicted", item_id="item-merge-pr-52"
        )
        closed = []
        with mock.patch("autofactory.scheduler._close_pull_request",
                        side_effect=lambda n, c, **_: closed.append(n)):
            waits.sweep(self.db, T0, "test", repo_dir=Path("/tmp"))
        self.assertEqual(sorted(closed), [47, 49, 52])
        self.assertEqual(self.db.pull_request("example/repo", 51)["state"], "green")
        self.assertEqual(self.db.pull_request("example/repo", 52)["state"], "closed")

    def test_blocked_merge_job_without_checkout_still_retires(self) -> None:
        job = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #43",
            item_id="item-merge-pr-43",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/43",
            pr_branch="autofactory/owner-43",
            spec={
                "merge": {
                    "pr_number": 43,
                    "pr_url": "https://github.com/example/repo/pull/43",
                    "source_item_id": "owner-43",
                    "blocked_reason": "local gate is red",
                    "conflict_signature": "c" * 40,
                }
            },
        )
        blocked = self.db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            actor="test",
        )
        self._stamp(blocked.id, 5 * 3600)
        with mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=RuntimeError("no repository checkout"),
        ):
            report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        saved = self.db.get_item(job.id)
        self.assertIs(saved.stage, Stage.RETIRED)
        self.assertIs(saved.status, ItemStatus.RETIRED)
        self.assertTrue(saved.spec["merge"]["conflict_verdict"])
        verdicts = [
            row
            for row in self.db.list_events(entity_type="pr", entity_id="43", limit=50)
            if row.event_type == "pr.conflict_verdict"
        ]
        self.assertEqual(len(verdicts), 1)

    def test_blocked_merge_job_already_carrying_verdict_still_retires(self) -> None:
        job = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #42",
            item_id="item-merge-pr-42",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/42",
            pr_branch="autofactory/owner-42",
            spec={
                "merge": {
                    "pr_number": 42,
                    "pr_url": "https://github.com/example/repo/pull/42",
                    "source_item_id": "owner-42",
                    "blocked_reason": "conflict on recipes/x.yaml",
                    "conflict_signature": "f" * 40,
                    "conflict_verdict": True,
                    "head_sha": "a" * 40,
                    "base_sha": "b" * 40,
                }
            },
        )
        blocked = self.db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            actor="test",
        )
        self._stamp(blocked.id, 5 * 3600)
        report = waits.sweep(self.db, T0, "test")
        self.assertEqual(len(report["resolved"]), 1)
        saved = self.db.get_item(job.id)
        self.assertIs(saved.stage, Stage.RETIRED)
        self.assertIs(saved.status, ItemStatus.RETIRED)
        verdicts = [
            row
            for row in self.db.list_events(entity_type="pr", entity_id="42", limit=50)
            if row.event_type == "pr.conflict_verdict"
        ]
        self.assertEqual(verdicts, [])

    def test_blocked_merge_job_skips_only_while_its_resolver_case_is_live(self) -> None:
        case = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Resolver case",
            item_id="item-resolver-live",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            spec={
                "resolver_case": {
                    "key": "merge_queue:example/repo:43:abc",
                    "family": "merge_queue_ejection",
                    "state": "new",
                }
            },
            actor="test",
        )
        job = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #43",
            item_id="item-merge-pr-43",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/43",
            pr_branch="autofactory/owner-43",
            spec={
                "merge": {
                    "pr_number": 43,
                    "pr_url": "https://github.com/example/repo/pull/43",
                    "blocked_reason": "PR #43 left the merge queue (lost)",
                    "queue_resolver_case": case.id,
                    "queue_state": "exhausted",
                }
            },
        )
        blocked = self.db.transition_item(
            job.id,
            to_status=ItemStatus.BLOCKED,
            actor="test",
            updates={
                "spec": {
                    "merge": {
                        **job.spec["merge"],
                        "state": "blocked",
                    }
                }
            },
        )
        self._stamp(blocked.id, 5 * 3600)
        skipped = waits.sweep(self.db, T0, "test", repo_dir=Path("/tmp"))
        self.assertEqual(skipped["resolved"], [])
        self.assertIs(self.db.get_item(job.id).status, ItemStatus.BLOCKED)

        # A retired case no longer owns the marker; the wait must not skip.
        self.db.transition_item(
            case.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_status=ItemStatus.QUEUED,
            actor="test",
            reason="case retired",
        )
        closed: list[int] = []
        with mock.patch(
            "autofactory.scheduler._close_pull_request",
            side_effect=lambda n, c, **_: closed.append(n),
        ):
            report = waits.sweep(self.db, T0, "test", repo_dir=Path("/tmp"))
        self.assertEqual((len(report["resolved"]), closed), (1, [43]))
        self.assertIs(self.db.get_item(job.id).stage, Stage.RETIRED)

    def test_file_and_default_over_ceiling_clamped_unless_operator_override(self) -> None:
        path = Path(self._td.name) / "budget.json"
        store = BudgetStore(path)
        store.update(
            {"waits": {"durations": {"owner_question": 90 * 3600}}},
            actor="operator",
        )
        self.assertEqual(store.wait_durations()["owner_question"], 90 * 3600)
        doc = store.document()
        self.assertIn("owner_question", doc["waits"]["explicit"])

        # A hand-edited file value over the ceiling with no explicit marker is clamped.
        hand = dict(doc)
        hand["waits"] = {"durations": {"owner_question": 100 * 3600}, "explicit": []}
        path.write_text(json.dumps(hand), encoding="utf-8")
        reloaded = BudgetStore(path)
        self.assertEqual(
            reloaded.document()["waits"]["durations"]["owner_question"],
            float(waits.CEILING_S),
        )
        self.assertEqual(reloaded.wait_durations()["owner_question"], waits.CEILING_S)
        with self.assertRaises(BudgetsError):
            reloaded.update({"waits": {"durations": {"unknown_state": 10}}})
        with self.assertRaises(BudgetsError):
            reloaded.update({"waits": {"durations": {"owner_question": "soon"}}})

    def test_operator_overrides_apply_next_tick_while_paused(self) -> None:
        item = self._item(stage=Stage.FIT_ASSESSMENT)
        gate = self.db.open_gate(
            item.id,
            GateType.LICENSE_UNLOCK,
            "Accept license",
            details={
                "support_class": "owner",
                "boundary": "license",
                "decision_kind": "license",
                "question": "Accept?",
            },
            actor="operator",
        )
        self._stamp_gate(gate.id, 80 * 3600)
        store = BudgetStore(Path(self._td.name) / "live-budget.json")
        store.update(
            {"waits": {"durations": {"owner_question": 90 * 3600}}},
            actor="operator",
        )
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
            spend_store=store,
            clock=lambda: T0,
            initially_paused=True,
        )
        self.assertTrue(scheduler.tick().paused)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.FIT_ASSESSMENT)

        # A shorter live override is reread on the next tick and expires the wait.
        store.update(
            {"waits": {"durations": {"owner_question": 48 * 3600}}},
            actor="operator",
        )
        scheduler.tick()
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.REJECTED)


if __name__ == "__main__":
    unittest.main()
