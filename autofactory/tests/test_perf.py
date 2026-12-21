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
from autofactory.leases import LeaseManager
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.pipeline.perf import infer_lane_kind, run_perf_stage
from autofactory.ssh import SSHResult
from tests.support import (
    FakeClock,
    FakeSSHTransport,
    make_test_fleet_config,
    valid_guardrail_handler,
    with_working_conditions,
)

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

    def _run(self, serve_text: str, progress_text: str = ""):
        return run_perf_stage(
            self.db,
            self.fleet,
            self.lease_manager,
            self._executor(serve_text, progress_text),  # type: ignore[arg-type]
            self.transport,
            self.item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            benchmark_runner=lambda *_args: (_valid_chat_tp(), _valid_chat_quality()),
            port_prober=lambda _nodes, _port: [],
        )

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


class PerfLeaseLifetimeTests(unittest.TestCase):
    """A perf lease covers the item budget and fails cleanly if it is lost."""

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.clock = FakeClock(wall=1_764_000_000.0)
        self.ssh = FakeSSHTransport(self.fleet)
        self.ssh.add_handler(valid_guardrail_handler())
        self.ssh.pool_used_bytes = 100
        self.lm = LeaseManager(
            self.db, self.fleet, transport=self.ssh, clock=self.clock.time
        )
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        (self.root / RECIPE).parent.mkdir(parents=True)
        (self.root / RECIPE).write_text("model: org/arm\n", encoding="utf-8")
        (self.root / "storage-budget.json").write_text(
            json.dumps({"cap_bytes": 1000, "buffer_bytes": 100}), encoding="utf-8"
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf lease item",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=RECIPE,
            spec={"budget": {"allowed_h": 8.0, "allowed_usd": 2.0}},
        )
        self.item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def _run(self, executor, *, lease_ttl_s=None):
        return run_perf_stage(
            self.db,
            self.fleet,
            self.lm,
            executor,
            self.ssh,
            self.item,
            repo_dir=self.root,
            receipts_root=self.root / "receipts",
            lease_ttl_s=lease_ttl_s,
            benchmark_runner=mock.Mock(side_effect=AssertionError("benchmark must not run")),
            port_prober=lambda _nodes, _port: [],
        )

    def test_lease_ttl_covers_budget_hours(self) -> None:
        res = self._run(_RecordingExecutor(), lease_ttl_s=7200.0)
        self.assertNotEqual(res.error, "lease_expired")
        leases = self.db.list_leases(include_released=True)
        self.assertEqual(len(leases), 1)
        self.assertAlmostEqual(leases[0].expires_at - self.clock.time(), 28800.0)

    def test_leg_outliving_old_ttl_keeps_a_live_lease_for_launch(self) -> None:
        clock = self.clock

        class _SlowLegExecutor:
            def execute(self, request):
                clock.advance(8000.0)  # past the old 7200 s lease default
                request.on_launch_recorded(
                    {"run_id": request.run_id, "sparkrun_task_id": "task-a1"}
                )
                return ExecutionResult(
                    run_id=request.run_id,
                    status="preflight_failed",
                    detail="stub",
                    teardown_clean=True,
                )

        res = self._run(_SlowLegExecutor())
        self.assertNotEqual(res.error, "lease_expired")
        self.assertEqual(self.db.list_gates(item_id=self.item.id), [])
        lease = self.db.list_leases(include_released=True)[0]
        self.assertEqual(lease.launch_meta.get("sparkrun_task_id"), "task-a1")
        self.assertTrue(lease.is_released)

    def test_launch_after_lease_release_fails_cleanly_not_unknown_exception(self) -> None:
        lm = self.lm
        db = self.db

        class _ReleasedLeaseExecutor:
            def execute(self, request):
                lease = db.list_leases(include_released=False)[0]
                lm.release(lease.id, actor="test", reason="watchdog expiry")
                request.on_launch_recorded(
                    {"run_id": request.run_id, "sparkrun_task_id": "task-b1"}
                )
                return ExecutionResult(
                    run_id=request.run_id,
                    status="preflight_failed",
                    detail="stub",
                    teardown_clean=True,
                )

        res = self._run(_ReleasedLeaseExecutor())
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "lease_expired")
        self.assertEqual(res.exec_status, "lease_expired")
        self.assertIn("expired or was released", res.detail)
        self.assertEqual(self.db.list_gates(item_id=self.item.id), [])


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
