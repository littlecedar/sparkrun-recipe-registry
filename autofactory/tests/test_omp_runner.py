"""Unit tests and negative controls for omp_runner.py."""

from __future__ import annotations

import errno
import inspect
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

from autofactory.omp_runner import (
    DEFAULT_STAGE_SPECS,
    OmpRunner,
    OmpSchemaError,
    STAGE_CONFIG_TEXT,
    TRUNCATION_MARKER,
    format_omp_progress,
    parse_omp_json_stream,
    render_omp_event,
    truncate_support_payload,
    validate_stage_payload,
)


class _FakeBudgetStore:
    def __init__(self, cost: float, seconds: int) -> None:
        self._cost = cost
        self._seconds = seconds

    def resolve_step(self, stage: str):
        return {
            "max_cost_usd": {"value": self._cost, "source": f"step:{stage}"},
            "max_time_s": {"value": self._seconds, "source": f"step:{stage}"},
        }


def _write_fake_omp(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class OmpRunnerTests(unittest.TestCase):
    def test_stage_tool_allowlists_name_only_tools_omp_accepts(self) -> None:
        # Stage turns pass --no-tools, so only allowlisted built-ins are reachable.
        # omp exits on an unknown --tools name, and MCP names here would be a
        # silent no-op that reads like a guarantee.
        retired = {"fetch_url", "mcp_hf", "mcp_github", "mcp_kagi"}
        for stage, spec in DEFAULT_STAGE_SPECS.items():
            self.assertTrue(spec.tools, stage)
            self.assertEqual(len(spec.tools), len(set(spec.tools)), stage)
            self.assertFalse(retired & set(spec.tools), stage)
            self.assertFalse([t for t in spec.tools if t.startswith("mcp__")], stage)
        self.assertIn("web_search", DEFAULT_STAGE_SPECS["discovery"].tools)
        self.assertIn("web_search", DEFAULT_STAGE_SPECS["researching"].tools)
        self.assertIn("bash", DEFAULT_STAGE_SPECS["authoring"].tools)
        self.assertIn("grep", DEFAULT_STAGE_SPECS["backlog"].tools)
        self.assertNotIn("write", DEFAULT_STAGE_SPECS["verifying"].tools)
        self.assertEqual(DEFAULT_STAGE_SPECS["authoring"].max_cost_usd, 2.0)
        self.assertEqual(DEFAULT_STAGE_SPECS["updates"].tools, ("read", "web_search"))
        self.assertEqual(DEFAULT_STAGE_SPECS["updates"].max_time_s, 600)
        self.assertEqual(DEFAULT_STAGE_SPECS["watch"].max_time_s, 600)
        self.assertEqual(DEFAULT_STAGE_SPECS["watch"].max_cost_usd, 0.50)
        self.assertEqual(DEFAULT_STAGE_SPECS["discovery_review"].max_time_s, 600)
        self.assertEqual(DEFAULT_STAGE_SPECS["discovery_review"].max_cost_usd, 0.50)
        self.assertEqual(
            DEFAULT_STAGE_SPECS["discovery_review"].tools,
            ("read", "grep", "find", "web_search"),
        )
        self.assertNotIn("write", DEFAULT_STAGE_SPECS["discovery_review"].tools)
        self.assertNotIn("bash", DEFAULT_STAGE_SPECS["discovery_review"].tools)
        for stage, spec in DEFAULT_STAGE_SPECS.items():
            if stage.startswith("resolver") or stage in {
                "updates",
                "watch",
                "discovery_review",
                "discovery_screen_review",
            }:
                continue
            self.assertEqual(spec.max_time_s, 1800, stage)
        self.assertEqual(DEFAULT_STAGE_SPECS["resolver"].max_time_s, 2400)
        self.assertEqual(DEFAULT_STAGE_SPECS["resolver"].max_cost_usd, 2.0)
        self.assertIn("write", DEFAULT_STAGE_SPECS["resolver"].tools)
        self.assertNotIn("write", DEFAULT_STAGE_SPECS["resolver_review"].tools)

    def test_stage_command_carries_the_stage_config_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            session = root / "session"
            session.mkdir()
            runner = OmpRunner(omp_bin="omp")
            cmd = runner.build_command(
                DEFAULT_STAGE_SPECS["authoring"],
                cwd=root,
                session_dir=session,
            )
            index = cmd.index("--config")
            overlay = Path(cmd[index + 1])
            self.assertTrue(overlay.is_file())
            self.assertEqual(overlay.read_text(encoding="utf-8"), STAGE_CONFIG_TEXT)
            self.assertIn("bashInterceptor:\n  enabled: false", STAGE_CONFIG_TEXT)
            self.assertIn("advisor:\n  enabled: false", STAGE_CONFIG_TEXT)

            # Mutation control: the same command with the overlay pair removed
            # carries neither override, so the operator config's
            # bashInterceptor.enabled: true and advisor.enabled: true are
            # inherited unchanged.
            pre_fix = tuple(arg for i, arg in enumerate(cmd) if i not in {index, index + 1})
            self.assertNotIn("bashInterceptor", " ".join(pre_fix))
            self.assertNotIn("advisor", " ".join(pre_fix))

    def test_runner_has_no_turn_cap_and_records_spend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            omp = _write_fake_omp(
                root / "omp",
                "i=0\n"
                "while [ $i -lt 12 ]; do\n"
                "  echo '{\"type\":\"turn_end\",\"usage\":{\"cost\":{\"total\":0.25}}}'\n"
                "  i=$((i+1))\n"
                "done\n"
                "echo '{\"type\":\"result\",\"text\":\"{}\"}'",
            )
            runner = OmpRunner(omp_bin=str(omp))
            transcripts = root / "transcripts"
            self.assertNotIn(
                "max_turns", inspect.signature(runner.run_stage).parameters
            )
            result = runner.run_stage(
                "resolver",
                context_block="{}",
                cwd=root,
                transcript_dir=transcripts,
                run_id="no-turn-cap",
                max_cost_usd=5.0,
            )
            # Twelve agent turns run to completion; only the stage JSON decides.
            self.assertFalse(result.ok)
            self.assertEqual(result.error_class, "schema_error")
            self.assertGreater(result.cost_usd, 0.0)
            text = runner.transcript_path("resolver", "no-turn-cap", transcripts).read_text(
                encoding="utf-8"
            )
            self.assertNotIn("turns allowed", text)
            self.assertNotIn("# turn", text)

    def test_live_budget_store_sets_the_per_turn_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            captured = root / "stdin.txt"
            omp = _write_fake_omp(
                root / "omp",
                f"cat > {shlex.quote(str(captured))}\n"
                "echo '{\"type\":\"result\",\"text\":\"{}\"}'",
            )
            runner = OmpRunner(omp_bin=str(omp))
            runner.budget_store = _FakeBudgetStore(0.25, 600)
            result = runner.run_stage(
                "resolver",
                context_block="{}",
                cwd=root,
                transcript_dir=root / "transcripts",
                run_id="live-ceiling",
            )
            cmd = list(result.command)
            self.assertEqual(cmd[cmd.index("--max-cost") + 1], "0.25")
            self.assertEqual(cmd[cmd.index("--max-time") + 1], "600")
            # The prompt rides on stdin; the argv carries flags only.
            self.assertIn(
                "You have 600 seconds of wall clock",
                captured.read_text(encoding="utf-8"),
            )
            self.assertNotIn("wall clock", " ".join(cmd))

    def test_two_megabyte_prompt_rides_on_stdin_and_never_in_argv(self) -> None:
        # The discovery census outgrew ARG_MAX as an argv element (Errno 7,
        # seven dead sweeps).  A prompt far past ARG_MAX must still arrive whole.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            delivered_path = root / "stdin.txt"
            argv_path = root / "argv.txt"
            omp = _write_fake_omp(
                root / "omp",
                f"cat > {shlex.quote(str(delivered_path))}\n"
                f"printf '%s\\n' \"$@\" > {shlex.quote(str(argv_path))}\n"
                "echo '{\"type\":\"result\",\"text\":\"{}\"}'",
            )
            runner = OmpRunner(omp_bin=str(omp))
            payload = "CENSUS-BEGIN\n" + "r" * 2_000_000 + "\nCENSUS-END"
            result = runner.run_stage(
                "resolver",
                context_block=payload,
                cwd=root,
                transcript_dir=root / "transcripts",
                run_id="argmax",
                max_cost_usd=1.0,
                max_time_s=60,
            )
            delivered = delivered_path.read_text(encoding="utf-8")
            argv = argv_path.read_text(encoding="utf-8").splitlines()
            # Byte-identical: the whole context block lands at the prompt's tail,
            # and the delivered length is the one the transcript records.
            self.assertTrue(delivered.endswith(f"## Stage Input\n\n{payload}\n"))
            start = Path(result.transcript_path).read_text(encoding="utf-8").split("\n", 1)[0]
            self.assertEqual(int(re.search(r"prompt_chars=(\d+)", start).group(1)), len(delivered))
            # The argv is flags only, an order of magnitude under any exec limit.
            self.assertEqual(argv[0], "-p")
            self.assertNotIn("CENSUS-BEGIN", "\n".join(argv))
            self.assertLess(sum(len(arg) + 1 for arg in argv), 4096)
            # Negative control: the old shape, prompt as one argv element, is the
            # exact spawn that fails; Linux caps a single argument at 128 KiB.
            with self.assertRaises(OSError) as ctx:
                subprocess.run([str(omp), "-p", delivered], capture_output=True, check=False)
            self.assertEqual(ctx.exception.errno, errno.E2BIG)

    def test_support_stage_payload_contracts(self) -> None:
        backlog = validate_stage_payload(
            "backlog",
            {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "Read the vendor tree and decide whether the patch applies.",
                "acceptance": ["a cited finding names the failing symbol"],
                "reason": "the existing notes stop at the error line",
            },
        )
        self.assertEqual(backlog["next_stage"], "researching")

        decision = validate_stage_payload(
            "backlog",
            {
                "action": "ask_owner",
                "plan": "Pull the gated 41 GiB checkpoint for the quartet lane.",
                "acceptance": [
                    "download the checkpoint (~$0 incremental)",
                    "orange-defer the quartet lane",
                ],
                "boundary": "spend",
                "question": "May the factory pull the gated checkpoint?",
                "why": "a gated checkpoint needs owner acceptance",
                "on_approval": "pull the checkpoint and queue the quartet boot",
                "cost_usd": 0.0,
                "duration_h": 3.0,
                "reason": "the lane needs the gated checkpoint",
            },
        )
        self.assertEqual(decision["action"], "ask_owner")
        self.assertEqual(decision["boundary"], "spend")
        self.assertEqual(decision["duration_h"], 3.0)

        # A fleet reservation is automatic, never an owner ask.
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "backlog",
                {
                    "action": "ask_owner",
                    "plan": "Reserve four nodes for the quartet lane.",
                    "acceptance": ["reserve 4 nodes for 3 h"],
                    "boundary": "hardware",
                    "question": "May the factory reserve four nodes?",
                    "why": "a fleet reservation needs the owner's authority",
                    "on_approval": "queue the quartet boot",
                    "reason": "the lane needs a four-node window",
                },
            )

        # Negative control: an owner ask without a real boundary is not a card;
        # routine work must be planned instead.
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "backlog",
                {
                    "action": "ask_owner",
                    "plan": "Port the kernels or abandon the arm?",
                    "acceptance": ["port", "abandon"],
                    "reason": "the vendor refuses the shape",
                },
            )

        research = validate_stage_payload(
            "researching",
            {
                "findings": "the accessor is absent in the pinned tree",
                "sources": ["https://example.com/upstream/tree"],
                "conclusion": "a vendor patch is required",
                "reason": "decide whether to fund it",
                "escalation": {
                    "kind": "spend",
                    "question": "fund the vendor patch?",
                    "options": ["fund", "decline"],
                },
            },
        )
        self.assertEqual(research["escalation"]["kind"], "spend")

        retry = validate_stage_payload(
            "backlog",
            {
                "action": "retry_source",
                "plan": "the bind was transient; re-run the stage",
                "acceptance": ["the stage runs again"],
                "reason": "transient",
            },
        )
        self.assertEqual(retry["action"], "retry_source")

        authoring = validate_stage_payload(
            "authoring",
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "pin the engine and add the arm",
                "request_boot": True,
                "verification_recipe": "recipes/explore/example.yaml",
                "reason": "needs a boot to prove readiness",
                "requires": [
                    {
                        "kind": "build",
                        "summary": "build the fork image",
                        "package": "littlecedar-vllm",
                        "dockerfile": "recipes/explore/Dockerfile.kolibri-1.1-vllm",
                        "tag": "kolibri11-0.33.0-aa2.0.0-sm121",
                        "recipe_path": "recipes/explore/kolibri-1.1-fp8-vllm.yaml",
                        "build_args": {"KOLIBRI_REF": "bfc3315"},
                    }
                ],
            },
        )
        self.assertTrue(authoring["request_boot"])
        # A non-batch turn may spell the absent members list explicitly.
        empty_members = validate_stage_payload(
            "authoring",
            {
                "paths": ["recipes/explore/example.yaml"],
                "summary": "record the decline",
                "request_boot": False,
                "verification_recipe": "",
                "reason": "the finding is declined, not adopted",
                "members": [],
            },
        )
        self.assertEqual(empty_members["members"], [])
        self.assertEqual(authoring["requires"][0]["package"], "littlecedar-vllm")
        self.assertEqual(authoring["requires"][0]["build_args"], {"KOLIBRI_REF": "bfc3315"})
        for rejected in (
            [{"kind": "download", "summary": "weights", "package": "x"}],
            [{"kind": "build", "summary": "build it", "package": 7}],
            [{"kind": "build", "summary": "build it", "build_args": ["A=1"]}],
            [{"kind": "build", "summary": "build it", "min_free_gb": 0}],
            [{"kind": "build", "summary": "build it", "tag": "v1", "bogus": "x"}],
        ):
            with self.assertRaises(OmpSchemaError):
                validate_stage_payload(
                    "authoring",
                    {
                        "paths": ["recipes/explore/example.yaml"],
                        "summary": "pin the engine and add the arm",
                        "request_boot": False,
                        "verification_recipe": "",
                        "reason": "why",
                        "requires": rejected,
                    },
                )

        verifying = validate_stage_payload(
            "verifying",
            {
                "verdict": "pass",
                "checks": [{"name": "pin", "result": "pass", "evidence": "engine=v1"}],
                "reason": "the pin and boot verdict match",
                "gate_outcome": {
                    "decision": "approve",
                    "rationale": "the pin and boot verdict match",
                },
            },
        )
        self.assertEqual(verifying["verdict"], "pass")
        self.assertEqual(verifying["gate_outcome"]["decision"], "approve")

        bad = [
            (
                "backlog",
                {
                    "action": "dispatch",
                    "plan": "x",
                    "acceptance": ["y"],
                    "reason": "z",
                },
            ),
            (
                "researching",
                {
                    "findings": "x",
                    "sources": [],
                    "conclusion": "y",
                    "reason": "z",
                    "escalation": {"kind": "spend_all", "question": "q"},
                },
            ),
            (
                "authoring",
                {
                    "paths": ["../escape.yaml"],
                    "summary": "x",
                    "request_boot": False,
                    "reason": "z",
                },
            ),
            (
                "authoring",
                {
                    "paths": ["recipes/x.yaml"],
                    "summary": "x",
                    "request_boot": True,
                    "reason": "z",
                },
            ),
            (
                "verifying",
                {"verdict": "pass", "checks": [], "reason": "z"},
            ),
            (
                "verifying",
                {"verdict": "pass", "checks": [], "reason": "z", "extra": True},
            ),
        ]
        for stage, payload in bad:
            with self.assertRaises(OmpSchemaError, msg=f"{stage} accepted {payload}"):
                validate_stage_payload(stage, payload)

    def test_authoring_accepts_an_empty_paths_list_for_a_no_edit_turn(self) -> None:
        payload = validate_stage_payload(
            "authoring",
            {
                "paths": [],
                "summary": "the PR branch already carries the pushed repair",
                "request_boot": False,
                "reason": "the live head is repaired; no further edit was needed",
                "requires": [
                    {"kind": "verify", "summary": "re-check PR #645 checks and mergeability"}
                ],
                "members": [],
                "cost_usd": 0.0,
                "duration_h": 0.0,
            },
        )
        self.assertEqual(payload["paths"], [])
        self.assertEqual(payload["requires"][0]["kind"], "verify")
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "authoring",
                {
                    "paths": "recipes/x.yaml",
                    "summary": "x",
                    "request_boot": False,
                    "reason": "z",
                },
            )

    def test_authoring_accepts_an_empty_members_list_from_a_non_batch_card(self) -> None:
        # The output template shows ``members``; a non-batch turn that echoes it
        # as an empty list names no batch member and must validate.
        payload = validate_stage_payload(
            "authoring",
            {
                "paths": ["attic/explore/arm.yaml"],
                "summary": "retire the dead probe",
                "request_boot": False,
                "reason": "six empty cells; the arm cannot answer",
                "members": [],
                "cost_usd": 0.0,
                "duration_h": 0.4,
            },
        )
        self.assertEqual(payload["members"], [])
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "authoring",
                {
                    "paths": ["recipes/x.yaml"],
                    "summary": "x",
                    "request_boot": False,
                    "reason": "z",
                    "members": "12",
                },
            )

    def test_support_payload_truncation_shortens_instead_of_failing(self) -> None:
        long_summary = "The evidence is quoted here. " * 200  # ~5600 chars
        payload = {
            "paths": ["recipes/explore/example.yaml"],
            "summary": long_summary,
            "request_boot": False,
            "reason": "needs no boot",
        }
        truncated, records = truncate_support_payload("authoring", payload)
        self.assertLessEqual(len(truncated["summary"]), 2000)
        self.assertTrue(truncated["summary"].endswith(TRUNCATION_MARKER))
        self.assertEqual(records, [
            {
                "field": "summary",
                "original_chars": len(long_summary.strip()),
                "kept_chars": len(truncated["summary"]),
                "limit": 2000,
            }
        ])
        validated = validate_stage_payload("authoring", truncated)
        self.assertTrue(validated["summary"].endswith(TRUNCATION_MARKER))

        # Negative control: truncation never masks a genuinely invalid payload.
        invalid = {**truncated, "request_boot": "yes"}
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload("authoring", invalid)

        # A boundary-free run of characters still fits the cap with the marker.
        backlog, _ = truncate_support_payload(
            "backlog",
            {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "x" * 9000,
                "acceptance": ["one"],
                "reason": "length",
            },
        )
        self.assertLessEqual(len(backlog["plan"]), 8000)
        self.assertTrue(backlog["plan"].endswith(TRUNCATION_MARKER))

        # Structured over-cap: drop the extra list entries and record the counts.
        authoring, records = truncate_support_payload(
            "authoring",
            {
                "paths": [f"recipes/explore/arm-{i}.yaml" for i in range(60)],
                "summary": "short",
                "reason": "short",
            },
        )
        self.assertEqual(len(authoring["paths"]), 50)
        self.assertEqual(
            records,
            [
                {
                    "field": "paths",
                    "kind": "list",
                    "original_count": 60,
                    "kept_count": 50,
                    "limit": 50,
                }
            ],
        )

    def test_troubleshooting_reason_is_truncated_with_original_length(self) -> None:
        reason = "diagnosis " * 300  # 3000 chars, 2000 over the cap
        payload = {"action": "retry", "reason": reason, "confidence": "high"}
        original = json.loads(json.dumps(payload))
        truncated, records = truncate_support_payload("troubleshooting", payload)
        self.assertLessEqual(len(truncated["reason"]), 2000)
        self.assertTrue(truncated["reason"].endswith(TRUNCATION_MARKER))
        self.assertEqual(
            records,
            [
                {
                    "field": "reason",
                    "original_chars": len(reason.strip()),
                    "kept_chars": len(truncated["reason"]),
                    "limit": 2000,
                }
            ],
        )
        validated = validate_stage_payload("troubleshooting", truncated)
        self.assertTrue(validated["reason"].endswith(TRUNCATION_MARKER))

        # Mutation control: without the clamp the same payload is a schema
        # error, which is the cascade the pre-pass exists to prevent.
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload("troubleshooting", original)

    def test_troubleshooting_turn_clamps_an_over_long_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reason = "diagnosis " * 300
            payload = {"action": "retry", "reason": reason, "confidence": "high"}
            ev_line = json.dumps({"type": "result", "text": json.dumps(payload), "usage": {}})
            fake_omp = _write_fake_omp(root / "fake-omp", f"printf '%s\\n' '{ev_line}'\nexit 0")
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "troubleshooting",
                context_block="{}",
                cwd=root,
                transcript_dir=root / "transcripts",
                run_id="triage-truncation",
            )
            self.assertTrue(res.ok, res.error_detail)
            self.assertTrue(res.payload["reason"].endswith(TRUNCATION_MARKER))
            self.assertEqual(res.truncations[0]["field"], "reason")
            self.assertEqual(res.truncations[0]["original_chars"], len(reason.strip()))

    def test_support_escalation_is_repaired_or_named_field_by_field(self) -> None:
        # An escalation that carries extra contract-ish keys keeps the keys the
        # applier can use, and the dropped ones are recorded.
        raw = {
            "verdict": "pass",
            "checks": [{"name": "gate", "result": "pass", "evidence": "green"}],
            "reason": "the deploy did not land",
            "escalation": {
                "kind": "deploy",
                "question": "merge and restart",
                "options": ["now"],
                "boundary": "deploy",
            },
        }
        original = json.loads(json.dumps(raw))
        repaired, records = truncate_support_payload("verifying", raw)
        self.assertEqual(set(repaired["escalation"]), {"kind", "question", "options"})
        self.assertEqual(
            records,
            [
                {
                    "field": "escalation",
                    "kind": "unknown-keys",
                    "dropped_keys": ["boundary"],
                }
            ],
        )
        validated = validate_stage_payload("verifying", repaired)
        self.assertEqual(validated["escalation"]["kind"], "deploy")

        # Mutation control: the uncoerced payload is refused, and the message
        # names the offending keys rather than failing the schema generically.
        with self.assertRaises(OmpSchemaError) as refusal:
            validate_stage_payload("verifying", original)
        self.assertIn("unknown key(s) ['boundary']", str(refusal.exception))

        # Requirements are part of the escalation contract now, not an extra.
        allowed = validate_stage_payload(
            "verifying",
            {
                "verdict": "inconclusive",
                "checks": [{"name": "boot", "result": "fail", "evidence": "exit 1"}],
                "reason": "the boot failed",
                "escalation": {
                    "kind": "spend",
                    "question": "retry the failed boot?",
                    "options": ["retry"],
                    "requirements": [
                        {"kind": "retry", "summary": "retry the failed boot on node-35"}
                    ],
                },
            },
        )
        self.assertEqual(
            allowed["escalation"]["requirements"],
            [{"kind": "retry", "summary": "retry the failed boot on node-35"}],
        )
        # The requirement loop must not overwrite the validated escalation kind:
        # a deploy request beside post-deploy retry stays a deploy wait, and an
        # owner spend request beside a retry stays an owner spend request.
        self.assertEqual(allowed["escalation"]["kind"], "spend")
        deploy_and_retry = validate_stage_payload(
            "verifying",
            {
                "verdict": "inconclusive",
                "checks": [{"name": "boot", "result": "fail", "evidence": "old build"}],
                "reason": "the fix is not deployed yet",
                "escalation": {
                    "kind": "deploy",
                    "question": "deploy the fix and retry the acquisition",
                    "options": ["merge and restart"],
                    "requirements": [
                        {"kind": "deploy", "summary": "merge and restart autofactory.service"},
                        {"kind": "retry", "summary": "retry the blocked acquisition"},
                    ],
                },
            },
        )
        self.assertEqual(deploy_and_retry["escalation"]["kind"], "deploy")

        # A non-object escalation is refused with the field, its type and the
        # expected shape named.
        with self.assertRaises(OmpSchemaError) as refusal:
            validate_stage_payload(
                "backlog",
                {
                    "action": "dispatch",
                    "next_stage": "researching",
                    "plan": "p",
                    "acceptance": ["a"],
                    "reason": "r",
                    "escalation": "ask the owner",
                },
            )
        message = str(refusal.exception)
        self.assertIn("'escalation'", message)
        self.assertIn("got str", message)

    def test_valid_stage_turn_enforces_isolation_flags_and_persists_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            args_file = root / "args.txt"
            payload = {
                "candidates": [
                    {
                        "title": "New 4-bit model",
                        "kind": "model",
                        "model_repo": "org/new-4bit",
                        "model_revision": "",
                        "runtime_name": "sglang",
                        "license": "apache-2.0",
                        "quantization": "nvfp4",
                        "source_urls": ["https://example.invalid/model"],
                        "rationale": "Strong 4-bit fit on 1x Spark.",
                    }
                ]
            }
            ev_line = json.dumps(
                {
                    "type": "result",
                    "text": json.dumps(payload),
                    "usage": {"input_tokens": 320, "output_tokens": 110, "cost_usd": 0.042},
                }
            )
            fake_omp = _write_fake_omp(
                root / "fake-omp",
                f'printf "%s\\n" "$@" > "{args_file}"\n'
                f"printf '%s\\n' '{ev_line}'\n"
                "exit 0",
            )

            runner = OmpRunner(omp_bin=str(fake_omp), model="test-model")
            streamed: list[str] = []
            res = runner.run_stage(
                "discovery",
                context_block='{"focus": "nvfp4"}',
                cwd=root,
                transcript_dir=root / "transcripts",
                run_id="r1",
                on_output=streamed.append,
            )
            self.assertTrue(res.ok, res.error_detail)
            self.assertEqual(len(res.payload["candidates"]), 1)
            self.assertAlmostEqual(res.cost_usd, 0.042)
            self.assertEqual(res.tokens_in, 320)
            self.assertEqual(res.tokens_out, 110)
            self.assertTrue(Path(res.transcript_path).is_file())
            # The stream's own event, framed by the runner's stage boundaries.
            self.assertEqual(streamed, [
                streamed[0],
                ev_line,
                streamed[-1],
            ])
            self.assertIn("stage=discovery", streamed[0])
            self.assertIn("exit=0", streamed[-1])

            argv = args_file.read_text(encoding="utf-8").splitlines()
            for required_flag in (
                "--mode=json",
                "--no-context-files",
                "--no-extensions",
                "--no-skills",
                "--no-tools",
                "--tools",
                "--max-cost",
                "--max-time",
                "--session-dir",
                "--cwd",
                "--config",
            ):
                self.assertIn(required_flag, argv)
            overlay = Path(argv[argv.index("--config") + 1])
            self.assertEqual(overlay.read_text(encoding="utf-8"), STAGE_CONFIG_TEXT)

    def test_parse_ignores_tool_results_and_requires_assistant_text(self) -> None:
        tool_only = json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "toolResult",
                    "content": [{"type": "text", "text": '{"candidates": [{"title": "fake"}]}'}],
                },
            }
        )
        text, *_ = parse_omp_json_stream(tool_only)
        self.assertEqual(text, "")

        answer = json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": '{"candidates": []}'}],
                },
            }
        )
        text, *_ = parse_omp_json_stream(tool_only + "\n" + answer)
        self.assertEqual(text, '{"candidates": []}')

    def test_malformed_json_timeout_and_budget_exceeded_negative_controls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Malformed JSON -> schema_error
            bad_json = _write_fake_omp(
                root / "omp-bad",
                'printf \'{"type":"result","text":"not valid json at all"}\\n\'\nexit 0',
            )
            r_bad = OmpRunner(omp_bin=str(bad_json)).run_stage(
                "discovery", context_block="{}", cwd=root, transcript_dir=root / "t1", run_id="b1"
            )
            self.assertFalse(r_bad.ok)
            self.assertEqual(r_bad.error_class, "schema_error")

            # 2. Timeout exit 124 -> timeout
            tmo = _write_fake_omp(root / "omp-tmo", 'echo "timed out" >&2\nexit 124')
            r_tmo = OmpRunner(omp_bin=str(tmo)).run_stage(
                "discovery", context_block="{}", cwd=root, transcript_dir=root / "t2", run_id="b2"
            )
            self.assertFalse(r_tmo.ok)
            self.assertEqual(r_tmo.error_class, "timeout")
            self.assertEqual(r_tmo.returncode, 124)

            # 3. Budget exit 3 -> budget_exceeded
            bud = _write_fake_omp(root / "omp-bud", 'echo "max cost hit" >&2\nexit 3')
            r_bud = OmpRunner(omp_bin=str(bud)).run_stage(
                "discovery", context_block="{}", cwd=root, transcript_dir=root / "t3", run_id="b3"
            )
            self.assertFalse(r_bud.ok)
            self.assertEqual(r_bud.error_class, "budget_exceeded")
            self.assertEqual(r_bud.returncode, 3)

    def test_format_omp_progress_renders_text_tools_and_errors(self) -> None:
        def line(ev: dict) -> str:
            return json.dumps(ev)

        self.assertEqual(
            format_omp_progress(line({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "hello world"}]}})),
            "assistant: hello world",
        )
        self.assertEqual(format_omp_progress(line({"type": "assistant_message", "text": "assistant says hi"})), "assistant: assistant says hi")
        self.assertEqual(format_omp_progress(line({"type": "message", "content": "plain content"})), "assistant: plain content")
        self.assertEqual(
            format_omp_progress(line({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "weigh it"}]}})),
            "thinking: weigh it",
        )
        self.assertEqual(
            format_omp_progress(line({"type": "tool_execution_start", "toolName": "read", "args": {"path": "/tmp/x"}})),
            "tool: read /tmp/x",
        )
        self.assertEqual(
            format_omp_progress(line({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "ls -la"}})),
            "tool: bash ls -la",
        )
        self.assertEqual(
            format_omp_progress(line({"type": "tool_execution_start", "toolName": "web_search", "intent": "find models"})),
            "tool: web_search find models",
        )
        self.assertTrue(
            (format_omp_progress(line({"type": "tool_execution_end", "toolName": "bash", "result": {"content": [{"type": "text", "text": "file-a"}]}})) or "").startswith("result: bash file-a")
        )
        self.assertIn(
            "bad tool",
            format_omp_progress(line({"type": "tool_execution_end", "toolName": "bash", "isError": True, "result": {"content": [{"type": "text", "text": "bad tool"}]}})) or "",
        )
        # User messages are the stage prompt / tool results, never progress text.
        self.assertIsNone(
            format_omp_progress(
                line({"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": "URL: https://example.invalid — page body"}]}})
            )
        )
        self.assertIn("boom", format_omp_progress(line({"type": "error", "error": "boom"})) or "")
        self.assertIn("bad tool", format_omp_progress(line({"type": "tool_execution_error", "error": "bad tool"})) or "")
        capped = format_omp_progress(line({"type": "message", "text": "x" * 5000})) or ""
        self.assertTrue(capped.startswith("assistant: "))
        self.assertTrue(capped.endswith("[truncated 3800 bytes]"))
        self.assertEqual(
            format_omp_progress(line({"type": "message", "text": "safe \x1b[2J title \x07 here"})),
            "assistant: safe [2J title here",
        )
        self.assertEqual(
            format_omp_progress(line({"type": "turn_end", "message": {"usage": {"input": 7, "output": 9, "cost": {"total": 0.5}}}})),
            "usage: tokens in=7 out=9 cost=$0.500000",
        )

        # Structural events repeat the next event's payload and are not rendered.
        for ev in (
            {"type": "session", "id": "s1"},
            {"type": "message_start", "message": {"content": "hi"}},
            {"type": "message_update", "text": "partial"},
            {"type": "tool_execution_update", "toolName": "read"},
            {"type": "turn_start"},
            {"type": "agent_start"},
            {"type": "result", "text": "final answer"},
            {"type": "final", "text": "final answer"},
        ):
            self.assertIsNone(format_omp_progress(line(ev)), ev)
        # Anything else is rendered with its kind, stderr included, nothing dropped.
        self.assertEqual(format_omp_progress("not json at all"), "stderr: not json at all")
        self.assertEqual(format_omp_progress("[1, 2, 3]"), "stderr: [1, 2, 3]")
        self.assertEqual(
            format_omp_progress(line({"type": "mystery_event", "detail": "unlabelled"})),
            'event:mystery_event: {"detail": "unlabelled", "type": "mystery_event"}',
        )
        self.assertEqual(
            format_omp_progress("# factory start stage=fit run=r1"), "runner: factory start stage=fit run=r1"
        )

    def test_synthetic_stream_lands_every_kind_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            events = [
                {"type": "session", "id": "s1"},
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "weighing options"},
                            {"type": "text", "text": "the assistant answer"},
                            {"type": "toolCall", "toolCallId": "c1"},
                        ],
                    },
                },
                {
                    "type": "tool_execution_start",
                    "toolCallId": "c1",
                    "toolName": "bash",
                    "args": {"command": "ls"},
                },
                {
                    "type": "tool_execution_end",
                    "toolCallId": "c1",
                    "toolName": "bash",
                    "result": {"content": [{"type": "text", "text": "file-a file-b"}]},
                },
                {"type": "mystery_event", "detail": "unlabelled"},
                {"type": "turn_end", "message": {"usage": {"input": 3, "output": 4, "cost": {"total": 0.25}}}},
            ]
            script = "\n".join(
                f"printf '%s\\n' {shlex.quote(json.dumps(ev))}" for ev in events
            )
            script += "\nprintf '%s\\n' 'engine stderr line' >&2\n"
            script += f"printf '%s\\n' {shlex.quote(json.dumps({'type': 'result', 'text': json.dumps({'candidates': []})}))}\n"
            fake_omp = _write_fake_omp(root / "omp", script + "exit 0")
            res = OmpRunner(omp_bin=str(fake_omp), model="m1").run_stage(
                "discovery",
                context_block="{}",
                cwd=root,
                transcript_dir=root / "t",
                run_id="run-kinds",
                item_id="item-kinds",
            )
            self.assertTrue(res.ok, res.error_detail)
            transcript = Path(res.transcript_path).read_text(encoding="utf-8").splitlines()
            rendered = [
                pair
                for raw_line in transcript
                for pair in (render_omp_event(raw_line) or [])
            ]
            kinds = [kind for kind, _line in rendered]
            # stderr is a separate fd: its position among the merged stdout lines is
            # the OS's to choose, so only the stdout order is pinned.
            self.assertEqual(
                [kind for kind in kinds if kind != "stderr"],
                [
                    "runner",
                    "thinking",
                    "assistant",
                    "tool",
                    "result",
                    "event:mystery_event",
                    "usage",
                    "runner",
                ],
            )
            self.assertEqual(kinds.count("stderr"), 1)
            lines = [line for _kind, line in rendered]
            self.assertIn("thinking: weighing options", lines)
            self.assertIn("assistant: the assistant answer", lines)
            self.assertIn("tool: bash ls", lines)
            self.assertIn("result: bash file-a file-b", lines)
            self.assertIn("stderr: engine stderr line", lines)
            unknown = [line for line in lines if line.startswith("event:mystery_event: ")]
            self.assertIn('"detail": "unlabelled"', unknown[0])
            self.assertIn("usage: tokens in=3 out=4 cost=$0.250000", lines)
            self.assertIn("stage=discovery item=item-kinds run=run-kinds model=m1", lines[0])
            self.assertIn("prompt_chars=", lines[0])
            self.assertIn("exit=0", lines[-1])
            self.assertIn("turns=1", lines[-1])
            self.assertIn("cost=$0.250000", lines[-1])

    def test_oversized_event_is_marked_and_full_bytes_stay_in_the_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            huge = "z" * 5000
            events = [
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": huge}],
                    },
                },
                {
                    "type": "result",
                    "text": json.dumps({"candidates": []}),
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.0},
                },
            ]
            fake_omp = _write_fake_omp(
                root / "omp",
                "\n".join(
                    f"printf '%s\\n' {shlex.quote(json.dumps(ev))}" for ev in events
                )
                + "\nexit 0",
            )
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "discovery", context_block="{}", cwd=root, transcript_dir=root / "t", run_id="huge"
            )
            self.assertTrue(res.ok, res.error_detail)
            artifact = Path(res.transcript_path).read_text(encoding="utf-8")
            self.assertIn(huge, artifact)  # the artifact keeps every byte
            rendered = [
                line
                for raw_line in artifact.splitlines()
                for _kind, line in (render_omp_event(raw_line) or [])
            ]
            marked = [line for line in rendered if line.startswith("assistant: ")]
            self.assertEqual(len(marked), 1)
            self.assertTrue(marked[0].endswith("[truncated 3800 bytes]"), marked[0][:80])

    def test_stage_progress_events_are_capped_with_a_pointer(self) -> None:
        from types import SimpleNamespace

        from autofactory.models import Stage
        from autofactory.pipeline import PROGRESS_BUDGET_CHARS, stage_run_progress

        class Db:
            def __init__(self) -> None:
                self.lines: list[str] = []

            def append_event(self, entity_type, entity_id, event_type, *, actor, payload):
                self.lines.append(payload["line"])

        run = SimpleNamespace(
            id="run-cap",
            stage=Stage.DISCOVERY,
            item_id="item-cap",
            log_path="/tmp/omp-discovery-run-cap.jsonl",
        )
        db = Db()
        emit = stage_run_progress(db, run)
        for index in range(PROGRESS_BUDGET_CHARS // 1200 + 5):
            emit(json.dumps({"type": "message", "text": "y" * 1180 + str(index)}))
        capped = db.lines[-1]
        self.assertIn(f"progress capped at {PROGRESS_BUDGET_CHARS} chars", capped)
        self.assertIn("/tmp/omp-discovery-run-cap.jsonl", capped)
        kept = db.lines[:-1]
        self.assertGreater(len(kept), 100)
        self.assertLessEqual(sum(len(line) for line in kept), PROGRESS_BUDGET_CHARS)
        self.assertTrue(all(len(line) < 2000 for line in kept))

    def test_trailing_second_object_does_not_poison_the_payload(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ev_line = json.dumps(
                {
                    "type": "result",
                    "text": '{"candidates": []}\n{"noise": true}',
                    "usage": {"input_tokens": 1, "output_tokens": 1, "cost_usd": 0.001},
                }
            )
            fake_omp = _write_fake_omp(root / "omp", f"printf '%s\\n' '{ev_line}'\nexit 0")
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "discovery", context_block="{}", cwd=root, transcript_dir=root / "t", run_id="tail"
            )
            self.assertTrue(res.ok, res.error_detail)
            self.assertEqual(res.payload["candidates"], [])

    def test_wall_clock_turn_resumes_once_for_the_final_json(self) -> None:
        """Observed shape: at --max-time omp exits 1 with only an empty aborted message.

        Before the finish turn this exact stream produced ``nonzero_exit`` (or
        ``empty_response`` on exit 0) with no payload; the resumed, tool-free turn
        turns the evidence already in the session into the stage's JSON object.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            args_file = root / "args.txt"
            first_prompt = root / "first-prompt.txt"
            finish_prompt = root / "finish-prompt.txt"
            session_id = "01a24aab-8656-708d-bafa-3865a1dadb82"
            payload = {
                "action": "dispatch",
                "next_stage": "researching",
                "plan": "read the queue row",
                "acceptance": ["row cites evidence"],
                "reason": "concrete next action",
            }
            first = [
                json.dumps({"type": "session", "version": 3, "id": session_id, "cwd": str(root)}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [],
                            "stopReason": "aborted",
                            "usage": {"input": 0, "output": 0, "cost": {"total": 0.0}},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "turn_end",
                        "message": {"role": "assistant", "content": [], "stopReason": "aborted"},
                    }
                ),
                "Error: --max-time reached before the run ended; any running jobs were cancelled.",
            ]
            finish = [
                json.dumps({"type": "session", "version": 3, "id": session_id, "cwd": str(root)}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": json.dumps(payload)}],
                            "stopReason": "stop",
                            "usage": {"input": 1000, "output": 200, "cost": {"total": 0.01}},
                        },
                    }
                ),
            ]
            fake_omp = _write_fake_omp(
                root / "fake-omp",
                f'for a in "$@"; do printf \'%s\\n\' "$a" >> "{args_file}"; done\n'
                f'printf \'%s\\n\' "---" >> "{args_file}"\n'
                "case \"$*\" in\n"
                f"  *--resume*) cat > {shlex.quote(str(finish_prompt))}; printf '%s\\n' "
                + " ".join(shlex.quote(ev) for ev in finish)
                + " ; exit 0 ;;\n"
                "esac\n"
                f"cat > {shlex.quote(str(first_prompt))}\n"
                f"printf '%s\\n' " + " ".join(shlex.quote(ev) for ev in first) + "\n"
                "exit 1",
            )
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "backlog", context_block='{"item": "x"}', cwd=root, transcript_dir=root / "tr", run_id="r1"
            )
            self.assertTrue(res.ok, res.error_detail)
            self.assertEqual(res.payload["plan"], "read the queue row")
            self.assertAlmostEqual(res.cost_usd, 0.01)
            self.assertEqual((res.tokens_in, res.tokens_out), (1000, 200))
            transcript = Path(res.transcript_path).read_text(encoding="utf-8")
            self.assertIn("--max-time reached", transcript)
            self.assertIn("read the queue row", transcript)

            blocks = args_file.read_text(encoding="utf-8").split("---\n")
            self.assertEqual(blocks[-1], "")
            first_args, finish_args = blocks[0].splitlines(), blocks[1].splitlines()
            self.assertEqual(first_args[first_args.index("--max-time") + 1], "1800")
            self.assertIn("--resume", finish_args)
            self.assertIn(session_id, finish_args)
            self.assertEqual(finish_args[finish_args.index("--max-time") + 1], "180")
            self.assertIn("--no-tools", finish_args)
            self.assertEqual(finish_args[finish_args.index("--tools") + 1], "")
            # Each turn's prompt arrives on stdin, never in its argv.
            self.assertIn("You have 1800 seconds", first_prompt.read_text(encoding="utf-8"))
            self.assertIn("wall-clock limit", finish_prompt.read_text(encoding="utf-8"))
            self.assertFalse(
                any("wall-clock limit" in arg or "You have 1800" in arg for arg in first_args + finish_args)
            )

    def test_empty_turn_without_a_session_is_an_empty_response(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            args_file = root / "args.txt"
            fake_omp = _write_fake_omp(
                root / "fake-omp",
                f'for a in "$@"; do printf \'%s\\n\' "$a" >> "{args_file}"; done\n'
                f'printf \'%s\\n\' "---" >> "{args_file}"\n'
                "printf '%s\\n' '{\"type\":\"notice\",\"level\":\"warning\",\"message\":\"no session\"}'\n"
                "exit 0",
            )
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "backlog", context_block="{}", cwd=root, transcript_dir=root / "tr", run_id="r2"
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error_class, "empty_response")
            self.assertIn("empty assistant response", res.error_detail)
            # No session event means no finish turn can be attempted.
            self.assertEqual(args_file.read_text(encoding="utf-8").count("---"), 1)

    def test_payload_with_a_raw_newline_inside_a_string_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # The model left an unescaped newline inside "plan"; strict JSON rejects it.
            raw = (
                '{\n  "action": "dispatch",\n  "next_stage": "researching",\n'
                '  "plan": "one\ntwo",\n  "acceptance": ["a"],\n  "reason": "r"\n}'
            )
            with self.assertRaises(ValueError):
                json.loads(raw)
            ev_line = json.dumps({"type": "result", "text": raw})
            fake_omp = _write_fake_omp(root / "fake-omp", f"printf '%s\\n' {shlex.quote(ev_line)}\nexit 0")
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "backlog", context_block="{}", cwd=root, transcript_dir=root / "tr", run_id="r3"
            )
            self.assertTrue(res.ok, res.error_detail)
            self.assertEqual(res.payload["plan"], "one\ntwo")

    def test_usage_is_summed_from_assistant_messages(self) -> None:
        def message(text: str, tokens_in: int, tokens_out: int, cost: float) -> str:
            return json.dumps(
                {
                    "type": "message_end",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": text}],
                        "usage": {
                            "input": tokens_in,
                            "output": tokens_out,
                            "reasoningTokens": 1,
                            "cost": {"total": cost},
                        },
                    },
                }
            )

        duplicate = json.dumps(
            {
                "type": "turn_end",
                "message": {"role": "assistant", "content": [], "usage": {"input": 100, "output": 20}},
            }
        )
        stdout = "\n".join([message('{"a": 1}', 100, 20, 0.01), duplicate, message('{"b": 2}', 50, 5, 0.002)])
        text, cost, tokens_in, tokens_out, *_ = parse_omp_json_stream(stdout)
        self.assertEqual(text, '{"b": 2}')
        self.assertAlmostEqual(cost, 0.012)
        self.assertEqual((tokens_in, tokens_out), (150, 25))

    def test_error_detail_omits_tool_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            events = [
                json.dumps({"type": "session", "version": 3, "id": "01a24aab-0000-0000-0000-000000000001"}),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {"role": "assistant", "content": [], "stopReason": "aborted"},
                    }
                ),
                json.dumps(
                    {
                        "type": "message_end",
                        "message": {
                            "role": "toolResult",
                            "content": [{"type": "text", "text": "SECRET-TOKEN-123"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "turn_end",
                        "message": {"role": "assistant", "content": [], "stopReason": "aborted"},
                    }
                ),
            ]
            fake_omp = _write_fake_omp(
                root / "fake-omp",
                f"printf '%s\\n' " + " ".join(shlex.quote(ev) for ev in events) + "\nexit 0",
            )
            res = OmpRunner(omp_bin=str(fake_omp)).run_stage(
                "backlog", context_block="{}", cwd=root, transcript_dir=root / "tr", run_id="r4"
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error_class, "empty_response")
            self.assertIn("aborted", res.error_detail)
            self.assertNotIn("SECRET-TOKEN-123", res.error_detail)

    def test_discovery_accepts_a_runtime_candidate_without_a_model_repo(self) -> None:
        runtime = {
            "title": "Hyperflare Inference v0.7.2",
            "kind": "runtime",
            "model_repo": "",
            "rationale": "GB10-native runtime release",
            "source_urls": ["https://github.com/NVIDIA/hyperflare-inference/releases"],
        }
        payload = {"candidates": [runtime]}
        self.assertEqual(validate_stage_payload("discovery", payload), payload)

        with self.assertRaises(OmpSchemaError) as raised:
            validate_stage_payload("discovery", {"candidates": [{**runtime, "source_urls": []}]})
        self.assertIn("candidates[0]", str(raised.exception))

        model = {**runtime, "kind": "model", "title": "Fresh Model"}
        with self.assertRaises(OmpSchemaError) as raised:
            validate_stage_payload("discovery", {"candidates": [model]})
        self.assertIn("candidates[0]", str(raised.exception))

    def test_discovery_prompt_names_the_runtime_identity_fallback(self) -> None:
        prompt = (
            Path(__file__).resolve().parents[1] / "autofactory" / "prompts" / "discovery.md"
        ).read_text(encoding="utf-8")
        self.assertIn("runtime release has no model repo", prompt)
        self.assertIn("first URL is the candidate's identity", prompt)

    def test_fit_schema_enforces_tp_times_pp_equals_node_cost(self) -> None:
        payload = {
            "fit": "yes",
            "target_lane": "qwen4",
            "node_cost": 3,
            "tp": 3,
            "pp": 1,
            "memory_risky": False,
            "license_status": "permissive",
            "estimate_h": 1.0,
            "needs_download": False,
            "needs_container_build": False,
            "proposed_runtime": "sglang",
            "rationale": "three-node shape",
        }
        self.assertEqual(validate_stage_payload("fit", payload)["node_cost"], 3)
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload("fit", {**payload, "tp": 1, "pp": 1})

        text, cost, ti, to, *_ = parse_omp_json_stream(
            '{"type":"message","content":"{\\"ok\\":true}","usage":{"input_tokens":10,"output_tokens":5,"cost_usd":0.01}}\n'
        )
        self.assertEqual(text, '{"ok":true}')
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual((ti, to), (10, 5))

    def test_fit_needs_build_requires_a_structured_container_build(self) -> None:
        block = {
            "package": "littlecedar-vllm",
            "dockerfile": "recipes/explore/Dockerfile.kolibri1-llamacpp",
            "tag": "xing4.1-0.33.0-xing41",
            "recipe_path": "recipes/explore/zz-xing4.1-preview-nvfp4-vllm-tp2.yaml",
            "context": ".",
            "build_args": {},
        }
        payload = {
            "fit": "yes",
            "target_lane": "explore",
            "node_cost": 2,
            "tp": 2,
            "pp": 1,
            "memory_risky": False,
            "license_status": "permissive",
            "estimate_h": 5.0,
            "needs_download": True,
            "needs_container_build": True,
            "proposed_runtime": "vllm",
            "rationale": "vendor runtime overlay",
        }
        # A needs-build verdict without the block is refused, not parked later.
        with self.assertRaises(OmpSchemaError) as raised:
            validate_stage_payload("fit", payload)
        self.assertIn("container_build", str(raised.exception))
        for key in ("package", "dockerfile", "tag", "recipe_path"):
            broken = {**payload, "container_build": {**block, key: ""}}
            with self.assertRaises(OmpSchemaError):
                validate_stage_payload("fit", broken)
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "fit", {**payload, "container_build": {**block, "build_args": ["A=1"]}}
            )
        with self.assertRaises(OmpSchemaError) as bad_package:
            validate_stage_payload(
                "fit", {**payload, "container_build": {**block, "package": "not a package!"}}
            )
        self.assertIn("bare package name", str(bad_package.exception))
        self.assertIn("not a package!", str(bad_package.exception))
        for bad_ref in ("ghcr.io/org/Foo", "ghcr.io/org/a/b"):
            with self.assertRaises(OmpSchemaError):
                validate_stage_payload(
                    "fit", {**payload, "container_build": {**block, "package": bad_ref}}
                )
        accepted = validate_stage_payload("fit", {**payload, "container_build": block})
        self.assertEqual(accepted["container_build"], block)
        full_ref = {**block, "package": "ghcr.io/littlecedar/littlecedar-llamacpp"}
        accepted_ref = validate_stage_payload("fit", {**payload, "container_build": full_ref})
        self.assertEqual(accepted_ref["container_build"]["package"], full_ref["package"])
        # A no-build verdict ignores the block entirely (even a malformed one).
        ignored = validate_stage_payload(
            "fit",
            {**payload, "needs_container_build": False, "container_build": {"bogus": True}},
        )
        self.assertEqual(ignored["container_build"], {"bogus": True})

    def test_troubleshooting_validator_enforces_action_contract(self) -> None:
        base = {"reason": "transient ssh", "confidence": "medium"}
        self.assertEqual(
            validate_stage_payload("troubleshooting", {**base, "action": "retry"})["action"],
            "retry",
        )
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "troubleshooting",
                {**base, "action": "retry", "target_stage": "fit_assessment"},
            )
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "troubleshooting",
                {
                    **base,
                    "action": "retry",
                    "edits": [{"path": "recipes/a.yaml", "find": "x", "replace": "y"}],
                },
            )

        edit = {"path": "recipes/a.yaml", "find": "model_revision: old", "replace": "model_revision: new"}
        reassess = validate_stage_payload(
            "troubleshooting",
            {**base, "action": "reassess", "target_stage": "pre_production", "edits": [edit]},
        )
        self.assertEqual(reassess["target_stage"], "pre_production")
        self.assertEqual(len(reassess["edits"]), 1)
        self.assertEqual(reassess["retry_scope"], "stage")
        for bad in (
            {**base, "action": "reassess", "target_stage": "pre_production", "edits": []},
            {**base, "action": "reassess", "target_stage": "inclusion_assessment", "edits": [edit]},
            {**base, "action": "reassess", "target_stage": "pre_production",
             "edits": [{"path": "/etc/passwd", "find": "x", "replace": "y"}]},
            {**base, "action": "reassess", "target_stage": "pre_production",
             "edits": [{"path": "../outside.yaml", "find": "x", "replace": "y"}]},
            {**base, "action": "reassess", "target_stage": "pre_production",
             "edits": [{"path": "recipes/a.yaml", "find": "", "replace": "y"}]},
            {**base, "action": "reassess", "target_stage": "pre_production",
             "edits": [edit] * 6},
        ):
            with self.assertRaises(OmpSchemaError):
                validate_stage_payload("troubleshooting", bad)
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "troubleshooting", {**base, "action": "escalate", "edits": [edit]}
            )
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "troubleshooting", {**base, "action": "retry", "unexpected": True}
            )
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "troubleshooting", {"action": "retry", "reason": "x", "confidence": "certain"}
            )
        self.assertEqual(
            validate_stage_payload(
                "troubleshooting", {**base, "action": "escalate", "confidence": "high"}
            )["action"],
            "escalate",
        )

    def test_troubleshooting_reason_cap_admits_a_long_diagnosis(self) -> None:
        reason = "x" * 1500
        validated = validate_stage_payload(
            "troubleshooting", {"action": "retry", "reason": reason, "confidence": "high"}
        )
        self.assertEqual(validated["reason"], reason)
        with self.assertRaises(OmpSchemaError):
            validate_stage_payload(
                "troubleshooting",
                {"action": "retry", "reason": "x" * 2001, "confidence": "high"},
            )


    def test_watch_validator_refuses_anything_outside_the_contract(self) -> None:
        good = {
            "finding_key": "0123456789ab",
            "action": "requeue_item",
            "reason": "no open gate and no open run",
            "evidence_keys": ["age_s"],
            "confidence": "high",
        }
        self.assertEqual(validate_stage_payload("watch", good), good)
        refused = [
            {**good, "action": "delete_item"},
            {**good, "action": "decline", "reason": ""},
            {**good, "reason": "x" * 501},
            {**good, "finding_key": "not-a-key"},
            {**good, "confidence": "certain"},
            {**good, "evidence_keys": "age_s"},
            {**good, "evidence_keys": [""]},
            {**good, "prose": "outside the object"},
        ]
        for payload in refused:
            with self.assertRaises(OmpSchemaError, msg=str(payload)):
                validate_stage_payload("watch", payload)
        decline = {
            "finding_key": "0123456789ab",
            "action": "decline",
            "reason": "needs a human",
            "evidence_keys": [],
            "confidence": "low",
        }
        self.assertEqual(validate_stage_payload("watch", decline)["action"], "decline")

    def test_discovery_review_validator_enforces_the_verdict_contract(self) -> None:
        accepted = {
            "verdict": "accepted",
            "reason": "card and recipe both checked",
            "rationale": "fits one node at 4-bit",
            "existing_recipe": "recipes/sglang/qwen3-32b.yaml",
            "why_not_duplicate": "new fp4 quant",
            "evidence": ["https://huggingface.co/org/model", "recipes/sglang/qwen3-32b.yaml"],
        }
        self.assertEqual(validate_stage_payload("discovery_review", accepted), accepted)
        rejected = {
            "verdict": "rejected",
            "reason": "only a retired attic arm covers it",
            "evidence": ["attic/x.yaml"],
        }
        self.assertEqual(validate_stage_payload("discovery_review", rejected)["verdict"], "rejected")
        refused = [
            {**accepted, "verdict": "maybe"},
            {**accepted, "prose": "outside the object"},
            {**accepted, "evidence": []},
            {**accepted, "evidence": ["x"] * 9},
            {**accepted, "evidence": [""]},
            {**accepted, "reason": ""},
            {**accepted, "reason": "x" * 2001},
            {**accepted, "rationale": ""},
            {**accepted, "rationale": "x" * 4001},
            {**accepted, "existing_recipe": "x" * 401},
            {**accepted, "why_not_duplicate": ""},
            {**accepted, "existing_recipe": "", "why_not_duplicate": "orphan claim"},
            {**rejected, "evidence": [""]},
        ]
        for payload in refused:
            with self.assertRaises(OmpSchemaError, msg=str(payload)):
                validate_stage_payload("discovery_review", payload)
        cleared = {
            "verdict": "accepted",
            "reason": "nothing live covers it",
            "rationale": "new family",
            "existing_recipe": "",
            "why_not_duplicate": "",
            "evidence": ["https://huggingface.co/org/model"],
        }
        self.assertEqual(
            validate_stage_payload("discovery_review", cleared)["existing_recipe"], ""
        )


if __name__ == "__main__":
    unittest.main()
