"""Negative controls for the head asset probe and the perf missing-asset requeue."""

from __future__ import annotations

from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.executor import ExecutionResult, PreflightResult
from autofactory.fleet import SnapshotCheckResult
from autofactory.models import (
    AssetAcquisitionError,
    Item,
    ItemKind,
    ItemStatus,
    Stage,
)
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult
from tests.support import FakeSSHTransport, make_test_fleet_config
from tests.test_pipeline import _beegfs_snapshot_handler


REVISION = "bedf8f6910453e42025b63ce207366ecd13b8609"
RECIPE = "recipes/explore/kolibri-1.1-fp8-vllm.yaml"


def _snapshot(status: str, *, detail: str = "") -> SnapshotCheckResult:
    return SnapshotCheckResult(
        node_id="node-31",
        host="198.51.100.31",
        snapshot_path=(
            "/mnt/beegfs/huggingface/hub/models--Aleph-Alpha--Kolibri-1.1"
            f"/snapshots/{REVISION}"
        ),
        status=status,
        detail=detail,
    )


class HeadAssetCheckerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()

    def _checker(self, status: str, *, detail: str = ""):
        from autofactory.runtime import make_head_asset_checker

        ssh = FakeSSHTransport(self.fleet)
        ssh.add_handler(_beegfs_snapshot_handler(status, detail=detail))
        return make_head_asset_checker(SimpleNamespace(fleet=self.fleet), ssh)

    def _item(
        self,
        *,
        needs_container_build: bool = False,
        spec: dict | None = None,
        **fit,
    ) -> Item:
        return Item(
            id="item-probe",
            kind=ItemKind.MODEL,
            title="probe",
            model_repo="Aleph-Alpha/Kolibri-1.1",
            model_revision=REVISION,
            spec=spec or {},
            fit={
                "needs_download": False,
                "needs_container_build": needs_container_build,
                **fit,
            },
        )

    def test_missing_snapshot_needs_a_download(self) -> None:
        info = self._checker("missing", detail="snapshot directory absent")(self._item())
        self.assertTrue(info.needs_download)
        self.assertFalse(info.needs_container_build)
        self.assertEqual(info.details["snapshot_status"], "missing")
        self.assertTrue(
            info.details["snapshot_path"].endswith(f"snapshots/{REVISION}")
        )

    def test_resident_snapshot_overrides_the_fit_download_hint(self) -> None:
        info = self._checker("ok")(self._item(needs_download=True))
        self.assertFalse(info.needs_download)
        self.assertEqual(info.details["snapshot_status"], "ok")

    def test_pool_fault_is_not_a_download(self) -> None:
        """A sick pool or an unprobeable head must never approve a download."""
        info = self._checker("pool_unhealthy", detail="beegfs mount absent")(
            self._item(needs_download=True)
        )
        self.assertFalse(info.needs_download)
        self.assertEqual(info.details["snapshot_status"], "pool_unhealthy")
        self.assertIn("pool_unhealthy", info.summary)

    def test_container_build_hint_survives_the_head_probe(self) -> None:
        info = self._checker("missing")(self._item(needs_container_build=True))
        self.assertTrue(info.needs_container_build)

    def test_recorded_container_image_clears_the_build_hint(self) -> None:
        digest = "sha256:" + "a" * 64
        info = self._checker("ok")(
            self._item(
                needs_container_build=True,
                spec={
                    "container_image": {
                        "ref": "ghcr.io/littlecedar/dgx-spark-vllm-xing4.1:0.33.0-xing41",
                        "digest": digest,
                    }
                },
            )
        )
        self.assertFalse(info.needs_container_build)
        self.assertEqual(info.details["container_image"]["digest"], digest)


