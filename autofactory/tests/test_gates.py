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
        ):
            with self.subTest(gate_type=gate_type.value):
                gate = self._gate(gate_type)
                self.assertEqual(gates.classify_gate(gate), "owner")
        post_fit = self._gate(GateType.POST_FIT)
        self.assertEqual(gates.classify_gate(post_fit), "technical")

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
            "technical",
        )
        self.assertEqual(
            gates.classify_gate(
                self._gate(
                    GateType.ASSET_ACQUISITION,
                    {
                        "support_class": "owner",
                        "boundary": "spend",
                        "question": "approve?",
                    },
                )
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

    def test_support_item_failure_self_repairs_without_a_child(self) -> None:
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
            "Verifying failed: truncated finish payload",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.APPROVED)
        self.assertEqual(gate.details.get("outcome"), "self_repair")
        refreshed = self.db.get_item(support.id)
        self.assertIs(refreshed.status, ItemStatus.QUEUED)
        self.assertIn(
            "fresh workspace",
            refreshed.spec["support"]["operator_instruction"],
        )
        self.assertEqual(refreshed.spec["support"]["self_repairs"], 1)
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

    def test_owner_escalation_preserves_a_long_agent_reason(self) -> None:
        reason = "x" * 1500
        gate = gates.open_owner_escalation(
            self.db,
            self.item.id,
            GateType.FAILURE_TRIAGE,
            "triage",
            details={"boundary": "spend", "requires_owner_authority": True},
            agent_reason=reason,
            question="approve the spend?",
            actor="test",
        )
        self.assertEqual(gate.details["agent_reason"], reason)
        self.assertEqual(gate.details["support_class"], "owner")
        self.assertTrue(gate.details["story"])

    def test_owner_escalation_refuses_a_technical_failure(self) -> None:
        with self.assertRaises(ValueError):
            gates.open_owner_escalation(
                self.db,
                self.item.id,
                GateType.FAILURE_TRIAGE,
                "truncated finish payload",
                agent_reason="the payload was truncated",
                question="what next?",
                actor="test",
            )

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


class RetiredSupportGateReconcileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.parent = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Parent Arm",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

    def tearDown(self) -> None:
        self.db.close()

    def _support(self, status: ItemStatus = ItemStatus.RUNNING):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support Arm",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=status,
        )

    def _retire(self, item) -> None:
        self.db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="support",
            reason="delegation escalated: spend",
        )

    def _owner_question_gate(self, support, gate_id: str):
        return self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "Approve the spend this work needs?",
            gate_id=gate_id,
            details={
                "question": "Approve the spend this work needs?",
                "boundary": "spend",
                "tier_history": [{"state": "escalated", "tier": 3, "kind": "spend"}],
                "agent_handling": {
                    "state": "escalated",
                    "tier": 3,
                    "support_item_id": support.id,
                },
            },
            pause_item=False,
        )

    def test_support_retirement_voids_the_gates_it_raised(self) -> None:
        support = self._support()
        own_gate = self.db.open_gate(
            support.id, GateType.FAILURE_TRIAGE, "why did this turn fail?", pause_item=False
        )
        self._retire(support)
        closed = self.db.get_gate(own_gate.id)
        self.assertEqual(closed.status, GateStatus.REJECTED)
        self.assertTrue(closed.details["voided"])
        self.assertIn("item retired", closed.details["void_reason"])

    def test_parent_owner_question_is_re_derived_when_support_retires(self) -> None:
        support = self._support()
        gate = self._owner_question_gate(support, "gate-owner-question")
        self.db.defer_gate(gate.id, actor="test")
        self._retire(support)
        rederived = self.db.get_gate(gate.id)
        self.assertEqual(rederived.status, GateStatus.PENDING)
        self.assertEqual(rederived.details["agent_handling"]["support_item_id"], "")
        self.assertEqual(rederived.details["agent_handling"]["waiting_reason"], "")
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id
            )
            if event.event_type == "gate.support_retired"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["action"], "re-derived")
        self.assertEqual(events[0].payload["support_item_id"], support.id)

    def test_unanswered_parent_gate_is_voided_when_support_retires(self) -> None:
        support = self._support()
        gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "technical support is still working",
            gate_id="gate-waiting",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": support.id}
            },
            pause_item=False,
        )
        self._retire(support)
        closed = self.db.get_gate(gate.id)
        self.assertEqual(closed.status, GateStatus.REJECTED)
        self.assertTrue(closed.details["voided"])
        self.assertIn(support.id, closed.details["void_reason"])

    def test_no_trigger_verdict_closes_the_parent_without_requeue(self) -> None:
        support = self._support()
        gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "technical support is still working",
            gate_id="gate-verdict",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": support.id}
            },
            pause_item=False,
        )
        self.db.reassess_item(
            self.parent.id,
            status=ItemStatus.AWAITING_APPROVAL,
            actor="test",
            reason="simulate a parked owner wait",
        )
        outcome = {
            "verdict": "retire",
            "code": "no_trigger",
            "note": "the card names no trigger",
            "detail": "no trigger propagated into the delegation",
            "trigger": {},
        }
        self.db.update_item(
            support.id,
            expected_version=support.version,
            spec={"repin": {"outcome": outcome}},
            actor="support",
        )
        self._retire(support)
        parent = self.db.get_item(self.parent.id)
        self.assertEqual(
            (parent.stage, parent.status), (Stage.RETIRED, ItemStatus.RETIRED)
        )
        self.assertEqual(parent.spec["repin"]["outcome"]["code"], "no_trigger")
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.REJECTED)
        events = self.db.list_recent_events(
            entity_type="item", entity_id=self.parent.id
        )
        not_required = [
            event for event in events if event.event_type == "item.repin_not_required"
        ]
        self.assertEqual(len(not_required), 1)
        self.assertEqual(
            not_required[0].payload["source_support_item_id"], support.id
        )
        self.assertEqual(
            [e for e in events if e.event_type == "item.gate_void_restored"], []
        )
        queued = [
            event
            for event in events
            if event.event_type == "item.transitioned"
            and str((event.payload or {}).get("to_status") or "") == "queued"
        ]
        self.assertEqual(queued, [])

    def _technical_gate(self, support, gate_id: str):
        gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "technical failure",
            gate_id=gate_id,
            details={
                "support_class": "technical",
                "question": "what next?",
                "agent_handling": {
                    "state": "waiting",
                    "support_item_id": support.id,
                },
            },
            pause_item=False,
        )
        return self.db.defer_gate(gate.id, actor="test")

    def test_technical_gate_re_delegates_once_then_retires_with_verdict(self) -> None:
        support = self._support()
        gate = self._technical_gate(support, "gate-technical-redelegate")
        self._retire(support)
        first = self.db.get_gate(gate.id)
        self.assertIs(first.status, GateStatus.DEFERRED)
        new_holder = gates.support_item_id(first)
        self.assertTrue(new_holder)
        self.assertNotEqual(new_holder, support.id)
        self.assertTrue(first.details.get("technical_redelegated_once"))
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id
            )
            if event.event_type == "gate.support_retired"
        ]
        self.assertEqual(events[-1].payload["action"], "re-delegated")
        self.assertEqual(events[-1].payload["new_support_item_id"], new_holder)
        self.db.transition_item(
            new_holder,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="test",
            reason="second holder retired",
        )
        second = self.db.get_gate(gate.id)
        self.assertIs(second.status, GateStatus.REJECTED)
        self.assertIn("technical_verdict", second.details)
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id
            )
            if event.event_type == "gate.support_retired"
        ]
        self.assertEqual(events[-1].payload["action"], "retired")

    def test_applied_resolver_case_clears_a_covered_technical_gate(self) -> None:
        for state, outcome in (
            ("applied", "applied"),
            ("verifying", "merged"),
            ("applied", "merged_pending_deploy"),
        ):
            with self.subTest(state=state, outcome=outcome):
                self.parent = self.db.create_item(
                    kind=ItemKind.MODEL,
                    title=f"Parent {state} {outcome}",
                    stage=Stage.FIT_ASSESSMENT,
                    status=ItemStatus.QUEUED,
                )
                support = self._support()
                gate = self._technical_gate(
                    support, f"gate-covered-{state}-{outcome}"
                )
                self.db.transition_item(
                    self.parent.id,
                    to_status=ItemStatus.BLOCKED,
                    actor="test",
                    reason="waiting on technical gate",
                )
                self.db.update_item(
                    support.id,
                    expected_version=support.version,
                    spec={
                        "resolver_case": {
                            "state": state,
                            "outcome": outcome,
                            "affected": [self.parent.id],
                        }
                    },
                    actor="test",
                )
                self._retire(support)
                current = self.db.get_gate(gate.id)
                self.assertEqual(current.status, GateStatus.REJECTED)
                self.assertTrue(current.details.get("voided"))
                self.assertIn(
                    "resolver changeset covering this gate",
                    current.details["void_reason"],
                )
                self.assertFalse(current.details.get("technical_redelegated_once"))
                requeued = self.db.transition_item(
                    self.parent.id,
                    to_status=ItemStatus.QUEUED,
                    actor="test",
                    reason="gate cleared",
                )
                self.assertEqual(requeued.status, ItemStatus.QUEUED)

    def test_applied_resolver_case_does_not_cover_an_unaffected_gate(self) -> None:
        support = self._support()
        gate = self._technical_gate(support, "gate-uncovered")
        self.db.update_item(
            support.id,
            expected_version=support.version,
            spec={
                "resolver_case": {
                    "state": "applied",
                    "outcome": "applied",
                    "affected": ["item-not-this-host"],
                }
            },
            actor="test",
        )
        self._retire(support)
        current = self.db.get_gate(gate.id)
        self.assertIs(current.status, GateStatus.DEFERRED)
        new_holder = gates.support_item_id(current)
        self.assertTrue(new_holder)
        self.assertNotEqual(new_holder, support.id)
        self.assertTrue(current.details.get("technical_redelegated_once"))

    def test_legacy_empty_holder_technical_wait_re_delegates_once(self) -> None:
        retired_support = self._support()
        self._retire(retired_support)
        gate = self.db.open_gate(
            self.parent.id,
            GateType.ASSET_ACQUISITION,
            "legacy retired holder",
            gate_id="gate-legacy-empty-holder",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": "waiting",
                    "support_item_id": "",
                    "waiting_reason": (
                        f"delegated support item {retired_support.id} retired; "
                        "owner question stands"
                    ),
                },
            },
            pause_item=False,
        )
        self.db.defer_gate(gate.id, actor="test")
        report = self.db.reconcile_gates_with_retired_support(actor="startup")
        actions = {row["gate_id"]: row["action"] for row in report}
        self.assertEqual(actions.get(gate.id), "re-delegated")
        first = self.db.get_gate(gate.id)
        self.assertIs(first.status, GateStatus.DEFERRED)
        self.assertNotEqual(gates.support_item_id(first), retired_support.id)
        self.assertTrue(gates.support_item_id(first))

    def test_startup_reconciliation_clears_a_preexisting_dangling_gate(self) -> None:
        retired_support = self._support()
        self._retire(retired_support)
        # Simulate a legacy row the retirement sweep never saw.
        asked = self._owner_question_gate(retired_support, "gate-legacy-owner")
        waiting = self.db.open_gate(
            self.parent.id,
            GateType.ASSET_ACQUISITION,
            "legacy delegated wait",
            gate_id="gate-legacy-waiting",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": retired_support.id}
            },
            pause_item=False,
        )
        report = self.db.reconcile_gates_with_retired_support(actor="startup")
        actions = {row["gate_id"]: row["action"] for row in report}
        self.assertEqual(actions.get(asked.id), "re-derived")
        self.assertEqual(actions.get(waiting.id), "voided")
        self.assertEqual(
            self.db.get_gate(asked.id).details["agent_handling"]["support_item_id"], ""
        )
        self.assertEqual(self.db.get_gate(waiting.id).status, GateStatus.REJECTED)
        # Idempotent: a second pass finds nothing left dangling.
        self.assertEqual(self.db.reconcile_gates_with_retired_support(actor="startup"), [])

    def test_reconciliation_leaves_a_live_support_gate_untouched(self) -> None:
        support = self._support()
        gate = self._owner_question_gate(support, "gate-live-holder")
        self.assertEqual(self.db.reconcile_gates_with_retired_support(actor="startup"), [])
        untouched = self.db.get_gate(gate.id)
        self.assertEqual(untouched.status, GateStatus.PENDING)
        self.assertEqual(untouched.details["agent_handling"]["support_item_id"], support.id)

    def test_sweep_voids_a_gate_on_a_live_item_whose_host_retired(self) -> None:
        retired_host = self._support()
        self._retire(retired_host)
        # The gate sits on the live parent, but its delegated host is retired.
        gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "waiting on a retired host",
            gate_id="gate-live-item-retired-host",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": retired_host.id}
            },
            pause_item=False,
        )
        report = self.db.reconcile_gates_with_retired_support(actor="startup")
        self.assertEqual(
            {row["gate_id"]: row["action"] for row in report}.get(gate.id), "voided"
        )
        closed = self.db.get_gate(gate.id)
        self.assertEqual(closed.status, GateStatus.REJECTED)
        self.assertTrue(closed.details["voided"])
        self.assertIn(retired_host.id, closed.details["void_reason"])

    def test_sweep_voids_a_gate_whose_own_host_item_is_retired(self) -> None:
        host = self._support()
        self._retire(host)
        # A legacy gate left on an already-retired host (the gate's item_id).
        gate = self.db.open_gate(
            host.id,
            GateType.FAILURE_TRIAGE,
            "host retired without answering",
            gate_id="gate-retired-host",
            pause_item=False,
        )
        report = self.db.reconcile_gates_with_retired_support(actor="startup")
        self.assertEqual(
            {row["gate_id"]: row["action"] for row in report}.get(gate.id), "voided"
        )
        closed = self.db.get_gate(gate.id)
        self.assertEqual(closed.status, GateStatus.REJECTED)
        self.assertTrue(closed.details["voided"])
        self.assertIn(f"host item {host.id} retired", closed.details["void_reason"])
        self.assertEqual(self.db.reconcile_gates_with_retired_support(actor="startup"), [])

    def test_sweep_leaves_a_gate_on_a_live_host_untouched(self) -> None:
        gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "live host question",
            gate_id="gate-live-host",
            pause_item=False,
        )
        self.assertEqual(self.db.reconcile_gates_with_retired_support(actor="startup"), [])
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_retiring_a_production_item_does_not_touch_a_support_bound_gate(self) -> None:
        support = self._support()
        gate = self._owner_question_gate(support, "gate-unrelated-holder")
        other = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Other Arm",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.transition_item(
            other.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="operator",
            reason="scope dropped",
        )
        untouched = self.db.get_gate(gate.id)
        self.assertEqual(untouched.status, GateStatus.PENDING)
        self.assertEqual(untouched.details["agent_handling"]["support_item_id"], support.id)

    def test_reconcile_void_restores_the_parent_item_to_queued(self) -> None:
        support = self._support()
        gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            "technical support is still working",
            gate_id="gate-stranding-wait",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": support.id}
            },
            pause_item=False,
        )
        self.db.reassess_item(
            self.parent.id,
            status=ItemStatus.AWAITING_APPROVAL,
            actor="test",
            reason="simulate a parked owner wait",
        )
        self._retire(support)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.REJECTED)
        restored = self.db.get_item(self.parent.id)
        self.assertEqual((restored.stage, restored.status), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED))


class GateVoidRestoresItemStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self, *, track: Track = Track.PRODUCTION):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Restore Me",
            track=track,
            stage=Stage.FIT_ASSESSMENT if track is Track.PRODUCTION else Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )

    def _open(self, item, gate_type: GateType, gate_id: str, *, pause: bool = False):
        return self.db.open_gate(
            item.id, gate_type, "decide this", gate_id=gate_id, pause_item=pause
        )

    def test_voiding_the_last_gate_returns_a_production_item_to_queued(self) -> None:
        item = self._item()
        gate = self._open(item, GateType.SHIP_OR_RETIRE, "gate-last-production", pause=True)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        self.db.void_gate(gate.id, reason="support item retired", actor="reconciler")
        restored = self.db.get_item(item.id)
        self.assertEqual((restored.stage, restored.status), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED))
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.gate_void_restored"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["gate_id"], gate.id)
        self.assertEqual(events[0].payload["to_status"], "queued")
        self.assertIn("voided", events[0].payload["reason"])

    def test_voiding_the_last_gate_blocks_a_support_item_with_a_reason(self) -> None:
        item = self._item(track=Track.SUPPORT)
        gate = self._open(item, GateType.SHIP_OR_RETIRE, "gate-last-support", pause=True)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        self.db.void_gate(gate.id, reason="support item retired", actor="reconciler")
        restored = self.db.get_item(item.id)
        self.assertEqual((restored.stage, restored.status), (Stage.AUTHORING, ItemStatus.BLOCKED))
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.gate_void_restored"
        ]
        self.assertEqual(events[0].payload["to_status"], "blocked")

    def test_voiding_one_of_two_gates_keeps_the_item_awaiting(self) -> None:
        item = self._item()
        first = self._open(item, GateType.SHIP_OR_RETIRE, "gate-one", pause=True)
        second = self._open(item, GateType.LICENSE_UNLOCK, "gate-two")
        self.db.void_gate(first.id, reason="superseded", actor="reconciler")
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        self.db.void_gate(second.id, reason="scope dropped", actor="reconciler")
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_no_item_stays_in_awaiting_approval_without_an_open_gate(self) -> None:
        production = self._item()
        gate = self._open(production, GateType.SHIP_OR_RETIRE, "gate-guard-production", pause=True)
        self.db.void_gate(gate.id, reason="support item retired", actor="reconciler")

        support = self._item(track=Track.SUPPORT)
        support_gate = self._open(support, GateType.SHIP_OR_RETIRE, "gate-guard-support", pause=True)
        self.db.void_gate(support_gate.id, reason="support item retired", actor="reconciler")

        awaiting = self._item()
        first = self._open(awaiting, GateType.SHIP_OR_RETIRE, "gate-guard-one", pause=True)
        self._open(awaiting, GateType.LICENSE_UNLOCK, "gate-guard-two")
        self.db.void_gate(first.id, reason="superseded", actor="reconciler")

        for item in self.db.list_items(status=ItemStatus.AWAITING_APPROVAL):
            open_gates = [
                gate
                for gate in self.db.list_gates(item_id=item.id)
                if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
            ]
            self.assertTrue(open_gates, f"{item.id} waits with no open gate")


class StrandedAwaitingRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _strand(self, track: Track = Track.PRODUCTION):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Stranded Arm",
            track=track,
            stage=Stage.FIT_ASSESSMENT if track is Track.PRODUCTION else Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )
        # A pre-deploy void closed the last gate without restoring the item.
        self.db.reassess_item(
            item.id,
            status=ItemStatus.AWAITING_APPROVAL,
            actor="test",
            reason="simulate a pre-deploy stranded row",
        )
        return item

    def test_startup_requeues_a_stranded_production_item(self) -> None:
        item = self._strand()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        report = self.db.repair_awaiting_without_owner_gate(actor="startup")
        self.assertEqual([row["item_id"] for row in report], [item.id])
        restored = self.db.get_item(item.id)
        self.assertEqual((restored.stage, restored.status), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED))
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.awaiting_approval_repaired"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["gate_ids"], [])
        self.assertIn("no pending owner gate", events[0].payload["reason"])
        # Idempotent: nothing is stranded on a second startup pass.
        self.assertEqual(self.db.repair_awaiting_without_owner_gate(actor="startup"), [])

    def test_startup_requeues_a_stranded_support_item(self) -> None:
        item = self._strand(Track.SUPPORT)
        repaired = self.db.repair_awaiting_without_owner_gate(actor="startup")
        self.assertEqual([row["item_id"] for row in repaired], [item.id])
        restored = self.db.get_item(item.id)
        self.assertEqual((restored.stage, restored.status), (Stage.AUTHORING, ItemStatus.QUEUED))

    def test_startup_leaves_an_item_with_an_open_gate_untouched(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Waiting Arm",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "approve ship", pause_item=True
        )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        self.assertEqual(self.db.repair_awaiting_without_owner_gate(actor="startup"), [])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)

