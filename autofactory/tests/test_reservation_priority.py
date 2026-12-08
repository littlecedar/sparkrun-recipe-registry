"""Operator rule: the largest fitting node reservation dispatches first."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.scheduler import (
    FactoryScheduler,
    RankedItem,
    order_dispatch_candidates,
    rank_queued_items,
)


def _item(
    db: FactoryDB,
    title: str,
    *,
    node_cost: int = 1,
    tier: int = 10,
):
    return db.create_item(
        kind=ItemKind.MODEL,
        title=title,
        stage=Stage.PERFORMANCE_ASSESSMENT,
        status=ItemStatus.QUEUED,
        priority_tier=tier,
        node_cost=node_cost,
        tp=node_cost,
        pp=1,
        actor="test",
    )


def _entries(db: FactoryDB, now: float | None = None):
    ranked, _skipped = rank_queued_items(db, now=now)
    return [(Track.PRODUCTION, entry) for entry in ranked]


def _order(entries, *, free_nodes, now=None, starve_s=900.0, reserved_ids=None):
    return order_dispatch_candidates(
        entries,
        free_nodes=free_nodes,
        starve_s=starve_s,
        now=time.time() if now is None else now,
        reserved_ids=set(reserved_ids or ()),
    )


class ReservationOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_largest_fitting_reservation_is_first(self) -> None:
        big = _item(self.db, "big", node_cost=4, tier=10)
        mid = _item(self.db, "mid", node_cost=2, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=1)
        ordered = _order(_entries(self.db), free_nodes=4)
        self.assertEqual(
            [entry.item.id for _kind, entry in ordered], [big.id, mid.id, small.id]
        )
        self.assertEqual([entry.item.node_cost for _kind, entry in ordered], [4, 2, 1])

    def test_non_fitting_reservation_is_never_partially_placed(self) -> None:
        big = _item(self.db, "big", node_cost=4, tier=1)
        mid = _item(self.db, "mid", node_cost=2, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=1)
        ordered = _order(_entries(self.db), free_nodes=3)
        ids = [entry.item.id for _kind, entry in ordered]
        self.assertEqual(ids, [mid.id, small.id, big.id])
        self.assertLess(ids.index(big.id), len(ids))
        self.assertEqual(ids[-1], big.id)

    def test_largest_of_two_fitting_reservations_is_first(self) -> None:
        four = _item(self.db, "four", node_cost=4, tier=1)
        six = _item(self.db, "six", node_cost=6, tier=10)
        ordered = _order(_entries(self.db), free_nodes=6)
        self.assertEqual(
            [entry.item.id for _kind, entry in ordered], [six.id, four.id]
        )

    def test_equal_reservations_keep_the_server_priority(self) -> None:
        first = _item(self.db, "first", node_cost=2, tier=1)
        later = _item(self.db, "later", node_cost=2, tier=10)
        ordered = _order(_entries(self.db), free_nodes=6)
        self.assertEqual(
            [entry.item.id for _kind, entry in ordered], [first.id, later.id]
        )

    def test_starved_small_item_is_boosted_at_the_threshold(self) -> None:
        large = _item(self.db, "large", node_cost=4, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=10)
        now = 10_000.0
        entries = _entries(self.db, now=now)

        def age(item):
            return now - 1_000.0 if item.id == small.id else now - 10.0

        with mock.patch("autofactory.scheduler._queue_entry_epoch", side_effect=age):
            ordered = _order(entries, free_nodes=6, now=now)
        self.assertEqual(
            [entry.item.id for _kind, entry in ordered], [small.id, large.id]
        )

    def test_merge_lane_keeps_its_prefix_over_a_larger_agent_item(self) -> None:
        merge_item = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #1",
            item_id="item-merge-pr-1",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/1",
            spec={"merge": {"pr_number": 1}},
            actor="test",
        )
        big = _item(self.db, "big", node_cost=4, tier=1)
        entries = [
            (
                Track.SUPPORT,
                RankedItem(
                    item=merge_item,
                    weight=1.0,
                    transitively_blocked_ids=(),
                    transitively_blocked_hours=0.0,
                ),
            ),
            (
                Track.PRODUCTION,
                RankedItem(
                    item=big,
                    weight=1.0,
                    transitively_blocked_ids=(),
                    transitively_blocked_hours=0.0,
                ),
            ),
        ]
        ordered = _order(entries, free_nodes=4)
        self.assertEqual(
            [entry.item.id for _kind, entry in ordered], [merge_item.id, big.id]
        )


class DispatchOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _scheduler(self, free_nodes: int, seen: list[str]) -> FactoryScheduler:
        return FactoryScheduler(
            self.db,
            stage_handlers={
                Stage.PERFORMANCE_ASSESSMENT: lambda item: seen.append(item.id)
            },
            available_nodes_fn=lambda: free_nodes,
            dispatch_slots_fn=lambda: 4,
            clock=time.time,
        )

    def test_free_four_dispatches_the_four_node_reservation_first(self) -> None:
        big = _item(self.db, "big", node_cost=4, tier=10)
        mid = _item(self.db, "mid", node_cost=2, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=1)
        seen: list[str] = []
        report = self._scheduler(4, seen).tick(max_dispatches=3)
        self.assertEqual(seen, [big.id, mid.id, small.id])
        self.assertEqual(report.dispatched, (big.id, mid.id, small.id))

    def test_free_three_skips_the_four_and_runs_the_two_then_one(self) -> None:
        big = _item(self.db, "big", node_cost=4, tier=1)
        mid = _item(self.db, "mid", node_cost=2, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=1)
        seen: list[str] = []
        report = self._scheduler(3, seen).tick(max_dispatches=3)
        self.assertEqual(seen, [mid.id, small.id])
        self.assertNotIn(big.id, report.dispatched)
        self.assertIn("insufficient_nodes", report.skipped_reasons[big.id])

    def test_free_six_dispatches_the_six_node_reservation_first(self) -> None:
        four = _item(self.db, "four", node_cost=4, tier=1)
        six = _item(self.db, "six", node_cost=6, tier=10)
        seen: list[str] = []
        self._scheduler(6, seen).tick(max_dispatches=2)
        self.assertEqual(seen, [six.id, four.id])

    def test_equal_costs_keep_the_existing_priority(self) -> None:
        first = _item(self.db, "first", node_cost=2, tier=1)
        later = _item(self.db, "later", node_cost=2, tier=10)
        seen: list[str] = []
        self._scheduler(4, seen).tick(max_dispatches=2)
        self.assertEqual(seen, [first.id, later.id])

    def test_mutation_control_without_the_rule_the_small_item_runs_first(self) -> None:
        big = _item(self.db, "big", node_cost=4, tier=10)
        mid = _item(self.db, "mid", node_cost=2, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=1)
        seen: list[str] = []
        with mock.patch(
            "autofactory.scheduler.order_dispatch_candidates",
            side_effect=lambda entries, **_: list(entries),
        ):
            self._scheduler(4, seen).tick(max_dispatches=3)
        self.assertEqual(seen, [mid.id, small.id, big.id])

    def test_mutation_control_without_the_starved_boost_the_large_item_wins(self) -> None:
        large = _item(self.db, "large", node_cost=4, tier=1)
        small = _item(self.db, "small", node_cost=1, tier=10)
        now = 10_000.0
        entries = _entries(self.db, now=now)
        with mock.patch(
            "autofactory.scheduler._queue_entry_epoch", return_value=now
        ):
            ordered = _order(entries, free_nodes=6, now=now)
        self.assertEqual(
            [entry.item.id for _kind, entry in ordered], [large.id, small.id]
        )


if __name__ == "__main__":
    unittest.main()
