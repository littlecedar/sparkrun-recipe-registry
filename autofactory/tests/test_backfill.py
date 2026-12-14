"""Self-resolution: legacy technical pending gates self-repair, delegate or escalate."""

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


class SelfResolvePendingGatesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.owner_ids: list[str] = []
        self.technical_ids: list[str] = []
        self.support_ids: list[str] = []
        self.escalated_ids: list[str] = []
        self._seed_live_shapes()

    def tearDown(self) -> None:
        self.db.close()

    def _item(
        self,
        title: str,
        *,
        track: Track = Track.PRODUCTION,
        stage: Stage = Stage.PERFORMANCE_ASSESSMENT,
        status: ItemStatus = ItemStatus.QUEUED,
    ) -> str:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=track,
            stage=stage,
            status=status,
        )
        return item.id

    def _gate(
        self, item_id: str, gate_type: GateType, summary: str, details: dict | None = None
    ):
        return self.db.open_gate(
            item_id, gate_type, summary, details=details or {}, pause_item=False
        )

    def _seed_live_shapes(self) -> None:
        for title in ("Ship A", "Ship B", "Ship C"):
            gate = self._gate(self._item(title), GateType.SHIP_OR_RETIRE, f"Ship {title}")
            self.owner_ids.append(gate.id)
        # A money requirement is an owner spend, even on an asset gate.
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
        self.owner_ids.append(asset.id)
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
        for title, failure in (
            ("fit-instrument", "Fit failed: benchmark instrument mismatch"),
            ("fit-dependency", "Fit failed: dependency version conflict"),
            ("fit-pr-head", "Fit failed: stale PR head"),
            ("fit-truncated", "Fit failed: truncated finish payload"),
        ):
            self.technical_ids.append(
                self._gate(
                    self._item(title),
                    GateType.FAILURE_TRIAGE,
                    failure,
                    {
                        "origin": "runtime",
                        "decision_kind": "strategy",
                        "question": f"what next for {title}?",
                    },
                ).id
            )
        self.escalated_ids.append(
            self._gate(
                self._item("traceback-gate"),
                GateType.FAILURE_TRIAGE,
                "Unhandled exception",
                {"traceback": "Traceback (most recent call last): boom"},
            ).id
        )
        for title, failure in (
            ("pin-cve-b", "Authoring failed: truncated finish payload"),
            ("pin-cve-c", "Authoring failed: sqlite write lock"),
        ):
            support_id = self._item(
                title, track=Track.SUPPORT, stage=Stage.AUTHORING
            )
            self.support_ids.append(
                self._gate(
                    support_id,
                    GateType.FAILURE_TRIAGE,
                    failure,
                    {
                        "origin": "support_agent",
                        "decision_kind": "strategy",
                        "question": f"what next for {title}?",
                    },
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
        report = gates.selfresolve_technical_gates(self.db, dry_run=True, actor="test")
        self.assertEqual(report["owner"], 5)
        self.assertEqual(report["technical"], 7)
        self.assertEqual(report["delegated"], 4)
        self.assertEqual(report["self_repair"], 2)
        self.assertEqual(report["parked"], 0)
        self.assertEqual(report["escalated"], 1)
        self.assertEqual(report["reclassified"], 0)
        self.assertEqual(len(self.db.list_gates(status=GateStatus.PENDING)), 12)
        self.assertEqual(len(self.db.list_items(track=Track.SUPPORT)), 2)
        self.assertEqual(len(self.db.list_events(limit=10000)), events_before)

    def test_apply_resolves_technical_gates_and_keeps_owner_gates(self) -> None:
        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["reclassified"], 7)
        self.assertEqual(report["failed"], 0)
        self.assertEqual(set(self._pending_owner()), set(self.owner_ids))
        for gate_id in self.owner_ids:
            self.assertTrue(self.db.get_gate(gate_id).details.get("story"))
        for gate_id in self.technical_ids:
            gate = self.db.get_gate(gate_id)
            self.assertIs(gate.status, GateStatus.DEFERRED)
            self.assertEqual(gates.classify_gate(gate), "technical")
            handling = gate.details["agent_handling"]
            self.assertEqual(handling["state"], "waiting")
            self.assertEqual(handling["tier"], 2)
            delegated = self.db.get_item(handling["support_item_id"])
            self.assertIsNotNone(delegated)
            self.assertIs(delegated.track, Track.SUPPORT)
            self.assertEqual(delegated.spec["delegation"]["source_gate_id"], gate_id)
            self.assertTrue(delegated.spec["delegation"]["instruction"])
        for gate_id in self.support_ids:
            gate = self.db.get_gate(gate_id)
            self.assertIs(gate.status, GateStatus.APPROVED)
            self.assertEqual(gate.details.get("outcome"), "self_repair")
            item = self.db.get_item(gate.item_id)
            self.assertIs(item.status, ItemStatus.QUEUED)
            self.assertTrue(item.spec["support"]["operator_instruction"])
        for gate_id in self.escalated_ids:
            gate = self.db.get_gate(gate_id)
            self.assertIs(gate.status, GateStatus.DEFERRED)
            case_item = self.db.get_item(gates.support_item_id(gate))
            self.assertIsNotNone(case_item)
            self.assertIs(case_item.track, Track.SUPPORT)
            self.assertEqual(case_item.spec["resolver_case"]["affected"], [gate.item_id])
            item = self.db.get_item(gate.item_id)
            self.assertIsNot(item.status, ItemStatus.PARKED)
            self.assertIsNot(item.status, ItemStatus.RETIRED)

    def test_second_apply_is_a_no_op(self) -> None:
        gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        support_before = len(self.db.list_items(track=Track.SUPPORT))
        events_before = len(self.db.list_events(limit=10000))
        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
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
        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["reclassified"], 7)
        children = [
            child
            for child in self.db.list_items(track=Track.SUPPORT)
            if (child.spec.get("delegation") or {}).get("source_gate_id") == gate.id
        ]
        self.assertEqual([child.id for child in children], [existing.id])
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
            "Fit failed: truncated finish payload",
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

        dry = gates.selfresolve_technical_gates(self.db, dry_run=True, actor="test")
        self.assertEqual(dry["tier_capped"], 1)
        self.assertEqual(self.db.get_gate(gate.id).details["agent_handling"]["tier"], 3)

        applied = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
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

        again = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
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
            self.db,
            escalated_item,
            GateType.FAILURE_TRIAGE,
            "truncated finish payload",
            actor="test",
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
        no_cap = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(no_cap["tier_capped"], 0)
        self.assertEqual(
            self.db.get_gate(escalated_gate.id).details["agent_handling"]["tier"], 3
        )

    def test_support_track_gates_self_repair_without_nested_twins(self) -> None:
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
            "Authoring failed: truncated finish payload for pin-cve-c-vllm",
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
            "Fit failed: truncated finish payload for the production arm",
            {
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "what next for the production arm?",
            },
        )

        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")

        self.assertEqual(report["support_source"], 3)
        refreshed_support = self.db.get_gate(support_gate.id)
        self.assertIs(refreshed_support.status, GateStatus.APPROVED)
        self.assertEqual(refreshed_support.details.get("outcome"), "self_repair")
        refreshed_item = self.db.get_item(support_item.id)
        self.assertIs(refreshed_item.status, ItemStatus.QUEUED)
        self.assertIn(
            "fresh workspace",
            refreshed_item.spec["support"]["operator_instruction"],
        )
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