class RequirementDecisionTests(unittest.TestCase):
    """The requirement kinds choose the decision; a cost label never does."""

    def test_download_only_is_asset_acquisition(self) -> None:
        decision = gates.requirement_decision(
            [{"kind": "download", "summary": "hf download Org/Model@abc123"}]
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.gate_type, GateType.ASSET_ACQUISITION)
        self.assertEqual(decision.decision_kind, "download")
        self.assertEqual(decision.boundary, "")

    def test_build_only_is_asset_acquisition(self) -> None:
        decision = gates.requirement_decision(
            [{"kind": "build", "summary": "build and push ghcr.io/org/image:tag"}]
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.gate_type, GateType.ASSET_ACQUISITION)
        self.assertEqual(decision.decision_kind, "build")
        self.assertEqual(decision.boundary, "")

    def test_retry_only_is_failure_triage(self) -> None:
        decision = gates.requirement_decision(
            [{"kind": "retry", "summary": "retry the failed boot on node-35"}]
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.gate_type, GateType.FAILURE_TRIAGE)
        self.assertEqual(decision.decision_kind, "retry")
        self.assertEqual(decision.boundary, "")

    def test_unpriced_money_requirement_is_owner_spend(self) -> None:
        decision = gates.requirement_decision(
            [{"kind": "spend", "summary": "rent a second GB10 for 3 h"}]
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.decision_kind, "spend")
        self.assertEqual(decision.boundary, "spend")

    def test_auto_approvable_kinds_never_widen_to_spend(self) -> None:
        """A set of concrete asset/failure kinds keeps its own decision class."""
        decision = gates.requirement_decision(
            [
                {"kind": "download", "summary": "hf download Org/Model@abc123"},
                {"kind": "build", "summary": "build and push ghcr.io/org/image:tag"},
                {"kind": "retry", "summary": "retry the failed boot on node-35"},
                {"kind": "host", "summary": "run on a GB10 with 80 GiB free"},
            ],
            requested_kind="spend",
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.gate_type, GateType.ASSET_ACQUISITION)
        self.assertEqual(decision.decision_kind, "build")
        self.assertEqual(decision.boundary, "")

    def test_requested_spend_without_requirements_stays_spend(self) -> None:
        decision = gates.requirement_decision([], requested_kind="spend")
        self.assertIsNotNone(decision)
        self.assertEqual(decision.decision_kind, "spend")
        self.assertEqual(decision.boundary, "spend")

    def test_a_constraint_alone_decides_nothing(self) -> None:
        self.assertIsNone(
            gates.requirement_decision(
                [{"kind": "host", "summary": "run on a GB10 with 80 GiB free"}]
            )
        )


