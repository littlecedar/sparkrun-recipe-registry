"""Re-pin pipeline: the pin lands on the recipe, the boot records it, and a
same-window ABBA pair turns a re-pin item into a ship card the class can approve.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory import repin
from autofactory.autonomy import GATE_BYPASS_EVENT, resolve_owner_gates
from autofactory.benchmarks.receipts import MeasuredVerdict, evaluate_measured
from autofactory.db import FactoryDB
from autofactory.executor import (
    ExecutionRequest,
    ExecutionResult,
    ReadyContext,
    RecipeMeta,
    StagedBundle,
    WatchdogResult,
)
from autofactory.leases import LeaseManager
from autofactory.models import GateType, ItemKind, ItemStatus, Stage
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.inclusion import apply_inclusion_decision
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.pipeline.updates import land_findings
from autofactory.workspace import WorkspaceError
from tests.support import FakeSSHTransport, make_test_fleet_config
from tests.test_pipeline import _make_scripted_omp
from tests.test_workspace import _init_bare_and_source, _write_fake_sparkrun

OLD_REF = "ghcr.io/littlecedar/dgx-spark-llama-cpp:upstream-b80ec40@sha256:" + "54" * 32
NEW_REF = "ghcr.io/littlecedar/dgx-spark-llama-cpp:upstream-b80ec40@sha256:" + "e0" * 32
NEW_DIGEST = "sha256:" + "e0" * 32
PIN = {"field": "container", "from": OLD_REF, "to": NEW_REF}


def _recipe(pin: str) -> str:
    return (
        "description: re-pin fixture\n"
        "model: org/e2e-nvfp4\n"
        "model_revision: " + "a" * 40 + "\n"
        "runtime: sglang\n"
        f"container: {pin}\n"
    )


def _cell(tg: float) -> dict[str, object]:
    return {
        "concurrency": 1,
        "decode_measurable": True,
        "decode_reason": "",
        "pp_reason": "",
        "pp_ts_mean": 2100.0,
        "samples": 3,
        "tg_ts_mean": tg,
        "tg_ts_median": tg,
    }


QUALITY = {
    "axes": {
        "contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0},
        "house": {"score": 0.80, "passed": 3, "total": 4, "error_count": 0},
    }
}


class PinHelperTests(unittest.TestCase):
    def test_apply_pin_rewrites_the_container_line(self) -> None:
        text = _recipe(OLD_REF)
        self.assertEqual(repin.apply_pin(text, PIN), _recipe(NEW_REF))

    def test_apply_pin_rewrites_a_model_revision(self) -> None:
        old, new = "a" * 40, "b" * 40
        text = f"model: org/m\nmodel_revision: {old}\nruntime: vllm\n"
        self.assertEqual(
            repin.apply_pin(text, {"field": "model_revision", "from": old, "to": new}),
            f"model: org/m\nmodel_revision: {new}\nruntime: vllm\n",
        )

    def test_apply_pin_rewrites_a_dockerfile_arg(self) -> None:
        old, new = "c" * 40, "d" * 40
        text = f"FROM x\nARG UNO_LORA_REVISION={old}\n"
        self.assertEqual(
            repin.apply_pin(text, {"field": "UNO_LORA_REVISION", "from": old, "to": new}),
            f"FROM x\nARG UNO_LORA_REVISION={new}\n",
        )

    def test_apply_pin_refuses_an_ambiguous_or_absent_line(self) -> None:
        self.assertIsNone(repin.apply_pin(_recipe(OLD_REF), {**PIN, "from": "sha256:" + "00" * 32}))
        doubled = _recipe(OLD_REF) + f"container: {OLD_REF}\n"
        self.assertIsNone(repin.apply_pin(doubled, PIN))

    def test_resolved_pin_reads_the_digest_and_revision(self) -> None:
        resolved = repin.resolved_pin(_recipe(NEW_REF))
        self.assertEqual(resolved["digest"], NEW_DIGEST)
        self.assertEqual(resolved["model_revision"], "a" * 40)

    def test_aggregate_cells_means_the_rungs(self) -> None:
        payload = repin.aggregate_cells(
            [{"cells": [_cell(100.0)]}, {"cells": [_cell(104.0)]}]
        )
        self.assertEqual(payload["aggregate"], "mean")
        self.assertEqual(payload["cells"][0]["tg_ts_mean"], 102.0)
        self.assertEqual(payload["cells"][0]["samples"], 6)

    def test_aggregate_cells_carries_leg_failures_when_no_rung_was_measured(self) -> None:
        detail = "POST http://node.lan:8000/v1/systemone -> HTTP 503: model still loading"
        payload = repin.aggregate_cells(
            [
                {"ok": False, "cells": [], "detail": detail, "errors": [detail]},
                {"ok": False, "cells": [], "detail": detail, "errors": [detail]},
            ]
        )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["cells"], [])
        self.assertEqual(payload["rungs"], 0)
        self.assertIn(detail, payload["detail"])
        self.assertEqual(payload["errors"], [detail])
        verdict = evaluate_measured(
            lane_kind="decision",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=payload,
            quality={"not_applicable": "lane decision has no eval quality axes"},
        )
        self.assertFalse(verdict.measured)
        self.assertIn(detail, " ".join(verdict.reasons))

    def test_banded_quality_takes_the_band_from_the_baseline(self) -> None:
        baseline = {"axes": {"house": {"score": 0.90, "total": 4, "error_count": 0}}}
        banded = repin.banded_quality(QUALITY, baseline, 5.0)
        self.assertEqual(banded["axes"]["house"]["band"], 0.855)
        self.assertEqual(banded["bands_from"], "paired_baseline")

    def test_pair_cell_is_the_lowest_shared_rung(self) -> None:
        candidate = {"cells": [_cell(1.0)]}
        candidate["cells"].append({**_cell(2.0), "concurrency": 2})
        baseline = {"cells": [_cell(1.0)]}
        self.assertEqual(repin.pair_cell(candidate, baseline), 1)


class CardCreationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.repo = Path(tempfile.mkdtemp())
        (self.repo / "recipes" / "qwen4").mkdir(parents=True)
        (self.repo / "recipes" / "qwen4" / "arm.yaml").write_text("model: org/m\n")

    def tearDown(self) -> None:
        self.db.close()

    def _finding(self, proposed: dict) -> dict:
        return {
            "key": "k1",
            "finding_id": "k1",
            "check": "A",
            "check_class": "A:container-newer-release",
            "recipe_path": "recipes/qwen4/arm.yaml",
            "update_kind": "pin",
            "severity": "high",
            "evidence": {"pinned": OLD_REF, "observed": NEW_DIGEST, "last_measured_at": ""},
            "proposed_change": proposed,
            "reason": "newer digest",
        }

    def test_a_resolved_diff_is_the_card_pin_at_creation(self) -> None:
        res = land_findings(
            self.db,
            [self._finding({"field": "container", "from": OLD_REF, "to": NEW_REF})],
            report_run_id="r1",
            repo_dir=self.repo,
        )
        item = self.db.get_item(res.landed[0])
        self.assertEqual(item.spec["repin"], {"pin": PIN})

    def test_an_unresolved_diff_says_it_needs_an_agent(self) -> None:
        res = land_findings(
            self.db,
            [self._finding({})],
            report_run_id="r1",
            repo_dir=self.repo,
        )
        item = self.db.get_item(res.landed[0])
        self.assertEqual(item.spec["repin"]["preparation"], "agent_resolves_pin")


class PreprodPinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.bare, self.src = _init_bare_and_source(self.root)
        (self.src / "recipes" / "qwen4" / "repin-arm.yaml").write_text(_recipe(OLD_REF))
        import subprocess

        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "pin"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)
        self.fake_sr = _write_fake_sparkrun(self.root / "fake-sr", {"issues": []})

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _item(self):
        return self.db.create_item(
            item_id="item-repin",
            kind=ItemKind.REPIN,
            title="re-pin arm",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            recipe_path="recipes/qwen4/repin-arm.yaml",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            spec={"repin": {"pin": PIN}},
        )

    def test_preprod_applies_the_card_pin_before_authoring(self) -> None:
        omp = _make_scripted_omp(
            self.root / "omp-pre",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "pin applied",
            },
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertTrue(res.ok, res.error)
        workspace = Path(str(res.item.spec["workspace_path"]))
        self.assertIn(NEW_REF, (workspace / "recipes/qwen4/repin-arm.yaml").read_text())

    def test_preprod_refuses_a_recipe_that_lost_the_pin(self) -> None:
        omp = _make_scripted_omp(
            self.root / "omp-pre-bad",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "rewrote the recipe without the pin",
            },
            write_recipe=("recipes/qwen4/repin-arm.yaml", _recipe(OLD_REF)),
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws-bad",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertFalse(res.ok)
        self.assertIn("repin-pin-not-applied", res.error)


    def test_a_pinned_recipe_failing_validation_goes_to_troubleshooting_with_the_error(self) -> None:
        fake = _write_fake_sparkrun(
            self.root / "fake-sr-spelling",
            {
                "issues": [
                    {
                        "severity": "error",
                        "code": "british-spelling",
                        "line": 24,
                        "message": "non-American spelling 'license' in recipes/qwen4/repin-arm.yaml",
                    }
                ]
            },
            val_rc=1,
        )
        omp = _make_scripted_omp(
            self.root / "omp-pre-spelling",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "left the file as written",
            },
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws-spelling",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(fake),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.exec_status, "validation_failed")
        item = self.db.get_item("item-repin")
        # No retry ladder: re-running the same turn cannot fix a spelling error.
        self.assertEqual(item.status, ItemStatus.RUNNING)
        self.assertEqual(item.retry_count, 1)
        failure = item.spec["repin"]["validation_failure"]
        self.assertEqual(failure["error_code"], "british-spelling")
        self.assertEqual(failure["path"], "recipes/qwen4/repin-arm.yaml")
        self.assertEqual(failure["line"], 24)
        self.assertEqual(failure["pin"], PIN)
        retries = [
            e
            for e in self.db.list_recent_events(event_type="item.transitioned")
            if "retry" in str(e.payload.get("reason") or "")
        ]
        self.assertEqual(retries, [])


class _LegExecutor:
    """One boot per call; records every leg's recipe and can fail a chosen label."""

    def __init__(self, fail_labels: tuple[str, ...] = ()) -> None:
        self.recipes: list[str] = []
        self.run_ids: list[str] = []
        self.calls = 0
        self.fail_labels = fail_labels

    def execute(self, req: ExecutionRequest) -> ExecutionResult:
        self.calls += 1
        label = req.run_id.rsplit("-", 1)[-1]
        self.recipes.append(req.recipe_rel_path)
        self.run_ids.append(req.run_id)
        bundle = StagedBundle(
            run_id=req.run_id,
            remote_stage_dir=f"/stage/{req.run_id}",
            remote_recipe_path=f"/stage/{req.run_id}/{req.recipe_rel_path}",
            remote_profile_path="",
            remote_outputs_dir="",
            rewritten_shared_mods=(),
            uses_merged_shared_mods=False,
            recipe_meta=RecipeMeta(
                model="org/e2e-nvfp4",
                model_revision="a" * 40,
                runtime="sglang",
                port=8000,
                parallel=12,
            ),
            staged_relpaths=(),
        )
        if label in self.fail_labels:
            return ExecutionResult(
                status="boot_failed",
                run_id=req.run_id,
                detail="boot refused",
                teardown_clean=True,
                oom_verdict="unknown",
            )
        ctx = ReadyContext(
            run_id=req.run_id,
            endpoint="http://198.51.100.31:8000",
            task_id=f"tid-{label}",
            bundle=bundle,
            target_nodes=req.target_nodes,
            rank_containers=(),
            local_receipt_dir=req.local_receipt_dir,
        )
        if req.on_ready is not None:
            req.on_ready(ctx)
        return ExecutionResult(
            status="healthy",
            run_id=req.run_id,
            task_id=f"tid-{label}",
            endpoint=ctx.endpoint,
            bundle=bundle,
            watchdog=WatchdogResult(
                verdict="healthy", task_id=f"tid-{label}", ranks=(), elapsed_s=40.0, oom_verdict="clean"
            ),
            oom_verdict="clean",
            teardown_clean=True,
            stage_cleaned=True,
        )


class PerfPairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.ssh = FakeSSHTransport(self.fleet)
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.workspace = self.root / "ws"
        (self.workspace / "recipes" / "qwen4").mkdir(parents=True)
        (self.workspace / "recipes" / "qwen4" / "repin-arm.yaml").write_text(_recipe(NEW_REF))

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _item(self):
        return self.db.create_item(
            item_id="item-perf-repin",
            kind=ItemKind.REPIN,
            title="re-pin arm",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/repin-arm.yaml",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={"repin": {"pin": PIN}, "workspace_path": str(self.workspace)},
        )

    def _bench(self, tg_by_leg: dict[str, float], score_by_leg: dict[str, float]):
        calls = {"n": 0}
        order = ["a1", "b1", "b2", "a2"]

        def run(_it, _ctx, _tr, _lk):
            label = order[min(calls["n"], 3)]
            calls["n"] += 1
            quality = {
                "axes": {
                    "contract": QUALITY["axes"]["contract"],
                    "house": {
                        "score": score_by_leg[label],
                        "passed": 3,
                        "total": 4,
                        "error_count": 0,
                    },
                }
            }
            return {"ok": True, "cells": [_cell(tg_by_leg[label])]}, quality

        return run

    def _perf(self, executor, bench):
        return run_perf_stage(
            self.db,
            self.fleet,
            self.lm,
            executor,  # type: ignore[arg-type]
            self.ssh,
            self._item(),
            repo_dir=self.workspace,
            receipts_root=self.root / "receipts",
            benchmark_runner=bench,
        )

    def test_abba_pair_produces_the_four_evidence_pieces_and_approves(self) -> None:
        executor = _LegExecutor()
        res = self._perf(
            executor,
            self._bench(
                {"a1": 100.0, "b1": 104.0, "b2": 104.0, "a2": 100.0},
                {"a1": 0.80, "b1": 0.82, "b2": 0.82, "a2": 0.80},
            ),
        )
        self.assertTrue(res.ok and res.measured, res.error)
        self.assertEqual(len(executor.recipes), 4)
        self.assertEqual(
            [Path(r).name for r in executor.recipes],
            ["repin-arm.yaml", "repin-arm-baseline.yaml", "repin-arm-baseline.yaml", "repin-arm.yaml"],
        )
        candidate = res.receipt
        baseline = self.db.get_receipt(candidate.throughput["paired_baseline"]["receipt_id"])
        self.assertIsNotNone(baseline)
        self.assertEqual(candidate.throughput["paired_baseline"]["design"], "abba")
        self.assertEqual(candidate.image_digest, NEW_DIGEST)
        self.assertEqual(candidate.quality["axes"]["house"]["band"], 0.779)
        self.assertEqual(res.item.stage, Stage.INCLUSION_ASSESSMENT)

        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        block = gate.details["repin"]
        self.assertEqual(block["pin"]["to"], NEW_REF)
        self.assertEqual(block["performance"]["design"], "abba")
        classes = {"repin": True}
        policy = {gate_type: True for gate_type in ("post_fit", "ship_or_retire")}
        report = resolve_owner_gates(self.db, policy, classes)
        self.assertEqual([row["class"] for row in report["resolved"]], ["repin"])
        self.assertEqual(self.db.get_gate(gate.id).status.value, "approved")

    def test_a_quality_regression_refuses_at_the_gate(self) -> None:
        executor = _LegExecutor()
        res = self._perf(
            executor,
            self._bench(
                {"a1": 100.0, "b1": 100.0, "b2": 100.0, "a2": 100.0},
                {"a1": 0.60, "b1": 0.90, "b2": 0.90, "a2": 0.60},
            ),
        )
        self.assertTrue(res.measured)
        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        classes = {"repin": True}
        policy = {"post_fit": True, "ship_or_retire": True}
        self.assertEqual(resolve_owner_gates(self.db, policy, classes)["resolved"], [])
        reasons = [
            event.payload.get("reason")
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id, event_type="gate.auto_resolve_skipped"
            )
        ]
        self.assertTrue(any(str(r).startswith(repin.QUALITY_REGRESSION) for r in reasons))

    def test_a_media_lane_text_arm_measures_as_chat_with_the_media_note(self) -> None:
        recipe = (
            "description: media-lane text arm\n"
            "model: org/e2e-nvfp4\n"
            "model_revision: " + "a" * 40 + "\n"
            "runtime: llama-cpp\n"
            f"container: {NEW_REF}\n"
        )
        (self.workspace / "recipes" / "qwen4" / "repin-arm.yaml").write_text(recipe)
        lanes: list[str] = []

        def bench(_it, _ctx, _tr, lane):
            lanes.append(lane)
            return {"ok": True, "cells": [_cell(98.0)]}, {}

        item = self._item()
        self.db.update_item(
            item.id, expected_version=item.version, target_lane="media", actor="test"
        )
        res = run_perf_stage(
            self.db,
            self.fleet,
            self.lm,
            _LegExecutor(),  # type: ignore[arg-type]
            self.ssh,
            self.db.get_item(item.id),
            repo_dir=self.workspace,
            receipts_root=self.root / "receipts",
            benchmark_runner=bench,
        )
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(lanes, ["chat", "chat", "chat", "chat"])
        receipt = res.receipt
        self.assertTrue(receipt.measured)
        self.assertEqual(
            receipt.throughput["paired_baseline"]["design"], "abba"
        )
        self.assertIn("llama-cpp", receipt.throughput["media_task"]["skipped"])
        self.assertTrue(receipt.quality.get("not_applicable"))

    def test_a_decision_arm_pairs_its_req_per_sec_cells(self) -> None:
        recipe = (
            "description: decision arm\n"
            "model: LiquidAI/d1-2B-GGUF:Q8_0\n"
            "model_revision: " + "a" * 40 + "\n"
            "runtime: llama-cpp\n"
            f"container: {NEW_REF}\n"
        )
        (self.workspace / "recipes" / "qwen4" / "repin-arm.yaml").write_text(recipe)

        def bench(_it, _ctx, _tr, lane):
            self.assertEqual(lane, "decision")
            return {
                "ok": True,
                "cells": [
                    {
                        "concurrency": 1,
                        "requests": 4,
                        "succeeded": 4,
                        "correct": 4,
                        "failed": 0,
                        "wall_s": 0.4,
                        "req_per_sec": 9.2,
                        "accuracy": 1.0,
                    }
                ],
            }, {}

        item = self._item()
        self.db.update_item(
            item.id, expected_version=item.version, target_lane="decision", actor="test"
        )
        res = run_perf_stage(
            self.db,
            self.fleet,
            self.lm,
            _LegExecutor(),  # type: ignore[arg-type]
            self.ssh,
            self.db.get_item(item.id),
            repo_dir=self.workspace,
            receipts_root=self.root / "receipts",
            benchmark_runner=bench,
        )
        self.assertTrue(res.measured, res.detail)
        receipt = res.receipt
        self.assertTrue(receipt.measured)
        self.assertEqual(receipt.throughput["paired_baseline"]["cell"], 1)
        self.assertEqual(receipt.throughput["cells"][0]["req_per_sec"], 9.2)

    def test_an_incomplete_pair_is_unmeasured_not_a_parked_card(self) -> None:
        executor = _LegExecutor(fail_labels=("b1",))
        res = self._perf(
            executor,
            self._bench(
                {"a1": 100.0, "b1": 104.0, "b2": 104.0, "a2": 100.0},
                {"a1": 0.80, "b1": 0.82, "b2": 0.82, "a2": 0.80},
            ),
        )
        self.assertFalse(res.measured)
        self.assertEqual(res.item.stage, Stage.PERFORMANCE_ASSESSMENT)
        self.assertNotIn("paired_baseline", res.receipt.throughput)
        self.assertTrue(any("abba pair did not complete" in r for r in res.verdict.reasons))

    def test_an_unrevertible_pin_is_unmeasured(self) -> None:
        (self.workspace / "recipes" / "qwen4" / "repin-arm.yaml").write_text(_recipe(OLD_REF))
        res = self._perf(_LegExecutor(), self._bench(
            {"a1": 100.0, "b1": 100.0, "b2": 100.0, "a2": 100.0},
            {"a1": 0.80, "b1": 0.80, "b2": 0.80, "a2": 0.80},
        ))
        self.assertFalse(res.measured)
        self.assertTrue(
            any("no same-window baseline" in r for r in res.verdict.reasons),
            res.verdict.reasons,
        )


