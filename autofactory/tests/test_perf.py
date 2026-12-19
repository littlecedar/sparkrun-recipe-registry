"""The pool cap gates a performance launch: no leg boots over cap or under a sentinel.

The refusal is the stage's own result (``storage_refused``), not a gate: the pool
is an environment condition the failure classifier names ``storage_pool``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.executor import ExecutionResult
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.pipeline.perf import infer_lane_kind, run_perf_stage
from autofactory.ssh import SSHResult
from tests.support import FakeSSHTransport, make_test_fleet_config

RECIPE = "recipes/qwen4/arm.yaml"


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