class RepinPolicyPrecheckTests(unittest.TestCase):
    """A re-pin the policy refuses never opens a delegated agent turn."""

    FAILURE = (
        "fit_assessment failed for re-pin arm: recipes/x.yaml does not carry the "
        "card's pin [repin-pin-not-applied] (triage escalation: bounds)"
    )

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _repin(self, spec: dict | None = None):
        return self.db.create_item(
            kind=ItemKind.REPIN,
            title="re-pin arm",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec=spec or {},
        )

    def test_no_trigger_repin_gate_rejects_without_delegating(self) -> None:
        item = self._repin()
        gate = gates.open_technical_gate(
            self.db, item, GateType.FAILURE_TRIAGE, self.FAILURE, actor="test"
        )
        self.assertIs(gate.status, GateStatus.REJECTED)
        self.assertEqual(self.db.list_items(track=Track.SUPPORT), [])
        retired = self.db.get_item(item.id)
        self.assertEqual((retired.stage, retired.status), (Stage.RETIRED, ItemStatus.RETIRED))
        self.assertEqual(retired.spec["repin"]["outcome"]["code"], "no_trigger")
        events = [
            event.event_type
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
        ]
        self.assertIn("item.repin_not_required", events)

    def test_an_authorized_repin_gate_still_delegates(self) -> None:
        item = self._repin(
            {
                "repin": {
                    "trigger": {
                        "kind": "security",
                        "ref": ["CVE-2026-0001"],
                        "reason": "the pin patches the advisory",
                    }
                }
            }
        )
        gate = gates.open_technical_gate(
            self.db, item, GateType.FAILURE_TRIAGE, self.FAILURE, actor="test"
        )
        self.assertIsNot(gate.status, GateStatus.REJECTED)
        delegated = self.db.list_items(track=Track.SUPPORT)
        self.assertEqual(len(delegated), 1)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.BLOCKED)

    def test_a_boot_failure_on_a_repin_card_is_not_the_policy_signature(self) -> None:
        item = self._repin()
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "fit_assessment failed for re-pin arm: boot exited 3 (triage escalation: bounds)",
            actor="test",
        )
        self.assertIsNot(gate.status, GateStatus.REJECTED)
        self.assertEqual(len(self.db.list_items(track=Track.SUPPORT)), 1)


