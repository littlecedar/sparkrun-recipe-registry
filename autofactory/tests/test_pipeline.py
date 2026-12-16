"""Unit tests and negative controls for all five pipeline stages."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error

from autofactory import gates
from autofactory.autonomy import GATE_BYPASS_EVENT
from autofactory.db import FactoryDB
from autofactory.executor import (
    ExecutionResult,
    ReadyContext,
    StagedBundle,
    parse_recipe_meta,
)
from autofactory.fleet import PortConflict
from autofactory.leases import LeaseManager
from autofactory.models import (
    AssetAcquisitionError,
    ConflictError,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LicenseStatus,
    RunnerKind,
    Stage,
)
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.discovery import run_discovery_sweep
from autofactory.pipeline.fit import (
    HFCheckpointInfo,
    _hf_requires_remote_code,
    _hf_tool_call_parser,
    default_hf_inspector,
    run_fit_stage,
)
from autofactory.pipeline.inclusion import (
    apply_inclusion_decision,
    insert_root_index_row,
    run_inclusion_assessment,
)
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult, _split_payload_mods, run_preprod_stage
from autofactory.ssh import SSHResult
from autofactory.workspace import WorkspaceError, ensure_model_revision
from tests.support import FakeSSHTransport, make_test_fleet_config
from tests.test_workspace import _git, _init_bare_and_source, _write_fake_gh, _write_fake_sparkrun


def _beegfs_snapshot_handler(status: str, *, detail: str = ""):
    """Answer the BeeGFS snapshot probe with a canned verdict."""
    payload = json.dumps({"status": status, "detail": detail})

    def _handle(node, cmd: str, stdin: str | None):
        if cmd == "sh -s" and stdin and "du -sbL" in stdin:
            return SSHResult(node.host, cmd, 0, payload, "")
        return None

    return _handle


def _make_scripted_omp(
    path: Path,
    response_obj: dict,
    *,
    write_recipe: tuple[str, str] | None = None,
    write_files: tuple[tuple[str, str], ...] = (),
) -> Path:
    ev = json.dumps({"type": "result", "text": json.dumps(response_obj), "usage": {"input_tokens": 50, "output_tokens": 25, "cost_usd": 0.01}})
    write_snippet = ""
    for rel, body in (*((write_recipe,) if write_recipe else ()), *write_files):
        write_snippet += (
            f'mkdir -p "$(dirname "{rel}")"\n'
            f"cat <<'EOF' > \"{rel}\"\n{body}\nEOF\n"
        )
    path.write_text(
        "#!/bin/sh\n"
        + write_snippet
        + f"printf '%s\\n' '{ev}'\nexit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


class PreprodSplitPayloadModsTests(unittest.TestCase):
    """A payload mod entry maps onto the declared directory sparkrun mounts."""

    DECLARED = ("recipes/qwen4/mods/patch",)

    def test_preprod_payload_mod_exact_directory_is_accepted(self) -> None:
        self.assertEqual(
            _split_payload_mods(self.DECLARED, self.DECLARED),
            (self.DECLARED, ()),
        )

    def test_preprod_payload_mod_file_beneath_declared_directory(self) -> None:
        accepted, phantom = _split_payload_mods(
            (
                "recipes/qwen4/mods/patch/run.sh",
                "recipes/qwen4/mods/patch/serve.py",
                "recipes/qwen4/mods/patch",
            ),
            self.DECLARED,
        )
        self.assertEqual(accepted, self.DECLARED)
        self.assertEqual(phantom, ())

    def test_preprod_payload_mod_unrelated_file_is_phantom(self) -> None:
        accepted, phantom = _split_payload_mods(
            ("recipes/qwen4/mods/ghost/run.sh",), self.DECLARED
        )
        self.assertEqual(accepted, ())
        self.assertEqual(phantom, ("recipes/qwen4/mods/ghost/run.sh",))

    def test_preprod_payload_mod_traversal_is_phantom(self) -> None:
        for raw in (
            "recipes/qwen4/mods/patch/../../other/run.sh",
            "../recipes/qwen4/mods/patch/run.sh",
            "/recipes/qwen4/mods/patch",
        ):
            with self.subTest(raw=raw):
                accepted, phantom = _split_payload_mods((raw,), self.DECLARED)
                self.assertEqual(accepted, ())
                self.assertEqual(len(phantom), 1)


class EnsureModelRevisionTests(unittest.TestCase):
    """The item spec owns the SHA; a model transcription typo is repaired, not retried."""

    SHORT = "e45bb9529f2e6c3f4c2c91926a3e1619f296d"
    FULL = "e45bb9529f2e6c3f4c2c91984926a3e1619f296d"

    def test_rewrites_the_37_char_transcription_and_is_idempotent(self) -> None:
        self.assertEqual(len(self.SHORT), 37)
        self.assertEqual(len(self.FULL), 40)
        body = f"model: Qwen/Qwen4-35B-A3B\nmodel_revision: {self.SHORT}\nruntime: vllm\n"
        fixed = ensure_model_revision(body, self.FULL)
        self.assertEqual(
            fixed,
            f"model: Qwen/Qwen4-35B-A3B\nmodel_revision: {self.FULL}\nruntime: vllm\n",
        )
        self.assertEqual(ensure_model_revision(fixed, self.FULL), fixed)

    def test_inserts_after_top_level_model_without_touching_nested_keys(self) -> None:
        nested = "f" * 40
        body = (
            "model: org/model\n"
            "metadata:\n"
            f"  model_revision: {nested}\n"
            "defaults:\n"
            f"  model_revision: {nested}\n"
        )
        fixed = ensure_model_revision(body, self.FULL)
        self.assertTrue(
            fixed.startswith(f"model: org/model\nmodel_revision: {self.FULL}\n"), fixed
        )
        self.assertEqual(fixed.count(nested), 2)

    def test_rewrites_the_top_level_key_only_and_leaves_the_nested_mirror(self) -> None:
        nested = "f" * 40
        body = (
            "model: org/model\n"
            f"model_revision: {nested}\n"
            "defaults:\n"
            f"  model_revision: {nested}\n"
        )
        self.assertEqual(
            ensure_model_revision(body, self.FULL),
            "model: org/model\n"
            f"model_revision: {self.FULL}\n"
            "defaults:\n"
            f"  model_revision: {nested}\n",
        )

    def test_empty_expected_is_a_no_op(self) -> None:
        body = f"model: org/model\nmodel_revision: {self.SHORT}\n"
        self.assertEqual(ensure_model_revision(body, ""), body)


class PipelineStagesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def test_discovery_deduplicates_against_repo_and_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "qwen4").mkdir(parents=True)
            (root / "recipes" / "qwen4" / "existing.yaml").write_text("model: org/already-shipped\n", encoding="utf-8")
            self.db.create_item(kind=ItemKind.MODEL, title="In DB", model_repo="org/in-db")

            omp_bin = _make_scripted_omp(
                root / "omp-disc",
                {
                    "candidates": [
                        {"title": "Dup Repo", "kind": "model", "model_repo": "org/already-shipped", "rationale": "dup"},
                        {"title": "Dup DB", "kind": "model", "model_repo": "org/in-db", "rationale": "dup"},
                        {
                            "title": "Fresh Model",
                            "kind": "model",
                            "model_repo": "org/fresh-nvfp4",
                            "rationale": "NVFP4 weights fit one DGX Spark",
                            "source_urls": ["https://huggingface.co/org/fresh-nvfp4"],
                            "license": "apache-2.0",
                        },
                    ]
                },
            )
            lines: list[str] = []
            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-1",
                on_progress=lines.append,
            )
            self.assertTrue(res.ok)
            self.assertEqual(len(res.discovered), 1)
            self.assertEqual(res.discovered[0].model_repo, "org/fresh-nvfp4")
            self.assertEqual(res.discovered[0].stage, Stage.INTAKE_NEW)
            self.assertEqual(res.discovered[0].status, ItemStatus.QUEUED)
            self.assertEqual(len(res.skipped_duplicates), 2)
            self.assertTrue(any("candidate accepted: Fresh Model" in line for line in lines), lines)
            self.assertTrue(any("screened out: org/already-shipped (already_published:" in line for line in lines), lines)
            # Discovery candidates wait on their own page; they never become approval gates.
            self.assertEqual(self.db.list_gates(), [])

            # Negative control: a raising progress listener never aborts the sweep.
            def _boom(_line: str) -> None:
                raise RuntimeError("listener exploded")

            res2 = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t2",
                run_id="disc-2",
                on_progress=_boom,
            )
            self.assertTrue(res2.ok)

    def test_a_refused_key_is_never_reoffered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes").mkdir()
            self.db.record_discovery_refusal("org/refused", reason="low_confidence")
            omp_bin = _make_scripted_omp(
                root / "omp-refused",
                {
                    "candidates": [
                        {
                            "title": "Again",
                            "kind": "model",
                            "model_repo": "org/refused",
                            "rationale": "retry",
                        }
                    ]
                },
            )

            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-refused",
            )

            self.assertTrue(res.ok)
            self.assertEqual(res.discovered, ())
            self.assertEqual([row.reason for row in res.screen_report], ["previously_refused"])

    def test_discovery_lands_a_repo_less_runtime_keyed_by_its_first_url(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            runtime = {
                "title": "Hyperflare Inference v0.7.2",
                "kind": "runtime",
                "model_repo": "",
                "rationale": "GB10-native runtime release",
                "source_urls": [
                    "https://github.com/NVIDIA/hyperflare-inference/releases",
                    "https://example.com/mirror",
                ],
            }
            omp_bin = _make_scripted_omp(root / "omp-disc", {"candidates": [runtime]})
            lines: list[str] = []
            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-runtime",
                on_progress=lines.append,
            )
            self.assertTrue(res.ok)
            self.assertEqual(len(res.discovered), 1)
            item = res.discovered[0]
            self.assertEqual(item.model_repo, "")
            self.assertEqual(item.spec["source_urls"], runtime["source_urls"])
            self.assertTrue(
                any(runtime["source_urls"][0].lower() in line for line in lines), lines
            )

            res2 = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t2",
                run_id="disc-runtime-2",
            )
            self.assertEqual(len(res2.discovered), 0)
            self.assertEqual(len(res2.skipped_duplicates), 1)
            self.assertIn(runtime["source_urls"][0].lower(), res2.skipped_duplicates)

    def test_discovery_skips_a_repo_less_runtime_already_on_a_db_item(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            url = "https://github.com/NVIDIA/hyperflare-inference/releases"
            self.db.create_item(
                kind=ItemKind("runtime"),
                title="Known runtime",
                model_repo="",
                spec={"source_urls": [url]},
            )
            runtime = {
                "title": "Hyperflare Inference v0.7.2",
                "kind": "runtime",
                "model_repo": "",
                "rationale": "GB10-native runtime release",
                "source_urls": [url],
            }
            omp_bin = _make_scripted_omp(root / "omp-disc", {"candidates": [runtime]})
            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-db-runtime",
            )
            self.assertTrue(res.ok)
            self.assertEqual(len(res.discovered), 0)
            self.assertIn(url.lower(), res.skipped_duplicates)

    def test_discovery_suppresses_a_model_that_already_ships(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "qwen4").mkdir(parents=True)
            (root / "recipes" / "qwen4" / "shipped.yaml").write_text(
                "model: Qwen/Qwen4-35B-A3B\n", encoding="utf-8"
            )
            candidate = {
                "title": "Qwen4 35B A3B",
                "kind": "model",
                "model_repo": "Qwen/Qwen4-35B-A3B",
                "model_revision": "",
                "rationale": "NVFP4 weights of the shipped model",
                "source_urls": ["https://huggingface.co/Qwen/Qwen4-35B-A3B"],
                "license": "apache-2.0",
                "quantization": "nvfp4",
            }
            omp_bin = _make_scripted_omp(root / "omp-disc", {"candidates": [candidate]})
            lines: list[str] = []
            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-shipped",
                on_progress=lines.append,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.discovered, ())
            self.assertEqual(res.skipped_duplicates, ("qwen/qwen4-35b-a3b",))
            self.assertTrue(
                any(
                    "screened out: Qwen/Qwen4-35B-A3B (already_published: "
                    "live recipe: recipes/qwen4/shipped.yaml)" in line
                    for line in lines
                ),
                lines,
            )

            # Mutation control: without the shipped-tree scan the same candidate lands.
            with mock.patch(
                "autofactory.pipeline.discovery.scan_recipe_arms", return_value=[]
            ):
                mutated = run_discovery_sweep(
                    self.db,
                    OmpRunner(omp_bin=str(omp_bin)),
                    repo_dir=root,
                    transcript_dir=root / "t2",
                    run_id="disc-shipped-mutation",
                )
            self.assertEqual(len(mutated.discovered), 1)

    def test_discovery_rejects_an_archived_only_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "attic" / "old").mkdir(parents=True)
            (root / "attic" / "old" / "retired.yaml").write_text(
                "model: org/retired-model\n", encoding="utf-8"
            )
            candidate = {
                "title": "Retired Model",
                "kind": "model",
                "model_repo": "org/retired-model",
                "model_revision": "",
                "rationale": "NVFP4 weights fit one DGX Spark",
                "source_urls": ["https://huggingface.co/org/retired-model"],
                "license": "apache-2.0",
            }
            omp_bin = _make_scripted_omp(root / "omp-disc", {"candidates": [candidate]})
            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-archived",
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.discovered, ())
            self.assertEqual(res.screen_report[0].reason, "deprecated_attic")
            self.assertIn("attic/old/retired.yaml", res.screen_report[0].detail)
            self.assertEqual(self.db.list_items(include_dismissed=True), [])

    def test_discovery_lands_a_new_quant_with_existing_recipe_and_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "qwen4").mkdir(parents=True)
            (root / "recipes" / "qwen4" / "shipped.yaml").write_text(
                "model: Qwen/Qwen4-35B-A3B\n", encoding="utf-8"
            )
            justified = {
                "title": "Qwen4 35B A3B NVFP4",
                "kind": "model",
                "model_repo": "org/Qwen4-35B-A3B-NVFP4",
                "model_revision": "",
                "quantization": "nvfp4",
                "why_not_duplicate": "NVFP4 quantization; the shipped arm is BF16.",
                "rationale": "NVFP4 weights fit one DGX Spark",
                "source_urls": ["https://huggingface.co/org/Qwen4-35B-A3B-NVFP4"],
                "license": "apache-2.0",
            }
            bare = {
                "title": "Qwen4 35B A3B NVFP4 (mirror)",
                "kind": "model",
                "model_repo": "mirror/Qwen4-35B-A3B-NVFP4",
                "model_revision": "",
                "rationale": "no reason given",
            }
            omp_bin = _make_scripted_omp(
                root / "omp-disc", {"candidates": [justified, bare]}
            )
            lines: list[str] = []
            res = run_discovery_sweep(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                repo_dir=root,
                transcript_dir=root / "t",
                run_id="disc-new-quant",
                on_progress=lines.append,
            )
            self.assertTrue(res.ok)
            self.assertEqual(len(res.discovered), 1)
            item = res.discovered[0]
            self.assertEqual(item.spec["existing_recipe"], "recipes/qwen4/shipped.yaml")
            self.assertEqual(
                item.spec["why_not_duplicate"],
                "NVFP4 quantization; the shipped arm is BF16.",
            )
            self.assertEqual(res.skipped_duplicates, ("mirror/qwen4-35b-a3b-nvfp4",))
            self.assertTrue(
                any(
                    "already ships in recipes/qwen4/shipped.yaml" in line
                    for line in lines
                ),
                lines,
            )

    def test_fit_opens_license_unlock_and_records_verdict(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Gated Candidate",
            model_repo="org/gated-70b",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            omp_bin = _make_scripted_omp(
                root / "omp-fit",
                {
                    "fit": "yes",
                    "target_lane": "qwen4",
                    "node_cost": 2,
                    "tp": 2,
                    "pp": 1,
                    "memory_risky": False,
                    "license_status": "gated",
                    "license_notes": "Requires HF agreement",
                    "estimate_h": 1.5,
                    "needs_download": True,
                    "needs_container_build": False,
                    "proposed_runtime": "sglang",
                    "rationale": "Fits 2x Spark cleanly.",
                },
            )
            hf = HFCheckpointInfo(
                model_repo="org/gated-70b",
                revision="a" * 40,
                total_size_bytes=40 * (1024**3),
                gated=True,
                license_name="custom-gated",
                license_status=LicenseStatus.GATED,
            )
            res = run_fit_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=root,
                transcript_dir=root / "t",
                hf_inspector=lambda _r, _v: hf,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.item.status, ItemStatus.AWAITING_APPROVAL)
            gate_types = {g.gate_type for g in res.opened_gates}
            self.assertEqual(gate_types, {GateType.LICENSE_UNLOCK})
            license_gate = next(
                g for g in res.opened_gates if g.gate_type is GateType.LICENSE_UNLOCK
            )
            self.assertEqual(license_gate.details["decision_kind"], "license")
            events = [
                e
                for e in self.db.list_recent_events(entity_type="item", entity_id=item.id)
                if e.event_type == "fit.verdict"
            ]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["fit"], "yes")
            self.assertIn("org/gated-70b", license_gate.summary)
            self.assertEqual(license_gate.details["model_repo"], "org/gated-70b")
            self.assertEqual(license_gate.details["model_revision"], "a" * 40)
            self.assertEqual(
                license_gate.details["model_card_url"],
                "https://huggingface.co/org/gated-70b",
            )
            self.assertEqual(license_gate.details["license_name"], "custom-gated")
            self.assertEqual(license_gate.details["license_status"], "gated")
            self.assertEqual(
                license_gate.details["license_notes"], "Requires HF agreement"
            )

    def test_fit_inspector_empty_repo_returns_unknown_without_network(self) -> None:
        with mock.patch(
            "autofactory.pipeline.fit.urllib.request.urlopen",
            side_effect=AssertionError("no network call expected"),
        ):
            info = default_hf_inspector("", "")
        self.assertEqual(info.license_status, LicenseStatus.UNKNOWN)
        self.assertEqual(info.license_name, "unknown")
        self.assertIsNone(info.total_size_bytes)
        self.assertFalse(info.gated)
        self.assertIn("no Hugging Face repo", info.detail)

    def test_fit_inspector_non_object_response_fails_closed(self) -> None:
        class _FakeResponse:
            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *_exc) -> bool:
                return False

            def read(self) -> bytes:
                return b"[]"

        with mock.patch(
            "autofactory.pipeline.fit.urllib.request.urlopen", return_value=_FakeResponse()
        ):
            info = default_hf_inspector("org/legacy", "")
        self.assertEqual(info.license_status, LicenseStatus.UNKNOWN)
        self.assertIsNone(info.total_size_bytes)
        self.assertIn("list", info.detail)

    def test_hf_remote_code_detected_from_processor_auto_map(self) -> None:
        class _FakeResponse:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def read(self) -> bytes:
                return self._payload

        def fake_urlopen(req, timeout: float = 0.0):
            url = req.full_url
            if "org/custom" in url and url.endswith("/processor_config.json"):
                return _FakeResponse(
                    json.dumps({"auto_map": {"AutoProcessor": "processing_x.X"}}).encode()
                )
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)

        with mock.patch(
            "autofactory.pipeline.fit.urllib.request.urlopen", side_effect=fake_urlopen
        ):
            # Qwen4's shape: no auto_map in config.json, but the processor config carries it.
            self.assertTrue(_hf_requires_remote_code("org/custom", "abc", {}))
            self.assertFalse(_hf_requires_remote_code("org/plain", "abc", {}))
        # A model config that already declares auto_map needs no extra fetch.
        self.assertTrue(
            _hf_requires_remote_code("org/custom", "abc", {"auto_map": {"AutoConfig": "x.Y"}})
        )

    def test_hf_tool_call_parser_follows_the_chat_template(self) -> None:
        class _FakeResponse:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

            def read(self) -> bytes:
                return self._payload

        qwen4_template = (
            "If you choose to call a function, use exactly this format:\n"
            "<tool_call>\n<function={function-name}>\n<parameter={parameter-name}>\n"
        )
        # MiniCPM5's chat template: no <tool_call wrapper, just <function>/<param>.
        minicpm5_template = (
            "You may call tools when useful.\n"
            '<function name="get_weather"><param name="city">Beijing</param></function>\n'
        )

        def fake_urlopen(req, timeout: float = 0.0):
            url = req.full_url
            if "org/qwen4" in url and url.endswith("/tokenizer-compat/chat_template.jinja"):
                return _FakeResponse(qwen4_template.encode())
            if "org/minicpm5" in url and url.endswith("/tokenizer-compat/chat_template.jinja"):
                return _FakeResponse(minicpm5_template.encode())
            if "org/plain" in url:
                raise urllib.error.HTTPError(url, 404, "not found", {}, None)
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)

        with mock.patch(
            "autofactory.pipeline.fit.urllib.request.urlopen", side_effect=fake_urlopen
        ):
            # The template is the ground truth; the model type picks the parser.
            self.assertEqual(_hf_tool_call_parser("org/qwen4", "abc", "qwen4_moe"), "qwen4")
            # MiniCPM5 wraps calls in <function>/<param> and emits no <tool_call,
            # so the detector must not gate on that marker alone.
            self.assertEqual(
                _hf_tool_call_parser("org/minicpm5", "abc", "minicpm5_moe"), "minicpm5"
            )
            self.assertEqual(_hf_tool_call_parser("org/plain", "abc", "qwen4_moe"), "")

        def hermes_urlopen(req, timeout: float = 0.0):
            url = req.full_url
            if "org/hermes" in url and url.endswith("/tokenizer_config.json"):
                payload = {"chat_template": '<tool_call>\n{"name": "x", "arguments": {}}\n</tool_call>'}
                return _FakeResponse(json.dumps(payload).encode())
            raise urllib.error.HTTPError(url, 404, "not found", {}, None)

        with mock.patch(
            "autofactory.pipeline.fit.urllib.request.urlopen", side_effect=hermes_urlopen
        ):
            self.assertEqual(_hf_tool_call_parser("org/hermes", "abc", "qwen3_moe"), "hermes")

    def test_fit_model_less_item_records_verdict_and_advances(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Maintenance Sweep",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            omp_bin = _make_scripted_omp(
                root / "omp-fit",
                {
                    "fit": "yes",
                    "target_lane": "qwen4",
                    "node_cost": 1,
                    "tp": 1,
                    "pp": 1,
                    "memory_risky": False,
                    "license_status": "unknown",
                    "license_notes": "no checkpoint",
                    "estimate_h": 0.5,
                    "needs_download": False,
                    "needs_container_build": False,
                    "proposed_runtime": "sglang",
                    "rationale": "No weights involved.",
                },
            )
            res = run_fit_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=root,
                transcript_dir=root / "t",
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.opened_gates, ())
            updated = self.db.get_item(item.id)
            self.assertEqual((updated.stage, updated.status), (Stage.PRE_PRODUCTION, ItemStatus.QUEUED))
            verdicts = [
                e
                for e in self.db.list_recent_events(entity_type="item", entity_id=item.id)
                if e.event_type == "fit.verdict"
            ]
            self.assertEqual(len(verdicts), 1)
            self.assertEqual(verdicts[0].payload["fit"], "yes")

    def _fit_no_payload(self, rationale: str) -> dict:
        return {
            "fit": "no",
            "target_lane": "qwen4",
            "node_cost": 1,
            "tp": 1,
            "pp": 1,
            "memory_risky": False,
            "license_status": "unknown",
            "license_notes": "no checkpoint",
            "estimate_h": 0.5,
            "needs_download": False,
            "needs_container_build": False,
            "proposed_runtime": "sglang",
            "rationale": rationale,
        }

    def test_fit_repin_with_resolved_pin_is_not_retired(self) -> None:
        old_ref = "sglang:0.4.9" + "@sha256:" + "a" * 64
        new_ref = "sglang:0.5.1" + "@sha256:" + "b" * 64
        item = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Repin sglang image",
            spec={"repin": {
                "pin": {"field": "container", "from": old_ref, "to": new_ref},
                "trigger": {"kind": "improvement", "ref": "receipt", "reason": "paired win"},
            }},
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            omp_bin = _make_scripted_omp(
                root / "omp-fit",
                self._fit_no_payload("container-digest repin, not a new model candidate"),
            )
            res = run_fit_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=root,
                transcript_dir=root / "t",
            )
            self.assertTrue(res.ok)
            self.assertNotEqual(res.item.stage, Stage.RETIRED)
            self.assertEqual(res.item.stage, Stage.PRE_PRODUCTION)
            self.assertEqual(res.opened_gates, ())
            self.assertEqual(res.fit_verdict, "conditional")
            self.assertEqual(res.item.fit["repin_rule"], "resolved_pin")
            self.assertEqual(res.item.fit["agent_fit"], "no")
            self.assertEqual(res.item.node_cost, 1)
            self.assertEqual(res.item.tp, 1)
            self.assertEqual(res.item.pp, 1)

    def test_fit_non_repin_no_still_retires(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Maintenance Sweep",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            omp_bin = _make_scripted_omp(
                root / "omp-fit",
                self._fit_no_payload("not viable on GB10"),
            )
            res = run_fit_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=root,
                transcript_dir=root / "t",
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.item.stage, Stage.RETIRED)
            self.assertEqual(res.opened_gates, ())

    def _preprod_download_item(self, item_id: str, *, license_status: LicenseStatus = LicenseStatus.UNKNOWN):
        return self.db.create_item(
            item_id=item_id,
            kind=ItemKind.MODEL,
            title="Gated Download",
            model_repo="org/licensed",
            model_revision="b" * 40,
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            license_status=license_status,
            fit={
                "needs_download": True,
                "needs_container_build": False,
                "hf_checkpoint": {
                    "license_name": "custom-gated",
                    "license_status": license_status.value,
                },
            },
        )

    def _run_preprod_to_asset_approval(self, item, root: Path):
        checker = lambda _i: AssetCheckResult(True, False, "download")
        first = run_preprod_stage(
            self.db,
            mock.Mock(),
            item,
            source_repo=root / "src",
            workspaces_root=root / "ws",
            transcript_dir=root / "t",
            sparkrun_bin="sparkrun",
            asset_checker=checker,
        )
        self.assertTrue(first.ok)
        assert first.gate is not None
        self.db.resolve_gate(
            first.gate.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_status=ItemStatus.RUNNING,
        )
        return checker

    def test_preprod_download_authorization_failure_opens_license_gate(self) -> None:
        item = self._preprod_download_item("item-gated-download")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checker = self._run_preprod_to_asset_approval(item, root)
            current = self.db.get_item(item.id)
            assert current is not None

            def deny(_item, _info):
                raise AssetAcquisitionError(
                    "hf download failed on head (rc=255): 403 Client Error: Forbidden for url: "
                    "https://huggingface.co/org/licensed",
                    returncode=255,
                    detail=(
                        "hf download failed on head (rc=255): 403 Client Error: Forbidden for "
                        "url: https://huggingface.co/org/licensed?token=super-secret\n"
                        "HF_TOKEN=super-secret Authorization: Bearer super-secret"
                    ),
                )

            result = run_preprod_stage(
                self.db,
                mock.Mock(),
                current,
                source_repo=root / "src",
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin="sparkrun",
                asset_checker=checker,
                asset_acquirer=deny,
            )
        self.assertTrue(result.ok)
        assert result.gate is not None
        self.assertEqual(result.gate.gate_type, GateType.LICENSE_UNLOCK)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        details = result.gate.details
        self.assertEqual(details["signature"], "http-403")
        self.assertEqual(details["license_status"], "unknown")
        self.assertEqual(details["license_name"], "custom-gated")
        self.assertEqual(details["model_repo"], "org/licensed")
        self.assertEqual(details["model_revision"], "b" * 40)
        self.assertEqual(
            details["model_card_url"], "https://huggingface.co/org/licensed"
        )
        self.assertNotIn("super-secret", details["signature_detail"])
        self.assertNotIn("super-secret", details["license_notes"])
        self.assertIn("http-403", result.gate.summary)
        self.assertEqual(
            self.db.list_gates(item_id=item.id, gate_type=GateType.FAILURE_TRIAGE), []
        )

    def test_preprod_download_license_gate_reuses_pending_gate(self) -> None:
        item = self._preprod_download_item("item-reuse-license-gate")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checker = self._run_preprod_to_asset_approval(item, root)
            existing = self.db.open_gate(
                item.id,
                GateType.LICENSE_UNLOCK,
                "existing license gate",
                gate_id="gate-existing-license",
                actor="fit",
            )

            def deny(_item, _info):
                raise AssetAcquisitionError(
                    "hf download failed: 401 Client Error: Unauthorized for url: "
                    "https://huggingface.co/org/licensed",
                    returncode=255,
                    detail="hf download failed: 401 Client Error",
                )

            result = run_preprod_stage(
                self.db,
                mock.Mock(),
                self.db.get_item(item.id),
                source_repo=root / "src",
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin="sparkrun",
                asset_checker=checker,
                asset_acquirer=deny,
            )
        self.assertTrue(result.ok)
        self.assertEqual(result.gate.id, existing.id)
        self.assertEqual(
            len(self.db.list_gates(item_id=item.id, gate_type=GateType.LICENSE_UNLOCK)),
            1,
        )

    def test_preprod_non_license_download_failures_return_a_clean_triaged_result(self) -> None:
        cases = [
            (
                "lock",
                "hf download failed on head (rc=255):\nStill waiting to acquire lock on "
                "/mnt/beegfs/huggingface/hub/.locks/models--org--licensed/x.lock "
                "(elapsed: 230.1 seconds)",
            ),
            ("500", "500 Server Error for url: https://huggingface.co/org/licensed (hf download)"),
            ("timeout", "TimeoutError: timed out while downloading from huggingface.co"),
            (
                "missing-repo",
                "hf download failed on head (rc=1): Model 'NVIDIA/hyperflare-inference' not found",
            ),
        ]
        for name, detail in cases:
            with self.subTest(name=name):
                item = self._preprod_download_item(f"item-non-license-{name}")
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    checker = self._run_preprod_to_asset_approval(item, root)

                    def deny(_item, _info, _detail=detail):
                        raise AssetAcquisitionError(
                            _detail, returncode=1, detail=_detail
                        )

                    result = run_preprod_stage(
                        self.db,
                        mock.Mock(),
                        self.db.get_item(item.id),
                        source_repo=root / "src",
                        workspaces_root=root / "ws",
                        transcript_dir=root / "t",
                        sparkrun_bin="sparkrun",
                        asset_checker=checker,
                        asset_acquirer=deny,
                    )
                # A failed acquisition is a triaged stage failure, never a crash.
                self.assertFalse(result.ok)
                self.assertIsNone(result.gate)
                self.assertEqual(result.exec_status, "asset_acquisition_failed")
                self.assertEqual(result.error_class, "AssetAcquisitionError")
                self.assertIn("org/licensed", result.error)
                self.assertIn("model_repo", result.error)
                self.assertEqual(
                    self.db.list_gates(
                        item_id=item.id, gate_type=GateType.LICENSE_UNLOCK
                    ),
                    [],
                )

    def test_preprod_missing_upstream_repo_names_the_reason(self) -> None:
        """A renamed/absent Hub repo reaches triage with the id and the 404 line."""
        item = self._preprod_download_item("item-missing-upstream")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            checker = self._run_preprod_to_asset_approval(item, root)

            def deny(_item, _info):
                raise AssetAcquisitionError(
                    "hf download failed on head (rc=1): Model 'NVIDIA/hyperflare-inference' not found",
                    returncode=1,
                    detail=(
                        "\x1b[1m\x1b[31mError: Model 'NVIDIA/hyperflare-inference' not found\x1b[0m"
                    ),
                )

            result = run_preprod_stage(
                self.db,
                mock.Mock(),
                self.db.get_item(item.id),
                source_repo=root / "src",
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin="sparkrun",
                asset_checker=checker,
                asset_acquirer=deny,
            )
        self.assertFalse(result.ok)
        self.assertIn("NVIDIA/hyperflare-inference", result.error)
        self.assertIn("not found", result.error)
        self.assertIn("renamed, private or absent", result.error)
        self.assertNotIn("\x1b[", result.error)

    def test_preprod_phantom_payload_mod_is_a_clean_failure(self) -> None:
        """A payload mod the recipe never references fails cleanly, not as a missing file."""
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Phantom Mod",
            model_repo="org/expected-model",
            model_revision="a" * 40,
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            omp_bin = _make_scripted_omp(
                root / "omp-phantom-mod",
                {
                    "recipe_path": "recipes/qwen4/mod-arm.yaml",
                    "mod_paths": ["recipes/qwen4/mods/ghost"],
                    "model_repo": "org/expected-model",
                    "model_revision": "a" * 40,
                    "notes": "declared a mod the recipe does not use",
                },
                write_recipe=(
                    "recipes/qwen4/mod-arm.yaml",
                    "model: org/expected-model\n"
                    "model_revision: " + "a" * 40 + "\n"
                    "runtime: sglang\n",
                ),
            )
            result = run_preprod_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
            )
        self.assertFalse(result.ok)
        self.assertIn("[mod-not-referenced]", result.error)
        self.assertIn("recipes/qwen4/mods/ghost", result.error)
        runs = self.db.list_stage_runs(item_id=item.id, stage=Stage.PRE_PRODUCTION)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].status, "failed")
        self.assertEqual(runs[0].error_class, "validation_failed")
        self.assertIn("mod-not-referenced", runs[0].error_detail)

    def test_preprod_accepts_a_payload_file_under_a_declared_mod(self) -> None:
        """run-94a3982ccfa7: files under the declared mod are that mod, not phantoms."""
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Mod File Payload",
            model_repo="org/expected-model",
            model_revision="a" * 40,
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            rel = "recipes/qwen4/mod-arm.yaml"
            omp_bin = _make_scripted_omp(
                root / "omp-mod-file",
                {
                    "recipe_path": rel,
                    "mod_paths": [
                        "recipes/qwen4/mods/patch/run.sh",
                        "recipes/qwen4/mods/patch/serve.py",
                    ],
                    "model_repo": "org/expected-model",
                    "model_revision": "a" * 40,
                    "notes": "named the files beneath the declared mod",
                },
                write_recipe=(
                    rel,
                    "model: org/expected-model\n"
                    "model_revision: " + "a" * 40 + "\n"
                    "runtime: sglang\n"
                    'mods:\n  - "mods/patch"\n',
                ),
                write_files=(
                    ("recipes/qwen4/mods/patch/run.sh", "set -euo pipefail\ntrue\n"),
                    ("recipes/qwen4/mods/patch/serve.py", "print('ok')\n"),
                ),
            )
            result = run_preprod_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
            )
            current = self.db.get_item(item.id)
            assert current is not None
        self.assertNotIn("[mod-not-referenced]", result.error or "")
        self.assertTrue(result.ok, result.detail or result.error)
        self.assertEqual(current.spec.get("mod_paths"), ["recipes/qwen4/mods/patch"])

    def test_preprod_head_probe_missing_checkpoint_opens_download_gate(self) -> None:
        """fit.needs_download=False must not be trusted when the head snapshot is absent."""
        from autofactory.runtime import make_head_asset_checker

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        ssh.add_handler(_beegfs_snapshot_handler("missing", detail="snapshot directory absent"))
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Uncached Checkpoint",
            model_repo="Aleph-Alpha/Kolibri-1.1",
            model_revision="b" * 40,
            target_lane="explore",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            res = run_preprod_stage(
                self.db,
                mock.Mock(),
                item,
                source_repo=root / "src",
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                asset_checker=make_head_asset_checker(SimpleNamespace(fleet=fleet), ssh),
            )
        self.assertTrue(res.ok)
        assert res.gate is not None
        self.assertEqual(res.gate.gate_type, GateType.ASSET_ACQUISITION)
        self.assertTrue(res.gate.details["needs_download"])
        self.assertEqual(res.gate.details["model_revision"], "b" * 40)
        self.assertIn("head snapshot missing", res.gate.summary)
        # The gate pauses before the clone: no authoring run ever starts.
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])

    def test_preprod_head_probe_present_snapshot_skips_gate(self) -> None:
        """A resident head snapshot overrides a stale fit download hint."""
        from autofactory.runtime import make_head_asset_checker

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        ssh.add_handler(_beegfs_snapshot_handler("ok"))
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Cached Checkpoint",
            model_repo="org/cached",
            model_revision="c" * 40,
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": True, "needs_container_build": False},
        )
        checker = make_head_asset_checker(SimpleNamespace(fleet=fleet), ssh)
        self.assertFalse(checker(item).needs_download)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # No source repo: the stage fails at the clone, after the asset check.
            with self.assertRaises(WorkspaceError):
                run_preprod_stage(
                    self.db,
                    mock.Mock(),
                    item,
                    source_repo=root / "missing-src",
                    workspaces_root=root / "ws",
                    transcript_dir=root / "t",
                    asset_checker=checker,
                )
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_preprod_blank_repin_card_persists_the_pin_and_downloads_it(self) -> None:
        """A re-pin card with blank model fields still gates and downloads its new pin."""
        from autofactory.runtime import make_head_asset_acquirer, make_head_asset_checker

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        ssh.add_handler(
            _beegfs_snapshot_handler("missing", detail="snapshot directory absent")
        )
        old = "92741c5b07d085ff840e26fea8ce43110b87852f"
        new = "0a1604157a6c659480e779361a61f809451d0d49"
        item = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Re-pin blank card",
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            recipe_path="recipes/qwen4/repin-arm.yaml",
            spec={
                "updates": {
                    "deterministic": {
                        "proposed_change": {
                            "field": "model",
                            "from": old,
                            "to": new,
                        }
                    }
                }
            },
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe = root / item.recipe_path
            recipe.parent.mkdir(parents=True)
            recipe.write_text(
                f"model: gradium/phonon-31m-en\nmodel_revision: {old}\n",
                encoding="utf-8",
            )
            cfg = SimpleNamespace(
                fleet=fleet,
                app=SimpleNamespace(paths=SimpleNamespace(repo_dir=str(root))),
            )
            checker = make_head_asset_checker(cfg, ssh)
            res = run_preprod_stage(
                self.db,
                mock.Mock(),
                item,
                source_repo=root / "missing-src",
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                asset_checker=checker,
            )
            self.assertTrue(res.ok)
            assert res.gate is not None
            self.assertEqual(res.gate.gate_type, GateType.ASSET_ACQUISITION)
            current = self.db.get_item(item.id)
            self.assertEqual(current.model_repo, "gradium/phonon-31m-en")
            self.assertEqual(current.model_revision, new)
            self.assertEqual(res.gate.details["model_repo"], "gradium/phonon-31m-en")
            downloads = [
                requirement
                for requirement in res.gate.details["requirements"]
                if requirement["kind"] == "download"
            ]
            self.assertEqual(len(downloads), 1)
            self.assertIn(f"gradium/phonon-31m-en@{new}", downloads[0]["summary"])

            class _RecordingTransport:
                def __init__(self) -> None:
                    self.commands: list[str] = []

                def run_head(self, command: str, timeout: float | None = None):
                    self.commands.append(command)
                    return SimpleNamespace(
                        ok=True,
                        returncode=0,
                        stderr="",
                        stdout="",
                        transport_error="",
                    )

            recorder = _RecordingTransport()
            acquirer = make_head_asset_acquirer(cfg, recorder)
            acquirer(current, checker(current))
            self.assertEqual(len(recorder.commands), 1)
            self.assertIn("hf download gradium/phonon-31m-en", recorder.commands[0])
            self.assertIn(f"--revision {new}", recorder.commands[0])

    def test_preprod_repairs_a_populated_colon_selector_row(self) -> None:
        """A persisted llama.cpp `repo:tier` selector self-heals to the bare HF id."""
        from autofactory.runtime import make_head_asset_acquirer, make_head_asset_checker

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        ssh.add_handler(
            _beegfs_snapshot_handler("missing", detail="snapshot directory absent")
        )
        revision = "ca34079a45aac40475cd1b1fcd3e68797f2b094f"
        item = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Re-pin selector row",
            target_lane="cybersec",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            recipe_path="recipes/cybersec/selector-arm.yaml",
            model_repo="Org/Name:Mix-15.7G",
            model_revision=revision,
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe = root / item.recipe_path
            recipe.parent.mkdir(parents=True)
            recipe.write_text(
                f"model: Org/Name:Mix-15.7G\nmodel_revision: {revision}\n",
                encoding="utf-8",
            )
            cfg = SimpleNamespace(
                fleet=fleet,
                app=SimpleNamespace(paths=SimpleNamespace(repo_dir=str(root))),
            )
            checker = make_head_asset_checker(cfg, ssh)
            current = self.db.get_item(item.id)
            info = checker(current)
            self.assertEqual(info.details["model_repo"], "Org/Name")
            self.assertTrue(
                info.details["snapshot_path"].endswith(
                    f"models--Org--Name/snapshots/{revision}"
                )
            )
            res = run_preprod_stage(
                self.db,
                mock.Mock(),
                current,
                source_repo=root / "missing-src",
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                asset_checker=checker,
            )
            self.assertTrue(res.ok)
            current = self.db.get_item(item.id)
            self.assertEqual(current.model_repo, "Org/Name")
            self.assertEqual(current.model_revision, revision)

            class _RecordingTransport:
                def __init__(self) -> None:
                    self.commands: list[str] = []

                def run_head(self, command: str, timeout: float | None = None):
                    self.commands.append(command)
                    return SimpleNamespace(
                        ok=True,
                        returncode=0,
                        stderr="",
                        stdout="",
                        transport_error="",
                    )

            recorder = _RecordingTransport()
            acquirer = make_head_asset_acquirer(cfg, recorder)
            acquirer(current, checker(current))
            self.assertEqual(len(recorder.commands), 1)
            self.assertIn("hf download Org/Name", recorder.commands[0])
            self.assertIn(f"--revision {revision}", recorder.commands[0])
            self.assertNotIn("Org/Name:", recorder.commands[0])

    def test_preprod_asset_gate_and_identical_error_streak_to_failure_triage(self) -> None:
        """Negative control: asset_acquisition gate pauses before download; identical validation errors open failure_triage."""
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Test PreProd",
            model_repo="org/expected-model",
            model_revision="a" * 40,
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": True, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            # Agent writes a recipe with WRONG model_repo!
            omp_bin = _make_scripted_omp(
                root / "omp-bad-preprod",
                {
                    "recipe_path": "recipes/qwen4/bogus.yaml",
                    "mod_paths": [],
                    "model_repo": "org/wrong-smoke",
                    "model_revision": "b" * 40,
                    "notes": "oops",
                },
                write_recipe=("recipes/qwen4/bogus.yaml", "model: org/wrong-smoke\nmodel_revision: " + "b" * 40),
            )
            runner = OmpRunner(omp_bin=str(omp_bin))

            # 1. First call pauses at asset_acquisition gate!
            r1 = run_preprod_stage(
                self.db,
                runner,
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
            )
            self.assertTrue(r1.ok)
            assert r1.gate is not None
            self.assertEqual(r1.gate.gate_type, GateType.ASSET_ACQUISITION)

            # Approve asset_acquisition gate.
            self.db.resolve_gate(
                r1.gate.id,
                GateStatus.APPROVED,
                actor="operator",
                next_item_status=ItemStatus.RUNNING,
            )

            # 2. First authoring attempt fails validation -> requeued with retry_count=1.
            it = self.db.get_item(item.id)
            assert it is not None
            r2 = run_preprod_stage(
                self.db,
                runner,
                it,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
            )
            self.assertFalse(r2.ok)
            self.assertIsNone(r2.gate)
            self.assertEqual(r2.item.retry_count, 1)

            # 3. Second identical failure -> returns structured failure; the daemon
            #    begins troubleshooting, so the handler opens no gate itself.
            it2 = self.db.transition_item(item.id, to_status=ItemStatus.RUNNING, expected_version=r2.item.version)
            r3 = run_preprod_stage(
                self.db,
                runner,
                it2,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
            )
            self.assertFalse(r3.ok)
            self.assertIsNone(r3.gate)
            self.assertTrue(r3.detail)
            self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)

    def test_inclusion_gate_and_approved_ship_pr(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Fast Model",
            model_repo="org/fast-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/fast-arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        self.db.create_receipt(
            item_id=item.id,
            recipe_path="recipes/qwen4/fast-arm.yaml",
            hosts=("node-31",),
            boot_verdict="healthy",
            oom_verdict="clean",
            measured=True,
            throughput={"ok": True, "cells": [{"concurrency": 1, "samples": 2, "tg_ts_mean": 95.0, "decode_measurable": True}]},
            receipt_dir="/tmp/rcpt",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            omp_bin = _make_scripted_omp(
                root / "omp-inc",
                {
                    "recommendation": "ship",
                    "target_lane": "qwen4",
                    "readme_row_md": "| `recipes/qwen4/fast-arm.yaml` | Fast Model | 95.0 t/s |",
                    "readme_flags": ["fast"],
                    "footnote_md": "- `fast-arm`: 95.0 t/s C1 decode.",
                    "attic_reason": "",
                    "summary": "Beats baseline by 15%.",
                },
            )
            res = run_inclusion_assessment(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=src,
                transcript_dir=root / "t",
            )
            self.assertTrue(res.ok)
            assert res.gate is not None
            self.assertEqual(res.gate.gate_type, GateType.SHIP_OR_RETIRE)

            # Approve gate and apply ship decision (local commit without remote push to bare).
            self.db.resolve_gate(
                res.gate.id,
                GateStatus.APPROVED,
                actor="operator",
                next_item_status=ItemStatus.RUNNING,
            )
            approved_item = self.db.get_item(item.id)
            assert approved_item is not None
            # Point source_repo's origin to bare so clone's origin is bare (push works!).
            _git(src, "remote", "set-url", "origin", str(bare))
            ship_res = apply_inclusion_decision(
                self.db,
                approved_item,
                decision="ship",
                source_repo=bare,
                workspaces_root=root / "ws-inc",
                gh_bin=str(fake_gh),
                push_branch=True,
                open_pr=True,
            )
            self.assertTrue(ship_res.ok)
            self.assertEqual(ship_res.item.stage, Stage.DONE)
            self.assertEqual(ship_res.item.status, ItemStatus.DONE)
            self.assertEqual(ship_res.item.pr_url, "https://github.com/example/repo/pull/42")
            self.assertEqual(ship_res.item.spec["pr_state"], "OPEN")
            self.assertEqual(
                ship_res.item.spec["pr_title"],
                "Ship recipes/qwen4/fast-arm.yaml to qwen4 README",
            )

    def test_inclusion_repin_card_with_no_own_receipt_is_never_borrowed(self) -> None:
        """No card inherits another card's measurement: zero receipts is an evidence gap."""
        old_pin, new_pin = "b" * 40, "c" * 40
        throughput = {
            "ok": True,
            "cells": [{"concurrency": 1, "samples": 2, "tg_ts_mean": 95.0, "decode_measurable": True}],
        }
        owner = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Owner re-pin",
            model_repo="org/fast-nvfp4",
            model_revision=new_pin,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/fast-arm.yaml",
            spec={
                "updates": {
                    "deterministic": {
                        "proposed_change": {"field": "model_revision", "from": old_pin, "to": new_pin}
                    }
                }
            },
        )
        for receipt_id, revision in (("rcpt-linked-old", old_pin), ("rcpt-linked-new", new_pin)):
            self.db.create_receipt(
                item_id=owner.id,
                receipt_id=receipt_id,
                recipe_path="recipes/qwen4/fast-arm.yaml",
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="clean",
                measured=True,
                model_revision=revision,
                throughput=throughput,
                receipt_dir=f"/tmp/{receipt_id}",
            )
        payload = {
            "recommendation": "ship",
            "target_lane": "qwen4",
            "readme_row_md": "| `recipes/qwen4/fast-arm.yaml` | Fast Model | 95.0 t/s |",
            "readme_flags": ["fast"],
            "footnote_md": "- `fast-arm`: 95.0 t/s C1 decode.",
            "attic_reason": "",
            "summary": "Beats baseline by 15%.",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, src = _init_bare_and_source(root)
            omp_bin = _make_scripted_omp(root / "omp-linked", payload)
            card = self.db.create_item(
                kind=ItemKind.REPIN,
                title="Linked re-pin",
                model_repo="org/fast-nvfp4",
                model_revision=new_pin,
                target_lane="qwen4",
                recipe_path="recipes/qwen4/fast-arm.yaml",
                stage=Stage.INCLUSION_ASSESSMENT,
                status=ItemStatus.RUNNING,
                spec={
                    "updates": {
                        "deterministic": {
                            "proposed_change": {"field": "model_revision", "from": old_pin, "to": new_pin}
                        }
                    },
                    "repin": {
                        "group": {
                            "owner": owner.id,
                            "pin": {"field": "model_revision", "from": old_pin, "to": new_pin},
                        }
                    },
                },
            )
            self.assertEqual(self.db.list_receipts(item_id=card.id), [])
            res = run_inclusion_assessment(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                card,
                repo_dir=src,
                transcript_dir=root / "t",
            )
            # No card borrows another card's receipts: a grouped card with no
            # boot of its own is an evidence gap, not a measurement.
            self.assertFalse(res.ok)
            assert res.gate is not None
            self.assertEqual(res.gate.gate_type, GateType.FAILURE_TRIAGE)
            self.assertEqual(res.error, "no receipts")
            self.assertIn("zero receipts", res.gate.summary)

    def test_inclusion_bypass_event_ship_records_supersession(self) -> None:
        from autofactory import autonomy

        old = "4159d684ffdb09ba89dc2a58feb3e75c54eef036"
        new = "42f68c5f53975b7b88bd6dca61161ae88dc3c149"
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Bypassed Model",
            model_repo="org/bypassed-nvfp4",
            model_revision=old,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/bypassed-arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        event = self.db.append_event(
            "item",
            item.id,
            autonomy.GATE_BYPASS_EVENT,
            actor="inclusion",
            payload={
                "gate_type": "ship_or_retire",
                "recommendation": "ship",
                "evidence": {"repin": {"pin": {"field": "model", "from": old, "to": new}}},
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            ship_res = apply_inclusion_decision(
                self.db,
                item,
                decision="ship",
                source_repo=src,
                workspaces_root=root / "ws-bypass",
                gh_bin=str(fake_gh),
                push_branch=True,
                open_pr=True,
            )
            self.assertTrue(ship_res.ok)
            self.assertEqual(ship_res.item.stage, Stage.DONE)
            self.assertEqual(ship_res.item.status, ItemStatus.DONE)
            claims = [r for r in self.db.list_reclaims() if r.item_id == item.id]
            self.assertEqual(len(claims), 1)
            self.assertEqual(claims[0].gate_id, "auto:" + str(event.id))
            self.assertEqual(claims[0].old_value, old)
            self.assertEqual(claims[0].new_value, new)
            self.assertEqual(claims[0].kind, "hf")

    def test_inclusion_bypass_event_without_model_repo_records_no_reclaim(self) -> None:
        from autofactory import autonomy

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Bypassed Container",
            target_lane="qwen4",
            recipe_path="recipes/qwen4/bypassed-container.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        self.db.append_event(
            "item",
            item.id,
            autonomy.GATE_BYPASS_EVENT,
            actor="inclusion",
            payload={
                "gate_type": "ship_or_retire",
                "recommendation": "ship",
                "evidence": {"repin": {"pin": {"field": "model", "from": "a" * 40, "to": "b" * 40}}},
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            ship_res = apply_inclusion_decision(
                self.db,
                item,
                decision="ship",
                source_repo=src,
                workspaces_root=root / "ws-bypass-empty",
                gh_bin=str(fake_gh),
                push_branch=True,
                open_pr=True,
            )
            self.assertTrue(ship_res.ok)
            self.assertEqual(ship_res.item.stage, Stage.DONE)
            self.assertEqual(ship_res.item.status, ItemStatus.DONE)
            self.assertEqual(
                [r for r in self.db.list_reclaims() if r.item_id == item.id], []
            )

    def test_inclusion_ship_with_auto_approved_event_and_no_gate_row(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Re-pin stub snapshot",
            target_lane="qwen4",
            recipe_path="recipes/qwen4/fast-arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            inclusion={
                "readme_row_md": "| `recipes/qwen4/fast-arm.yaml` | Re-pin |",
                "footnote_md": "- `fast-arm`: re-pinned.",
            },
        )
        self.db.append_event(
            "item",
            item.id,
            GATE_BYPASS_EVENT,
            actor="autonomy",
            payload={
                "gate_type": GateType.SHIP_OR_RETIRE.value,
                "recommendation": "ship",
                "details": {"recommendation": "ship"},
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            res = apply_inclusion_decision(
                self.db,
                item,
                decision="ship",
                source_repo=bare,
                workspaces_root=root / "ws-inc",
                gh_bin=str(fake_gh),
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.item.stage, Stage.DONE)
            self.assertEqual(res.item.status, ItemStatus.DONE)
            self.assertEqual(res.item.pr_url, "https://github.com/example/repo/pull/42")
            self.assertEqual(
                [r for r in self.db.list_reclaims() if r.item_id == item.id], []
            )

    def test_inclusion_ship_without_approved_gate_records_reclaim(self) -> None:
        old_pin = "ghcr.io/littlecedar/dgx-spark-llama-cpp:decision2-3c64a58-cu135"
        new_pin = "ghcr.io/littlecedar/dgx-spark-llama-cpp:decision2-4d75b69-cu135"
        item = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Repin decision recipe",
            target_lane="qwen4",
            recipe_path="recipes/qwen4/fast-arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        event = self.db.append_event(
            "item",
            item.id,
            GATE_BYPASS_EVENT,
            actor="autonomy",
            payload={
                "gate_type": GateType.SHIP_OR_RETIRE.value,
                "recommendation": "ship",
                "evidence": {
                    "repin": {
                        "pin": {"field": "container", "from": old_pin, "to": new_pin}
                    }
                },
            },
        )
        self.assertEqual(
            self.db.list_gates(
                item_id=item.id,
                gate_type=GateType.SHIP_OR_RETIRE,
                status=GateStatus.APPROVED,
            ),
            [],
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            res = apply_inclusion_decision(
                self.db,
                self.db.get_item(item.id),
                decision="ship",
                source_repo=bare,
                workspaces_root=root / "ws-inc",
                gh_bin=str(fake_gh),
                push_branch=True,
                open_pr=True,
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.item.stage, Stage.DONE)
        self.assertEqual(res.item.status, ItemStatus.DONE)
        self.assertEqual(res.item.pr_url, "https://github.com/example/repo/pull/42")
        reclaims = self.db.list_reclaims()
        self.assertEqual(len(reclaims), 1)
        self.assertEqual(reclaims[0].gate_id, "auto:" + str(event.id))
        self.assertEqual(reclaims[0].old_value, old_pin)
        self.assertEqual(reclaims[0].new_value, new_pin)


    def test_inclusion_ship_records_reclaim_from_auto_approved_repin(self) -> None:
        old_rev, new_rev = "b" * 40, "c" * 40
        item = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Re-pin revision",
            model_repo="org/fast-nvfp4",
            model_revision=old_rev,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/fast-arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            inclusion={
                "readme_row_md": "| `recipes/qwen4/fast-arm.yaml` | Re-pin |",
                "footnote_md": "- `fast-arm`: re-pinned.",
            },
        )
        event = self.db.append_event(
            "item",
            item.id,
            GATE_BYPASS_EVENT,
            actor="autonomy",
            payload={
                "gate_type": GateType.SHIP_OR_RETIRE.value,
                "recommendation": "ship",
                "evidence": {
                    "repin": {
                        "pin": {"field": "model_revision", "from": old_rev, "to": new_rev}
                    }
                },
                "details": {},
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            res = apply_inclusion_decision(
                self.db,
                item,
                decision="ship",
                source_repo=bare,
                workspaces_root=root / "ws-inc",
                gh_bin=str(fake_gh),
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.item.stage, Stage.DONE)
            rows = [r for r in self.db.list_reclaims() if r.item_id == item.id]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].gate_id, "auto:" + str(event.id))
            self.assertEqual(rows[0].old_value, old_rev)
            self.assertEqual(rows[0].new_value, new_rev)
            self.assertEqual(rows[0].kind, "hf")

    def test_inclusion_ship_survives_reclaim_bookkeeping_failure(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Re-pin stub snapshot",
            target_lane="qwen4",
            recipe_path="recipes/qwen4/fast-arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            inclusion={
                "readme_row_md": "| `recipes/qwen4/fast-arm.yaml` | Re-pin |",
                "footnote_md": "- `fast-arm`: re-pinned.",
            },
        )
        event = self.db.append_event(
            "item",
            item.id,
            GATE_BYPASS_EVENT,
            actor="autonomy",
            payload={
                "gate_type": GateType.SHIP_OR_RETIRE.value,
                "recommendation": "ship",
                "details": {"recommendation": "ship"},
            },
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _init_bare_and_source(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            with mock.patch(
                "autofactory.pipeline.inclusion.reclaim_mod.record_ship_supersession",
                side_effect=RuntimeError("bookkeeping down"),
            ):
                res = apply_inclusion_decision(
                    self.db,
                    item,
                    decision="ship",
                    source_repo=bare,
                    workspaces_root=root / "ws-inc",
                    gh_bin=str(fake_gh),
                )
            self.assertTrue(res.ok)
            self.assertEqual(res.item.stage, Stage.DONE)
            failed = self.db.list_recent_events(
                entity_type="item",
                entity_id=item.id,
                event_type="reclaim.record_failed",
            )
            self.assertEqual(len(failed), 1)
            self.assertEqual(failed[0].payload["gate_id"], str(event.id))

    def test_spent_retest_budget_opens_explicit_ship_or_retire_gate(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Retest Looper",
            model_repo="org/looper",
            model_revision="a" * 40,
            target_lane="embed",
            recipe_path="recipes/embed/looper.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        self.db.create_receipt(
            item_id=item.id,
            recipe_path="recipes/embed/looper.yaml",
            hosts=("node-31",),
            boot_verdict="healthy",
            oom_verdict="clean",
            measured=True,
            throughput={"ok": True, "cells": [{"concurrency": 1, "samples": 2, "tg_ts_mean": 40.0, "decode_measurable": True}]},
            receipt_dir="/tmp/rcpt",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            omp_bin = _make_scripted_omp(
                root / "omp-inc",
                {
                    "recommendation": "retest",
                    "target_lane": "embed",
                    "readme_row_md": "| looper |",
                    "readme_flags": [],
                    "footnote_md": "- looper",
                    "attic_reason": "",
                    "summary": "One more ladder rung would settle it.",
                },
            )
            res = run_inclusion_assessment(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=root,
                transcript_dir=root / "t",
                retest_allowance=0,
            )
            self.assertTrue(res.ok, res.error)
            assert res.gate is not None
            self.assertEqual(res.gate.gate_type, GateType.FAILURE_TRIAGE)
            self.assertIs(res.gate.status, GateStatus.DEFERRED)
            self.assertTrue(res.gate.details["retest_cap_exhausted"])
            self.assertEqual(gates.classify_gate(res.gate), "technical")
            self.assertIn("Retest budget spent", res.gate.summary)
            self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)

    def test_preprod_normalizes_a_transcribed_model_revision_before_validation(self) -> None:
        """A dropped SHA character must not burn a retry: the item spec value wins."""
        full = "e45bb9529f2e6c3f4c2c91984926a3e1619f296d"
        short = "e45bb9529f2e6c3f4c2c91926a3e1619f296d"
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Qwen4 Repin",
            model_repo="Qwen/Qwen4-35B-A3B",
            model_revision=full,
            target_lane="qwen4",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            rel = "recipes/qwen4/qwen4-35b-a3b-bf16-fp8kv-solo-vllm.yaml"
            body = (
                "model: Qwen/Qwen4-35B-A3B\n"
                f"model_revision: {short}\n"
                "runtime: vllm\n"
                "defaults:\n"
                f"  model_revision: {short}\n"
            )
            omp_bin = _make_scripted_omp(
                root / "omp-revision",
                {
                    "recipe_path": rel,
                    "mod_paths": [],
                    "model_repo": "Qwen/Qwen4-35B-A3B",
                    "model_revision": short,
                    "notes": "",
                },
                write_recipe=(rel, body),
            )
            res = run_preprod_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
            )
            self.assertTrue(res.ok, res.detail)
            assert res.validation is not None
            self.assertEqual([e.code for e in res.validation.errors], [])
            authored = (Path(res.workspace_path) / rel).read_text(encoding="utf-8")
        self.assertTrue(
            authored.startswith(f"model: Qwen/Qwen4-35B-A3B\nmodel_revision: {full}\n"),
            authored,
        )
        # The lane-level mirror is documentation, not the served pin.
        self.assertIn(f"defaults:\n  model_revision: {short}\n", authored)
        events = [
            e.event_type
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
        ]
        self.assertIn("preprod.model_revision_normalized", events)

    def test_preprod_refreshes_a_stale_empty_tool_call_parser_from_the_hub(self) -> None:
        """A fit record predating the MiniCPM5 detector must not suppress the flags."""
        revision = "7" * 40
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="MiniCPM5 Tools",
            model_repo="org/minicpm5",
            model_revision=revision,
            target_lane="explore",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={
                "needs_download": False,
                "needs_container_build": False,
                "hf_checkpoint": {
                    "model_repo": "org/minicpm5",
                    "revision": revision,
                    "tool_call_parser": "",
                },
            },
        )
        inspected = HFCheckpointInfo(
            model_repo="org/minicpm5",
            revision=revision,
            total_size_bytes=None,
            gated=False,
            license_name="apache-2.0",
            license_status=LicenseStatus.PERMISSIVE,
            tool_call_parser="minicpm5",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            rel = "recipes/explore/minicpm5-tools.yaml"
            body = (
                "model: org/minicpm5\n"
                f"model_revision: {revision}\n"
                "runtime: vllm\n"
                "command: >\n"
                "  vllm serve {model}\n"
            )
            omp_bin = _make_scripted_omp(
                root / "omp-tools",
                {
                    "recipe_path": rel,
                    "mod_paths": [],
                    "model_repo": "org/minicpm5",
                    "model_revision": revision,
                    "notes": "",
                },
                write_recipe=(rel, body),
            )
            inspector = mock.Mock(return_value=inspected)
            res = run_preprod_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
                hf_inspector=inspector,
            )
            inspector.assert_called_once_with("org/minicpm5", revision)
            self.assertTrue(res.ok, res.detail)
            assert res.validation is not None
            self.assertEqual([e.code for e in res.validation.errors], [])
            authored = (Path(res.workspace_path) / rel).read_text(encoding="utf-8")
        self.assertIn("--enable-auto-tool-choice --tool-call-parser minicpm5", authored)
        events = [
            e.event_type
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
        ]
        self.assertIn("preprod.tool_call_parser_refreshed", events)
        self.assertIn("preprod.tool_choice_flags_added", events)

    def test_preprod_does_not_inspect_the_hub_for_a_non_vllm_recipe(self) -> None:
        """Only a vLLM serve command can need the parser refresh; plain arms stay offline."""
        revision = "8" * 40
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="GGUF Arm",
            model_repo="org/gguf",
            model_revision=revision,
            target_lane="llamacpp",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            fit={"needs_download": False, "needs_container_build": False},
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            rel = "recipes/llamacpp/gguf.yaml"
            body = (
                "model: org/gguf\n"
                f"model_revision: {revision}\n"
                "runtime: llamacpp\n"
                "command: >\n"
                "  llama-server -m {model}\n"
            )
            omp_bin = _make_scripted_omp(
                root / "omp-gguf",
                {
                    "recipe_path": rel,
                    "mod_paths": [],
                    "model_repo": "org/gguf",
                    "model_revision": revision,
                    "notes": "",
                },
                write_recipe=(rel, body),
            )
            inspector = mock.Mock()
            res = run_preprod_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
                hf_inspector=inspector,
            )
            inspector.assert_not_called()
            self.assertTrue(res.ok, res.detail)
            assert res.validation is not None
            self.assertEqual([e.code for e in res.validation.errors], [])

    def test_preprod_advances_after_asset_acquirer_bumps_version(self) -> None:
        """The acquirer's db.update_item version bump must not drop the turn as stale."""
        item = self._preprod_download_item("item-asset-version-bump")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            checker = self._run_preprod_to_asset_approval(item, root)
            rel = "recipes/qwen4/licensed.yaml"
            revision = "b" * 40
            body = (
                "model: org/licensed\n"
                f"model_revision: {revision}\n"
                "runtime: vllm\n"
                "defaults:\n"
                f"  model_revision: {revision}\n"
            )
            omp_bin = _make_scripted_omp(
                root / "omp-asset-bump",
                {
                    "recipe_path": rel,
                    "mod_paths": [],
                    "model_repo": "org/licensed",
                    "model_revision": revision,
                    "notes": "",
                },
                write_recipe=(rel, body),
            )
            acquired_versions: list[int] = []

            def acquire(current, _info):
                acquired_versions.append(current.version)
                self.db.update_item(
                    current.id,
                    expected_version=current.version,
                    spec={**current.spec, "asset_acquisition": {"status": "ready"}},
                )

            before = self.db.get_item(item.id)
            assert before is not None
            res = run_preprod_stage(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                before,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=root / "t",
                sparkrun_bin=str(fake_sr),
                asset_checker=checker,
                asset_acquirer=acquire,
            )
            current = self.db.get_item(item.id)
            assert current is not None
        self.assertTrue(res.ok, res.detail or res.error)
        self.assertEqual(acquired_versions, [before.version])
        self.assertGreater(current.version, before.version)
        self.assertEqual(current.stage, Stage.PERFORMANCE_ASSESSMENT)
        self.assertEqual(current.status, ItemStatus.QUEUED)
        # next_spec is built from the post-acquisition row, not the stale one.
        self.assertEqual(current.spec["asset_acquisition"], {"status": "ready"})


class RootIndexRowTests(unittest.TestCase):
    _README = (
        "# Registry\n\n"
        "## Explore\n\nLane doc.\n\n"
        "| Recipe | Flags |\n|:--|:--|\n| old-arm | ✨ |\n\n"
        "* _footnote_\n\n"
        "## Media\n\n| Recipe |\n|:--|\n| media-arm |\n\n"
        "<!-- Links -->\n"
        "[old-arm]: https://huggingface.co/org/old-arm\n"
    )

    def test_row_lands_inside_lane_table_and_missing_ref_is_defined(self) -> None:
        row = "| hy-mt3 | 🚀 | [Model][tencent/Hy-MT3-30B-A3B-GGUF] |"
        out = insert_root_index_row(self._README, lane="explore", row_md=row)
        lines = out.splitlines()
        idx = lines.index(row)
        self.assertEqual(lines[idx - 1], "| old-arm | ✨ |")
        self.assertEqual(lines[idx + 1], "")
        self.assertEqual(lines[idx + 2], "* _footnote_")
        self.assertIn(
            "[tencent/Hy-MT3-30B-A3B-GGUF]: https://huggingface.co/tencent/Hy-MT3-30B-A3B-GGUF",
            lines,
        )

        # An already-defined reference is not duplicated.
        again = insert_root_index_row(out, lane="explore", row_md="| hy-mt4 | [Model][old-arm] |")
        self.assertEqual(again.count("[old-arm]:"), 1)

    def test_3d_lane_lands_in_its_own_table(self) -> None:
        readme = (
            "# Registry\n\n## 3D\n\nLane doc.\n\n"
            "| Recipe | Flags |\n|:--|:--|\n| old-arm | ✨ |\n"
        )
        out = insert_root_index_row(readme, lane="3d", row_md="| new-arm | 🚀 |")
        self.assertIn("| old-arm | ✨ |\n| new-arm | 🚀 |", out)

    def test_unknown_lane_or_missing_table_fails_closed(self) -> None:
        with self.assertRaises(WorkspaceError):
            insert_root_index_row(self._README, lane="unmapped", row_md="| x |")
        with self.assertRaises(WorkspaceError):
            insert_root_index_row("# Registry\n", lane="explore", row_md="| x |")
        with self.assertRaises(WorkspaceError):
            insert_root_index_row("## Explore\n\nno table\n", lane="explore", row_md="| x |")


class PerfStageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def test_failed_preflight_gate_detail_carries_the_cause(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe_rel = "recipes/qwen4/arm.yaml"
            (root / recipe_rel).parent.mkdir(parents=True)
            (root / recipe_rel).write_text("model: org/arm\n", encoding="utf-8")
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="perf item",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.QUEUED,
                recipe_path=recipe_rel,
            )
            item = self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            lease_manager = mock.Mock()
            lease_manager.acquire_for_shape.return_value = SimpleNamespace(
                id="lease-1", node_ids=("node-31",)
            )
            executor = mock.Mock()
            executor.execute.return_value = ExecutionResult(
                run_id="r-preflight",
                status="preflight_failed",
                detail="sparkrun daemon is down on .30: connection refused",
                teardown_clean=True,
            )
            res = run_perf_stage(
                self.db,
                make_test_fleet_config(),
                lease_manager,
                executor,
                FakeSSHTransport(make_test_fleet_config()),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
                port_prober=lambda _nodes, _port: [],
            )
            self.assertFalse(res.ok)
            self.assertIn("preflight_failed", res.exec_status)
            self.assertIn("sparkrun daemon is down", res.detail)
            # Verified clean teardown is what returns the nodes to the pool.
            lease_manager.release.assert_called_once()

    def test_dirty_teardown_holds_the_lease_and_names_the_survivor(self) -> None:
        """Negative control: a dirty teardown keeps the lease and records the exact survivor."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe_rel = "recipes/qwen4/arm.yaml"
            (root / recipe_rel).parent.mkdir(parents=True)
            (root / recipe_rel).write_text("model: org/arm\n", encoding="utf-8")
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="perf dirty teardown item",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.QUEUED,
                recipe_path=recipe_rel,
            )
            item = self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            lease_manager = mock.Mock()
            lease_manager.acquire_for_shape.return_value = SimpleNamespace(
                id="lease-1", node_ids=("node-31",)
            )
            executor = mock.Mock()
            executor.execute.return_value = ExecutionResult(
                run_id="r-dirty",
                status="healthy",
                teardown_clean=False,
                teardown_errors=("survivor(node-32): sparkrun_boot9_node_1",),
            )
            res = run_perf_stage(
                self.db,
                make_test_fleet_config(),
                lease_manager,
                executor,
                FakeSSHTransport(make_test_fleet_config()),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
                port_prober=lambda _nodes, _port: [],
            )
            self.assertFalse(res.ok)
            self.assertEqual(res.error, "teardown_dirty")
            lease_manager.release.assert_not_called()
            run_row = self.db.get_stage_run(self.db.latest_stage_run_id(item.id))
            assert run_row is not None
            self.assertEqual(run_row.error_class, "teardown_dirty")
            self.assertIn("sparkrun_boot9_node_1", run_row.error_detail)
            self.assertFalse(run_row.output["teardown"]["clean"])

    def test_on_ready_dispatch_reaches_the_throughput_slot_cap_signature(self) -> None:
        """Mutation proof: run_throughput_benchmark without ``slot_cap`` raises TypeError here.

        The real executor invokes ``request.on_ready(ctx)`` after a healthy boot
        and turns a raised exception into ``callback_error``; this fake executor
        mirrors that contract while keeping the callback on the real signature.
        A vLLM recipe declaring only ``defaults.max_num_seqs`` reaches the call
        as ``slot_cap=10``, which is exactly the shape that aborted the
        2026-12-08 perf stage.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe_rel = "recipes/qwen4/arm.yaml"
            recipe_text = (
                "model: org/arm\n"
                "model_revision: deadbeef1234567890deadbeef1234567890abcd\n"
                "runtime: vllm\n"
                "defaults:\n"
                "  port: 8000\n"
                "  max_num_seqs: 10\n"
            )
            (root / recipe_rel).parent.mkdir(parents=True)
            (root / recipe_rel).write_text(recipe_text, encoding="utf-8")
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="perf on_ready item",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.QUEUED,
                recipe_path=recipe_rel,
            )
            item = self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            fleet = make_test_fleet_config()
            self.db.sync_nodes_from_fleet(fleet)
            lease_manager = mock.Mock(wraps=LeaseManager(self.db, fleet))
            transport = FakeSSHTransport(fleet)
            bundle = StagedBundle(
                run_id="r-onready",
                remote_stage_dir="/tmp/stage",
                remote_recipe_path="/tmp/stage/recipes/qwen4/arm.yaml",
                remote_profile_path="/tmp/stage/benchmarking/standard-suite.yaml",
                remote_outputs_dir="/tmp/stage/outputs",
                rewritten_shared_mods=(),
                uses_merged_shared_mods=False,
                recipe_meta=parse_recipe_meta(recipe_text),
            )

            class OnReadyExecutor:
                """The executor's on_ready handoff, without a boot."""

                def execute(self, request):
                    ctx = ReadyContext(
                        run_id=request.run_id,
                        endpoint="http://127.0.0.1:9",
                        task_id="task-onready",
                        bundle=bundle,
                        target_nodes=request.target_nodes,
                        rank_containers=(),
                        local_receipt_dir=request.local_receipt_dir,
                        transport=transport,
                    )
                    try:
                        request.on_ready(ctx)
                    except Exception as exc:  # noqa: BLE001 - the executor contract
                        return ExecutionResult(
                            run_id=request.run_id,
                            status="callback_error",
                            detail=f"on_ready callback raised {type(exc).__name__}: {exc}",
                            teardown_clean=True,
                        )
                    return ExecutionResult(
                        run_id=request.run_id, status="healthy", teardown_clean=True
                    )

            res = run_perf_stage(
                self.db,
                fleet,
                lease_manager,
                OnReadyExecutor(),
                transport,
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                port_prober=lambda _nodes, _port: [],
            )
            self.assertNotEqual(res.exec_status, "callback_error", res.detail)
            self.assertNotIn("slot_cap", res.detail)

    def test_port_conflict_excludes_node_from_placement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe_rel = "recipes/embed/embed-arm.yaml"
            (root / recipe_rel).parent.mkdir(parents=True)
            (root / recipe_rel).write_text(
                "model: org/embed-arm\ndefaults:\n  port: 8010\n", encoding="utf-8"
            )
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="embed item",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.QUEUED,
                recipe_path=recipe_rel,
            )
            fleet = make_test_fleet_config()
            self.db.sync_nodes_from_fleet(fleet)
            lease_manager = mock.Mock(wraps=LeaseManager(self.db, fleet))
            executor = mock.Mock()
            executor.execute.return_value = ExecutionResult(
                run_id="r-port",
                status="preflight_failed",
                detail="stub",
                teardown_clean=True,
            )
            probed: dict[str, object] = {}

            def prober(nodes, port):
                probed["port"] = port
                probed["nodes"] = [n.node_id for n in nodes]
                return [
                    PortConflict("node-30", "198.51.100.30", port, "host_socket", "beegfs-mgmtd")
                ]

            run_perf_stage(
                self.db,
                fleet,
                lease_manager,
                executor,
                FakeSSHTransport(fleet),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
                port_prober=prober,
            )
            self.assertEqual(probed["port"], 8010)
            self.assertIn("node-30", probed["nodes"])
            self.assertEqual(
                lease_manager.acquire_for_shape.call_args.kwargs["excluded_nodes"], {"node-30"}
            )
            request = executor.execute.call_args.args[0]
            self.assertEqual([n.node_id for n in request.target_nodes], ["node-31"])

    def test_all_nodes_port_bound_defers_with_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            recipe_rel = "recipes/embed/embed-arm.yaml"
            (root / recipe_rel).parent.mkdir(parents=True)
            (root / recipe_rel).write_text(
                "model: org/embed-arm\ndefaults:\n  port: 8010\n", encoding="utf-8"
            )
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="embed item",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.QUEUED,
                recipe_path=recipe_rel,
            )
            fleet = make_test_fleet_config()
            self.db.sync_nodes_from_fleet(fleet)
            executor = mock.Mock()
            res = run_perf_stage(
                self.db,
                fleet,
                LeaseManager(self.db, fleet),
                executor,
                FakeSSHTransport(fleet),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
                port_prober=lambda nodes, port: [
                    PortConflict(n.node_id, n.host, port, "host_socket", "beegfs-mgmtd")
                    for n in nodes
                ],
            )
            self.assertTrue(res.deferred)
            self.assertIn("8010", res.error)
            self.assertIn("node-30", res.error)
            self.assertIn("beegfs-mgmtd", res.error)
            self.assertEqual(self.db.list_active_leases(), [])
            executor.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
