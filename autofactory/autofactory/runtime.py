"""Daemon runtime wiring: builds every lifecycle handler from config for ``autofactoryd``."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import re
import sqlite3
from pathlib import Path
import shutil
import shlex
import subprocess
import threading
import time
import traceback
import uuid
from typing import Any, Callable, Mapping

from autofactory import active_time
from autofactory import escalation as escalation_evidence
from autofactory import estimates
from autofactory import failure_classes
from autofactory import gates, health
from autofactory import repin
from autofactory import storage as storage_mod
from autofactory.autonomy import (
    GATE_AUTONOMY_FILE_NAME,
    AutonomyStore,
    GatePolicySnapshot,
    auto_approved_decision,
    default_auto_approve,
)
from autofactory.config import (
    FactoryConfig,
    GcConfig,
    RegistrySyncConfig,
    RepoSyncConfig,
    SelfDeployConfig,
    TroubleshootingConfig,
    remove_config_section,
)
from autofactory.containerbuild import (
    DEFAULT_ORG,
    BuildSpec,
    ContainerBuildError,
    ContainerImageBuilder,
)
from autofactory.db import FactoryDB, parent_run_id
from autofactory.deploy import (
    DEPLOY_PENDING_FILE_NAME,
    DEPLOY_STATE_FILE_NAME,
    DeployCheckError,
    read_deploy_state,
    update_pending,
)
from autofactory.executor import ArmExecutor
from autofactory.fdhealth import fd_soft_limit, open_fd_count
from autofactory.fleet import (
    probe_fleet,
    check_beegfs_snapshot,
    reconcile_dead_claims,
    reap_and_verify,
    snapshot_dir_for_model,
    stop_detached_launcher,
)
from autofactory.leases import LeaseManager, StaleLeaseReapReport
from autofactory.identity import code_identity, remote_branch_tip
from autofactory.intake import IntakePolicy
from autofactory.limits import MAX_LIMIT, CapsView
from autofactory.repin import DEFAULT_REPIN_LIMITS
from autofactory.roles import ROLE_FILE_NAME, RolesStore
from autofactory.stagepolicy import (
    STAGE_POLICY_FILE_NAME,
    STAGE_POLICY_MARKER_FILE_NAME,
    StagePolicyStore,
)
from autofactory.scheduled import ScheduledContext, ScheduledTaskRunner
from autofactory.scheduler import FactoryScheduler, list_open_pull_requests
from autofactory.trackpolicy import (
    RepinPolicy,
    TrackPolicies,
    policy_document,
    split_legacy_intake,
)
from autofactory import budgets as budgets_mod
from autofactory.budgets import BUDGET_FILE_NAME, BudgetStore
from autofactory.models import (
    HOLDING_STAGES,
    SUPPORT_DISPATCH_STAGES,
    TRACK_STAGES,
    AssetAcquisitionError,
    ConflictError,
    GateType,
    GateStatus,
    InvalidTransitionError,
    Item,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    NotFoundError,
    RunnerKind,
    Stage,
    Track,
    classify_download_failure,
    redact_secrets,
    utc_now_iso,
)
from autofactory.omp_runner import (
    DEFAULT_STAGE_SPECS,
    OmpRunner,
    OmpRunnerError,
    load_stage_prompt,
    validate_stage_payload,
)
from autofactory.workspace import IsolatedWorkspace, run_recipe_validate
from autofactory.watch.repairs import run_lease, stop_run_boot, teardown_note
from autofactory.discovery_sources import DISCOVERY_SOURCES_FILE_NAME
from autofactory.pipeline.discovery import (
    REVIEW_CONTEXT_LIMIT,
    extract_operator_urls,
    REVIEW_STAGE,
    record_review_failure,
    review_request_of,
    run_discovery_review,
    run_discovery_sweep,
)
from autofactory.pipeline.fit import run_fit_stage
from autofactory.pipeline.inclusion import (
    apply_inclusion_decision,
    retests_consumed,
    run_inclusion_assessment,
)
from autofactory.pipeline.perf import run_perf_stage
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.pipeline.support import (
    _record_payload_truncation,
    clear_deploy_prerequisites,
    requeue_paused_item,
    run_support_stage,
)
from autofactory import resolver as resolver_mod
from autofactory.scheduler import (
    DispatchPaused,
    FactoryScheduler,
    SchedulerNotReadyError,
    record_refused_dispatch,
    refuse_paused_dispatch,
    requeue_refused_dispatch,
)
from autofactory.ssh import SSHClient, SSHTransport


def build_omp_runner(cfg: FactoryConfig) -> OmpRunner:
    """Apply the operator's per-stage model pins; ceilings resolve live per turn."""
    specs = {}
    for name, spec in DEFAULT_STAGE_SPECS.items():
        budget = cfg.app.omp.stages.get(name)
        if budget is not None:
            spec = replace(spec, model=budget.model)
        specs[name] = spec
    model = cfg.app.omp.default_model.strip()
    # The checked-in `omp` resolves `@role` aliases (verified against 18.20+);
    # an empty model leaves omp's own default in place.
    return OmpRunner(omp_bin=cfg.app.omp.binary, model=model, stage_specs=specs)


@dataclass(frozen=True)
class _StageFailure:
    """Structured failure evidence handed from ``_run_guarded`` to ``_settle``."""

    error: str
    error_class: str = ""
    detail: str = ""
    exec_status: str = ""
    execution: Any = None
    receipt: Any = None
    verdict: Any = None
    stale: bool = False
    origin_run_id: str = ""


def _hf_repo_id(value: str) -> str:
    """The bare HF repo id, dropping a llama.cpp ``repo:tier`` selector."""
    return value.strip().split(":", 1)[0].strip()


def make_head_storage_admitter(
    cfg: FactoryConfig, transport: SSHTransport, db: FactoryDB
) -> Callable[[Item, AssetCheckResult], Any]:
    """Reserve a download's bytes in the pool ledger before its gate opens."""

    def _admit(item: Item, info: AssetCheckResult) -> Any:
        return storage_mod.admit_item(db, item, info, cfg=cfg, transport=transport)

    return _admit


def make_head_asset_probe(
    cfg: FactoryConfig, transport: SSHTransport
) -> Callable[[str, str], Any]:
    """Probe the BeeGFS hub snapshot on head ``.30`` for one model identity."""

    def _probe(model_repo: str, model_revision: str) -> Any:
        return check_beegfs_snapshot(
            cfg.fleet.head_node,
            _hf_repo_id(model_repo),
            str(model_revision or "").strip(),
            transport,
        )

    return _probe


def make_head_asset_checker(
    cfg: FactoryConfig, transport: SSHTransport
) -> Callable[[Item], AssetCheckResult]:
    """Probe the BeeGFS hub snapshot on head ``.30`` rather than trusting fit's hint."""
    probe = make_head_asset_probe(cfg, transport)

    def _check(item: Item) -> AssetCheckResult:
        # A container build is never inferable from a head probe: pass the fit
        # hint through untouched so build-gated items still open their gate.
        needs_build = bool(item.fit.get("needs_container_build", False))
        fitted_build = item.fit.get("container_build")
        build_details = (
            {"container_build": dict(fitted_build)}
            if isinstance(fitted_build, dict)
            else {}
        )
        model_repo = _hf_repo_id(item.model_repo)
        model_revision = item.model_revision.strip()
        if not model_repo:
            # A re-pin card is authored before its weight pin is recorded on the
            # item: resolve the card's pin against the recipe's top-level model
            # so the probe and the later download name the same new revision.
            resolved = _resolved_repin_model(cfg, item)
            if resolved is None:
                return AssetCheckResult(
                    needs_download=False,
                    needs_container_build=needs_build,
                    summary="no model_repo; no checkpoint to probe",
                    details=build_details or None,
                )
            model_repo, model_revision = resolved
        resolved_details = {
            "model_repo": model_repo,
            "model_revision": model_revision,
        }
        snap_path = snapshot_dir_for_model(
            cfg.fleet.cluster.beegfs_hf_hub, model_repo, model_revision
        )
        snap = probe(model_repo, model_revision)
        # Only an absent or corrupt snapshot is fixed by downloading it. A sick
        # pool or an unprobeable host must not turn into a download approval.
        needs_download = snap.status in {"missing", "corrupt"}
        if snap.ok:
            summary = f"head snapshot ok ({snap.total_bytes} bytes): {snap_path}"
        else:
            summary = (
                f"head snapshot {snap.status} ({snap.detail or 'not healthy'}): {snap_path}"
            )
        return AssetCheckResult(
            needs_download=needs_download,
            needs_container_build=needs_build,
            summary=summary,
            details={
                "snapshot_path": snap_path,
                "snapshot_status": snap.status,
                "snapshot_detail": snap.detail,
                **resolved_details,
                **build_details,
            },
        )

    return _check


_REVISION_TOKEN = re.compile(r"^[0-9a-f]{40}$")
_RECIPE_MODEL_LINE = re.compile(r"^model:\s*[\"']?([^\"'\s#]+)", re.MULTILINE)


def _resolved_repin_model(
    cfg: FactoryConfig, item: Item
) -> tuple[str, str] | None:
    """The model pair a re-pin card's weight pin moves to, if it resolves."""
    pin = repin.pin_of(item)
    if pin is None:
        return None
    if str(pin.get("field") or "").strip() not in {"", "model", "model_revision"}:
        return None
    revision = str(pin.get("to") or "").strip()
    if _REVISION_TOKEN.match(revision) is None:
        return None
    repo = _hf_repo_id(item.model_repo)
    if not repo:
        if not item.recipe_path:
            return None
        try:
            text = (Path(cfg.app.paths.repo_dir) / item.recipe_path).read_text(
                encoding="utf-8"
            )
        except OSError:
            return None
        match = _RECIPE_MODEL_LINE.search(text)
        if match is None:
            return None
        repo = _hf_repo_id(match.group(1))
    if not repo:
        return None
    return repo, revision


# Consecutive daemon-restart requeues allowed before an item is gated instead.
RESTART_REQUEUE_LIMIT = 3

# Verified stale-lease reaping probes every node over SSH, so it runs on an
# interval instead of every scheduler tick; the unlaunched fast path in
# FactoryScheduler.expire_unused_leases still runs each tick.
STALE_LEASE_SWEEP_S = 300.0

# Support agent failures that are retried with backoff instead of consuming the
# operator inbox. The support episode guard (stage runs/cost) is the outer bound.
SUPPORT_TRANSIENT_ERRORS = frozenset(
    {
        "nonzero_exit",
        "schema_error",
        "timeout",
        "exec_error",
        "budget_exceeded",
        "omp_error",
        "empty_response",
    }
)


def build_requirements(info: AssetCheckResult, item: Item) -> list[dict[str, Any]]:
    """Every structured ``kind: build`` requirement an approved asset gate carries."""
    details = info.details or {}
    for key in ("build", "builds", "requirements"):
        value = details.get(key)
        if isinstance(value, dict):
            value = [value]
        if isinstance(value, list):
            found = [
                dict(entry)
                for entry in value
                if isinstance(entry, dict)
                and str(entry.get("kind") or "").strip().lower() == "build"
            ]
            if found:
                return found
    for key in ("container_build", "container_builds"):
        value = item.fit.get(key)
        if isinstance(value, dict):
            return [{**value, "kind": "build"}]
        if isinstance(value, list) and value:
            return [
                {**entry, "kind": "build"}
                for entry in value
                if isinstance(entry, dict)
            ]
    raise ContainerBuildError(
        "the fit assessment marked this item as needing a container build but no "
        "structured requirement exists; record container_build={package, dockerfile, "
        "tag, recipe_path} on the fit payload or the asset gate"
    )


