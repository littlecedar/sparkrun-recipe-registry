"""Gate lifecycle invariants: no invisible approvals, no technical escalation in the inbox."""

from __future__ import annotations

import tempfile
import time
import unittest
from unittest import mock

from autofactory import gates, health
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
)
from autofactory.pipeline import support as support_pipeline
from autofactory.watch import repairs
from autofactory.watch.detectors import stalled_item


class GateLifecycleFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _item(
        self,
        *,
        track: Track = Track.PRODUCTION,
        stage: Stage = Stage.FIT_ASSESSMENT,
        status: ItemStatus = ItemStatus.QUEUED,
        title: str = "lifecycle item",
    ):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=track,
            stage=stage,
            status=status,
        )


class AwaitingVisibilityTests(GateLifecycleFixture):
    def test_technical_gate_parks_blocked_never_awaiting_approval(self) -> None:
        item = self._item(stage=Stage.PRE_PRODUCTION)
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "preprod failed: truncated finish payload",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.DEFERRED)
        self.assertIs(gates.classify_gate(gate), "technical")
        parked = self.db.get_item(item.id)
        self.assertIs(parked.status, ItemStatus.BLOCKED)
        self.assertIs(parked.stage, Stage.PRE_PRODUCTION)
        self.assertNotIn(
            item.id,
            {row["item_id"] for row in health.awaiting_without_owner_gate(self.db)},
        )

    def test_owner_escalation_parks_awaiting_with_a_pending_gate(self) -> None:
        item = self._item(stage=Stage.PRE_PRODUCTION)
        gate = gates.open_owner_escalation(
            self.db,
            item.id,
            GateType.FAILURE_TRIAGE,
            "Owner (spend) for the build",
            details={
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "Approve the paid build?",
                "on_approval": "run the build",
                "requirements": [{"kind": "spend", "summary": "paid build"}],
            },
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.PENDING)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)

    def test_ungated_production_row_cannot_enter_awaiting_approval(self) -> None:
        item = self._item()
        with self.assertRaises(Exception) as ctx:
            self.db.transition_item(
                item.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
            )
        self.assertIn("no pending owner gate", str(ctx.exception))
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_mutation_control_without_the_gate_check_the_transition_succeeds(self) -> None:
        """Forcing the pending-owner check true lets the same row await approval."""
        item = self._item()
        with mock.patch.object(gates, "has_pending_owner_gate", return_value=True):
            moved = self.db.transition_item(
                item.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
            )
        self.assertIs(moved.status, ItemStatus.AWAITING_APPROVAL)

    def test_repair_returns_every_gate_less_awaiting_row_to_its_queue(self) -> None:
        prod = self._item(title="production gate-less")
        support = self._item(
            track=Track.SUPPORT, stage=Stage.AUTHORING, title="support gate-less"
        )
        owned = self._item(title="owner-gated")
        self.db.open_gate(
            owned.id,
            GateType.LICENSE_UNLOCK,
            "Accept the license",
            pause_item=False,
            actor="operator",
        )
        for item in (prod, support, owned):
            if item.id != owned.id:
                self.db.reassess_item(
                    item.id,
                    status=ItemStatus.AWAITING_APPROVAL,
                    actor="test",
                    reason="simulate the invisible approval",
                )
            else:
                self.db.reassess_item(
                    item.id,
                    status=ItemStatus.AWAITING_APPROVAL,
                    actor="test",
                    reason="owner gate holds this row",
                )
        repaired = self.db.repair_awaiting_without_owner_gate(actor="test")
        self.assertEqual(
            sorted(row["item_id"] for row in repaired), sorted([prod.id, support.id])
        )
        self.assertIs(self.db.get_item(prod.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_item(support.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_item(owned.id).status, ItemStatus.AWAITING_APPROVAL)
        self.assertEqual(self.db.repair_awaiting_without_owner_gate(actor="test"), [])

    def test_watch_sights_and_requeues_a_fresh_gate_less_awaiting_row(self) -> None:
        item = self._item(title="invisible approval")
        self.db.reassess_item(
            item.id,
            status=ItemStatus.AWAITING_APPROVAL,
            actor="test",
            reason="simulate the invisible approval",
        )
        row = self.db.get_item(item.id)
        snapshot = {
            "now": time.time(),
            "items": [row.to_dict()],
            "gates": [],
            "open_runs": [],
            "runs": [],
            "thresholds": {},
            "suppress": True,
            "scheduler": {"paused": False},
        }
        findings = stalled_item(snapshot)
        self.assertEqual([f.subject for f in findings], [f"item:{item.id}"])
        result = repairs.requeue_item(
            self.db, findings[0], snapshot
        )
        self.assertTrue(result.applied, result.refusal)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)


class EscalationRoutingTests(GateLifecycleFixture):
    def _delegated_asset_gate(self):
        source = self._item(stage=Stage.PRE_PRODUCTION, title="Arm with missing snapshot")
        gate = gates.open_technical_gate(
            self.db,
            source,
            GateType.ASSET_ACQUISITION,
            "Approve asset acquisition for Arm: head snapshot missing",
            details={
                "decision_kind": "download",
                "requirements": [
                    {"kind": "download", "summary": "hf download Org/Model@abc"}
                ],
                "question": "Approve download?",
            },
            actor="test",
        )
        child = gates.support_item_for_gate(self.db, gate)
        self.assertIsNotNone(child)
        return source, gate, child

    def test_download_escalation_is_routed_to_the_failure_pipeline(self) -> None:
        source, gate, child = self._delegated_asset_gate()
        self.assertIs(self.db.get_item(source.id).status, ItemStatus.BLOCKED)
        result = support_pipeline._delegation_escalation(
            self.db,
            child,
            {
                "kind": "download",
                "question": "Approve download on the head?",
                "requirements": [
                    {"kind": "download", "summary": "hf download Org/Model@abc"}
                ],
            },
            evidence="head snapshot missing (snapshot directory absent)",
            actor="test",
        )
        self.assertIsNotNone(result)
        # Never an owner gate: the source gate stays deferred and the failure has
        # a resolver case carrying it.
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)
        self.assertIs(gates.classify_gate(self.db.get_gate(gate.id)), "technical")
        pending = [
            g for g in self.db.list_gates(status=GateStatus.PENDING)
            if g.item_id == source.id
        ]
        self.assertEqual(pending, [])
        self.assertIs(self.db.get_item(source.id).status, ItemStatus.BLOCKED)
        cases = [
            item
            for item in self.db.list_items(track=Track.SUPPORT)
            if isinstance(item.spec, dict) and item.spec.get("resolver_case")
        ]
        self.assertEqual(len(cases), 1)
        self.assertEqual(
            self.db.get_gate(gate.id).details["agent_handling"]["support_item_id"],
            cases[0].id,
        )
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id
            )
            if event.event_type == "gate.technical_escalation"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["case_item_id"], cases[0].id)

    def test_mutation_control_forcing_owner_class_still_classifies_technical(self) -> None:
        """Forcing the owner path for a download cannot mint a three-kind owner card."""
        source, gate, child = self._delegated_asset_gate()
        with mock.patch.object(gates, "escalation_is_owner", return_value=True):
            support_pipeline._delegation_escalation(
                self.db,
                child,
                {
                    "kind": "download",
                    "question": "Approve download on the head?",
                    "requirements": [
                        {"kind": "download", "summary": "hf download Org/Model@abc"}
                    ],
                },
                evidence="head snapshot missing (snapshot directory absent)",
                actor="test",
            )
        escalated = self.db.get_gate(gate.id)
        self.assertIs(gates.classify_gate(escalated), "technical")

    def test_db_escalate_gate_refuses_a_technical_kind(self) -> None:
        item = self._item()
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "deferred technical gate",
            details={"question": "why?", "origin": "runtime"},
            initial_status=GateStatus.DEFERRED,
            actor="test",
        )
        self.db.annotate_gate(
            gate.id, "agent_handling", {"state": "active", "tier": 2}, actor="agent"
        )
        with self.assertRaises(ValueError):
            self.db.escalate_gate(
                gate.id,
                kind="download",
                question="Approve download?",
                actor="test",
            )
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)

    def test_ask_owner_refuses_a_download_requirement(self) -> None:
        cfg = object()
        item = self._item(
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.RUNNING,
            title="support ask",
        )
        with self.assertRaises(support_pipeline.SupportStageError):
            support_pipeline._apply_backlog(
                self.db,
                item,
                {
                    "plan": "pull the weights",
                    "acceptance": ["done"],
                    "reason": "needs an asset",
                    "action": "ask_owner",
                    "boundary": "spend",
                    "question": "approve the download?",
                    "requirements": [{"kind": "download", "summary": "hf download X"}],
                },
                actor="test",
                cfg=cfg,
            )


if __name__ == "__main__":
    unittest.main()
