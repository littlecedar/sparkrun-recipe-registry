"""End-to-end mocked 5-stage happy-path test (Discovery -> Fit -> PreProd -> Perf -> Inclusion -> PR)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.executor import ArmExecutor, ExecutionRequest, ExecutionResult, ReadyContext, RecipeMeta, StagedBundle
from autofactory.leases import LeaseManager
from autofactory.models import GateType, ItemKind, ItemStatus, LicenseStatus, Stage, Track
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.discovery import run_discovery_sweep
from autofactory.pipeline.fit import HFCheckpointInfo, run_fit_stage
from autofactory.pipeline.inclusion import apply_inclusion_decision, run_inclusion_assessment
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.runtime import FactoryRuntime
from autofactory.watchdog import WatchdogResult
from tests.support import FakeSSHTransport, make_test_fleet_config, with_working_conditions
from tests.test_pipeline import _make_scripted_omp
from tests.test_workspace import _git, _init_bare_and_source, _write_fake_gh, _write_fake_sparkrun


class _StubExecutor:
    """Fast deterministic executor stub invoking on_ready and reporting clean all-rank teardown."""

    def __init__(self) -> None:
        self.profile_rel_paths: list[str] = []

    def execute(self, req: ExecutionRequest) -> ExecutionResult:
        self.profile_rel_paths.append(req.profile_rel_path)
        bundle = StagedBundle(
            run_id=req.run_id,
            remote_stage_dir=f"/home/op/.local/share/autofactory-stage/{req.run_id}",
            remote_recipe_path=f"/home/op/.local/share/autofactory-stage/{req.run_id}/{req.recipe_rel_path}",
            remote_profile_path=f"/home/op/.local/share/autofactory-stage/{req.run_id}/benchmarking/standard-suite.yaml",
            remote_outputs_dir=f"/home/op/.local/share/autofactory-stage/{req.run_id}/outputs",
            rewritten_shared_mods=(),
            uses_merged_shared_mods=False,
            recipe_meta=RecipeMeta(model="org/e2e-nvfp4", model_revision="a" * 40, runtime="sglang", port=8000, parallel=12),
            staged_relpaths=(),
        )
        ctx = ReadyContext(
            run_id=req.run_id,
            endpoint="http://198.51.100.31:8000",
            task_id="e2etid",
            bundle=bundle,
            target_nodes=req.target_nodes,
            rank_containers=(),
            local_receipt_dir=req.local_receipt_dir,
        )
        if req.on_ready is not None:
            req.on_ready(ctx)
        wd = WatchdogResult(verdict="healthy", task_id="e2etid", ranks=(), elapsed_s=42.5, oom_verdict="clean")
        return ExecutionResult(
            status="healthy",
            run_id=req.run_id,
            task_id="e2etid",
            endpoint=ctx.endpoint,
            bundle=bundle,
            watchdog=wd,
            oom_verdict="clean",
            teardown_clean=True,
            stage_cleaned=True,
        )


class EndToEndFiveStageTests(unittest.TestCase):
    def test_end_to_end_five_stage_happy_path_with_all_gates(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        fleet = make_test_fleet_config()
        db.sync_nodes_from_fleet(fleet)
        lm = LeaseManager(db, fleet)
        api = FactoryAPI(db, lease_manager=lm)
        ssh = FakeSSHTransport(fleet)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
            fake_gh = _write_fake_gh(root / "fake-gh")
            tdir = root / "transcripts"

            # Stage 1: Discovery
            omp_disc = _make_scripted_omp(
                root / "omp-disc",
                {
                    "candidates": [
                        {
                            "title": "E2E NVFP4 Model",
                            "kind": "model",
                            "model_repo": "org/e2e-nvfp4",
                            "model_revision": "a" * 40,
                            "runtime_name": "sglang",
                            "license": "apache-2.0",
                            "quantization": "nvfp4",
                            "source_urls": ["https://huggingface.co/org/e2e-nvfp4"],
                            "rationale": "NVFP4 weights fit 1x Spark.",
                        }
                    ]
                },
            )
            d_res = run_discovery_sweep(db, OmpRunner(omp_bin=str(omp_disc)), repo_dir=src, transcript_dir=tdir, run_id="d1")
            self.assertTrue(d_res.ok)
            item = d_res.discovered[0]
            self.assertEqual(item.stage, Stage.INTAKE_NEW)
            # Operator promote: discovery intake -> production fit_assessment, then
            # the scheduler may dispatch it.
            item = db.transition_item(
                item.id,
                to_track=Track.PRODUCTION,
                to_stage=Stage.FIT_ASSESSMENT,
                to_status=ItemStatus.QUEUED,
                expected_version=item.version,
            )
            self.assertEqual(item.stage, Stage.FIT_ASSESSMENT)

            # Stage 2: Fit Assessment -> pauses at post_fit gate
            item = db.transition_item(item.id, to_status=ItemStatus.RUNNING, expected_version=item.version)
            omp_fit = _make_scripted_omp(
                root / "omp-fit",
                {
                    "fit": "yes",
                    "target_lane": "qwen4",
                    "node_cost": 1,
                    "tp": 1,
                    "pp": 1,
                    "memory_risky": False,
                    "license_status": "permissive",
                    "estimate_h": 1.0,
                    "needs_download": True,
                    "needs_container_build": False,
                    "proposed_runtime": "sglang",
                    "rationale": "Clean 1x Spark fit.",
                },
            )
            f_res = run_fit_stage(
                db,
                OmpRunner(omp_bin=str(omp_fit)),
                item,
                repo_dir=src,
                transcript_dir=tdir,
                hf_inspector=lambda _r, _v: HFCheckpointInfo(
                    model_repo="org/e2e-nvfp4",
                    revision="a" * 40,
                    total_size_bytes=20 * (1024**3),
                    gated=False,
                    license_name="apache-2.0",
                    license_status=LicenseStatus.PERMISSIVE,
                ),
            )
            self.assertTrue(f_res.ok)
            self.assertEqual(f_res.opened_gates, ())
            item = db.get_item(item.id)
            assert item is not None
            self.assertEqual(item.stage, Stage.PRE_PRODUCTION)

            # Stage 3: Pre-Production -> pauses at asset_acquisition -> approve -> authors & validates
            item = db.transition_item(item.id, to_status=ItemStatus.RUNNING, expected_version=item.version)
            omp_pre = _make_scripted_omp(
                root / "omp-pre",
                {
                    "recipe_path": "recipes/qwen4/e2e-nvfp4-sglang.yaml",
                    "mod_paths": [],
                    "model_repo": "org/e2e-nvfp4",
                    "model_revision": "a" * 40,
                    "notes": "authored cleanly",
                },
                write_recipe=(
                    "recipes/qwen4/e2e-nvfp4-sglang.yaml",
                    "description: E2E test recipe\nmodel: org/e2e-nvfp4\nmodel_revision: " + "a" * 40 + "\nruntime: sglang\n",
                ),
            )
            pp1 = run_preprod_stage(
                db,
                OmpRunner(omp_bin=str(omp_pre)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=tdir,
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(True, False, "download"),
            )
            self.assertTrue(pp1.ok)
            self.assertEqual(pp1.exec_status, "waiting_asset")
            asset = db.find_live_asset_item(
                f"download:org/e2e-nvfp4@{'a' * 40}"
            )
            assert asset is not None
            self.assertEqual(asset.kind, ItemKind.ASSET)
            self.assertIn(item.id, db.get_blocked(asset.id))
            # Complete the acquisition card, then re-dispatch the consumer.
            db.transition_item(
                asset.id,
                to_status=ItemStatus.RUNNING,
                expected_status=ItemStatus.QUEUED,
            )
            db.transition_item(
                asset.id,
                to_stage=Stage.DONE,
                to_status=ItemStatus.DONE,
                expected_status=ItemStatus.RUNNING,
                reason="e2e asset acquired",
            )
            item = db.get_item(item.id)
            assert item is not None
            item = db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_version=item.version
            )
            pp2 = run_preprod_stage(
                db,
                OmpRunner(omp_bin=str(omp_pre)),
                item,
                source_repo=src,
                workspaces_root=root / "ws",
                transcript_dir=tdir,
                sparkrun_bin=str(fake_sr),
                asset_checker=lambda _i: AssetCheckResult(False, False),
            )
            self.assertTrue(pp2.ok, pp2.error)
            self.assertEqual(pp2.item.stage, Stage.PERFORMANCE_ASSESSMENT)

            # Stage 4: Performance Assessment (100% deterministic Python)
            item = db.transition_item(pp2.item.id, to_status=ItemStatus.RUNNING, expected_version=pp2.item.version)
            stub_exec = _StubExecutor()
            perf_res = run_perf_stage(
                db,
                fleet,
                lm,
                stub_exec,  # type: ignore[arg-type]
                ssh,
                item,
                repo_dir=src,
                receipts_root=root / "receipts",
                benchmark_runner=lambda _it, _ctx, _tr, _lk: (
                    with_working_conditions({
                        "ok": True,
                        "cells": [{"concurrency": 1, "samples": 2, "tg_ts_mean": 92.4, "decode_measurable": True}],
                    }),
                    {"ok": True, "axes": {"contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0}}},
                ),
            )
            self.assertTrue(perf_res.ok and perf_res.measured, perf_res.error)
            self.assertEqual(perf_res.item.stage, Stage.INCLUSION_ASSESSMENT)
            self.assertEqual(stub_exec.profile_rel_paths, ["benchmarking/concurrency-ladder.yaml"])
            ladder = Path(__file__).resolve().parents[2] / "benchmarking" / "concurrency-ladder.yaml"
            self.assertIn("framework: llama-benchy", ladder.read_text(encoding="utf-8"))

            # Stage 5: Inclusion Assessment -> ship_or_retire gate -> approve -> PR published!
            item = db.transition_item(perf_res.item.id, to_status=ItemStatus.RUNNING, expected_version=perf_res.item.version)
            omp_inc = _make_scripted_omp(
                root / "omp-inc",
                {
                    "recommendation": "ship",
                    "target_lane": "qwen4",
                    "readme_row_md": "| `recipes/qwen4/e2e-nvfp4-sglang.yaml` | E2E NVFP4 | 92.4 t/s |",
                    "readme_flags": ["fast"],
                    "footnote_md": "- `e2e-nvfp4-sglang`: 92.4 t/s verified.",
                    "attic_reason": "",
                    "summary": "Fast and verified.",
                },
            )
            inc1 = run_inclusion_assessment(db, OmpRunner(omp_bin=str(omp_inc)), item, repo_dir=src, transcript_dir=tdir)
            self.assertTrue(inc1.ok and inc1.gate is not None)
            self.assertEqual(inc1.gate.gate_type, GateType.SHIP_OR_RETIRE)

            self.assertEqual(api.handle("POST", f"/api/gates/{inc1.gate.id}/ship", {"actor": "op"}).status, 200)
            gate = db.get_gate(inc1.gate.id)
            assert gate is not None
            self.assertEqual(gate.details["recommendation"], "ship")
            item = db.get_item(item.id)
            assert item is not None
            item = db.transition_item(item.id, to_status=ItemStatus.RUNNING, expected_version=item.version)
            inc2 = apply_inclusion_decision(
                db,
                item,
                decision=str(gate.details["recommendation"]),
                source_repo=bare,
                workspaces_root=root / "ws-pr",
                gh_bin=str(fake_gh),
                push_branch=True,
                open_pr=True,
            )
            self.assertTrue(inc2.ok)
            self.assertEqual(inc2.item.stage, Stage.INCLUSION_ASSESSMENT)
            self.assertEqual(inc2.item.status, ItemStatus.AWAITING_MERGE)
            self.assertEqual(inc2.item.shipped_at, "")
            self.assertEqual(inc2.item.pr_url, "https://github.com/example/repo/pull/42")
            self.assertIn(f"autofactory/{item.id}", _git(bare, "branch", "--list"))
        db.close()


class TroubleshootingE2ETests(unittest.TestCase):
    """Real runtime + fake triage agent: a transient failure retries, then the stage succeeds."""

    def test_failed_stage_triage_retry_then_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            paths = SimpleNamespace(
                repo_dir=repo,
                state_dir=root / "state",
                sessions_dir=root / "state" / "sessions",
                workspaces_dir=root / "state" / "workspaces",
                receipts_dir=root / "state" / "receipts",
            )
            app = SimpleNamespace(
                paths=paths,
                omp=SimpleNamespace(
                    binary="omp",
                    default_model="@task",
                    stages={},
                ),
                scheduler=SimpleNamespace(max_parallel_runs=1, discovery_interval_s=0.0),
                sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
                github=SimpleNamespace(gh_binary="gh"),
                troubleshooting=SimpleNamespace(
                    actor="triage-agent",
                    max_attempts=3,
                    max_reassessments=2,
                    episode_deadline_s=7200,
                    dispatcher="inline",
                ),
            )
            cfg = SimpleNamespace(app=app, fleet=make_test_fleet_config())
            db = FactoryDB(":memory:")
            db.initialize()
            db.sync_nodes_from_fleet(cfg.fleet)
            rt = FactoryRuntime(
                cfg=cfg,
                db=db,
                transport=mock.Mock(),
                lease_manager=mock.Mock(),
                omp=mock.Mock(),
                executor=mock.Mock(),
            )
            try:
                item = db.create_item(
                    kind=ItemKind.MODEL,
                    title="e2e triage",
                    stage=Stage.FIT_ASSESSMENT,
                    status=ItemStatus.QUEUED,
                )
                item = db.transition_item(item.id, to_status=ItemStatus.RUNNING)
                payload = {
                    "action": "retry",
                    "reason": "fleeting ssh reset",
                    "confidence": "high",
                    "edits": [],
                    "target_stage": "",
                    "retry_scope": "stage",
                }
                with mock.patch.object(
                    rt,
                    "_run_triage_turn",
                    return_value=SimpleNamespace(
                        ok=True, payload=payload, cost_usd=0.03, transcript_path="/tmp/e2e.jsonl"
                    ),
                ):
                    rt._run_guarded(
                        lambda _i: SimpleNamespace(ok=False, error="ssh reset"), item
                    )
                self.assertEqual(db.get_item(item.id).status, ItemStatus.QUEUED)
                self.assertEqual(db.list_gates(item_id=item.id), [])

                item = db.transition_item(item.id, to_status=ItemStatus.RUNNING)

                def succeed(i):
                    return db.transition_item(
                        i.id,
                        to_stage=Stage.PRE_PRODUCTION,
                        to_status=ItemStatus.QUEUED,
                        expected_status=ItemStatus.RUNNING,
                        actor="handler",
                    )

                rt._run_guarded(succeed, item)
                final = db.get_item(item.id)
                self.assertEqual(final.stage, Stage.PRE_PRODUCTION)
                self.assertEqual(final.status, ItemStatus.QUEUED)
                self.assertEqual(db.list_gates(item_id=item.id), [])
                actions = [
                    e
                    for e in db.list_events(entity_type="item", entity_id=item.id)
                    if e.event_type == "troubleshooting.action"
                ]
                self.assertEqual([a.payload["action"] for a in actions], ["retry"])
                self.assertEqual({a.actor for a in actions}, {"triage-agent"})
            finally:
                rt.shutdown()
                db.close()


if __name__ == "__main__":
    unittest.main()
