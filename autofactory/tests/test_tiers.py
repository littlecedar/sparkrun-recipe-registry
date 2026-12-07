"""Technical-gate delegation: tiers, retry_source, gate outcomes and escalation."""

from __future__ import annotations

import json
from pathlib import Path
import shlex
import tempfile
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
from tests.test_workspace import _init_bare_and_source, _write_fake_sparkrun


def _make_sequence_omp(root: Path, responses: list[dict]) -> Path:
    """A fake omp that answers with one payload per invocation and records prompts."""
    root.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for idx, payload in enumerate(responses, start=1):
        event = {
            "type": "result",
            "text": json.dumps(payload),
            "usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.01},
        }
        (root / f"resp-{idx}.json").write_text(json.dumps(event) + "\n", encoding="utf-8")
        lines.append(f'{idx}) cat {shlex.quote(str(root / f"resp-{idx}.json"))} ;;')
    last = root / "resp-last.json"
    if not last.exists():
        (root / "resp-last.json").write_text(
            (root / f"resp-{len(responses)}.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    script = root / "omp-seq"
    script.write_text(
        "#!/bin/sh\n"
        f'count={shlex.quote(str(root / "count"))}\n'
        'n=$(cat "$count" 2>/dev/null || echo 0)\n'
        "n=$((n+1))\n"
        'printf "%s" "$n" > "$count"\n'
        f'printf \'%s\' "$2" > {shlex.quote(str(root))}/prompt-$n.txt\n'
        'case "$n" in\n' + "\n".join(lines) + "\n"
        f'*) cat {shlex.quote(str(last))} ;;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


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
        # The guard still fires, three times in a row; the exact failure reaches
        # the tier-3 technical card instead of being retried forever.
        self.assertTrue(res.ok, res.error)
        escalated = self.db.get_gate(gate.id)
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(escalated.details["agent_handling"]["tier"], 3)
        self.assertEqual(escalated.details["decision_kind"], "capability")
        self.assertIn("a tier-3 delegated gate must escalate", escalated.details["error"])
        self.assertEqual(res.error_class, "support_stage_error")
        self.assertEqual(self.db.get_item(delegated.id).stage, Stage.RETIRED)


    def test_routine_pin_update_completes_at_tier_two_without_an_owner_card(self) -> None:
        """End-to-end: pin work is tier-2 infrastructure, never an owner question."""
        _, src = _init_bare_and_source(self.tmp)
        cfg = _cfg(
            self.tmp,
            sparkrun_bin=str(_write_fake_sparkrun(self.tmp / "sparkrun", {"issues": []})),
        )
        cfg.app.paths.repo_dir = src
        source = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Pin CVE C vLLM images",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path="recipes/explore/example.yaml",
        )
        gate = gates.open_technical_gate(
            self.db,
            source,
            GateType.FAILURE_TRIAGE,
            "container image pin drift",
            details={
                "origin": "support_agent",
                "error": "vLLM image tag moved under the recipe",
                "question": "move the vLLM container pin and boot-proof the lane",
            },
            actor="test",
        )
        delegated = self._delegated(gate.id)
        delegated = self.db.transition_item(
            delegated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        backlog = run_support_stage(
            self.db,
            cfg,
            OmpRunner(
                omp_bin=str(
                    _make_scripted_omp(
                        self.tmp / "omp-backlog",
                        {
                            "action": "dispatch",
                            "next_stage": "authoring",
                            "plan": "Update the vLLM image pin in the recipe and validate it.",
                            "acceptance": ["sparkrun recipe validate passes"],
                            "reason": "routine pin update",
                        },
                    )
                )
            ),
            delegated,
            repo_dir=src,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(backlog.ok, backlog.error)
        delegated = self.db.get_item(delegated.id)
        self.assertEqual((delegated.stage, delegated.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(delegated.spec["delegation"]["tier"], 2)

        delegated = self.db.transition_item(
            delegated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        authoring = run_support_stage(
            self.db,
            cfg,
            OmpRunner(
                omp_bin=str(
                    _make_scripted_omp(
                        self.tmp / "omp-authoring",
                        {
                            "paths": ["recipes/explore/example.yaml"],
                            "summary": "move the vLLM image pin",
                            "request_boot": False,
                            "verification_recipe": "recipes/explore/example.yaml",
                            "reason": "the pin moved",
                        },
                        write_recipe=(
                            "recipes/explore/example.yaml",
                            "model: org/example\nimage: vllm/vllm-openai:v2\n",
                        ),
                    )
                )
            ),
            delegated,
            repo_dir=src,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(authoring.ok, authoring.error)
        delegated = self.db.get_item(delegated.id)
        self.assertEqual((delegated.stage, delegated.status), (Stage.VERIFYING, ItemStatus.QUEUED))

        delegated = self.db.transition_item(
            delegated.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        verifying = run_support_stage(
            self.db,
            cfg,
            OmpRunner(
                omp_bin=str(
                    _make_scripted_omp(
                        self.tmp / "omp-verifying",
                        {
                            "verdict": "pass",
                            "checks": [
                                {
                                    "name": "pin",
                                    "result": "pass",
                                    "evidence": "image=vllm/vllm-openai:v2",
                                }
                            ],
                            "reason": "the pin matches the validated recipe",
                            "gate_outcome": {
                                "decision": "approve",
                                "rationale": "routine pin update validated",
                            },
                        },
                    )
                )
            ),
            delegated,
            repo_dir=src,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(verifying.ok, verifying.error)

        resolved = self.db.get_gate(gate.id)
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        self.assertEqual(gates.classify_gate(resolved), "technical")
        self.assertEqual(resolved.details["agent_handling"]["tier"], 2)
        self.assertEqual(self.db.get_item(delegated.id).stage, Stage.DONE)
        self.assertEqual(self.db.get_item(delegated.id).spec["delegation"]["tier"], 2)
        self.assertEqual(self.db.get_item(source.id).status, ItemStatus.QUEUED)
        # Exactly the original technical gate ever existed: no owner card.
        self.assertEqual([g.id for g in self.db.list_gates()], [gate.id])

    def test_node_needing_backlog_opens_one_owner_reservation_card_immediately(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Picom interleave measurement",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
            pp=1,
            estimate_h=1.5,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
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
        # No turn at all: the reservation is asked before any work.
        omp.run_stage.assert_not_called()
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.error_class, "reservation_required")
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        gates_list = self.db.list_gates(item_id=item.id)
        self.assertEqual(len(gates_list), 1)
        card = gates_list[0]
        self.assertEqual(gates.classify_gate(card), "owner")
        self.assertEqual(card.details["boundary"], "hardware")
        self.assertEqual(
            card.details["question"],
            "May 4 nodes be reserved for Picom interleave measurement?",
        )
        self.assertEqual(card.details["duration_h"], 1.5)
        self.assertEqual(card.details["cost_usd"], 0.0)
        self.assertTrue(card.details["on_approval"])
        self.assertEqual(len(card.details["agent_options"]), 3)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)

    def test_approved_reservation_lets_the_backlog_turn_run(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Picom interleave measurement",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
            pp=1,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        run_support_stage(
            self.db,
            self.cfg,
            mock.Mock(),
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        card = self.db.list_gates(item_id=item.id)[0]
        self.db.resolve_gate(
            card.id,
            GateStatus.APPROVED,
            actor="owner",
            next_item_status=ItemStatus.QUEUED,
        )
        approved = self.db.get_item(item.id)
        self.assertEqual((approved.stage, approved.status), (Stage.BACKLOG, ItemStatus.QUEUED))
        approved = self.db.transition_item(
            approved.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = self._run(
            approved,
            {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "Measure per-rank growth in the approved four-node window.",
                "acceptance": ["a cited measurement names every rank"],
                "reason": "the window is approved",
            },
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RESEARCHING)
        self.assertEqual([g.id for g in self.db.list_gates(item_id=item.id)], [card.id])

    def test_node_task_without_reservation_fails_fast_with_the_reason(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Measure per-rank growth",
            track=Track.SUPPORT,
            stage=Stage.RESEARCHING,
            node_cost=4,
            tp=4,
            pp=1,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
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
        self.assertFalse(res.ok)
        self.assertEqual(res.error_class, "insufficient_nodes")
        self.assertIn("no reservation is approved", res.error)
        self.assertIn("insufficient_nodes", res.detail)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        self.assertEqual(self.db.list_gates(item_id=item.id), [])


        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support backlog retry",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        script = _make_sequence_omp(
            self.tmp / "seq",
            [
                {
                    "action": "dispatch",
                    "next_stage": "researching",
                    "plan": "Read the pin table.",
                    "acceptance": ["a cited finding"],
                },
                {
                    "action": "dispatch",
                    "next_stage": "researching",
                    "plan": "Read the pin table and cite the vendor tag.",
                    "acceptance": ["a cited finding"],
                    "reason": "the first attempt omitted the required reason field",
                },
            ],
        )
        res = run_support_stage(
            self.db,
            self.cfg,
            OmpRunner(omp_bin=str(script)),
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.RESEARCHING, ItemStatus.QUEUED))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual((self.tmp / "seq" / "count").read_text(), "2")
        second_prompt = (self.tmp / "seq" / "prompt-2.txt").read_text()
        self.assertIn("support payload missing non-empty 'reason'", second_prompt)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].status, "succeeded")
        self.assertEqual(len(runs[0].output["attempts"]), 1)

    def test_incapable_task_escalates_to_three_with_the_verbatim_reason(self) -> None:
        _, gate = self._source_and_gate()
        item = self._at(self._delegated(gate.id), Stage.RESEARCHING, tier=2)
        script = _make_sequence_omp(
            self.tmp / "incapable",
            [
                {
                    "findings": "evidence",
                    "sources": ["https://example.com/x"],
                    "conclusion": "done",
                    "next_stage": "authoring",
                }
            ],
        )
        res = run_support_stage(
            self.db,
            self.cfg,
            OmpRunner(omp_bin=str(script)),
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual((self.tmp / "incapable" / "count").read_text(), "3")
        escalated = self.db.get_gate(gate.id)
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(gates.classify_gate(escalated), "technical")
        self.assertEqual(escalated.details["agent_handling"]["tier"], 3)
        self.assertEqual(escalated.details["decision_kind"], "capability")
        self.assertEqual(escalated.details["support_class"], "technical")
        self.assertEqual(escalated.details["error_class"], "schema_error")
        self.assertIn("support payload missing non-empty 'reason'", escalated.details["agent_reason"])
        self.assertIn(
            "support payload missing non-empty 'reason'", escalated.details["error"]
        )
        self.assertEqual(len(escalated.details["attempts"]), 3)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)


if __name__ == "__main__":
    unittest.main()
