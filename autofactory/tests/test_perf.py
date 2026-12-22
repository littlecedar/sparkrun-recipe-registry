"""The pool cap gates a performance launch: no leg boots over cap or under a sentinel.

The refusal is the stage's own result (``storage_refused``), not a gate: the pool
is an environment condition the failure classifier names ``storage_pool``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.executor import ExecutionResult
from autofactory.models import GateType, ItemKind, ItemStatus, Stage
from autofactory.pipeline.perf import infer_lane_kind, run_perf_stage
from autofactory.ssh import SSHResult
from autofactory.workspace import IsolatedWorkspace
from tests.support import FakeSSHTransport, make_test_fleet_config, with_working_conditions
from tests.test_workspace import _git, _init_bare_and_source

RECIPE = "recipes/qwen4/arm.yaml"

STALL_SERVE_LOG = """\
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280] Engine core has spent 61 s in one engine step without finishing; the engine is blocked, not idle. Loop thread stack:
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]   File "/usr/local/lib/python3.12/dist-packages/flashinfer/experimental/b12x/sequence/_shared/disk_table.py", line 361, in _read_staged
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]     self._native.ple_reader_run(
"""

HEALTHY_SERVE_LOG = """\
(EngineCore pid=489) INFO 12-21 17:48:02 [model_runner.py:456] Model loading took 73.75 GiB memory and 62.699554 seconds
(EngineCore pid=489) INFO 12-21 17:48:02 [core.py:390] init engine (profile, create kv cache, warmup model) took 68.42 s
"""


def _valid_chat_tp() -> dict:
    pass_payload = {
        "ok": True,
        "returncode": 0,
        "cells": [
            {"concurrency": 1, "samples": 3, "tg_ts_mean": 82.4, "tg_ts_median": 82.1, "decode_measurable": True},
            {"concurrency": 10, "samples": 3, "tg_ts_mean": 340.5, "tg_ts_median": 339.0, "decode_measurable": True},
        ],
    }
    return with_working_conditions(pass_payload)


def _valid_chat_quality() -> dict:
    return {
        "ok": True,
        "axes": {
            "contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0},
            "house": {"ok": True, "passed": 4, "total": 4, "error_count": 0},
        },
    }


class _RecordingExecutor:
    """Records every launch; a refused stage must leave the list empty."""

    def __init__(self) -> None:
        self.requests: list[object] = []

    def execute(self, request):
        self.requests.append(request)
        return ExecutionResult(
            run_id=request.run_id,
            status="preflight_failed",
            detail="stub",
            teardown_clean=True,
        )


class PerfStorageGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.fleet = make_test_fleet_config()
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        (self.root / RECIPE).parent.mkdir(parents=True)
        (self.root / RECIPE).write_text("model: org/arm\n", encoding="utf-8")
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf storage item",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
        )
        self.item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        self.lease_manager = mock.Mock()
        self.lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-1", node_ids=("node-31",)
        )
        self.executor = _RecordingExecutor()
        self.transport = FakeSSHTransport(self.fleet)

    def _policy(self, cap: int = 1000, buffer: int = 100) -> None:
        (self.root / "storage-budget.json").write_text(
            json.dumps({"cap_bytes": cap, "buffer_bytes": buffer}), encoding="utf-8"
        )

    def _run(self):
        return run_perf_stage(
            self.db,
            self.fleet,
            self.lease_manager,
            self.executor,  # type: ignore[arg-type]
            self.transport,
            self.item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
            port_prober=lambda _nodes, _port: [],
        )

    def test_over_cap_refuses_before_the_lease_or_a_launch(self) -> None:
        self._policy()
        self.transport.pool_used_bytes = 2000
        res = self._run()
        self.assertFalse(res.ok)
        self.assertEqual(res.exec_status, "storage_refused")
        self.assertEqual(res.error, "storage-refused: over-budget")
        self.assertIn("2000", res.detail)
        self.assertIn("900", res.detail)
        self.assertIn("1000", res.detail)
        self.assertIn("free the pool", res.detail)
        self.assertEqual(self.executor.requests, [])
        self.lease_manager.acquire_for_shape.assert_not_called()
        self.assertEqual(self.db.list_gates(item_id=self.item.id), [])

    def test_head_sentinel_refuses_even_under_cap(self) -> None:
        self._policy()
        self.transport.pool_used_bytes = 100
        payload = {"measured_used": 1000, "since": "2026-12-15T00:00:00Z"}

        def handler(node, command, _stdin):
            if "storage-blocked.json" in command:
                return SSHResult(node.host, command, 0, json.dumps(payload), "")
            return None

        self.transport.add_handler(handler)
        res = self._run()
        self.assertFalse(res.ok)
        self.assertEqual(res.exec_status, "storage_refused")
        self.assertEqual(res.error, "storage-refused: storage-blocked")
        self.assertIn("storage-blocked.json", res.detail)
        self.assertIn("2026-12-15T00:00:00Z", res.detail)
        self.assertIn("free the pool", res.detail)
        self.assertEqual(self.executor.requests, [])
        self.lease_manager.acquire_for_shape.assert_not_called()

    def test_weightless_recipe_missing_steered_name_refuses_before_lease(self) -> None:
        self._policy()
        self.transport.pool_used_bytes = 100
        rel = "recipes/ds4/zz-missing-weightless.yaml"
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "model: org/arm\n"
            "defaults:\n"
            "  served_model_name: stock-name\n",
            encoding="utf-8",
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="weightless missing steered name",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=rel,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = run_perf_stage(
            self.db,
            self.fleet,
            self.lease_manager,
            self.executor,  # type: ignore[arg-type]
            self.transport,
            item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            port_prober=lambda _nodes, _port: [],
        )
        self.assertFalse(res.ok)
        self.assertIn("weightless", res.error)
        self.assertIn("must declare", res.detail)
        self.lease_manager.acquire_for_shape.assert_not_called()

    def test_unmeasurable_pool_refuses_instead_of_booting(self) -> None:
        self._policy()

        def handler(node, command, _stdin):
            if "df -B1 --output=used" in command:
                return SSHResult(node.host, command, 1, "", "df: pool unavailable")
            return None

        self.transport.add_handler(handler)
        res = self._run()
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "storage-refused: unmeasurable")
        self.assertEqual(self.executor.requests, [])

    def test_under_target_proceeds_to_the_launch(self) -> None:
        self._policy()
        self.transport.pool_used_bytes = 100
        res = self._run()
        self.assertNotEqual(res.exec_status, "storage_refused")
        self.assertEqual(len(self.executor.requests), 1)
        self.lease_manager.acquire_for_shape.assert_called_once()

    def test_retained_workspace_rebases_onto_current_base_before_staging(self) -> None:
        """A frozen pre-production clone must pick up recipe/profile fixes landed on main."""
        self._policy()
        self.transport.pool_used_bytes = 100
        git_root = self.root / "git"
        git_root.mkdir()
        bare, src = _init_bare_and_source(git_root)
        rel = "recipes/qwen4/stale-arm.yaml"
        profile = "benchmarking/concurrency-ladder.yaml"
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(
            "model: org/stale-arm\nruntime: vllm\ncommand: >\n  vllm serve {model}\n",
            encoding="utf-8",
        )
        (src / profile).parent.mkdir(parents=True, exist_ok=True)
        (src / profile).write_text("framework: llama-benchy\nargs:\n  tg: [ 128 ]\n", encoding="utf-8")
        _git(src, "add", rel, profile)
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "seed arm")
        _git(src, "push", "origin", "main")

        ws = IsolatedWorkspace(
            source_repo=src,
            workspaces_root=self.root / "workspaces",
            item_id="item-stale-workspace",
            run_id="r-stale",
        )
        ws.clone()
        # Land both fixes on main after the item's clone was created.
        other = git_root / "other"
        _git(git_root, "clone", str(bare), str(other))
        (other / rel).write_text(
            "model: org/stale-arm\nruntime: vllm\ncommand: >\n"
            "  vllm serve {model}\n"
            "  --enable-auto-tool-choice\n"
            "  --tool-call-parser llama3_json\n",
            encoding="utf-8",
        )
        (other / profile).write_text(
            "framework: llama-benchy\nargs:\n  exact_tg: true\n  tg: [ 128 ]\n",
            encoding="utf-8",
        )
        _git(other, "add", rel, profile)
        _git(
            other,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@local",
            "commit",
            "-m",
            "fix arm and profile",
        )
        _git(other, "push", "origin", "main")

        seen: dict[str, str] = {}

        class _CaptureExecutor(_RecordingExecutor):
            def execute(self, request):
                seen["recipe"] = (Path(request.repo_dir) / request.recipe_rel_path).read_text(
                    encoding="utf-8"
                )
                seen["profile"] = (Path(request.repo_dir) / request.profile_rel_path).read_text(
                    encoding="utf-8"
                )
                return super().execute(request)

        self.executor = _CaptureExecutor()
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf stale workspace item",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=rel,
            spec={"workspace_path": str(ws.path)},
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        res = run_perf_stage(
            self.db,
            self.fleet,
            self.lease_manager,
            self.executor,  # type: ignore[arg-type]
            self.transport,
            item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
            port_prober=lambda _nodes, _port: [],
        )
        self.assertNotEqual(res.exec_status, "storage_refused")
        self.assertIn("--enable-auto-tool-choice", seen["recipe"])
        self.assertIn("--tool-call-parser llama3_json", seen["recipe"])
        self.assertIn("exact_tg: true", seen["profile"])

    def test_a_long_leg_heartbeats_the_lease_before_releasing_it(self) -> None:
        self._policy()
        self.transport.pool_used_bytes = 100
        self.lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-1", node_ids=("node-31",), holder=f"perf:{self.item.id}"
        )
        heartbeat_seen = threading.Event()

        def _heartbeat(lease_id, *, ttl_s, expected_holder=None):
            heartbeat_seen.set()
            return SimpleNamespace(id=lease_id, expires_at=0.0)

        self.lease_manager.heartbeat.side_effect = _heartbeat

        class _WaitingExecutor(_RecordingExecutor):
            def execute(self, request):
                self.requests.append(request)
                if not heartbeat_seen.wait(timeout=2.0):
                    raise AssertionError("benchmark leg ran without renewing its lease")
                return ExecutionResult(
                    run_id=request.run_id,
                    status="preflight_failed",
                    detail="stub",
                    teardown_clean=True,
                )

        self.executor = _WaitingExecutor()
        res = run_perf_stage(
            self.db,
            self.fleet,
            self.lease_manager,
            self.executor,  # type: ignore[arg-type]
            self.transport,
            self.item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
            lease_ttl_s=0.3,
            port_prober=lambda _nodes, _port: [],
        )
        self.assertNotEqual(res.exec_status, "storage_refused")
        self.assertTrue(heartbeat_seen.is_set())
        self.lease_manager.heartbeat.assert_called_with(
            "lease-1", ttl_s=0.3, expected_holder=f"perf:{self.item.id}"
        )
        self.lease_manager.release.assert_called_once()

    def test_leg_request_publishes_teardown_and_clears_only_on_confirmed_container(self) -> None:
        observed: dict[str, str] = {}
        db = self.db

        class _Exec(_RecordingExecutor):
            def execute(self, request):
                self.requests.append(request)
                parent = request.run_id.rsplit("-", 1)[0]
                request.on_teardown()
                observed["teardown"] = db.get_stage_run(parent).finalizing_at
                request.on_launch_recorded({"sparkrun_task_id": ""})
                observed["empty"] = db.get_stage_run(parent).finalizing_at
                request.on_launch_recorded({"sparkrun_task_id": "abc123"})
                observed["launch"] = db.get_stage_run(parent).finalizing_at
                return ExecutionResult(
                    run_id=request.run_id, status="preflight_failed",
                    detail="stub", teardown_clean=True,
                )

        self.executor = _Exec()
        self._policy()
        self.transport.pool_used_bytes = 100
        self._run()
        self.assertTrue(observed["teardown"])
        self.assertEqual(observed["empty"], observed["teardown"])
        self.assertEqual(observed["launch"], "")


class PerfStallGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.fleet = make_test_fleet_config()
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        (self.root / RECIPE).parent.mkdir(parents=True)
        (self.root / RECIPE).write_text(
            "model: org/arm\nruntime: vllm\ndefaults:\n  port: 8000\n", encoding="utf-8"
        )
        (self.root / "storage-budget.json").write_text(
            json.dumps({"cap_bytes": 1000, "buffer_bytes": 100}), encoding="utf-8"
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf stall item",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
        )
        self.item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        self.lease_manager = mock.Mock()
        self.lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-1", node_ids=("node-31",)
        )
        self.transport = FakeSSHTransport(self.fleet)
        self.transport.pool_used_bytes = 100

    def _executor(self, serve_text: str, progress_text: str = ""):
        transport = self.transport

        class _Exec:
            def execute(self, request):
                leg_dir = Path(request.local_receipt_dir)
                leg_dir.mkdir(parents=True, exist_ok=True)
                (leg_dir / "serve-live-node-31-x.log").write_text(serve_text, encoding="utf-8")
                if progress_text:
                    runs = leg_dir / "throughput-logs" / "cold" / "runs"
                    runs.mkdir(parents=True, exist_ok=True)
                    (runs / "003_d0_c10.log").write_text(progress_text, encoding="utf-8")
                ctx = SimpleNamespace(
                    run_id=request.run_id,
                    endpoint="http://127.0.0.1:9",
                    task_id="task-1",
                    local_receipt_dir=leg_dir,
                    transport=transport,
                )
                request.on_ready(ctx)
                return ExecutionResult(
                    run_id=request.run_id,
                    status="healthy",
                    teardown_clean=True,
                    oom_verdict="clean",
                )

        return _Exec()

    def _run(self, serve_text: str, progress_text: str = "", *, runner=None):
        bench_runner = runner or (
            lambda *_args: (_valid_chat_tp(), _valid_chat_quality())
        )
        return run_perf_stage(
            self.db,
            self.fleet,
            self.lease_manager,
            self._executor(serve_text, progress_text),  # type: ignore[arg-type]
            self.transport,
            self.item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            benchmark_runner=bench_runner,
            port_prober=lambda _nodes, _port: [],
        )

    def _terminal_tp(self, cleanup_state: str) -> dict:
        detail = (
            "benchmark timeout: ssh command timed out after 4800.0s; "
            f"remote cleanup {cleanup_state} (unconfirmed)"
        )
        return {
            "ok": False,
            "profile_path": "/staged/profile.yaml",
            "command": "sparkrun benchmark performance",
            "returncode": None,
            "cells": [],
            "detail": detail,
            "timed_out": True,
            "transport_error": "ssh command timed out after 4800.0s",
            "remote_cleanup_state": cleanup_state,
            "remote_cleanup_detail": (
                "pgid=4242 survived TERM and KILL"
                if cleanup_state == "alive"
                else "pgid=4242"
            ),
            "terminal": True,
            "marker_dir": "/home/op/.local/share/autofactory-stage/run-1/outputs/throughput/.owned-run-abc",
        }

    def test_unconfirmed_cleanup_opens_triage_gate_without_requeue(self) -> None:
        terminal = self._terminal_tp("alive")
        res = self._run(
            HEALTHY_SERVE_LOG,
            runner=lambda *_args: (
                terminal,
                {"ok": False, "skipped": "throughput ladder terminal transport failure"},
            ),
        )
        self.assertFalse(res.ok)
        self.assertFalse(res.measured)
        self.assertIsNotNone(res.gate)
        assert res.gate is not None
        self.assertEqual(res.gate.gate_type, GateType.FAILURE_TRIAGE)
        self.assertIn("benchmark_timeout", res.gate.summary)
        self.assertIn("remote cleanup alive", res.gate.summary)
        details = res.gate.details
        self.assertEqual(details["cleanup_state"], "alive")
        self.assertEqual(details["receipt_id"], res.receipt.id)
        self.assertEqual(details["marker_dir"], terminal["marker_dir"])
        self.assertEqual(details["pgid"], 4242)
        self.assertEqual(details["pid"], 4242)
        self.assertEqual(details["error_class"], "benchmark_timeout")
        self.assertIn("ssh command timed out after 4800.0s", details["transport_error"])
        item = self.db.get_item(self.item.id)
        assert item is not None
        self.assertNotEqual(item.status, ItemStatus.QUEUED)
        self.assertEqual(item.retry_count, 0)
        self.assertIn("benchmark_timeout", item.last_error_sig)
        run = self.db.get_stage_run(self.db.latest_stage_run_id(self.item.id))
        assert run is not None
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_class, "benchmark_timeout")
        self.assertIn("remote cleanup alive", run.error_detail)
        self.assertIn(terminal["marker_dir"], run.error_detail)
        receipt = json.loads((Path(run.log_path).parent / "receipt.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["measured"])
        self.assertTrue(receipt["throughput"]["timed_out"])
        self.assertEqual(receipt["throughput"]["remote_cleanup_state"], "alive")
        self.assertIn("ssh command timed out after 4800.0s", receipt["throughput"]["transport_error"])

    def test_confirmed_cleanup_retries_normally_without_gate(self) -> None:
        terminal = self._terminal_tp("terminated")
        res = self._run(
            HEALTHY_SERVE_LOG,
            runner=lambda *_args: (
                terminal,
                {"ok": False, "skipped": "throughput ladder terminal transport failure"},
            ),
        )
        self.assertFalse(res.ok)
        self.assertFalse(res.measured)
        self.assertIsNone(res.gate)
        item = self.db.get_item(self.item.id)
        assert item is not None
        self.assertIs(item.status, ItemStatus.QUEUED)
        self.assertEqual(item.retry_count, 1)
        self.assertIn("benchmark_timeout", item.last_error_sig)
        run = self.db.get_stage_run(self.db.latest_stage_run_id(self.item.id))
        assert run is not None
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_class, "benchmark_timeout")

    def test_healthy_slow_load_measures_and_writes_no_stall_snapshot(self) -> None:
        res = self._run(HEALTHY_SERVE_LOG)
        self.assertTrue(res.measured, res.detail)
        self.assertTrue(res.ok)
        run = self.db.get_stage_run(self.db.latest_stage_run_id(self.item.id))
        assert run is not None
        self.assertEqual(run.status, "succeeded")
        self.assertFalse((Path(run.log_path).parent / "stall-diagnostics.json").exists())

    def test_engine_stall_refuses_measurement_and_writes_triage_snapshot(self) -> None:
        res = self._run(STALL_SERVE_LOG)
        self.assertFalse(res.measured)
        self.assertFalse(res.ok)
        run = self.db.get_stage_run(self.db.latest_stage_run_id(self.item.id))
        assert run is not None
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_class, "engine_stall")
        self.assertIn("engine stall diagnostics", run.error_detail)
        self.assertIn("disk_table.py:361 _read_staged", run.error_detail)
        receipt_dir = Path(run.log_path).parent
        receipt = json.loads((receipt_dir / "receipt.json").read_text(encoding="utf-8"))
        self.assertFalse(receipt["measured"])
        self.assertEqual(receipt["failure_class"], "engine_stall")
        self.assertEqual(receipt["stall_evidence"]["engine"]["count"], 1)
        snapshot = json.loads(
            (receipt_dir / "stall-diagnostics.json").read_text(encoding="utf-8")
        )
        self.assertEqual(snapshot["schema"], "autofactory.stall-diagnostics.v1")
        self.assertEqual(snapshot["evidence"]["engine"]["count"], 1)
        self.assertEqual(snapshot["evidence"]["legs"][0]["leg"], "a1")

    def test_silent_benchmark_gap_is_progress_stall(self) -> None:
        progress = "\n".join(
            [
                json.dumps({"schema": "llama-benchy-progress.v1", "type": "request_start", "ts": 1000.0}),
                json.dumps({"schema": "llama-benchy-progress.v1", "type": "request_end", "ts": 1421.0}),
            ]
        ) + "\n"
        res = self._run(HEALTHY_SERVE_LOG, progress)
        self.assertFalse(res.measured)
        run = self.db.get_stage_run(self.db.latest_stage_run_id(self.item.id))
        assert run is not None
        self.assertEqual(run.error_class, "progress_stall")
        receipt = json.loads(
            (Path(run.log_path).parent / "receipt.json").read_text(encoding="utf-8")
        )
        self.assertEqual(receipt["failure_class"], "progress_stall")
        self.assertTrue(receipt["stall_evidence"]["progress"]["stalled"])


class LaneKindTests(unittest.TestCase):
    def test_liquidai_d1_arms_use_the_decision_ladder(self) -> None:
        for name in ("liquidai-d1-2b-q8-systemone-llamacpp.yaml",
                     "zz-liquidai-d1-omni-2b-q8-systemone-llamacpp.yaml"):
            with self.subTest(name=name):
                self.assertEqual(
                    infer_lane_kind("liquidai", f"recipes/liquidai/{name}"), "decision")
        self.assertEqual(
            infer_lane_kind("liquidai", "recipes/liquidai/liquidai-lfm3-1.7b-q4km-llamacpp.yaml"),
            "chat")


if __name__ == "__main__":
    unittest.main()
