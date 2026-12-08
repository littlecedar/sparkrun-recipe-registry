"""Gate classification and transition rules (owner vs technical, boundary markers)."""

from __future__ import annotations

import unittest

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.models import (
    ConflictError,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    RunnerKind,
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
            (None, None),
        )
        gate = self._gate(GateType.SHIP_OR_RETIRE)
        self.assertEqual(
            gates.rejection_transition(self.db, gate),
            (Stage.RETIRED, ItemStatus.RETIRED),
        )
        self.db.open_gate(gate.item_id, GateType.POST_FIT, "sibling blocker")
        self.assertEqual(gates.rejection_transition(self.db, gate), (None, None))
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


class TechnicalEscalationActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Anchor resweep",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.BLOCKED,
            spec={"support": {"plan": {"text": "Re-derive every cite."}}},
        )

    def tearDown(self) -> None:
        self.db.close()

    def _gate(self, gate_id: str = "gate-t3", **details) -> object:
        merged = {
            "support_class": "technical",
            "question": "An instruction that changes the turn would change the outcome.",
            "agent_handling": {"state": "escalated", "tier": 3},
            "escalation": {
                "failure": {"class": "schema_error", "cause": "schema_limit", "exit_code": None},
                "attempts": [{"n": [1], "class": "schema_error", "key_line": "summary too long"}],
                "interruptions": [],
                "need": {
                    "kind": "instruction",
                    "sentence": "An instruction that changes the turn would change the outcome.",
                    "options": ["retry_instruction", "park", "retire"],
                },
            },
        }
        merged.update(details)
        return self.db.open_gate(
            self.item.id,
            GateType.FAILURE_TRIAGE,
            "Technical escalation: authoring payload rejected for length",
            gate_id=gate_id,
            details=merged,
            actor="test",
        )

    def test_retry_needs_an_instruction(self) -> None:
        gate = self._gate()
        with self.assertRaises(ValueError):
            gates.technical_action(self.db, gate.id, "retry", actor="operator")
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_retry_resets_the_budget_and_keeps_the_instruction(self) -> None:
        gate = self._gate()
        self.db.update_item(self.item.id, retry_count=2, last_error_sig="old")
        resolved, item, idempotent = gates.technical_action(
            self.db,
            gate.id,
            "retry",
            instruction="Emit the JSON only; the edit is already in the workspace.",
            actor="alice",
        )
        self.assertFalse(idempotent)
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        self.assertEqual(resolved.details["outcome"], "retry")
        self.assertEqual((item.stage, item.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(item.retry_count, 0)
        self.assertEqual(item.last_error_sig, "")
        support = item.spec["support"]
        self.assertIn("Emit the JSON only", support["operator_instruction"])
        self.assertIn("attempt_budget_reset", support)
        events = [
            event
            for event in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if event.event_type == "gate.technical_retry"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "alice")
        self.assertIn("Emit the JSON only", events[0].payload["instruction"])
        self.assertTrue(events[0].payload["attempt_budget_reset"])

        replay, same_item, idempotent = gates.technical_action(
            self.db, gate.id, "retry", instruction="different text", actor="bob"
        )
        self.assertTrue(idempotent)
        self.assertEqual(replay.status, resolved.status)
        self.assertEqual(replay.resolved_at, resolved.resolved_at)
        self.assertEqual(replay.decision_note, resolved.decision_note)
        self.assertEqual(same_item.version, item.version)
        events = [
            event
            for event in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if event.event_type == "gate.technical_retry"
        ]
        self.assertEqual(len(events), 1)

    def test_park_records_the_reason_without_counting_a_decision(self) -> None:
        gate = self._gate()
        resolved, item, _ = gates.technical_action(
            self.db, gate.id, "park", reason="owner parked the arm", actor="alice"
        )
        self.assertEqual(item.status, ItemStatus.PARKED)
        self.assertEqual(resolved.status, GateStatus.REJECTED)
        self.assertTrue(resolved.details["parked"])
        self.assertEqual(resolved.details["technical_response"]["reason"], "owner parked the arm")
        events = [
            event
            for event in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if event.event_type == "gate.technical_park"
        ]
        self.assertEqual(events[0].payload["reason"], "owner parked the arm")
        self.assertEqual(events[0].actor, "alice")

    def test_retire_records_the_reason(self) -> None:
        gate = self._gate()
        resolved, item, _ = gates.technical_action(
            self.db, gate.id, "retire", reason="scope dropped", actor="alice"
        )
        self.assertEqual((item.stage, item.status), (Stage.RETIRED, ItemStatus.RETIRED))
        self.assertTrue(resolved.details["retired"])
        self.assertEqual(resolved.details["retire_reason"], "scope dropped")

    def test_owner_and_tier_two_gates_refuse_technical_actions(self) -> None:
        owner = self.db.open_gate(
            self.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship?",
            gate_id="gate-owner",
            details={"support_class": "owner", "question": "ship it?"},
            actor="test",
        )
        with self.assertRaises(ValueError):
            gates.technical_action(self.db, owner.id, "retire", reason="no")
        tier2 = self._gate(
            "gate-tier2",
            agent_handling={"state": "waiting", "tier": 2},
        )
        with self.assertRaises(ValueError):
            gates.technical_action(self.db, tier2.id, "park", reason="no")

    def test_repair_voids_an_interrupted_escalation_and_requeues_free(self) -> None:
        gate = self._gate(
            "gate-interrupted",
            attempts=[
                {"attempt": 1, "error_class": "schema_error", "error": "no JSON object found"},
                {
                    "attempt": 2,
                    "error_class": "nonzero_exit",
                    "detail": "omp exited 143: Stopped by SIGTERM",
                    "exit_code": 143,
                },
            ],
        )
        run = self.db.create_stage_run(
            item_id=self.item.id,
            stage=Stage.AUTHORING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            log_path="",
        )
        self.db.finish_stage_run(
            run.id,
            status="failed",
            output={"attempts": gate.details["attempts"]},
            error_class="nonzero_exit",
            error_detail="omp exited 143: Stopped by SIGTERM",
        )
        result = gates.repair_interrupted_escalation(self.db, gate.id, actor="operator")
        self.assertEqual(result["gate"].status, GateStatus.REJECTED)
        self.assertTrue(result["gate"].details["voided"])
        self.assertEqual(result["item"].status, ItemStatus.QUEUED)
        self.assertEqual(result["item"].stage, Stage.AUTHORING)
        self.assertEqual(result["item"].retry_count, 0)
        self.assertEqual(result["item"].spec["interruptions"][0]["cause"], "daemon_shutdown")
        self.assertEqual(self.db.get_stage_run(run.id).status, "interrupted")
        self.assertEqual(gates._technical_tier(self.db, self.item.id, GateType.FAILURE_TRIAGE), 1)
        events = [
            event
            for event in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if event.event_type == "gate.voided"
        ]
        self.assertEqual(len(events), 1)
        self.assertFalse(events[0].payload["counted_as_failure"])

    def test_repair_refuses_a_card_without_interruption_evidence(self) -> None:
        gate = self._gate("gate-real", attempts=[
            {"attempt": 1, "error_class": "schema_error", "error": "no JSON object found"}
        ])
        with self.assertRaises(ConflictError):
            gates.repair_interrupted_escalation(self.db, gate.id, actor="operator")


class RetirementGateDismissalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Retired Arm",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_retiring_an_item_voids_its_open_gates(self) -> None:
        pending = self.db.open_gate(
            self.item.id, GateType.POST_FIT, "approve fit", pause_item=False
        )
        deferred = self.db.open_gate(
            self.item.id,
            GateType.ASSET_ACQUISITION,
            "asset build?",
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
        )
        self.db.transition_item(
            self.item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="alice",
            reason="scope dropped",
        )
        for gate in (pending, deferred):
            with self.subTest(gate=gate.id):
                closed = self.db.get_gate(gate.id)
                self.assertEqual(closed.status, GateStatus.REJECTED)
                self.assertTrue(closed.details["voided"])
                self.assertIn("item retired", closed.details["void_reason"])
                self.assertIn("item retired", closed.decision_note)
                self.assertEqual(closed.resolved_by, "alice")
                events = [
                    event
                    for event in self.db.list_recent_events(
                        entity_type="gate", entity_id=gate.id
                    )
                    if event.event_type == "gate.voided"
                ]
                self.assertEqual(len(events), 1)
                self.assertIn("item retired", events[0].payload["reason"])
                self.assertFalse(events[0].payload["counted_as_failure"])

        # Retirement leaves nothing unresolved for the item.
        self.assertEqual(
            [
                gate.id
                for gate in self.db.list_gates(item_id=self.item.id)
                if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
            ],
            [],
        )

    def test_live_item_keeps_its_pending_gate(self) -> None:
        gate = self.db.open_gate(
            self.item.id, GateType.POST_FIT, "approve fit", pause_item=False
        )
        self.db.transition_item(
            self.item.id,
            to_status=ItemStatus.BLOCKED,
            actor="alice",
            reason="wait for capacity",
        )
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)


if __name__ == "__main__":
    unittest.main()
