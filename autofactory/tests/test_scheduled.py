"""Scheduled tasks: atomic claims, one worker, timeout/backoff, and the deploy check.

Every guard here has a mutation control in the plan: removing the claim's live
check, the recovery reset, the timeout watcher, the backoff rule, or either
clear-evidence disjunct makes one of these assertions fail.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest import mock

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB, process_signature
from autofactory.deploy import (
    DEPLOY_IN_PROGRESS_FILE_NAME,
    DEPLOY_PENDING_FILE_NAME,
    DEPLOY_REMOTE_FILE_NAME,
    write_deploy_pending,
)
from autofactory.deploycheck import run_deploy_check
from autofactory.identity import OriginUnreachable
from autofactory.runtime import BackgroundLoops
from autofactory.scheduled import (
    HandlerResult,
    ScheduledContext,
    ScheduledTaskRunner,
    backoff_s,
    handler_registry,
    next_due,
    run_discovery,
)
from autofactory.schedules import TaskSchedule
from autofactory.scheduler import SchedulerTickReport
from zoneinfo import ZoneInfo

DEPLOYED = "a" * 40
ORIGIN = "b" * 40
CLEAN = {"state": "clean", "head": "abc1234", "dirty": False, "count": 0}
DIRTY = {"state": "dirty", "head": "abc1234", "dirty": True, "count": 2}
UNKNOWN = {"state": "unknown", "head": "", "dirty": False, "count": 0, "error": "git timed out"}


def wait_for(predicate, timeout: float = 6.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class _Clock:
    def __init__(self, value: float = 1000.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class ScheduledStopTests(unittest.TestCase):
    """Shutdown joins the handler it owns; a handler writing after stop() is a leak."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(str(self.root / "factory.db"))
        self.db.initialize()
        self.db.ensure_scheduled_task("gc-sweep", "GC sweep", interval_s=60, timeout_s=30)
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=self.root,
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head="",
            origin_tip=lambda: "",
            worktree=lambda: {},
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_stop_waits_for_an_in_flight_handler(self) -> None:
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def handler(_ctx: ScheduledContext) -> HandlerResult:
            started.set()
            release.wait(10.0)
            finished.set()
            return HandlerResult("ok", "swept")

        runner = ScheduledTaskRunner(
            self.db, self.ctx, registry=lambda: {"gc-sweep": handler}
        )
        self.assertEqual(runner.pass_due(), ["gc-sweep"])
        self.assertTrue(started.wait(5.0), "the handler never started")
        timer = threading.Timer(0.5, release.set)
        timer.start()
        try:
            runner.stop()
            self.assertTrue(
                finished.is_set(), "stop() returned while the handler was still running"
            )
        finally:
            timer.cancel()
            release.set()


class ScheduledStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.db.ensure_scheduled_task(
            "deploy-check", "Deployed code matches origin/main", interval_s=3600, timeout_s=120
        )

    def tearDown(self) -> None:
        self.db.close()

    def _claim(self, now: float = 1000.0) -> bool:
        return self.db.claim_scheduled_task("deploy-check", "scheduler", now=now)

    def _force_claim(self, holder: str, proc: str) -> None:
        self.db._conn().execute(
            "UPDATE scheduled_tasks SET claim_holder = ?, claim_proc = ?, "
            "claim_started_at = 'x' WHERE name = 'deploy-check'",
            (holder, proc),
        )
        self.db._conn().commit()

    def test_a_second_claim_cannot_take_a_live_claim(self) -> None:
        self.assertTrue(self._claim())
        self.assertFalse(self._claim(), "two passes must not both claim one due row")
        self.assertEqual(self.db.get_scheduled_task("deploy-check").claim_holder, "scheduler")

    def test_a_live_process_signature_is_never_displaced(self) -> None:
        self._force_claim("other", process_signature())
        self.assertFalse(
            self._claim(now=10_000.0),
            "a live recorded process owns the row, due or not",
        )

    def test_a_dead_claim_is_recovered_and_due_now(self) -> None:
        self._force_claim("dead", "999999:deadboot:1")
        recovered = self.db.recover_scheduled_claims(now=1234.5)
        self.assertEqual(recovered, ["deploy-check"])
        task = self.db.get_scheduled_task("deploy-check")
        self.assertEqual(task.claim_holder, "")
        self.assertEqual(task.next_run_at, 1234.5)
        events = self.db.list_recent_events(
            entity_type="scheduled_task", event_type="scheduled_task.claim_recovered"
        )
        self.assertEqual(len(events), 1)

    def test_claim_refuses_a_disabled_row_and_a_not_due_row(self) -> None:
        self.db.set_scheduled_task_enabled("deploy-check", enabled=False)
        self.assertFalse(self._claim())
        self.db.set_scheduled_task_enabled("deploy-check", enabled=True)
        self.assertFalse(self._claim(now=-1.0))

    def test_finish_releases_the_claim_and_records_the_outcome(self) -> None:
        self.assertTrue(self._claim())
        task = self.db.finish_scheduled_task(
            "deploy-check",
            outcome="failed",
            detail="boom",
            duration_s=1.5,
            next_run_at=1120.0,
            failures=1,
        )
        self.assertEqual(task.claim_holder, "")
        self.assertEqual(task.last_outcome, "failed")
        self.assertEqual(task.failures, 1)
        self.assertEqual(task.next_run_at, 1120.0)
        finished = self.db.list_recent_events(
            entity_type="scheduled_task", event_type="scheduled_task.finished"
        )
        self.assertEqual(finished[-1].payload["outcome"], "failed")

    def test_events_are_protected_from_evidence_pruning(self) -> None:
        self.db.append_event("scheduled_task", "deploy-check", "scheduled_task.started")
        self.db.append_event("deploy", "fence", "deploy.fence_raised")
        cutoff = self.db.latest_event_id()
        report = self.db.prune_events(
            progress_before_id=cutoff + 1, evidence_before_id=cutoff + 1, include_evidence=True
        )
        self.assertEqual(report["evidence_deleted"], 0)


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        # A file database, not :memory:: the runner's worker thread opens its own
        # connection, and a :memory: database exists only inside one connection.
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.clock = _Clock()
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=Path(tempfile.gettempdir()),
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head=DEPLOYED,
            origin_tip=lambda: ORIGIN,
            worktree=lambda: dict(CLEAN),
            clock=self.clock,
            started_at=0.0,
        )
        self.runners: list[ScheduledTaskRunner] = []

    def tearDown(self) -> None:
        for runner in self.runners:
            runner.stop()
        self.db.close()

    def _runner(self, registry=None) -> ScheduledTaskRunner:
        runner = ScheduledTaskRunner(
            self.db,
            self.ctx,
            registry=registry or (lambda: {"deploy-check": lambda _ctx: HandlerResult("ok")}),
        )
        self.runners.append(runner)
        return runner

    def test_seeding_writes_only_registered_names_once(self) -> None:
        runner = self._runner()
        self.assertEqual(runner.ensure_seeded(), ["deploy-check"])
        task = self.db.get_scheduled_task("deploy-check")
        self.assertEqual((task.interval_s, task.timeout_s, task.enabled), (600, 120, True))
        self.assertEqual(task.next_run_at, 0.0)
        self.assertEqual(runner.ensure_seeded(), [])
        self.db.finish_scheduled_task(
            "deploy-check", outcome="ok", next_run_at=5.0, failures=0, duration_s=0.1
        )
        self.assertEqual(self.db.get_scheduled_task("deploy-check").next_run_at, 5.0)

    def test_the_old_hourly_deploy_check_seed_migrates_to_ten_minutes(self) -> None:
        self.db.ensure_scheduled_task(
            "deploy-check", "Deployed code matches origin/main", interval_s=3600, timeout_s=120
        )
        self._runner().ensure_seeded()
        self.assertEqual(self.db.get_scheduled_task("deploy-check").interval_s, 600)
        events = self.db.list_recent_events(
            entity_type="scheduled_task", event_type="scheduled_task.interval"
        )
        self.assertEqual(events[-1].payload["interval_s"], 600)

    def test_an_operator_deploy_check_interval_is_left_alone(self) -> None:
        self.db.ensure_scheduled_task(
            "deploy-check", "Deployed code matches origin/main", interval_s=1800, timeout_s=120
        )
        self._runner().ensure_seeded()
        self.assertEqual(self.db.get_scheduled_task("deploy-check").interval_s, 1800)
        self.assertEqual(
            self.db.list_recent_events(
                entity_type="scheduled_task", event_type="scheduled_task.interval"
            ),
            [],
        )

    def test_a_handler_sees_its_own_deadline(self) -> None:
        seen: list[float] = []

        def _handler(ctx: ScheduledContext) -> HandlerResult:
            seen.append(ctx.deadline_at)
            return HandlerResult("ok")

        self.db.ensure_scheduled_task("deploy-check", "deadline", interval_s=3600, timeout_s=60)
        runner = self._runner(lambda: {"deploy-check": _handler})
        self.assertEqual(runner.pass_due(), ["deploy-check"])
        self.assertTrue(wait_for(lambda: bool(seen)))
        self.assertEqual(seen[0], self.clock() + 60)

    def test_a_stuck_handler_does_not_delay_the_deploy_check(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def _block(_ctx: ScheduledContext) -> HandlerResult:
            entered.set()
            release.wait(10)
            return HandlerResult("ok")

        # ``blocker-watch`` sorts before ``deploy-check``, so the shared worker
        # is held first and the check can only finish on its own executor.
        self.db.ensure_scheduled_task("blocker-watch", "blocked", interval_s=3600, timeout_s=60)
        self.db.ensure_scheduled_task("deploy-check", "check", interval_s=3600, timeout_s=60)
        runner = self._runner(
            lambda: {"blocker-watch": _block, "deploy-check": lambda _ctx: HandlerResult("ok")}
        )
        self.assertEqual(runner.pass_due(), ["blocker-watch", "deploy-check"])
        self.assertTrue(entered.wait(2))
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("deploy-check").last_outcome == "ok",
                timeout=2.0,
            ),
            "the deploy check queued behind a stuck handler",
        )
        self.assertEqual(self.db.get_scheduled_task("blocker-watch").last_outcome, "")
        release.set()

    def test_a_blocked_handler_does_not_hold_the_pass(self) -> None:
        release = threading.Event()
        entered = threading.Event()

        def _block(_ctx):
            entered.set()
            release.wait(10)
            return HandlerResult("ok")

        self.db.ensure_scheduled_task(
            "deploy-check", "blocked", interval_s=3600, timeout_s=60
        )
        runner = self._runner(lambda: {"deploy-check": _block})
        self.assertEqual(runner.pass_due(), ["deploy-check"])
        self.assertTrue(entered.wait(2))
        self.assertEqual(runner.pass_due(), [], "a live claim is not claimed again")
        release.set()
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("deploy-check").last_outcome == "ok"
            )
        )

    def test_timeout_frees_the_worker_for_the_next_task(self) -> None:
        def _block(_ctx):
            time.sleep(10)
            return HandlerResult("ok")

        self.db.ensure_scheduled_task("slow", "slow", interval_s=3600, timeout_s=1)
        self.db.ensure_scheduled_task("fast", "fast", interval_s=3600, timeout_s=60)
        registry = {"slow": _block, "fast": lambda _ctx: HandlerResult("ok")}
        runner = self._runner(lambda: registry)
        self.assertEqual(sorted(runner.pass_due()), ["fast", "slow"])
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("slow").last_outcome == "timed_out",
                timeout=4.0,
            )
        )
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("fast").last_outcome == "ok",
                timeout=4.0,
            ),
            "the timed-out run must free the single worker",
        )

    def test_a_long_watch_pass_does_not_block_shared_scheduled_tasks(self) -> None:
        release = threading.Event()
        entered = threading.Event()
        self.addCleanup(release.set)

        def _watch(_ctx):
            entered.set()
            release.wait(5.0)
            return HandlerResult("ok", "watch")

        self.db.ensure_scheduled_task("watch", "watch", interval_s=300, timeout_s=60)
        registry = {
            "watch": _watch,
            "self-deploy": lambda _ctx: HandlerResult("ok", "deployed"),
            "spend-rollups": lambda _ctx: HandlerResult("ok", "rolled"),
        }
        runner = self._runner(lambda: registry)
        self.assertEqual(runner.pass_due(), ["watch"])
        self.assertTrue(entered.wait(2.0), "the watch pass never started")
        self.db.ensure_scheduled_task(
            "self-deploy", "self-deploy", interval_s=300, timeout_s=60
        )
        self.db.ensure_scheduled_task(
            "spend-rollups", "spend-rollups", interval_s=300, timeout_s=60
        )
        self.assertEqual(
            sorted(runner.pass_due()), ["self-deploy", "spend-rollups"]
        )
        for name in ("self-deploy", "spend-rollups"):
            self.assertTrue(
                wait_for(
                    lambda: self.db.get_scheduled_task(name).last_outcome == "ok",
                    timeout=2.0,
                ),
                f"a watch pass must not delay {name}",
            )

    def test_a_long_watch_pass_does_not_block_the_fence_guard_tasks(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)

        def _watch(_ctx):
            release.wait(5.0)
            return HandlerResult("ok", "watch")

        self.db.ensure_scheduled_task("watch", "watch", interval_s=300, timeout_s=60)
        self.db.ensure_scheduled_task(
            "fence-keepalive", "fence-keepalive", interval_s=60, timeout_s=60
        )
        self.db.ensure_scheduled_task(
            "gap-sweep", "gap-sweep", interval_s=60, timeout_s=60
        )
        registry = {
            "watch": _watch,
            "fence-keepalive": lambda _ctx: HandlerResult("ok", "healthy"),
            "gap-sweep": lambda _ctx: HandlerResult("ok", "swept"),
        }
        runner = self._runner(lambda: registry)
        started = runner.pass_due()
        self.assertIn("watch", started)
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("fence-keepalive").last_outcome
                == "ok",
                timeout=2.0,
            ),
            "a watch pass must not blind the fence keepalive",
        )
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("gap-sweep").last_outcome == "ok",
                timeout=2.0,
            ),
            "a watch pass must not delay the gap sweep",
        )

    def test_backoff_is_60_120_240_capped_at_the_interval(self) -> None:
        self.assertEqual(backoff_s(1, 3600), 60.0)
        self.assertEqual(backoff_s(2, 3600), 120.0)
        self.assertEqual(backoff_s(3, 3600), 240.0)
        self.assertEqual(backoff_s(8, 3600), 3600.0)
        self.assertEqual(backoff_s(1, 60), 60.0)

    def test_a_failing_run_uses_the_backoff_not_the_interval(self) -> None:
        self.db.ensure_scheduled_task(
            "deploy-check", "failing", interval_s=3600, timeout_s=60
        )
        runner = self._runner(
            lambda: {"deploy-check": lambda _ctx: (_ for _ in ()).throw(RuntimeError("boom"))}
        )
        runner.pass_due()
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("deploy-check").last_outcome == "failed"
            )
        )
        task = self.db.get_scheduled_task("deploy-check")
        self.assertEqual(task.failures, 1)
        self.assertEqual(task.next_run_at, 1060.0, "one failure retries in 60 s")

    def test_an_unknown_handler_is_reported_not_raised(self) -> None:
        self.db.ensure_scheduled_task("mystery", "mystery", interval_s=3600, timeout_s=60)
        runner = self._runner(lambda: {})
        self.assertEqual(runner.pass_due(), ["mystery"])
        self.assertTrue(
            wait_for(
                lambda: self.db.get_scheduled_task("mystery").last_outcome == "failed"
            )
        )
        self.assertIn(
            "no handler registered",
            self.db.get_scheduled_task("mystery").last_detail,
        )

    def test_scheduled_work_runs_while_the_scheduler_reports_paused(self) -> None:
        ran = threading.Event()
        loops = BackgroundLoops(
            scheduler_tick=lambda: SchedulerTickReport(paused=True),
            maintenance_fn=None,
            prober=None,
            db=self.db,
            scheduler_interval_s=0.01,
            scheduled_fn=lambda: ran.set(),
        )
        loops.start()
        try:
            self.assertTrue(ran.wait(3.0), "the pass must not be gated on scheduler.paused")
        finally:
            loops.stop()


