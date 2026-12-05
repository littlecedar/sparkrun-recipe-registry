"""Unit tests and negative controls for scheduler.py (priority weights, dynamic slots, gates, exceptions)."""

from __future__ import annotations

import unittest

from autofactory.db import FactoryDB
from autofactory.models import (
    GateType,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
)
from autofactory.scheduler import (
    REQUIRED_PIPELINE_STAGES,
    FactoryScheduler,
    SchedulerNotReadyError,
    rank_queued_items,
)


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

    def test_support_track_items_are_never_ranked(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
