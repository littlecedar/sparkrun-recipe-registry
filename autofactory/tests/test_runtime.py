"""Daemon runtime wiring: no item may be stranded ``running``, and gates are never bypassed."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory.config import (
    DiscoveryConfig,
    OmpConfig,
    OmpStageBudget,
    SchedulerConfig,
    SelfDeployConfig,
    TroubleshootingConfig,
)
from autofactory.db import FactoryDB
from autofactory.executor import ExecutionResult
from autofactory.fleet import ClaimReconciliationResult, LauncherStopResult, ReapResult
from autofactory.leases import LeaseManager
from autofactory.models import (
    AssetAcquisitionError,
    ConflictError,
    GateStatus,
    GateType,
    ItemKind,
    ItemSource,
    ItemStatus,
    LeasePurpose,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.omp_runner import DEFAULT_STAGE_SPECS, OmpRunner
from autofactory.pipeline.discovery import DiscoverySweepResult
from autofactory.pipeline.perf import PerfStageResult, run_perf_stage
from autofactory.pipeline.support import PAUSE_REQUEUE_REASON
from autofactory.runtime import (
    RESTART_REQUEUE_LIMIT,
    BackgroundLoops,
    FactoryRuntime,
    build_omp_runner,
    count_free_nodes,
    make_head_asset_checker,
)
from autofactory.ssh import SSHResult
from autofactory.scheduler import DispatchPaused
from autofactory.selfdeploy import DeployLaunch
from tests.support import FakeSSHTransport, make_test_fleet_config

DEPLOYED = "a" * 40
MAIN = "b" * 40


def _cfg(
    tmp: Path,
    *,
    max_parallel_runs: int = 2,
    model: str = "@task",
    pool_capacity: int = 64,
) -> SimpleNamespace:
    paths = SimpleNamespace(
        repo_dir=tmp / "repo",
        state_dir=tmp / "state",
        sessions_dir=tmp / "state" / "sessions",
        workspaces_dir=tmp / "state" / "workspaces",
        receipts_dir=tmp / "state" / "receipts",
    )
    omp = OmpConfig(
        binary="omp",
        default_model=model,
        stages={
            "fit": OmpStageBudget(model=model, max_cost_usd=0.25, max_time_s=42),
            "discovery_review": OmpStageBudget(
                model="@task", max_cost_usd=0.50, max_time_s=600
            ),
        },
    )
    app = SimpleNamespace(
        paths=paths,
        omp=omp,
        scheduler=SchedulerConfig(
            max_parallel_runs=max_parallel_runs,
            pool_capacity=pool_capacity,
            discovery_interval_s=0.0,
        ),
        sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
        github=SimpleNamespace(gh_binary="gh"),
        discovery=DiscoveryConfig(),
        source_path=tmp / "config.toml",
    )
    return SimpleNamespace(app=app, fleet=make_test_fleet_config())


class RuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.cfg = _cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.cfg.fleet)
        self.rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def test_asset_checker_carries_the_fit_container_build_into_the_gate(self) -> None:
        from autofactory.runtime import make_head_asset_checker

        block = {
            "package": "littlecedar-vllm",
            "dockerfile": "recipes/media/Dockerfile.wemm-video-vllm031",
            "tag": "wemm-video-0.31.0-sm121-tf5130",
            "recipe_path": "recipes/media/wemm-video-35b-a3b-nvfp4-av-vllm.yaml",
            "context": ".",
            "build_args": {"WEMM_COMMIT": "c" * 40},
        }
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="no checkpoint",
            stage=Stage.PRE_PRODUCTION,
            fit={"needs_container_build": True, "container_build": block},
        )
        info = make_head_asset_checker(self.cfg, FakeSSHTransport(self.cfg.fleet))(item)
        self.assertTrue(info.needs_container_build)
        self.assertEqual(info.details["container_build"], block)

    def test_handle_asset_wires_hf_metadata_size_resolver(self) -> None:
        from autofactory.pipeline.asset import ensure_asset_for_consumer

        self.rt.scheduler.resume(actor="operator", reason="test")
        consumer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support size consumer",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
        )
        asset = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="download",
            model_repo="Org/Model",
            model_revision="c" * 40,
            actor="test",
        ).asset
        asset = self.db.transition_item(
            asset.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        captured: dict = {}

        def fake_run(_db, item, **kwargs):
            captured["item"] = item
            captured.update(kwargs)
            return SimpleNamespace(ok=True, exec_status="asset_done")

        with mock.patch(
            "autofactory.pipeline.asset.run_asset_stage", side_effect=fake_run
        ):
            with mock.patch(
                "autofactory.pipeline.fit.default_hf_inspector",
                return_value=SimpleNamespace(
                    total_size_bytes=321, used_storage_bytes=None
                ),
            ) as inspector:
                self.rt.handle_asset(asset)
                size = captured["size_resolver"]("Org/Model:tier", "c" * 40)
        self.assertEqual(size, 321)
        inspector.assert_called_once_with("Org/Model", "c" * 40)

    def test_scheduled_discovery_is_the_single_driver(self) -> None:
        # The interval hook only re-materialises inherited budgets; the legacy
        # discovery sweep must not run a second time from it.
        self.assertEqual(
            self.rt._background.maintenance_fn.__name__, "_budget_maintenance"
        )
        self.assertIsNotNone(self.rt._background.scheduled_fn)
        task = self.db.get_scheduled_task("discovery")
        assert task is not None
        self.assertTrue(task.enabled)
        self.assertEqual(task.next_run_at, 0.0)


    def _running(self, stage: Stage = Stage.FIT_ASSESSMENT):
        item = self.db.create_item(kind=ItemKind.MODEL, title="t", stage=stage, status=ItemStatus.QUEUED)
        return self.db.transition_item(item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED)

    def _running_support(self, stage: Stage = Stage.RESEARCHING):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="support",
            track=Track.SUPPORT,
            stage=stage,
            status=ItemStatus.QUEUED,
        )
        return self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def test_runtime_registers_every_stage_and_starts_paused(self) -> None:
        self.assertTrue(self.rt.scheduler.pipeline_ready)
        self.assertTrue(self.rt.scheduler.paused)

    def test_pool_is_sized_by_pool_capacity_and_the_store_carries_it(self) -> None:
        self.assertEqual(self.rt._pool_capacity, 64)
        self.assertEqual(self.rt.scheduler.limits_report()["pool_ceiling"], 64)
        rt = FactoryRuntime(
            cfg=_cfg(self.tmp, max_parallel_runs=2, pool_capacity=8),
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        self.addCleanup(rt.shutdown)
        self.assertEqual(rt._pool_capacity, 8)
        self.assertEqual(rt.scheduler.limits_report()["pool_ceiling"], 8)

    def _restarted(self) -> FactoryRuntime:
        rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        self.addCleanup(rt.shutdown)
        return rt

    def test_startup_without_persisted_state_stays_paused(self) -> None:
        restarted = self._restarted()
        self.assertEqual(restarted.startup_recovery(), [])
        self.assertTrue(restarted.scheduler.paused)

    def _reconcile_runtime(self, calls: list) -> tuple[FactoryRuntime, Path]:
        """A restarted runtime whose forced self-deploy starts a stub launcher."""
        script = self.tmp / "bin" / "autofactory-deploy"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        def launcher(argv, unit):
            calls.append((list(argv), unit))
            return DeployLaunch(unit=unit, started=True)

        rt = self._restarted()
        rt.scheduled_context = replace(
            rt.scheduled_context,
            deploy_runner=launcher,
            self_deploy=SelfDeployConfig(deploy_script=str(script)),
        )
        return rt, script

    def _stale_record_events(self) -> list:
        return self.db.list_recent_events(
            entity_type="deploy",
            entity_id="startup-reconcile",
            event_type="deploy.record_stale",
        )

    def test_startup_reconciles_a_stale_deploy_record(self) -> None:
        state_dir = Path(self.cfg.app.paths.state_dir)
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "deploy-state.json").write_text(
            json.dumps(
                {"deployed_head": DEPLOYED, "recorded_at": "2026-12-14T05:00:00Z"}
            ),
            encoding="utf-8",
        )
        (state_dir / "deploy-remote-main.json").write_text(
            json.dumps({"main_head": MAIN, "checked_at": "2026-12-14T05:30:00Z"}),
            encoding="utf-8",
        )
        calls: list = []
        with mock.patch("autofactory.runtime.code_identity", return_value=MAIN):
            restarted, script = self._reconcile_runtime(calls)
            restarted.startup_recovery()

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], [str(script), "--apply"])
        events = self._stale_record_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["running_head"], MAIN)
        self.assertEqual(events[0].payload["recorded_head"], DEPLOYED)
        self.assertIn("cached origin/main", events[0].payload["reason"])

    def test_startup_leaves_a_fresh_unpaused_pair_alone(self) -> None:
        self.rt.scheduler.resume(actor="operator", reason="fleet window open")
        state_dir = Path(self.cfg.app.paths.state_dir)
        (state_dir / "deploy-state.json").write_text(
            json.dumps(
                {"deployed_head": MAIN, "recorded_at": "2026-12-14T05:00:00Z"}
            ),
            encoding="utf-8",
        )
        (state_dir / "deploy-remote-main.json").write_text(
            json.dumps({"main_head": MAIN, "checked_at": "2026-12-14T05:30:00Z"}),
            encoding="utf-8",
        )
        calls: list = []
        with mock.patch("autofactory.runtime.code_identity", return_value=MAIN):
            restarted, _script = self._reconcile_runtime(calls)
            restarted.startup_recovery()

        self.assertEqual(calls, [])
        self.assertEqual(self._stale_record_events(), [])
        self.assertFalse(restarted.scheduler.paused)
        self.assertFalse(restarted.scheduler.persisted_state()["paused"])

    def test_startup_makes_the_deploy_check_due_under_the_new_build(self) -> None:
        # The card must not keep reporting a pre-deploy verdict until the hour
        # is up: a new process is a new deployment, and the check re-judges it.
        stale = "behind: deployed 111111111111 is not origin/main 222222222222"
        self.db.finish_scheduled_task(
            "deploy-check",
            outcome="behind",
            detail=stale,
            next_run_at=time.time() + 3600,
            failures=0,
        )
        restarted = self._restarted()
        restarted.startup_recovery()
        task = self.db.get_scheduled_task("deploy-check")
        self.assertLessEqual(task.next_run_at, time.time())
        self.assertEqual(task.last_detail, stale, "the recorded run's heads are left alone")

    def test_startup_repairs_a_support_wait_without_an_owner_decision(self) -> None:
        stranded = self.db.create_item(
            kind=ItemKind.MODEL,
            title="t9 stranded approval wait",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
        )
        restarted = self._restarted()
        with self.assertLogs("autofactory.runtime", level="INFO") as captured:
            restarted.startup_recovery()
        self.assertEqual(
            (self.db.get_item(stranded.id).stage, self.db.get_item(stranded.id).status),
            (Stage.AUTHORING, ItemStatus.QUEUED),
        )
        self.assertTrue(
            any(
                "repaired 1 item(s) awaiting approval with no pending owner gate" in line
                and stranded.id in line
                for line in captured.output
            )
        )

    def test_startup_clears_a_deploy_wait_under_a_changed_build_head(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="waits on the daemon build",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=ItemStatus.BLOCKED,
            spec={
                "support": {
                    "deploy_required": {
                        "summary": "restart autofactory.service",
                        "stage": "verifying",
                        "requested_at": "2026-12-01T00:00:00.000000Z",
                        "deploy_head": "head-a",
                    }
                }
            },
        )
        started = self._restarted()
        with mock.patch(
            "autofactory.pipeline.support.code_identity", return_value="head-b"
        ), mock.patch.object(
            started.scheduler, "tick", wraps=started.scheduler.tick
        ) as tick, self.assertLogs("autofactory.runtime", level="INFO") as captured:
            started.startup_recovery()
        # The wake is one dispatch attempt; the scheduler is still paused here.
        tick.assert_called_once_with(max_dispatches=1)
        live = self.db.get_item(item.id)
        self.assertEqual(live.status, ItemStatus.QUEUED)
        self.assertEqual(live.next_retry_at, 0.0)
        self.assertTrue(
            any("cleared 1 deploy wait(s)" in line and item.id in line for line in captured.output)
        )
        self.assertEqual(
            len(
                [
                    event
                    for event in self.db.list_events(entity_id=item.id)
                    if event.event_type == "item.deploy_wait_cleared"
                ]
            ),
            1,
        )

    def test_startup_clears_a_dead_or_empty_merge_lock_and_keeps_a_live_one(self) -> None:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()

        def _lock_rows() -> int:
            return int(
                self.db._conn().execute("SELECT COUNT(*) FROM merge_lock").fetchone()[0]
            )

        def _cleared() -> list:
            return [
                event
                for event in self.db.list_events(
                    entity_type="merge_queue", entity_id="lock"
                )
                if event.event_type == "merge.lock_cleared"
            ]

        self.assertTrue(self.db.acquire_merge_lock("merge:dead", actor="test"))
        self.db._conn().execute(
            "UPDATE merge_lock SET holder_proc = ? WHERE id = 1",
            (f"999999:{boot}:1",),
        )
        restarted = self._restarted()
        with self.assertLogs("autofactory.runtime", level="INFO") as captured:
            restarted.startup_recovery()
        self.assertTrue(
            any("cleared the merge lock" in line for line in captured.output),
            captured.output,
        )
        self.assertEqual(_lock_rows(), 0)
        self.assertEqual([e.payload["reason"] for e in _cleared()], ["dead-holder"])

        self.assertTrue(self.db.acquire_merge_lock("merge:empty", actor="test"))
        self.db._conn().execute("UPDATE merge_lock SET holder_proc = '' WHERE id = 1")
        restarted.startup_recovery()
        self.assertEqual(_lock_rows(), 0)
        self.assertEqual(
            [e.payload["reason"] for e in _cleared()],
            ["dead-holder", "empty-signature"],
        )

        self.assertTrue(self.db.acquire_merge_lock("merge:live", actor="test"))
        restarted.startup_recovery()
        self.assertEqual(self.db.merge_lock_holder(), "merge:live", "a live hold survives")
        self.assertEqual(len(_cleared()), 2)

    def test_startup_keeps_an_operator_pause(self) -> None:
        self.rt.scheduler.pause(actor="operator", reason="holding the fleet")
        restarted = self._restarted()
        restarted.startup_recovery()
        self.assertTrue(restarted.scheduler.paused)
        self.assertEqual(restarted.scheduler.persisted_state()["reason"], "holding the fleet")

    def test_startup_auto_resumes_after_running_state_and_clean_recovery(self) -> None:
        self.rt.scheduler.resume(actor="operator", reason="fleet window open")
        restarted = self._restarted()
        restarted.startup_recovery()
        self.assertFalse(restarted.scheduler.paused)
        self.assertFalse(restarted.scheduler.persisted_state()["paused"])

    def test_startup_stays_paused_when_recovery_opens_a_gate(self) -> None:
        from autofactory import gates

        self.rt.scheduler.resume(actor="operator", reason="fleet window open")
        restarted = self._restarted()

        def _opens_gate() -> list[str]:
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="restart victim",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            gates.open_technical_gate(
                self.db, item, GateType.UNKNOWN_EXCEPTION, "daemon restarted 3 times"
            )
            return []

        with mock.patch.object(restarted, "recover_interrupted_items", side_effect=_opens_gate):
            restarted.startup_recovery()
        self.assertTrue(restarted.scheduler.paused)

    def _events(self, item_id: str, event_type: str) -> list:
        return self.db.list_recent_events(
            entity_type="item", entity_id=item_id, event_type=event_type, limit=50
        )

    def _file_runtime(self) -> tuple[FactoryRuntime, FactoryDB]:
        """A runtime over a file DB: pool workers need a second connection."""
        db = FactoryDB(self.tmp / "pool.db")
        db.initialize()
        cfg = _cfg(self.tmp)
        db.sync_nodes_from_fleet(cfg.fleet)
        rt = FactoryRuntime(
            cfg=cfg,
            db=db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        self.addCleanup(db.close)
        self.addCleanup(rt.shutdown)
        return rt, db

    def _wait_for(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def test_dispatch_admitted_before_a_pause_is_refused_when_it_starts(self) -> None:
        """Incident: the scheduler admitted a run pre-pause; the worker started it after."""
        item = self._running(Stage.PRE_PRODUCTION)
        handler = mock.Mock(return_value=SimpleNamespace(ok=True))
        self.assertTrue(self.rt.scheduler.paused)
        self.rt._run_guarded(handler, item, True)
        handler.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        refused = self._events(item.id, "dispatch.refused_paused")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0].payload["source"], "pool")

    def test_async_submission_is_fenced_at_execution_time(self) -> None:
        rt, db = self._file_runtime()
        item = db.create_item(
            kind=ItemKind.MODEL, title="t", stage=Stage.PRE_PRODUCTION, status=ItemStatus.QUEUED
        )
        item = db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        calls: list[str] = []
        submit = rt._async(lambda it: calls.append(it.id) or SimpleNamespace(ok=True))
        submit(item)
        self.assertTrue(
            self._wait_for(
                lambda: bool(
                    db.list_recent_events(
                        entity_type="item",
                        entity_id=item.id,
                        event_type="dispatch.refused_paused",
                        limit=10,
                    )
                )
            )
        )
        self.assertEqual(calls, [])
        # `runtime.py:673` records the refusal while `:693` requeues it later in
        # _run_guarded's `except DispatchPaused`, so on a loaded runner the status is
        # still RUNNING when the event lands. Wait for the requeue and assert the settled
        # status; do not tighten this back to an immediate compare.
        deadline = time.time() + 5.0
        while db.get_item(item.id).status is not ItemStatus.QUEUED and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_resumed_dispatch_proceeds(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        calls: list[str] = []

        def handler(it):
            calls.append(it.id)
            self.db.transition_item(
                it.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
            return SimpleNamespace(ok=True)

        self.rt.scheduler.resume(actor="operator", reason="test")
        self.rt._run_guarded(handler, item, True)
        self.assertEqual(calls, [item.id])
        self.assertFalse(self._events(item.id, "dispatch.refused_paused"))

    def test_mutation_control_without_the_pause_gate_the_run_starts(self) -> None:
        """Neutralising the gate reproduces a stage run starting after the pause."""
        item = self._running(Stage.PRE_PRODUCTION)
        started: list[str] = []

        def handler(it):
            started.append(it.id)
            self.db.create_stage_run(
                item_id=it.id, stage=it.stage, attempt=1, runner_kind=RunnerKind.OMP
            )
            self.db.transition_item(
                it.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
            return SimpleNamespace(ok=True)

        with mock.patch.object(
            type(self.rt.scheduler),
            "paused",
            new_callable=mock.PropertyMock,
            return_value=False,
        ):
            self.rt._run_guarded(handler, item, True)
        self.assertEqual(started, [item.id])
        self.assertEqual(len(self.db.list_stage_runs(item_id=item.id)), 1)
        self.assertFalse(self._events(item.id, "dispatch.refused_paused"))

    def test_every_stage_handler_refuses_while_paused(self) -> None:
        cases = (
            (Stage.FIT_ASSESSMENT, self.rt.handle_fit, self._running),
            (Stage.PRE_PRODUCTION, self.rt.handle_preprod, self._running),
            (Stage.PERFORMANCE_ASSESSMENT, self.rt.handle_perf, self._running),
            (Stage.INCLUSION_ASSESSMENT, self.rt.handle_inclusion, self._running),
            (Stage.RESEARCHING, self.rt.handle_support, self._running_support),
        )
        for stage, handler, make in cases:
            item = make(stage)
            with self.subTest(stage=stage):
                with self.assertRaises(DispatchPaused):
                    handler(item)
                refused = self._events(item.id, "dispatch.refused_paused")
                self.assertEqual(len(refused), 1)
                self.assertEqual(refused[0].payload["source"], f"handler:{stage.value}")
                self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)
                self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])

    def test_in_flight_turn_is_untouched_by_a_pause(self) -> None:
        rt, db = self._file_runtime()
        item = db.create_item(
            kind=ItemKind.MODEL, title="t", stage=Stage.PRE_PRODUCTION, status=ItemStatus.QUEUED
        )
        item = db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        started = threading.Event()
        release = threading.Event()

        def handler(it):
            started.set()
            self.assertTrue(release.wait(5.0))
            db.transition_item(
                it.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
            return SimpleNamespace(ok=True)

        rt.scheduler.resume(actor="operator", reason="test")
        worker = threading.Thread(target=rt._run_guarded, args=(handler, item, True))
        worker.start()
        self.assertTrue(started.wait(5.0))
        rt.scheduler.pause(actor="tui", source="tui", reason="hold")
        release.set()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertFalse(
            db.list_recent_events(
                entity_type="item",
                entity_id=item.id,
                event_type="dispatch.refused_paused",
                limit=10,
            )
        )

    def test_startup_recovers_a_paused_run_as_a_requeue(self) -> None:
        """A turn stopped by a scheduler pause is recoverable work, not a failure."""
        item = self._running_support(Stage.RESEARCHING)
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.RESEARCHING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(
            run.id,
            status="paused",
            error_class="paused",
            error_detail=PAUSE_REQUEUE_REASON,
        )
        restarted = self._restarted()
        self.assertIn(item.id, restarted.recover_interrupted_items())
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.RESEARCHING, ItemStatus.QUEUED))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(self.db.get_stage_run(run.id).status, "paused")

    def test_settle_requeues_a_paused_turn_instead_of_an_approval_card(self) -> None:
        item = self._running_support(Stage.AUTHORING)
        self.rt._settle(
            item,
            SimpleNamespace(
                ok=True,
                deferred=False,
                exec_status="paused",
                error_class="paused",
                detail=PAUSE_REQUEUE_REASON,
            ),
        )
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertNotIn(
            "troubleshooting.episode_reset",
            [
                e.event_type
                for e in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            ],
        )

    def test_deferred_result_requeues_instead_of_stranding(self) -> None:
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        self.rt._run_guarded(lambda _it: SimpleNamespace(deferred=True, error="no slots"), item)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_deferred_result_that_requeued_itself_does_not_reset_episode(self) -> None:
        item = self._running_support(Stage.VERIFYING)
        queued = self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="test",
            reason="deferred: repair checks still pending",
        )
        self.rt._settle(
            queued,
            SimpleNamespace(
                ok=True,
                deferred=True,
                exec_status="deferred",
                error="repair checks still pending",
            ),
        )
        resets = [
            event
            for event in self.db.list_recent_events(
                entity_type="item", entity_id=item.id
            )
            if event.event_type == "troubleshooting.episode_reset"
        ]
        self.assertEqual(resets, [])

    def test_stale_conflict_error_never_settles_over_the_newer_run(self) -> None:
        """A vN handler's CAS conflict must not preempt the live newer dispatch."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        bumped = self.db.update_item(
            item.id, expected_version=item.version, retry_count=1
        )
        newer_run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )

        def stale_requeue(_it):
            raise ConflictError("CAS version mismatch on item")

        with mock.patch.object(self.rt, "_run_triage_turn") as turn:
            self.rt._run_guarded(stale_requeue, item)
            turn.assert_not_called()
        updated = self.db.get_item(item.id)
        self.assertEqual(
            (updated.stage, updated.status),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.RUNNING),
        )
        self.assertEqual(updated.version, bumped.version)
        self.assertEqual(self.db.get_stage_run(newer_run.id).finished_at, "")
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertFalse(self._events(item.id, "item.stale_turn_requeued"))

    def test_perf_requeue_conflict_returns_a_stale_result_and_never_requeues(self) -> None:
        """perf.py's own stale retry result still settles as a requeue, not a strand."""
        root = self.tmp / "repo"
        recipe_rel = "recipes/explore/arm.yaml"
        (root / recipe_rel).parent.mkdir(parents=True)
        (root / recipe_rel).write_text(
            "model: org/arm\ndefaults:\n  port: 8000\n", encoding="utf-8"
        )
        queued = self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf stale item",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=recipe_rel,
        )
        item = self.db.transition_item(
            queued.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        bumped = self.db.update_item(item.id, expected_version=item.version, retry_count=1)
        self.db.update_item(item.id, expected_version=bumped.version, retry_count=2)
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-1", node_ids=("node-31",)
        )
        executor = mock.Mock()
        executor.execute.return_value = ExecutionResult(
            run_id="r-stale", status="preflight_failed", detail="stub", teardown_clean=True
        )
        with mock.patch(
            "autofactory.pipeline.perf.record_verified_receipt",
            return_value=(
                SimpleNamespace(id="receipt-1"),
                SimpleNamespace(measured=False, reasons=("not ready",)),
                self.tmp / "receipt.json",
            ),
        ):
            res = run_perf_stage(
                self.db,
                self.cfg.fleet,
                lease_manager,
                executor,
                FakeSSHTransport(self.cfg.fleet),
                item,
                repo_dir=root,
                receipts_root=self.tmp / "receipts",
                benchmark_runner=mock.Mock(
                    side_effect=AssertionError("benchmark must not run")
                ),
                port_prober=lambda _nodes, _port: [],
            )
        self.assertTrue(res.stale)
        self.assertFalse(res.deferred)
        with mock.patch.object(self.rt, "_begin_troubleshooting") as begin:
            self.rt._settle(item, res)
            begin.assert_not_called()
        updated = self.db.get_item(item.id)
        self.assertEqual(
            (updated.stage, updated.status),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
        )
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertFalse(
            [
                run
                for run in self.db.list_stage_runs(item_id=item.id)
                if not run.finished_at
            ]
        )
        self.assertEqual(len(self._events(item.id, "item.stale_turn_requeued")), 1)

    def test_mid_turn_budget_write_requeues_the_stale_perf_turn(self) -> None:
        """A spec write mid-turn bumps the version; the turn must not strand."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)

        def budget_write_then_conflict(it):
            self.db.set_item_budget(
                it.id,
                allowed_h=2.0,
                allowed_usd=5.0,
                actor="operator",
                note="mid-turn",
            )
            # The handler's final write still carries the dispatched version.
            self.db.update_item(it.id, expected_version=it.version, retry_count=1)

        self.rt._run_guarded(budget_write_then_conflict, item)
        updated = self.db.get_item(item.id)
        self.assertEqual(
            (updated.stage, updated.status),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
        )
        self.assertEqual(updated.version, item.version + 2)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), [])
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(self.db.list_active_leases(), [])
        events = self._events(item.id, "item.stale_turn_requeued")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["dispatched_version"], item.version)
        self.assertEqual(events[0].payload["current_version"], item.version + 1)

    def test_perf_max_retries_version_bump_still_enters_troubleshooting(self) -> None:
        """perf.py's max-retries branch bumps the version; _settle must still fail the item."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        bumped = self.db.update_item(item.id, expected_version=item.version, retry_count=2)
        result = PerfStageResult(ok=False, item=bumped, error="perf not measured")
        with mock.patch.object(self.rt, "_begin_troubleshooting") as begin:
            self.rt._settle(item, result)
            begin.assert_called_once()

    _RETRY_TRIAGE = {
        "action": "retry",
        "reason": "transient launcher exit",
        "confidence": "high",
        "edits": [],
        "target_stage": "",
        "retry_scope": "stage",
    }

    def _leg_result(self, item, run_id: str) -> PerfStageResult:
        return PerfStageResult(
            ok=False,
            item=item,
            error="perf not measured",
            execution=ExecutionResult(
                run_id=run_id,
                status="preflight_failed",
                detail="stub",
                teardown_clean=True,
            ),
        )

    def test_settle_settles_a_perf_leg_result_against_its_parent_run(self) -> None:
        """Regression: run-…-a1 is the item's own run, not a superseded turn."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        run_x = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(
                ok=True, payload=self._RETRY_TRIAGE, cost_usd=0.01
            ),
        ):
            self.rt._settle(item, self._leg_result(item, f"{run_x.id}-a1"))
        current = self.db.get_item(item.id)
        self.assertEqual(
            (current.stage, current.status),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
        )
        self.assertEqual(len(self._events(item.id, "troubleshooting.action")), 1)
        self.assertFalse(self._events(item.id, "item.turn_superseded"))

    def test_settle_still_bails_when_the_origin_run_is_truly_superseded(self) -> None:
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        old = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        newer = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=2,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        with mock.patch.object(self.rt, "_begin_troubleshooting") as begin:
            self.rt._settle(item, self._leg_result(item, f"{old.id}-b2"))
            begin.assert_not_called()
        stale = self._events(item.id, "item.turn_superseded")
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0].payload["origin_run_id"], old.id)
        self.assertEqual(stale[0].payload["current_run_id"], newer.id)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)

    def test_triage_accepts_a_leg_origin_as_its_own_parent_run(self) -> None:
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        run_x = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(
                ok=True, payload=self._RETRY_TRIAGE, cost_usd=0.01
            ),
        ):
            self.rt._begin_troubleshooting(
                item,
                SimpleNamespace(ok=False, error="launcher exited"),
                origin_run_id=f"{run_x.id}-a1",
            )
        current = self.db.get_item(item.id)
        self.assertEqual(
            (current.stage, current.status),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
        )
        self.assertEqual(len(self._events(item.id, "troubleshooting.action")), 1)

    def test_handle_perf_passes_the_configured_retry_cap(self) -> None:
        self.rt.scheduler.resume(actor="operator", reason="test")
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        with mock.patch(
            "autofactory.runtime.run_perf_stage", return_value=SimpleNamespace(ok=True)
        ) as stage, mock.patch("autofactory.runtime._logs_url", return_value=""):
            self.rt.handle_perf(item)
        self.assertEqual(self.cfg.app.scheduler.max_retries, 3)
        self.assertEqual(stage.call_args.kwargs["max_retries"], 3)

    def test_perf_stage_keeps_its_default_retry_cap_without_a_configured_value(self) -> None:
        """A direct caller that passes no cap still stops at perf's own default of 2."""
        root = self.tmp / "repo"
        recipe_rel = "recipes/explore/arm.yaml"
        (root / recipe_rel).parent.mkdir(parents=True)
        (root / recipe_rel).write_text(
            "model: org/arm\ndefaults:\n  port: 8000\n", encoding="utf-8"
        )
        queued = self.db.create_item(
            kind=ItemKind.MODEL,
            title="perf default retries",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            recipe_path=recipe_rel,
        )
        item = self.db.transition_item(
            queued.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        item = self.db.update_item(
            item.id, expected_version=item.version, retry_count=1
        )
        lease_manager = mock.Mock()
        lease_manager.acquire_for_shape.return_value = SimpleNamespace(
            id="lease-1", node_ids=("node-31",)
        )
        executor = mock.Mock()
        executor.execute.return_value = ExecutionResult(
            run_id="r-leg", status="preflight_failed", detail="stub", teardown_clean=True
        )
        with mock.patch(
            "autofactory.pipeline.perf.record_verified_receipt",
            return_value=(
                SimpleNamespace(id="receipt-1"),
                SimpleNamespace(measured=False, reasons=("not ready",)),
                self.tmp / "receipt.json",
            ),
        ):
            res = run_perf_stage(
                self.db,
                self.cfg.fleet,
                lease_manager,
                executor,
                FakeSSHTransport(self.cfg.fleet),
                item,
                repo_dir=root,
                receipts_root=self.tmp / "receipts",
                benchmark_runner=mock.Mock(
                    side_effect=AssertionError("benchmark must not run")
                ),
                port_prober=lambda _nodes, _port: [],
            )
        self.assertFalse(res.ok)
        self.assertFalse(res.stale)
        current = self.db.get_item(item.id)
        self.assertEqual(current.retry_count, 2)
        self.assertEqual(current.status, ItemStatus.RUNNING)

    def test_handler_that_leaves_item_running_retries_via_triage(self) -> None:
        """Negative control: a silent omp failure must not leave the item `running` forever."""
        item = self._running()
        payload = {
            "action": "retry",
            "reason": "transient omp timeout",
            "confidence": "high",
            "edits": [],
            "target_stage": "",
            "retry_scope": "stage",
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(
                ok=True, payload=payload, cost_usd=0.01, transcript_path="/tmp/triage.jsonl"
            ),
        ):
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="omp:timeout"), item)
            # _run_guarded needs the item; call via a fail-then-settle helper below.
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        events = self.db.list_events(entity_type="item", entity_id=item.id)
        started = [e for e in events if e.event_type == "troubleshooting.started"]
        actions = [e for e in events if e.event_type == "troubleshooting.action"]
        self.assertEqual(len(started), 1)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0].payload["action"], "retry")
        self.assertEqual({e.actor for e in started + actions}, {"triage-agent"})

    def test_triage_in_flight_cannot_interrupt_a_newer_run(self) -> None:
        """A triage pass for run X must never act on run Y the item moved to meanwhile."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        run_x = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        payload = {
            "action": "retry",
            "reason": "transient launcher exit",
            "confidence": "high",
            "edits": [],
            "target_stage": "",
            "retry_scope": "stage",
        }
        newer: list[str] = []

        def stop_requeue_and_dispatch(*_args, **_kwargs):
            # The operator stops the failing boot mid-triage; the scheduler requeues
            # and re-dispatches the item as a fresh stage run.
            self.db.transition_item(
                item.id, to_status=ItemStatus.QUEUED, expected_status=ItemStatus.TROUBLESHOOTING
            )
            self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            newer.append(
                self.db.create_stage_run(
                    item_id=item.id,
                    stage=Stage.PERFORMANCE_ASSESSMENT,
                    attempt=2,
                    runner_kind=RunnerKind.SSH_EXEC,
                ).id
            )
            return SimpleNamespace(ok=True, payload=payload, cost_usd=0.01)

        with mock.patch.object(self.rt, "_run_triage_turn", side_effect=stop_requeue_and_dispatch):
            self.rt._begin_troubleshooting(
                item,
                SimpleNamespace(ok=False, error="launcher exited"),
                origin_run_id=run_x.id,
            )
        self.assertEqual(len(newer), 1)
        current = self.db.get_item(item.id)
        self.assertEqual(
            (current.stage, current.status),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.RUNNING),
        )
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(self.db.get_stage_run(newer[0]).status, "running")
        events = self.db.list_events(entity_type="item", entity_id=item.id)
        self.assertFalse([e for e in events if e.event_type == "troubleshooting.action"])
        self.assertFalse([e for e in events if e.event_type == "troubleshooting.escalated"])
        stale = [e for e in events if e.event_type == "item.turn_superseded"]
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0].payload["origin_run_id"], run_x.id)
        self.assertEqual(stale[0].payload["current_run_id"], newer[0])

    def test_mutation_control_stale_triage_without_the_guard_interrupts_the_new_run(self) -> None:
        """With the origin guard neutralised the old bug reproduces, proving the test above bites."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        run_x = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        payload = {
            "action": "retry",
            "reason": "transient launcher exit",
            "confidence": "high",
            "edits": [],
            "target_stage": "",
            "retry_scope": "stage",
        }
        newer: list[str] = []

        def stop_requeue_and_dispatch(*_args, **_kwargs):
            self.db.transition_item(
                item.id, to_status=ItemStatus.QUEUED, expected_status=ItemStatus.TROUBLESHOOTING
            )
            self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            newer.append(
                self.db.create_stage_run(
                    item_id=item.id,
                    stage=Stage.PERFORMANCE_ASSESSMENT,
                    attempt=2,
                    runner_kind=RunnerKind.SSH_EXEC,
                ).id
            )
            return SimpleNamespace(ok=True, payload=payload, cost_usd=0.01)

        with mock.patch.object(self.rt, "_origin_is_current", return_value=True), mock.patch.object(
            self.rt, "_run_triage_turn", side_effect=stop_requeue_and_dispatch
        ):
            self.rt._begin_troubleshooting(
                item,
                SimpleNamespace(ok=False, error="launcher exited"),
                origin_run_id=run_x.id,
            )
        current = self.db.get_item(item.id)
        self.assertEqual(current.status, ItemStatus.BLOCKED)
        self.assertEqual(
            [g.gate_type for g in self.db.list_gates(item_id=item.id)],
            [GateType.FAILURE_TRIAGE],
        )
        self.assertEqual(self.db.get_stage_run(newer[0]).status, "running")

    def test_paused_scheduler_defers_triage_until_resume(self) -> None:
        """A pause that lands mid-stage must not start triage in the worker slot."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        self.rt.scheduler._paused = True
        self.rt.scheduler._paused_at = "2099-01-01T00:00:00Z"
        with mock.patch.object(self.rt, "_run_triage_turn") as turn:
            self.rt._begin_troubleshooting(item, SimpleNamespace(ok=False, error="boom"))
        turn.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        deferred = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "troubleshooting.deferred"
        ]
        self.assertEqual(deferred[-1].payload["reason"], "scheduler_paused")
        # Negative control: without the pause the same call takes the prepatch path.
        running = self._running(Stage.PERFORMANCE_ASSESSMENT)
        self.rt.scheduler._paused = False
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(
                ok=True,
                payload={
                    "action": "retry",
                    "reason": "transient",
                    "confidence": "high",
                    "edits": [],
                    "target_stage": "",
                    "retry_scope": "stage",
                },
                cost_usd=0.0,
            ),
        ) as again:
            self.rt._begin_troubleshooting(running, SimpleNamespace(ok=False, error="boom"))
        again.assert_called_once()

    def test_handler_exception_enters_triage_and_escalates_with_agent_actor(self) -> None:
        item = self._running()

        def boom(_it):
            raise RuntimeError("ssh exploded")

        payload = {
            "action": "escalate",
            "reason": "fleet ssh is unreachable; needs operator",
            "confidence": "high",
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload, cost_usd=0.02),
        ):
            self.rt._run_guarded(boom, item)
        # A technical failure parks blocked for the factory, never in the owner queue.
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual([g.gate_type for g in gates], [GateType.FAILURE_TRIAGE])
        self.assertEqual(gates[0].details["origin"], "agent")
        self.assertIn("ssh exploded", gates[0].details["exec_detail"])
        item_events = self.db.list_events(entity_type="item", entity_id=item.id)
        escalated = [e for e in item_events if e.event_type == "troubleshooting.escalated"]
        self.assertEqual(len(escalated), 1)
        self.assertEqual(escalated[0].actor, "triage-agent")
        gate_events = [
            e for e in self.db.list_events(entity_type="gate") if e.payload.get("gate_type") == "failure_triage"
        ]
        self.assertEqual(gate_events[0].actor, "triage-agent")
        self.assertEqual(self.rt._inflight, set())

    def test_non_license_asset_failure_still_opens_failure_triage(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        payload = {
            "action": "escalate",
            "reason": "download locked; needs operator",
            "confidence": "high",
        }

        def boom(_it):
            raise AssetAcquisitionError(
                "hf download failed on head (rc=255): Still waiting to acquire lock on "
                "/mnt/beegfs/huggingface/hub/.locks/org--model/x.lock",
                returncode=255,
                detail="Still waiting to acquire lock on /mnt/beegfs/huggingface/hub/.locks/",
            )

        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload, cost_usd=0.02),
        ):
            self.rt._run_guarded(boom, item)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual([g.gate_type for g in gates], [GateType.FAILURE_TRIAGE])

    def _pinned_snapshot_item(self):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="Pinned snapshot",
            model_repo="inclusionAI/Ling-3.2-air",
            model_revision="d2c0f18ceafe47b3f7e5a894cc26ddc975f6668b",
            fit={"needs_download": False, "needs_container_build": False},
        )

    def test_identical_signature_retry_refusal_escalates_as_bounds(self) -> None:
        item = self._running()
        sig = FactoryRuntime._failure_signature(Stage.FIT_ASSESSMENT, "ValueError", "same failure")
        item = self.db.update_item(
            item.id, expected_version=item.version, last_error_sig=sig
        )
        payload = {
            "action": "retry",
            "reason": "try again",
            "confidence": "low",
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ):
            self.rt._run_guarded(
                lambda _it: SimpleNamespace(
                    ok=False, error="same failure", error_class="ValueError", detail="same failure"
                ),
                item,
            )
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual(gates[0].details["origin"], "bounds")
        self.assertIn("identical error signature", gates[0].details["agent_reason"])

    def test_triage_turn_persists_its_verdict_on_the_run(self) -> None:
        item = self._running_support()
        self.cfg.app.troubleshooting = TroubleshootingConfig()
        workspace = self.tmp / "triage-ws"
        workspace.mkdir()
        payload = {"action": "retry", "reason": "transient", "confidence": "low"}
        self.rt.omp.run_stage.return_value = SimpleNamespace(
            ok=True,
            payload=payload,
            cost_usd=0.02,
            tokens_in=5,
            tokens_out=6,
            transcript_path="/tmp/triage.jsonl",
            error_class="",
            error_detail="",
            truncations=(),
        )
        self.rt._run_triage_turn(item, {"stage_run_id": ""}, workspace, attempt=1)
        runs = [
            run for run in self.db.list_stage_runs(item_id=item.id) if run.run_kind == "triage"
        ]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].output, payload)

    def test_a_triage_turn_timeout_self_repairs_once_instead_of_parking(self) -> None:
        item = self._running_support()
        with mock.patch.object(self.rt, "_run_triage_turn") as turn:
            turn.return_value = SimpleNamespace(
                ok=False,
                payload={},
                error_class="timeout",
                error_detail="timed out after 1800s",
                transcript_path="/tmp/triage.jsonl",
            )
            self.rt._run_guarded(
                lambda _it: SimpleNamespace(
                    ok=False,
                    error="serve did not answer",
                    error_class="transport_error",
                    detail="serve did not answer",
                ),
                item,
            )
        updated = self.db.get_item(item.id)
        self.assertEqual(updated.status, ItemStatus.QUEUED)
        self.assertGreater(updated.next_retry_at, 0.0)
        self.assertEqual(updated.spec["support"]["failure_class"], "triage_turn_timeout")
        gate = self.db.list_gates(item_id=item.id)[0]
        self.assertEqual(gate.details["failure_class"], "triage_turn_timeout")
        self.assertIn("[class: triage_turn_timeout]", gate.summary)

    def test_attempt_bound_exhaustion_escalates_without_a_triage_turn(self) -> None:
        item = self._running()
        for n in range(3):
            self.db.append_event(
                "item",
                item.id,
                "troubleshooting.started",
                actor="triage-agent",
                payload={"attempt": n + 1},
            )
        with mock.patch.object(self.rt, "_run_triage_turn") as turn:
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="boom"), item)
            turn.assert_not_called()
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual(gates[0].details["origin"], "bounds")
        self.assertEqual(gates[0].details["bounds"]["max_attempts"], 3)

    def test_reassess_applies_exact_workspace_edit_and_moves_stage(self) -> None:
        repo = self.tmp / "repo" / "recipes"
        repo.mkdir(parents=True)
        (repo / "a.yaml").write_text("model_revision: old\n", encoding="utf-8")
        item = self._running(Stage.PRE_PRODUCTION)
        payload = {
            "action": "reassess",
            "reason": "recipe revision typo",
            "confidence": "high",
            "target_stage": "fit_assessment",
            "edits": [
                {
                    "path": "recipes/a.yaml",
                    "find": "model_revision: old",
                    "replace": "model_revision: new",
                }
            ],
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(
                ok=True, payload=payload, transcript_path="/tmp/triage.jsonl"
            ),
        ):
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="validate failed"), item)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED))
        workspace_path = Path(updated.spec["workspace_path"])
        self.assertTrue((workspace_path / "recipes" / "a.yaml").is_file())
        self.assertEqual(
            (workspace_path / "recipes" / "a.yaml").read_text(encoding="utf-8"),
            "model_revision: new\n",
        )
        actions = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "troubleshooting.action"
        ]
        self.assertTrue(actions[0].payload["applied"])
        self.assertEqual(actions[0].payload["target_stage"], "fit_assessment")

    def test_reassess_edits_the_retained_support_workspace(self) -> None:
        workspace = self.tmp / "state" / "workspaces" / "item-support-authoring"
        recipe = workspace / "recipes" / "explore" / "a.yaml"
        recipe.parent.mkdir(parents=True)
        recipe.write_text("gpu_memory_utilization: 0.78\n", encoding="utf-8")
        item = self._running_support(Stage.VERIFYING)
        item = self.db.update_item(
            item.id,
            expected_version=item.version,
            spec={"support": {"workspace_path": str(workspace)}},
        )
        payload = {
            "action": "reassess",
            "reason": "host memory pressure",
            "confidence": "high",
            "target_stage": "authoring",
            "edits": [
                {
                    "path": "recipes/explore/a.yaml",
                    "find": "gpu_memory_utilization: 0.78",
                    "replace": "gpu_memory_utilization: 0.70",
                }
            ],
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ):
            self.rt._run_guarded(
                lambda _it: SimpleNamespace(ok=False, error="boot failed"), item
            )
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(recipe.read_text(encoding="utf-8"), "gpu_memory_utilization: 0.70\n")
        self.assertEqual(updated.spec["support"]["workspace_path"], str(workspace))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_reassess_non_unique_find_escalates_as_triage_error(self) -> None:
        repo = self.tmp / "repo" / "recipes"
        repo.mkdir(parents=True)
        (repo / "a.yaml").write_text("x: 1\nx: 1\n", encoding="utf-8")
        item = self._running(Stage.PRE_PRODUCTION)
        payload = {
            "action": "reassess",
            "reason": "repair",
            "confidence": "medium",
            "target_stage": "fit_assessment",
            "edits": [{"path": "recipes/a.yaml", "find": "x: 1", "replace": "x: 2"}],
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ):
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="bad"), item)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual(gates[0].details["origin"], "triage_error")

    def test_restart_recovery_requeues_interrupted_items(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        item = self.db.update_item(
            item.id, expected_version=item.version, retry_count=2, last_error_sig="old"
        )
        support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support work",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )
        support = self.db.transition_item(
            support.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        stale_support_run = self.db.create_stage_run(
            item_id=support.id,
            stage=Stage.AUTHORING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.assertEqual(self.rt.recover_interrupted_items(), [item.id, support.id])
        recovered = self.db.get_item(item.id)
        self.assertEqual((recovered.stage, recovered.status), (Stage.PRE_PRODUCTION, ItemStatus.QUEUED))
        self.assertEqual((recovered.retry_count, recovered.last_error_sig), (0, ""))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        requeues = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "item.requeued"
        ]
        self.assertEqual(requeues[-1].payload["reason"], "daemon restart")
        reclaimed = self.db.get_item(support.id)
        self.assertEqual((reclaimed.stage, reclaimed.status), (Stage.AUTHORING, ItemStatus.QUEUED))
        self.assertEqual(self.db.list_gates(item_id=support.id), [])
        self.assertEqual(self.db.get_stage_run(stale_support_run.id).status, "interrupted")
        support_events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=support.id)
            if e.event_type == "support.reclaimed"
        ]
        self.assertEqual(len(support_events), 1)

    def test_support_failure_enters_triage_instead_of_an_immediate_gate(self) -> None:
        item = self._running_support(Stage.RESEARCHING)
        payload = {
            "action": "retry",
            "reason": "transient omp timeout",
            "confidence": "high",
            "edits": [],
            "target_stage": "",
            "retry_scope": "stage",
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(
                ok=True, payload=payload, cost_usd=0.01, transcript_path="/tmp/triage.jsonl"
            ),
        ):
            self.rt._run_guarded(
                lambda _it: SimpleNamespace(
                    ok=False,
                    error="recipe validation failed",
                    error_class="validation_failed",
                ),
                item,
            )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        events = self.db.list_events(entity_type="item", entity_id=item.id)
        self.assertEqual(
            [e.event_type for e in events if e.event_type.startswith("troubleshooting.")],
            ["troubleshooting.started", "troubleshooting.action"],
        )

    def test_support_transient_agent_failures_requeue_without_a_gate(self) -> None:
        cases = (
            ("nonzero_exit", '{"type":"session","version":3,"id":"01a2"}'),
            ("schema_error", "support payload missing non-empty 'plan'"),
            ("timeout", "omp timed out after 300s"),
            ("empty_response", "empty assistant response (omp exited 1, last events: aborted)"),
        )
        for error_class, detail in cases:
            with self.subTest(error_class=error_class):
                item = self._running_support(Stage.BACKLOG)
                with mock.patch.object(self.rt, "_run_triage_turn") as turn:
                    self.rt._run_guarded(
                        lambda _it: SimpleNamespace(
                            ok=False,
                            error=f"{error_class} failure",
                            error_class=error_class,
                            detail=detail,
                        ),
                        item,
                    )
                    turn.assert_not_called()
                updated = self.db.get_item(item.id)
                self.assertEqual(updated.status, ItemStatus.QUEUED)
                self.assertEqual(updated.retry_count, 1)
                self.assertGreater(updated.next_retry_at, time.time())
                self.assertEqual(self.db.list_gates(item_id=item.id), [])
                retries = [
                    e
                    for e in self.db.list_events(entity_type="item", entity_id=item.id)
                    if e.event_type == "support.retry"
                ]
                self.assertEqual(len(retries), 1)
                self.assertEqual(retries[0].payload["n"], 1)
                self.assertEqual(retries[0].payload["error_class"], error_class)

    def test_interrupted_support_failure_requeues_without_budget_or_gate(self) -> None:
        item = self._running_support(Stage.BACKLOG)
        self.rt._settle(
            item,
            SimpleNamespace(
                ok=False,
                error="omp exited 143",
                error_class="nonzero_exit",
                detail="omp exited 143: Stopped by SIGTERM",
            ),
        )
        updated = self.db.get_item(item.id)
        self.assertEqual(updated.status, ItemStatus.QUEUED)
        self.assertEqual(updated.retry_count, 0)
        self.assertEqual(updated.last_error_sig, "")
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(updated.spec["interruptions"][0]["cause"], "daemon_shutdown")
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "support.interrupted"
        ]
        self.assertEqual(len(events), 1)

    def test_external_preflight_failure_requeues_free(self) -> None:
        item = self._running_support(Stage.VERIFYING)
        self.rt._settle(
            item,
            SimpleNamespace(
                ok=False,
                error="support verification boot did not reach a healthy, clean state",
                error_class="boot_failed",
                detail=(
                    "boot_verdict=preflight_failed, oom_verdict=clean: "
                    "node-30:8010 already in use by beegfs-mgmtd"
                ),
            ),
        )
        updated = self.db.get_item(item.id)
        self.assertEqual(updated.status, ItemStatus.QUEUED)
        self.assertEqual(updated.retry_count, 0)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(updated.spec["interruptions"][0]["cause"], "environment_preflight")
        # Free of budget, but never re-armed at once: a deterministic preflight
        # fault would otherwise loop a boot every few seconds.
        self.assertGreaterEqual(updated.next_retry_at, time.time() + 55)

    def test_repeated_environment_preflight_backs_off_and_pause_starts_no_retry(self) -> None:
        item = self._running_support(Stage.VERIFYING)
        detail = (
            "boot_verdict=preflight_failed, oom_verdict=unknown: "
            "BeeGFS snapshot preflight failed: node-31 missing (snapshot directory absent)"
        )
        self.rt._interrupt_item(item, "environment_preflight", detail)
        first = self.db.get_item(item.id)
        self.assertGreaterEqual(first.next_retry_at, time.time() + 55)
        running = self.db.transition_item(
            first.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        self.rt._interrupt_item(running, "environment_preflight", detail)
        second = self.db.get_item(item.id)
        # Second identical fault backs off by the next ladder step, still budget-free.
        self.assertGreaterEqual(second.next_retry_at, time.time() + 295)
        self.assertEqual(second.retry_count, 0)
        self.db.update_item(item.id, next_retry_at=0.0, actor="test")
        self.rt.scheduler.pause(actor="test")
        runs_before = self.db.list_stage_runs(item_id=item.id)
        report = self.rt.scheduler.tick()
        self.assertTrue(report.paused)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id), runs_before)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_support_asset_license_failure_opens_license_gate_without_triage(self) -> None:
        item = self._running_support(Stage.VERIFYING)
        with mock.patch.object(self.rt, "_run_triage_turn") as turn:
            self.rt._run_guarded(
                lambda _it: SimpleNamespace(
                    ok=False,
                    error_class="AssetAcquisitionError",
                    error="GatedRepoError: repository is gated",
                    detail="GatedRepoError: access to model org/model is restricted",
                    exec_status="exception",
                ),
                item,
            )
        turn.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual([g.gate_type for g in gates], [GateType.LICENSE_UNLOCK])
        self.assertEqual(gates[0].details["decision_kind"], "license")

    def test_support_handlers_are_registered(self) -> None:
        self.assertTrue(self.rt.scheduler.support_dispatch)
        self.assertEqual(self.rt.scheduler.missing_support_handlers, ())

    def test_support_dispatch_can_be_disabled_without_blocking_resume(self) -> None:
        cfg = _cfg(self.tmp)
        cfg.app.scheduler = SchedulerConfig(support_dispatch=False)
        db = FactoryDB(":memory:")
        db.initialize()
        rt = FactoryRuntime(
            cfg=cfg,
            db=db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        try:
            self.assertFalse(rt.scheduler.support_dispatch)
            self.assertEqual(rt.scheduler.missing_support_handlers, ())
            self.assertTrue(rt.scheduler.pipeline_ready)
            rt.scheduler.resume(actor="operator", reason="test")
        finally:
            rt.shutdown()
            db.close()

    def test_support_off_registers_exactly_the_backlog_handler(self) -> None:
        cfg = _cfg(self.tmp)
        cfg.app.scheduler = SchedulerConfig(support_dispatch=False)
        db = FactoryDB(":memory:")
        db.initialize()
        rt = FactoryRuntime(
            cfg=cfg,
            db=db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        try:
            # Merge jobs live on this track: backlog is always registered, and a
            # missing one still surfaces rather than silently disabling merges.
            self.assertEqual(set(rt.scheduler._support_handlers), {Stage.BACKLOG})
            self.assertEqual(rt.scheduler.missing_support_handlers, ())
            self.assertFalse(rt.scheduler.support_dispatch)
        finally:
            rt.shutdown()
            db.close()

    def test_triage_counters_reset_after_a_stage_success(self) -> None:
        item = self._running(Stage.FIT_ASSESSMENT)
        for n in range(3):
            self.db.append_event(
                "item",
                item.id,
                "troubleshooting.started",
                actor="triage-agent",
                payload={"attempt": n + 1},
            )
        self.db.append_event(
            "item",
            item.id,
            "troubleshooting.episode_reset",
            actor="runtime",
            payload={"reason": "stage succeeded"},
        )
        payload = {
            "action": "retry",
            "reason": "the previous episode is closed",
            "confidence": "high",
        }
        with mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ) as turn:
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="boom"), item)
            turn.assert_called_once()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_restart_recovery_requeues_troubleshooting_items(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.TROUBLESHOOTING, expected_status=ItemStatus.RUNNING
        )
        self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_shutdown_killed_triage_turn_reclaims_without_a_gate(self) -> None:
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.TROUBLESHOOTING, expected_status=ItemStatus.RUNNING
        )
        self.rt.begin_shutdown()
        self.rt._escalate(
            item,
            SimpleNamespace(
                error="omp exited 143",
                error_class="nonzero_exit",
                detail="omp exited 143: Stopped by SIGTERM",
            ),
            origin="triage_error",
            agent_reason="triage turn failed: omp exited 143",
            prior_actions=[],
            bounds={},
        )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        events = self.db.list_events(entity_type="item", entity_id=item.id)
        self.assertTrue(
            any(
                e.event_type == "item.requeued"
                and e.payload.get("reason") == "daemon shutdown"
                for e in events
            )
        )
        self.assertFalse(any(e.event_type == "troubleshooting.escalated" for e in events))

    def test_triage_failure_without_shutdown_still_opens_a_gate(self) -> None:
        """Negative control: a genuine crash keeps the failure path and its evidence."""
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.TROUBLESHOOTING, expected_status=ItemStatus.RUNNING
        )
        self.rt._escalate(
            item,
            SimpleNamespace(
                error="omp exited 143",
                error_class="nonzero_exit",
                detail="omp exited 143: Stopped by SIGTERM",
            ),
            origin="triage_error",
            agent_reason="triage turn failed: omp exited 143",
            prior_actions=[],
            bounds={},
        )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(
            [g.gate_type for g in self.db.list_gates(item_id=item.id)],
            [GateType.FAILURE_TRIAGE],
        )

    def test_shutdown_stage_failure_requeues_instead_of_triage(self) -> None:
        item = self._running()
        self.rt.begin_shutdown()
        self.rt._run_guarded(
            lambda _it: SimpleNamespace(
                error="omp exited 143",
                error_class="nonzero_exit",
                detail="Stopped by SIGTERM",
            ),
            item,
        )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_recovery_closes_orphan_stage_runs(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="orphan",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        # A just-started row stays open inside the age bound; past it, it closes.
        self.assertEqual(self.rt.finish_orphan_stage_runs(min_age_s=60.0), [])
        self.assertEqual(self.rt.finish_orphan_stage_runs(min_age_s=0.0), [run.id])
        finished = self.db.get_stage_run(run.id)
        self.assertEqual(finished.status, "interrupted")
        self.assertEqual(finished.error_class, "daemon_restart")

    def test_shutdown_reclaim_relabels_the_sigterm_run(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PRE_PRODUCTION,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(
            run.id,
            status="failed",
            error_class="nonzero_exit",
            error_detail="omp exited 143: Stopped by SIGTERM",
        )
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="runtime",
            reason="daemon shutdown interrupted the in-flight turn",
        )
        self.db.append_event(
            "item", item.id, "item.requeued", actor="runtime", payload={"reason": "daemon shutdown"}
        )
        self.assertEqual(self.rt._relabel_shutdown_killed_runs(), [run.id])
        relabeled = self.db.get_stage_run(run.id)
        self.assertEqual(relabeled.status, "interrupted")
        self.assertEqual(relabeled.error_class, "daemon_shutdown")

        # Startup reclaim emits `support.reclaimed` without a reason payload.
        support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="support kill",
            track=Track.SUPPORT,
            stage=Stage.RESEARCHING,
            status=ItemStatus.QUEUED,
        )
        support_run = self.db.create_stage_run(
            item_id=support.id,
            stage=Stage.RESEARCHING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(
            support_run.id,
            status="failed",
            error_class="nonzero_exit",
            error_detail="omp exited 143: Stopped by SIGTERM",
        )
        self.db.append_event(
            "item", support.id, "support.reclaimed", actor="runtime", payload={"stage": "researching"}
        )
        self.assertEqual(self.rt._relabel_shutdown_killed_runs(), [support_run.id])
        self.assertEqual(self.db.get_stage_run(support_run.id).status, "interrupted")

    def test_restart_recovery_gates_after_repeated_restarts(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        for _ in range(RESTART_REQUEUE_LIMIT):
            self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
            self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
            item = self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
        self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        gate = self.db.list_gates(item_id=item.id)[0]
        self.assertEqual(gate.gate_type, GateType.UNKNOWN_EXCEPTION)
        self.assertEqual(gate.details["restart_count"], RESTART_REQUEUE_LIMIT + 1)

    def test_stage_success_resets_the_restart_episode(self) -> None:
        item = self._running(Stage.PRE_PRODUCTION)
        self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

        def finish(_it):
            self.db.transition_item(
                item.id,
                to_stage=Stage.PERFORMANCE_ASSESSMENT,
                to_status=ItemStatus.QUEUED,
                expected_version=item.version,
                actor="test",
                reason="stage finished",
            )
            return SimpleNamespace(ok=True)

        self.rt._run_guarded(finish, item)
        resets = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "troubleshooting.episode_reset"
        ]
        self.assertEqual(resets[-1].payload["reason"], "stage succeeded")

        # Two restarts are a fresh budget after progress, so no gate yet.
        for _ in range(RESTART_REQUEUE_LIMIT - 1):
            self.rt.recover_interrupted_items()
            item = self.db.transition_item(
                item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_operator_requeue_starts_a_fresh_troubleshooting_episode(self) -> None:
        item = self._running(Stage.FIT_ASSESSMENT)
        self.db.append_event(
            "item",
            item.id,
            "troubleshooting.started",
            actor="triage-agent",
            payload={"attempt": 1},
        )
        # The operator fixed the environment and requeued the card.
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="operator",
            reason="wait cleared: the dependency landed",
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        payload = {"action": "retry", "reason": "fresh failure", "confidence": "high"}
        expired = SimpleNamespace(
            max_attempts=3, max_reassessments=2, episode_deadline_s=0, actor="triage-agent"
        )
        with mock.patch.object(
            self.rt, "_troubleshooting_config", return_value=expired
        ), mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ) as turn:
            self.rt._run_guarded(
                lambda _it: SimpleNamespace(ok=False, error="new failure"), item
            )
        turn.assert_called_once()
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_episode_deadline_starts_at_the_latest_gate_approval(self) -> None:
        item = self._running(Stage.FIT_ASSESSMENT)
        self.db.append_event(
            "item",
            item.id,
            "troubleshooting.started",
            actor="triage-agent",
            payload={"attempt": 1},
        )
        self.db.append_event(
            "gate",
            "gate-old-episode",
            "gate.resolved",
            actor="operator",
            payload={"item_id": item.id, "decision": "approved"},
        )
        payload = {"action": "retry", "reason": "fresh failure", "confidence": "high"}
        expired = SimpleNamespace(max_attempts=3, max_reassessments=2, episode_deadline_s=0, actor="triage-agent")
        with mock.patch.object(self.rt, "_troubleshooting_config", return_value=expired), mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ) as turn:
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="new failure"), item)
        turn.assert_called_once()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def test_self_repair_gate_approval_does_not_restart_the_episode(self) -> None:
        item = self._running()
        for n in range(3):
            self.db.append_event(
                "item",
                item.id,
                "troubleshooting.started",
                actor="triage-agent",
                payload={"attempt": n + 1},
            )
        self.db.append_event(
            "item",
            item.id,
            "item.transitioned",
            actor="operator",
            payload={"to_status": "queued", "reason": "self-repair: bounds"},
        )
        self.db.append_event(
            "gate",
            "gate-self-repair",
            "gate.resolved",
            actor="operator",
            payload={
                "item_id": item.id,
                "decision": "approved",
                "note": "self-repair: triage turn failed",
            },
        )
        with mock.patch.object(self.rt, "_run_triage_turn") as turn:
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="boom"), item)
            turn.assert_not_called()
        gates = self.db.list_gates(item_id=item.id)
        self.assertEqual(gates[0].details["origin"], "bounds")

    def test_resolver_deploy_restarts_the_troubleshooting_episode(self) -> None:
        item = self._running()
        for n in range(3):
            self.db.append_event(
                "item",
                item.id,
                "troubleshooting.started",
                actor="triage-agent",
                payload={"attempt": n + 1},
            )
        self.db.append_event(
            "item",
            item.id,
            "resolver.gate_cleared",
            actor="resolver",
            payload={"case_item_id": "item-resolver-test", "gates": []},
        )
        payload = {"action": "retry", "reason": "fresh failure", "confidence": "high"}
        expired = SimpleNamespace(
            max_attempts=3, max_reassessments=2, episode_deadline_s=0, actor="triage-agent"
        )
        with mock.patch.object(
            self.rt, "_troubleshooting_config", return_value=expired
        ), mock.patch.object(
            self.rt,
            "_run_triage_turn",
            return_value=SimpleNamespace(ok=True, payload=payload),
        ) as turn:
            self.rt._run_guarded(lambda _it: SimpleNamespace(ok=False, error="boom"), item)
        turn.assert_called_once()
        self.assertEqual(self.db.list_gates(item_id=item.id), [])

    def _interrupted_launch_lease(self, item) -> object:
        return self.db.create_lease(
            holder=f"perf:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-31",),
            item_id=item.id,
            expires_at=time.time() + 3600,
            launch_meta={
                "sparkrun_task_id": "task-live",
                "remote_recipe_path": "recipes/qwen4/arm.yaml",
                "remote_stage_dir": "/tmp/stage/run-1",
                "node_ids": ["node-31"],
            },
        )

    def test_restart_requeue_waits_for_verified_launch_reconcile(self) -> None:
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        self._interrupted_launch_lease(item)
        blocking = ClaimReconciliationResult(
            claims=(),
            reconciled_owners=(),
            blocking_claims=(
                SimpleNamespace(owner="run-1", resource="host:198.51.100.31", state="live"),
            ),
            skipped_unknown_owners=(),
        )
        with mock.patch(
            "autofactory.runtime.reconcile_dead_claims", return_value=blocking
        ), mock.patch("autofactory.runtime.reap_and_verify") as reap:
            self.assertEqual(self.rt.recover_interrupted_items(), [])
            reap.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertTrue(self.db.list_active_leases())
        blocked = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "item.requeue_blocked"
        ]
        self.assertIn("live/unknown sparkrun claim", blocked[-1].payload["blocked"])

        # Once the claim clears, the same boot path reaps, releases, and requeues.
        clean_claims = ClaimReconciliationResult(
            claims=(), reconciled_owners=(), blocking_claims=(), skipped_unknown_owners=()
        )
        clean_reap = ReapResult(
            found=(),
            stopped_tasks=("task-live",),
            removed=(),
            survivors=(),
            unprobeable_nodes=(),
        )
        with mock.patch(
            "autofactory.runtime.reconcile_dead_claims", return_value=clean_claims
        ), mock.patch(
            "autofactory.runtime.stop_detached_launcher",
            return_value=LauncherStopResult(stopped=True, state="terminated"),
        ), mock.patch(
            "autofactory.runtime.reap_and_verify", return_value=clean_reap
        ):
            self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_active_leases(), [])

    def test_clean_restart_reconcile_releases_and_requeues_once(self) -> None:
        item = self._running(Stage.PERFORMANCE_ASSESSMENT)
        lease = self._interrupted_launch_lease(item)
        clean_claims = ClaimReconciliationResult(
            claims=(), reconciled_owners=(), blocking_claims=(), skipped_unknown_owners=()
        )
        clean_reap = ReapResult(
            found=(),
            stopped_tasks=("task-live",),
            removed=(),
            survivors=(),
            unprobeable_nodes=(),
        )
        with mock.patch(
            "autofactory.runtime.reconcile_dead_claims", return_value=clean_claims
        ), mock.patch(
            "autofactory.runtime.stop_detached_launcher",
            return_value=LauncherStopResult(stopped=True, state="terminated"),
        ), mock.patch(
            "autofactory.runtime.reap_and_verify", return_value=clean_reap
        ) as reap:
            self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
            # A second boot finds the item queued (not interrupted) and does nothing.
            self.assertEqual(self.rt.recover_interrupted_items(), [])
        self.assertEqual(reap.call_count, 1)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        released = self.db.get_lease(lease.id)
        self.assertIsNotNone(released)
        assert released is not None
        self.assertTrue(released.released_at)
        requeues = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "item.requeued"
        ]
        self.assertEqual(len(requeues), 1)

    def test_support_restart_waits_for_verified_boot_reconcile(self) -> None:
        item = self._running_support(Stage.VERIFYING)
        lease = self._interrupted_launch_lease(item)
        blocking = ClaimReconciliationResult(
            claims=(),
            reconciled_owners=(),
            blocking_claims=(
                SimpleNamespace(owner="run-1", resource="host:198.51.100.31", state="live"),
            ),
            skipped_unknown_owners=(),
        )
        with mock.patch(
            "autofactory.runtime.reconcile_dead_claims", return_value=blocking
        ), mock.patch("autofactory.runtime.reap_and_verify") as reap:
            self.assertEqual(self.rt.recover_interrupted_items(), [])
            reap.assert_not_called()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)
        self.assertTrue(self.db.list_active_leases())
        self.assertFalse(
            [
                e
                for e in self.db.list_events(entity_type="item", entity_id=item.id)
                if e.event_type == "support.reclaimed"
            ]
        )

        clean_claims = ClaimReconciliationResult(
            claims=(), reconciled_owners=(), blocking_claims=(), skipped_unknown_owners=()
        )
        clean_reap = ReapResult(
            found=(),
            stopped_tasks=("task-live",),
            removed=(),
            survivors=(),
            unprobeable_nodes=(),
        )
        with mock.patch(
            "autofactory.runtime.reconcile_dead_claims", return_value=clean_claims
        ), mock.patch(
            "autofactory.runtime.stop_detached_launcher",
            return_value=LauncherStopResult(stopped=True, state="terminated"),
        ), mock.patch(
            "autofactory.runtime.reap_and_verify", return_value=clean_reap
        ):
            self.assertEqual(self.rt.recover_interrupted_items(), [item.id])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        released = self.db.get_lease(lease.id)
        self.assertIsNotNone(released)
        assert released is not None
        self.assertTrue(released.released_at)
        reclaimed = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "support.reclaimed"
        ]
        self.assertEqual(len(reclaimed), 1)

    def test_inclusion_applies_only_an_approved_ship_or_retire_gate(self) -> None:
        self.rt.scheduler.resume(actor="operator", reason="test")
        # The operator's decision path: the ship class is off, so a real gate
        # exists to approve (an enabled class resolves at creation instead).
        self.rt.scheduler.update_autonomy_class(
            "ship_or_retire", False, actor="tester"
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="t", stage=Stage.INCLUSION_ASSESSMENT, status=ItemStatus.QUEUED
        )
        with mock.patch("autofactory.runtime.run_inclusion_assessment") as assess, mock.patch(
            "autofactory.runtime.apply_inclusion_decision"
        ) as apply:
            self.rt.handle_inclusion(item)
            assess.assert_called_once()
            apply.assert_not_called()

            gate = self.db.open_gate(
                item.id, GateType.SHIP_OR_RETIRE, summary="ship it", details={"recommendation": "ship"}
            )
            self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")
            self.rt.handle_inclusion(self.db.get_item(item.id))
            apply.assert_called_once()
            self.assertEqual(apply.call_args.kwargs["decision"], "ship")
            self.assertEqual(assess.call_count, 1)

            # An operator-chosen retirement overrides the agent recommendation.
            retire_gate = self.db.open_gate(
                item.id, GateType.SHIP_OR_RETIRE, summary="retire it", details={"recommendation": "ship"}
            )
            self.db.resolve_gate(
                retire_gate.id,
                GateStatus.APPROVED,
                actor="operator",
                details={"recommendation": "retire"},
            )
            apply.reset_mock()
            self.rt.handle_inclusion(self.db.get_item(item.id))
            self.assertEqual(apply.call_args.kwargs["decision"], "retire")

    def test_second_inclusion_pass_does_not_requeue_perf_for_a_consumed_retest(self) -> None:
        self.rt.scheduler.resume(actor="operator", reason="test")
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="retest loop",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            summary="retest it",
            details={"recommendation": "retest"},
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")
        item = self.db.transition_item(
            item.id,
            to_status=ItemStatus.RUNNING,
            expected_version=self.db.get_item(item.id).version,
        )
        # First pass: the single allowed retest queues one perf run.
        self.rt.handle_inclusion(item)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.PERFORMANCE_ASSESSMENT)

        # A perf stage run started after the approval consumes the retest decision.
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        item = self.db.get_item(item.id)
        item = self.db.transition_item(
            item.id,
            to_stage=Stage.INCLUSION_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_version=item.version
        )
        with mock.patch("autofactory.runtime.run_inclusion_assessment") as assess:
            self.rt.handle_inclusion(item)
            assess.assert_called_once()
            self.assertEqual(assess.call_args.kwargs["retest_allowance"], 1)
        self.assertNotEqual(self.db.get_item(item.id).stage, Stage.PERFORMANCE_ASSESSMENT)

    def test_dispatch_is_capped_by_the_resolved_global(self) -> None:
        for i in range(3):
            self.db.create_item(kind=ItemKind.MODEL, title=f"i{i}", stage=Stage.FIT_ASSESSMENT, status=ItemStatus.QUEUED)
        for i in range(2):
            running = self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"busy{i}",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            self.db.transition_item(
                running.id,
                to_status=ItemStatus.RUNNING,
                expected_version=running.version,
            )
        self.rt.scheduler.resume(actor="operator", reason="test")
        report = self.rt.scheduler.tick()
        self.assertEqual(report.dispatched, ())

    def test_fenced_nodes_are_not_free_but_are_not_errors(self) -> None:
        self.assertEqual(count_free_nodes(self.db), 6)
        LeaseManager(self.db, self.cfg.fleet).fence(
            ["node-30", "node-35"], workload="autoresearch", reason="other project", actor="op"
        )
        self.assertEqual(count_free_nodes(self.db), 4)
        health = {n.node_id: n.health for n in self.db.list_nodes()}
        self.assertNotIn("error", set(health.values()))

    def test_discovery_guarded_streams_progress_then_finishes(self) -> None:
        seen: dict = {}

        def fake_sweep(_db, _omp, **kwargs):
            seen.update(kwargs)
            kwargs["on_progress"]("phase one")
            kwargs["on_progress"]("x" * 3000)
            return DiscoverySweepResult(ok=True, cost_usd=0.25, transcript_path="/tmp/disc.jsonl")

        with mock.patch("autofactory.runtime.run_discovery_sweep", side_effect=fake_sweep):
            self.rt._discovery_guarded("disc-1", "vision")

        self.assertEqual(seen["run_id"], "disc-1")
        self.assertEqual(seen["focus_hint"], "vision")
        self.assertEqual(
            seen["sources_path"],
            Path(self.cfg.app.paths.state_dir) / "discovery-sources.json",
        )
        events = self.db.list_events(entity_type="discovery", entity_id="disc-1")
        self.assertEqual(
            [e.event_type for e in events],
            ["discovery.started", "discovery.progress", "discovery.progress", "discovery.finished"],
        )
        self.assertEqual(events[0].payload["focus_hint"], "vision")
        self.assertEqual(events[1].payload["line"], "phase one")
        self.assertEqual(len(events[2].payload["line"]), 2000)
        finished = events[-1].payload
        self.assertEqual(finished["ok"], True)
        self.assertEqual(finished["cost_usd"], 0.25)
        self.assertEqual(finished["transcript_path"], "/tmp/disc.jsonl")
        self.assertEqual(finished["discovered"], [])
        self.assertEqual(finished["skipped_duplicates"], [])

    def test_discovery_guarded_reports_failure_event(self) -> None:
        with mock.patch("autofactory.runtime.run_discovery_sweep", side_effect=RuntimeError("sweep exploded")):
            self.rt._discovery_guarded("disc-2", "")
        events = self.db.list_events(entity_type="discovery", entity_id="disc-2")
        self.assertEqual([e.event_type for e in events], ["discovery.started", "discovery.failed"])
        self.assertIn("RuntimeError: sweep exploded", events[-1].payload["error"])

    def test_request_discovery_queues_event_and_submits_run(self) -> None:
        with mock.patch.object(self.rt, "_pool") as pool:
            out = self.rt.request_discovery("nvfp4")
        self.assertTrue(out["queued"])
        self.assertTrue(out["run_id"].startswith("disc-"))
        self.assertEqual(out["focus_hint"], "nvfp4")
        pool.submit.assert_called_once_with(
            self.rt._discovery_guarded, out["run_id"], "nvfp4", "sweep", []
        )
        events = self.db.list_events(entity_type="discovery", entity_id=out["run_id"])
        self.assertEqual([e.event_type for e in events], ["discovery.queued"])
        self.assertEqual(events[0].id, out["event_id"])
        self.assertEqual(events[0].payload["focus_hint"], "nvfp4")

    def _discovery_card(self):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="review me",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={
                "source": "discovery",
                "rationale": "why it was proposed",
                "source_urls": ["https://example.test/model"],
            },
        )

    def test_review_request_claims_the_card_and_submits_one_worker(self) -> None:
        card = self._discovery_card()
        with mock.patch.object(self.rt, "_pool") as pool:
            out = self.rt.request_discovery_review(card.id, "does it fit?", actor="alice")
        self.assertTrue(out["ok"])
        self.assertTrue(out["review_ready"])
        self.assertEqual(out["item_id"], card.id)
        pool.submit.assert_called_once()
        submitted = pool.submit.call_args.args
        self.assertEqual(submitted[0].__name__, "_discovery_review_guarded")
        self.assertEqual(submitted[1].id, card.id)
        self.assertEqual(submitted[2:], ("does it fit?", "alice"))
        updated = self.db.get_item(card.id)
        request = updated.spec["review_request"]
        self.assertEqual(request["state"], "running")
        self.assertEqual(request["requested_by"], "alice")
        events = self.db.list_recent_events(
            entity_type="item", event_type="discovery.review_requested", limit=5
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["requested_by"], "alice")
        self.assertEqual(events[0].payload["context"], "does it fit?")

    def test_second_request_while_a_review_runs_is_refused_by_the_claim(self) -> None:
        card = self._discovery_card()
        with mock.patch.object(self.rt, "_pool"):
            self.rt.request_discovery_review(card.id, actor="alice")
            with self.assertRaises(ValueError) as ctx:
                self.rt.request_discovery_review(card.id, actor="bob")
        message = str(ctx.exception)
        self.assertIn("alice", message)
        self.assertIn("still running", message)
        self.assertEqual(
            self.db.get_item(card.id).spec["review_request"]["requested_by"], "alice"
        )

    def test_a_claim_past_the_time_cap_plus_five_minutes_does_not_wedge_the_card(self) -> None:
        card = self._discovery_card()
        spec = dict(card.spec)
        spec["review_request"] = {
            "state": "running",
            "requested_by": "bob",
            "requested_at": "2020-01-01T00:00:00Z",
            "verdict": None,
            "reason": "",
            "error": "",
            "count": 2,
        }
        self.db.update_item(card.id, spec=spec, actor="test")
        card = self.db.get_item(card.id)
        with mock.patch.object(self.rt, "_pool") as pool:
            out = self.rt.request_discovery_review(card.id, actor="alice")
        self.assertTrue(out["ok"])
        pool.submit.assert_called_once()
        request = self.db.get_item(card.id).spec["review_request"]
        self.assertEqual(request["requested_by"], "alice")
        self.assertEqual(request["count"], 2)

    def test_a_scheduler_tick_never_reviews_a_queued_discovery_card(self) -> None:
        card = self._discovery_card()
        self.rt.scheduler.resume(actor="operator", reason="test")
        with mock.patch.object(self.rt.omp, "run_stage") as run:
            self.rt.scheduler.tick()
        run.assert_not_called()
        self.assertEqual(self.db.list_stage_runs(item_id=card.id), [])
        self.assertNotIn("review_request", self.db.get_item(card.id).spec)

    def test_orphan_sweep_skips_a_discovery_review_but_closes_a_stale_fit_run(self) -> None:
        card = self._discovery_card()
        review_run = self.db.create_stage_run(
            item_id=card.id, stage=card.stage, attempt=1, runner_kind=RunnerKind.OMP
        )
        fit_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="stale fit",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        fit_run = self.db.create_stage_run(
            item_id=fit_item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        closed = self.rt.finish_orphan_stage_runs(min_age_s=0.0)
        self.assertIn(fit_run.id, closed)
        self.assertNotIn(review_run.id, closed)
        self.assertEqual(self.db.get_stage_run(review_run.id).finished_at, "")
        self.assertTrue(self.db.get_stage_run(fit_run.id).finished_at)

    def test_a_failed_budget_push_down_is_retried_on_the_next_tick(self) -> None:
        from autofactory import budgets as budgets_mod
        import autofactory.runtime as runtime_mod

        calls: list[int] = []
        real = budgets_mod.apply_levels

        def flaky(db, store, **kwargs):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("database is locked")
            return real(db, store, **kwargs)

        with mock.patch.object(
            runtime_mod.budgets_mod, "apply_levels", side_effect=flaky
        ):
            self.rt.budget_store.update({"total_usd": 5.0})
            revision = self.rt.budget_store.revision()
            # The write stands; its cascade failed and the revision is unapplied.
            self.assertEqual(self.rt.budget_store.document()["total_usd"], 5.0)
            self.assertNotEqual(self.rt._last_budget_revision, revision)
            self.rt._budget_maintenance()  # second failure: recorded, still unapplied
            self.assertNotEqual(self.rt._last_budget_revision, revision)
            self.rt._budget_maintenance()  # third attempt applies
            self.assertEqual(self.rt._last_budget_revision, revision)
        self.assertEqual(len(calls), 3)
        failures = [
            event
            for event in self.db.list_events(
                entity_type="budget", entity_id="document", limit=50
            )
            if event.event_type == "budget.pushdown_failed"
        ]
        self.assertEqual(len(failures), 2)
        self.assertEqual(failures[-1].payload["revision"], revision)

    def test_omp_runner_applies_model_roles_and_resolves_ceilings_live(self) -> None:
        runner = build_omp_runner(self.cfg)
        self.assertIsInstance(runner, OmpRunner)
        # Ceilings are not baked in at start: they resolve from the store per turn.
        self.assertEqual(runner._specs["fit"].max_cost_usd, DEFAULT_STAGE_SPECS["fit"].max_cost_usd)
        # The runtime's store carries the config pair as the seeded step row.
        self.assertEqual(runner.ceiling_for("fit")[0], DEFAULT_STAGE_SPECS["fit"].max_cost_usd)
        runner.budget_store = self.rt.budget_store
        self.assertEqual(runner.ceiling_for("fit"), (0.25, 42))
        # `omp --model @role` is accepted by the installed binary; keep it.
        self.assertEqual(runner._model, "@task")
        self.assertEqual(runner._specs["fit"].model, "@task")
        other = build_omp_runner(_cfg(self.tmp, model="opus"))
        self.assertEqual(other._model, "opus")
        self.assertEqual(other._specs["fit"].model, "opus")


class BackgroundLoopLoggingTests(unittest.TestCase):
    def test_scheduler_and_probe_loop_failures_are_logged(self) -> None:
        def boom_tick() -> None:
            raise RuntimeError("tick boom")

        def boom_probe() -> None:
            raise RuntimeError("probe boom")

        def maintenance() -> None:
            raise RuntimeError("maintenance boom")

        loops = BackgroundLoops(
            scheduler_tick=boom_tick,
            maintenance_fn=maintenance,
            prober=boom_probe,
            scheduler_interval_s=0.05,
            probe_interval_s=0.05,
        )
        try:
            with self.assertLogs("autofactory.runtime", "ERROR") as caught:
                loops.start()
                time.sleep(0.4)
                loops.stop()
        finally:
            loops.stop()
        output = "\n".join(caught.output)
        self.assertIn("scheduler tick failed", output)
        self.assertIn("scheduler maintenance failed", output)
        self.assertIn("fleet probe failed", output)


if __name__ == "__main__":
    unittest.main()


class StagePolicyMigrationTests(unittest.TestCase):
    """A legacy [scheduler.intake] table is split into the store once, then stripped."""

    def test_the_runtime_splits_the_legacy_table_and_marks_it_done(self) -> None:
        from dataclasses import replace

        from autofactory.intake import IntakePolicy
        from autofactory.stagepolicy import STAGE_POLICY_FILE_NAME

        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        tmp = Path(td.name)
        config_path = tmp / "config.toml"
        config_path.write_text(
            "[paths]\nrepo_dir = \"x\"\n\n[scheduler.intake]\nenabled = true\n"
            "per_tick = 3\nper_day = 9\nmax_in_flight = 4\nmin_age_s = 60\n"
            'kinds = ["model", "repin"]\n\n[scheduler.repin]\nper_day = 5\n',
            encoding="utf-8",
        )
        db = FactoryDB(":memory:")
        db.initialize()
        self.addCleanup(db.close)
        cfg = _cfg(tmp)
        cfg.app.scheduler = replace(
            cfg.app.scheduler,
            legacy_intake=IntakePolicy(
                enabled=True,
                per_tick=3,
                per_day=9,
                max_in_flight=4,
                kinds=("model", "repin"),
                min_age_s=60.0,
            ),
        )
        cfg.app.paths.state_dir.mkdir(parents=True, exist_ok=True)
        rt = FactoryRuntime(
            cfg=cfg,
            db=db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        try:
            policy = rt.stage_policies.policies()
            self.assertTrue(policy.intake_new.enabled)
            self.assertEqual(policy.intake_new.kinds, ("model",))
            self.assertEqual(policy.intake_new.per_tick, 3)
            self.assertTrue(policy.intake_repin.enabled)
            self.assertEqual(policy.intake_repin.limits.per_day, 9)
            self.assertTrue((tmp / "state" / STAGE_POLICY_FILE_NAME).is_file())
            self.assertTrue((tmp / "state" / "stage-policies.migrated.json").is_file())
            text = config_path.read_text(encoding="utf-8")
            self.assertNotIn("scheduler.intake", text)
            self.assertIn("[scheduler.repin]", text)
            self.assertTrue((tmp / "config.toml.bak-stage-policies").is_file())
            events = db.list_recent_events(event_type="stage_policies.migrated", limit=5)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].actor, "startup:migration")
        finally:
            rt.shutdown()
        # A second start sees the marker and leaves the store and the audit alone.
        rt = FactoryRuntime(
            cfg=cfg,
            db=db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        try:
            self.assertTrue(rt.stage_policies.policies().intake_new.enabled)
            self.assertEqual(
                len(db.list_recent_events(event_type="stage_policies.migrated", limit=5)), 1
            )
        finally:
            rt.shutdown()
