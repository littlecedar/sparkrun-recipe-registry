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
from autofactory.models import Item, ItemKind, ItemStatus, Stage
from autofactory.pipeline.perf import run_perf_stage
from tests.support import FakeSSHTransport, make_test_fleet_config
from tests.test_pipeline import _beegfs_snapshot_handler


REVISION = "bedf8f6910453e42025b63ce207366ecd13b8609"
RECIPE = "recipes/explore/kolibri-1.1-fp8-vllm.yaml"
REPIN_OLD_REVISION = "92741c5b07d085ff840e26fea8ce43110b87852f"
REPIN_NEW_REVISION = "0a1604157a6c659480e779361a61f809451d0d49"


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

    def _item(self, *, needs_container_build: bool = False, **fit) -> Item:
        return Item(
            id="item-probe",
            kind=ItemKind.MODEL,
            title="probe",
            model_repo="Aleph-Alpha/Kolibri-1.1",
            model_revision=REVISION,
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

    def test_repo_tier_selector_probes_the_bare_repo_snapshot(self) -> None:
        item = Item(
            id="item-selector-probe",
            kind=ItemKind.MODEL,
            title="selector probe",
            model_repo="Aleph-Alpha/Kolibri-1.1:Mix-15.7G",
            model_revision=REVISION,
        )
        info = self._checker("missing")(item)
        self.assertEqual(info.details["model_repo"], "Aleph-Alpha/Kolibri-1.1")
        self.assertTrue(
            info.details["snapshot_path"].endswith(
                f"models--Aleph-Alpha--Kolibri-1.1/snapshots/{REVISION}"
            )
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


    def _repin_checker(self, status: str, root: Path):
        from autofactory.runtime import make_head_asset_checker

        ssh = FakeSSHTransport(self.fleet)
        ssh.add_handler(
            _beegfs_snapshot_handler(
                status,
                detail="snapshot directory absent" if status == "missing" else "",
            )
        )
        cfg = SimpleNamespace(
            fleet=self.fleet,
            app=SimpleNamespace(paths=SimpleNamespace(repo_dir=str(root))),
        )
        return make_head_asset_checker(cfg, ssh)

    def _repin_item(self) -> Item:
        return Item(
            id="item-repin-probe",
            kind=ItemKind.REPIN,
            title="re-pin probe",
            recipe_path=RECIPE,
            model_repo="",
            model_revision="",
            spec={
                "updates": {
                    "deterministic": {
                        "proposed_change": {
                            "field": "model",
                            "from": REPIN_OLD_REVISION,
                            "to": REPIN_NEW_REVISION,
                        }
                    }
                }
            },
        )

    def _write_recipe(self, root: Path) -> None:
        (root / RECIPE).parent.mkdir(parents=True)
        (root / RECIPE).write_text(
            "model: gradium/phonon-31m-en\n"
            f"model_revision: {REPIN_OLD_REVISION}\n",
            encoding="utf-8",
        )

    def test_repin_resolution_strips_a_tier_selector_from_the_recipe_model(self) -> None:
        from autofactory.runtime import _resolved_repin_model

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / RECIPE).parent.mkdir(parents=True)
            (root / RECIPE).write_text(
                "model: gradium/phonon-31m-en:Mix-15.7G\n"
                f"model_revision: {REPIN_OLD_REVISION}\n",
                encoding="utf-8",
            )
            cfg = SimpleNamespace(
                fleet=self.fleet,
                app=SimpleNamespace(paths=SimpleNamespace(repo_dir=str(root))),
            )
            resolved = _resolved_repin_model(cfg, self._repin_item())
        self.assertEqual(resolved, ("gradium/phonon-31m-en", REPIN_NEW_REVISION))

    def test_blank_repin_card_probes_the_pin_pair_not_the_recipe_revision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_recipe(root)
            info = self._repin_checker("missing", root)(self._repin_item())
            self.assertTrue(info.needs_download)
            self.assertEqual(info.details["model_repo"], "gradium/phonon-31m-en")
            self.assertEqual(info.details["model_revision"], REPIN_NEW_REVISION)
            self.assertTrue(
                info.details["snapshot_path"].endswith(
                    f"snapshots/{REPIN_NEW_REVISION}"
                )
            )
            self.assertNotIn(REPIN_OLD_REVISION, info.details["snapshot_path"])

    def test_blank_repin_card_with_a_resident_pin_pair_needs_no_download(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_recipe(root)
            info = self._repin_checker("ok", root)(self._repin_item())
            self.assertFalse(info.needs_download)
            self.assertEqual(info.details["model_revision"], REPIN_NEW_REVISION)

    def test_blank_non_repin_item_stays_a_no_op(self) -> None:
        info = self._checker("missing")(
            Item(id="item-blank", kind=ItemKind.MODEL, title="blank")
        )
        self.assertFalse(info.needs_download)
        self.assertIn("no model_repo", info.summary)
        self.assertNotIn("model_revision", info.details or {})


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
                FakeSSHTransport(make_test_fleet_config()),
                item,
                repo_dir=root,
                receipts_root=root / "receipts",
                benchmark_runner=mock.Mock(
                    side_effect=AssertionError("benchmark must not run")
                ),
                port_prober=lambda _nodes, _port: [],
            )

    def test_missing_checkpoint_requeues_same_stage_with_asset_card(self) -> None:
        item = self._item()
        res = self._run(
            item, [_snapshot("missing", detail="snapshot directory absent")]
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.exec_status, "preflight_failed")
        current = self.db.get_item(item.id)
        self.assertEqual(current.stage, Stage.PERFORMANCE_ASSESSMENT)
        self.assertEqual(current.status, ItemStatus.QUEUED)
        self.assertEqual(current.retry_count, 0)
        self.assertEqual(current.last_error_sig, "")
        self.assertEqual(current.next_retry_at, 0.0)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].status, "failed")
        self.assertEqual(runs[0].error_class, "cache_unhealthy")
        self.assertEqual(runs[0].output.get("requeue"), "asset_acquisition")
        asset = self.db.find_live_asset_item(
            f"download:{item.model_repo}@{item.model_revision}"
        )
        assert asset is not None
        self.assertEqual(asset.stage, Stage.ASSET_ACQUISITION)
        self.assertIn(item.id, self.db.get_blocked(asset.id))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_corrupt_checkpoint_requeues_same_stage_with_asset_card(self) -> None:
        item = self._item()
        res = self._run(item, [_snapshot("corrupt", detail="missing=1 zero_byte=0")])
        self.assertTrue(res.ok)
        current = self.db.get_item(item.id)
        self.assertEqual(current.stage, Stage.PERFORMANCE_ASSESSMENT)
        self.assertEqual(current.status, ItemStatus.QUEUED)
        self.assertEqual(current.retry_count, 0)
        asset = self.db.find_live_asset_item(
            f"download:{item.model_repo}@{item.model_revision}"
        )
        assert asset is not None
        self.assertEqual(asset.stage, Stage.ASSET_ACQUISITION)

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
