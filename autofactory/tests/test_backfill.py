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
        # Prior support-agent attempts do not raise the starting tier: history is not
        # a current conclusion, so every fresh legacy gate starts at tier 1.
        for gate_id in self.technical_ids:
            self.assertEqual(self.db.get_gate(gate_id).details["agent_handling"]["tier"], 1)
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


    def test_formula_tier_three_is_capped_to_two(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Tier Cap Arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "legacy formula gate",
            details={"origin": "support_agent", "question": "what next?"},
            actor="test",
        )
        # Simulate the old formula's tier-3 artifact.
        self.db.annotate_gate(
            gate.id, "agent_handling", {"tier": 3, "waiting_reason": "old formula"}, actor="test"
        )
        delegated = next(
            entry
            for entry in self.db.list_items(track=Track.SUPPORT)
            if (entry.spec.get("delegation") or {}).get("source_gate_id") == gate.id
        )
        self.db.update_item(
            delegated.id,
            expected_version=delegated.version,
            spec={
                **delegated.spec,
                "delegation": {**delegated.spec["delegation"], "tier": 3},
            },
            actor="test",
        )

        dry = gates.reclassify_pending_gates(self.db, dry_run=True, actor="test")
        self.assertEqual(dry["tier_capped"], 1)
        self.assertEqual(self.db.get_gate(gate.id).details["agent_handling"]["tier"], 3)

        applied = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(applied["tier_capped"], 1)
        refreshed = self.db.get_gate(gate.id)
        self.assertEqual(refreshed.details["agent_handling"]["tier"], 2)
        self.assertIn(
            "tier 3 is reserved", refreshed.details["agent_handling"]["waiting_reason"]
        )
        self.assertEqual(
            self.db.get_item(delegated.id).spec["delegation"]["tier"], 2
        )
        events = [
            event
            for event in self.db.list_events(limit=10000)
            if event.event_type == "gate.reclassified"
            and event.entity_id == gate.id
            and event.payload.get("to_tier") == 2
        ]
        self.assertEqual(len(events), 1)

        again = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(again["tier_capped"], 0)
        self.assertEqual(self.db.get_gate(gate.id).details["agent_handling"]["tier"], 2)

        # An explicitly escalated tier-3 gate is pending and is never capped.
        escalated_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Escalated Arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        escalated_gate = gates.open_technical_gate(
            self.db, escalated_item, GateType.FAILURE_TRIAGE, "escalated", actor="test"
        )
        self.db.annotate_gate(
            escalated_gate.id, "agent_handling", {"state": "active"}, actor="test"
        )
        self.db.escalate_gate(
            escalated_gate.id,
            kind="spend",
            question="approve the build?",
            actor="test",
        )
        no_cap = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(no_cap["tier_capped"], 0)
        self.assertEqual(
            self.db.get_gate(escalated_gate.id).details["agent_handling"]["tier"], 3
        )


    def test_support_track_gates_never_become_nested_twins(self) -> None:
        support_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated support: Authoring failed: pin-cve-c-vllm",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )
        support_gate = self._gate(
            support_item.id,
            GateType.FAILURE_TRIAGE,
            "Authoring failed: pin-cve-c-vllm",
            {
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "what next for pin-cve-c-vllm?",
            },
        )
        # Negative control: a production item's technical gate still delegates.
        prod_item = self._item("production arm")
        prod_gate = self._gate(
            prod_item,
            GateType.FAILURE_TRIAGE,
            "Authoring failed: production arm",
            {
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "what next for the production arm?",
            },
        )

        report = gates.reclassify_pending_gates(self.db, dry_run=False, actor="test")

        self.assertEqual(report["support_source"], 1)
        refreshed_support = self.db.get_gate(support_gate.id)
        self.assertEqual(refreshed_support.status, GateStatus.PENDING)
        handling = refreshed_support.details.get("agent_handling") or {}
        self.assertNotIn("support_item_id", handling)
        twins = [
            item
            for item in self.db.list_items(track=Track.SUPPORT)
            if (item.spec.get("delegation") or {}).get("source_gate_id") == support_gate.id
        ]
        self.assertEqual(twins, [])
        delegated = [
            item
            for item in self.db.list_items(track=Track.SUPPORT)
            if (item.spec.get("delegation") or {}).get("source_gate_id") == prod_gate.id
        ]
        self.assertEqual(len(delegated), 1)
        self.assertEqual(delegated[0].spec["delegation"]["source_gate_id"], prod_gate.id)


if __name__ == "__main__":
    unittest.main()
