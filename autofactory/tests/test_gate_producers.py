"""Slice 1: only license, spend and cutover owner boundaries open owner cards."""

from __future__ import annotations

import unittest

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.gates import GateViolationError
from autofactory.models import GateStatus, GateType, ItemKind, ItemStatus, Stage, Track
from autofactory.pipeline import inclusion, support


class GateProducerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(
        self,
        stage: Stage = Stage.PRE_PRODUCTION,
        *,
        track: Track = Track.PRODUCTION,
        status: ItemStatus = ItemStatus.QUEUED,
    ) -> object:
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="producer check",
            target_lane="qwen4",
            recipe_path="recipes/qwen4/a.yaml",
            track=track,
            stage=stage,
            status=status,
        )

    def test_owner_boundaries_are_only_license_spend_cutover(self) -> None:
        item = self._item()
        cases = [
            (
                GateType.LICENSE_UNLOCK,
                "license",
                {
                    "support_class": "owner",
                    "boundary": "license",
                    "decision_kind": "license",
                    "question": "Accept the license?",
                },
            ),
            (
                GateType.FAILURE_TRIAGE,
                "spend",
                {
                    "support_class": "owner",
                    "boundary": "spend",
                    "decision_kind": "spend",
                    "question": "Approve this spend?",
                },
            ),
            (
                GateType.SHIP_OR_RETIRE,
                "cutover",
                {
                    "support_class": "owner",
                    "boundary": "cutover",
                    "decision_kind": "cutover",
                    "question": "Ship or retire?",
                },
            ),
        ]
        for gate_type, expected, details in cases:
            gate = gates.open_gate(
                self.db,
                item.id,
                gate_type,
                f"confirm {expected}",
                details=details,
                pause_item=False,
                actor="test",
            )
            self.assertEqual(gates.classify_gate(gate), "owner")
            self.assertIn(
                gates.owner_decision_kind(gate),
                gates.OWNER_DECISION_KINDS,
            )
            self.assertEqual(gates.owner_decision_kind(gate), expected)
            self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")

    def test_a_fourth_owner_kind_is_rejected(self) -> None:
        item = self._item()
        with self.assertRaises(GateViolationError):
            gates.open_gate(
                self.db,
                item.id,
                GateType.FAILURE_TRIAGE,
                "apply a structural change",
                details={
                    "support_class": "owner",
                    "boundary": "structural_change",
                    "decision_kind": "structural_change",
                    "question": "Apply?",
                },
                actor="test",
            )
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_post_fit_and_bare_owner_requests_are_technical(self) -> None:
        post_fit = {"gate_type": GateType.POST_FIT.value, "details": {}}
        bare_owner = {
            "gate_type": GateType.FAILURE_TRIAGE.value,
            "details": {"support_class": "owner"},
        }
        self.assertEqual(gates.classify_gate(post_fit), "technical")
        self.assertEqual(gates.classify_gate(bare_owner), "technical")

    def test_support_boundary_card_uses_canonical_kind(self) -> None:
        item = self._item(Stage.RESEARCHING, track=Track.SUPPORT)
        gate = support._open_owner_card(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "need credentials",
            details={
                "support_class": "owner",
                "boundary": "license",
                "decision_kind": "license",
                "question": "Provide access?",
            },
            actor="test",
        )
        assert gate is not None
        self.assertEqual(gates.classify_gate(gate), "owner")
        self.assertEqual(gates.owner_decision_kind(gate), "license")

    def test_inclusion_retest_and_retire_record_verdicts_without_cards(self) -> None:
        item = self._item(
            Stage.INCLUSION_ASSESSMENT, status=ItemStatus.RUNNING
        )
        requeued = inclusion._requeue_retest(
            self.db, item, actor="test", summary="retest in budget"
        )
        self.assertEqual(requeued.stage, Stage.PERFORMANCE_ASSESSMENT)
        self.assertEqual(requeued.status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertTrue(
            any(
                event.event_type == "inclusion.retest"
                for event in self.db.list_events(
                    entity_type="item", entity_id=item.id
                )
            )
        )
        retire_item = self._item(
            Stage.INCLUSION_ASSESSMENT, status=ItemStatus.RUNNING
        )
        retired = inclusion._retire_inclusion_card(
            self.db, retire_item, actor="test", summary="retire with verdict"
        )
        self.assertEqual(retired.stage, Stage.RETIRED)
        self.assertEqual(self.db.list_gates(item_id=retire_item.id), [])
        self.assertTrue(
            any(
                event.event_type == "inclusion.retired"
                for event in self.db.list_events(
                    entity_type="item", entity_id=retire_item.id
                )
            )
        )


if __name__ == "__main__":
    unittest.main()