class HeadAssetAcquirerTests(unittest.TestCase):
    def setUp(self) -> None:
        from autofactory.runtime import make_head_asset_acquirer

        self.fleet = make_test_fleet_config()
        self.acquire = make_head_asset_acquirer(
            SimpleNamespace(fleet=self.fleet), FakeSSHTransport(self.fleet)
        )

    def _item(self, image: dict | None = None) -> Item:
        return Item(
            id="item-acquire",
            kind=ItemKind.MODEL,
            title="acquire",
            model_repo="Aleph-Alpha/Kolibri-1.1",
            model_revision=REVISION,
            spec={"container_image": image} if image else {},
        )

    def test_recorded_image_satisfies_the_build_need(self) -> None:
        self.acquire(
            self._item(
                {
                    "ref": "ghcr.io/littlecedar/dgx-spark-vllm-xing4.1:0.33.0-xing41",
                    "digest": "sha256:" + "b" * 64,
                }
            ),
            AssetCheckResult(needs_download=False, needs_container_build=True),
        )

    def test_absent_image_still_raises(self) -> None:
        with self.assertRaises(AssetAcquisitionError):
            self.acquire(
                self._item(),
                AssetCheckResult(needs_download=False, needs_container_build=True),
            )


class PerfMissingAssetRequeueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self) -> Item:
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf asset item",
            model_repo="Aleph-Alpha/Kolibri-1.1",
            model_revision=REVISION,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            recipe_path=RECIPE,
        )

    def _run(self, item: Item, snapshots: list[SnapshotCheckResult]):
        detail = "; ".join(f"{s.node_id} {s.status} ({s.detail})" for s in snapshots)
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-1", node_ids=("node-31",)
        )
        executor = mock.Mock()
        executor.execute.return_value = ExecutionResult(
            run_id="r-preflight",
            status="preflight_failed",
            detail=f"BeeGFS snapshot preflight failed: {detail}",
            teardown_clean=True,
            preflight=PreflightResult(
                ok=False,
                status="cache_unhealthy",
                detail=f"BeeGFS snapshot preflight failed: {detail}",
                snapshots=tuple(snapshots),
            ),
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / RECIPE).parent.mkdir(parents=True)
            (root / RECIPE).write_text(
                "model: Aleph-Alpha/Kolibri-1.1\n", encoding="utf-8"
            )
            return run_perf_stage(
                self.db,
                make_test_fleet_config(),
                lease_manager,
                executor,
                mock.Mock(),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(
                    side_effect=AssertionError("benchmark must not run")
                ),
                port_prober=lambda _nodes, _port: [],
            )

    def test_missing_checkpoint_requeues_to_pre_production(self) -> None:
        item = self._item()
        res = self._run(
            item, [_snapshot("missing", detail="snapshot directory absent")]
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.exec_status, "preflight_failed")
        current = self.db.get_item(item.id)
        self.assertEqual(current.stage, Stage.PRE_PRODUCTION)
        self.assertEqual(current.status, ItemStatus.QUEUED)
        self.assertEqual(current.retry_count, 0)
        self.assertEqual(current.last_error_sig, "")
        self.assertEqual(current.next_retry_at, 0.0)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].status, "failed")
        self.assertEqual(runs[0].error_class, "cache_unhealthy")
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_corrupt_checkpoint_requeues_to_pre_production(self) -> None:
        item = self._item()
        res = self._run(item, [_snapshot("corrupt", detail="missing=1 zero_byte=0")])
        self.assertTrue(res.ok)
        current = self.db.get_item(item.id)
        self.assertEqual(current.stage, Stage.PRE_PRODUCTION)
        self.assertEqual(current.status, ItemStatus.QUEUED)
        self.assertEqual(current.retry_count, 0)

    def test_pool_unhealthy_keeps_the_retry_path(self) -> None:
        item = self._item()
        res = self._run(
            item, [_snapshot("pool_unhealthy", detail="beegfs mount absent")]
        )
        self.assertFalse(res.ok)
        current = self.db.get_item(item.id)
        self.assertEqual(current.stage, Stage.PERFORMANCE_ASSESSMENT)
        self.assertEqual(current.status, ItemStatus.QUEUED)
        self.assertEqual(current.retry_count, 1)
        self.assertEqual(current.last_error_sig, "perf:preflight_failed:unknown")
        self.assertEqual(self.db.list_gates(item_id=item.id), [])


if __name__ == "__main__":
    unittest.main()