class TechnicalSelfRepairTests(unittest.TestCase):
    """One self-repair path: support self-repairs, production delegates, both park."""

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(
        self,
        *,
        track: Track = Track.PRODUCTION,
        stage: Stage = Stage.FIT_ASSESSMENT,
        status: ItemStatus = ItemStatus.RUNNING,
        title: str = "Self Repair Arm",
    ):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=track,
            stage=stage,
            status=status,
        )

    def test_support_failure_self_repairs_and_is_never_pending(self) -> None:
        item = self._item(track=Track.SUPPORT, stage=Stage.VERIFYING)
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "Verifying failed: truncated finish payload",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.APPROVED)
        self.assertEqual(gate.details.get("outcome"), "self_repair")
        refreshed = self.db.get_item(item.id)
        self.assertIs(refreshed.status, ItemStatus.QUEUED)
        self.assertIn(
            "fresh workspace",
            refreshed.spec["support"]["operator_instruction"],
        )
        self.assertEqual(refreshed.spec["support"]["failure_class"], "truncated_finish_payload")

    def test_production_failure_defers_and_creates_exactly_one_child(self) -> None:
        item = self._item()
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "Fit failed: benchmark instrument mismatch",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.DEFERRED)
        children = [
            child
            for child in self.db.list_items(track=Track.SUPPORT)
            if (child.spec.get("delegation") or {}).get("source_gate_id") == gate.id
        ]
        self.assertEqual(len(children), 1)
        self.assertIn("rebind", children[0].spec["delegation"]["instruction"])
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.BLOCKED)

        gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        again = [
            child
            for child in self.db.list_items(track=Track.SUPPORT)
            if (child.spec.get("delegation") or {}).get("source_gate_id") == gate.id
        ]
        self.assertEqual(len(again), 1)

    def test_selfresolve_pass_is_idempotent(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: stale PR head",
            details={
                "origin": "runtime",
                "decision_kind": "strategy",
                "question": "what next?",
            },
            pause_item=False,
        )
        first = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(first["reclassified"], 1)
        self.assertEqual(first["delegated"], 1)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)
        support_before = len(self.db.list_items(track=Track.SUPPORT))
        events_before = len(self.db.list_events(limit=10000))
        second = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(second["reclassified"], 0)
        self.assertEqual(len(self.db.list_items(track=Track.SUPPORT)), support_before)
        self.assertEqual(len(self.db.list_events(limit=10000)), events_before)

    def test_reopened_gate_clears_resolution_fields(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: truncated finish payload",
            details={
                "origin": "runtime",
                "decision_kind": "strategy",
                "question": "what next?",
                "agent_handling": {"state": "waiting", "tier": 2},
            },
            pause_item=False,
        )
        stamped = self.db.resolve_gate(
            gate.id, GateStatus.DEFERRED, actor="test", note="delegated"
        )
        self.assertTrue(stamped.resolved_at)
        reopened = self.db.escalate_gate(
            gate.id, kind="operator_request", question="is the fix in?", actor="test"
        )
        self.assertIs(reopened.status, GateStatus.PENDING)
        self.assertEqual(reopened.resolved_at, "")
        self.assertEqual(reopened.resolved_by, "")
        self.assertEqual(reopened.decision_note, "")

    def test_plain_resolve_still_stamps_resolution(self) -> None:
        item = self._item()
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: stale PR head",
            details={"origin": "runtime", "decision_kind": "strategy", "question": "what next?"},
            pause_item=False,
        )
        resolved = self.db.resolve_gate(
            gate.id, GateStatus.APPROVED, actor="operator", note="go ahead"
        )
        self.assertTrue(resolved.resolved_at)
        self.assertEqual(resolved.resolved_by, "operator")
        self.assertEqual(resolved.decision_note, "go ahead")

    def test_stale_resolved_at_pending_gate_is_not_skipped(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: truncated finish payload",
            details={
                "origin": "runtime",
                "decision_kind": "strategy",
                "question": "what next?",
                "agent_handling": {"state": "escalated", "tier": 3},
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.DEFERRED, actor="operator", note="delegated")
        # The pre-fix reopen left the stamp on a gate it put back to pending.
        self.db._conn().execute(
            "UPDATE gates SET status = 'pending' WHERE id = ?", (gate.id,)
        )
        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["skipped"], 0)
        self.assertEqual(report["delegated"], 1)
        self.assertIsNot(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_unknown_class_gate_escalates_to_resolver(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: the flux capacitor overheated",
            details={"origin": "runtime", "decision_kind": "strategy", "question": "what next?"},
            pause_item=False,
        )
        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["escalated"], 1)
        refreshed = self.db.get_gate(gate.id)
        self.assertIs(refreshed.status, GateStatus.DEFERRED)
        case_item = self.db.get_item(gates.support_item_id(refreshed))
        self.assertIsNotNone(case_item)
        self.assertIs(case_item.track, Track.SUPPORT)
        case = case_item.spec["resolver_case"]
        self.assertEqual(case["affected"], [item.id])
        self.assertEqual(case["family"], "technical:unknown")
        self.assertIsNot(self.db.get_item(item.id).status, ItemStatus.RETIRED)
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "resolver.escalated"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["case_item_id"], case_item.id)

    def test_fresh_delegated_gate_stays_skipped(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        child = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Live child",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.RUNNING,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: truncated finish payload",
            details={
                "origin": "runtime",
                "decision_kind": "strategy",
                "question": "what next?",
                "agent_handling": {
                    "state": "waiting",
                    "tier": 2,
                    "support_item_id": child.id,
                },
            },
            pause_item=False,
        )
        report = gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["escalated"], 0)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_owner_boundary_beats_a_technical_stamp(self) -> None:
        gate = self.db.open_gate(
            self.item_id(),
            GateType.FAILURE_TRIAGE,
            "spend decision",
            details={
                "support_class": "technical",
                "boundary": "spend",
                "requires_owner_authority": True,
                "question": "approve $40?",
            },
            pause_item=False,
        )
        self.assertEqual(gates.classify_gate(gate), "owner")

    def test_repeated_self_repair_is_not_bounded_by_attempt_count(self) -> None:
        item = self._item(track=Track.SUPPORT, stage=Stage.VERIFYING)
        statuses = []
        for _ in range(4):
            gate = gates.open_technical_gate(
                self.db,
                item,
                GateType.FAILURE_TRIAGE,
                "Verifying failed: truncated finish payload",
                actor="test",
            )
            statuses.append(gate.status)
            item = self.db.get_item(item.id) or item
        self.assertEqual(statuses, [GateStatus.APPROVED] * 4)
        refreshed = self.db.get_item(item.id)
        self.assertIs(refreshed.status, ItemStatus.QUEUED)
        self.assertEqual(refreshed.spec["support"]["self_repairs"], 4)

    def test_self_repair_leaves_a_delegated_live_support_turn_running(self) -> None:
        item = self._item()
        child = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated resolver case",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.RUNNING,
            spec={"resolver_case": {"state": "new", "iterations": []}},
        )
        run = self.db.create_stage_run(
            run_id=f"{child.id}-i1",
            item_id=child.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "performance_assessment failed [class: triage_turn_timeout]",
            details={
                "support_class": "technical",
                "origin": "triage_error",
                "agent_handling": {
                    "state": "waiting",
                    "support_item_id": child.id,
                },
            },
            actor="test",
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )
        _refreshed, changed = gates.self_repair_item(
            self.db, item, "triage_turn_timeout", actor="watch"
        )
        self.assertFalse(changed)
        refreshed = self.db.get_item(child.id)
        self.assertIs(refreshed.status, ItemStatus.RUNNING)
        self.assertEqual(refreshed.version, child.version)
        self.assertEqual(self.db.get_stage_run(run.id).finished_at, "")
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)
        parent = self.db.get_item(item.id)
        self.assertEqual(parent.version, item.version)
        self.assertNotIn("self_repairs", (parent.spec or {}).get("support", {}))

    def test_declared_budget_exhaustion_retires_with_verdict_not_owner_card(self) -> None:
        item = self._item(track=Track.SUPPORT, stage=Stage.VERIFYING)
        spec = dict(item.spec)
        spec["budget"] = {"allowed_usd": 1.0, "allowed_h": 24.0}
        self.db.update_item(item.id, expected_version=item.version, spec=spec, actor="test")
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.VERIFYING,
            attempt=1,
            runner_kind="omp",
        )
        self.db.finish_stage_run(run.id, status="failed", cost_usd=2.0, actor="test")
        gate = gates.open_technical_gate(
            self.db,
            item,
            GateType.FAILURE_TRIAGE,
            "Verifying failed: truncated finish payload",
            actor="test",
        )
        self.assertIs(gate.status, GateStatus.REJECTED)
        self.assertEqual(
            gate.details.get("outcome"),
            "technical_budget_exhausted:truncated_finish_payload",
        )
        refreshed = self.db.get_item(item.id)
        self.assertIs(refreshed.status, ItemStatus.RETIRED)
        self.assertIs(refreshed.stage, Stage.RETIRED)
        verdict = "technical_budget_exhausted:truncated_finish_payload"
        self.assertEqual(refreshed.spec["support"]["verdict"], verdict)
        self.assertFalse(
            [
                row
                for row in self.db.list_recent_events(
                    entity_type="item", entity_id=item.id
                )
                if row.event_type == "item.budget_exhausted"
            ]
            == []
        )
        events = [
            row
            for row in self.db.list_events(entity_type="item", entity_id=item.id)
            if row.event_type == "item.budget_exhausted"
        ]
        self.assertEqual(events[0].payload["code"], verdict)
        self.assertEqual(events[0].payload["verdict"], verdict)
        self.assertFalse(
            [
                row
                for row in self.db.list_gates(item_id=item.id)
                if gates.classify_gate(row) == "owner"
            ]
        )

    def test_operator_park_is_explicit_and_stays_parked(self) -> None:
        item = self._item(track=Track.SUPPORT, stage=Stage.VERIFYING)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "technical escalation",
            details={
                "support_class": "technical",
                "question": "what next?",
                "agent_handling": {"state": "escalated", "tier": 3},
            },
            pause_item=False,
        )
        _resolved, parked, _ = gates.technical_action(
            self.db, gate.id, "park", reason="operator hold", actor="operator"
        )
        self.assertIs(parked.status, ItemStatus.PARKED)
        gates.selfresolve_technical_gates(self.db, dry_run=False, actor="test")
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.PARKED)

    def test_legacy_unknown_class_park_returns_to_queue(self) -> None:
        item = self._item(
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.PARKED,
        )
        spec = dict(item.spec)
        spec["support"] = {
            "park_reason": gates.LEGACY_UNKNOWN_CLASS_PARK_REASON,
            "self_repairs": 1,
        }
        self.db.update_item(item.id, expected_version=item.version, spec=spec, actor="test")
        repaired = self.db.repair_legacy_parked_items(actor="test")
        self.assertEqual([row["item_id"] for row in repaired], [item.id])
        refreshed = self.db.get_item(item.id)
        self.assertIs(refreshed.status, ItemStatus.QUEUED)
        self.assertIs(refreshed.stage, Stage.PRE_PRODUCTION)
        self.assertNotIn("park_reason", refreshed.spec["support"])
        self.assertEqual(self.db.repair_legacy_parked_items(actor="test"), [])

    def test_legacy_park_repair_leaves_operator_hold_and_gated_rows_parked(self) -> None:
        held = self._item(status=ItemStatus.PARKED)
        spec = dict(held.spec)
        spec["support"] = {"park_reason": "operator hold"}
        self.db.update_item(held.id, expected_version=held.version, spec=spec, actor="test")
        gated = self._item(status=ItemStatus.PARKED)
        spec = dict(gated.spec)
        spec["support"] = {"park_reason": gates.LEGACY_UNKNOWN_CLASS_PARK_REASON}
        self.db.update_item(gated.id, expected_version=gated.version, spec=spec, actor="test")
        self.db.open_gate(
            gated.id,
            GateType.FAILURE_TRIAGE,
            "still waiting",
            details={"support_class": "technical", "question": "what next?"},
            actor="test",
            pause_item=False,
        )
        repaired = self.db.repair_legacy_parked_items(actor="test")
        self.assertEqual(repaired, [])
        self.assertIs(self.db.get_item(held.id).status, ItemStatus.PARKED)
        self.assertIs(self.db.get_item(gated.id).status, ItemStatus.PARKED)

    def test_technical_action_still_works_for_legacy_pending_rows(self) -> None:
        item = self._item(status=ItemStatus.AWAITING_APPROVAL)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "legacy tier-3 escalation",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "escalated", "tier": 3},
                "question": "why?",
            },
            pause_item=False,
        )
        resolved, refreshed, idempotent = gates.technical_action(
            self.db, gate.id, "retry", instruction="try again", actor="test"
        )
        self.assertFalse(idempotent)
        self.assertIs(resolved.status, GateStatus.APPROVED)
        self.assertIs(refreshed.status, ItemStatus.QUEUED)

    def item_id(self) -> str:
        return self._item().id


if __name__ == "__main__":
    unittest.main()
