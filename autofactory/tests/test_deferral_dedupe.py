"""Repeated dispatch deferrals are one deduped wait, not a version per tick."""

from __future__ import annotations

import unittest

from autofactory.db import FactoryDB
from autofactory.health import queue_waits
from autofactory.models import ItemKind, ItemStatus, LeasePurpose, Stage, Track
from autofactory.scheduler import FactoryScheduler
from tests.support import FakeClock, make_test_fleet_config

DETAIL = "insufficient free nodes for shape rank_count=1 (available=0)"
CHANGED = "insufficient free nodes for shape rank_count=2 (available=0)"


class DeferralDedupeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self) -> object:
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Perf item",
            track=Track.PRODUCTION,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            node_cost=1,
        )

    def _scheduler(self, handler, *, free: int = 1, cooldown: float = 60.0) -> FactoryScheduler:
        return FactoryScheduler(
            self.db,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: handler},
            available_nodes_fn=lambda: free,
            clock=self.clock.time,
            deferral_cooldown_s=cooldown,
        )

    def _defer(self, item, detail: str = DETAIL) -> None:
        """Mirror the runtime settle: record the fingerprint, then requeue."""
        self.db.note_deferral(
            item.id,
            item.stage.value,
            detail,
            self.db.active_blocker_nodes(),
            now=self.clock.time(),
        )
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="runtime",
            reason=f"deferred: {detail}"[:300],
        )

    def test_repeated_deferral_keeps_one_version_and_counts(self) -> None:
        item = self._item()

        def handler(it):
            self._defer(it)

        sched = self._scheduler(handler)
        sched.tick()
        first = self.db.get_item(item.id)
        self.assertEqual(first.status, ItemStatus.QUEUED)
        self.assertEqual(first.version, 3)  # created 1, dispatch 2, requeue 3
        row = self.db.get_deferral(item.id)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.count, 1)

        self.clock.advance(5)
        report = sched.tick()
        self.assertEqual(report.dispatched, ())
        self.assertTrue(report.skipped_reasons[item.id].startswith("deferred:"))
        self.assertEqual(self.db.get_item(item.id).version, first.version)
        self.assertEqual(self.db.get_deferral(item.id).count, 2)

    def test_changed_reason_writes_a_new_version(self) -> None:
        item = self._item()
        current = {"detail": DETAIL}

        def handler(it):
            self._defer(it, current["detail"])

        sched = self._scheduler(handler)
        sched.tick()
        version = self.db.get_item(item.id).version
        current["detail"] = CHANGED
        self.clock.advance(61)
        sched.tick()
        self.assertGreater(self.db.get_item(item.id).version, version)
        row = self.db.get_deferral(item.id)
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row.reason, CHANGED)
        self.assertEqual(row.count, 1)

    def test_cooldown_expiry_attempts_once(self) -> None:
        calls: list[int] = []
        item = self._item()

        def handler(it):
            calls.append(it.version)
            self._defer(it)

        sched = self._scheduler(handler)
        sched.tick()
        self.assertEqual(len(calls), 1)
        for _ in range(3):
            self.clock.advance(10)
            sched.tick()
        self.assertEqual(len(calls), 1)  # suppressed inside the window
        version = self.db.get_item(item.id).version
        self.clock.advance(31)
        sched.tick()
        self.assertEqual(len(calls), 2)  # one attempt after 60 s
        self.assertGreater(self.db.get_item(item.id).version, version)
        # The dispatch cleared the suppressed streak; the attempt starts a new one.
        self.assertEqual(self.db.get_deferral(item.id).count, 1)

    def test_blocker_change_bypasses_the_cooldown(self) -> None:
        calls: list[int] = []
        item = self._item()

        def handler(it):
            calls.append(it.version)
            self._defer(it)

        sched = self._scheduler(handler)
        sched.tick()
        self.assertEqual(len(calls), 1)
        self.clock.advance(5)
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        self.db.create_lease(
            holder="other",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-31",),
            expires_at=self.clock.time() + 600.0,
        )
        sched.tick()
        self.assertEqual(len(calls), 2)  # a changed blocker set re-enters now

    def test_status_explains_repeated_deferral(self) -> None:
        item = self._item()

        def handler(it):
            self._defer(it)

        sched = self._scheduler(handler)
        sched.tick()
        self.clock.advance(5)
        report = sched.tick()
        waits = queue_waits(
            self.db, now=self.clock.time(), skip_reasons=report.skipped_reasons
        )
        wait = next(w for w in waits if w.item_id == item.id)
        self.assertIn("deferred", wait.reason)
        self.assertIn("insufficient free nodes", wait.reason)
        self.assertNotEqual(wait.reason, "waiting_for_free_slot")

    def test_negative_control_old_path_churns_versions(self) -> None:
        """With the cooldown disabled the old path writes two versions a tick."""
        item = self._item()

        def handler(it):
            self._defer(it)

        sched = self._scheduler(handler, cooldown=0.0)
        for _ in range(30):
            sched.tick()
            self.clock.advance(1)
        self.assertEqual(self.db.get_item(item.id).version - 1, 60)


if __name__ == "__main__":
    unittest.main()