class BudgetWatchTimeoutTests(unittest.TestCase):
    """The watch row's timeout is the budget document's, re-applied every start."""

    class _Store:
        def __init__(self, task_timeout_s: int) -> None:
            self.task_timeout_s = task_timeout_s

        def resolve_watch(self):
            return {
                "timeout_s": {"value": 900, "source": "watch"},
                "task_timeout_s": {"value": self.task_timeout_s, "source": "watch"},
            }

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.clock = _Clock(1_000_000.0)
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=Path(self._td.name),
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head=DEPLOYED,
            origin_tip=lambda: ORIGIN,
            worktree=lambda: dict(CLEAN),
            clock=self.clock,
            started_at=0.0,
            budget_store=self._Store(1260),
        )
        self.runners: list[ScheduledTaskRunner] = []

    def tearDown(self) -> None:
        for runner in self.runners:
            runner.stop()

    def _runner(self) -> ScheduledTaskRunner:
        runner = ScheduledTaskRunner(
            self.db,
            self.ctx,
            registry=lambda: {
                "watch": lambda _ctx: HandlerResult("ok"),
                "deploy-check": lambda _ctx: HandlerResult("ok"),
            },
        )
        self.runners.append(runner)
        return runner

    def test_the_store_value_seeds_the_watch_row(self) -> None:
        runner = self._runner()
        self.assertIn("watch", runner.ensure_seeded())
        self.assertEqual(self.db.get_scheduled_task("watch").timeout_s, 1260)
        self.assertEqual(self.db.get_scheduled_task("deploy-check").timeout_s, 120)

    def test_a_stale_row_is_restored_and_other_rows_are_left_alone(self) -> None:
        runner = self._runner()
        runner.ensure_seeded()
        self.db.apply_scheduled_schedule(
            "watch",
            enabled=True,
            interval_s=300,
            at_hour="",
            next_run_at=0.0,
            timeout_s=300,
        )
        self.db.apply_scheduled_schedule(
            "deploy-check",
            enabled=True,
            interval_s=600,
            at_hour="",
            next_run_at=0.0,
            timeout_s=90,
        )
        runner.ensure_seeded()
        self.assertEqual(self.db.get_scheduled_task("watch").timeout_s, 1260)
        self.assertEqual(self.db.get_scheduled_task("deploy-check").timeout_s, 90)


