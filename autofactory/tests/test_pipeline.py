"""Unit tests and negative controls for all five pipeline stages."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.executor import ExecutionResult
from autofactory.models import (
    AssetAcquisitionError,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LicenseStatus,
    Stage,
)
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.discovery import run_discovery_sweep
from autofactory.pipeline.fit import (
    HFCheckpointInfo,
    default_hf_inspector,
    run_fit_stage,
)
from autofactory.pipeline.inclusion import (
    apply_inclusion_decision,
    insert_root_index_row,
    run_inclusion_assessment,
)
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.workspace import WorkspaceError
from tests.support import make_test_fleet_config
from tests.test_workspace import _git, _init_bare_and_source, _write_fake_gh, _write_fake_sparkrun


def _make_scripted_omp(path: Path, response_obj: dict, *, write_recipe: tuple[str, str] | None = None) -> Path:
    ev = json.dumps({"type": "result", "text": json.dumps(response_obj), "usage": {"input_tokens": 50, "output_tokens": 25, "cost_usd": 0.01}})
    write_snippet = ""
    if write_recipe is not None:
        rel, body = write_recipe
        write_snippet = (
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
                        {"title": "Fresh Model", "kind": "model", "model_repo": "org/fresh-nvfp4", "rationale": "new"},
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
            self.assertEqual(res.discovered[0].stage, Stage.DISCOVERY)
            self.assertEqual(res.discovered[0].status, ItemStatus.QUEUED)
            self.assertEqual(len(res.skipped_duplicates), 2)
            self.assertTrue(any("candidate accepted: Fresh Model" in line for line in lines), lines)
            self.assertTrue(any("duplicate skipped: org/already-shipped" in line for line in lines), lines)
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

    def test_fit_opens_license_unlock_and_post_fit_gates(self) -> None:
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
            self.assertEqual(gate_types, {GateType.LICENSE_UNLOCK, GateType.POST_FIT})
            license_gate = next(
                g for g in res.opened_gates if g.gate_type is GateType.LICENSE_UNLOCK
            )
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

    def test_fit_model_less_item_opens_post_fit_only(self) -> None:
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
            self.assertEqual([g.gate_type for g in res.opened_gates], [GateType.POST_FIT])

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

    def test_preprod_non_license_download_failures_stay_non_license(self) -> None:
        cases = [
            (
                "lock",
                "hf download failed on head (rc=255):\nStill waiting to acquire lock on "
                "/mnt/beegfs/huggingface/hub/.locks/models--org--licensed/x.lock "
                "(elapsed: 230.1 seconds)",
            ),
            ("500", "500 Server Error for url: https://huggingface.co/org/licensed (hf download)"),
            ("timeout", "TimeoutError: timed out while downloading from huggingface.co"),
        ]
        for name, detail in cases:
            with self.subTest(name=name):
                item = self._preprod_download_item(f"item-non-license-{name}")
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    checker = self._run_preprod_to_asset_approval(item, root)

                    def deny(_item, _info, _detail=detail):
                        raise AssetAcquisitionError(
                            _detail, returncode=255, detail=_detail
                        )

                    with self.assertRaises(AssetAcquisitionError):
                        run_preprod_stage(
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
                self.assertEqual(
                    self.db.list_gates(
                        item_id=item.id, gate_type=GateType.LICENSE_UNLOCK
                    ),
                    [],
                )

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
            throughput={"ok": True, "cells": [{"concurrency": 1, "samples": 2, "tg_ts_mean": 95.0}]},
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
                "Promote recipes/qwen4/fast-arm.yaml to qwen4 README",
            )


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

    def test_unknown_lane_or_missing_table_fails_closed(self) -> None:
        with self.assertRaises(WorkspaceError):
            insert_root_index_row(self._README, lane="3d", row_md="| x |")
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
                mock.Mock(),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
            )
            self.assertFalse(res.ok)
            self.assertIn("preflight_failed", res.exec_status)
            self.assertIn("sparkrun daemon is down", res.detail)


if __name__ == "__main__":
    unittest.main()
