"""Technical-gate delegation: tiers, retry_source, gate outcomes and escalation."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest
from unittest import mock

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.support import run_support_stage
from tests.test_support_pipeline import _cfg, _make_scripted_omp


class TierLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.cfg = _cfg(self.tmp)
        (self.cfg.app.paths.repo_dir).mkdir(parents=True, exist_ok=True)
        self.runs = 0

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _source_and_gate(self, *, origin: str = "support_agent", attempts=None):
        source = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Qwen Demo Arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        details = {
            "origin": origin,
            "decision_kind": "strategy",
            "question": "what should happen next?",
        }
        if attempts is not None:
            details["attempts"] = attempts
        gate = gates.open_technical_gate(
            self.db,
            source,
            GateType.FAILURE_TRIAGE,
            "performance failure",
            details=details,
            actor="test",
        )
        return source, gate

    def _delegated(self, gate_id: str):
        for item in self.db.list_items(track=Track.SUPPORT):
            spec = item.spec if isinstance(item.spec, dict) else {}
            delegation = spec.get("delegation")
            if isinstance(delegation, dict) and delegation.get("source_gate_id") == gate_id:
                return item
        self.fail(f"no delegated item for gate {gate_id}")

    def _at(self, item, stage: Stage, *, tier: int = 2):
        spec = {
            **item.spec,
            "delegation": {**item.spec["delegation"], "tier": tier},
            "support": {
                **(item.spec.get("support") or {}),
                "workspace_path": str(self.cfg.app.paths.repo_dir),
            },
        }
        queued = self.db.transition_item(
            item.id,
            to_stage=stage,
            to_status=ItemStatus.QUEUED,
            expected_stage=item.stage,
            expected_status=ItemStatus.QUEUED,
            updates={"spec": spec},
        )
        return self.db.transition_item(
            queued.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def _run(self, item, payload: dict):
        self.runs += 1
        omp = OmpRunner(
            omp_bin=str(_make_scripted_omp(self.tmp / f"omp-{self.runs}", payload))
        )
        return run_support_stage(
            self.db,
            self.cfg,
            omp,
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )

    def test_technical_gate_is_deferred_with_a_tiered_support_item(self) -> None:
        source, gate = self._source_and_gate()
        self.assertEqual(gate.status, GateStatus.DEFERRED)
        self.assertEqual(gates.classify_gate(gate), "technical")
        delegated = self._delegated(gate.id)
        self.assertEqual((delegated.track, delegated.stage), (Track.SUPPORT, Stage.BACKLOG))
        # Prior support-agent attempts are history, not a current tier-3 conclusion.
        self.assertEqual(delegated.spec["delegation"]["tier"], 1)
        handling = gate.details["agent_handling"]
        self.assertEqual(handling["state"], "waiting")
        self.assertEqual(handling["support_item_id"], delegated.id)

        self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="test",
            next_item_status=ItemStatus.QUEUED,
        )
        second = gates.open_technical_gate(
            self.db,
            self.db.get_item(source.id),
            GateType.FAILURE_TRIAGE,
            "failure again",
            actor="test",
        )
        self.assertEqual(
            self.db.get_gate(second.id).details["agent_handling"]["tier"], 2
        )
        self.db.resolve_gate(
            second.id,
            GateStatus.APPROVED,
            actor="test",
            next_item_status=ItemStatus.QUEUED,
        )
        third = gates.open_technical_gate(
            self.db,
            self.db.get_item(source.id),
            GateType.FAILURE_TRIAGE,
            "failure a third time",
            actor="test",
        )
        self.assertEqual(
            self.db.get_gate(third.id).details["agent_handling"]["tier"], 2
        )

    def test_gate_tier_annotation_mirrors_to_the_delegated_item(self) -> None:
        _, gate = self._source_and_gate()
        delegated = self._delegated(gate.id)
        self.db.annotate_gate(gate.id, "agent_handling", {"tier": 2}, actor="test")
        self.assertEqual(self.db.get_item(delegated.id).spec["delegation"]["tier"], 2)

    def test_retry_source_resolves_the_source_gate(self) -> None:
        source, gate = self._source_and_gate(origin="runtime")
        delegated = self._delegated(gate.id)
        delegated = self.db.transition_item(
            delegated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = self._run(
            delegated,
            {
                "action": "retry_source",
                "plan": "the failure was a transient port bind; re-run the stage",
                "acceptance": ["the source stage runs again"],
                "reason": "transient",
            },
        )
        self.assertTrue(res.ok, res.error)
        resolved = self.db.get_gate(gate.id)
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        self.assertEqual(resolved.details["agent_outcome"], "retry")
        self.assertEqual(self.db.get_item(source.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.get_item(delegated.id).stage, Stage.RETIRED)

    def test_dispatch_moves_to_tier_two_and_keeps_the_gate_deferred(self) -> None:
        _, gate = self._source_and_gate()
        delegated = self._delegated(gate.id)
        delegated = self.db.transition_item(
            delegated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = self._run(
            delegated,
            {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "read the engine log and cite the failing symbol",
                "acceptance": ["a cited finding names the symbol"],
                "reason": "the failure needs evidence",
            },
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(delegated.id)
        self.assertEqual((updated.stage, updated.status), (Stage.RESEARCHING, ItemStatus.QUEUED))
        self.assertEqual(updated.spec["delegation"]["tier"], 2)
        gate_now = self.db.get_gate(gate.id)
        self.assertEqual(gate_now.status, GateStatus.DEFERRED)
        self.assertEqual(gate_now.details["agent_updates"][-1]["stage"], "researching")
        self.assertEqual(gate_now.details["agent_handling"]["tier"], 2)
        self.assertLessEqual(len(gate_now.details["agent_updates"]), 5)

    def test_research_spend_escalates_the_source_gate_to_the_owner(self) -> None:
        _, gate = self._source_and_gate()
        item = self._at(self._delegated(gate.id), Stage.RESEARCHING, tier=2)
        res = self._run(
            item,
            {
                "findings": "the fix needs a paid vendor build",
                "sources": ["https://example.com/vendor"],
                "conclusion": "a spend approval is required",
                "reason": "spend boundary",
                "escalation": {
                    "kind": "spend",
                    "question": "approve the $40 vendor build?",
                    "options": ["approve", "decline"],
                },
            },
        )
        self.assertTrue(res.ok, res.error)
        escalated = self.db.get_gate(gate.id)
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(gates.classify_gate(escalated), "owner")
        self.assertEqual(escalated.details["boundary"], "spend")
        self.assertEqual(escalated.details["agent_handling"]["tier"], 3)
        self.assertEqual(escalated.details["agent_handling"]["state"], "escalated")
        self.assertIn("$40", escalated.details["question"])
        pending_owner = [
            g.id
            for g in self.db.list_gates(status=GateStatus.PENDING)
            if gates.classify_gate(g) == "owner"
        ]
        self.assertIn(gate.id, pending_owner)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)
        self.assertEqual(self.db.get_item(item.id).spec["delegation"]["tier"], 3)

    def test_verifying_gate_outcome_resolves_the_source_gate(self) -> None:
        source, gate = self._source_and_gate()
        item = self._at(self._delegated(gate.id), Stage.VERIFYING, tier=2)
        res = self._run(
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "log", "result": "pass", "evidence": "symbol present"}],
                "reason": "the failure is gone",
                "gate_outcome": {
                    "decision": "approve",
                    "rationale": "the evidence shows a clean run",
                },
            },
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.DONE)
        self.assertEqual(self.db.get_item(source.id).status, ItemStatus.QUEUED)

    def test_verifying_missing_outcome_escalates_as_technical(self) -> None:
        _, gate = self._source_and_gate()
        item = self._at(self._delegated(gate.id), Stage.VERIFYING, tier=2)
        res = self._run(
            item,
            {
                "verdict": "pass",
                "checks": [{"name": "log", "result": "pass", "evidence": "symbol present"}],
                "reason": "the failure is gone",
            },
        )
        self.assertTrue(res.ok, res.error)
        escalated = self.db.get_gate(gate.id)
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(gates.classify_gate(escalated), "technical")
        self.assertEqual(escalated.details["agent_handling"]["tier"], 3)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)

    def test_bounds_exhaustion_escalates_instead_of_looping(self) -> None:
        _, gate = self._source_and_gate()
        item = self._at(self._delegated(gate.id), Stage.RESEARCHING, tier=2)
        for idx in range(6):
            self.db.create_stage_run(
                item_id=item.id,
                stage=Stage.RESEARCHING,
                attempt=idx + 1,
                runner_kind=RunnerKind.OMP,
                status="succeeded",
            )
        omp = mock.Mock()
        res = run_support_stage(
            self.db,
            self.cfg,
            omp,
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        omp.run_stage.assert_not_called()
        self.assertTrue(res.ok)
        escalated = self.db.get_gate(gate.id)
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(escalated.details["agent_handling"]["tier"], 3)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)

    def test_tier_three_backlog_must_escalate(self) -> None:
        _, gate = self._source_and_gate()
        delegated = self._delegated(gate.id)
        spec = {
            **delegated.spec,
            "delegation": {**delegated.spec["delegation"], "tier": 3},
        }
        self.db.update_item(
            delegated.id, expected_version=delegated.version, spec=spec, actor="test"
        )
        delegated = self.db.get_item(delegated.id)
        delegated = self.db.transition_item(
            delegated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = self._run(
            delegated,
            {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "keep trying",
                "acceptance": ["something"],
                "reason": "avoid escalating",
            },
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "support_stage_error")
        self.assertIn("tier-3", res.error)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)


if __name__ == "__main__":
    unittest.main()