class DiscoveryTaskTests(unittest.TestCase):
    """The hourly Discovery task is the sole driver and its claim spans the sweep."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.clock = _Clock()
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=Path(self._td.name),
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head=DEPLOYED,
            origin_tip=lambda: ORIGIN,
            worktree=lambda: dict(CLEAN),
            discovery=None,
            clock=self.clock,
            started_at=0.0,
        )
        self.runners: list[ScheduledTaskRunner] = []

    def tearDown(self) -> None:
        for runner in self.runners:
            runner.stop()

    def _runner(self, discovery) -> ScheduledTaskRunner:
        self.db.ensure_scheduled_task(
            "discovery", "Hourly Discovery sweep", interval_s=3600, timeout_s=1800
        )
        runner = ScheduledTaskRunner(
            self.db, replace(self.ctx, discovery=discovery), registry=handler_registry
        )
        self.runners.append(runner)
        return runner

    def _task(self):
        return self.db.get_scheduled_task("discovery")

    def test_discovery_is_seeded_due_and_enabled(self) -> None:
        runner = ScheduledTaskRunner(self.db, self.ctx, registry=handler_registry)
        self.runners.append(runner)
        self.assertIn("discovery", runner.ensure_seeded())
        task = self._task()
        assert task is not None
        self.assertEqual((task.interval_s, task.timeout_s), (3600, 1800))
        self.assertTrue(task.enabled)
        self.assertEqual(task.next_run_at, 0.0, "due at startup and hourly after")
        self.assertEqual(task.last_outcome, "")

    def test_the_handler_runs_once_with_the_claim_held(self) -> None:
        seen: list[str] = []

        def _discovery():
            task = self.db.get_scheduled_task("discovery")
            seen.append(task.claim_holder)
            return {"ok": True, "discovered": ["a", "b"]}

        runner = self._runner(_discovery)
        self.assertEqual(runner.pass_due(), ["discovery"])
        self.assertTrue(
            wait_for(lambda: (self._task().last_outcome or "") != ""),
            "the handler must finish and record its outcome",
        )
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0], "the claim is held for the whole sweep")
        task = self._task()
        self.assertEqual(task.last_outcome, "ok")
        self.assertIn("discovered 2 candidate(s)", task.last_detail)
        self.assertEqual(task.next_run_at, 1000.0 + 3600, "hourly after a successful run")

    def test_a_second_pass_is_skipped_while_the_claim_is_held(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _discovery():
            calls.append(1)
            entered.set()
            release.wait(10)
            return {"ok": True, "discovered": []}

        runner = self._runner(_discovery)
        self.assertEqual(runner.pass_due(), ["discovery"])
        self.assertTrue(entered.wait(2))
        self.assertEqual(runner.pass_due(), [], "a live claim is not started twice")
        release.set()
        self.assertTrue(wait_for(lambda: (self._task().last_outcome or "") != ""))
        self.assertEqual(len(calls), 1)

    def test_a_failed_discovery_is_recorded_and_rescheduled(self) -> None:
        def _boom():
            raise RuntimeError("omp turn exploded")

        runner = self._runner(_boom)
        runner.pass_due()
        self.assertTrue(wait_for(lambda: (self._task().last_outcome or "") != ""))
        task = self._task()
        self.assertEqual(task.last_outcome, "failed")
        self.assertIn("omp turn exploded", task.last_detail)
        self.assertEqual(task.failures, 1)
        self.assertEqual(task.next_run_at, 1060.0, "retried on the capped cadence")

    def test_a_discovery_that_returns_an_error_is_recorded(self) -> None:
        def _refused():
            return {"ok": False, "error": "discovery refused by the model"}

        runner = self._runner(_refused)
        runner.pass_due()
        self.assertTrue(wait_for(lambda: (self._task().last_outcome or "") != ""))
        task = self._task()
        self.assertEqual(task.last_outcome, "failed")
        self.assertIn("discovery refused by the model", task.last_detail)
        self.assertGreater(task.next_run_at, self.clock.value)

    def test_a_skipped_discovery_is_recorded_not_silent(self) -> None:
        def _skip():
            return {"ok": False, "skipped": "budget_stop", "error": "budget stopped"}

        runner = self._runner(_skip)
        runner.pass_due()
        self.assertTrue(wait_for(lambda: (self._task().last_outcome or "") != ""))
        task = self._task()
        self.assertEqual(task.last_outcome, "failed")
        self.assertIn("budget_stop", task.last_detail)
        self.assertGreater(task.next_run_at, self.clock.value)


    def test_run_discovery_disables_retry_for_a_schema_error(self) -> None:
        def _schema():
            return {
                "ok": False,
                "error_class": "schema_error",
                "error": "schema_error: discovery candidates[0] missing non-empty 'model_repo'",
            }

        result = run_discovery(replace(self.ctx, discovery=_schema))
        self.assertEqual(result.outcome, "failed")
        self.assertFalse(result.retry)

        def _generic():
            return {"ok": False, "error": "omp turn exploded"}

        self.assertTrue(run_discovery(replace(self.ctx, discovery=_generic)).retry)

    def test_a_schema_failure_waits_the_interval_instead_of_the_backoff(self) -> None:
        def _schema():
            return {
                "ok": False,
                "error_class": "schema_error",
                "error": "schema_error: discovery candidates[0] missing non-empty 'model_repo'",
            }

        runner = self._runner(_schema)
        runner.pass_due()
        self.assertTrue(wait_for(lambda: (self._task().last_outcome or "") != ""))
        task = self._task()
        self.assertEqual(task.last_outcome, "failed")
        self.assertIn("candidates[0]", task.last_detail)
        self.assertEqual(task.failures, 1)
        self.assertEqual(task.next_run_at, 1000.0 + 3600)

    def test_a_transient_discovery_failure_keeps_the_bounded_backoff(self) -> None:
        def _generic():
            return {"ok": False, "error": "omp turn exploded"}

        runner = self._runner(_generic)
        runner.pass_due()
        self.assertTrue(wait_for(lambda: (self._task().last_outcome or "") != ""))
        task = self._task()
        self.assertEqual(task.last_outcome, "failed")
        self.assertEqual(task.failures, 1)
        self.assertEqual(task.next_run_at, 1060.0)


class DeployCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.addCleanup(self.db.close)
        self.state_dir = Path(self._td.name)
        self.marker = self.state_dir / DEPLOY_PENDING_FILE_NAME

    def _ctx(
        self,
        *,
        deployed: str = DEPLOYED,
        worktree: dict | None = None,
        started_at: float = 0.0,
    ) -> ScheduledContext:
        return ScheduledContext(
            db=self.db,
            state_dir=self.state_dir,
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head=deployed,
            origin_tip=lambda: ORIGIN,
            worktree=lambda: dict(worktree or CLEAN),
            clock=lambda: 1000.0,
            started_at=started_at,
        )

    def _events(self, event_type: str) -> list:
        return self.db.list_recent_events(entity_type="deploy", event_type=event_type)

    def test_docs_only_origin_advance_is_in_sync_and_clears_the_marker(self) -> None:
        write_deploy_pending(self.marker, DEPLOYED, ORIGIN, "2026-12-08T00:00:00Z")
        detail = "no deploy-relevant changes (1 non-deploy path(s); docs/recipes only)"
        with mock.patch(
            "autofactory.deploycheck.deploy_relevant_changes",
            return_value=(False, detail),
        ) as scope:
            result = run_deploy_check(replace(self._ctx(), repo_dir=self.state_dir))
        self.assertEqual(result.outcome, "in_sync")
        self.assertIn("no deploy-relevant changes", result.detail)
        self.assertIn(DEPLOYED[:12], result.detail)
        self.assertIn(ORIGIN[:12], result.detail)
        self.assertFalse(self.marker.exists())
        cache = json.loads(
            (self.state_dir / DEPLOY_REMOTE_FILE_NAME).read_text(encoding="utf-8")
        )
        self.assertEqual(cache["deployed_head"], DEPLOYED)
        self.assertEqual(cache["main_head"], ORIGIN)
        self.assertIs(cache["pending"], False)
        self.assertIn("no deploy-relevant changes", cache["reason"])
        cleared = self._events("deploy.fence_cleared")
        self.assertEqual(cleared[-1].payload["verdict"], "no_deploy_change")
        scope.assert_called_once()

    def test_behind_raises_the_marker_once(self) -> None:
        result = run_deploy_check(self._ctx())
        self.assertEqual(result.outcome, "behind")
        self.assertTrue(result.detail.startswith("at this run: behind: "))
        self.assertIn(DEPLOYED[:12], result.detail)
        self.assertIn(ORIGIN[:12], result.detail)
        payload = json.loads(self.marker.read_text(encoding="utf-8"))
        self.assertEqual(payload["deployed_head"], DEPLOYED)
        self.assertEqual(payload["main_head"], ORIGIN)
        self.assertEqual(len(self._events("deploy.fence_raised")), 1)
        first = self.marker.read_text(encoding="utf-8")
        again = run_deploy_check(self._ctx())
        self.assertEqual(again.outcome, "behind")
        self.assertEqual(self.marker.read_text(encoding="utf-8"), first, "a re-raise must not rewrite the file")
        self.assertEqual(len(self._events("deploy.fence_raised")), 1, "idempotent raise")

    def test_a_dirty_worktree_raises_the_marker(self) -> None:
        result = run_deploy_check(self._ctx(deployed=ORIGIN, worktree=DIRTY))
        self.assertEqual(result.outcome, "behind")
        self.assertIn("worktree_dirty", result.detail)
        self.assertTrue(self.marker.exists())

    def test_an_untracked_only_worktree_is_reported_not_worktree_dirty(self) -> None:
        untracked = {
            "state": "dirty", "head": "abc1234", "dirty": True, "count": 1,
            "tracked_dirty": False, "tracked_count": 0, "untracked_count": 1,
        }
        result = run_deploy_check(self._ctx(deployed=ORIGIN, worktree=untracked))
        self.assertEqual(result.outcome, "in_sync")
        self.assertIn("1 untracked file(s) left in place", result.detail)
        self.assertFalse(self.marker.exists())

    def test_behind_with_untracked_worktree_raises_behind_not_dirty(self) -> None:
        untracked = {
            "state": "dirty", "head": "abc1234", "dirty": True, "count": 1,
            "tracked_dirty": False, "tracked_count": 0, "untracked_count": 1,
        }
        result = run_deploy_check(self._ctx(deployed=DEPLOYED, worktree=untracked))
        self.assertEqual(result.outcome, "behind")
        self.assertIn("behind:", result.detail)
        self.assertNotIn("worktree_dirty", result.detail)
        self.assertIn("1 untracked file(s) left in place", result.detail)
        self.assertTrue(self.marker.exists())

    def test_an_unreachable_origin_is_unknown_and_changes_nothing(self) -> None:
        self.marker.write_text("sentinel", encoding="utf-8")
        ctx = replace(
            self._ctx(),
            origin_tip=lambda: (_ for _ in ()).throw(OriginUnreachable("network down")),
        )
        result = run_deploy_check(ctx)
        self.assertEqual(result.outcome, "unknown")
        self.assertEqual(self.marker.read_text(encoding="utf-8"), "sentinel")

    def test_an_unknown_worktree_is_unknown_and_changes_nothing(self) -> None:
        result = run_deploy_check(self._ctx(worktree=UNKNOWN))
        self.assertEqual(result.outcome, "unknown")
        self.assertFalse(self.marker.exists())

    def test_an_unknown_deployed_head_is_unknown(self) -> None:
        result = run_deploy_check(self._ctx(deployed=""))
        self.assertEqual(result.outcome, "unknown")
        self.assertFalse(self.marker.exists())

    def test_in_sync_without_a_marker_is_quiet(self) -> None:
        result = run_deploy_check(self._ctx(deployed=ORIGIN))
        self.assertEqual(result.outcome, "in_sync")
        self.assertTrue(
            result.detail.startswith("at this run: "),
            "the detail must name the run, not read as a current verdict",
        )
        self.assertIn(ORIGIN[:12] + " matched origin/main", result.detail)
        self.assertIn(ORIGIN[:12], result.detail.split("origin/main")[-1])
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._events("deploy.fence_cleared"), [])

    def test_same_evidence_cannot_clear_a_pending_marker(self) -> None:
        write_deploy_pending(self.marker, ORIGIN, ORIGIN, "2026-12-08T00:00:00Z")
        self.db.append_event(
            "deploy",
            "fence",
            "deploy.fence_raised",
            payload={
                "deployed_head": ORIGIN,
                "origin_head": ORIGIN,
                "proc": process_signature(),
            },
        )
        result = run_deploy_check(self._ctx(deployed=ORIGIN))
        self.assertEqual(result.outcome, "unknown")
        self.assertTrue(self.marker.exists(), "a check in the same process proves no restart")
        self.assertEqual(self._events("deploy.fence_cleared"), [])

    def test_a_new_process_signature_clears_the_marker(self) -> None:
        write_deploy_pending(self.marker, ORIGIN, ORIGIN, "2026-12-08T00:00:00Z")
        self.db.append_event(
            "deploy",
            "fence",
            "deploy.fence_raised",
            payload={
                "deployed_head": ORIGIN,
                "origin_head": ORIGIN,
                "proc": "1:deadboot:9",
            },
        )
        result = run_deploy_check(self._ctx(deployed=ORIGIN))
        self.assertEqual(result.outcome, "in_sync")
        self.assertFalse(self.marker.exists())
        cleared = self._events("deploy.fence_cleared")
        self.assertEqual(cleared[-1].payload["verdict"], "deploy_verified")

    def test_a_withdrawn_target_clears_the_marker(self) -> None:
        write_deploy_pending(self.marker, DEPLOYED, ORIGIN, "2026-12-08T00:00:00Z")
        self.db.append_event(
            "deploy",
            "fence",
            "deploy.fence_raised",
            payload={
                "deployed_head": DEPLOYED,
                "origin_head": "c" * 40,
                "proc": process_signature(),
            },
        )
        result = run_deploy_check(self._ctx(deployed=ORIGIN))
        self.assertEqual(result.outcome, "in_sync")
        self.assertFalse(self.marker.exists())
        self.assertEqual(
            self._events("deploy.fence_cleared")[-1].payload["verdict"],
            "target_withdrawn",
        )


    def test_a_live_deploy_window_is_refused_and_leaves_the_marker(self) -> None:
        write_deploy_pending(self.marker, DEPLOYED, ORIGIN, "2026-12-08T00:00:00Z")
        before = self.marker.read_text(encoding="utf-8")
        (self.state_dir / DEPLOY_IN_PROGRESS_FILE_NAME).write_text(
            json.dumps({"pid": 1}),  # init is alive on every host
            encoding="utf-8",
        )
        result = run_deploy_check(self._ctx(deployed=ORIGIN))
        self.assertEqual(result.outcome, "refused")
        self.assertIn("deploy window is in progress", result.detail)
        self.assertIn("fence left untouched", result.detail)
        self.assertEqual(self.marker.read_text(encoding="utf-8"), before)
        self.assertEqual(self._events("deploy.fence_cleared"), [])

    def test_a_dead_windows_marker_does_not_block_the_check(self) -> None:
        write_deploy_pending(self.marker, ORIGIN, ORIGIN, "2026-12-08T00:00:00Z")
        self.db.append_event(
            "deploy",
            "fence",
            "deploy.fence_raised",
            payload={"deployed_head": ORIGIN, "origin_head": ORIGIN, "proc": "1:deadboot:9"},
        )
        (self.state_dir / DEPLOY_IN_PROGRESS_FILE_NAME).write_text(
            json.dumps({"pid": 2**31 - 1}),
            encoding="utf-8",
        )
        result = run_deploy_check(self._ctx(deployed=ORIGIN))
        self.assertEqual(result.outcome, "in_sync")
        self.assertFalse(self.marker.exists(), "a dead window's marker kept the fence")


class ScheduledApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.db.ensure_scheduled_task(
            "deploy-check", "Deployed code matches origin/main", interval_s=3600, timeout_s=120
        )
        self.api = FactoryAPI(
            self.db,
            state_dir=Path(self._td.name),
            schedules_dir=Path(self._td.name),
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_list_run_and_update(self) -> None:
        listed = self.api.handle("GET", "/api/scheduled-tasks")
        self.assertEqual(listed.status, 200)
        self.assertEqual(listed.body["tasks"][0]["name"], "deploy-check")
        self.assertIsNone(listed.body["deploy"])

        missing = self.api.handle(
            "POST", "/api/scheduled-tasks/run", {"name": "nope", "actor": "test"}
        )
        self.assertEqual(missing.status, 404)

        self.db.set_scheduled_task_enabled("deploy-check", enabled=False)
        disabled = self.api.handle(
            "POST", "/api/scheduled-tasks/run", {"name": "deploy-check", "actor": "test"}
        )
        self.assertEqual(disabled.status, 409)

        self.db.set_scheduled_task_enabled("deploy-check", enabled=True)
        ran = self.api.handle(
            "POST", "/api/scheduled-tasks/run", {"name": "deploy-check", "actor": "test"}
        )
        self.assertEqual(ran.status, 200)
        self.assertGreater(ran.body["task"]["next_run_at"], 0.0)

        bad = self.api.handle(
            "POST", "/api/scheduled-tasks/update", {"name": "deploy-check", "enabled": "no"}
        )
        self.assertEqual(bad.status, 400)
        updated = self.api.handle(
            "POST",
            "/api/scheduled-tasks/update",
            {"name": "deploy-check", "enabled": True, "actor": "test"},
        )
        self.assertEqual(updated.status, 200)
        self.assertTrue(updated.body["task"]["enabled"])

    def test_run_refuses_a_row_that_is_already_claimed(self) -> None:
        self.db.claim_scheduled_task("deploy-check", "scheduler", now=time.time() + 1000)
        busy = self.api.handle(
            "POST", "/api/scheduled-tasks/run", {"name": "deploy-check", "actor": "test"}
        )
        self.assertEqual(busy.status, 409)

if __name__ == "__main__":
    unittest.main()

class FixedHourScheduleTests(unittest.TestCase):
    """The three-layer schedule authority and the fixed-hour due arithmetic."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.clock = _Clock(1_000_000.0)
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=Path(self._td.name),
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head=DEPLOYED,
            origin_tip=lambda: ORIGIN,
            worktree=lambda: dict(CLEAN),
            discovery=None,
            clock=self.clock,
            started_at=0.0,
            time_zone="America/Detroit",
        )
        self.runners: list[ScheduledTaskRunner] = []

    def tearDown(self) -> None:
        for runner in self.runners:
            runner.stop()

    def _runner(self, schedules: dict[str, TaskSchedule]) -> ScheduledTaskRunner:
        runner = ScheduledTaskRunner(
            self.db,
            replace(self.ctx, schedules=schedules),
            registry=lambda: {"discovery": lambda _ctx: HandlerResult("ok")},
        )
        self.runners.append(runner)
        return runner

    def test_next_due_spring_forward_and_fall_back(self) -> None:
        tz = ZoneInfo("America/Detroit")
        spring = datetime(2026, 3, 8, 1, 0, tzinfo=tz).timestamp()
        due = next_due("02:30", 3600, spring, tz)
        self.assertEqual(datetime.fromtimestamp(due, tz).strftime("%H:%M"), "03:30")
        fall = datetime(2026, 11, 1, 0, 0, tzinfo=tz).timestamp()
        due = next_due("01:30", 3600, fall, tz)
        self.assertEqual(due - fall, 5400.0, "the first (EDT) occurrence")
        self.assertEqual(next_due("", 120, 10.0, tz), 130.0)

    def test_a_fixed_hour_never_fires_at_startup(self) -> None:
        runner = self._runner({"discovery": TaskSchedule(enabled=True, at_hour="02:30")})
        self.assertIn("discovery", runner.ensure_seeded())
        task = self.db.get_scheduled_task("discovery")
        self.assertEqual(task.at_hour, "02:30")
        self.assertGreater(task.next_run_at, self.clock())
        self.assertEqual(runner.pass_due(), [])

    def test_a_hand_set_row_is_replaced_by_config(self) -> None:
        self.db.ensure_scheduled_task(
            "discovery", "Nightly Discovery sweep", interval_s=3600, timeout_s=1800
        )
        self.assertTrue(self.db.get_scheduled_task("discovery").enabled)
        runner = self._runner({"discovery": TaskSchedule(enabled=False)})
        runner.ensure_seeded()
        self.assertFalse(self.db.get_scheduled_task("discovery").enabled)

    def test_a_disabled_row_is_enabled_from_config(self) -> None:
        self.db.ensure_scheduled_task(
            "discovery", "Nightly Discovery sweep", interval_s=3600, timeout_s=1800,
            enabled=False,
        )
        runner = self._runner({"discovery": TaskSchedule(enabled=True, at_hour="02:30")})
        runner.ensure_seeded()
        task = self.db.get_scheduled_task("discovery")
        self.assertTrue(task.enabled)
        self.assertEqual(task.at_hour, "02:30")
        self.assertGreater(task.next_run_at, self.clock())

    def test_a_missed_fixed_hour_is_skipped_at_startup(self) -> None:
        self.db.ensure_scheduled_task(
            "discovery", "Nightly Discovery sweep", interval_s=3600, timeout_s=1800
        )
        self.db.apply_scheduled_schedule(
            "discovery",
            enabled=True,
            interval_s=3600,
            at_hour="02:30",
            next_run_at=self.clock() - 3600.0,
        )
        runner = self._runner({"discovery": TaskSchedule(enabled=True, at_hour="02:30")})
        runner.ensure_seeded()
        task = self.db.get_scheduled_task("discovery")
        self.assertGreater(task.next_run_at, self.clock())
        self.assertEqual(runner.pass_due(), [])

    def test_an_interval_row_keeps_its_next_run(self) -> None:
        self.db.ensure_scheduled_task(
            "discovery", "Nightly Discovery sweep", interval_s=3600, timeout_s=1800
        )
        self.db.set_scheduled_next_run("discovery", 0.0)
        runner = self._runner({"discovery": TaskSchedule(interval_s=3600)})
        runner.ensure_seeded()
        self.assertEqual(self.db.get_scheduled_task("discovery").next_run_at, 0.0)

