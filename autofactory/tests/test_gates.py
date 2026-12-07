"""Gate classification and transition rules (owner vs technical, boundary markers)."""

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


class GateClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Classify Me",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

    def tearDown(self) -> None:
        self.db.close()

    def _gate(self, gate_type: GateType, details: dict | None = None):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Classify Me",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        return self.db.open_gate(
            item.id, gate_type, "gate", details=details or {}, pause_item=False
        )

    def test_owner_gate_types(self) -> None:
        for gate_type in (
            GateType.SHIP_OR_RETIRE,
            GateType.LICENSE_UNLOCK,
            GateType.POST_FIT,
        ):
            with self.subTest(gate_type=gate_type.value):
                gate = self._gate(gate_type)
                self.assertEqual(gates.classify_gate(gate), "owner")

    def test_technical_gate_types(self) -> None:
        for gate_type in (
            GateType.ASSET_ACQUISITION,
            GateType.UNKNOWN_EXCEPTION,
            GateType.FAILURE_TRIAGE,
        ):
            with self.subTest(gate_type=gate_type.value):
                gate = self._gate(gate_type, {"question": "what happened?"})
                self.assertEqual(gates.classify_gate(gate), "technical")

    def test_explicit_stamp_wins(self) -> None:
        self.assertEqual(
            gates.classify_gate(
                self._gate(GateType.LICENSE_UNLOCK, {"support_class": "technical"})
            ),
            "technical",
        )
        self.assertEqual(
            gates.classify_gate(
                self._gate(GateType.ASSET_ACQUISITION, {"support_class": "owner"})
            ),
            "owner",
        )

    def test_legacy_strategy_stamp_is_technical(self) -> None:
        gate = self._gate(
            GateType.FAILURE_TRIAGE,
            {
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "port or abandon?",
            },
        )
        self.assertEqual(gates.classify_gate(gate), "technical")

    def test_boundary_with_question_is_owner(self) -> None:
        for kind in ("licence", "spend", "external_access"):
            with self.subTest(kind=kind):
                gate = self._gate(
                    GateType.FAILURE_TRIAGE,
                    {
                        "boundary": kind,
                        "requires_owner_authority": True,
                        "question": f"approve {kind}?",
                    },
                )
                self.assertEqual(gates.classify_gate(gate), "owner")

    def test_boundary_kind_via_explicit_authority_flag(self) -> None:
        gate = self._gate(
            GateType.FAILURE_TRIAGE,
            {
                "requires_owner_authority": True,
                "boundary_kind": "spend",
                "question": "approve $40?",
            },
        )
        self.assertEqual(gates.classify_gate(gate), "owner")

    def test_boundary_without_question_is_technical(self) -> None:
        gate = self._gate(
            GateType.FAILURE_TRIAGE,
            {"boundary": "spend", "requires_owner_authority": True},
        )
        self.assertEqual(gates.classify_gate(gate), "technical")

    def test_traceback_content_does_not_make_a_gate_owner(self) -> None:
        gate = self._gate(
            GateType.FAILURE_TRIAGE,
            {
                "origin": "runtime",
                "decision_kind": "strategy",
                "question": "why?",
                "traceback": "Traceback (most recent call last): boom",
                "attempts": [{"action": "retry"}],
            },
        )
        self.assertEqual(gates.classify_gate(gate), "technical")

    def test_technical_gate_on_a_support_item_creates_no_child(self) -> None:
        support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated support: Technical support: example arm",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=ItemStatus.RUNNING,
        )
        gate = gates.open_technical_gate(
            self.db,
            support,
            GateType.FAILURE_TRIAGE,
            "the support item's own failure",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.PENDING)
        self.assertEqual(
            gate.details["agent_handling"]["waiting_reason"],
            "support item's own failure; no delegated child",
        )
        self.assertEqual(
            [i.id for i in self.db.list_items(track=Track.SUPPORT)], [support.id]
        )

    def test_technical_gate_on_a_production_item_still_delegates(self) -> None:
        gate = gates.open_technical_gate(
            self.db,
            self.item,
            GateType.FAILURE_TRIAGE,
            "a production failure",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.DEFERRED)
        children = [
            item
            for item in self.db.list_items(track=Track.SUPPORT)
            if item.spec.get("delegation", {}).get("source_gate_id") == gate.id
        ]
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0].title, f"Technical support: {self.item.title}")

    def test_explicit_tier_three_is_clamped_to_two(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Explicit Tier",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "tier three request",
            tier=3,
            actor="test",
        )
        self.assertEqual(gate.details["agent_handling"]["tier"], 2)

    def test_technical_escalation_preserves_a_long_agent_reason(self) -> None:
        reason = "x" * 1500
        gate = gates.open_technical_escalation(
            self.db,
            self.item.id,
            GateType.FAILURE_TRIAGE,
            "triage",
            agent_reason=reason,
            question="what next?",
            actor="test",
        )
        self.assertEqual(gate.details["agent_reason"], reason)

    def test_default_transition(self) -> None:
        self.assertEqual(
            gates.default_transition(GateType.POST_FIT, GateStatus.APPROVED),
            (Stage.PRE_PRODUCTION, ItemStatus.QUEUED),
        )
        self.assertEqual(
            gates.default_transition(GateType.SHIP_OR_RETIRE, GateStatus.REJECTED),
            (Stage.RETIRED, ItemStatus.RETIRED),
        )
        self.assertEqual(
            gates.default_transition(GateType.FAILURE_TRIAGE, GateStatus.DEFERRED),
            (None, ItemStatus.AWAITING_APPROVAL),
        )
        self.assertEqual(
            gates.default_transition(
                GateType.FAILURE_TRIAGE,
                GateStatus.APPROVED,
                next_stage="authoring",
                next_status="queued",
            ),
            (Stage.AUTHORING, ItemStatus.QUEUED),
        )


if __name__ == "__main__":
    unittest.main()
