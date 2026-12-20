"""Re-pin pipeline: the pin lands on the recipe, the boot records it, and a
same-window ABBA pair turns a re-pin item into a ship card the class can approve.
"""

from __future__ import annotations

from pathlib import Path
import shutil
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
from autofactory.models import GateStatus, GateType, ItemKind, ItemStatus, Stage
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.inclusion import apply_inclusion_decision
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.pipeline.updates import land_findings
from autofactory.workspace import WorkspaceError
from tests.support import FakeSSHTransport, make_test_fleet_config, with_working_conditions
from tests.test_pipeline import _make_scripted_omp
from tests.test_workspace import _init_bare_and_source, _write_fake_sparkrun

OLD_REF = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "54" * 32
NEW_REF = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "e0" * 32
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

    def test_aggregate_cells_preserves_two_pass_working_conditions(self) -> None:
        first = with_working_conditions({"ok": True, "cells": [_cell(100.0)]})
        second = with_working_conditions({"ok": True, "cells": [_cell(104.0)]})
        payload = repin.aggregate_cells([first, second])
        wc = payload["working_conditions"]
        self.assertEqual(wc["order"], ["cold", "preheat", "warm"])
        self.assertEqual(wc["primary"], "warm")
        self.assertEqual(wc["preheat"]["requests"], 2)
        self.assertTrue(wc["preheat"]["ok"])
        self.assertEqual(wc["cold"]["cells"][0]["tg_ts_mean"], 102.0)
        verdict = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=payload,
            quality=QUALITY,
        )
        self.assertTrue(verdict.measured, verdict.reasons)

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

    def test_pooled_decision_cells_keep_units_per_sec_through_aggregation(self) -> None:
        cell = {
            "concurrency": 1,
            "samples": 2,
            "succeeded": 4,
            "failed": 0,
            "units_per_sec": 120.0,
        }
        other = {**cell, "units_per_sec": 140.0}
        self.assertEqual(repin.cell_rate(cell), 120.0)
        payload = repin.aggregate_cells([{"cells": [cell]}, {"cells": [other]}])
        self.assertEqual(payload["cells"][0]["units_per_sec"], 130.0)
        self.assertNotIn("req_per_sec", payload["cells"][0])
        self.assertEqual(payload["cells"][0]["concurrency"], 1)
        verdict = evaluate_measured(
            lane_kind="decision",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(payload, lane_kind="decision"),
        )
        self.assertTrue(verdict.measured, verdict.reasons)
        self.assertEqual(repin.pair_cell({"cells": [cell]}, {"cells": [other]}), 1)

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
        shutil.rmtree(self.repo, ignore_errors=True)

    def _finding(self, proposed: dict, *, check_class: str = "A:container-newer-release") -> dict:
        return {
            "key": "k1",
            "finding_id": "k1",
            "check": check_class.split(":")[0],
            "check_class": check_class,
            "recipe_path": "recipes/qwen4/arm.yaml",
            "update_kind": "pin",
            "severity": "high",
            "evidence": {"pinned": OLD_REF, "observed": NEW_DIGEST, "last_measured_at": ""},
            "proposed_change": proposed,
            "reason": "newer digest",
        }

    def test_container_drift_lands_no_card(self) -> None:
        res = land_findings(
            self.db,
            [self._finding({"field": "container", "from": OLD_REF, "to": NEW_REF})],
            report_run_id="r1",
            repo_dir=self.repo,
        )
        self.assertEqual(res.landed, ())
        self.assertEqual(res.skipped[0]["reason"], "no trigger")
        self.assertEqual(self.db.list_items(), [])

    def test_an_unresolvable_pin_lands_a_repair_trigger(self) -> None:
        res = land_findings(
            self.db,
            [self._finding(
                {"field": "container", "from": OLD_REF, "to": NEW_REF},
                check_class="A:container-unresolvable",
            )],
            report_run_id="r1",
            repo_dir=self.repo,
        )
        item = self.db.get_item(res.landed[0])
        self.assertEqual(item.spec["repin"]["pin"], PIN)
        self.assertEqual(item.spec["repin"]["trigger"]["kind"], "repair")
        self.assertEqual(item.spec["repin"]["trigger"]["ref"], "k1")

    def test_an_unresolved_diff_still_needs_an_agent(self) -> None:
        res = land_findings(
            self.db,
            [self._finding({}, check_class="B:model-unresolvable")],
            report_run_id="r1",
            repo_dir=self.repo,
        )
        item = self.db.get_item(res.landed[0])
        self.assertEqual(item.spec["repin"]["preparation"], "agent_resolves_pin")
        self.assertEqual(item.spec["repin"]["trigger"]["kind"], "repair")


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

    def test_preprod_stages_the_pin_as_a_workspace_probe(self) -> None:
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
        item = self.db.get_item("item-repin")
        # The probe is the booted recipe; the shipped file is untouched.
        self.assertEqual(item.recipe_path, "recipes/qwen4/zz-repin-arm-retest.yaml")
        self.assertEqual(item.spec["retest"]["original"], "recipes/qwen4/repin-arm.yaml")
        self.assertEqual(item.spec["retest"]["pin"], PIN)
        workspace = Path(str(item.spec["workspace_path"]))
        self.assertIn(NEW_REF, (workspace / item.recipe_path).read_text())
        self.assertIn(OLD_REF, (workspace / "recipes/qwen4/repin-arm.yaml").read_text())

    def test_an_ambiguous_pin_line_fails_the_stage_instead_of_writing(self) -> None:
        import subprocess

        target = self.src / "recipes" / "qwen4" / "repin-arm.yaml"
        target.write_text(_recipe(OLD_REF) + f"container: {OLD_REF}\n")
        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "dup"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)
        omp = _make_scripted_omp(
            self.root / "omp-pre-dup",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "never reached",
            },
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws-dup",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertFalse(res.ok)
        self.assertIn("repin-pin-line-missing", res.error)
        item = self.db.get_item("item-repin")
        self.assertEqual(item.retry_count, 1)
        self.assertEqual(item.status, ItemStatus.RUNNING)
        self.assertNotIn("retest", item.spec)

    def test_pin_not_applied_rewrites_the_existing_model_revision_line(self) -> None:
        # The turn rewrites the staged probe from scratch and drops the pin; the
        # deterministic rewrite block puts it back on the existing line.
        omp = _make_scripted_omp(
            self.root / "omp-pre-revision",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "rewrote the probe without the pin",
            },
            write_recipe=("recipes/qwen4/zz-repin-arm-retest.yaml", _recipe(OLD_REF)),
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws-revision",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertTrue(res.ok, res.error)
        fresh = self.db.get_item("item-repin")
        workspace = Path(str(fresh.spec["workspace_path"]))
        text = (workspace / fresh.recipe_path).read_text()
        self.assertIn(NEW_REF, text)
        self.assertNotIn(OLD_REF, text)

    def test_pin_already_present_skips_the_probe(self) -> None:
        import subprocess

        target = self.src / "recipes" / "qwen4" / "repin-arm.yaml"
        target.write_text(_recipe(NEW_REF))
        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "pin"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)
        omp = _make_scripted_omp(
            self.root / "omp-pre-present",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "already carries the pin",
            },
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws-present",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertTrue(res.ok, res.error)
        item = self.db.get_item("item-repin")
        self.assertNotIn("retest", item.spec)
        self.assertEqual(item.recipe_path, "recipes/qwen4/repin-arm.yaml")
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="item", entity_id=item.id
            )
            if event.event_type == "preprod.pin_already_present"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["to"], NEW_REF)
        workspace = Path(str(item.spec["workspace_path"]))
        self.assertIn(NEW_REF, (workspace / item.recipe_path).read_text())

    def test_pin_line_missing_names_the_old_value(self) -> None:
        import subprocess

        unknown = (
            "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:"
            + "77" * 32
        )
        target = self.src / "recipes" / "qwen4" / "repin-arm.yaml"
        target.write_text(_recipe(unknown))
        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "drift"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)
        omp = _make_scripted_omp(
            self.root / "omp-pre-missing",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "never reached",
            },
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self._item(),
            source_repo=self.src,
            workspaces_root=self.root / "ws-missing",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertFalse(res.ok)
        self.assertIn("repin-pin-line-missing", res.error)
        self.assertIn(OLD_REF, res.error)
        item = self.db.get_item("item-repin")
        self.assertEqual(item.retry_count, 1)
        self.assertNotIn("retest", item.spec)

    def test_pin_not_applied_caps_retry_count_at_the_budget(self) -> None:
        import subprocess

        target = self.src / "recipes" / "qwen4" / "repin-arm.yaml"
        target.write_text(_recipe(OLD_REF) + f"container: {OLD_REF}\n")
        subprocess.run(["git", "add", "."], cwd=self.src, check=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "dup"],
            cwd=self.src,
            check=True,
        )
        subprocess.run(["git", "push"], cwd=self.src, check=True)
        item = self._item()
        self.db.update_item(
            item.id, expected_version=item.version, retry_count=3, actor="test"
        )
        omp = _make_scripted_omp(
            self.root / "omp-pre-cap",
            {
                "recipe_path": "recipes/qwen4/repin-arm.yaml",
                "mod_paths": [],
                "model_repo": "org/e2e-nvfp4",
                "model_revision": "a" * 40,
                "notes": "never reached",
            },
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp)),
            self.db.get_item(item.id),
            source_repo=self.src,
            workspaces_root=self.root / "ws-cap",
            transcript_dir=self.root / "t",
            sparkrun_bin=str(self.fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        self.assertFalse(res.ok)
        self.assertEqual(self.db.get_item(item.id).retry_count, 3)


    def test_a_pinned_recipe_failing_validation_goes_to_troubleshooting_with_the_error(self) -> None:
        fake = _write_fake_sparkrun(
            self.root / "fake-sr-spelling",
            {
                "issues": [
                    {
                        "severity": "error",
                        "code": "british-spelling",
                        "line": 24,
                        "message": "non-American spelling 'license' in recipes/qwen4/zz-repin-arm-retest.yaml",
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
        self.assertEqual(failure["path"], "recipes/qwen4/zz-repin-arm-retest.yaml")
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
            spec={
                "repin": {
                    "pin": PIN,
                    "trigger": {
                        "kind": "improvement",
                        "ref": "receipt-baseline",
                        "reason": "operator asks whether the new pin serves faster",
                    },
                },
                "workspace_path": str(self.workspace),
            },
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
            return with_working_conditions({"ok": True, "cells": [_cell(tg_by_leg[label])]}), quality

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
                {"a1": 106.0, "b1": 100.0, "b2": 100.0, "a2": 106.0},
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

    def test_a_quality_regression_is_rejected_and_retires_the_card(self) -> None:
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
        report = resolve_owner_gates(self.db, policy, classes)
        self.assertEqual([row["class"] for row in report["resolved"]], ["repin"])
        resolved = self.db.get_gate(gate.id)
        self.assertEqual(resolved.status, GateStatus.REJECTED)
        self.assertEqual(
            resolved.details["repin"]["refusal"]["code"], repin.QUALITY_REGRESSION
        )
        self.assertIn(repin.QUALITY_REGRESSION, resolved.decision_note)
        self.assertEqual(self.db.get_item(res.item.id).stage, Stage.RETIRED)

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
            return with_working_conditions({"ok": True, "cells": [_cell(98.0)]}), {}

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
            return with_working_conditions({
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
            }, lane_kind="decision"), {}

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


class RetestProbeTests(unittest.TestCase):
    """A re-pin boots its own zz- probe; the shipped file only takes the pin line."""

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
        (self.workspace / "recipes" / "qwen4" / "repin-arm.yaml").write_text(_recipe(OLD_REF))
        (self.workspace / "recipes" / "qwen4" / "zz-repin-arm-retest.yaml").write_text(
            _recipe(NEW_REF)
        )
        self.bare, self.src = _init_bare_and_source(self.root)
        (self.src / "recipes" / "qwen4").mkdir(parents=True, exist_ok=True)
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

    def _item(self, item_id: str = "item-probe", recipe: str = "repin-arm.yaml"):
        return self.db.create_item(
            item_id=item_id,
            kind=ItemKind.REPIN,
            title=f"re-pin {item_id}",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path=f"recipes/qwen4/zz-{Path(recipe).stem}-retest.yaml",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={
                "repin": {"pin": dict(PIN)},
                "retest": {
                    "original": f"recipes/qwen4/{recipe}",
                    "probe": f"recipes/qwen4/zz-{Path(recipe).stem}-retest.yaml",
                    "pin": dict(PIN),
                },
                "workspace_path": str(self.workspace),
            },
        )

    def _bench(self, tg: float = 100.0):
        order = ["a1", "b1", "b2", "a2"]
        calls = {"n": 0}

        def run(_it, _ctx, _tr, _lk):
            label = order[min(calls["n"], 3)]
            calls["n"] += 1
            return with_working_conditions({"ok": True, "cells": [_cell(tg)]}), {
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

        return run

    def test_the_probe_receipt_names_the_shipped_recipe_and_the_new_pin(self) -> None:
        res = run_perf_stage(
            self.db,
            self.fleet,
            self.lm,
            _LegExecutor(),  # type: ignore[arg-type]
            self.ssh,
            self._item(),
            repo_dir=self.workspace,
            receipts_root=self.root / "receipts",
            benchmark_runner=self._bench(),
        )
        self.assertTrue(res.measured, res.detail)
        self.assertEqual(res.receipt.recipe_path, "recipes/qwen4/repin-arm.yaml")
        self.assertEqual(res.receipt.image_digest, NEW_DIGEST)
        self.assertEqual(res.item.stage, Stage.INCLUSION_ASSESSMENT)

    def test_two_cards_on_one_pin_each_boot_their_own_pair(self) -> None:
        first = _LegExecutor()
        second = _LegExecutor()
        one = run_perf_stage(
            self.db, self.fleet, self.lm, first, self.ssh, self._item("item-one"),
            repo_dir=self.workspace, receipts_root=self.root / "receipts",
            benchmark_runner=self._bench(),
        )
        two = run_perf_stage(
            self.db, self.fleet, self.lm, second, self.ssh, self._item("item-two"),
            repo_dir=self.workspace, receipts_root=self.root / "receipts",
            benchmark_runner=self._bench(),
        )
        self.assertTrue(one.measured and two.measured)
        self.assertEqual((len(first.recipes), len(second.recipes)), (4, 4))
        self.assertNotEqual(one.receipt.id, two.receipt.id)
        self.assertEqual(len(self.db.list_receipts(item_id="item-one")), 2)
        self.assertEqual(len(self.db.list_receipts(item_id="item-two")), 2)

    def test_a_probe_ship_rewrites_only_the_pin_line(self) -> None:
        item = self.db.create_item(
            item_id="item-probe-ship",
            kind=ItemKind.REPIN,
            title="re-pin probe ship",
            model_repo="org/e2e-nvfp4",
            model_revision="a" * 40,
            target_lane="qwen4",
            recipe_path="recipes/qwen4/zz-repin-arm-retest.yaml",
            pr_url="https://github.com/littlecedar/registry/pull/400",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={
                "repin": {"pin": dict(PIN)},
                "retest": {
                    "original": "recipes/qwen4/repin-arm.yaml",
                    "probe": "recipes/qwen4/zz-repin-arm-retest.yaml",
                    "pin": dict(PIN),
                },
                "workspace_path": str(self.workspace),
            },
        )
        self.db.append_event(
            "item",
            item.id,
            GATE_BYPASS_EVENT,
            actor="autonomy",
            payload={
                "gate_type": GateType.SHIP_OR_RETIRE.value,
                "class": "repin",
                "decision": "approve",
                "recommendation": "ship",
                "evidence": {"repin": {"pin": dict(PIN)}},
                "details": {},
                "policy": {"auto_approve": True, "class": "repin"},
                "from_stage": Stage.PERFORMANCE_ASSESSMENT.value,
                "to_stage": Stage.INCLUSION_ASSESSMENT.value,
                "to_status": ItemStatus.RUNNING.value,
            },
        )
        res = apply_inclusion_decision(
            self.db,
            item,
            decision="ship",
            source_repo=self.src,
            workspaces_root=self.root / "ws-ship",
            push_branch=False,
            open_pr=False,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.item.stage, Stage.DONE)
        texts = [
            path.read_text()
            for path in (self.root / "ws-ship").glob("*/recipes/qwen4/repin-arm.yaml")
        ]
        self.assertTrue(texts and all(NEW_REF in text for text in texts))
        probes = list((self.root / "ws-ship").glob("*/recipes/qwen4/zz-*.yaml"))
        self.assertEqual(probes, [])

    def test_a_repin_retire_closes_the_card_without_atticking(self) -> None:
        item = self._item("item-retire")
        self.db.transition_item(
            item.id,
            to_stage=Stage.INCLUSION_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            actor="test",
        )
        item = self.db.get_item("item-retire")
        res = apply_inclusion_decision(
            self.db,
            item,
            decision="retire",
            source_repo=self.src,
            workspaces_root=self.root / "ws-retire",
            push_branch=False,
            open_pr=False,
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.item.stage, Stage.RETIRED)
        self.assertEqual(res.item.status, ItemStatus.RETIRED)
        self.assertFalse((self.src / "attic" / "qwen4").exists())
        self.assertIsNone(res.pr)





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
