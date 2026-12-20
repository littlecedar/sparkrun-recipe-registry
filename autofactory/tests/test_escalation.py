"""Technical-escalation evidence: real failure lines, interruptions, needs."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from autofactory import escalation
from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, RunnerKind, Stage, Track


class EscalationPayloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="escalation-test-"))
        self.db = FactoryDB(str(self.tmp / "factory.db"))
        self.db.initialize()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Re-derive the anchors",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.BLOCKED,
            spec={"support": {"plan": {"text": "Re-derive every cite. Then rewrite provenance."}}},
        )

    def tearDown(self) -> None:
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, log_lines: list[str], attempts: list[dict], *, error_class: str, detail: str):
        log = self.tmp / f"run-{len(attempts)}.jsonl"
        log.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
        run = self.db.create_stage_run(
            item_id=self.item.id,
            stage=Stage.AUTHORING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            log_path=str(log),
        )
        self.db.finish_stage_run(
            run.id,
            status="failed",
            output={"attempts": attempts},
            error_class=error_class,
            error_detail=detail,
        )
        return run

    def test_payload_splits_the_restart_from_real_attempts(self) -> None:
        command = "uv run python -B -m unittest tests.test_mechanics_cites -v"
        tool = json.dumps(
            {"type": "tool_execution_start", "toolName": "bash", "args": {"command": command}}
        )
        self._run(
            [
                tool,
                '{"type":"message_update","assistantMessageEvent":{"delta":"working"}}',
                "\x1b[31m[Stopped by SIGTERM]\x1b[0m",
                "[Recovery]",
                "  Main: omp --resume 01a24f0b",
            ],
            attempts=[
                {"attempt": 1, "error_class": "schema_error", "error": "no JSON object found"},
                {"attempt": 2, "error_class": "schema_error", "error": "no JSON object found"},
                {
                    "attempt": 3,
                    "error_class": "nonzero_exit",
                    "detail": "omp exited 143: Stopped by SIGTERM",
                    "exit_code": 143,
                },
            ],
            error_class="nonzero_exit",
            detail="omp exited 143",
        )
        payload = escalation.build_escalation(self.db, self.item)
        self.assertEqual(payload["failure"]["class"], "schema_error")
        self.assertIsNone(payload["failure"]["exit_code"])
        self.assertEqual(payload["failure"]["last_command"], command)
        self.assertEqual(payload["attempts"], [
            {
                "n": [1, 2],
                "class": "schema_error",
                "key_line": "no JSON object found",
                "exit_code": None,
            }
        ])
        self.assertEqual(len(payload["interruptions"]), 1)
        self.assertEqual(payload["interruptions"][0]["cause"], "daemon_shutdown")
        self.assertEqual(payload["interruptions"][0]["key_line"], "[Stopped by SIGTERM]")
        self.assertEqual(payload["failure"]["last_error_lines"][-1], "no JSON object found")
        self.assertEqual(payload["tried"], ["planned: Re-derive every cite."])
        self.assertTrue(payload["need"]["sentence"])
        self.assertEqual(payload["need"]["options"], ["retry_instruction", "park", "retire"])

    def test_schema_limit_is_classified_and_actionable(self) -> None:
        self._run(
            ['{"type":"message_end","message":{"role":"assistant","content":[]}}'],
            attempts=[
                {
                    "attempt": 1,
                    "error_class": "schema_error",
                    "error": "support payload 'summary' exceeds 2000 characters",
                }
            ],
            error_class="schema_error",
            detail="support payload 'summary' exceeds 2000 characters",
        )
        payload = escalation.build_escalation(self.db, self.item)
        self.assertEqual(payload["failure"]["cause"], "schema_limit")
        self.assertIn("schema limit", payload["need"]["sentence"])
        self.assertEqual(payload["interruptions"], [])
        self.assertEqual(escalation.problem(payload), "authoring payload rejected for length")

    def test_validation_failures_name_the_checks(self) -> None:
        detail = (
            "british-spelling: non-American spelling 'licence' in support.py; "
            "british-spelling: non-American spelling 'Licence' in support.py"
        )
        self._run(
            [],
            attempts=[
                {"attempt": 1, "runner": "apply", "error_class": "validation_failed",
                 "error": "recipe validation failed", "detail": detail}
            ],
            error_class="validation_failed",
            detail=detail,
        )
        payload = escalation.build_escalation(self.db, self.item)
        self.assertEqual(payload["failure"]["cause"], "validation")
        self.assertIn("2 validation error(s)", payload["need"]["sentence"])
        self.assertIn("licence", payload["need"]["sentence"])
        self.assertIn("british-spelling", payload["failure"]["last_error_lines"][0])
        self.assertEqual(escalation.problem(payload), "authoring payload failed validation")

    def test_a_genuine_failure_is_not_an_interruption(self) -> None:
        self._run(
            [],
            attempts=[
                {"attempt": 1, "error_class": "schema_error", "error": "no JSON object found"}
            ],
            error_class="schema_error",
            detail="no JSON object found",
        )
        payload = escalation.build_escalation(self.db, self.item)
        self.assertEqual(payload["interruptions"], [])
        self.assertEqual(len(payload["attempts"]), 1)

    def test_interruption_signals(self) -> None:
        self.assertEqual(escalation.interruption_cause("nonzero_exit", 143), "daemon_shutdown")
        self.assertEqual(escalation.interruption_cause("earlyoom", None), "host_oom")
        self.assertEqual(escalation.interruption_cause("pool_outage", None), "storage_outage")
        self.assertEqual(
            escalation.interruption_cause(
                "boot_failed", None, "preflight_failed: node-30 :8010 held by beegfs-mgmtd"
            ),
            "environment_preflight",
        )
        self.assertEqual(escalation.interruption_cause("boot_failed", None, "preflight_failed"), "")
        self.assertEqual(escalation.interruption_cause("schema_error", 1), "")


if __name__ == "__main__":
    unittest.main()