if __name__ == "__main__":
    unittest.main()


class _NoBootExecutor:
    """A linked card must never reach the fleet: any boot is the test failing."""

    def __init__(self) -> None:
        self.calls = 0

    def execute(self, req: ExecutionRequest) -> ExecutionResult:  # pragma: no cover - tripwire
        self.calls += 1
        raise AssertionError(f"linked card booted {req.run_id}")


class LinkedGroupTests(unittest.TestCase):
    """One pin move, one measurement: the owner boots, the links ride its receipts."""

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.ssh = FakeSSHTransport(self.fleet)
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.workspace = self.root / "ws"
        (self.workspace / "recipes" / "qwen4").mkdir(parents=True)
        for name in ("repin-arm.yaml", "repin-b.yaml", "repin-c.yaml"):
            (self.workspace / "recipes" / "qwen4" / name).write_text(_recipe(NEW_REF))

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _card(self, item_id: str, recipe: str, *, group: dict | None = None, pin: dict = PIN):
        spec: dict = {"repin": {"pin": dict(pin)}, "workspace_path": str(self.workspace)}
        if group is not None:
            spec["repin"]["group"] = group
        return self.db.create_item(
            item_id=item_id,
            kind=ItemKind.REPIN,
            title=f"re-pin {item_id}",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path=f"recipes/qwen4/{recipe}",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec=spec,
        )

    def _owner(self):
        return self._card(
            "item-owner",
            "repin-arm.yaml",
            group={"pin": PIN, "members": ["item-link-b", "item-link-c"]},
        )

    def _link(self, item_id: str, recipe: str, owner: str = "item-owner", **kwargs):
        return self._card(item_id, recipe, group={"owner": owner, "pin": PIN}, **kwargs)

    def _bench(self, tg: float = 100.0):
        order = ["a1", "b1", "b2", "a2"]
        calls = {"n": 0}

        def run(_it, _ctx, _tr, _lk):
            label = order[min(calls["n"], 3)]
            calls["n"] += 1
            quality = {
                "axes": {
                    "contract": QUALITY["axes"]["contract"],
                    "house": {
                        "score": 0.80 if label in {"a1", "a2"} else 0.82,
                        "passed": 3,
                        "total": 4,
                        "error_count": 0,
                    },
                }
            }
            return {"ok": True, "cells": [_cell(tg)]}, quality

        return run

    def _measure(self, item, executor, tg: float = 100.0):
        return run_perf_stage(
            self.db,
            self.fleet,
            self.lm,
            executor,  # type: ignore[arg-type]
            self.ssh,
            item,
            repo_dir=self.workspace,
            receipts_root=self.root / "receipts",
            benchmark_runner=self._bench(tg),
        )

    def test_one_pin_one_measurement_and_a_ship_gate_per_recipe(self) -> None:
        owner_res = self._measure(self._owner(), _LegExecutor())
        self.assertTrue(owner_res.measured, owner_res.detail)
        owner_receipt = owner_res.receipt
        link_executor = _NoBootExecutor()
        links = [
            self._measure(self._link("item-link-b", "repin-b.yaml"), link_executor),
            self._measure(self._link("item-link-c", "repin-c.yaml"), link_executor),
        ]
        self.assertEqual(link_executor.calls, 0)
        for res in links:
            self.assertTrue(res.measured, res.detail)
            self.assertEqual(res.item.stage, Stage.INCLUSION_ASSESSMENT)
            self.assertEqual(res.receipt.id, owner_receipt.id)

        recipes = {owner_res.item.recipe_path}
        for res in [owner_res, *links]:
            recipes.add(res.item.recipe_path)
            gate = self.db.open_gate(
                res.item.id,
                GateType.SHIP_OR_RETIRE,
                "ship",
                details={"recommendation": "ship"},
            )
            block = gate.details["repin"]
            self.assertEqual(block["boot_receipt"], owner_receipt.id)
            self.assertEqual(
                block["performance"]["candidate_receipt"], owner_receipt.id
            )
        self.assertEqual(len(recipes), 3)
        report = resolve_owner_gates(
            self.db,
            {"post_fit": True, "ship_or_retire": True},
            {"repin": True},
        )
        self.assertEqual([row["class"] for row in report["resolved"]], ["repin"] * 3)

    def test_a_linked_card_with_a_different_serving_identity_measures_itself(self) -> None:
        # The two cards share a weight pin but their recipes pin different
        # container digests: the owner's receipt cannot attest this serving, so
        # the card must boot its own measurement keyed to its own recipe.
        rev_pin = {"field": "model_revision", "from": "b" * 40, "to": "a" * 40}
        owner = self._card(
            "item-owner",
            "repin-arm.yaml",
            group={"pin": rev_pin, "members": ["item-link-b"]},
            pin=rev_pin,
        )
        owner_res = self._measure(owner, _LegExecutor())
        self.assertTrue(owner_res.measured, owner_res.detail)
        link = self._link("item-link-b", "repin-b.yaml", pin=rev_pin)
        other_ref = NEW_REF[:-2] + "ab"
        (self.workspace / "recipes" / "qwen4" / "repin-b.yaml").write_text(
            _recipe(other_ref)
        )
        executor = _LegExecutor()
        res = self._measure(link, executor)
        self.assertTrue(res.measured, res.detail)
        self.assertGreater(executor.calls, 0)
        self.assertFalse(repin.is_linked(self.db.get_item(link.id)))
        self.assertNotEqual(res.receipt.id, owner_res.receipt.id)
        self.assertEqual(res.receipt.recipe_path, "recipes/qwen4/repin-b.yaml")
        self.assertEqual(res.receipt.image_digest, "sha256:" + "e0" * 31 + "ab")
        self.assertEqual(res.receipt.model_revision, "a" * 40)

    def test_a_solo_owner_with_a_group_and_no_owner_measures_itself(self) -> None:
        owner = self._owner()
        self.assertFalse(repin.is_linked(owner))
        executor = _LegExecutor()
        res = self._measure(owner, executor)
        self.assertTrue(res.measured, res.detail)
        self.assertNotEqual(res.error, repin.LINK_PIN_MISMATCH)
        self.assertEqual(len(executor.run_ids), 4)
        self.assertGreater(executor.calls, 0)
        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        block = gate.details["repin"]
        self.assertNotIn(repin.LINK_PIN_MISMATCH, block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)
        self.assertEqual(block["performance"]["candidate_receipt"], res.receipt.id)

    def test_a_solo_promoted_card_measures_its_own_pin(self) -> None:
        # A promoted owner card carries {"pin", "members"} and no "owner": it owns
        # its measurement and must boot, not read as a link with an empty owner.
        solo = self._card(
            "item-solo", "repin-arm.yaml", group={"pin": PIN, "members": []}
        )
        self.assertFalse(repin.is_linked(solo))
        res = self._measure(solo, _LegExecutor())
        self.assertTrue(res.ok, res.error)
        self.assertTrue(res.measured, res.detail)
        self.assertIsNotNone(res.receipt)
        block = repin.evidence(self.db, res.item)
        self.assertNotIn(repin.LINK_PIN_MISMATCH, block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)
        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        self.assertEqual(gate.details["repin"]["boot_receipt"], res.receipt.id)

    def test_a_linked_card_waits_without_booting_until_the_owner_measured(self) -> None:
        self._owner()
        executor = _NoBootExecutor()
        res = self._measure(self._link("item-link-b", "repin-b.yaml"), executor)
        self.assertTrue(res.deferred, res.error)
        self.assertFalse(res.measured)
        self.assertEqual(executor.calls, 0)
        self.assertEqual(res.item.stage, Stage.PERFORMANCE_ASSESSMENT)

    def test_an_owner_card_measures_itself_and_evidences_its_own_receipt(self) -> None:
        owner = self._card(
            "item-owner",
            "repin-arm.yaml",
            group={"pin": PIN, "members": ["item-link-b"]},
        )
        executor = _LegExecutor()
        res = self._measure(owner, executor)
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.measured, res.detail)
        self.assertTrue(executor.recipes)
        self.assertEqual(res.receipt.item_id, "item-owner")
        self.assertFalse(
            [
                event
                for event in self.db.list_recent_events(event_type="item.repin_link_broken")
                if event.entity_id == "item-owner"
            ]
        )
        block = repin.evidence(self.db, self.db.get_item("item-owner"))
        self.assertNotIn("link_pin_mismatch", block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)
        self.assertEqual(block["performance"]["candidate_receipt"], res.receipt.id)

        link_executor = _NoBootExecutor()
        link_res = self._measure(
            self._link("item-link-b", "repin-b.yaml"), link_executor
        )
        self.assertTrue(link_res.measured, link_res.detail)
        self.assertEqual(link_executor.calls, 0)
        self.assertEqual(link_res.receipt.id, res.receipt.id)

    def test_a_linked_card_whose_owner_left_unmeasured_fails_loudly(self) -> None:
        owner = self._owner()
        self.db.transition_item(
            owner.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=owner.version,
            actor="test",
        )
        executor = _NoBootExecutor()
        res = self._measure(self._link("item-link-b", "repin-b.yaml"), executor)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "linked_owner_closed")
        self.assertEqual(executor.calls, 0)

    def test_a_linked_card_whose_pin_drifted_is_refused_by_perf_and_by_the_gate(self) -> None:
        owner_res = self._measure(self._owner(), _LegExecutor())
        self.assertTrue(owner_res.measured)
        link = self._link("item-link-b", "repin-b.yaml")
        drifted = {"field": "container", "from": OLD_REF, "to": NEW_REF[:-2] + "ff"}
        self.db.update_item(
            link.id,
            expected_version=link.version,
            spec={**link.spec, "repin": {**link.spec["repin"], "pin": drifted}},
            actor="test",
        )
        executor = _NoBootExecutor()
        res = self._measure(self.db.get_item(link.id), executor)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, repin.LINK_PIN_MISMATCH)
        self.assertEqual(executor.calls, 0)

        drifted_item = self.db.get_item(link.id)
        gate = self.db.open_gate(
            drifted_item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        self.assertEqual(
            gate.details["repin"]["link_pin_mismatch"]["owner"], "item-owner"
        )
        report = resolve_owner_gates(
            self.db, {"post_fit": True, "ship_or_retire": True}, {"repin": True}
        )
        self.assertEqual(report["resolved"], [])
        reasons = [
            str(event.payload.get("reason"))
            for event in self.db.list_recent_events(
                entity_type="gate", entity_id=gate.id, event_type="gate.auto_resolve_skipped"
            )
        ]
        self.assertTrue(any(r.startswith(repin.LINK_PIN_MISMATCH) for r in reasons))

    def test_an_owner_card_carrying_a_members_list_measures_and_has_no_mismatch(self) -> None:
        # The owner's group block has no "owner" key: it is the measurement owner,
        # not a linked card, and must measure rather than refuse.
        owner = self._card(
            "item-owner",
            "repin-arm.yaml",
            group={"pin": PIN, "members": ["item-link-b"]},
        )
        executor = _LegExecutor()
        res = self._measure(owner, executor)
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(res.item.stage, Stage.INCLUSION_ASSESSMENT)
        self.assertEqual(len(executor.run_ids), 4)
        self.assertIsNotNone(res.receipt)
        self.assertEqual(
            self.db.list_recent_events(
                entity_type="item",
                entity_id=owner.id,
                event_type="item.repin_link_broken",
            ),
            [],
        )
        self.assertNotIn(
            "link_pin_mismatch", repin.evidence(self.db, self.db.get_item(owner.id))
        )
        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        block = gate.details["repin"]
        self.assertNotIn("link_pin_mismatch", block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)
        self.assertEqual(block["performance"]["candidate_receipt"], res.receipt.id)

        # The member named by the owner's group block rides that receipt
        # without booting a second measurement.
        link_executor = _NoBootExecutor()
        link_res = self._measure(
            self._link("item-link-b", "repin-b.yaml"), link_executor
        )
        self.assertTrue(link_res.measured, link_res.detail)
        self.assertEqual(link_executor.calls, 0)
        self.assertEqual(link_res.receipt.id, res.receipt.id)

    def test_a_linked_card_whose_owner_is_missing_is_refused_by_perf_and_by_the_gate(
        self,
    ) -> None:
        executor = _NoBootExecutor()
        res = self._measure(
            self._link("item-link-b", "repin-b.yaml", owner="item-ghost"), executor
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.error, repin.LINK_PIN_MISMATCH)
        self.assertEqual(executor.calls, 0)
        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        self.assertEqual(
            gate.details["repin"]["link_pin_mismatch"]["owner"], "item-ghost"
        )
    def test_an_owner_card_with_an_empty_group_boots_once(self) -> None:
        # Ingest's owner shape carries no "owner" key, so the card owns its boot.
        owner = self._card(
            "item-owner", "repin-arm.yaml", group={"pin": PIN, "members": []}
        )
        executor = _LegExecutor()
        res = self._measure(owner, executor)
        self.assertTrue(res.ok, res.error or res.detail)
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(len(executor.run_ids), 4)
        self.assertEqual(res.item.stage, Stage.INCLUSION_ASSESSMENT)

    def test_an_owner_card_with_members_boots_once_and_records_its_own_evidence(self) -> None:
        owner = self._card(
            "item-owner",
            "repin-arm.yaml",
            group={"pin": PIN, "members": ["item-link-b"]},
        )
        executor = _LegExecutor()
        res = self._measure(owner, executor)
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(len(executor.run_ids), 4)
        block = repin.evidence(self.db, self.db.get_item(owner.id))
        self.assertNotIn("link_pin_mismatch", block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)

    def test_a_promoted_card_with_members_but_no_owner_measures_on_its_own_receipts(self) -> None:
        item = self._card(
            "item-promoted",
            "repin-b.yaml",
            group={"pin": PIN, "members": ["item-link-b"]},
        )
        self.assertIsNone(repin.group_of(item))
        self.assertFalse(repin.is_linked(item))
        executor = _LegExecutor()
        res = self._measure(item, executor)
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(len(executor.run_ids), 4)

        gate = self.db.open_gate(
            res.item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        block = gate.details["repin"]
        self.assertNotIn("link_pin_mismatch", block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)
        self.assertEqual(block["performance"]["candidate_receipt"], res.receipt.id)
        report = resolve_owner_gates(
            self.db,
            {"post_fit": True, "ship_or_retire": True},
            {"repin": True},
        )
        self.assertEqual([row["class"] for row in report["resolved"]], ["repin"])

    def test_a_linked_card_cannot_be_retired(self) -> None:
        self._owner()
        link = self._link("item-link-b", "repin-b.yaml")
        with self.assertRaises(WorkspaceError) as caught:
            apply_inclusion_decision(
                self.db,
                link,
                decision="retire",
                source_repo=self.root / "src",
                workspaces_root=self.root / "ws",
            )
        self.assertIn("item-owner", str(caught.exception))
        self.assertIn("shipping its own PR", str(caught.exception))

    def test_the_group_spends_four_boots_where_two_pins_spend_eight(self) -> None:
        shared = _LegExecutor()
        owner_res = self._measure(self._owner(), shared)
        self.assertTrue(owner_res.measured, owner_res.detail)
        link_res = self._measure(
            self._link("item-link-b", "repin-b.yaml"), _NoBootExecutor()
        )
        self.assertTrue(link_res.measured, link_res.detail)
        self.assertEqual(len(shared.run_ids), 4)

        # Negative control: the same two cards on different pins would each boot.
        other_pin = {"field": "container", "from": OLD_REF, "to": NEW_REF[:-2] + "ab"}
        (self.workspace / "recipes" / "qwen4" / "repin-c.yaml").write_text(
            _recipe(other_pin["to"])
        )
        separate = _LegExecutor()
        other_res = self._measure(
            self._card("item-other", "repin-c.yaml", pin=other_pin), separate
        )
        self.assertTrue(other_res.measured, other_res.detail)
        self.assertEqual(len(separate.run_ids), 4)
        self.assertEqual(len(shared.run_ids) + len(separate.run_ids), 8)

    def test_the_promoted_owner_carrying_a_group_boots_like_any_owner(self) -> None:
        # repin_ingest promotes the owner with pin+members and deliberately no
        # "owner" key; that card must not be treated as a link.
        owner = self._card("item-owner", "repin-arm.yaml", group={"pin": PIN, "members": []})
        executor = _LegExecutor()
        res = self._measure(owner, executor)
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(len(executor.run_ids), 4)  # one same-window pair, like any owner
        broken = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=owner.id)
            if e.event_type == "item.repin_link_broken"
        ]
        self.assertEqual(broken, [])

    def test_the_promoted_owners_ship_gate_carries_its_own_receipts(self) -> None:
        owner = self._card("item-owner", "repin-arm.yaml", group={"pin": PIN, "members": []})
        res = self._measure(owner, _LegExecutor())
        self.assertTrue(res.measured, res.detail)
        gate = self.db.open_gate(
            owner.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        block = gate.details["repin"]
        self.assertNotIn("link_pin_mismatch", block)
        self.assertEqual(block["boot_receipt"], res.receipt.id)
        report = resolve_owner_gates(
            self.db,
            {"post_fit": True, "ship_or_retire": True},
            {"repin": True},
        )
        self.assertEqual([row["class"] for row in report["resolved"]], ["repin"])


class AutoApprovedShipTests(unittest.TestCase):
    """A creation-bypassed ship carries an event, not a gate row; it still ships."""

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.bare, self.src = _init_bare_and_source(self.root)
        (self.src / "recipes" / "qwen4" / "repin-arm.yaml").write_text(_recipe(OLD_REF))
        import subprocess

        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "pin"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _bypassed_ship(self, evidence=None):
        pre = self.root / "pre"
        (pre / "recipes" / "qwen4").mkdir(parents=True)
        (pre / "recipes" / "qwen4" / "repin-arm.yaml").write_text(_recipe(NEW_REF))
        item = self.db.create_item(
            item_id="item-auto-ship",
            kind=ItemKind.REPIN,
            title="re-pin auto ship",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/repin-arm.yaml",
            pr_url="https://github.com/littlecedar/registry/pull/336",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={"repin": {"pin": dict(PIN)}, "workspace_path": str(pre)},
        )
        self.event = self.db.append_event(
            "item",
            item.id,
            GATE_BYPASS_EVENT,
            actor="autonomy",
            payload={
                "gate_type": GateType.SHIP_OR_RETIRE.value,
                "class": "repin",
                "decision": "approve",
                "recommendation": "ship",
                "evidence": (
                    {"repin": {"pin": dict(PIN)}} if evidence is None else evidence
                ),
                "details": {},
                "policy": {"auto_approve": True, "class": "repin"},
                "from_stage": Stage.PERFORMANCE_ASSESSMENT.value,
                "to_stage": Stage.INCLUSION_ASSESSMENT.value,
                "to_status": ItemStatus.RUNNING.value,
            },
        )
        return item

    def test_a_bypassed_ship_uses_the_event_pin_and_reaches_done(self) -> None:
        item = self._bypassed_ship()
        self.assertEqual(
            self.db.list_gates(item_id=item.id, gate_type=GateType.SHIP_OR_RETIRE), []
        )
        res = apply_inclusion_decision(
            self.db,
            item,
            decision="ship",
            source_repo=self.src,
            workspaces_root=self.root / "ws",
            push_branch=False,
            open_pr=False,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.item.stage, Stage.DONE)
        reclaims = self.db.list_reclaims()
        self.assertEqual(len(reclaims), 1)
        record = reclaims[0]
        self.assertEqual(record.gate_id, "auto:" + str(self.event.id))
        self.assertEqual(record.kind, "container")
        self.assertEqual(record.old_value, OLD_REF)
        self.assertEqual(record.old_ref, OLD_REF)
        self.assertEqual(record.new_value, NEW_REF)
        self.assertEqual(record.reclaim_state, "pending")

    def test_a_bypassed_ship_without_pin_evidence_still_reaches_done(self) -> None:
        item = self._bypassed_ship(evidence={})
        res = apply_inclusion_decision(
            self.db,
            item,
            decision="ship",
            source_repo=self.src,
            workspaces_root=self.root / "ws",
            push_branch=False,
            open_pr=False,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.item.stage, Stage.DONE)
        self.assertEqual(self.db.list_reclaims(), [])

    def test_a_bypassed_ship_survives_supersession_failure(self) -> None:
        item = self._bypassed_ship()
        with mock.patch(
            "autofactory.pipeline.inclusion.reclaim_mod.record_ship_supersession",
            side_effect=RuntimeError("boom"),
        ):
            res = apply_inclusion_decision(
                self.db,
                item,
                decision="ship",
                source_repo=self.src,
                workspaces_root=self.root / "ws",
                push_branch=False,
                open_pr=False,
            )
        self.assertTrue(res.ok)
        self.assertEqual(res.item.stage, Stage.DONE)
        self.assertEqual(self.db.list_reclaims(), [])
        failed = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "reclaim.record_failed"
        ]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].payload["gate_id"], str(self.event.id))
        self.assertIn("boom", failed[0].payload["error"])
