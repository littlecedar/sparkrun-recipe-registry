"""Unit tests and negative controls for scheduler.py (priority weights, dynamic slots, gates, exceptions)."""

from __future__ import annotations

import time
from unittest import mock
import unittest

from autofactory.db import FactoryDB
from autofactory.health import reservation_states
from autofactory.leases import LeaseManager
from autofactory.models import (
    SUPPORT_DISPATCH_STAGES,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    Stage,
    Track,
)
from autofactory.scheduler import (
    REQUIRED_PIPELINE_STAGES,
    FactoryScheduler,
    SchedulerNotReadyError,
    rank_queued_items,
    rank_support_items,
)
from tests.support import make_test_fleet_config


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def test_daemon_startup_pause_and_missing_stage_handlers_fail_closed(self) -> None:
        """Negative control: an unconfigured scheduler cannot resume or dispatch work."""
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Must remain queued",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        sched = FactoryScheduler(self.db, initially_paused=True)
        self.assertTrue(sched.paused)
        self.assertFalse(sched.pipeline_ready)
        self.assertEqual(sched.missing_stage_handlers, tuple(s.value for s in REQUIRED_PIPELINE_STAGES))
        self.assertTrue(sched.tick().paused)
        with self.assertRaises(SchedulerNotReadyError):
            sched.resume(actor="operator")
        self.assertTrue(sched.paused)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_paused_scheduler_starts_no_support_item_and_resume_dispatches(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support turn",
            track=Track.SUPPORT,
            stage=Stage.RESEARCHING,
            status=ItemStatus.QUEUED,
        )
        calls: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
            initially_paused=True,
            support_dispatch=True,
            support_handlers={
                stage: (lambda it: calls.append(it.id)) for stage in SUPPORT_DISPATCH_STAGES
            },
            support_max_runs=1,
        )
        self.assertTrue(sched.tick().paused)
        self.assertEqual(calls, [])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

        sched.resume(actor="operator", reason="in-flight work drained")
        report = sched.tick()
        self.assertFalse(report.paused)
        self.assertEqual(calls, [item.id])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)

    def test_pause_and_resume_persist_actor_and_reason(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state" / "scheduler-state.json"
            sched = FactoryScheduler(
                self.db,
                stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
                state_path=state,
            )
            self.assertIsNone(sched.persisted_state())

            sched.pause(actor="operator", reason="holding the fleet")
            record = json.loads(state.read_text())
            self.assertTrue(record["paused"])
            self.assertEqual(record["actor"], "operator")
            self.assertEqual(record["reason"], "holding the fleet")
            self.assertTrue(record["at"])

            sched.resume(actor="triage-agent", reason="gate resolved")
            record = json.loads(state.read_text())
            self.assertFalse(record["paused"])
            self.assertEqual(record["actor"], "triage-agent")
            self.assertEqual(record["reason"], "gate resolved")

            # A refused resume must not persist a running state.
            not_ready = FactoryScheduler(self.db, initially_paused=True, state_path=state)
            with self.assertRaises(SchedulerNotReadyError):
                not_ready.resume(actor="operator")
            self.assertFalse(json.loads(state.read_text())["paused"])
            self.assertTrue(not_ready.paused)

    def test_priority_weighting_floats_unblocking_work_above_lighter_independent_work(self) -> None:
        # Item A takes 2.0h but transitively blocks B (3.0h) and C (4.0h) -> weight = 2 - 7 = -5.0
        a = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Blocker A",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=2.0,
        )
        b = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Downstream B",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=3.0,
        )
        c = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Downstream C",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=4.0,
        )
        # Independent item D takes only 0.5h -> weight = +0.5
        d = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Light D",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=0.5,
        )
        # Priority tier 1 item E always ranks first regardless of weight!
        e = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Priority Tier 1 E",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            priority_tier=1,
            estimate_h=5.0,
        )
        self.db.add_dependency(a.id, b.id)
        self.db.add_dependency(b.id, c.id)

        ranked, skipped = rank_queued_items(self.db)
        self.assertEqual([r.item.id for r in ranked], [e.id, a.id, d.id])
        self.assertAlmostEqual(ranked[1].weight, -5.0)
        self.assertIn(b.id, skipped)
        self.assertIn(c.id, skipped)

    def test_completed_census_edges_are_visible_but_live_blockers_still_hold_work(self) -> None:
        census = self.db.create_item(
            item_id="picom-census-snapshot",
            kind=ItemKind.MAINTENANCE,
            title="Completed Picom upstream census snapshot",
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        follow_up = self.db.create_item(
            item_id="picom-follow-up",
            kind=ItemKind.MAINTENANCE,
            title="Picom follow-up after the completed census",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        live_blocker = self.db.create_item(
            item_id="picom-live-blocker",
            kind=ItemKind.MAINTENANCE,
            title="Outstanding Picom prerequisite",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        held_follow_up = self.db.create_item(
            item_id="picom-held-follow-up",
            kind=ItemKind.MAINTENANCE,
            title="Picom follow-up with a live blocker",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.add_dependency(census.id, follow_up.id)
        self.db.add_dependency(live_blocker.id, held_follow_up.id)

        ranked, skipped = rank_queued_items(self.db)

        self.assertIn((census.id, follow_up.id), {
            (dep.blocker_id, dep.blocked_id) for dep in self.db.list_dependencies()
        })
        self.assertIn(follow_up.id, [entry.item.id for entry in ranked])
        self.assertNotIn(follow_up.id, skipped)
        self.assertEqual(skipped[held_follow_up.id], f"blocked_by:{live_blocker.id}")
        self.assertNotIn(held_follow_up.id, [entry.item.id for entry in ranked])

    def test_support_track_items_are_never_ranked_as_production(self) -> None:
        support = self.db.create_item(
            kind=ItemKind.MODEL, title="Support backlog", track=Track.SUPPORT
        )
        production = self.db.create_item(
            kind=ItemKind.MODEL, title="Production fit", stage=Stage.FIT_ASSESSMENT
        )
        ranked, _ = rank_queued_items(self.db)
        ranked_ids = [r.item.id for r in ranked]
        self.assertIn(production.id, ranked_ids)
        self.assertNotIn(support.id, ranked_ids)

        support_ranked, _ = rank_support_items(self.db)
        self.assertEqual([r.item.id for r in support_ranked], [support.id])

    def test_support_ranking_honours_gates_blockers_and_backoff(self) -> None:
        gated = self.db.create_item(
            kind=ItemKind.MODEL, title="Gated support", track=Track.SUPPORT
        )
        blocker = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocking support", track=Track.SUPPORT
        )
        blocked = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocked support", track=Track.SUPPORT
        )
        backed_off = self.db.create_item(
            kind=ItemKind.MODEL, title="Backed-off support", track=Track.SUPPORT
        )
        ready = self.db.create_item(
            kind=ItemKind.MODEL, title="Ready support", track=Track.SUPPORT
        )
        self.db.open_gate(
            gated.id,
            GateType.FAILURE_TRIAGE,
            summary="needs a decision",
            actor="operator",
            pause_item=False,
        )
        self.db.add_dependency(blocker.id, blocked.id)
        self.db.update_item(backed_off.id, next_retry_at=time.time() + 300.0)

        ranked, skipped = rank_support_items(self.db)
        ids = [r.item.id for r in ranked]
        self.assertEqual(ids, [blocker.id, ready.id])
        self.assertEqual(skipped[gated.id], "unresolved_gate")
        self.assertEqual(skipped[blocked.id], f"blocked_by:{blocker.id}")
        self.assertTrue(skipped[backed_off.id].startswith("retry_backoff:"))

    def test_support_dispatch_is_capped_and_kill_switch_works(self) -> None:
        for idx in range(3):
            self.db.create_item(
                kind=ItemKind.MODEL, title=f"Support {idx}", track=Track.SUPPORT
            )
        handlers = {stage: mock.Mock() for stage in (Stage.BACKLOG,)}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=True,
            support_max_runs=1,
            support_starvation_s=0.0,
            support_overflow_runs=0,
            dispatch_slots_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.support_dispatched), 1)
        self.assertEqual(len(report.dispatched), 1)
        self.assertEqual(handlers[Stage.BACKLOG].call_count, 1)

        for item in self.db.list_items(status=ItemStatus.RUNNING.value):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
        off = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=False,
            support_max_runs=1,
            support_starvation_s=0.0,
            dispatch_slots_fn=lambda: 4,
        )
        report = off.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(handlers[Stage.BACKLOG].call_count, 1)

    def test_support_starvation_reserves_a_slot_after_the_threshold(self) -> None:
        for idx in range(2):
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Production {idx}",
                stage=Stage.FIT_ASSESSMENT,
            )
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Support {idx}",
                track=Track.SUPPORT,
            )
        prod = {stage: mock.Mock() for stage in (Stage.FIT_ASSESSMENT,)}
        support = {stage: mock.Mock() for stage in (Stage.BACKLOG,)}
        fresh = FactoryScheduler(
            self.db,
            stage_handlers=prod,
            support_handlers=support,
            support_dispatch=True,
            support_max_runs=1,
            support_starvation_s=900.0,
            clock=lambda: time.time() + 10.0,
            dispatch_slots_fn=lambda: 3,
        )
        report = fresh.tick(max_dispatches=3)
        self.assertEqual(len(report.support_dispatched), 1)
        self.assertEqual(len(report.dispatched), 3)

        for item in self.db.list_items(status=ItemStatus.RUNNING.value):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
        starved = FactoryScheduler(
            self.db,
            stage_handlers=prod,
            support_handlers=support,
            support_dispatch=True,
            support_max_runs=1,
            support_starvation_s=0.0,
            clock=lambda: time.time() + 10.0,
            dispatch_slots_fn=lambda: 3,
        )
        report = starved.tick(max_dispatches=3)
        # The starvation allowance admits one overflow turn, so neither support item
        # waits behind the other for the whole slot duration.
        self.assertEqual(len(report.support_dispatched), 2)
        self.assertEqual(len(report.dispatched), 3)

    def test_support_done_unblocks_a_production_fit_row(self) -> None:
        blocker = self.db.create_item(
            kind=ItemKind.MODEL, title="Support blocker", track=Track.SUPPORT
        )
        production = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Blocked production fit",
            stage=Stage.FIT_ASSESSMENT,
        )
        self.db.add_dependency(blocker.id, production.id)
        ranked, skipped = rank_queued_items(self.db)
        self.assertNotIn(production.id, [entry.item.id for entry in ranked])
        self.assertEqual(skipped[production.id], f"blocked_by:{blocker.id}")

        self.db.reassess_item(
            blocker.id,
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            actor="test",
            reason="support work complete",
        )
        ranked, skipped = rank_queued_items(self.db)
        self.assertIn(production.id, [entry.item.id for entry in ranked])
        self.assertNotIn(production.id, skipped)

    def test_support_boot_needs_free_nodes_but_other_support_work_does_not(self) -> None:
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Boot support",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            node_cost=2,
            tp=2,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 2,
                    }
                }
            },
        )
        research = self.db.create_item(
            kind=ItemKind.MODEL, title="Research support", track=Track.SUPPORT
        )
        handlers = {
            Stage.VERIFYING: mock.Mock(),
            Stage.BACKLOG: mock.Mock(),
        }
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=True,
            support_max_runs=2,
            support_starvation_s=0.0,
            available_nodes_fn=lambda: 1,
            dispatch_slots_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, (research.id,))
        self.assertEqual(
            report.skipped_reasons[boot.id],
            "insufficient_nodes:need=2,free=1",
        )

    def test_production_keeps_priority_while_support_has_a_free_slot(self) -> None:
        for idx in range(2):
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Production {idx}",
                stage=Stage.FIT_ASSESSMENT,
            )
        self.db.create_item(kind=ItemKind.MODEL, title="Support", track=Track.SUPPORT)
        prod = {Stage.FIT_ASSESSMENT: mock.Mock()}
        support = {Stage.BACKLOG: mock.Mock()}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers=prod,
            support_handlers=support,
            support_dispatch=True,
            support_max_runs=1,
            support_starvation_s=900.0,
            clock=lambda: time.time() + 10.0,
            dispatch_slots_fn=lambda: 2,
        )
        report = scheduler.tick(max_dispatches=2)
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(set(report.dispatched), {i.id for i in self.db.list_items(status="running")})

    def test_dynamic_pull_prevents_static_slice_node_stranding_negative_control(self) -> None:
        """Negative control: a 4-node item waiting for nodes MUST NOT strand a 1-node item when 2 nodes are free."""
        big = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Big 4-node arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            priority_tier=1,
            node_cost=4,
            tp=4,
            pp=1,
        )
        small = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Small 1-node arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            priority_tier=10,
            node_cost=1,
            tp=1,
            pp=1,
        )
        ran: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: lambda it: ran.append(it.id)},
            available_nodes_fn=lambda: 2,
        )
        report = sched.tick()
        self.assertEqual(report.dispatched, (small.id,))
        self.assertEqual(ran, [small.id])
        self.assertIn("insufficient_nodes", report.skipped_reasons[big.id])

    def test_unapproved_gate_bypass_refusal_and_unhandled_exception_pause_control(self) -> None:
        """Negative controls: unresolved gate blocks dispatch; unhandled exception opens unknown_exception gate."""
        gated = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Gated Item",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(gated.id, GateType.POST_FIT, summary="wait for approval", pause_item=False)

        boomer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Boomer Item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

        def _boom(_it):
            raise RuntimeError("unexpected transport meltdown")

        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                Stage.PRE_PRODUCTION: lambda _it: self.fail("gated item MUST NOT be dispatched"),
                Stage.FIT_ASSESSMENT: _boom,
            },
        )
        report = sched.tick()
        self.assertEqual(report.dispatched, (boomer.id,))
        self.assertEqual(report.skipped_reasons.get(gated.id), "unresolved_gate")
        self.assertEqual(len(report.errors), 1)

        paused_boomer = self.db.get_item(boomer.id)
        assert paused_boomer is not None
        self.assertEqual(paused_boomer.status, ItemStatus.AWAITING_APPROVAL)
        gates = self.db.list_gates(item_id=boomer.id, gate_type=GateType.UNKNOWN_EXCEPTION)
        self.assertEqual(len(gates), 1)
        self.assertIn("unexpected transport meltdown", gates[0].summary)

        # Pausing scheduler stops all dispatches.
        sched.pause(actor="operator")
        r_paused = sched.tick()
        self.assertTrue(r_paused.paused)
        self.assertEqual(r_paused.dispatched, ())

    def test_materialize_leases_an_approved_reservation(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        sched = FactoryScheduler(
            self.db, lease_manager=LeaseManager(self.db, make_test_fleet_config())
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Reserved quartet",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Reserve four nodes",
            details={
                "boundary": "hardware",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1},
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")

        self.assertEqual(sched.materialize_reservation_holds(), [item.id])
        leases = self.db.list_active_leases()
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0].item_id, item.id)
        self.assertEqual(len(leases[0].node_ids), 4)

    def test_materialize_records_a_reservation_error_once_per_change(self) -> None:
        """A busy fleet must not re-annotate the gate on every scheduler tick."""
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        sched = FactoryScheduler(
            self.db, lease_manager=LeaseManager(self.db, make_test_fleet_config())
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Reserved quartet",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Reserve four nodes",
            details={
                "boundary": "hardware",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1},
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")

        def error_events() -> int:
            return sum(
                1
                for event in self.db.list_recent_events(
                    entity_type="gate", entity_id=gate.id, limit=200
                )
                if event.payload.get("key") == "reservation_error"
            )

        first = self.db.create_lease(
            holder="operator",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-30", "node-31", "node-32", "node-33", "node-34"),
            expires_at=time.time() + 3600,
        )
        self.assertEqual(sched.materialize_reservation_holds(), [])
        self.assertEqual(sched.materialize_reservation_holds(), [])
        self.assertEqual(error_events(), 1)
        state = next(
            row for row in reservation_states(self.db) if row["item_id"] == item.id
        )
        self.assertIn("insufficient free nodes", state["reason"])

        # A different free-node set is a changed failure: recorded once more.
        self.db.release_lease(first.id, actor="operator", reason="test")
        second = self.db.create_lease(
            holder="operator",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34", "node-35"),
            expires_at=time.time() + 3600,
        )
        self.assertEqual(sched.materialize_reservation_holds(), [])
        self.assertEqual(sched.materialize_reservation_holds(), [])
        self.assertEqual(error_events(), 2)

        # Once nodes free up the hold lands and the stale error is cleared.
        self.db.release_lease(second.id, actor="operator", reason="test")
        self.assertEqual(sched.materialize_reservation_holds(), [item.id])
        cleared = self.db.get_gate(gate.id)
        assert cleared is not None
        self.assertNotIn("reservation_error", cleared.details)
        self.assertIn("reservation_hold", cleared.details)

    def test_materialize_reaps_an_expired_hold_and_leases_the_next_approval(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        sched = FactoryScheduler(
            self.db, lease_manager=LeaseManager(self.db, make_test_fleet_config())
        )
        first = self.db.create_item(
            kind=ItemKind.MODEL,
            title="First reservation",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
        )
        first_gate = self.db.open_gate(
            first.id,
            GateType.FAILURE_TRIAGE,
            "Reserve four nodes",
            details={
                "boundary": "hardware",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1},
                "reservation_hold": {"lease_id": "lease-expired"},
            },
            pause_item=False,
        )
        self.db.resolve_gate(first_gate.id, GateStatus.APPROVED, actor="operator")
        expired = self.db.create_lease(
            holder=f"support:{first.id}",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34"),
            item_id=first.id,
            window_name=f"reservation:{first_gate.id}",
            expires_at=time.time() - 10,
            actor="operator",
        )
        second = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Second reservation",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
        )
        second_gate = self.db.open_gate(
            second.id,
            GateType.FAILURE_TRIAGE,
            "Reserve four nodes",
            details={
                "boundary": "hardware",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1},
            },
            pause_item=False,
        )
        self.db.resolve_gate(second_gate.id, GateStatus.APPROVED, actor="operator")

        self.assertEqual(sched.materialize_reservation_holds(), [second.id])
        self.assertTrue(self.db.get_lease(expired.id).released_at)
        leases = self.db.list_active_leases()
        self.assertEqual([lease.item_id for lease in leases], [second.id])
        self.assertEqual(len(leases[0].node_ids), 4)
        ordinary = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Ordinary support work",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            priority_tier=1,
        )
        reserved = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Reserved quartet work",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            priority_tier=9,
            node_cost=4,
        )
        gate = self.db.open_gate(
            reserved.id,
            GateType.FAILURE_TRIAGE,
            "Reserve four nodes",
            details={
                "boundary": "hardware",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1},
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")

        ranked, _skipped = rank_support_items(self.db)

        self.assertTrue(ranked)
        self.assertEqual(ranked[0].item.id, reserved.id)
        self.assertIn(ordinary.id, [entry.item.id for entry in ranked])


if __name__ == "__main__":
    unittest.main()
