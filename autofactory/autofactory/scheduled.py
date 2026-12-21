"""Named in-daemon periodic work: interval cadence, isolated workers, timeout, backoff.

A scheduled task is a row in ``scheduled_tasks`` plus an in-code handler. The
runner claims due rows in one transaction, submits them to a shared worker or
their dedicated worker (deploy check, fence/gap guard, watch), and records the
outcome on the row. There is no cron parser, no shell command, and
no runs table: the row carries the last outcome and ``events`` carries history.

Cadence is a plain interval in seconds. ``next_run_at`` is set from the finish
time, so a run missed while the daemon was down coalesces into one run on the
next pass instead of replaying every window.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace, field
from datetime import datetime, timedelta
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

from autofactory.config import GcConfig, RegistrySyncConfig, RepoSyncConfig, SelfDeployConfig
from autofactory.db import FactoryDB
from autofactory.schedules import TaskSchedule, hour_minutes

LOGGER = logging.getLogger(__name__)

MIN_INTERVAL_S = 60
RETRY_BASE_S = 60.0
# The pre-2026-12-14 seed of ``deploy-check``; a row still at this value was
# seeded, not edited, and is migrated to the ten-minute cadence once.
LEGACY_DEPLOY_CHECK_INTERVAL_S = 3600

# The seed specs: a row is only ever written for a name the handler registry has.
TASK_SPECS: dict[str, dict[str, Any]] = {
    # Ten minutes: the hourly cadence let a merged fix sit from 04:44 to 05:26
    # behind an overrun watch pass on the shared worker (2026-12-14).
    "deploy-check": {
        "title": "Deployed code matches origin/main",
        "interval_s": 600,
        "timeout_s": 120,
    },
    "discovery": {
        "title": "Nightly Discovery sweep",
        "interval_s": 3600,
        "timeout_s": 1800,
    },
    # Daily: the deterministic census is the one long phase (recipe lint), the
    # agent review is capped at $0.50/600 s by its own stage budget.
    "recipe-updates": {
        "title": "Daily recipe updates census",
        "interval_s": 86400,
        "timeout_s": 3600,
    },
    # The interval and the initial enabled flag come from ``[gc]`` on first seed;
    # after that the row is the operator's (the config is not re-applied).
    "gc-sweep": {
        "title": "Board dismissal and receipt retention",
        "interval_s": 3600,
        "timeout_s": 900,
    },
    # Five minutes: the failure modes it finds grow while nobody is watching, and
    # the pass is deterministic and cheap. Report-only until a live pass has been
    # compared with the thread that motivated it.
    "watch": {
        "title": "Headless board watch",
        "interval_s": 300,
        "timeout_s": 300,
    },
    # Ten minutes: cheap, and a fast-forward settled within the cadence keeps the
    # shared clone close to main. Off until a host sets ``[repo_sync] enabled``.
    "repo_sync": {
        "title": "Fast-forward the shared working clone",
        "interval_s": 600,
        "timeout_s": 120,
    },
    # Ten minutes: the fence gate proves content on the head, and a clone older
    # than one cadence is a re-pin waiting to refuse.
    "registry_sync": {
        "title": "Keep the configured registry clones current",
        "interval_s": 600,
        "timeout_s": 120,
    },
    # One minute: a gap opens about a minute late at worst, and the deadline
    # blocks placement on the clock no matter when the sweep notices.
    "gap-sweep": {
        "title": "Gap lifecycle: open windows, drain loans, restart the workload",
        "interval_s": 60,
        "timeout_s": 600,
    },
    # Five minutes: today's bucket must stay fresh enough for the page, and the
    # pass is a handful of indexed aggregates with absolute upserts.
    "spend-rollups": {
        "title": "Spend history rollups",
        "interval_s": 300,
        "timeout_s": 120,
    },
    # Hourly: one df on the head plus one per node. The head sentinel it writes
    # is what run-arm.sh refuses on, so a stopped warden is an unprotected boot.
    "storage-warden": {
        "title": "Pool cap: usage, sentinel, per-node floors, README drift",
        "interval_s": 3600,
        "timeout_s": 300,
    },
    # Five minutes: cheap file reads until a paused queue has a pending update,
    # then one bounded deploy attempt. The timeout clears the deploy's drain
    # bound plus restart and verification.
    "self-deploy": {
        "title": "Update and restart while the queue is paused",
        "interval_s": 300,
        "timeout_s": 3600,
    },
    # Sixty seconds: a permanent fence's only health signal is its own endpoint
    # check, and a dead serve behind a live task row stays dead without it.
    "fence-keepalive": {
        "title": "Restart permanent fences whose endpoint is dead",
        "interval_s": 60,
        "timeout_s": 900,
    },
    # Five minutes: a selected retirement batch must become durable work without
    # waiting for an operator to revisit the page; the tick is a DB read when no
    # batch is selected and retries a pending card/PR until it lands.
    "retirement-sweep": {
        "title": "Turn selected retirement batches into cards",
        "interval_s": 300,
        "timeout_s": 300,
    },
}

# Outcomes that mean the handler finished its job; everything else is a failure
# that consumes one retry step (unknown included: it proved nothing). ``refused``
# is a deliberate safe no-op (a dirty or diverged clone), never a failure.
SUCCESS_OUTCOMES = frozenset({"ok", "in_sync", "behind", "refused"})


@dataclass(frozen=True)
class HandlerResult:
    outcome: str
    detail: str = ""
    retry: bool = True


@dataclass(frozen=True)
class ScheduledContext:
    """Everything a handler may read, injected so tests need no config or cluster."""

    db: FactoryDB
    state_dir: Path
    repo_dir: Path | None
    remote: str
    base_branch: str
    deployed_head: str
    origin_tip: Callable[[], str]
    worktree: Callable[[], dict[str, Any]]
    discovery: Callable[[], Any] | None = None
    # The updates census spawns its own bounded stage turn; tests inject None.
    omp: Any | None = None
    # The live budget document; the watch row's timeout is owned by it.
    budget_store: Any | None = None
    clock: Callable[[], float] = time.time
    started_at: float = 0.0
    # The row's own timeout as an absolute clock deadline; 0.0 means none (a CLI run).
    deadline_at: float = 0.0
    gc: GcConfig = GcConfig()
    # The merged ``[scheduler.tasks.<name>]`` + ``schedules.toml`` layer; config wins.
    schedules: dict[str, TaskSchedule] = field(default_factory=dict)
    # Fixed-hour schedules are computed in this IANA zone.
    time_zone: str = "America/Detroit"
    # The operator clone the ``repo_sync`` task fast-forwards; disabled by default.
    repo_sync: RepoSyncConfig = RepoSyncConfig()
    # The registry clones the ``registry_sync`` task keeps current on every host.
    registry_sync: RegistrySyncConfig = RegistrySyncConfig()
    # The scheduler's live pause state, for the paused-queue self-deploy.
    paused: Callable[[], bool] = lambda: False
    self_deploy: SelfDeployConfig = SelfDeployConfig()
    # Test seam: starts the deploy child's transient unit; omitted, it runs
    # under ``systemd-run --user`` and is refused without a user manager.
    deploy_runner: Callable[[list[str], str], Any] | None = None
    gh_bin: str = "gh"
    # Test seam: replace the gc handler's real legs with these callables.
    gc_legs: dict[str, Callable[[], None]] | None = None
    # The watch pass needs the fleet transport for its evidence ladder and the
    # factory config to open a resolver pair; both are optional for tests.
    cfg: Any | None = None
    transport: Any | None = None
    # The gc sweep's reclaim leg; None leaves the leg skipped.
    reclaim_runner: Callable[[bool], dict[str, Any]] | None = None
    # Test seam: replace the live retire-select ranking document.
    retirement_provider: Callable[[], dict[str, Any]] | None = None


Handler = Callable[[ScheduledContext], HandlerResult]


def run_discovery(ctx: ScheduledContext) -> HandlerResult:
    """Run the runtime's forced Discovery pass synchronously; the claim spans it.

    A discovery sweep that cannot run (budget stop) or fails is a recorded
    failure, never a silent skip: the runner writes the reason and schedules
    the next retry.
    """
    if ctx.discovery is None:
        return HandlerResult("failed", "no discovery driver is configured")
    result = ctx.discovery()
    if not isinstance(result, dict):
        return HandlerResult("failed", "discovery returned no result")
    if result.get("skipped"):
        return HandlerResult("failed", f"discovery skipped: {result['skipped']}")
    if not result.get("ok"):
        detail = str(result.get("error") or "no error detail")
        retry = result.get("error_class") != "schema_error"
        return HandlerResult("failed", f"discovery failed: {detail}", retry=retry)
    discovered = result.get("discovered") or []
    return HandlerResult("ok", f"discovered {len(discovered)} candidate(s)")


def run_recipe_updates(ctx: ScheduledContext) -> HandlerResult:
    """Run the daily census synchronously; the scheduled claim spans the whole run.

    A census that cannot produce a trustworthy report (exit 2) is a recorded
    failure with no agent turn spent; findings beyond the review budget still
    land as unreviewed cards.
    """
    from autofactory.pipeline.updates import run_updates_sweep

    if ctx.repo_dir is None:
        return HandlerResult("failed", "no repo_dir is configured")
    if ctx.omp is None:
        return HandlerResult("failed", "no omp runner is configured")
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ctx.clock()))
    result = run_updates_sweep(
        ctx.db,
        ctx.omp,
        repo_dir=Path(ctx.repo_dir),
        state_dir=Path(ctx.state_dir),
        run_id=run_id,
        now=ctx.clock(),
        receipts_path=getattr(ctx.db, "db_path", None),
        gh_bin=ctx.gh_bin,
    )
    if not result.ok:
        return HandlerResult("failed", f"{result.error_class}: {result.error}"
                             if result.error_class else result.error)
    return HandlerResult("ok", result.detail())


def run_watch(ctx: ScheduledContext) -> HandlerResult:
    """One watch pass: deterministic class repairs per config, no resolver pair."""
    from autofactory.watch.handler import run_watch as run_pass

    cfg = getattr(ctx, "cfg", None)
    watch_cfg = getattr(getattr(cfg, "app", None), "watch", None)
    auto_repair = bool(getattr(watch_cfg, "auto_repair", True))
    result = run_pass(
        ctx, dry_run=False, apply_repairs=auto_repair, escalate=False
    )
    return HandlerResult("ok", result.detail[:500])


def run_gap_sweep(ctx: ScheduledContext) -> HandlerResult:
    """One gap lifecycle pass over every booked window."""
    from autofactory.gaprunner import reconcile

    if ctx.transport is None:
        return HandlerResult("failed", "no fleet transport configured")
    report = reconcile(ctx.db, ctx.transport, ctx.clock(), repo_dir=ctx.repo_dir)
    return HandlerResult("ok", report.detail())


def run_spend_rollups(ctx: ScheduledContext) -> HandlerResult:
    """Recompute the open spend bucket and any closed bucket a missed tick left."""
    from autofactory import spend

    report = spend.rollup_tick(ctx.db, now=ctx.clock())
    return HandlerResult("ok", f"refreshed {report['buckets']} bucket row(s)")


def run_storage_warden(ctx: ScheduledContext) -> HandlerResult:
    """One pool measurement; the only writer of the over-cap head sentinel."""
    from autofactory import storage

    if ctx.transport is None:
        return HandlerResult("failed", "no fleet transport configured")
    report = storage.warden(
        ctx.db,
        cfg=ctx.cfg,
        transport=ctx.transport,
        clock=ctx.clock,
        repo_dir=ctx.repo_dir,
    )
    detail = (
        f"used {report.get('measured_used')} of {report.get('cap_bytes')} "
        f"({report.get('pool_status')}), {len(report.get('nodes') or [])} node(s), "
        f"{len(report.get('readme_stale') or [])} stale README row(s)"
    )
    if report.get("errors"):
        detail += "; " + "; ".join(str(error) for error in report["errors"])
    return HandlerResult("failed" if report.get("errors") else "ok", detail[:500])


def run_fence_keepalive(ctx: ScheduledContext) -> HandlerResult:
    """One keeper pass over every permanent fence (autofactory.keepalive)."""
    from autofactory.keepalive import keepalive_pass

    return keepalive_pass(ctx)


def handler_registry() -> dict[str, Handler]:
    """Registered handlers, imported late so a handler module can import these types."""
    from autofactory.deploycheck import HANDLERS
    from autofactory.gc import HANDLERS as GC_HANDLERS
    from autofactory.registrysync import HANDLERS as REGISTRY_SYNC_HANDLERS
    from autofactory.reposync import HANDLERS as REPO_SYNC_HANDLERS
    from autofactory.retirement import HANDLERS as RETIREMENT_HANDLERS
    from autofactory.selfdeploy import HANDLERS as SELF_DEPLOY_HANDLERS

    return {**HANDLERS, **GC_HANDLERS, **REPO_SYNC_HANDLERS,
            **REGISTRY_SYNC_HANDLERS, **RETIREMENT_HANDLERS,
            **SELF_DEPLOY_HANDLERS,
            "discovery": run_discovery,
            "recipe-updates": run_recipe_updates, "watch": run_watch,
            "gap-sweep": run_gap_sweep, "spend-rollups": run_spend_rollups,
            "storage-warden": run_storage_warden,
            "fence-keepalive": run_fence_keepalive}


def backoff_s(failures: int, interval_s: int) -> float:
    """Retry delay after N failures: 60, 120, 240 ... capped at the interval."""
    interval = float(max(MIN_INTERVAL_S, int(interval_s)))
    count = max(0, int(failures))
    if count <= 0:
        return interval
    return min(interval, RETRY_BASE_S * (2 ** (count - 1)))


def next_due(
    at_hour: str, interval_s: int, now: float, tz: ZoneInfo
) -> float:
    """The next fire time: ``now + interval``, or the next local ``at_hour``.

    A fixed-hour task is strictly after ``now``; a spring-forward gap resolves to
    the first valid instant after the hour, and a fall-back ambiguity to the
    first occurrence (``fold=0``). A missed hour never resolves to ``now``.
    """
    if not at_hour:
        return float(now) + max(MIN_INTERVAL_S, int(interval_s))
    hours, minutes = hour_minutes(at_hour)
    local_now = datetime.fromtimestamp(float(now), tz)
    for offset in (0, 1, 2):
        day = (local_now + timedelta(days=offset)).date()
        candidate = datetime(day.year, day.month, day.day, hours, minutes, tzinfo=tz)
        moment = candidate.timestamp()
        if moment > float(now):
            return moment
    # Two days is always far enough; this is a defensive floor, not a schedule.
    day = local_now.date() + timedelta(days=2)
    return datetime(day.year, day.month, day.day, hours, minutes, tzinfo=tz).timestamp()


class ScheduledTaskRunner:
    """Claim due rows and run each handler on one worker thread.

    ``pass_due`` touches only the database, so a scheduler tick never waits on a
    handler. A handler runs on a watcher-joined thread: on timeout the row is
    finished ``timed_out`` and the worker is freed, while the abandoned handler
    thread keeps running (a documented limit; handlers bound their own calls).
    """

    def __init__(
        self,
        db: FactoryDB,
        ctx: ScheduledContext,
        *,
        registry: Callable[[], dict[str, Handler]] | None = None,
    ) -> None:
        self._db = db
        self._ctx = ctx
        self._registry = registry or handler_registry
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="autofactory-scheduled"
        )
        # The deploy check gets its own worker: a watch pass that overran its
        # 300 s timeout held the shared worker and delayed the check from 04:44
        # to 05:26 on 2026-12-14.
        self._deploy_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="autofactory-deploy-check"
        )
        # Production-safety timers get their own worker too: a watch decision
        # turn can hold the shared worker for its 900 s bound (measured
        # 2026-12-21 10:01-10:15Z), blinding the 60 s fence keepalive and
        # delaying a booked gap window.
        self._guard_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="autofactory-scheduled-guard"
        )
        # The watch pass has its own worker so a long decision turn cannot delay
        # self-deploy, spend rollups, or any other shared scheduled task.
        self._watch_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="autofactory-scheduled-watch"
        )

    def ensure_seeded(self) -> list[str]:
        """Insert the seed rows whose handlers exist, then apply the schedule layers.

        The seed is the baseline, ``config.toml`` overrides it per key, and
        ``schedules.toml`` overrides both. A task named by either config layer is
        re-applied on every start, so a deploy restores the operator's schedule
        and a hand edit of the row is replaced. A newly created or newly enabled
        fixed-hour task waits for its hour; its ``next_run_at`` is never 0.
        """
        created: list[str] = []
        available = self._registry()
        repo_sync_cfg = getattr(self._ctx, "repo_sync", None) or RepoSyncConfig()
        registry_sync_cfg = (
            getattr(self._ctx, "registry_sync", None) or RegistrySyncConfig()
        )
        self_deploy_cfg = getattr(self._ctx, "self_deploy", None) or SelfDeployConfig()
        merged = getattr(self._ctx, "schedules", None) or {}
        tz = ZoneInfo(getattr(self._ctx, "time_zone", "America/Detroit"))
        for name, spec in TASK_SPECS.items():
            if name not in available:
                continue
            interval_s = int(spec["interval_s"])
            timeout_s = int(spec["timeout_s"])
            if name == "watch":
                # The budget document owns the watch row's limit; the seed spec
                # is only the pre-first-start fallback.
                timeout_s = self._budget_watch_timeout(timeout_s)
            enabled = True
            if name == "gc-sweep":
                # ``[gc]`` owns the first seed; the row is the operator's afterwards.
                interval_s = max(MIN_INTERVAL_S, int(self._ctx.gc.interval_s))
                enabled = self._ctx.gc.enabled
            if name == "repo_sync":
                # ``[repo_sync] enabled`` is the host opt-in, so it stays
                # authoritative: re-applied each start, a config flip takes
                # effect without a hand edit to the row.
                enabled = repo_sync_cfg.enabled
            if name == "self-deploy":
                interval_s = max(MIN_INTERVAL_S, int(self_deploy_cfg.interval_s))
                enabled = self_deploy_cfg.enabled
            if name == "registry_sync":
                interval_s = max(MIN_INTERVAL_S, int(registry_sync_cfg.interval_s))
                enabled = registry_sync_cfg.enabled
            schedule = merged.get(name)
            at_hour = ""
            if schedule is not None:
                if schedule.enabled is not None:
                    enabled = schedule.enabled
                if schedule.interval_s is not None:
                    interval_s = max(MIN_INTERVAL_S, int(schedule.interval_s))
                at_hour = schedule.at_hour or ""
            created_row = self._db.ensure_scheduled_task(
                name,
                str(spec["title"]),
                interval_s=interval_s,
                timeout_s=timeout_s,
                at_hour=at_hour,
                enabled=enabled,
            )
            if created_row:
                created.append(name)
                if at_hour:
                    self._db.set_scheduled_next_run(
                        name,
                        next_due(at_hour, interval_s, self._ctx.clock(), tz),
                        actor="config",
                        reason="fixed-hour schedule",
                    )
                continue
            row = self._db.get_scheduled_task(name)
            if row is None:
                continue
            timeout_stale = name == "watch" and int(row.timeout_s) != timeout_s
            if schedule is None:
                if (
                    name == "deploy-check"
                    and int(row.interval_s) == LEGACY_DEPLOY_CHECK_INTERVAL_S
                ):
                    # One-time: a row still at the old hourly seed was seeded,
                    # not edited; any other value is the operator's.
                    self._db.set_scheduled_task_interval(
                        name, interval_s=int(spec["interval_s"]), actor="config"
                    )
                if timeout_stale:
                    self._db.apply_scheduled_schedule(
                        name,
                        enabled=bool(row.enabled),
                        interval_s=int(row.interval_s),
                        at_hour=str(row.at_hour or ""),
                        next_run_at=float(row.next_run_at),
                        timeout_s=timeout_s,
                        actor="config",
                    )
                if name in {"repo_sync", "self-deploy", "registry_sync"} and (
                    bool(row.enabled) != enabled
                ):
                    self._db.set_scheduled_task_enabled(name, enabled=enabled, actor="config")
                continue
            changed = (
                bool(row.enabled) != enabled
                or int(row.interval_s) != interval_s
                or str(row.at_hour or "") != at_hour
                or timeout_stale
            )
            missed = bool(at_hour) and float(row.next_run_at) <= self._ctx.clock()
            if not changed and not missed:
                continue
            next_run = float(row.next_run_at)
            if at_hour and (
                not bool(row.enabled) and enabled or row.at_hour != at_hour or missed
            ):
                # A fixed-hour task never catches up at startup: a window missed
                # while the daemon was down is skipped, not replayed.
                next_run = next_due(at_hour, interval_s, self._ctx.clock(), tz)
            self._db.apply_scheduled_schedule(
                name,
                enabled=enabled,
                interval_s=interval_s,
                at_hour=at_hour,
                next_run_at=next_run,
                timeout_s=timeout_s if name == "watch" else None,
                actor="config",
            )
        return created

    def _budget_watch_timeout(self, fallback: int) -> int:
        """The budget-owned watch row limit, or the seed's own value."""
        store = getattr(self._ctx, "budget_store", None)
        if store is None:
            store = getattr(getattr(self._ctx, "omp", None), "budget_store", None)
        if store is None:
            return fallback
        try:
            value = int(store.resolve_watch()["task_timeout_s"]["value"])
        except Exception:  # noqa: BLE001 - a bad document falls back to the seed
            return fallback
        return value if value > 0 else fallback

    def pass_due(self) -> list[str]:
        """Claim every due, enabled row and submit it; returns the names started."""
        now = self._ctx.clock()
        started: list[str] = []
        for task in self._db.list_scheduled_tasks():
            if not task.enabled or task.next_run_at > now:
                continue
            if not self._db.claim_scheduled_task(task.name, "scheduled", now=now):
                continue
            started.append(task.name)
            if task.name == "deploy-check":
                executor = self._deploy_executor
            elif task.name in {"fence-keepalive", "gap-sweep"}:
                executor = self._guard_executor
            elif task.name == "watch":
                executor = self._watch_executor
            else:
                executor = self._executor
            executor.submit(self._run, task.name)
        return started

    def stop(self) -> None:
        # Wait for the running handler: it writes to the factory DB, and the
        # daemon shutdown that calls this is followed by closing that DB and, in
        # tests, removing the directory it lives in. A handler still writing
        # after shutdown returned recreated factory.db-wal under a directory
        # being cleaned up (measured 2026-12-10: LifespanTests tearDown failed in
        # TemporaryDirectory.cleanup()).
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._deploy_executor.shutdown(wait=True, cancel_futures=True)
        self._guard_executor.shutdown(wait=True, cancel_futures=True)
        self._watch_executor.shutdown(wait=True, cancel_futures=True)

    def _run(self, name: str) -> None:
        task = self._db.get_scheduled_task(name)
        if task is None:
            return
        started = self._ctx.clock()
        handler = self._registry().get(name)
        if handler is None:
            self._finish(name, "failed", "no handler registered", started, task)
            return
        outcome: dict[str, Any] = {}
        # The handler's own view of its timeout: a loop it owns can stop at the
        # deadline instead of running on after this thread abandons it.
        ctx = replace(self._ctx, deadline_at=started + float(task.timeout_s))

        def _call() -> None:
            try:
                outcome["result"] = handler(ctx)
            except Exception as exc:  # noqa: BLE001 - a handler failure is a row, not a crash
                outcome["error"] = f"{type(exc).__name__}: {exc}"

        thread = threading.Thread(
            target=_call, name=f"autofactory-scheduled-{name}", daemon=True
        )
        thread.start()
        thread.join(timeout=float(task.timeout_s))
        if thread.is_alive():
            self._finish(
                name,
                "timed_out",
                f"handler exceeded its {task.timeout_s}s timeout",
                started,
                task,
            )
            return
        if "error" in outcome:
            self._finish(name, "failed", str(outcome["error"]), started, task)
            return
        result = outcome.get("result")
        if not isinstance(result, HandlerResult):
            self._finish(name, "failed", "handler returned no result", started, task)
            return
        self._finish(
            name, result.outcome or "unknown", result.detail, started, task, retry=result.retry
        )

    def _finish(
        self,
        name: str,
        outcome: str,
        detail: str,
        started: float,
        task: Any,
        *,
        retry: bool = True,
    ) -> None:
        success = outcome in SUCCESS_OUTCOMES
        failures = 0 if success else task.failures + 1
        finished = self._ctx.clock()
        if success or not retry:
            tz = ZoneInfo(getattr(self._ctx, "time_zone", "America/Detroit"))
            next_run_at = next_due(str(getattr(task, "at_hour", "") or ""), task.interval_s, finished, tz)
        else:
            next_run_at = finished + backoff_s(failures, task.interval_s)
        try:
            self._db.finish_scheduled_task(
                name,
                outcome=outcome,
                detail=detail,
                duration_s=max(0.0, finished - started),
                next_run_at=next_run_at,
                failures=failures,
            )
        except Exception:  # noqa: BLE001 - a lost finish must not kill the worker
            LOGGER.exception("could not finish scheduled task %s", name)