def _branch_checkout(cfg: FactoryConfig, item: Item) -> IsolatedWorkspace:
    """A disposable checkout of the item branch (or the base branch when it has none)."""
    branch = f"autofactory/{item.id}"
    probe = subprocess.run(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=str(cfg.app.paths.repo_dir),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if probe.returncode != 0:
        raise ContainerBuildError(
            f"cannot read {branch} from the remote: "
            f"{(probe.stderr or probe.stdout).strip()[:300]}"
        )
    workspace = IsolatedWorkspace(
        source_repo=cfg.app.paths.repo_dir,
        workspaces_root=cfg.app.paths.workspaces_dir,
        item_id=item.id,
        run_id=f"build-{uuid.uuid4().hex[:8]}",
        branch_name=branch,
        resume_branch=bool(probe.stdout.strip()),
        gh_bin=cfg.app.github.gh_binary,
    )
    workspace.clone()
    return workspace


def run_head_checkpoint_download(
    cfg: FactoryConfig,
    transport: SSHTransport,
    model_repo: str,
    model_revision: str,
) -> None:
    """Fetch one checkpoint snapshot into the head BeeGFS HF hub."""
    hub = cfg.fleet.cluster.beegfs_hf_hub
    cmd = f"HF_HUB_CACHE={shlex.quote(hub)} hf download {shlex.quote(_hf_repo_id(model_repo))}"
    revision = str(model_revision or "").strip()
    if revision:
        cmd += f" --revision {shlex.quote(revision)}"
    res = transport.run_head(cmd, timeout=6 * 3600.0)
    if not res.ok:
        detail = (res.transport_error or res.stderr or res.stdout).strip()
        raise AssetAcquisitionError(
            f"hf download failed on head (rc={res.returncode}): {detail[-800:]}",
            returncode=res.returncode,
            detail=detail[-4000:],
        )


def _consumer_build_workspace(
    cfg: FactoryConfig,
    item: Item,
    consumer: Item,
    checkout: Callable[[Item], IsolatedWorkspace] | None,
) -> tuple[IsolatedWorkspace, bool]:
    """The consumer's checkout/workspace for a build; True when we may delete it."""
    # Prefer the retained authoring workspace recorded on the consumer's spec;
    # production preprod stores it at spec.workspace_path, support at
    # spec.support.workspace_path.
    consumer_spec = consumer.spec if isinstance(consumer.spec, dict) else {}
    workspace_path = str(consumer_spec.get("workspace_path") or "").strip()
    if not workspace_path:
        support = consumer_spec.get("support")
        support = support if isinstance(support, dict) else {}
        workspace_path = str(support.get("workspace_path") or "").strip()
    if workspace_path and Path(workspace_path).is_dir():
        merge_fix = consumer_spec.get("merge_fix")
        branch = (
            str(merge_fix.get("head_branch") or "").strip()
            if isinstance(merge_fix, dict)
            else ""
        )
        ws = IsolatedWorkspace(
            source_repo=cfg.app.paths.repo_dir,
            workspaces_root=cfg.app.paths.workspaces_dir,
            item_id=consumer.id,
            run_id=f"asset-{item.id}",
            path=Path(workspace_path),
            branch_name=branch,
            resume_branch=bool(branch),
            gh_bin=cfg.app.github.gh_binary,
        )
        return ws, False
    if consumer.track is Track.SUPPORT:
        raise ContainerBuildError(
            f"support consumer {consumer.id} has no retained authoring workspace to build from"
        )
    if checkout is not None:
        return checkout(consumer), True
    return _branch_checkout(cfg, consumer), True


def make_head_asset_acquirer(
    cfg: FactoryConfig,
    transport: SSHTransport,
    *,
    db: FactoryDB | None = None,
    lease_manager: LeaseManager | None = None,
    builder: ContainerImageBuilder | None = None,
    checkout: Callable[[Item], IsolatedWorkspace] | None = None,
    org: str = DEFAULT_ORG,
) -> Callable[[Item, AssetCheckResult], Any]:
    """Download approved checkpoints, and build approved container images on a free node."""

    def _acquire(item: Item, info: AssetCheckResult) -> Any:
        evidence: list[dict[str, Any]] = []
        if info.needs_container_build:
            if db is None or lease_manager is None:
                raise ContainerBuildError(
                    "container builds need the factory database and lease manager"
                )
            image_builder = builder or ContainerImageBuilder(
                db=db,
                transport=transport,
                lease_manager=lease_manager,
                receipts_root=cfg.app.paths.receipts_dir,
                org=org,
                gh_bin=cfg.app.github.gh_binary,
            )
            consumer = item
            if item.kind is ItemKind.ASSET:
                asset_block = item.spec.get("asset") if isinstance(item.spec, dict) else {}
                consumer_id = str((asset_block or {}).get("consumer_item_id") or "")
                target = db.get_item(consumer_id) if consumer_id else None
                if target is None:
                    raise ContainerBuildError(
                        f"asset build card {item.id} names no live consumer item"
                    )
                consumer = target
            workspace, disposable = _consumer_build_workspace(
                cfg, item, consumer, checkout
            )
            try:
                for requirement in build_requirements(info, item):
                    spec = BuildSpec.from_requirement(requirement, org=org)
                    outcome = image_builder.build(
                        consumer,
                        spec,
                        source_dir=workspace.path,
                        workspace=workspace,
                        actor="asset-acquirer",
                    )
                    entry = {
                        "package": spec.package,
                        "tag": spec.tag,
                        "digest": outcome.digest,
                        "node": outcome.node_id,
                        "reused": outcome.reused,
                        "log_path": outcome.log_path,
                        "receipt_id": outcome.receipt_id,
                        "pinned_paths": list(outcome.pinned_paths),
                        "pin_commit": outcome.pin_commit,
                    }
                    evidence.append(entry)
                    db.append_event(
                        "item",
                        item.id,
                        "asset.container_build",
                        actor="asset-acquirer",
                        payload=entry,
                    )
            finally:
                if disposable:
                    workspace.cleanup()
        if not info.needs_download:
            return evidence
        if not item.model_repo.strip():
            raise AssetAcquisitionError("asset download approved but item has no model_repo")
        if db is not None:
            # The same receipt as the preprod seam: a replay returns the first
            # row, so the bytes are reserved exactly once per asset.
            storage_mod.admit_item(db, item, info, cfg=cfg, transport=transport)
        run_head_checkpoint_download(
            cfg, transport, item.model_repo, item.model_revision
        )
        return evidence

    return _acquire


# Consecutive daemon-restart requeues allowed before an item is gated instead.
RESTART_REQUEUE_LIMIT = 3

# Verified stale-lease reaping probes every node over SSH, so it runs on an
# interval instead of every scheduler tick; the unlaunched fast path in
# FactoryScheduler.expire_unused_leases still runs each tick.
STALE_LEASE_SWEEP_S = 300.0

# Support agent failures that are retried with backoff instead of consuming the
# operator inbox. The support episode guard (stage runs/cost) is the outer bound.
SUPPORT_TRANSIENT_ERRORS = frozenset(
    {
        "nonzero_exit",
        "schema_error",
        "timeout",
        "exec_error",
        "budget_exceeded",
        "omp_error",
        "empty_response",
    }
)


def count_free_nodes(db: FactoryDB) -> int:
    """Nodes that are reachable and hold no unreleased lease (gaps excepted)."""
    held = db.held_node_ids(time.time())
    return sum(
        1
        for node in db.list_nodes()
        if node.node_id not in held and node.health in {"healthy", "unknown"}
    )


class BackgroundLoops:
    """Scheduler, maintenance, and fleet-probe threads that outlive any one transport."""

    def __init__(
        self,
        *,
        scheduler_tick: Callable[[], Any] | None,
        maintenance_fn: Callable[[], Any] | None,
        prober: Callable[[], Any] | None,
        db: FactoryDB | None = None,
        scheduler_interval_s: float = 0.0,
        probe_interval_s: float = 0.0,
        health_fn: Callable[[], Any] | None = None,
        scheduled_fn: Callable[[], Any] | None = None,
        snapshot_fn: Callable[[], Any] | None = None,
    ) -> None:
        self.scheduler_tick = scheduler_tick
        self.maintenance_fn = maintenance_fn
        self.prober = prober
        self.health_fn = health_fn
        self.scheduled_fn = scheduled_fn
        self.snapshot_fn = snapshot_fn
        self.db = db
        self.scheduler_interval_s = float(scheduler_interval_s)
        self.probe_interval_s = float(probe_interval_s)
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        """Start each configured loop once; a second call while running adds nothing."""
        if self._threads:
            return
        self._stop_event.clear()
        if self.scheduler_interval_s > 0.0 and self.scheduler_tick is not None:
            self._threads.append(self._start_thread("autofactory-scheduler", self._scheduler_loop))
        if self.probe_interval_s > 0.0 and self.prober is not None:
            self._threads.append(self._start_thread("autofactory-prober", self._probe_loop))

    def _start_thread(self, name: str, target: Callable[[], None]) -> threading.Thread:
        thread = threading.Thread(target=target, name=name, daemon=True)
        thread.start()
        return thread

    def _scheduler_loop(self) -> None:
        logger = logging.getLogger(__name__)
        last_fd_warning = 0.0
        try:
            while not self._stop_event.wait(self.scheduler_interval_s):
                if self.scheduler_tick is not None:
                    try:
                        self.scheduler_tick()
                    except Exception:
                        logger.exception("scheduler tick failed")
                if self.maintenance_fn is not None:
                    try:
                        self.maintenance_fn()
                    except Exception:
                        logger.exception("scheduler maintenance failed")
                if self.scheduled_fn is not None:
                    try:
                        self.scheduled_fn()
                    except Exception:
                        logger.exception("scheduled task pass failed")
                if self.health_fn is not None:
                    try:
                        self.health_fn()
                    except Exception:
                        logger.exception("stall supervision failed")
                if self.snapshot_fn is not None:
                    try:
                        self.snapshot_fn()
                    except Exception:
                        logger.exception("board snapshot refresh failed")
                now = time.monotonic()
                open_fds = open_fd_count()
                soft = fd_soft_limit()
                threshold = min(1024, int(soft * 0.8)) if soft > 0 else 1024
                if 0 <= open_fds and open_fds >= threshold and now - last_fd_warning >= 300.0:
                    logger.warning(
                        "descriptor pressure: open_fds=%s fd_soft_limit=%s", open_fds, soft
                    )
                    last_fd_warning = now
        finally:
            self._close_thread_connection()

    def _probe_loop(self) -> None:
        logger = logging.getLogger(__name__)
        try:
            while not self._stop_event.wait(self.probe_interval_s):
                if self.prober is not None:
                    try:
                        self.prober()
                    except Exception:
                        logger.exception("fleet probe failed")
        finally:
            self._close_thread_connection()

    def _close_thread_connection(self) -> None:
        if self.db is not None:
            try:
                self.db.close_thread_connection()
            except Exception:  # noqa: BLE001 - loop shutdown must not raise
                pass

    def stop(self) -> None:
        self._stop_event.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads.clear()


def _logs_url(cfg: Any) -> str:
    host = cfg.app.logs.host
    if host in {"127.0.0.1", "localhost"}:
        host = "127.0.0.1"
    elif ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{cfg.app.logs.port}"


def empty_health_snapshot() -> dict[str, Any]:
    """A full-shape health placeholder for a cache that was never published.

    Every key ``/api/health`` and ``/api/status`` index is present so a cold
    read cannot raise before the first background supervision tick.
    """
    return {
        "generated_at": None,
        "now": None,
        "scheduler_paused": False,
        "budget_stopped": False,
        "deploy_pending": False,
        "free_nodes": None,
        "factory_blocked": "",
        "deploy": None,
        "update_pending": {},
        "unhealthy": False,
        "banner": "health snapshot not yet computed",
        "stalled_runs": [],
        "silent_runs": [],
        "starved_items": [],
        "not_yet_admitted_items": [],
        "parked_items": [],
        "awaiting_without_owner_gate": [],
        "duplicate_pending_gates": [],
        "stage_without_consumer": [],
        "waiting_on_deploy": [],
        "production_waiting_on_delegation": [],
        "reservations": [],
        "blocking": [],
        "queue": {
            "support_depth": 0,
            "support_alert_depth": 0,
            "depth_alert": False,
            "support_oldest_wait_s": 0,
            "production_depth": 0,
            "not_yet_admitted_depth": 0,
        },
        "waiting_items": [],
        "items": [],
        "dag_unreachable": [],
        "dag_dead_ends": [],
        "stuck_gates": [],
        "recent_actions": [],
        "scheduler_limits": None,
        "worktree": {"state": "unknown", "count": 0},
    }


@dataclass
class FactoryRuntime:
    """Owns the worker pool and every stage handler registered on the scheduler."""

    cfg: FactoryConfig
    db: FactoryDB
    transport: SSHTransport
    lease_manager: LeaseManager
    omp: OmpRunner
    executor: ArmExecutor
    scheduler: FactoryScheduler = field(init=False)
    _pool: ThreadPoolExecutor = field(init=False)
    _background: BackgroundLoops = field(init=False)
    _scheduled: ScheduledTaskRunner = field(init=False)
    _started_at: float = field(init=False, default=0.0)
    _inflight: set[str] = field(init=False, default_factory=set)
    _lock: threading.Lock = field(init=False, default_factory=threading.Lock)
    _stopping: threading.Event = field(init=False, default_factory=threading.Event)
    _last_discovery: float = field(init=False, default=0.0)
    _last_lease_sweep: float = field(init=False, default=0.0)
    _startup_wait_sweep: dict[str, Any] = field(init=False, default_factory=dict)
    # Request-path health cache: the last snapshot the background supervisor
    # published; plain reads serve it as-is and ``?fresh=1`` forces a sweep.
    _health_lock: threading.Lock = field(init=False, default_factory=threading.Lock)
    _health_sweep: threading.Event | None = field(init=False, default=None)
    _health_error: BaseException | None = field(init=False, default=None)
    _health_snap: dict[str, Any] | None = field(init=False, default=None)
    _health_computed_wall: float = field(init=False, default=0.0)
    _health_computed_mono: float = field(init=False, default=0.0)
    # Tick-driven board snapshot builder, set by the ASGI entrypoint.
    _board_builder: Callable[[], Any] | None = field(init=False, default=None)
    roles_store: RolesStore = field(init=False)
    stage_policies: StagePolicyStore = field(init=False)
    budget_store: BudgetStore = field(init=False)
    _last_budget_revision: int = field(init=False, default=-1)

    def __post_init__(self) -> None:
        self._started_at = time.time()
        # One live store shared by the runner (per-command resolution) and the
        # API (the roles page); the file needs no restart to take effect.
        self.roles_store = RolesStore(
            Path(self.cfg.app.paths.state_dir) / ROLE_FILE_NAME,
            omp=getattr(self.cfg.app, "omp", None),
        )
        if isinstance(self.omp, OmpRunner):
            self.omp.roles_store = self.roles_store
        max_runs = self.cfg.app.scheduler.max_parallel_runs
        # One live budget document: the brake, every level row and the caps.
        # The runner resolves per-turn ceilings from it, the scheduler reads the
        # brake, and every write re-materialises inherited cards.
        state_dir = Path(self.cfg.app.paths.state_dir)
        budget_cfg = getattr(self.cfg.app, "budget", None)
        budget_file = str(getattr(budget_cfg, "file", "") or "")
        budget_path = (
            Path(budget_file).expanduser()
            if budget_file
            else state_dir / BUDGET_FILE_NAME
        )
        if budget_file and not budget_path.is_absolute():
            budget_path = state_dir / budget_path
        self.budget_store = BudgetStore(
            budget_path,
            cfg=self.cfg.app,
            state_dir=state_dir,
            max_cap=self._budget_cap(),
            audit=self._audit_budget,
            on_write=self._budget_written,
        )
        self.db.item_budget_provider = self._item_budget_defaults
        if isinstance(self.omp, OmpRunner):
            self.omp.budget_store = self.budget_store
        try:
            budgets_mod.migrate_cards(self.db, self.budget_store, actor="startup")
            budgets_mod.apply_levels(self.db, self.budget_store, actor="startup")
            # Only a successful push-down marks the revision applied; a failure
            # leaves it at -1 so the first maintenance tick retries it.
            self._last_budget_revision = self.budget_store.revision()
        except Exception:  # noqa: BLE001 - a budget pass must never stop the daemon
            logging.getLogger(__name__).exception(
                "budget migration failed; the next tick retries the push-down"
            )
        # Threads are created lazily; the ceiling lets a live global raise apply
        # without a restart while the scheduler still enforces the effective cap.
        # Test shims may omit pool_capacity; they keep the legacy ceiling.
        self._pool_capacity = max(
            max_runs, int(getattr(self.cfg.app.scheduler, "pool_capacity", MAX_LIMIT))
        )
        self._pool = ThreadPoolExecutor(
            max_workers=self._pool_capacity, thread_name_prefix="autofactory-stage"
        )
        self._last_discovery = time.time()
        handlers = {
            Stage.FIT_ASSESSMENT: self._async(self.handle_fit),
            Stage.PRE_PRODUCTION: self._async(self.handle_preprod),
            Stage.PERFORMANCE_ASSESSMENT: self._async(self.handle_perf),
            Stage.INCLUSION_ASSESSMENT: self._async(self.handle_inclusion),
            Stage.ASSET_ACQUISITION: self._async(self.handle_asset),
        }
        support_dispatch = bool(
            getattr(self.cfg.app.scheduler, "support_dispatch", True)
        )
        # Merge jobs live on the support track's backlog and must dispatch even
        # when general support dispatch is off, so backlog is always registered;
        # with the switch off the scheduler keeps only merge jobs on that track.
        support_stages = (
            SUPPORT_DISPATCH_STAGES if support_dispatch else (Stage.BACKLOG,)
        )
        support_handlers = {
            stage: self._async(self.handle_support) for stage in support_stages
        }
        scheduler_cfg = self.cfg.app.scheduler
        github_cfg = getattr(self.cfg.app, "github", None)
        gates_cfg = getattr(self.cfg.app, "gates", None)
        self._autonomy_store = AutonomyStore(
            Path(self.cfg.app.paths.state_dir) / GATE_AUTONOMY_FILE_NAME,
            defaults=getattr(gates_cfg, "auto_approve", None) or default_auto_approve(),
        )
        self.stage_policies = StagePolicyStore(
            Path(self.cfg.app.paths.state_dir) / STAGE_POLICY_FILE_NAME,
            audit=self._audit_stage_policy,
        )
        self._seed_stage_policies()
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers=handlers,
            available_nodes_fn=lambda: count_free_nodes(self.db),
            dispatch_slots_fn=self.free_slots,
            initially_paused=True,
            support_handlers=support_handlers,
            support_dispatch=support_dispatch,
            support_max_attempts=getattr(scheduler_cfg, "support_max_attempts", 3),
            merge_lane_cap=getattr(scheduler_cfg, "merge_lane_cap", None),
            merge_queue_fill=bool(getattr(scheduler_cfg, "merge_queue_fill", True)),
            merge_queue_depth=int(getattr(scheduler_cfg, "merge_queue_depth", 20)),
            merge_batch=getattr(scheduler_cfg, "merge_batch", None),
            queue_starve_s=getattr(scheduler_cfg, "queue_starve_s", 900.0),
            deferral_cooldown_s=getattr(scheduler_cfg, "deferral_cooldown_s", 60.0),
            pr_list_fn=lambda: list_open_pull_requests(
                gh_bin=str(getattr(github_cfg, "gh_binary", "") or ""),
                repo_dir=Path(self.cfg.app.paths.repo_dir),
            ),
            pr_repo_dir=Path(self.cfg.app.paths.repo_dir),
            pr_gh_bin=str(getattr(github_cfg, "gh_binary", "") or ""),
            repo_dir=Path(self.cfg.app.paths.repo_dir),
            recipe_validator=lambda rel: run_recipe_validate(
                str(getattr(self.cfg.app.sparkrun, "binary", "sparkrun") or "sparkrun"),
                Path(self.cfg.app.paths.repo_dir),
                rel,
            )[0],
            state_path=Path(self.cfg.app.paths.state_dir) / "scheduler-state.json",
            deploy_pending_path=Path(self.cfg.app.paths.state_dir)
            / DEPLOY_PENDING_FILE_NAME,
            lease_manager=self.lease_manager,
            caps_view=CapsView(
                self.budget_store,
                default_global_total=max_runs,
                # Legacy pair seeds the default support track cap once.
                default_support_cap=max(
                    1, int(getattr(scheduler_cfg, "support_max_runs", 1))
                )
                + max(0, int(getattr(scheduler_cfg, "support_overflow_runs", 1))),
                default_merge_lane_cap=getattr(scheduler_cfg, "merge_lane_cap", None),
                max_cap=self._pool_capacity,
            ),
            autonomy_store=self._autonomy_store,
            spend_store=self.budget_store,
            track_policies=self.stage_policies.policies,
            repin_limits=getattr(scheduler_cfg, "repin", None),
            retest_allowance_fn=lambda: int(
                self.budget_store.retest_allowance()["value"]
            ),
            repair_batch=getattr(scheduler_cfg, "repair_batch", None),
            intake_repo_dir=Path(self.cfg.app.paths.repo_dir),
            intake_usable_nodes=sum(
                1 for node in self.cfg.fleet.nodes if not node.memory_risky_exclude
            ),
        )
        # The stage handlers hold only the DB: read the live switch document and
        # spend budget here so an enabled class resolves a gate at creation.
        self.db.gate_creation_policy = self._creation_policy
        repo_dir = Path(self.cfg.app.paths.repo_dir)
        state_dir = Path(self.cfg.app.paths.state_dir)
        remote = str(getattr(github_cfg, "remote", "origin") or "origin")
        base_branch = str(getattr(github_cfg, "base_branch", "main") or "main")
        self.scheduled_context = ScheduledContext(
            db=self.db,
            state_dir=state_dir,
            repo_dir=repo_dir,
            remote=remote,
            base_branch=base_branch,
            deployed_head=code_identity(),
            origin_tip=lambda: remote_branch_tip(repo_dir, remote, base_branch),
            worktree=lambda: health.worktree_status(repo_dir),
            discovery=lambda: self.maybe_scheduled_discovery(force=True),
            omp=self.omp,
            budget_store=self.budget_store,
            clock=time.time,
            started_at=self._started_at,
            gc=getattr(self.cfg.app, "gc", GcConfig()),
            schedules=dict(getattr(scheduler_cfg, "tasks", {}) or {}),
            time_zone=str(getattr(scheduler_cfg, "time_zone", "America/Detroit")),
            repo_sync=getattr(self.cfg.app, "repo_sync", RepoSyncConfig()),
            registry_sync=getattr(
                self.cfg.app, "registry_sync", RegistrySyncConfig()
            ),
            paused=lambda: self.scheduler.paused,
            self_deploy=getattr(scheduler_cfg, "self_deploy", SelfDeployConfig()),
            gh_bin=str(getattr(github_cfg, "gh_binary", "gh") or "gh"),
            cfg=self.cfg,
            transport=self.transport,
            reclaim_runner=self.run_reclaim_pass,
        )
        self._scheduled = ScheduledTaskRunner(self.db, self.scheduled_context)
        seeded = self._scheduled.ensure_seeded()
        if seeded:
            logging.getLogger(__name__).info(
                "seeded scheduled task(s): %s", ", ".join(seeded)
            )
        self._background = BackgroundLoops(
            scheduler_tick=self.scheduler.tick,
            # The scheduled `discovery` task is the sole Discovery driver; the
            # interval hook runs only the budget push-down.
            maintenance_fn=self._budget_maintenance,
            prober=self.probe,
            db=self.db,
            health_fn=self.supervise_stalls,
            scheduled_fn=self._scheduled.pass_due,
            snapshot_fn=self.refresh_board_snapshot,
        )

    def _budget_cap(self) -> int:
        scheduler = getattr(self.cfg.app, "scheduler", None)
        return max(
            int(getattr(scheduler, "max_parallel_runs", MAX_LIMIT) or MAX_LIMIT),
            int(getattr(scheduler, "pool_capacity", MAX_LIMIT) or MAX_LIMIT),
        )

    def _audit_budget(self, event: str, payload: dict[str, Any]) -> None:
        actor = str(payload.get("actor") or "runtime")
        self.db.append_event("budget", "document", event, actor=actor, payload=payload)

    def _audit_stage_policy(self, event: str, actor: str, payload: dict[str, Any]) -> None:
        self.db.append_event("stage_policies", "document", event, actor=actor, payload=payload)

    def _seed_stage_policies(self) -> None:
        """Create the policy file once, then migrate the legacy intake table into it.

        The re-pin switch is seeded from the resolved autonomy class at first
        creation only; afterwards the class is audit-only and the store is the
        live authority. A legacy ``[scheduler.intake]`` table is split by kind
        and removed from config.toml, guarded by a one-time marker.
        """
        scheduler_cfg = self.cfg.app.scheduler
        enabled = True
        try:
            enabled = bool(self._autonomy_store.resolve_classes().get(repin.REPIN_CLASS, True))
        except Exception:  # noqa: BLE001 - an unreadable class keeps the fresh-install default
            enabled = True
        seed = TrackPolicies(
            intake_new=IntakePolicy(),
            intake_repin=RepinPolicy(
                enabled=enabled,
                limits=getattr(scheduler_cfg, "repin", None) or DEFAULT_REPIN_LIMITS,
            ),
        )
        self.stage_policies.ensure_seed(policy_document(seed), actor="startup")
        legacy = getattr(scheduler_cfg, "legacy_intake", None)
        if legacy is not None:
            self._migrate_legacy_intake(legacy, seed)

    def _migrate_legacy_intake(self, legacy: IntakePolicy, seed: TrackPolicies) -> None:
        log = logging.getLogger(__name__)
        marker = Path(self.cfg.app.paths.state_dir) / STAGE_POLICY_MARKER_FILE_NAME
        if marker.exists():
            log.warning(
                "config.toml still carries [scheduler.intake], but the stage-policy "
                "migration already ran; the table is ignored"
            )
            return
        migrated = split_legacy_intake(legacy, seed)
        before = self.stage_policies.report()["policies"]
        after = policy_document(migrated)
        self.stage_policies.write(after, actor="startup:migration")
        self.db.append_event(
            "stage_policies",
            "document",
            "stage_policies.migrated",
            actor="startup:migration",
            payload={"before": before, "after": after},
        )
        removed = remove_config_section(Path(self.cfg.app.source_path), "scheduler.intake")
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps(
                {
                    "at": utc_now_iso(),
                    "config": str(self.cfg.app.source_path),
                    "removed": removed,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        log.info(
            "migrated [scheduler.intake] into %s (%s)",
            self.stage_policies.path,
            "removed from config.toml" if removed else "section already absent",
        )


    def _item_budget_defaults(self, track: str) -> dict[str, Any]:
        """A new card's pair and the level that supplied it, read live."""
        return self.budget_store.card_default(track)

    def _budget_written(self, document: dict[str, Any]) -> None:
        """Push a saved document down to every inherited card."""
        budgets_mod.apply_levels(self.db, self.budget_store)
        self._last_budget_revision = int(document.get("revision") or 0)

    def _budget_maintenance(self) -> None:
        """Once per tick: re-materialise inherited cards when the revision moved.

        The revision is marked applied only after the push-down succeeds, so a
        failed pass is recorded and retried on the next tick instead of lost.
        """
        revision = self.budget_store.revision()
        if revision == self._last_budget_revision:
            return
        try:
            budgets_mod.apply_levels(self.db, self.budget_store)
        except Exception as exc:  # noqa: BLE001 - recorded, then retried next tick
            detail = f"{type(exc).__name__}: {exc}"[:500]
            logging.getLogger(__name__).exception(
                "budget push-down failed at revision %s; retrying next tick", revision
            )
            try:
                self._audit_budget(
                    "budget.pushdown_failed",
                    {"revision": revision, "error": detail},
                )
            except Exception:  # noqa: BLE001 - the retry matters more than the audit
                pass
            return
        self._last_budget_revision = revision

    def run_reclaim_pass(self, dry_run: bool = False) -> dict[str, Any]:
        """Reclaim artifacts a shipped re-pin superseded; ``dry_run`` deletes nothing."""
        from . import reclaim as reclaim_mod

        gc_cfg = getattr(self.cfg.app, "gc", None)
        grace = float(getattr(gc_cfg, "reclaim_grace_hours", reclaim_mod.GRACE_HOURS))
        return reclaim_mod.run_pass(
            self.db,
            cfg=self.cfg,
            transport=self.transport,
            repo_dir=Path(self.cfg.app.paths.repo_dir),
            receipts_root=Path(self.cfg.app.paths.state_dir) / "receipts",
            dry_run=bool(dry_run),
            grace_hours=grace,
        )

    # ---- construction ----
    @classmethod
    def from_config(cls, cfg: FactoryConfig, db: FactoryDB) -> "FactoryRuntime":
        db.self_repair_limit = cfg.app.gates.technical_max_self_repairs
        db.technical_self_resolve = cfg.app.gates.technical_self_resolve
        db.technical_park_on_exhaustion = cfg.app.gates.technical_park_on_exhaustion
        transport = SSHClient(cfg.fleet)
        lm = LeaseManager(db, cfg.fleet, transport=transport)
        executor = ArmExecutor(
            cfg.fleet, transport, sparkrun_bin=cfg.app.sparkrun.binary, lease_manager=lm
        )
        return cls(
            cfg=cfg,
            db=db,
            transport=transport,
            lease_manager=lm,
            omp=build_omp_runner(cfg),
            executor=executor,
        )

    # ---- dispatch plumbing ----
    def free_slots(self) -> int:
        # Pool capacity only; the scheduler enforces the resolved global cap.
        with self._lock:
            return max(0, self._pool_capacity - len(self._inflight))

    def _async(
        self, fn: Callable[[Item], Any], *, dispatch: bool = True
    ) -> Callable[[Item], None]:
        def _submit(item: Item) -> None:
            with self._lock:
                self._inflight.add(item.id)
            self._pool.submit(self._run_guarded, fn, item, dispatch)

        return _submit

    def _admit_stage_dispatch(self, item: Item) -> None:
        """Refuse a stage turn while the scheduler is paused; records the request."""
        if not self.scheduler.paused:
            return
        source = f"handler:{item.stage.value}"
        record_refused_dispatch(self.db, item, source=source, actor="runtime")
        raise DispatchPaused(
            f"scheduler paused; refusing {item.stage.value} dispatch ({source})"
        )

    def _run_guarded(
        self, fn: Callable[[Item], Any], item: Item, dispatched: bool = False
    ) -> None:
        result: Any = None
        refused = False
        turn_run_before = self.db.latest_stage_run_id(item.id)
        try:
            if dispatched and self.scheduler.paused:
                # The scheduler admitted this turn before the pause; the run
                # never started, so put it back rather than create a stage run.
                refuse_paused_dispatch(self.db, item, source="pool", actor="runtime")
                refused = True
                return
            result = fn(item)
        except DispatchPaused:
            # The handler's own admission gate recorded the refusal.
            requeue_refused_dispatch(
                self.db, item, source=f"handler:{item.stage.value}", actor="runtime"
            )
            refused = True
            return
        except ConflictError as exc:
            current = self.db.get_item(item.id)
            if current is not None and current.version > item.version:
                # A newer dispatch advanced the item while this turn ran. Its result
                # is stale: settling it would preempt the live run and its lease.
                logging.getLogger(__name__).warning(
                    "stale %s turn for item %s: dispatched at v%s, item is now v%s; dropping result",
                    item.stage.value,
                    item.id,
                    item.version,
                    current.version,
                )
                result = _StageFailure(
                    error=(
                        f"stale turn: item advanced v{item.version} -> v{current.version} "
                        f"while {item.stage.value} ran"
                    ),
                    error_class="stale_turn",
                    detail=traceback.format_exc()[-2000:],
                    exec_status="stale",
                    stale=True,
                    origin_run_id=self._turn_origin_run(item.id, turn_run_before, current),
                )
            else:
                logging.getLogger(__name__).exception(
                    "unhandled %s in %s for item %s",
                    type(exc).__name__,
                    item.stage.value,
                    item.id,
                )
                result = _StageFailure(
                    error=f"{type(exc).__name__}: {exc}",
                    error_class=type(exc).__name__,
                    detail=traceback.format_exc()[-2000:],
                    exec_status="exception",
                )
        except Exception as exc:
            emfile = (
                isinstance(exc, OSError) and exc.errno in (errno.EMFILE, errno.ENFILE)
            ) or (
                isinstance(exc, sqlite3.OperationalError)
                and "unable to open database file" in str(exc).lower()
            )
            logging.getLogger(__name__).exception(
                "unhandled %s in %s for item %s%s",
                type(exc).__name__,
                item.stage.value,
                item.id,
                " (daemon file-descriptor exhaustion)" if emfile else "",
            )
            result = _StageFailure(
                error=(
                    f"emfile: {type(exc).__name__}: {exc}"
                    if emfile
                    else f"{type(exc).__name__}: {exc}"
                ),
                error_class="emfile" if emfile else type(exc).__name__,
                detail=traceback.format_exc()[-2000:],
                exec_status="exception",
            )
        finally:
            try:
                if not refused:
                    self._settle(item, result)
            finally:
                with self._lock:
                    self._inflight.discard(item.id)
                self.db.close_thread_connection()

    def _settle_item_budget(self, item: Item) -> None:
        """Settle one item-budget overage; never fatal, never an owner gate.

        Runs from ``_settle`` on the stage transition, so the item's new stage and
        the run ledger it just wrote are the basis. The allowance is the card's
        own ``spec.budget.allowed_h/allowed_usd`` plus granted extensions; the
        ceiling adds one pass of the track's declared step budgets (the levels
        document). Inside the ceiling the allowance is extended automatically;
        past it the item retires with a recorded verdict. The answered measurement
        in ``spec.budget`` stops a repeat until a later turn spends or runs past
        the previous answer.
        """
        if (
            item.status is not ItemStatus.QUEUED
            or item.stage in (Stage.DONE, Stage.RETIRED)
            or item.kind is ItemKind.MERGE_PR
        ):
            return
        try:
            overage = estimates.budget_overage(
                self.db, item, store=self.budget_store
            )
            if overage is None:
                return
            gates.settle_budget_overage(
                self.db, item, overage, store=self.budget_store, actor="runtime"
            )
        except Exception:  # noqa: BLE001 - the budget check must never stop settling
            logging.getLogger(__name__).exception(
                "could not settle the item budget for %s", item.id
            )

    def _turn_origin_run(self, item_id: str, previous: str, current: Item) -> str:
        """The stage run this turn created, if the handler made one itself.

        A run started at or after the item's latest version advance cannot be
        this turn's: that advance was either a spec write or a newer dispatch,
        and a newer dispatch's run starts after its transition.
        """
        runs = self.db.list_stage_runs(item_id=item_id)
        if previous:
            ids = [run.id for run in runs]
            index = ids.index(previous) if previous in ids else -1
            candidates = runs[index + 1 :] if index >= 0 else []
        else:
            candidates = runs
        if not candidates:
            return ""
        candidate = candidates[0]
        if candidate.started_at >= current.updated_at:
            return ""
        return candidate.id

    def _newer_run_owns(self, item: Item, origin_run_id: str) -> bool:
        """True when a stage run newer than this turn's owns the item."""
        runs = self.db.list_stage_runs(item_id=item.id)
        if origin_run_id:
            for index, run in enumerate(runs):
                if run.id == origin_run_id:
                    return index + 1 < len(runs)
            # The result names an execution id rather than a stage-run id: fall
            # through to the open-run test instead of dropping a result this
            # turn may own.
        # Any run still open and started at or after this turn's dispatch
        # belongs to a newer dispatch.
        return any(
            not run.finished_at and run.started_at >= item.updated_at for run in runs
        )

    def _settle_stale_turn(self, item: Item, result: Any) -> None:
        """Drop a stale result only when a live newer owner exists; else requeue."""
        current = self.db.get_item(item.id)
        execution = getattr(result, "execution", None)
        origin_run_id = parent_run_id(
            str(
                getattr(result, "origin_run_id", "")
                or getattr(execution, "run_id", "")
                or ""
            )
        )
        if current is None:
            return
        if current.status is not ItemStatus.RUNNING or current.stage is not item.stage:
            self._drop_stale_result(item, "the item moved past the dispatched stage")
            return
        if self._newer_run_owns(item, origin_run_id):
            self._drop_stale_result(item, "a newer stage run owns the item")
            return
        gates = [
            gate
            for gate in self.db.list_gates(item_id=item.id)
            if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
        ]
        if gates:
            self._drop_stale_result(item, f"pending gate {gates[0].id} holds the item")
            return
        leases = [
            lease for lease in self.db.list_active_leases() if lease.item_id == item.id
        ]
        if leases:
            self._drop_stale_result(item, f"active lease {leases[0].id} holds the item")
            return
        try:
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_stage=item.stage,
                expected_status=ItemStatus.RUNNING,
                expected_version=current.version,
                updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
                actor="runtime",
                reason=(
                    f"stale {item.stage.value} turn requeued: item advanced "
                    f"v{item.version} -> v{current.version} without a newer dispatch"
                )[:300],
            )
        except (ConflictError, InvalidTransitionError):
            self._drop_stale_result(item, "the item changed while settling the stale turn")
            return
        self.db.append_event(
            "item",
            item.id,
            "item.stale_turn_requeued",
            actor="runtime",
            payload={
                "stage": item.stage.value,
                "dispatched_version": item.version,
                "current_version": current.version,
                "origin_run_id": origin_run_id,
            },
        )

    def _drop_stale_result(self, item: Item, why: str) -> None:
        logging.getLogger(__name__).warning(
            "dropping stale result for item %s in %s (dispatched at v%s): %s",
            item.id,
            item.stage.value,
            item.version,
            why,
        )

    def _settle(self, item: Item, result: Any) -> None:
        """No item may stay ``running`` after its handler returns."""
        if bool(getattr(result, "stale", False)):
            # A version advance alone is not a newer dispatch: an operator spec
            # write bumps it mid-turn. Only a live newer owner may absorb the
            # result; otherwise the item is requeued rather than stranded running.
            self._settle_stale_turn(item, result)
            return
        if str(getattr(result, "exec_status", "") or "") == "superseded" or str(
            getattr(result, "error_class", "") or ""
        ) == "superseded_turn":
            # A stage pass for a run the item has moved past: its result belongs
            # to that run, never to whichever stage run now owns the item.
            self.db.append_event(
                "item",
                item.id,
                "item.turn_superseded",
                actor="runtime",
                payload={
                    "detail": str(
                        getattr(result, "detail", "") or getattr(result, "error", "") or ""
                    )[:2000],
                },
            )
            return
        current = self.db.get_item(item.id)
        execution = getattr(result, "execution", None)
        origin_run_id = parent_run_id(
            str(getattr(result, "origin_run_id", "") or getattr(execution, "run_id", "") or "")
        )
        if current is None or current.status is not ItemStatus.RUNNING:
            if (
                current is not None
                and bool(getattr(result, "ok", False))
                and str(getattr(result, "exec_status", "") or "")
                not in {"paused", "deferred"}
                and not bool(getattr(result, "deferred", False))
            ):
                # A completed stage starts a fresh troubleshooting episode: its
                # attempt/deadline counters must not carry into the next failure.
                self.db.append_event(
                    "item",
                    item.id,
                    "troubleshooting.episode_reset",
                    actor="runtime",
                    payload={"reason": "stage succeeded", "stage": current.stage.value},
                )
            if current is not None:
                # The stage transition just happened: this is the one place that
                # sees the new item and the run ledger the envelope is built from.
                self._settle_item_budget(current)
            return
        if origin_run_id and self.db.latest_stage_run_id(item.id) != origin_run_id:
            # A result produced for a run the item has left (requeued and
            # re-dispatched meanwhile) must not touch whichever run owns it now.
            self._note_stale_origin(item.id, origin_run_id, where="settle")
            return
        if bool(getattr(result, "deferred", False)):
            # The same wait must not write a fresh version every tick: note the
            # fingerprint (reason + held blockers) and let the scheduler's
            # cooldown hold the item instead of re-dispatching it.
            detail = str(getattr(result, "error", "") or "")[:280]
            self.db.note_deferral(
                item.id, item.stage.value, detail, self.db.active_blocker_nodes()
            )
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="runtime",
                reason=f"deferred: {detail}"[:300],
            )
            return
        if str(getattr(result, "exec_status", "") or "") == "paused":
            # The scheduler paused mid-turn; the in-stage path normally requeues
            # already, but never let a pause land as a failure or an approval card.
            requeue_paused_item(self.db, current, actor="runtime")
            return
        if self._stopping.is_set():
            # A turn killed by this daemon's own shutdown is not the item's failure.
            self._reclaim_interrupted_turn(current)
            return
        error = str(getattr(result, "error", "") or "stage returned without a transition")
        logging.getLogger(__name__).warning(
            "stage did not complete for item %s: %s", current.id, error
        )
        if str(getattr(result, "error_class", "") or "") == "emfile":
            logging.getLogger(__name__).error(
                "daemon file-descriptor exhaustion in %s for item %s (open_fds=%s, fd_soft_limit=%s)",
                current.stage.value,
                current.id,
                open_fd_count(),
                fd_soft_limit(),
            )
            self._open_gate_safely(
                current,
                GateType.FAILURE_TRIAGE,
                f"{current.stage.value} aborted by daemon file-descriptor exhaustion: {error}"[:300],
                {
                    "stage": current.stage.value,
                    "error": error[:2000],
                    "error_class": "emfile",
                    "unknown_exception": True,
                    "open_fds": open_fd_count(),
                    "fd_soft_limit": fd_soft_limit(),
                },
            )
            return
        if current.track is not Track.PRODUCTION:
            cause = escalation_evidence.interruption_cause(
                str(getattr(result, "error_class", "") or ""),
                detail=str(getattr(result, "detail", "") or getattr(result, "error", "") or ""),
            )
            if cause:
                # Force majeure, not the item's failure: requeue free, never
                # consume the attempt budget and never open a tier-3 card.
                self._interrupt_item(current, cause, str(getattr(result, "detail", "") or error))
                return
            if self._support_operator_gate(current, result):
                return
            if self._support_transient_failure(result):
                self._retry_support_transient(current, result)
                return
            self._begin_troubleshooting(current, result, origin_run_id=origin_run_id)
            return
        self._begin_troubleshooting(current, result, origin_run_id=origin_run_id)

    @staticmethod
    def _support_transient_failure(result: Any) -> bool:
        error_class = str(getattr(result, "error_class", "") or "").strip()
        if error_class in SUPPORT_TRANSIENT_ERRORS:
            return True
        detail = str(getattr(result, "detail", "") or getattr(result, "error", "") or "").lstrip()
        return detail.startswith('{"type":"session"') or '"type":"session"' in detail[:2000]

    def begin_shutdown(self) -> None:
        """Flag this daemon as stopping so in-flight turns are reclaimed, not failed."""
        self._stopping.set()

    def _origin_is_current(self, item_id: str, origin_run_id: str) -> bool:
        """A pass created for one stage run must stop acting once the item moves on."""
        if not origin_run_id:
            return True
        current = self.db.get_item(item_id)
        if current is None or current.status not in (
            ItemStatus.RUNNING,
            ItemStatus.TROUBLESHOOTING,
        ):
            return False
        return self.db.latest_stage_run_id(item_id) == parent_run_id(origin_run_id)

    def _note_stale_origin(self, item_id: str, origin_run_id: str, *, where: str) -> None:
        self.db.append_event(
            "item",
            item_id,
            "item.turn_superseded",
            actor="runtime",
            payload={
                "origin_run_id": origin_run_id,
                "current_run_id": self.db.latest_stage_run_id(item_id),
                "where": where,
            },
        )

    def _reclaim_interrupted_turn(self, item: Item) -> None:
        """Return an item whose turn this shutdown killed to the queue without a gate."""
        current = self.db.get_item(item.id) or item
        if current.status not in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
            return
        try:
            self.db.transition_item(
                current.id,
                to_status=ItemStatus.QUEUED,
                expected_status=current.status,
                updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
                actor="runtime",
                reason=f"daemon shutdown interrupted the in-flight turn in {current.stage.value}"[:300],
            )
        except Exception:  # noqa: BLE001 - startup recovery still requeues it
            logging.getLogger(__name__).exception(
                "could not reclaim %s for daemon shutdown", current.id
            )
            return
        self.db.append_event(
            "item",
            current.id,
            "support.reclaimed" if current.track is not Track.PRODUCTION else "item.requeued",
            actor="runtime",
            payload={
                "reason": "daemon shutdown",
                "stage": current.stage.value,
                "prior_status": current.status.value,
            },
        )

    def _interrupt_item(self, item: Item, cause: str, detail: str) -> None:
        """A force-majeure kill is not an attempt: requeue free, retry_count untouched."""
        current = self.db.get_item(item.id) or item
        if current.status not in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
            return
        escalation_evidence.record_interruption(
            self.db,
            current,
            {"cause": cause, "key_line": detail[:200]},
            actor="runtime",
        )
        backoff = 0.0
        if cause == "environment_preflight":
            # A deterministic preflight fault fails again in seconds, so a free
            # requeue must not re-arm at once: back off by the retry ladder
            # (budget untouched) instead of burning a node lease per cycle.
            prior = [
                event
                for event in self._episode_events(item.id)
                if event.event_type == "item.transitioned"
                and str(event.payload.get("reason") or "").startswith(
                    "interrupted (environment_preflight)"
                )
            ]
            ladder = tuple(
                getattr(self.cfg.app.scheduler, "retry_backoff_s", (60.0, 300.0, 900.0))
            ) or (60.0,)
            backoff = float(ladder[min(len(prior), len(ladder) - 1)])
        try:
            self.db.transition_item(
                current.id,
                to_status=ItemStatus.QUEUED,
                expected_status=current.status,
                updates={"last_error_sig": "", "next_retry_at": time.time() + backoff},
                actor="runtime",
                reason=(
                    f"interrupted ({cause}); requeued free with the attempt budget untouched"
                    + (f", retry in {backoff:.0f}s" if backoff else "")
                )[:300],
            )
        except Exception:  # noqa: BLE001 - startup recovery still requeues it
            logging.getLogger(__name__).exception(
                "could not requeue interrupted item %s", current.id
            )

    def _retry_support_transient(self, item: Item, result: Any) -> None:
        """Requeue a transient support-agent failure without consuming the inbox."""
        current = self.db.get_item(item.id) or item
        if current.status is not ItemStatus.RUNNING:
            return
        events = self._episode_events(item.id)
        prior = [event for event in events if event.event_type == "support.retry"]
        attempt = len(prior) + 1
        scheduler = self.cfg.app.scheduler
        max_attempts = int(getattr(scheduler, "support_max_attempts", 3))
        error_class = str(getattr(result, "error_class", "") or "agent_failure")
        detail = str(getattr(result, "detail", "") or getattr(result, "error", "") or "")
        signature = self._failure_signature(current.stage, error_class, detail)
        if attempt >= max_attempts:
            self._park_support_item(
                current,
                attempt=attempt,
                max_attempts=max_attempts,
                error_class=error_class,
                error_sig=signature,
                detail=detail,
            )
            return
        ladder = tuple(getattr(scheduler, "retry_backoff_s", (60.0, 300.0, 900.0))) or (60.0,)
        backoff = float(ladder[min(attempt - 1, len(ladder) - 1)])
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            updates={
                "retry_count": current.retry_count + 1,
                "last_error_sig": signature,
                "next_retry_at": time.time() + backoff,
            },
            actor="runtime",
            reason=(
                f"deferred: support transient {error_class} retry {attempt} "
                f"in {backoff:.0f}s"
            )[:300],
        )
        self.db.append_event(
            "item",
            item.id,
            "support.retry",
            actor="runtime",
            payload={
                "n": attempt,
                "error_class": error_class,
                "error_sig": signature,
                "backoff_s": backoff,
                "exec_detail": redact_secrets(detail)[:2000],
            },
        )

    def _holds_lease(self, item_id: str) -> bool:
        return any(
            lease.item_id == item_id and not lease.permanent
            for lease in self.db.list_active_leases()
        )

    def _park_support_item(
        self,
        item: Item,
        *,
        attempt: int,
        max_attempts: int,
        error_class: str,
        error_sig: str,
        detail: str,
    ) -> None:
        """Stop re-dispatching a support item that exhausted its attempt bound."""
        current = self.db.get_item(item.id) or item
        reason = (
            f"attempt bound exhausted ({attempt}/{max_attempts}): {error_class}; "
            "parked for operator review"
        )
        try:
            self.db.transition_item(
                current.id,
                to_status=ItemStatus.PARKED,
                expected_status=current.status,
                updates={
                    "retry_count": attempt,
                    "last_error_sig": error_sig,
                    "next_retry_at": 0.0,
                },
                actor="runtime",
                reason=reason[:300],
            )
        except Exception:  # noqa: BLE001 - the evidence event must still be written
            logging.getLogger(__name__).exception(
                "could not park attempt-exhausted support item %s", current.id
            )
        self.db.append_event(
            "item",
            current.id,
            "factory.parked",
            actor="runtime",
            payload={
                "reason": reason,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "error_class": error_class,
                "error_sig": error_sig,
                "stage": current.stage.value,
                "detail": redact_secrets(detail)[:2000],
            },
        )

    def _support_operator_gate(self, item: Item, result: Any) -> bool:
        """Open the operator's license gate for an asset failure; otherwise let triage run."""
        error_class = str(getattr(result, "error_class", "") or "")
        detail = str(getattr(result, "detail", "") or getattr(result, "error", "") or "")
        if error_class != "AssetAcquisitionError":
            return False
        verdict = classify_download_failure(error_class, None, detail)
        if verdict.kind != "license":
            return False
        try:
            gates.open_gate(
                self.db,
                item.id,
                GateType.LICENSE_UNLOCK,
                f"License/authorization failure during support work on {item.title}: "
                f"{verdict.signature or 'download authorization'}"[:300],
                details={
                    "stage": item.stage.value,
                    "origin": "support_agent",
                    "decision_kind": "license",
                    "support_class": "owner",
                    "boundary": "license",
                    "requires_owner_authority": True,
                    "signature": verdict.signature,
                    "signature_detail": redact_secrets(verdict.matched_text or detail),
                    "question": "Review the license/authorization terms before any support retry.",
                },
                actor="runtime",
            )
        except ConflictError:
            # An unresolved license gate already holds the item; never stack gates.
            return True
        return True

    # ---- bounded troubleshooting ----
    def _troubleshooting_config(self) -> TroubleshootingConfig:
        return getattr(self.cfg.app, "troubleshooting", None) or TroubleshootingConfig()

    @staticmethod
    def _failure_signature(stage: Stage, error_class: str, detail: str) -> str:
        first_line = (detail or "").strip().splitlines()[0][:200] if detail else ""
        return hashlib.sha256(
            f"{stage.value}:{error_class}:{first_line}".encode("utf-8")
        ).hexdigest()[:16]

    def _episode_events(self, item_id: str) -> list[Any]:
        """Item events since the last episode boundary.

        Boundaries: a successful stage, an operator-approved gate, an operator
        transition, and a resolver changeset deployment (``resolver.gate_cleared``).
        A human or resolver who requeued the card after fixing the environment or
        factory code restarts the troubleshooting budget; without that boundary
        the next failure escalates at once on the previous episode's spent
        deadline and error signature.  A self-repair closes a technical gate
        with decision=approved and requeues a support item with reason
        ``self-repair: ...`` too, but it is the item's own retry and must not
        restart the episode's attempt or deadline bounds.
        """
        events = self.db.list_recent_events(entity_type="item", entity_id=item_id, limit=2000)
        boundary = 0
        for event in events:
            if event.event_type in {"troubleshooting.episode_reset", "resolver.gate_cleared"}:
                boundary = max(boundary, event.id)
            elif event.event_type == "item.transitioned" and event.actor == "operator":
                if not str((event.payload or {}).get("reason") or "").startswith("self-repair:"):
                    boundary = max(boundary, event.id)
        for event in self.db.list_recent_events(entity_type="gate", limit=2000):
            if (
                event.event_type == "gate.resolved"
                and str(event.payload.get("item_id", "")) == item_id
                and str(event.payload.get("decision", "")) == "approved"
                and not str(event.payload.get("note", "")).startswith("self-repair:")
            ):
                boundary = max(boundary, event.id)
        return [e for e in events if e.id > boundary]

    def _troubleshooting_events(self, item_id: str) -> list[Any]:
        return [
            e for e in self._episode_events(item_id) if e.event_type.startswith("troubleshooting.")
        ]

    @staticmethod
    def _event_epoch(ts: str) -> float:
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            return time.time()

    def _begin_troubleshooting(
        self, item: Item, result: Any, *, origin_run_id: str = ""
    ) -> None:
        """One bounded triage turn in the worker slot; always leaves ``troubleshooting``."""
        origin_run_id = parent_run_id(origin_run_id)
        if self._stopping.is_set():
            self._reclaim_interrupted_turn(item)
            return
        if self.scheduler.paused:
            # A pause that lands mid-turn must not open a triage turn: the
            # failed stage is requeued for the resumed scheduler instead.
            run_id = origin_run_id or self.db.latest_stage_run_id(item.id)
            run = self.db.get_stage_run(run_id) if run_id else None
            paused_at = (
                self._event_epoch(str(self.scheduler.paused_at))
                if self.scheduler.paused_at
                else 0.0
            )
            started = (
                self._event_epoch(str(run.started_at))
                if run is not None and run.started_at
                else 0.0
            )
            if paused_at and started and paused_at > started:
                self.db.append_event(
                    "item",
                    item.id,
                    "troubleshooting.deferred",
                    actor="runtime",
                    payload={"reason": "scheduler_paused", "origin_run_id": run_id},
                )
                requeue_paused_item(self.db, item, actor="runtime")
                return
        # Results without a run id (early failures, escaped exceptions) triage
        # whichever stage run is latest; results that carry one are bound to it.
        origin_run_id = origin_run_id or self.db.latest_stage_run_id(item.id)
        if not self._origin_is_current(item.id, origin_run_id):
            # The item was requeued and re-dispatched while the failure was being
            # handled; this triage belongs to the old run and must not act.
            self._note_stale_origin(item.id, origin_run_id, where="triage")
            return
        tc = self._troubleshooting_config()
        events = self._troubleshooting_events(item.id)
        prior_actions = [
            dict(e.payload)
            for e in events
            if e.event_type == "troubleshooting.action"
        ]
        starts = [e for e in events if e.event_type == "troubleshooting.started"]
        bounds = {
            "max_attempts": tc.max_attempts,
            "max_reassessments": tc.max_reassessments,
            "episode_deadline_s": tc.episode_deadline_s,
        }
        if len(starts) >= tc.max_attempts:
            self._escalate(
                item,
                result,
                origin="bounds",
                origin_run_id=origin_run_id,
                agent_reason=f"attempt bound exhausted ({len(starts)}/{tc.max_attempts})",
                prior_actions=prior_actions,
                bounds=bounds,
            )
            return
        if starts and self._troubleshooting_episode_expired(
            item, starts[0], tc.episode_deadline_s
        ):
            self._escalate(
                item,
                result,
                origin="bounds",
                origin_run_id=origin_run_id,
                agent_reason=f"episode deadline exhausted ({tc.episode_deadline_s}s)",
                prior_actions=prior_actions,
                bounds=bounds,
            )
            return
        try:
            current = self.db.transition_item(
                item.id,
                to_status=ItemStatus.TROUBLESHOOTING,
                expected_status=ItemStatus.RUNNING,
                actor=tc.actor,
                reason=f"triage attempt {len(starts) + 1}/{tc.max_attempts}: {getattr(result, 'error', '')}"[:300],
            )
        except Exception as exc:  # triage infrastructure must never strand a running item
            logging.getLogger(__name__).exception("cannot enter troubleshooting for %s", item.id)
            self._escalate(
                item,
                result,
                origin="triage_error",
                origin_run_id=origin_run_id,
                agent_reason=f"cannot enter troubleshooting: {type(exc).__name__}: {exc}",
                prior_actions=prior_actions,
                bounds=bounds,
            )
            return

        manifest = self._build_triage_manifest(
            current, result, attempts=len(starts) + 1, bounds=bounds, prior_actions=prior_actions
        )
        self.db.append_event(
            "item", item.id, "troubleshooting.started", actor=tc.actor, payload=manifest
        )
        try:
            workspace = self._triage_workspace(current)
        except Exception as exc:
            self._escalate(
                current,
                result,
                origin="triage_error",
                origin_run_id=origin_run_id,
                agent_reason=f"cannot prepare triage workspace: {type(exc).__name__}: {exc}",
                prior_actions=prior_actions,
                bounds=bounds,
            )
            return

        try:
            run_result: Any = None
            run_result = self._run_triage_turn(
                current, manifest, workspace, attempt=len(starts) + 1
            )
            if not bool(getattr(run_result, "ok", False)):
                raise OmpRunnerError(
                    str(getattr(run_result, "error_detail", "") or getattr(run_result, "error_class", "") or "triage turn failed")
                )
            payload = validate_stage_payload("troubleshooting", getattr(run_result, "payload", {}))
        except Exception as exc:
            self._escalate(
                current,
                result,
                origin="triage_error",
                origin_run_id=origin_run_id,
                agent_reason=f"triage turn failed: {type(exc).__name__}: {exc}",
                prior_actions=prior_actions,
                bounds=bounds,
                transcript_path=str(getattr(run_result, "transcript_path", "") or "") if run_result is not None else "",
                triage_error_class=str(getattr(run_result, "error_class", "") or ""),
            )
            return

        if not self._origin_is_current(current.id, origin_run_id):
            # The omp turn is long; the item may have been requeued and
            # re-dispatched while it ran. Never let the old run's triage touch it.
            self._note_stale_origin(current.id, origin_run_id, where="triage_action")
            return
        sig = self._failure_signature(
            current.stage, getattr(result, "error_class", ""), getattr(result, "detail", "") or getattr(result, "error", "")
        )
        action = payload["action"]
        n = len(starts) + 1
        try:
            if action == "retry":
                if current.last_error_sig and current.last_error_sig == sig:
                    raise RuntimeError(
                        f"identical error signature {sig} already retried; refusing retry"
                    )
                updates: dict[str, Any] = {
                    "retry_count": 0,
                    "last_error_sig": sig,
                    "next_retry_at": 0.0,
                }
                if payload.get("retry_scope") == "fresh_workspace":
                    updates["spec"] = {**current.spec, "workspace_path": str(workspace)}
                finished = self.db.transition_item(
                    current.id,
                    to_status=ItemStatus.QUEUED,
                    expected_status=ItemStatus.TROUBLESHOOTING,
                    updates=updates,
                    actor=tc.actor,
                    reason=f"triage retry: {payload['reason']}"[:300],
                )
                applied = True
            elif action == "reassess":
                if len([a for a in prior_actions if a.get("action") == "reassess"]) >= tc.max_reassessments:
                    raise RuntimeError(
                        f"reassessment bound exhausted ({tc.max_reassessments})"
                    )
                target = Stage(payload["target_stage"])
                if not self._stage_is_earlier(current.track, target, current.stage):
                    raise RuntimeError(
                        f"target stage {target.value} is not earlier than {current.stage.value}"
                    )
                applied_edits = self._apply_workspace_edits(workspace, payload["edits"])
                spec = {
                    **current.spec,
                    "workspace_path": str(workspace),
                    "last_triage_edits": applied_edits,
                }
                if current.track is Track.SUPPORT:
                    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
                    spec["support"] = {**support, "workspace_path": str(workspace)}
                finished = self.db.reassess_item(
                    current.id,
                    stage=target,
                    status=ItemStatus.QUEUED,
                    updates={
                        "retry_count": 0,
                        "next_retry_at": 0.0,
                        "spec": spec,
                    },
                    actor=tc.actor,
                    reason=f"triage reassess to {target.value}: {payload['reason']}"[:300],
                )
                applied = True
            else:
                self._escalate(
                    current,
                    result,
                    origin="agent",
                    origin_run_id=origin_run_id,
                    agent_reason=payload["reason"],
                    prior_actions=prior_actions,
                    bounds=bounds,
                    transcript_path=str(getattr(run_result, "transcript_path", "")),
                    confidence=payload["confidence"],
                )
                applied = False
                finished = self.db.get_item(current.id) or current
        except Exception as exc:
            self._escalate(
                current,
                result,
                origin="bounds" if "signature" in str(exc) or "bound" in str(exc) else "triage_error",
                origin_run_id=origin_run_id,
                agent_reason=f"action {action} rejected: {exc}",
                prior_actions=prior_actions,
                bounds=bounds,
                transcript_path=str(getattr(run_result, "transcript_path", "")),
            )
            return

        self.db.append_event(
            "item",
            current.id,
            "troubleshooting.action",
            actor=tc.actor,
            payload={
                "n": n,
                "action": action,
                "reason": payload["reason"],
                "confidence": payload["confidence"],
                "error_sig": sig,
                "applied": applied,
                "target_stage": payload["target_stage"],
                "cost_usd": float(getattr(run_result, "cost_usd", 0.0)),
                "transcript_path": str(getattr(run_result, "transcript_path", "")),
                "exec_detail": str(getattr(result, "detail", "") or getattr(result, "error", ""))[:2000],
            },
        )

    def _build_triage_manifest(
        self,
        item: Item,
        result: Any,
        *,
        attempts: int,
        bounds: dict[str, Any],
        prior_actions: list[dict[str, Any]],
    ) -> dict[str, Any]:
        execution = getattr(result, "execution", None)
        receipt = getattr(result, "receipt", None)
        runs = [
            run for run in self.db.list_stage_runs(item_id=item.id) if run.run_kind == "stage"
        ]
        stage_run_id = runs[-1].id if runs else ""
        log_paths = list(getattr(execution, "harvested_files", ()) or ())
        manifest: dict[str, Any] = {
            "item": {
                "id": item.id,
                "title": item.title,
                "track": item.track.value,
                "stage": item.stage.value,
                "lane": item.target_lane,
                "recipe_path": item.recipe_path,
                "model_repo": item.model_repo,
                "model_revision": item.model_revision,
            },
            "stage_run_id": stage_run_id,
            "attempt": attempts,
            "bounds": bounds,
            "error_class": str(getattr(result, "error_class", "") or ""),
            "exec_status": str(
                getattr(result, "exec_status", "") or getattr(execution, "status", "") or ""
            ),
            "exec_detail": str(
                getattr(result, "detail", "") or getattr(result, "error", "") or ""
            )[:4000],
            "receipt": (
                {
                    "id": getattr(receipt, "id", ""),
                    "receipt_dir": getattr(receipt, "receipt_dir", ""),
                    "boot_verdict": getattr(receipt, "boot_verdict", ""),
                    "oom_verdict": getattr(receipt, "oom_verdict", ""),
                    "reasons": list(getattr(getattr(result, "verdict", None), "reasons", ()) or ()),
                }
                if receipt is not None
                else None
            ),
            "log_paths": log_paths,
            "transcript_path": str(getattr(result, "transcript_path", "") or ""),
            "prior_actions": prior_actions,
        }
        return manifest

    @staticmethod
    def _stage_is_earlier(track: Track, target: Stage, current: Stage) -> bool:
        stages = TRACK_STAGES.get(track, ())
        if target not in stages or current not in stages:
            return False
        return stages.index(target) < stages.index(current)

    @staticmethod
    def _retained_workspace(item: Item) -> Path | None:
        """The item's authored checkout when one is still on disk.

        Support and pre-production work lives in a retained clone (often on an
        unmerged branch), so triage must inspect and edit that tree rather than
        a fresh base-branch clone where the authored files do not exist yet.
        """
        spec = item.spec if isinstance(item.spec, dict) else {}
        support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
        for raw in (support.get("workspace_path"), spec.get("workspace_path")):
            value = str(raw or "").strip()
            if not value:
                continue
            path = Path(value).resolve()
            if path.is_dir():
                return path
        return None

    def _triage_workspace(self, item: Item) -> Path:
        retained = self._retained_workspace(item)
        if retained is not None:
            return retained
        root = self.cfg.app.paths.workspaces_dir / f"{item.id}-troubleshooting"
        source = self.cfg.app.paths.repo_dir
        if (source / ".git").exists():
            workspace = IsolatedWorkspace(
                source_repo=source,
                workspaces_root=self.cfg.app.paths.workspaces_dir,
                item_id=item.id,
                run_id="troubleshooting",
            ).clone()
        else:
            if root.exists():
                shutil.rmtree(root)
            root.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, root)
            else:
                root.mkdir(parents=True)
            workspace = root
        return workspace

    def _run_triage_turn(
        self, item: Item, manifest: dict[str, Any], workspace: Path, *, attempt: int = 1
    ) -> Any:
        from autofactory.pipeline.support import _factory_api_url, _recent_runs

        factory_api_url = _factory_api_url(self.cfg)
        try:
            stage_prompt = load_stage_prompt(item.stage.value).replace(
                "{factory.api_url}", factory_api_url
            )
        except OmpRunnerError:
            stage_prompt = "(this stage has no agent prompt; it is deterministic)"
        context_block = (
            "## Failure manifest\n\n"
            + json.dumps(manifest, indent=2, sort_keys=True)
            + "\n\n## Failed stage prompt\n\n"
            + stage_prompt
        )

        context_block += (
            "\n\n## Stage runs\n\n"
            + json.dumps(
                _recent_runs(self.db, item.id, exclude_run_id=None),
                indent=2,
                sort_keys=True,
            )
        )
        run_id = f"triage-{uuid.uuid4().hex[:12]}"
        transcript_dir = self._sessions("troubleshooting")
        transcript = self.omp.transcript_path("troubleshooting", run_id, transcript_dir)
        run = None
        if item.stage.value in {
            "intake_new",
            "intake_repin",
            "fit_assessment",
            "pre_production",
            "performance_assessment",
            "inclusion_assessment",
            "backlog",
            "researching",
            "authoring",
            "verifying",
            "done",
            "retired",
        }:
            try:
                run = self.db.create_stage_run(
                    item_id=item.id,
                    stage=item.stage,
                    attempt=max(1, attempt),
                    runner_kind=RunnerKind.OMP,
                    run_id=run_id,
                    run_kind="triage",
                    status="triage",
                    log_path=str(transcript),
                    actor=self.cfg.app.troubleshooting.actor,
                )
            except Exception:  # noqa: BLE001 - the turn still runs without a record
                run = None

        def _emit(raw_line: str) -> None:
            from autofactory.omp_runner import format_omp_progress

            rendered = format_omp_progress(raw_line)
            if not rendered:
                return
            try:
                for line in rendered.splitlines():
                    if not line:
                        continue
                    self.db.append_event(
                        "item",
                        item.id,
                        "troubleshooting.progress",
                        actor=self.cfg.app.troubleshooting.actor,
                        payload={"line": line, "triage_run_id": run_id},
                    )
            except Exception:  # noqa: BLE001 - progress must never break the turn
                pass

        result = self.omp.run_stage(
            "troubleshooting",
            context_block=context_block,
            cwd=workspace,
            transcript_dir=transcript_dir,
            run_id=run_id,
            prompt_vars={"factory.api_url": factory_api_url},
            on_output=_emit,
        )
        if run is not None and getattr(result, "truncations", ()):
            _record_payload_truncation(
                self.db,
                item,
                run.id,
                list(result.truncations),
                actor=self.cfg.app.troubleshooting.actor,
                stage="troubleshooting",
            )
        if run is not None:
            try:
                interrupted = bool(getattr(result, "ok", False)) is False and self._stopping.is_set()
                verdict = getattr(result, "payload", {}) or {}
                self.db.finish_stage_run(
                    run.id,
                    status=(
                        "succeeded"
                        if getattr(result, "ok", False)
                        else ("interrupted" if interrupted else "failed")
                    ),
                    cost_usd=float(getattr(result, "cost_usd", 0.0) or 0.0),
                    tokens_in=int(getattr(result, "tokens_in", 0) or 0),
                    tokens_out=int(getattr(result, "tokens_out", 0) or 0),
                    model=str(getattr(result, "model", "") or ""),
                    provider=str(getattr(result, "provider", "") or ""),
                    output=dict(verdict) if isinstance(verdict, Mapping) else {},
                    log_path=str(getattr(result, "transcript_path", "") or transcript),
                    error_class="" if interrupted else str(getattr(result, "error_class", "") or ""),
                    error_detail=(
                        "daemon shutdown interrupted the triage turn"
                        if interrupted
                        else str(getattr(result, "error_detail", "") or "")[:2000]
                    ),
                    actor=self.cfg.app.troubleshooting.actor,
                )
            except Exception:  # noqa: BLE001
                pass
        return result

    @staticmethod
    def _apply_workspace_edits(workspace: Path, edits: list[dict[str, str]]) -> list[dict[str, Any]]:
        root = workspace.resolve()
        applied: list[dict[str, Any]] = []
        staged: dict[Path, str] = {}
        for edit in edits:
            target = (root / edit["path"]).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"edit path escapes workspace: {edit['path']!r}") from exc
            text = staged.get(target)
            if text is None:
                if not target.is_file():
                    raise ValueError(f"edit target does not exist: {edit['path']!r}")
                text = target.read_text(encoding="utf-8")
            occurrences = text.count(edit["find"])
            if occurrences != 1:
                raise ValueError(
                    f"edit find text occurs {occurrences} times in {edit['path']!r}; need exactly one"
                )
            staged[target] = text.replace(edit["find"], edit["replace"], 1)
            applied.append({"path": edit["path"], "replacements": 1})
        for target, text in staged.items():
            target.write_text(text, encoding="utf-8")
        return applied

    def _escalate(
        self,
        item: Item,
        result: Any,
        *,
        origin: str,
        agent_reason: str,
        prior_actions: list[dict[str, Any]],
        bounds: dict[str, Any],
        transcript_path: str = "",
        confidence: str = "",
        origin_run_id: str = "",
        triage_error_class: str = "",
    ) -> Any:
        """Open the exhaustion/escalation gate with the full attempt log."""
        if self._stopping.is_set():
            self._reclaim_interrupted_turn(item)
            return None
        if origin_run_id and not self._origin_is_current(item.id, origin_run_id):
            # A triage pass for a run the item has left cannot gate or transition
            # whatever run now owns the item.
            self._note_stale_origin(item.id, origin_run_id, where="escalate")
            return None
        tc = self._troubleshooting_config()
        current = self.db.get_item(item.id) or item
        cause = str(
            getattr(result, "detail", "") or getattr(result, "error", "") or agent_reason
        )[:200]
        summary = (
            f"{current.stage.value} failed for {current.title}: {cause} "
            f"(triage escalation: {origin})"
        )[:300]
        attempts = [
            {
                "n": a.get("n"),
                "action": a.get("action"),
                "reason": a.get("reason"),
                "error_sig": a.get("error_sig"),
                "applied": a.get("applied"),
            }
            for a in prior_actions
        ]
        details = {
            "stage": current.stage.value,
            "origin": origin,
            "agent_reason": agent_reason[:2000],
            "confidence": confidence,
            "attempts": attempts,
            "attempt_count": len(attempts),
            "bounds": bounds,
            "exec_status": str(getattr(result, "exec_status", "") or ""),
            "exec_detail": str(getattr(result, "detail", "") or getattr(result, "error", ""))[:4000],
            "receipt_reasons": list(getattr(getattr(result, "verdict", None), "reasons", ()) or ()),
            "log_paths": list(
                getattr(getattr(result, "execution", None), "harvested_files", ()) or ()
            ),
            "transcript_path": transcript_path,
            "recommended_next_step": agent_reason[:500],
        }
        failure_cls = failure_classes.classify(
            summary,
            details.get("exec_detail"),
            details.get("agent_reason"),
        )
        if failure_cls is None and origin == "triage_error" and triage_error_class in {
            "timeout",
            "exec_error",
        }:
            # The triage turn itself died: retry the stage once after a backoff
            # instead of parking it as an unnamed cause.
            failure_cls = failure_classes.by_name("triage_turn_timeout")
        details["failure_class"] = failure_cls.name if failure_cls is not None else ""
        signature = self._failure_signature(
            current.stage,
            str(getattr(result, "error_class", "") or ""),
            str(getattr(result, "detail", "") or getattr(result, "error", "") or ""),
        )
        details["error_sig"] = signature
        details["identical_error_streak"] = sum(
            1 for action in prior_actions if str(action.get("error_sig") or "") == signature
        )
        if failure_cls is not None:
            # The class leads the tail so a reader (and the self-repair sweep)
            # names the same failure this gate was classified as.
            suffix = f" [class: {failure_cls.name}]"
            summary = summary[: 300 - len(suffix)] + suffix
        try:
            gate = gates.open_technical_gate(
                self.db,
                current,
                GateType.FAILURE_TRIAGE,
                summary,
                details=details,
                actor=tc.actor,
            )
        except Exception:
            current = self.db.get_item(item.id) or current
            if current.status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
                try:
                    self.db.park_item(
                        current.id,
                        expected_version=current.version,
                        actor=tc.actor,
                        reason=summary[:300],
                    )
                except Exception:  # noqa: BLE001 - a racing settle owns the row
                    pass
            gate = None
        self.db.append_event(
            "item",
            item.id,
            "troubleshooting.escalated",
            actor=tc.actor,
            payload={
                "origin": origin,
                "agent_reason": agent_reason[:2000],
                "attempts": attempts,
                "bounds": bounds,
                "gate_id": getattr(gate, "id", ""),
            },
        )
        return gate

    def _open_gate_safely(self, item: Item, gate_type: GateType, summary: str, details: dict[str, Any]) -> None:
        if self._stopping.is_set():
            logging.getLogger(__name__).warning(
                "suppressed %s gate for %s during daemon shutdown: %s",
                gate_type.value,
                item.id,
                summary[:200],
            )
            return
        try:
            gates.open_technical_gate(
                self.db,
                item,
                gate_type,
                summary,
                details=details,
                actor="runtime",
            )
        except Exception:
            # An unresolved gate of this type already holds the item; never stack gates.
            current = self.db.get_item(item.id)
            if current is not None and current.status is ItemStatus.RUNNING:
                try:
                    self.db.park_item(
                        item.id,
                        expected_version=current.version,
                        actor="runtime",
                        reason=summary[:300],
                    )
                except Exception:  # noqa: BLE001 - a racing settle owns the row
                    pass

    # ---- stage handlers ----
    def _sessions(self, stage: str):
        path = self.cfg.app.paths.sessions_dir / stage
        path.mkdir(parents=True, exist_ok=True)
        return path

    def handle_fit(self, item: Item) -> Any:
        self._admit_stage_dispatch(item)
        return run_fit_stage(
            self.db,
            self.omp,
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            transcript_dir=self._sessions("fit"),
        )

    def handle_preprod(self, item: Item) -> Any:
        self._admit_stage_dispatch(item)
        return run_preprod_stage(
            self.db,
            self.omp,
            item,
            source_repo=self.cfg.app.paths.repo_dir,
            workspaces_root=self.cfg.app.paths.workspaces_dir,
            transcript_dir=self._sessions("preprod"),
            sparkrun_bin=self.cfg.app.sparkrun.binary,
            gh_bin=self.cfg.app.github.gh_binary,
            sparkrun_home=self.cfg.app.sparkrun.home_override,
            asset_checker=make_head_asset_checker(self.cfg, self.transport),
            max_retries=self.cfg.app.scheduler.max_retries,
        )

    def handle_asset(self, item: Item) -> Any:
        self._admit_stage_dispatch(item)
        from autofactory.pipeline.asset import resolve_download_size, run_asset_stage
        from autofactory.pipeline.fit import default_hf_inspector

        return run_asset_stage(
            self.db,
            item,
            asset_checker=make_head_asset_checker(self.cfg, self.transport),
            storage_admitter=make_head_storage_admitter(
                self.cfg, self.transport, self.db
            ),
            asset_acquirer=make_head_asset_acquirer(
                self.cfg,
                self.transport,
                db=self.db,
                lease_manager=self.lease_manager,
            ),
            size_resolver=lambda repo, revision: resolve_download_size(
                repo, revision, default_hf_inspector
            ),
            max_retries=self.cfg.app.scheduler.max_retries,
        )

    def handle_perf(self, item: Item) -> Any:
        self._admit_stage_dispatch(item)
        return run_perf_stage(
            self.db,
            self.cfg.fleet,
            self.lease_manager,
            self.executor,
            self.transport,
            item,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.cfg.app.paths.receipts_dir,
            lease_ttl_s=max(self.cfg.app.scheduler.lease_ttl_s, 7200.0),
            max_retries=self.cfg.app.scheduler.max_retries,
            logs_url=_logs_url(self.cfg),
        )

    def handle_support(self, item: Item) -> Any:
        self._admit_stage_dispatch(item)
        return run_support_stage(
            self.db,
            self.cfg,
            self.omp,
            item,
            lease_manager=self.lease_manager,
            executor=self.executor,
            transport=self.transport,
            repo_dir=self.cfg.app.paths.repo_dir,
            receipts_root=self.cfg.app.paths.receipts_dir,
            transcript_dir=self._sessions("support"),
            logs_url=_logs_url(self.cfg),
            actor="support",
            is_paused=lambda: self.scheduler.paused,
            pause_identity=lambda: self.scheduler.pause_identity,
            asset_build=self.support_asset_build,
            asset_probe=make_head_asset_probe(self.cfg, self.transport),
        )

    def support_asset_build(self, item: Item, requirement: dict[str, Any], workspace: Any) -> dict[str, Any]:
        """Execute one approved build requirement on the item's own branch checkout."""
        spec = BuildSpec.from_requirement(requirement)
        outcome = ContainerImageBuilder(
            db=self.db,
            transport=self.transport,
            lease_manager=self.lease_manager,
            receipts_root=self.cfg.app.paths.receipts_dir,
            gh_bin=self.cfg.app.github.gh_binary,
        ).build(
            item,
            spec,
            source_dir=workspace.path,
            workspace=workspace,
            actor="support",
        )
        return {
            "package": spec.package,
            "image": spec.base,
            "tag": spec.tag,
            "digest": outcome.digest,
            "node": outcome.node_id,
            "reused": outcome.reused,
            "log_path": outcome.log_path,
            "receipt_id": outcome.receipt_id,
            "pinned_paths": list(outcome.pinned_paths),
            "pin_commit": outcome.pin_commit,
            "notes": list(outcome.notes),
        }

    def handle_inclusion(self, item: Item) -> Any:
        self._admit_stage_dispatch(item)
        gates = sorted(
            self.db.list_gates(item_id=item.id, gate_type=GateType.SHIP_OR_RETIRE),
            key=lambda g: g.requested_at,
        )
        latest = gates[-1] if gates else None
        if latest is not None and latest.status is GateStatus.APPROVED:
            decision = str(latest.details.get("recommendation", ""))
        else:
            # A creation-time approval leaves no gate row; the item event is
            # the decision record the next dispatch applies.
            auto = auto_approved_decision(
                self.db, item.id, GateType.SHIP_OR_RETIRE
            )
            if auto is None:
                return run_inclusion_assessment(
                    self.db,
                    self.omp,
                    item,
                    repo_dir=self.cfg.app.paths.repo_dir,
                    transcript_dir=self._sessions("inclusion"),
                    retest_allowance=int(self.budget_store.retest_allowance()["value"]),
                )
            decision = str(auto["payload"].get("recommendation") or "")
        if decision == "retest":
            allowance = int(self.budget_store.retest_allowance()["value"])
            if retests_consumed(self.db, item.id) >= allowance:
                # The budget row is spent: reassess on the fresh receipt and
                # let only an explicit ship/retire decision close the gate.
                return run_inclusion_assessment(
                    self.db,
                    self.omp,
                    item,
                    repo_dir=self.cfg.app.paths.repo_dir,
                    transcript_dir=self._sessions("inclusion"),
                    retest_allowance=allowance,
                )
            return self.db.transition_item(
                item.id,
                to_stage=Stage.PERFORMANCE_ASSESSMENT,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="runtime",
                reason="approved inclusion recommendation: retest",
            )
        if decision not in {"ship", "retire"}:
            raise ValueError(f"approved ship_or_retire gate carries unknown recommendation {decision!r}")
        return apply_inclusion_decision(
            self.db,
            item,
            decision=decision,
            source_repo=self.cfg.app.paths.repo_dir,
            workspaces_root=self.cfg.app.paths.workspaces_dir,
            sparkrun_bin=self.cfg.app.sparkrun.binary,
            gh_bin=self.cfg.app.github.gh_binary,
        )

    # ---- discovery & probing ----
    def trigger_discovery(
        self,
        context: str = "",
        *,
        mode: str = "sweep",
        focus_hint: str = "",
        run_id: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        """Run one sweep synchronously; a targeted run carries the operator's request."""
        self._last_discovery = time.time()
        text = str(context or focus_hint or "")
        mode = str(mode or "sweep").strip().lower()
        result = run_discovery_sweep(
            self.db,
            self.omp,
            repo_dir=self.cfg.app.paths.repo_dir,
            transcript_dir=self._sessions("discovery"),
            run_id=run_id or f"disc-{uuid.uuid4().hex[:12]}",
            focus_hint=focus_hint or text,
            actor="discovery",
            on_progress=on_progress,
            sources_path=Path(self.cfg.app.paths.state_dir)
            / DISCOVERY_SOURCES_FILE_NAME,
            mode=mode,
            context=text,
            review_per_sweep=self.cfg.app.discovery.review_per_sweep,
        )
        return {
            "ok": result.ok,
            "mode": mode,
            "discovered": [it.id for it in result.discovered],
            "skipped_duplicates": list(result.skipped_duplicates),
            "screen_report": [row.to_dict() for row in result.screen_report],
            "reviews": list(result.reviews),
            "reviewed": len(result.reviews),
            "admitted": sum(
                1
                for row in result.reviews
                if row.get("decision") in {"admit", "supersede"}
            ),
            "cost_usd": result.cost_usd,
            "transcript_path": result.transcript_path,
            "error": result.error,
            "error_class": result.error_class,
        }

    def request_discovery(self, context: str = "", *, mode: str = "sweep") -> dict[str, Any]:
        """Queue a Discovery turn; a second turn while one runs is refused ``discovery_running``."""
        mode = str(mode or "sweep").strip().lower()
        text = str(context or "")
        if mode == "targeted":
            if not text.strip():
                raise ValueError("a targeted Discovery run needs a request")
            if len(text) > 4000:
                raise ValueError("the Discovery request exceeds 4000 characters")
        if not hasattr(self, "_discovery_lock"):
            self._discovery_lock = threading.Lock()
        if not self._discovery_lock.acquire(blocking=False):
            raise ConflictError(
                "a Discovery turn is already running; wait for it to finish"
            )
        try:
            self._last_discovery = time.time()
            run_id = f"disc-{uuid.uuid4().hex[:12]}"
            urls = extract_operator_urls(text) if mode == "targeted" else []
            payload = {
                "mode": mode,
                "context": text,
                "context_chars": len(text),
                "operator_urls": urls,
                "focus_hint": text,
            }
            event = self.db.append_event(
                "discovery",
                run_id,
                "discovery.queued",
                actor="discovery",
                payload=payload,
            )
            self._pool.submit(self._discovery_guarded, run_id, text, mode, urls)
        except BaseException:
            self._discovery_lock.release()
            raise
        return {
            "queued": True,
            "run_id": run_id,
            "event_id": event.id,
            "mode": mode,
            "context_chars": len(text),
            "operator_urls": urls,
            "focus_hint": text,
        }

    def _discovery_guarded(
        self,
        run_id: str,
        context: str,
        mode: str = "sweep",
        operator_urls: list[str] | None = None,
    ) -> None:
        operator_urls = list(operator_urls or [])
        try:
            payload = {
                "mode": mode,
                "context": context,
                "context_chars": len(context),
                "operator_urls": operator_urls,
                "focus_hint": context,
            }
            self.db.append_event(
                "discovery", run_id, "discovery.started", actor="discovery", payload=payload
            )

            def _progress(line: str) -> None:
                self.db.append_event(
                    "discovery",
                    run_id,
                    "discovery.progress",
                    actor="discovery",
                    payload={"line": str(line)[:2000], "mode": mode},
                )

            out = self.trigger_discovery(
                context, mode=mode, run_id=run_id, on_progress=_progress
            )
            self.db.append_event(
                "discovery", run_id, "discovery.finished", actor="discovery", payload=out
            )
        except Exception as exc:
            self.db.append_event(
                "discovery",
                run_id,
                "discovery.failed",
                actor="discovery",
                payload={"error": f"{type(exc).__name__}: {exc}", "mode": mode},
            )
        finally:
            lock = getattr(self, "_discovery_lock", None)
            if lock is not None and lock.locked():
                lock.release()

    # A card review turns in the worker pool while the card stays queued, so its
    # claim is the only dedupe: a claim younger than the stage's own time cap
    # plus this grace refuses a second click, and a killed daemon cannot wedge
    # the card forever.
    REVIEW_CLAIM_GRACE_S = 300.0

    def request_discovery_review(
        self, item_id: str, context: str = "", actor: str = "operator"
    ) -> dict[str, Any]:
        """Claim one Discovery card, then review it on the worker pool (one turn)."""
        item = self.db.get_item(item_id)
        if item is None:
            raise NotFoundError(f"item not found: {item_id!r}")
        if item.stage not in HOLDING_STAGES:
            raise ValueError(
                f"item {item_id!r} is in {item.stage.value}; only a Discovery holding card "
                "can be reviewed"
            )
        if item.status is not ItemStatus.QUEUED:
            raise ValueError(
                f"item {item_id!r} is {item.status.value}; only a queued Discovery card can be reviewed"
            )
        text = str(context or "")
        if len(text) > REVIEW_CONTEXT_LIMIT:
            raise ValueError(
                f"review context exceeds {REVIEW_CONTEXT_LIMIT} characters"
            )
        budget = self.scheduler.budget_state() if self.scheduler is not None else {}
        if budget.get("status") == "stop":
            raise ValueError("the spend budget is stopped; no review turn can start")
        prior = review_request_of(item.spec)
        if prior.get("state") == "running":
            cap_s = (
                self.cfg.app.omp.budget_for(REVIEW_STAGE).max_time_s
                + self.REVIEW_CLAIM_GRACE_S
            )
            age_s = time.time() - self._event_epoch(str(prior.get("requested_at") or ""))
            if age_s < cap_s:
                raise ValueError(
                    "a review requested by "
                    f"{prior.get('requested_by') or 'someone'} at "
                    f"{prior.get('requested_at') or 'an unknown time'} is still running"
                )
        requested_at = utc_now_iso()
        claim = review_request_of(item.spec)
        claim.update(
            {
                "state": "running",
                "requested_by": actor,
                "requested_at": requested_at,
                "verdict": None,
                "reason": "",
                "error": "",
                "count": int(claim.get("count") or 0),
            }
        )
        new_spec = dict(item.spec or {})
        new_spec["review_request"] = claim
        updated = self.db.update_item(
            item.id, spec=new_spec, expected_version=item.version, actor=actor
        )
        self.db.append_event(
            "item",
            item.id,
            "discovery.review_requested",
            actor=actor,
            payload={
                "requested_by": actor,
                "requested_at": requested_at,
                "context": text[:REVIEW_CONTEXT_LIMIT],
                "count": claim["count"],
            },
        )
        self._pool.submit(self._discovery_review_guarded, updated, text, actor)
        return {
            "ok": True,
            "review_ready": True,
            "item_id": updated.id,
            "requested_at": requested_at,
        }

    def _discovery_review_guarded(self, item: Item, context: str, actor: str) -> None:
        try:
            run_discovery_review(
                self.db,
                self.omp,
                item,
                repo_dir=Path(self.cfg.app.paths.repo_dir),
                transcript_dir=self._sessions(REVIEW_STAGE),
                context=context,
                actor=actor,
            )
        except Exception as exc:  # noqa: BLE001 - a refused review is recorded, never raised
            logging.getLogger(__name__).exception(
                "discovery review failed for item %s", item.id
            )
            try:
                # This run's item legitimately stays queued, so the orphan sweep
                # skips discovery runs; a crashed turn must close its own run.
                for run in self.db.list_stage_runs(item_id=item.id):
                    if not run.finished_at and (
                        run.stage in HOLDING_STAGES or run.stage is Stage.DISCOVERY
                    ):
                        self.db.finish_stage_run(
                            run.id,
                            status="failed",
                            error_class=type(exc).__name__,
                            error_detail=str(exc)[:2000],
                            actor=actor,
                        )
                record_review_failure(
                    self.db,
                    item,
                    error=f"{type(exc).__name__}: {exc}",
                    error_class=type(exc).__name__,
                    actor=actor,
                )
            except Exception:  # noqa: BLE001 - recovery must keep going
                logging.getLogger(__name__).exception(
                    "could not record discovery review failure for item %s", item.id
                )
        finally:
            self.db.close_thread_connection()

    def maybe_scheduled_discovery(self, *, force: bool = False) -> dict[str, Any] | None:
        """The Discovery pass. The hourly scheduled task is its sole driver.

        Forced (the task) ignores the legacy interval and the pause state and
        runs the sweep synchronously, so the task's claim is held for the whole
        sweep. A budget stop is a recorded skip, not a silent one. The
        non-forced interval path is kept for compatibility but is no longer
        wired into the daemon; ``discovery_interval_s`` cannot add a driver.
        """
        interval = self.cfg.app.scheduler.discovery_interval_s
        if not force and (interval <= 0 or self.scheduler.paused):
            return None
        budget = self.scheduler.budget_state()
        if budget.get("status") == "stop":
            self._note_discovery_budget_stop(budget)
            if force:
                return {
                    "ok": False,
                    "skipped": "budget_stop",
                    "window_start": str(budget.get("window_start") or ""),
                    "error": "the spend budget is stopped",
                }
            return None
        if not force and time.time() - self._last_discovery < interval:
            return None
        if force:
            return self.trigger_discovery("")
        self.request_discovery("")
        return None

    def _note_discovery_budget_stop(self, budget: Mapping[str, Any]) -> None:
        """Record one scheduled-discovery refusal per window; operator runs still work."""
        window_start = str(budget.get("window_start") or "")
        try:
            existing = self.db.list_recent_events(
                entity_type="discovery",
                event_type="discovery.scheduled_skipped",
                limit=50,
            )
        except Exception:  # noqa: BLE001 - dedupe is best-effort
            existing = []
        if any(
            str((event.payload or {}).get("window_start") or "") == window_start
            for event in existing
        ):
            return
        try:
            self.db.append_event(
                "discovery",
                "scheduler",
                "discovery.scheduled_skipped",
                actor="policy",
                payload={
                    "reason": "spend_budget_reached",
                    "window": budget.get("window"),
                    "window_start": window_start,
                    "spent_usd": budget.get("spent_usd"),
                    "total_usd": budget.get("total_usd"),
                },
            )
        except Exception:  # noqa: BLE001 - an audit write must not stop maintenance
            logging.getLogger(__name__).exception(
                "could not record scheduled discovery refusal"
            )

    def probe(self) -> Any:
        return probe_fleet(self.transport, db=self.db)

    # ---- startup ----
    def _teardown_finished_run(
        self, run_id: str, *, actor: str, why: str
    ) -> dict[str, Any]:
        """Stop a run a sweep is closing; release its lease only when provably gone.

        A run finished by a sweep has no handler left to tear down its boot, so
        the recorded launch is stopped here.  An unverifiable stop keeps the
        lease for the orphan-lease repair and its failure rides the record.
        """
        lease = run_lease([row.to_dict() for row in self.db.list_leases()], run_id)
        if lease is None:
            return {}
        return stop_run_boot(
            self.db,
            lease,
            transport=self.transport,
            actor=actor,
            why=why,
            run_id=run_id,
        )

    def finish_orphan_stage_runs(self, *, min_age_s: float = 60.0) -> list[str]:
        """Close every unfinished run whose item is no longer running.

        A restart between a handler's item transition and its ``finish_stage_run``
        (or a hard kill) leaves rows open forever; only the run's own item being
        active makes the row live. The age bound keeps a just-transitioned row
        out of the sweep while its handler is still writing.
        """
        active = {
            item.id
            for status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING)
            for item in self.db.list_items(status=status.value)
        }
        cutoff = time.time() - max(0.0, min_age_s)
        closed: list[str] = []
        for run in self.db.list_stage_runs():
            if run.finished_at or run.item_id in active:
                continue
            if run.stage in HOLDING_STAGES or run.stage is Stage.DISCOVERY:
                # A Discovery review runs while its card stays queued: the item's
                # status is not evidence the run died. Its claim TTL frees it.
                # ``discovery`` is the pre-migration name of the same run.
                continue
            if self._event_epoch(run.started_at) > cutoff:
                continue
            teardown = self._teardown_finished_run(
                run.id, actor="runtime", why="orphan run at startup"
            )
            try:
                self.db.finish_stage_run(
                    run.id,
                    status="interrupted",
                    error_class="daemon_restart",
                    error_detail=(
                        "daemon restarted before this run finished"
                        + teardown_note(teardown)
                    )[:2000],
                    output={"teardown": teardown} if teardown else None,
                    actor="runtime",
                )
            except Exception:  # noqa: BLE001 - recovery must keep going
                logging.getLogger(__name__).exception(
                    "could not close orphan stage run %s for %s", run.id, run.item_id
                )
                continue
            closed.append(run.id)
        return closed

    def _finish_stale_stage_runs(self, item: Item) -> None:
        for run in self.db.list_stage_runs(item_id=item.id):
            if run.finished_at:
                continue
            try:
                self.db.finish_stage_run(
                    run.id,
                    status="interrupted",
                    error_class="daemon_restart",
                    error_detail=f"daemon restarted while {item.stage.value} was running",
                    actor="runtime",
                )
            except Exception:  # noqa: BLE001 - recovery must still requeue the item
                logging.getLogger(__name__).exception(
                    "could not close stale stage run %s for %s", run.id, item.id
                )

    def _last_run_paused(self, item: Item) -> bool:
        """True when the item's latest stage run stopped on a scheduler pause."""
        runs = self.db.list_stage_runs(item_id=item.id)
        return bool(runs) and runs[-1].status == "paused"

    def _reconcile_interrupted_launch(self, item: Item) -> str:
        """Reap and release an interrupted item's leases; return blockers ('' = safe).

        Runs before any requeue so a dead daemon's still-running launcher can
        never be dispatched twice: stop the recorded sparkrun task, verify zero
        arm containers (and therefore their published ports) on every rank, then
        release the lease through the normal verified path. A live/unknown claim
        or an unverified reap blocks the requeue instead of guessing.
        """
        leases = [
            lease for lease in self.db.list_active_leases() if lease.item_id == item.id
        ]
        if not leases:
            return ""
        hosts = [
            self.cfg.fleet.node_by_id(nid).host
            for lease in leases
            for nid in lease.node_ids
        ]
        claims = reconcile_dead_claims(
            self.transport,
            target_hosts=hosts,
            sparkrun_bin=self.cfg.app.sparkrun.binary,
        )
        if claims.error:
            return f"claim reconciliation failed: {claims.error}"
        if claims.blocking_claims:
            return "live/unknown sparkrun claim: " + ", ".join(
                f"{c.owner}:{c.resource}({c.state})" for c in claims.blocking_claims
            )
        problems: list[str] = []
        for lease in leases:
            meta = lease.launch_meta if isinstance(lease.launch_meta, dict) else {}
            task_id = str(meta.get("sparkrun_task_id") or "").strip() or None
            recipe_label = str(meta.get("remote_recipe_path") or "").strip() or None
            stage_dir = str(meta.get("remote_stage_dir") or "").strip() or None
            if lease.purpose is not LeasePurpose.BENCHMARK or not (task_id or recipe_label):
                problems.append(
                    f"lease {lease.id} ({lease.purpose.value}) has no verifiable launch identity"
                )
                continue
            if stage_dir:
                launcher = stop_detached_launcher(stage_dir, self.transport)
                if not launcher.stopped:
                    problems.append(
                        f"lease {lease.id} launcher_stop={launcher.state} {launcher.detail}".strip()
                    )
                    continue
            nodes = tuple(self.cfg.fleet.node_by_id(nid) for nid in lease.node_ids)
            reap = reap_and_verify(
                nodes,
                self.transport,
                recipe_label=recipe_label,
                task_id=task_id,
                sparkrun_bin=self.cfg.app.sparkrun.binary,
                reconcile_claims=False,
            )
            if not reap.clean:
                problems.append(
                    f"lease {lease.id} reap unclean: survivors="
                    + ",".join(f"{nid}:{name}" for nid, name in reap.survivors)
                    + " unprobeable="
                    + ",".join(reap.unprobeable_nodes)
                )
                continue
            try:
                self.db.release_lease(
                    lease.id,
                    actor="startup-reconcile",
                    reason=f"interrupted {item.stage.value} reaped and verified clean",
                )
            except ConflictError:
                current_lease = self.db.get_lease(lease.id)
                if current_lease is None or not current_lease.released_at:
                    problems.append(f"lease {lease.id} release conflicted")
        return "; ".join(problems)

    def _relabel_shutdown_killed_runs(self) -> list[str]:
        """Mark a run that died of SIGTERM at a shutdown reclaim as interrupted, not failed."""
        relabeled: list[str] = []
        for event in self.db.list_recent_events(entity_type="item", limit=2000):
            if event.event_type not in {"item.requeued", "support.reclaimed"}:
                continue
            item_id = str(getattr(event, "entity_id", "") or "")
            event_epoch = self._event_epoch(event.ts)
            for run in reversed(self.db.list_stage_runs(item_id=item_id)):
                if run.finished_at and abs(self._event_epoch(run.finished_at) - event_epoch) > 60.0:
                    continue
                if run.status != "failed" or "143" not in run.error_detail:
                    break
                try:
                    self.db.reclassify_stage_run(
                        run.id,
                        expected_status="failed",
                        status="interrupted",
                        error_class="daemon_shutdown",
                        error_detail="daemon shutdown interrupted the turn",
                        actor="runtime",
                        reason="shutdown SIGTERM run",
                    )
                except Exception:  # noqa: BLE001 - relabeling is cosmetic evidence
                    logging.getLogger(__name__).exception(
                        "could not relabel shutdown-killed run %s", run.id
                    )
                    break
                relabeled.append(run.id)
                break
        return relabeled

    def startup_recovery(self) -> list[str]:
        """Recover interrupted work, then resume dispatch only when that is provably safe.

        A daemon restart must not silently strand the factory: the last intentional
        pause state decides, unless recovery opened a gate that needs attention.
        """
        gates_before = {gate.id for gate in self.db.list_gates()}
        # A new daemon is a new process: the offline gap credits zero active
        # time everywhere before recovery or any wait/lease/budget sweep reads it.
        started_now = time.time()
        try:
            active_time.ActiveClock(self.db).mark_process_start(
                started_now, reason="process_offline"
            )
            active_time.sync_open_runs(
                self.db,
                now=started_now,
                eligible=False,
                reason="process_offline",
            )
        except Exception:  # noqa: BLE001 - accounting must not stop startup recovery
            logging.getLogger(__name__).exception("active-time process-start cut failed")
        cleared_lock = self.db.clear_stale_merge_lock(actor="startup")
        if cleared_lock:
            logging.getLogger(__name__).info(
                "cleared the merge lock held by %s (%s, signature %r)",
                cleared_lock["holder"],
                cleared_lock["reason"],
                cleared_lock["prior_proc"] or "<empty>",
            )
        recovered_tasks = self.db.recover_scheduled_claims(actor="startup")
        if recovered_tasks:
            logging.getLogger(__name__).info(
                "recovered %d dead scheduled-task claim(s), due now: %s",
                len(recovered_tasks),
                ", ".join(recovered_tasks),
            )
        recovered = self.recover_interrupted_items()
        if self.db.get_scheduled_task("deploy-check") is not None:
            # A new process is a new deployment: judge it now, so the board does
            # not keep showing the previous deployment's verdict until the slot.
            self.db.request_scheduled_run("deploy-check", actor="startup-deploy")
        cleared = clear_deploy_prerequisites(self.db, actor="startup-deploy")
        if cleared:
            logging.getLogger(__name__).info(
                "cleared %d deploy wait(s) under deployed head %s: %s",
                len(cleared),
                code_identity() or "unknown",
                ", ".join(cleared),
            )
        policy = self.resolve_policy_gates()
        if policy["resolved"] or policy["skipped"]:
            logging.getLogger(__name__).info(
                "gate autonomy at startup: resolved=%s skipped=%s",
                ", ".join(
                    f"{row['gate_type']} {row['gate_id']} -> {row['decision']}"
                    for row in policy["resolved"]
                )
                or "none",
                "; ".join(row["reason"] for row in policy["skipped"]) or "none",
            )
        self._apply_startup_pause_policy(gates_before)
        # A window that restarted this daemon onto the new head and died before
        # the script recorded it leaves deploy-state.json on the old head and
        # the script's own drain pause in force. Name the evidence and force one
        # deploy: the script's already-at-main branch is the record's only writer
        # and the pause's only owner.
        from autofactory.selfdeploy import run_self_deploy, stale_record_reason

        state_dir = Path(self.cfg.app.paths.state_dir)
        running_head = code_identity()
        stale = stale_record_reason(
            state_dir,
            deployed=running_head,
            paused=self.scheduler.persisted_state() or {},
            now=time.time(),
        )
        if stale:
            try:
                recorded_head = read_deploy_state(state_dir / DEPLOY_STATE_FILE_NAME)
            except DeployCheckError:
                recorded_head = ""
            self.db.append_event(
                "deploy",
                "startup-reconcile",
                "deploy.record_stale",
                actor="startup-reconcile",
                payload={
                    "reason": stale,
                    "running_head": running_head,
                    "recorded_head": recorded_head,
                },
            )
            result = run_self_deploy(self.scheduled_context, force_reconcile=stale)
            logging.getLogger(__name__).info(
                "scheduler startup: reconcile %s: %s", result.outcome, result.detail
            )
        if cleared:
            try:
                self.scheduler.tick(max_dispatches=len(cleared))
            except Exception:  # noqa: BLE001 - the scheduler loop retries
                logging.getLogger(__name__).exception(
                    "post-deploy dispatch failed; the scheduler loop will retry"
                )
        superseded = self.db.supersede_pending_duplicates(actor="startup")
        for row in superseded:
            logging.getLogger(__name__).info(
                "voided duplicate pending gate %s for %s at %s; superseded by %s",
                row["gate_id"],
                row["item_id"],
                row["stage"],
                row["kept_gate_id"],
            )
        reconciled = self.db.reconcile_gates_with_retired_support(actor="startup")
        if reconciled:
            logging.getLogger(__name__).info(
                "reconciled %d orphaned gate(s): %s",
                len(reconciled),
                "; ".join(
                    f"{row['gate_id']} {row['action']} "
                    f"({row.get('host_item_id') or row['support_item_id']})"
                    for row in reconciled
                ),
            )
        orphans = self.db.void_gates_on_terminal_items(actor="startup")
        if orphans:
            logging.getLogger(__name__).info(
                "voided %d gate(s) left open on a terminal item: %s",
                len(orphans),
                "; ".join(
                    f"{row['gate_id']} ({row['item_id']} {row['item_status']})"
                    for row in orphans
                ),
            )
        repaired = self.db.repair_awaiting_without_owner_gate(actor="startup")
        if repaired:
            logging.getLogger(__name__).info(
                "repaired %d item(s) awaiting approval with no pending owner gate: %s",
                len(repaired),
                "; ".join(f"{row['item_id']} ({row['reason']})" for row in repaired),
            )
        released = self.db.repair_legacy_parked_items(actor="startup")
        if released:
            logging.getLogger(__name__).info(
                "re-queued %d item(s) parked by the legacy unknown-class rule: %s",
                len(released),
                "; ".join(f"{row['item_id']} ({row['reason']})" for row in released),
            )
        violations = health.awaiting_without_owner_gate(self.db)
        if violations:
            logging.getLogger(__name__).warning(
                "awaiting_without_owner_gate: %d item(s) await approval with no pending "
                "owner gate: %s",
                len(violations),
                ", ".join(row["item_id"] for row in violations),
            )
        waiting = health.production_waiting_on_delegation(self.db)
        if waiting:
            logging.getLogger(__name__).info(
                "%d production item(s) waiting on delegated support: %s",
                len(waiting),
                ", ".join(
                    f"{row['item_id']} -> {row['sentence']}" for row in waiting
                ),
            )
        try:
            wait_report = self.scheduler.wait_deadline_pass(now=time.time())
            self._startup_wait_sweep = wait_report
            if wait_report.get("resolved"):
                logging.getLogger(__name__).info(
                    "startup wait sweep: resolved=%d",
                    len(wait_report["resolved"]),
                )
        except Exception:  # noqa: BLE001 - startup must still return recovered work
            logging.getLogger(__name__).exception("startup wait sweep failed")
        return recovered

    def startup_wait_sweep(self) -> dict[str, Any]:
        """The wait sweep report from the last startup recovery pass."""
        return dict(self._startup_wait_sweep)

    def resolve_policy_gates(self) -> dict[str, Any]:
        """Auto-resolve switched-on owner gates with the live type, class and budget policy."""
        return self.scheduler.resolve_policy_gates()

    def _troubleshooting_episode_expired(
        self,
        item: Any,
        start_event: Any,
        deadline_s: float,
        *,
        now: float | None = None,
    ) -> bool:
        """True only when the episode's active time (not downtime/pause) exceeds its bound."""
        started = self._event_epoch(str(getattr(start_event, "ts", "") or ""))
        if not started:
            return False
        blocked = self._factory_blocked_reason()
        ts = time.time() if now is None else float(now)
        active_s = active_time.ActiveClock(self.db).active_age(
            "troubleshooting",
            f"{item.id}|{getattr(start_event, 'id', '')}|{getattr(start_event, 'ts', '')}",
            now=ts,
            started=started,
            eligible=not blocked,
            reason=blocked,
        )
        return active_s > float(deadline_s)

    def _creation_policy(self) -> GatePolicySnapshot:
        """The live snapshot a gate is decided from before it is written."""
        return GatePolicySnapshot(
            auto_approve=self._autonomy_store.resolve(),
            decision_classes=self._autonomy_store.resolve_classes(),
            budget=self.scheduler.budget_state(),
        )

    def _apply_startup_pause_policy(self, gates_before: set[str]) -> None:
        logger = logging.getLogger(__name__)
        state = self.scheduler.persisted_state()
        if state is None:
            logger.info("scheduler startup: no persisted state (first run); staying paused")
            return
        actor = str(state.get("actor") or "unknown")
        at = str(state.get("at") or "unknown")
        reason = str(state.get("reason") or "no reason recorded")
        if bool(state.get("paused")):
            logger.info(
                "scheduler startup: staying paused; last intentional state was paused by %s at %s (%s)",
                actor,
                at,
                reason,
            )
            return
        blocking = [
            gate
            for gate in self.db.list_gates()
            if gate.id not in gates_before
            and gate.gate_type in {GateType.UNKNOWN_EXCEPTION, GateType.FAILURE_TRIAGE}
            and gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
        ]
        if blocking:
            logger.info(
                "scheduler startup: staying paused; recovery opened %d gate(s): %s",
                len(blocking),
                "; ".join(
                    f"{gate.gate_type.value} {gate.id}: {gate.summary}"[:300]
                    for gate in blocking[:5]
                ),
            )
            return
        try:
            self.scheduler.resume(
                actor="startup-recovery",
                reason="last intentional state was running and recovery opened no gates",
                source="startup",
            )
        except SchedulerNotReadyError as exc:
            logger.info("scheduler startup: staying paused; %s", exc)
            return
        logger.info(
            "scheduler startup: auto-resumed; last intentional state was running "
            "(set by %s at %s) and recovery opened no gates",
            actor,
            at,
        )

    def recover_interrupted_items(self) -> list[str]:
        """Requeue items left ``running``/``troubleshooting`` by a previous daemon instance.

        A restart is usually the daemon's fault, not the item's, so the item goes
        back to the queue with its stage preserved and fresh retry budget. Only
        repeated restarts within one episode (no stage success, no gate approval)
        escalate to the operator.
        """
        recovered: list[str] = []
        try:
            closed = self.finish_orphan_stage_runs()
            if closed:
                logging.getLogger(__name__).info(
                    "closed %d orphan stage run(s) left open by a previous daemon", len(closed)
                )
        except Exception:  # noqa: BLE001 - recovery of items must still run
            logging.getLogger(__name__).exception("orphan stage-run sweep failed")
        try:
            relabeled = self._relabel_shutdown_killed_runs()
            if relabeled:
                logging.getLogger(__name__).info(
                    "relabeled %d shutdown-killed stage run(s) as interrupted", len(relabeled)
                )
        except Exception:  # noqa: BLE001 - recovery of items must still run
            logging.getLogger(__name__).exception("shutdown-run relabel failed")
        for status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
            for item in self.db.list_items(status=status.value):
                self._finish_stale_stage_runs(item)
                blocked = self._reconcile_interrupted_launch(item)
                if blocked:
                    blocked_events = [
                        e
                        for e in self._episode_events(item.id)
                        if e.event_type == "item.requeue_blocked"
                    ]
                    self.db.append_event(
                        "item",
                        item.id,
                        "item.requeue_blocked",
                        actor="runtime",
                        payload={
                            "reason": "restart reconcile blocked",
                            "stage": item.stage.value,
                            "prior_status": item.status.value,
                            "blocked": blocked[:2000],
                            "block_count": len(blocked_events) + 1,
                        },
                    )
                    logging.getLogger(__name__).warning(
                        "restart requeue blocked for %s: %s", item.id, blocked
                    )
                    if len(blocked_events) + 1 >= RESTART_REQUEUE_LIMIT:
                        self._open_gate_safely(
                            item,
                            GateType.UNKNOWN_EXCEPTION,
                            f"autofactoryd restarted {len(blocked_events) + 1} times but "
                            f"{item.title} could not be reconciled: {blocked}"[:300],
                            {
                                "stage": item.stage.value,
                                "reason": "restart reconcile blocked",
                                "blocked": blocked[:2000],
                                "block_count": len(blocked_events) + 1,
                            },
                        )
                        recovered.append(item.id)
                    continue
                if self._last_run_paused(item):
                    # A pause stopped the turn, not the work: requeue it as such.
                    try:
                        requeue_paused_item(self.db, item, actor="runtime")
                        recovered.append(item.id)
                    except Exception:  # noqa: BLE001 - leave the row visible
                        logging.getLogger(__name__).exception(
                            "could not requeue paused item %s", item.id
                        )
                    continue
                if item.track is not Track.PRODUCTION:
                    try:
                        self.db.transition_item(
                            item.id,
                            to_status=ItemStatus.QUEUED,
                            expected_status=item.status,
                            updates={
                                "retry_count": 0,
                                "last_error_sig": "",
                                "next_retry_at": 0.0,
                            },
                            actor="runtime",
                            reason=(
                                f"daemon restart reclaimed support work in {item.stage.value}"
                            )[:300],
                        )
                        self.db.append_event(
                            "item",
                            item.id,
                            "support.reclaimed",
                            actor="runtime",
                            payload={
                                "stage": item.stage.value,
                                "prior_status": item.status.value,
                            },
                        )
                        recovered.append(item.id)
                    except Exception:  # noqa: BLE001 - log and leave the row visible
                        logging.getLogger(__name__).exception(
                            "could not reclaim interrupted support item %s", item.id
                        )
                    continue
                prior_restarts = [
                    e
                    for e in self._episode_events(item.id)
                    if e.event_type == "item.requeued"
                    and str(e.payload.get("reason", "")) == "daemon restart"
                ]
                logging.getLogger(__name__).info(
                    "recovered interrupted item %s left %s in %s (restart %d/%d)",
                    item.id,
                    item.status.value,
                    item.stage.value,
                    len(prior_restarts) + 1,
                    RESTART_REQUEUE_LIMIT,
                )
                if len(prior_restarts) >= RESTART_REQUEUE_LIMIT:
                    self._open_gate_safely(
                        item,
                        GateType.UNKNOWN_EXCEPTION,
                        f"autofactoryd restarted {len(prior_restarts) + 1} times while "
                        f"{item.title} was {item.status.value} in {item.stage.value}",
                        {
                            "stage": item.stage.value,
                            "reason": "daemon restart",
                            "restart_count": len(prior_restarts) + 1,
                        },
                    )
                else:
                    self.db.transition_item(
                        item.id,
                        to_status=ItemStatus.QUEUED,
                        expected_status=item.status,
                        updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
                        actor="runtime",
                        reason=(
                            f"daemon restart requeued {item.status.value} in {item.stage.value} "
                            f"({len(prior_restarts) + 1}/{RESTART_REQUEUE_LIMIT})"
                        ),
                    )
                    self.db.append_event(
                        "item",
                        item.id,
                        "item.requeued",
                        actor="runtime",
                        payload={
                            "reason": "daemon restart",
                            "stage": item.stage.value,
                            "prior_status": item.status.value,
                            "restart_count": len(prior_restarts) + 1,
                        },
                    )
                recovered.append(item.id)
        return recovered

    # ---- stall supervision & health ----
    def run_watch_pass(self, *, dry_run: bool = False, apply_repairs: bool = False) -> Any:
        """One watch pass against the live store; the allowlist stays opt-in."""
        from autofactory.watch.handler import run_watch

        return run_watch(
            self.scheduled_context, dry_run=dry_run, apply_repairs=apply_repairs
        )

    def escalate_watch_finding(self, finding: Any) -> dict[str, Any]:
        from autofactory.watch.handler import escalate_finding

        return escalate_finding(self.scheduled_context, finding)

    def health_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        """Read-only health surface: stalled runs, starved items, stuck gates."""
        sched = self.cfg.app.scheduler
        budget = self.scheduler.budget_state()
        return health.snapshot(
            self.db,
            now=now,
            paused=self.scheduler.paused,
            budget_stopped=budget.get("status") == "stop",
            stall_silence_s=getattr(sched, "stall_silence_s", 900.0),
            queue_starve_s=getattr(sched, "queue_starve_s", 900.0),
            support_queue_alert_depth=getattr(sched, "support_queue_alert_depth", 3),
            gate_stuck_s=getattr(sched, "gate_stuck_s", 3600.0),
            free_nodes=count_free_nodes(self.db),
            support_verification_boot=bool(
                getattr(sched, "support_verification_boot", True)
            ),
            scheduler_limits=self.scheduler.limits_report(),
            deploy_fence=self.scheduler.deploy_fence(),
            update_pending=update_pending(
                Path(self.cfg.app.paths.state_dir),
                Path(self.cfg.app.paths.repo_dir),
                refresh=False,
            ).to_dict(),
            skip_reasons=self.scheduler.skip_reasons,
        )

    def health_snapshot_cached(self, *, fresh: bool = False) -> dict[str, Any]:
        """The request path's health read: the last published snapshot.

        A plain read never sweeps.  It serves the snapshot the background
        supervisor published on its last ``supervise_stalls`` tick (or the one
        stored at startup), however old, stamped with ``computed_at``,
        ``computed_at_iso`` and its own ``cache_age_s``.  ``fresh=True``
        (``?fresh=1``) is the only path that sweeps here; concurrent callers
        join that single sweep, and its result becomes the served snapshot.
        The live scheduler tick publishes its supervision sweep here, so the
        board's status build reuses it instead of sweeping twice.
        """
        while True:
            with self._health_lock:
                if not fresh:
                    return self._health_copy(now=time.monotonic())
                event = self._health_sweep
                if event is None:
                    event = self._health_sweep = threading.Event()
                    self._health_error = None
                    break
            event.wait()
            with self._health_lock:
                error = self._health_error
                computed = self._health_snap is not None
            if error is not None:
                raise error
            if computed:
                return self._health_copy(now=time.monotonic())
            # That sweep failed before any snapshot existed; join the next one.
        try:
            snap = self.health_snapshot()
            self._cache_health_snapshot(snap)
        except BaseException as exc:
            with self._health_lock:
                self._health_error = exc
            raise
        finally:
            with self._health_lock:
                self._health_sweep = None
            event.set()
        return self._health_copy(now=time.monotonic())

    def _cache_health_snapshot(self, snap: dict[str, Any]) -> None:
        with self._health_lock:
            self._health_snap = snap
            self._health_computed_wall = time.time()
            self._health_computed_mono = time.monotonic()
            self._health_error = None

    def refresh_health_cache(self) -> dict[str, Any]:
        """Sweep once and publish the result as the snapshot requests serve."""
        snap = self.health_snapshot()
        self._cache_health_snapshot(snap)
        return snap

    def _health_copy(self, *, now: float) -> dict[str, Any]:
        # Callers may already hold ``_health_lock`` (``health_snapshot_cached``
        # reads under it), so this reads the published fields without locking.
        stored = self._health_snap
        if stored is None:
            snap = empty_health_snapshot()
            snap["computed_at"] = None
            snap["computed_at_iso"] = None
            snap["cache_age_s"] = None
            return snap
        snap = dict(stored)
        snap["computed_at"] = self._health_computed_wall
        snap["computed_at_iso"] = (
            datetime.fromtimestamp(self._health_computed_wall, timezone.utc)
            .isoformat()
            .replace("+00:00", "Z")
        )
        snap["cache_age_s"] = round(max(0.0, now - self._health_computed_mono), 3)
        return snap

    def set_board_builder(self, builder: Callable[[], Any] | None) -> None:
        self._board_builder = builder

    def refresh_board_snapshot(self) -> Any:
        """Rebuild the request-path board snapshot off the request thread."""
        builder = self._board_builder
        if builder is None:
            return None
        return builder()

    def sweep_stale_leases(self) -> StaleLeaseReapReport | None:
        """Run the verified stale-lease reap, at most once per ``STALE_LEASE_SWEEP_S``.

        A lease ends at the earlier of its TTL and its item leaving ``running``;
        the reaper still releases only after proving a clean reap on every node,
        so an unreachable node keeps its lease held (fail closed).
        """
        stamp = time.monotonic()
        if stamp - self._last_lease_sweep < STALE_LEASE_SWEEP_S:
            return None
        self._last_lease_sweep = stamp
        report = self.lease_manager.reap_and_expire_stale_leases(actor="supervisor")
        if not isinstance(report, StaleLeaseReapReport):
            return None
        for released in report.released:
            logging.getLogger(__name__).info(
                "released lease %s on %s: %s",
                released.id,
                ",".join(released.node_ids),
                released.release_reason,
            )
        for failure in report.failed:
            logging.getLogger(__name__).warning(
                "lease %s on %s stays held: %s",
                failure.lease.id,
                ",".join(failure.lease.node_ids),
                failure.reason,
            )
        return report

    def _factory_blocked_reason(self, budget: Mapping[str, Any] | None = None) -> str:
        """Why the factory cannot progress work now; empty when it can."""
        if self.scheduler.paused:
            return "scheduler_paused"
        fence = self.scheduler.deploy_fence()
        if fence.pending:
            return "deploy_pending"
        state = self.scheduler.budget_state() if budget is None else budget
        if state.get("status") == "stop":
            return "at_spend_budget"
        try:
            limits = self.scheduler.limits_report()
        except Exception:  # noqa: BLE001 - a missing limit report is not a block
            limits = {}
        if limits.get("zero_caps"):
            return "cap_zero"
        counts = limits.get("counts") or {}
        if counts.get("queued") and limits.get("binding"):
            return str(limits.get("binding"))
        try:
            if counts.get("queued") and count_free_nodes(self.db) <= 0:
                return "insufficient_nodes"
        except Exception:  # noqa: BLE001 - capacity probe failure is not evidence
            pass
        return ""

    def supervise_stalls(self, *, now: float | None = None) -> dict[str, Any]:
        """Fail stale runs with recorded evidence and record why a queued item waits."""
        try:
            self.scheduler.sync_active_clocks(now=now)
        except Exception:  # noqa: BLE001 - clock accounting must not stop supervision
            logging.getLogger(__name__).exception("active-time sync failed")
        snap = self.health_snapshot(now=now)
        # Publish this sweep so the board snapshot's status build, which runs
        # later in the same tick, reuses it instead of sweeping health again.
        with self._health_lock:
            if self._health_sweep is None:
                self._health_snap = snap
                self._health_computed_wall = time.time()
                self._health_computed_mono = time.monotonic()
        try:
            self.sweep_stale_leases()
        except Exception:  # noqa: BLE001 - supervision must not fail on a lease retry
            logging.getLogger(__name__).exception("stale-lease sweep failed")
        sched = self.cfg.app.scheduler
        max_attempts = int(getattr(sched, "stall_max_attempts", 2))
        support_max_attempts = int(getattr(sched, "support_max_attempts", 3))
        # A legacy row already past its attempt bound is paused here, not left to
        # sit in the queue behind an invisible dispatch skip.
        for queued in self.db.list_items(
            status=ItemStatus.QUEUED.value, track=Track.SUPPORT.value
        ):
            if queued.retry_count < support_max_attempts:
                continue
            if self._holds_lease(queued.id):
                continue
            self._park_support_item(
                queued,
                attempt=queued.retry_count,
                max_attempts=support_max_attempts,
                error_class="attempt_bound",
                error_sig=queued.last_error_sig,
                detail="dispatch refused: attempt bound already exhausted",
            )
        ladder = tuple(getattr(sched, "retry_backoff_s", (60.0, 300.0, 900.0))) or (60.0,)
        for run in snap["stalled_runs"]:
            item = self.db.get_item(run["item_id"])
            prior = [
                event
                for event in self.db.list_recent_events(
                    entity_type="item", entity_id=run["item_id"], limit=500
                )
                if event.event_type == "factory.stall"
            ]
            attempt = len(prior) + 1
            reason = (
                f"stalled: {run['reason']}; elapsed {run['elapsed_s']}s, "
                f"last progress {run['last_progress_at']}"
            )
            teardown = self._teardown_finished_run(
                run["run_id"], actor="supervisor", why="stalled run"
            )
            try:
                self.db.finish_stage_run(
                    run["run_id"],
                    status="failed",
                    error_class="stalled",
                    error_detail=(reason + teardown_note(teardown))[:2000],
                    output={"teardown": teardown} if teardown else None,
                    actor="supervisor",
                )
            except Exception:  # noqa: BLE001 - one bad row must not stop the sweep
                logging.getLogger(__name__).exception(
                    "could not close stalled stage run %s", run["run_id"]
                )
                continue
            action = "failed_only"
            if item is not None and item.status is ItemStatus.RUNNING:
                result = _StageFailure(
                    error=reason, error_class="stalled", detail=reason
                )
                try:
                    if attempt >= max_attempts:
                        action = "escalated"
                        # Triage closes out an already-failed run: recovery, not a
                        # new dispatch, so a paused scheduler must not fence it.
                        self._async(
                            lambda it, r=result: self._begin_troubleshooting(it, r),
                            dispatch=False,
                        )(item)
                    elif item.track is Track.PRODUCTION:
                        backoff = float(ladder[min(attempt - 1, len(ladder) - 1)])
                        self.db.transition_item(
                            item.id,
                            to_status=ItemStatus.QUEUED,
                            expected_status=ItemStatus.RUNNING,
                            updates={
                                "retry_count": item.retry_count + 1,
                                "last_error_sig": self._failure_signature(
                                    item.stage, "stalled", reason
                                ),
                                "next_retry_at": time.time() + backoff,
                            },
                            actor="supervisor",
                            reason=(
                                f"deferred: stalled run {run['run_id']} retry {attempt} "
                                f"in {backoff:.0f}s"
                            )[:300],
                        )
                        action = "retried"
                    else:
                        self._retry_support_transient(item, result)
                        action = "retried"
                except Exception:  # noqa: BLE001 - evidence still gets recorded
                    logging.getLogger(__name__).exception(
                        "could not retry stalled item %s", run["item_id"]
                    )
                    action = "retry_failed"
            self.db.append_event(
                "run",
                run["run_id"],
                "factory.stall",
                actor="supervisor",
                payload={**run, "attempt": attempt, "action": action},
            )
        for wait in snap["starved_items"]:
            seen = [
                event
                for event in self.db.list_recent_events(
                    entity_type="item", entity_id=wait["item_id"], limit=500
                )
                if event.event_type == "factory.starve"
                and str(event.payload.get("since", "")) == wait["since"]
            ]
            if seen:
                continue
            self.db.append_event(
                "item",
                wait["item_id"],
                "factory.starve",
                actor="supervisor",
                payload=wait,
            )
        # A run whose item already left ``running`` (a gate transition, a requeue)
        # can never finish; close it so health and the log do not carry a phantom.
        cutoff = (time.time() if now is None else float(now)) - 60.0
        for run in self.db.list_stage_runs():
            if run.finished_at or self._event_epoch(run.started_at) > cutoff:
                continue
            current = self.db.get_item(run.item_id)
            if current is not None and current.status in (
                ItemStatus.RUNNING,
                ItemStatus.TROUBLESHOOTING,
            ):
                continue
            if run.stage in HOLDING_STAGES or run.stage is Stage.DISCOVERY:
                # A Discovery review runs while its card stays queued: the item's
                # status is not evidence the run died. Its claim TTL frees it.
                continue
            if run.stage is Stage.WATCH:
                # A watch decision turn runs against a card that stays queued (or
                # running): its own decision bound closes it, never the item
                # status. The startup sweep still closes one left by a restart.
                continue
            detail = (
                f"item left {current.status.value if current else 'missing'} while "
                "this run was open"
            )
            teardown = self._teardown_finished_run(
                run.id, actor="supervisor", why="orphan run"
            )
            try:
                self.db.finish_stage_run(
                    run.id,
                    status="interrupted",
                    error_class="item_left_running",
                    error_detail=(detail + teardown_note(teardown))[:2000],
                    output={"teardown": teardown} if teardown else None,
                    actor="supervisor",
                )
            except Exception:  # noqa: BLE001 - the sweep must keep going
                logging.getLogger(__name__).exception(
                    "could not close orphan stage run %s", run.id
                )
                continue
            self.db.append_event(
                "run",
                run.id,
                "factory.orphan_run",
                actor="supervisor",
                payload={
                    "item_id": run.item_id,
                    "status": current.status.value if current else "",
                    "reason": detail,
                },
            )
        try:
            resolver_mod.sweep(
                self.db,
                self.cfg,
                snap,
                actor="resolver",
                autonomy=self._autonomy_store,
                blocked_reason=self._factory_blocked_reason(),
            )
        except Exception:  # noqa: BLE001 - the supervisor sweep must keep going
            logging.getLogger(__name__).exception("resolver sweep failed")
        self._cache_health_snapshot(snap)
        return snap

    def reconcile_cluster(self) -> Any:
        return self.executor.reconcile_on_startup(lease_manager=self.lease_manager)

    def start_background_loops(
        self, *, scheduler_interval_s: float, probe_interval_s: float
    ) -> None:
        self._background.scheduler_interval_s = float(scheduler_interval_s)
        self._background.probe_interval_s = float(probe_interval_s)
        # Startup kick: the deploy check gets a head start before the first tick.
        try:
            self._scheduled.pass_due()
        except Exception:  # noqa: BLE001 - the loop retries on its own cadence
            logging.getLogger(__name__).exception("scheduled startup pass failed")
        # Warm the cache so the first request already has a snapshot to serve.
        try:
            self.refresh_health_cache()
        except Exception:  # noqa: BLE001 - the loop retries on its own cadence
            logging.getLogger(__name__).exception("health startup refresh failed")
        self._background.start()

    def stop_background_loops(self) -> None:
        self._background.stop()

    def shutdown(self) -> None:
        self.begin_shutdown()
        self.stop_background_loops()
        self._scheduled.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.db.close_thread_connection()
