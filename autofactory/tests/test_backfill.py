"""Backfill: legacy technical pending gates become delegated support, owner gates stay."""

from __future__ import annotations

import unittest

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
)


class ReclassifyPendingGatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.owner_ids: list[str] = []
        self.technical_ids: list[str] = []
        self._seed_live_shapes()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self, title: str) -> str:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        return item.id

    def _gate(self, item_id: str, gate_type: GateType, summary: str, details: dict | None = None):
        return self.db.open_gate(
            item_id, gate_type, summary, details=details or {}, pause_item=False
        )

    def _seed_live_shapes(self) -> None:
        for title in ("Ship A", "Ship B", "Ship C"):
            gate = self._gate(self._item(title), GateType.SHIP_OR_RETIRE, f"Ship {title}")
            self.owner_ids.append(gate.id)
        for title in ("pin-cve-b", "pin-cve-c", "picom-memory", "picom-end-early"):
            gate = self._gate(
                self._item(title),
                GateType.FAILURE_TRIAGE,
                f"Owner decision for {title}",
                {
                    "origin": "support_agent",
                    "decision_kind": "strategy",
                    "question": f"what next for {title}?",
                },
            )
            self.technical_ids.append(gate.id)
        asset = self._gate(
            self._item("picom-image-prefix"),
            GateType.ASSET_ACQUISITION,
            "Approve support asset work",
            {
                "origin": "support_agent",
                "decision_kind": "spend",
                "question": "may the factory download?",
            },
        )
        self.technical_ids.append(asset.id)
        # A real authority boundary stays with the owner even on a failure gate.
        self.owner_ids.append(
            self._gate(
                self._item("real-spend"),
                GateType.FAILURE_TRIAGE,
                "Spend decision",
                {
                    "boundary": "spend",
                    "requires_owner_authority": True,
                    "question": "approve $40?",
                    "decision_kind": "spend",
                },
            ).id
        )
        self.technical_ids.append(
            self._gate(
                self._item("traceback-gate"),
                GateType.FAILURE_TRIAGE,
                "Unhandled exception",
                {"traceback": "Traceback (most recent call last): boom"},
            ).id
        )

    def _pending_owner(self) -> list[str]:
        return [
            gate.id
            for gate in self.db.list_gates(status=GateStatus.PENDING)
            if gates.classify_gate(gate) == "owner"
        ]

    def test_dry_run_writes_nothing_and_reports_the_split(self) -> None:
        events_before = len(self.db.list_events(limit=10000))
        report = gates.reclassify_pending_gates(self.db, dry_run=True, actor="test")
        self.assertEqual(report["owner"], 4)
        self.assertEqual(report["technical"], 6)
        self.assertEqual(report["delegated"], 6)
        self.assertEqual(report["reclassified"], 0)
        self.assertEqual(len(self.db.list_gates(status=GateStatus.PENDING)), 10)
        self.assertEqual(self.db.list_items(track=Track.SUPPORT), [])
        self.assertEqual(len(self.db.list_events(limit=10000)), events_before)

    def test_apply_delegates_technical_gates_and_keeps_owner_gates(self) -> None:
        report = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["reclassified"], 6)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(set(self._pending_owner()), set(self.owner_ids))
        for gate_id in self.technical_ids:
            gate = self.db.get_gate(gate_id)
            self.assertEqual(gate.status, GateStatus.DEFERRED)
            self.assertEqual(gates.classify_gate(gate), "technical")
            handling = gate.details["agent_handling"]
            self.assertEqual(handling["state"], "waiting")
            self.assertIn(handling["tier"], (1, 2))
            self.assertTrue(handling["support_item_id"])
            delegated = self.db.get_item(handling["support_item_id"])
            self.assertIsNotNone(delegated)
            self.assertEqual(delegated.track, Track.SUPPORT)
            self.assertEqual(delegated.spec["delegation"]["source_gate_id"], gate_id)
        # All four legacy support-agent strategy gates start at tier 2.
        for gate_id in self.technical_ids[:4]:
            self.assertEqual(self.db.get_gate(gate_id).details["agent_handling"]["tier"], 2)
        self.assertEqual(len(self.db.list_items(track=Track.SUPPORT)), 6)
        reclassified = [
            event
            for event in self.db.list_events(limit=10000)
            if event.event_type == "gate.reclassified"
        ]
        self.assertEqual(len(reclassified), 6)

    def test_second_apply_is_a_no_op(self) -> None:
        gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        support_before = len(self.db.list_items(track=Track.SUPPORT))
        events_before = len(self.db.list_events(limit=10000))
        report = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["reclassified"], 0)
        self.assertEqual(report["technical"], 0)
        self.assertEqual(len(self.db.list_items(track=Track.SUPPORT)), support_before)
        self.assertEqual(len(self.db.list_events(limit=10000)), events_before)

    def test_apply_reuses_a_delegated_item_created_before_a_crash(self) -> None:
        gate = self.db.get_gate(self.technical_ids[0])
        item = self.db.get_item(gate.item_id)
        existing = gates.create_delegated_item(
            self.db, item, gate, tier=2, actor="test", origin="reclassified"
        )
        report = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["reclassified"], 6)
        self.assertEqual(len(self.db.list_items(track=Track.SUPPORT)), 6)
        refreshed = self.db.get_gate(gate.id)
        self.assertEqual(
            refreshed.details["agent_handling"]["support_item_id"], existing.id
        )


if __name__ == "__main__":
    unittest.main()
