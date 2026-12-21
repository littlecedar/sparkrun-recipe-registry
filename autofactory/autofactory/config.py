"""Fail-closed TOML configuration loader for autofactory.

All cluster addresses, hostnames, SSH identities, and runtime state paths live
outside the tracked git repository under ``~/.config/autofactory/`` (or
``AUTOFACTORY_CONFIG_DIR``).  This module intentionally contains zero hardcoded
cluster addresses or fallback fleet topologies.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import schedules as schedule_store
from .autonomy import POLICY_GATE_TYPES, default_auto_approve
from .intake import DEFAULT_KINDS as INTAKE_DEFAULT_KINDS, IntakePolicy
from .models import (
    DEFAULT_ITEM_BUDGET_H,
    DEFAULT_ITEM_BUDGET_USD,
    ConfigError,
    ItemKind,
    NodeRole,
)
from .repin import DEFAULT_REPIN_LIMITS, REPIN_LIMIT_ENV, REPIN_LIMIT_KEYS, RepinLimits
from .schedules import ScheduleError, TaskSchedule

_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HOST_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]+$")
# Canonical per-stage budget defaults (max_cost_usd, max_time_s); the runner's
# DEFAULT_STAGE_SPECS derives its numbers from this table.
OMP_STAGE_DEFAULTS: dict[str, tuple[float, int]] = {
    "discovery": (1.0, 1800),
    "fit": (0.75, 1800),
    "preprod": (2.5, 1800),
    "inclusion": (1.0, 1800),
    "troubleshooting": (0.50, 1800),
    "backlog": (0.25, 1800),
    "researching": (0.75, 1800),
    "authoring": (2.0, 1800),
    "verifying": (0.75, 1800),
    # One bounded review turn over the deterministic census's top findings.
    "updates": (0.50, 600),
    # One bounded watch decision turn: choose an allowlisted repair or decline.
    "watch": (0.50, 600),
    "resolver": (2.0, 2400),
    "resolver_review": (2.0, 2400),
    # One bounded read-only review turn over one Discovery card.
    "discovery_review": (0.50, 600),
    # One bounded adjudication of a deterministic screen refusal: the card, the
    # fired signals, the family's shipped arms and a census brief, in one answer.
    "discovery_screen_review": (0.10, 120),
}
# Stages whose default model role differs from omp.default_model.  The reviewer
# must never resolve to the resolver's own model, or a same-model review could
# not be told apart from an independent one.
_STAGE_MODEL_DEFAULTS: dict[str, str] = {
    "resolver_review": "@plan",
    "discovery_review": "@task",
    "discovery_screen_review": "@task",
}

_APP_TOP_KEYS = frozenset(
    {
        "server",
        "paths",
        "omp",
        "scheduler",
        "sparkrun",
        "github",
        "troubleshooting",
        "logs",
        "gates",
        "resolver",
        "budget",
        "gc",
        "watch",
        "repo_sync",
        "registry_sync",
        "discovery",
        "storage",
    }
)
_STORAGE_KEYS = frozenset(
    {
        "cap_bytes",
        "buffer_bytes",
        "mount",
        "probe_host",
        "node_target_path",
        "node_floor_free_bytes",
        "sentinel",
        "preauthorized",
    }
)
_BUDGET_KEYS = frozenset({"file", "item_allowed_h", "item_allowed_usd"})
_RESOLVER_KEYS = frozenset(
    {
        "turn_cost_usd",
        "turn_time_s",
        "case_cost_usd",
        "case_time_h",
        "grace_s",
        "stuck_s",
        "repeat_n",
    }
)
_GATES_KEYS = frozenset(
    {
        "auto_approve",
        "technical_self_resolve",
        "technical_max_self_repairs",
        "technical_park_on_exhaustion",
    }
)
_WATCH_KEYS = frozenset(
    {
        "auto_repair",
        "shared_checkout_path",
        "boot_silence_s",
        "absence_grace_s",
        "finalize_grace_s",
        "heartbeat_fresh_s",
        "decisions",
        "gap_drain_alert_s",
        "pr_stale_s",
    }
)
_WATCH_DECISION_KEYS = frozenset({"timeout_s", "budget_usd", "pass_budget_usd"})
_REPO_SYNC_KEYS = frozenset({"enabled", "path", "remote", "branch"})
_REGISTRY_SYNC_KEYS = frozenset({"enabled", "registries", "branch", "interval_s"})
_DISCOVERY_KEYS = frozenset({"review_per_sweep"})
# A registry name is a directory component under sparkrun's cache, never a path.
_REGISTRY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_SELF_DEPLOY_KEYS = frozenset(
    {"enabled", "interval_s", "retry_after_s", "max_attempts_per_head", "deploy_script"}
)
_GC_KEYS = frozenset(
    {
        "enabled",
        "interval_s",
        "pr_card_grace_s",
        "receipt_grace_s",
        "shipped_card_grace_s",
        "reclaim_grace_hours",
        "branch_grace_s",
        "dry_run",
    }
)
_LOGS_KEYS = frozenset(
    {
        "host",
        "port",
        "backlog_lines",
        "backlog_bytes",
        "max_line_bytes",
        "idle_ttl_s",
        "grace_s",
        "max_channel_s",
        "max_channels",
        "persist_bytes",
        "reconnect_max_s",
    }
)
_TROUBLESHOOTING_KEYS = frozenset(
    {
        "actor",
        "max_attempts",
        "max_reassessments",
        "episode_deadline_s",
        "dispatcher",
    }
)
_SERVER_KEYS = frozenset({"host", "port", "health_cache_s"})
_PATHS_KEYS = frozenset({"repo_dir", "state_dir"})
_OMP_KEYS = frozenset({"binary", "default_model", "stages"})
_OMP_STAGE_KEYS = frozenset({"model", "max_cost_usd", "max_time_s"})
_REPIN_KEYS = frozenset(REPIN_LIMIT_KEYS)
_REPIN_DEFAULTS = {key: getattr(DEFAULT_REPIN_LIMITS, key) for key in REPIN_LIMIT_KEYS}
_SCHEDULER_KEYS = frozenset(
    {
        "poll_interval_s",
        "fleet_probe_ttl_s",
        "discovery_interval_s",
        "time_zone",
        "tasks",
        "max_parallel_runs",
        "pool_capacity",
        "merge_lane_cap",
        "merge_queue_fill",
        "merge_queue_depth",
        "merge_batch",
        "max_retries",
        "retry_backoff_s",
        "lease_ttl_s",
        "priority_models",
        "support_dispatch",
        "resume_grant",
        "support_max_runs",
        "support_overflow_runs",
        "support_max_attempts",
        "support_max_episode_cost_usd",
        "support_verification_boot",
        "stall_silence_s",
        "stall_max_attempts",
        "queue_starve_s",
        "support_queue_alert_depth",
        "gate_stuck_s",
        "intake",
        "repin",
        "self_deploy",
        "repair_batch",
    }
)
_INTAKE_KEYS = frozenset(
    {
        "enabled",
        "min_interval_s",
        "per_tick",
        "per_day",
        "kinds",
        "min_age_s",
        "max_in_flight",
    }
)
_REPAIR_BATCH_KEYS = frozenset({"enabled", "batch_size"})
_MERGE_BATCH_KEYS = frozenset(
    {
        "enabled",
        "batch_size",
        "max_gate_runs",
        "queue_retries",
        "drain_drift_ratio",
        "drain_sample",
    }
)
_SPARKRUN_KEYS = frozenset({"binary", "home_override"})
_GITHUB_KEYS = frozenset({"remote", "base_branch", "branch_prefix", "gh_binary"})

_FLEET_TOP_KEYS = frozenset({"cluster", "nodes"})
_CLUSTER_KEYS = frozenset(
    {
        "name",
        "ssh_user",
        "head_node_id",
        "remote_stage_dir",
        "beegfs_mount",
        "beegfs_hf_hub",
        "ssh_connect_timeout_s",
        "ssh_server_alive_interval_s",
        "ssh_server_alive_count_max",
        "ssh_identity_file",
        "sparkrun_home",
    }
)
_NODE_KEYS = frozenset(
    {
        "node_id",
        "host",
        "role",
        "memory_gib",
        "ssh_port",
        "ssh_host",
        "gpu_arch",
        "memory_risky_exclude",
    }
)


def default_config_dir() -> Path:
    """Return the untracked operator config directory."""
    env_dir = os.environ.get("AUTOFACTORY_CONFIG_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".config" / "autofactory"


def default_state_dir() -> Path:
    """Return the default out-of-tree runtime state directory."""
    return Path.home() / ".local" / "share" / "autofactory"


@dataclass(frozen=True)
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8420
    # Accepted but ignored: the background supervisor publishes a health
    # snapshot each tick; requests always serve it and ?fresh=1 forces a sweep.
    health_cache_s: float = 5.0


@dataclass(frozen=True)
class PathsConfig:
    repo_dir: Path
    state_dir: Path

    @property
    def db_path(self) -> Path:
        return self.state_dir / "factory.db"

    @property
    def workspaces_dir(self) -> Path:
        return self.state_dir / "workspaces"

    @property
    def receipts_dir(self) -> Path:
        return self.state_dir / "receipts"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def sessions_dir(self) -> Path:
        return self.state_dir / "sessions"


@dataclass(frozen=True)
class OmpStageBudget:
    model: str
    max_cost_usd: float
    max_time_s: int


@dataclass(frozen=True)
class OmpConfig:
    binary: str
    default_model: str
    stages: dict[str, OmpStageBudget]
    # Which steps had a model or a budget actually written in config.toml, so a
    # real pin can be told from a loader-supplied default. The live roles file
    # outranks both.
    configured_models: frozenset[str] = frozenset()
    configured_budgets: frozenset[str] = frozenset()

    def budget_for(self, stage: str) -> OmpStageBudget:
        if stage not in self.stages:
            raise ConfigError(f"unknown omp stage budget: {stage!r}")
        return self.stages[stage]


@dataclass(frozen=True)
class ResumeGrantConfig:
    # A delegated resume an operator mints once for an agent to spend later.
    ttl_s: float = 43200.0


@dataclass(frozen=True)
class SelfDeployConfig:
    """``[scheduler.self_deploy]``: update and restart a paused or idle queue.

    ``enabled`` defaults on because the owner asked for the behaviour: a pending
    update must not need a person to deploy it, whether the queue is paused or
    simply has no live stage run. The script is resolved against the running
    checkout's ``autofactory/`` project when relative; the drain, backup,
    restart and pause rules stay in that script.
    """

    enabled: bool = True
    interval_s: float = 300.0
    retry_after_s: float = 900.0
    max_attempts_per_head: int = 3
    deploy_script: str = "bin/autofactory-deploy"


@dataclass(frozen=True)
class RepairBatchConfig:
    """One repair card per mechanical failure class instead of one per PR."""

    enabled: bool = True
    batch_size: int = 4


@dataclass(frozen=True)
class MergeBatchConfig:
    """Intelligent merge-queue batches (default on; kill-switchable).

    ``batch_size=0`` derives the cap from GitHub's queue
    ``maximumEntriesToMerge``; a positive value is an optional explicit cap.
    """

    enabled: bool = True
    batch_size: int = 0
    max_gate_runs: int = 4
    queue_retries: int = 2
    drain_drift_ratio: float = 0.5
    drain_sample: int = 5


@dataclass(frozen=True)
class SchedulerConfig:
    poll_interval_s: float = 10.0
    fleet_probe_ttl_s: float = 20.0
    discovery_interval_s: float = 21600.0
    # Fixed-hour schedules and ``Run now`` render in this zone; validated at load.
    time_zone: str = "America/Detroit"
    # The ``[scheduler.tasks.<name>]`` layer, already merged with schedules.toml.
    tasks: dict[str, TaskSchedule] = field(default_factory=dict)
    max_parallel_runs: int = 4
    # The worker pool is created at this size; live caps may rise to it without
    # a restart. Raising it is a config edit plus daemon restart.
    pool_capacity: int = 64
    # Optional upper bound on merge jobs in flight: ``None`` (the shipped
    # default) means no cap beyond the scheduler's single-flight merge dispatch,
    # which runs at most one merge job at a time; a positive integer caps it.
    # Raising it is a config edit plus restart, or a live ``merge_lane_cap``
    # key in scheduler-limits.json.
    merge_lane_cap: int | None = None
    # Fill GitHub's merge queue from every ready PR instead of landing one PR
    # per merge-lane slot. The depth tracks the queue's configured depth on
    # GitHub (20 today); raise both together. The queue still merges one merge
    # group at a time, so this buys a continuously fed queue, not parallel
    # merges. Enabled by the owner's directive (2026-12-11) that the queue must
    # be kept full; fail-closed on every unreadable probe, and no arm without a
    # required ``gate`` check.
    merge_queue_fill: bool = True
    merge_queue_depth: int = 20
    max_retries: int = 3
    retry_backoff_s: tuple[float, ...] = (60.0, 300.0, 900.0)
    lease_ttl_s: float = 1800.0
    priority_models: dict[str, int] = field(default_factory=dict)
    support_dispatch: bool = True
    support_max_runs: int = 1
    # The legacy pair seeds the default support track cap once; the live lever
    # afterwards is ``tracks.support`` (scheduler-limits.json).
    support_overflow_runs: int = 1
    support_max_attempts: int = 3
    # The episode's cost stop: the only episode bound, accumulating over the
    # item's whole life until an operator transition restarts it.
    support_max_episode_cost_usd: float = 10.0
    support_verification_boot: bool = True
    # A run with no progress event and no live pid for this long is stale.
    stall_silence_s: float = 900.0
    stall_max_attempts: int = 2
    queue_starve_s: float = 900.0
    # A repeated dispatch deferral (same reason and blockers) re-enters at most
    # this often; each repeat only bumps the deferral counter.
    deferral_cooldown_s: float = 60.0
    support_queue_alert_depth: int = 3
    gate_stuck_s: float = 3600.0
    # The legacy ``[scheduler.intake]`` table, kept one release so startup can
    # migrate it into the stage-policy store and strip it from config.toml. The
    # live scheduler never reads it; None means the table was absent.
    legacy_intake: IntakePolicy | None = None
    # Re-pin promotion ceilings; each value carries where it came from
    # (``default``, ``file`` or ``env``) for the refusal and status surfaces.
    repin: RepinLimits = field(default_factory=lambda: DEFAULT_REPIN_LIMITS)
    # A grant is valid for longer than the 120 s click-through so an operator
    # can hand its token to an agent that runs after the pause is set.
    resume_grant: ResumeGrantConfig = field(default_factory=ResumeGrantConfig)
    # The paused-queue self-deploy; the owner asked for it on by default.
    self_deploy: SelfDeployConfig = field(default_factory=SelfDeployConfig)
    # Mechanical merge repairs share one card per failure class.
    repair_batch: RepairBatchConfig = field(default_factory=RepairBatchConfig)
    # Intelligent merge-queue batches: default on, queue-derived max batch size.
    merge_batch: MergeBatchConfig = field(default_factory=MergeBatchConfig)


@dataclass(frozen=True)
class LogsConfig:
    """Loopback logging-daemon settings (channels, backlog, persistence)."""

    host: str = "127.0.0.1"
    port: int = 8422
    backlog_lines: int = 1000
    backlog_bytes: int = 262144
    max_line_bytes: int = 65536
    idle_ttl_s: float = 120.0
    grace_s: float = 300.0
    max_channel_s: float = 43200.0
    max_channels: int = 8
    persist_bytes: int = 16 * 1024 * 1024
    reconnect_max_s: float = 15.0
    heartbeat_s: float = 60.0


@dataclass(frozen=True)
class SparkrunConfig:
    binary: str = "sparkrun"
    home_override: Path | None = None


@dataclass(frozen=True)
class GitHubConfig:
    remote: str = "origin"
    base_branch: str = "main"
    branch_prefix: str = "autofactory"
    gh_binary: str = "gh"


@dataclass(frozen=True)
class TroubleshootingConfig:
    """Bounded automatic troubleshooting settings.

    ``actor`` is a distinct agent identity (never ``operator``) recorded on
    every automatic event and escalation gate opened by triage.
    """

    actor: str = "triage-agent"
    max_attempts: int = 3
    max_reassessments: int = 2
    episode_deadline_s: int = 7200
    dispatcher: str = "inline"


@dataclass(frozen=True)
class GatesConfig:
    """Initial per-type owner-gate autonomy defaults; ``gate-autonomy.json`` overrides.

    Missing entry = ``True`` (the operator's autonomy directive). A type set to
    ``False`` keeps its gates pending for the operator.
    """

    auto_approve: dict[str, bool] = field(default_factory=default_auto_approve)
    technical_self_resolve: bool = True
    technical_max_self_repairs: int = 3
    technical_park_on_exhaustion: bool = True


@dataclass(frozen=True)
class BudgetConfig:
    """Seeds for the live budget document, read once when it is first created."""

    # Empty means ``budget.json`` under ``paths.state_dir``.
    file: str = ""
    item_allowed_h: float = DEFAULT_ITEM_BUDGET_H
    item_allowed_usd: float = DEFAULT_ITEM_BUDGET_USD


@dataclass(frozen=True)
class ResolverConfig:
    """Fallback per-turn ceilings and trigger timings; the budget store wins.

    The case pair is the whole conversation's allowance, written once onto the
    case item at creation. Ten dollars funds two full-ceiling turns; the turn
    ceiling bounds any overshoot.
    """

    turn_cost_usd: float = 5.0
    turn_time_s: int = 4 * 3600
    case_cost_usd: float = 10.0
    case_time_h: float = 24.0
    grace_s: float = 900.0
    stuck_s: float = 3600.0
    repeat_n: int = 3


@dataclass(frozen=True)
class GcConfig:
    """Board dismissal and receipt retention for the ``gc-sweep`` task."""

    enabled: bool = True
    interval_s: float = 3600.0
    pr_card_grace_s: float = 3600.0
    receipt_grace_s: float = 86400.0
    shipped_card_grace_s: float = 10800.0
    # A superseded image/weight stays put this long after the re-pin ships.
    reclaim_grace_hours: float = 24.0
    # A branch outlives its PR by this long before the sweep may delete it, so
    # post-merge readers keep their ref for a day.
    branch_grace_s: float = 86400.0
    dry_run: bool = False


@dataclass(frozen=True)
class WatchDecisionsConfig:
    """Bounds on one watch decision call and on one acting pass.

    Never a count: a decision is bounded by wall clock and money, and a pass
    stops before the next row when the remaining money cannot pay one worst
    case decision.
    """

    timeout_s: int = 900
    budget_usd: float = 0.25
    pass_budget_usd: float = 1.00


@dataclass(frozen=True)
class WatchConfig:
    """The shared operator clone the off-main detector watches."""

    # Deterministic class repairs run inside the watch timer; model decisions
    # stay explicit (never in CANDIDATE_REPAIRS).
    auto_repair: bool = True
    shared_checkout_path: Path = field(
        default_factory=lambda: Path("~/src/sparkrun-recipe-registry").expanduser()
    )
    # Seconds a live child may go without log or io movement before the ladder
    # calls it stalled. 150 s is the longest silent stretch across the 46 boots
    # that reached healthy (2026-11-03, every watchdog receipt on the head).
    boot_silence_s: float = 150.0
    # A run whose container was never seen is not dead on absent scans; past
    # this much running time the absence becomes a warning finding instead.
    absence_grace_s: float = 900.0
    # Deliberate teardown (the run's finalizing marker or receipt) is expected
    # for this long before a stuck finalizer becomes a dead run.
    finalize_grace_s: float = 600.0
    # A heartbeat frame older than this is stale: it may not supply current
    # container/serve state; only a fresh frame is a live-state oracle.
    heartbeat_fresh_s: float = 180.0
    decisions: WatchDecisionsConfig = field(default_factory=WatchDecisionsConfig)
    # A gap closing while a loaned job drains is informational; only past this
    # generous bound (six hours) does the drain become a warning.
    gap_drain_alert_s: float = 21600.0
    # A factory PR record the reconcile pass has not looked at for this long
    # means the pass stopped seeing it (gh down, pr_merge off, daemon down).
    pr_stale_s: float = 21600.0


@dataclass(frozen=True)
class RepoSyncConfig:
    """Fast-forwarding the operator's long-lived working clone (``repo_sync``).

    ``path`` has no default: the clone is per-host, so tracked code never names
    a home directory. ``enabled`` is the host opt-in and is re-applied to the
    task row at every daemon start.
    """

    path: Path | None = None
    enabled: bool = False
    remote: str = "origin"
    branch: str = "main"


@dataclass(frozen=True)
class RegistrySyncConfig:
    """Keeping the configured registry clones current (``registry_sync``).

    ``registries`` is the list every launch host keeps warm.  Names are validated
    here; existence is proven per target at sync time, because the head's
    ``registries.yaml`` is remote.  ``enabled`` is the host opt-in and is
    re-applied to the task row at every daemon start.
    """

    enabled: bool = True
    registries: tuple[str, ...] = ("littlecedar",)
    branch: str = "main"
    interval_s: int = 600


# How many screen refusals one sweep may hand to the reviewer. Each is one
# bounded turn, so this is the sweep's own money bound as well as a cap.
DISCOVERY_REVIEW_PER_SWEEP = 3


@dataclass(frozen=True)
class DiscoveryConfig:
    """Bounds on the screen-refusal reviewer (``discovery_screen_review``)."""

    review_per_sweep: int = DISCOVERY_REVIEW_PER_SWEEP


@dataclass(frozen=True)
class StorageConfig:
    """Optional ``[storage]`` overrides for the pool policy.

    The policy lives in repo-root ``storage-budget.json`` so every reader (the
    factory, ``run-arm.sh``, ``cache-audit.py``) sees one file. A key set here
    wins over the file; when the two disagree the loader opens one
    ``storage:policy-disagreement`` finding naming both values.
    """

    cap_bytes: int | None = None
    buffer_bytes: int | None = None
    mount: str | None = None
    probe_host: str | None = None
    node_target_path: str | None = None
    node_floor_free_bytes: int | None = None
    sentinel: str | None = None
    preauthorized: tuple[str, ...] | None = None

    def overrides(self) -> dict[str, Any]:
        """The keys this table sets, in policy order; unset keys are absent."""
        values: dict[str, Any] = {
            "cap_bytes": self.cap_bytes,
            "buffer_bytes": self.buffer_bytes,
            "mount": self.mount,
            "probe_host": self.probe_host,
            "node_target_path": self.node_target_path,
            "node_floor_free_bytes": self.node_floor_free_bytes,
            "sentinel": self.sentinel,
            "preauthorized": self.preauthorized,
        }
        return {key: value for key, value in values.items() if value is not None}


@dataclass(frozen=True)
class AppConfig:
    server: ServerConfig
    paths: PathsConfig
    omp: OmpConfig
    scheduler: SchedulerConfig
    sparkrun: SparkrunConfig
    github: GitHubConfig
    source_path: Path
    troubleshooting: TroubleshootingConfig = field(default_factory=TroubleshootingConfig)
    logs: LogsConfig = field(default_factory=LogsConfig)
    gates: GatesConfig = field(default_factory=GatesConfig)
    resolver: ResolverConfig = field(default_factory=ResolverConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    gc: GcConfig = field(default_factory=GcConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    repo_sync: RepoSyncConfig = field(default_factory=RepoSyncConfig)
    registry_sync: RegistrySyncConfig = field(default_factory=RegistrySyncConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)


@dataclass(frozen=True)
class NodeConfig:
    node_id: str
    host: str
    role: NodeRole
    memory_gib: float = 128.0
    ssh_port: int = 22
    ssh_host: str = ""
    gpu_arch: str = "sm_121"
    memory_risky_exclude: bool = False

    @property
    def effective_ssh_host(self) -> str:
        return self.ssh_host or self.host


@dataclass(frozen=True)
class ClusterConfig:
    name: str
    ssh_user: str
    head_node_id: str
    remote_stage_dir: str
    beegfs_mount: str
    beegfs_hf_hub: str
    ssh_connect_timeout_s: int = 10
    ssh_server_alive_interval_s: int = 15
    ssh_server_alive_count_max: int = 3
    ssh_identity_file: Path | None = None
    sparkrun_home: str = ""


@dataclass(frozen=True)
class FleetConfig:
    cluster: ClusterConfig
    nodes: tuple[NodeConfig, ...]
    source_path: Path

    @property
    def node_ids(self) -> tuple[str, ...]:
        return tuple(n.node_id for n in self.nodes)

    @property
    def head_node(self) -> NodeConfig:
        for node in self.nodes:
            if node.role is NodeRole.HEAD:
                return node
        raise ConfigError("fleet configuration has no head node")

    @property
    def worker_nodes(self) -> tuple[NodeConfig, ...]:
        return tuple(n for n in self.nodes if n.role is NodeRole.WORKER)

    def node_by_id(self, node_id: str) -> NodeConfig:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        raise ConfigError(f"unknown fleet node_id: {node_id!r}")


@dataclass(frozen=True)
class FactoryConfig:
    app: AppConfig
    fleet: FleetConfig

    @property
    def db_path(self) -> Path:
        return self.app.paths.db_path

    @property
    def repo_dir(self) -> Path:
        return self.app.paths.repo_dir

    @property
    def state_dir(self) -> Path:
        return self.app.paths.state_dir

    @property
    def nodes(self) -> tuple[NodeConfig, ...]:
        return self.fleet.nodes

    @property
    def head_node(self) -> NodeConfig:
        return self.fleet.head_node


def _read_toml(path: Path, label: str) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"missing {label}: {path}")
    if not path.is_file():
        raise ConfigError(f"{label} is not a regular file: {path}")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read {label} {path}: {exc}") from exc
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"invalid TOML in {label} {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"{label} root must be a TOML table: {path}")
    return parsed


def _check_keys(table: dict[str, Any], allowed: frozenset[str], context: str) -> None:
    unknown = sorted(set(table.keys()) - allowed)
    if unknown:
        raise ConfigError(f"unknown key(s) in {context}: {', '.join(unknown)}")


def _require_table(parent: dict[str, Any], key: str, context: str) -> dict[str, Any]:
    val = parent.get(key)
    if val is None:
        raise ConfigError(f"missing required section [{context}]")
    if not isinstance(val, dict):
        raise ConfigError(f"[{context}] must be a TOML table")
    return val


def _optional_table(parent: dict[str, Any], key: str, context: str) -> dict[str, Any]:
    val = parent.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ConfigError(f"[{context}] must be a TOML table")
    return val


def _require_str(table: dict[str, Any], key: str, context: str) -> str:
    if key not in table:
        raise ConfigError(f"missing required key {context}.{key}")
    val = table[key]
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"{context}.{key} must be a non-empty string")
    return val.strip()


def _optional_str(table: dict[str, Any], key: str, default: str, context: str) -> str:
    if key not in table:
        return default
    val = table[key]
    if not isinstance(val, str) or not val.strip():
        raise ConfigError(f"{context}.{key} must be a non-empty string")
    return val.strip()


def _optional_int(
    table: dict[str, Any],
    key: str,
    default: int,
    context: str,
    *,
    min_value: int | None = None,
    max_value: int | None = None,
) -> int:
    if key not in table:
        return default
    val = table[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{context}.{key} must be an integer")
    if min_value is not None and val < min_value:
        raise ConfigError(f"{context}.{key} must be >= {min_value}")
    if max_value is not None and val > max_value:
        raise ConfigError(f"{context}.{key} must be <= {max_value}")
    return val


def _optional_float(
    table: dict[str, Any],
    key: str,
    default: float,
    context: str,
    *,
    min_value: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if key not in table:
        return default
    val = table[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"{context}.{key} must be a number")
    fval = float(val)
    if strictly_positive and fval <= 0.0:
        raise ConfigError(f"{context}.{key} must be > 0")
    if min_value is not None and fval < min_value:
        raise ConfigError(f"{context}.{key} must be >= {min_value}")
    return fval


def _optional_bool(table: dict[str, Any], key: str, default: bool, context: str) -> bool:
    if key not in table:
        return default
    val = table[key]
    if not isinstance(val, bool):
        raise ConfigError(f"{context}.{key} must be a boolean")
    return val


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def _validate_git_name(value: str, context: str) -> str:
    """A remote or branch name git will read as an argument, never an option."""
    clean = value.strip()
    if not clean or any(ch.isspace() for ch in clean) or clean.startswith("-"):
        raise ConfigError(f"{context} is not a usable git name: {value!r}")
    return clean


def _validate_host_string(value: str, context: str) -> str:
    if value.startswith("."):
        raise ConfigError(
            f"{context} must not use a leading-dot shorthand alias ({value!r}); "
            "use a full IP address or resolvable hostname"
        )
    if any(ch.isspace() for ch in value) or not _HOST_TOKEN_RE.match(value):
        raise ConfigError(f"{context} contains invalid host characters: {value!r}")
    if value.startswith("-"):
        raise ConfigError(f"{context} must not start with '-': {value!r}")
    return value


def _validate_remote_stage_dir(value: str) -> str:
    if any(ch.isspace() for ch in value) or value in {"/", "~", "~/"}:
        raise ConfigError(f"cluster.remote_stage_dir is unsafe: {value!r}")
    if "sparkrun-recipe-registry" in value:
        raise ConfigError(
            "cluster.remote_stage_dir must not reference sparkrun-recipe-registry; "
            "autofactory stages per-run bundles independently of the registry repo"
        )
    if value.startswith("-"):
        raise ConfigError(f"cluster.remote_stage_dir must not start with '-': {value!r}")
    return value.rstrip("/")


def _parse_intake(table: dict[str, Any]) -> IntakePolicy:
    """Validate ``[scheduler.intake]``; the policy ships disabled."""
    _check_keys(table, _INTAKE_KEYS, "scheduler.intake")
    raw_kinds = table.get("kinds", list(INTAKE_DEFAULT_KINDS))
    if not isinstance(raw_kinds, list) or not all(
        isinstance(kind, str) and kind.strip() for kind in raw_kinds
    ):
        raise ConfigError("scheduler.intake.kinds must be a list of non-empty strings")
    kinds = tuple(dict.fromkeys(kind.strip().lower() for kind in raw_kinds))
    known = {kind.value for kind in ItemKind if kind is not ItemKind.MERGE_PR}
    unknown = sorted(set(kinds) - known)
    if unknown:
        raise ConfigError(
            f"scheduler.intake.kinds has unknown or merge kinds: {', '.join(unknown)}"
        )
    return IntakePolicy(
        enabled=_optional_bool(table, "enabled", False, "scheduler.intake"),
        min_interval_s=_optional_float(
            table, "min_interval_s", 300.0, "scheduler.intake", min_value=0.0
        ),
        per_tick=_optional_int(table, "per_tick", 1, "scheduler.intake", min_value=1),
        per_day=_optional_int(table, "per_day", 8, "scheduler.intake", min_value=1),
        max_in_flight=_optional_int(
            table, "max_in_flight", 8, "scheduler.intake", min_value=1
        ),
        kinds=kinds,
        min_age_s=_optional_float(
            table, "min_age_s", 3600.0, "scheduler.intake", min_value=0.0
        ),
    )


def _parse_repair_batch(table: dict[str, Any]) -> RepairBatchConfig:
    """Validate ``[scheduler.repair_batch]``; enabled by default, capped at four."""
    _check_keys(table, _REPAIR_BATCH_KEYS, "scheduler.repair_batch")
    return RepairBatchConfig(
        enabled=_optional_bool(table, "enabled", True, "scheduler.repair_batch"),
        batch_size=_optional_int(
            table, "batch_size", 4, "scheduler.repair_batch", min_value=1
        ),
    )


def _parse_merge_batch(table: dict[str, Any]) -> MergeBatchConfig:
    """Validate ``[scheduler.merge_batch]``; default on, queue-derived size."""
    _check_keys(table, _MERGE_BATCH_KEYS, "scheduler.merge_batch")
    return MergeBatchConfig(
        enabled=_optional_bool(table, "enabled", True, "scheduler.merge_batch"),
        batch_size=_optional_int(
            table, "batch_size", 0, "scheduler.merge_batch", min_value=0
        ),
        max_gate_runs=_optional_int(
            table, "max_gate_runs", 4, "scheduler.merge_batch", min_value=1
        ),
        queue_retries=_optional_int(
            table, "queue_retries", 2, "scheduler.merge_batch", min_value=0
        ),
        drain_drift_ratio=_optional_float(
            table, "drain_drift_ratio", 0.5, "scheduler.merge_batch", min_value=0.0
        ),
        drain_sample=_optional_int(
            table, "drain_sample", 5, "scheduler.merge_batch", min_value=1
        ),
    )


def _parse_repin(table: dict[str, Any]) -> RepinLimits:
    """Validate ``[scheduler.repin]`` and its env overrides; never clamp a value.

    The three ceilings are one measurement per tick, per UTC day and in flight.
    ``0`` is the explicit "no ceiling" sentinel: promotion is then budget-driven.
    A negative, or a per-tick above a non-zero per-day, is refused with the key
    named, because a silently corrected ceiling would be a lie in the refusal and
    the status surface.
    """
    _check_keys(table, _REPIN_KEYS, "scheduler.repin")
    values: dict[str, int] = {}
    sources: dict[str, str] = {}
    for key in REPIN_LIMIT_KEYS:
        default = int(_REPIN_DEFAULTS[key])
        if key in table:
            values[key] = _optional_int(table, key, default, "scheduler.repin", min_value=0)
            sources[key] = "file"
        else:
            values[key] = default
            sources[key] = "default"
        raw = os.environ.get(REPIN_LIMIT_ENV[key], "").strip()
        if raw:
            try:
                value = int(raw)
            except ValueError:
                raise ConfigError(
                    f"{REPIN_LIMIT_ENV[key]} must be an integer, got {raw!r}"
                ) from None
            if value < 0:
                raise ConfigError(f"{REPIN_LIMIT_ENV[key]} must be >= 0, got {value}")
            values[key] = value
            sources[key] = "env"
    if 0 < values["per_day"] < values["per_tick"]:
        raise ConfigError(
            "scheduler.repin.per_tick "
            f"({values['per_tick']}, {sources['per_tick']}) exceeds per_day "
            f"({values['per_day']}, {sources['per_day']})"
        )
    return RepinLimits(**values, sources=sources)


def _parse_self_deploy(table: dict[str, Any]) -> SelfDeployConfig:
    """Validate ``[scheduler.self_deploy]``; unknown keys refuse with their name."""
    _check_keys(table, _SELF_DEPLOY_KEYS, "scheduler.self_deploy")
    return SelfDeployConfig(
        enabled=_optional_bool(table, "enabled", True, "scheduler.self_deploy"),
        interval_s=_optional_float(
            table, "interval_s", 300.0, "scheduler.self_deploy", min_value=60.0
        ),
        retry_after_s=_optional_float(
            table, "retry_after_s", 900.0, "scheduler.self_deploy", min_value=0.0
        ),
        max_attempts_per_head=_optional_int(
            table,
            "max_attempts_per_head",
            3,
            "scheduler.self_deploy",
            min_value=1,
        ),
        deploy_script=_optional_str(
            table,
            "deploy_script",
            "bin/autofactory-deploy",
            "scheduler.self_deploy",
        ),
    )


def _parse_storage(table: dict[str, Any]) -> StorageConfig:
    """Validate ``[storage]``; every key is optional and unset defers to the file."""
    _check_keys(table, _STORAGE_KEYS, "storage")

    def positive_int(key: str) -> int | None:
        if key not in table:
            return None
        value = table[key]
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ConfigError(f"storage.{key} must be a positive integer")
        return value

    def text(key: str) -> str | None:
        if key not in table:
            return None
        value = table[key]
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"storage.{key} must be a non-empty string")
        return value.strip()

    preauthorized = table.get("preauthorized")
    if preauthorized is not None:
        if not isinstance(preauthorized, list) or any(
            not isinstance(entry, str) or not entry.strip() for entry in preauthorized
        ):
            raise ConfigError("storage.preauthorized must be a list of repo ids")
        preauthorized = tuple(entry.strip() for entry in preauthorized)
    return StorageConfig(
        cap_bytes=positive_int("cap_bytes"),
        buffer_bytes=positive_int("buffer_bytes"),
        mount=text("mount"),
        probe_host=text("probe_host"),
        node_target_path=text("node_target_path"),
        node_floor_free_bytes=positive_int("node_floor_free_bytes"),
        sentinel=text("sentinel"),
        preauthorized=preauthorized,
    )


def load_app_config(path: Path, *, require_repo_exists: bool = True) -> AppConfig:
    """Load and strictly validate ``config.toml``."""
    resolved = path.expanduser().resolve(strict=False)
    data = _read_toml(resolved, "config.toml")
    _check_keys(data, _APP_TOP_KEYS, "config.toml")

    server_tbl = _optional_table(data, "server", "server")
    _check_keys(server_tbl, _SERVER_KEYS, "server")
    server = ServerConfig(
        host=_validate_host_string(
            _optional_str(server_tbl, "host", "127.0.0.1", "server"), "server.host"
        ),
        port=_optional_int(server_tbl, "port", 8420, "server", min_value=1, max_value=65535),
        health_cache_s=_optional_float(
            server_tbl, "health_cache_s", 5.0, "server", min_value=0.0
        ),
    )

    paths_tbl = _require_table(data, "paths", "paths")
    _check_keys(paths_tbl, _PATHS_KEYS, "paths")
    repo_dir = Path(_require_str(paths_tbl, "repo_dir", "paths")).expanduser().resolve(strict=False)
    if require_repo_exists and not repo_dir.is_dir():
        raise ConfigError(f"paths.repo_dir does not exist or is not a directory: {repo_dir}")

    state_raw = _optional_str(paths_tbl, "state_dir", str(default_state_dir()), "paths")
    state_dir = Path(state_raw).expanduser().resolve(strict=False)
    if _is_within(state_dir, repo_dir):
        raise ConfigError(
            f"paths.state_dir ({state_dir}) must reside outside paths.repo_dir ({repo_dir})"
        )
    if _is_within(resolved, repo_dir):
        raise ConfigError(
            f"config.toml ({resolved}) must reside outside paths.repo_dir ({repo_dir})"
        )
    paths = PathsConfig(repo_dir=repo_dir, state_dir=state_dir)

    omp_tbl = _optional_table(data, "omp", "omp")
    _check_keys(omp_tbl, _OMP_KEYS, "omp")
    omp_binary = _optional_str(omp_tbl, "binary", "omp", "omp")
    default_model = _optional_str(omp_tbl, "default_model", "@task", "omp")
    stages_tbl = _optional_table(omp_tbl, "stages", "omp.stages")
    _check_keys(stages_tbl, frozenset(OMP_STAGE_DEFAULTS.keys()), "omp.stages")
    stages: dict[str, OmpStageBudget] = {}
    for stage_name, (default_cost, default_time) in OMP_STAGE_DEFAULTS.items():
        st_tbl = _optional_table(stages_tbl, stage_name, f"omp.stages.{stage_name}")
        _check_keys(st_tbl, _OMP_STAGE_KEYS, f"omp.stages.{stage_name}")
        stages[stage_name] = OmpStageBudget(
            model=_optional_str(
                st_tbl,
                "model",
                _STAGE_MODEL_DEFAULTS.get(stage_name, default_model),
                f"omp.stages.{stage_name}",
            ),
            max_cost_usd=_optional_float(
                st_tbl,
                "max_cost_usd",
                default_cost,
                f"omp.stages.{stage_name}",
                strictly_positive=True,
            ),
            max_time_s=_optional_int(
                st_tbl, "max_time_s", default_time, f"omp.stages.{stage_name}", min_value=1
            ),
        )
    configured_models = frozenset(
        name
        for name, table in stages_tbl.items()
        if isinstance(table, dict) and "model" in table
    )
    configured_budgets = frozenset(
        name
        for name, table in stages_tbl.items()
        if isinstance(table, dict)
        and ("max_cost_usd" in table or "max_time_s" in table)
    )
    omp = OmpConfig(
        binary=omp_binary,
        default_model=default_model,
        stages=stages,
        configured_models=configured_models,
        configured_budgets=configured_budgets,
    )

    sched_tbl = _optional_table(data, "scheduler", "scheduler")
    _check_keys(sched_tbl, _SCHEDULER_KEYS, "scheduler")
    backoff_raw = sched_tbl.get("retry_backoff_s", [60.0, 300.0, 900.0])
    if not isinstance(backoff_raw, list) or not backoff_raw:
        raise ConfigError("scheduler.retry_backoff_s must be a non-empty list of positive numbers")
    backoff: list[float] = []
    for idx, entry in enumerate(backoff_raw):
        if isinstance(entry, bool) or not isinstance(entry, (int, float)) or float(entry) <= 0.0:
            raise ConfigError(f"scheduler.retry_backoff_s[{idx}] must be > 0")
        backoff.append(float(entry))

    prio_raw = _optional_table(sched_tbl, "priority_models", "scheduler.priority_models")
    priority_models: dict[str, int] = {}
    for pattern, tier in prio_raw.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise ConfigError("scheduler.priority_models keys must be non-empty strings")
        if isinstance(tier, bool) or not isinstance(tier, int) or tier < 0:
            raise ConfigError(
                f"scheduler.priority_models.{pattern} must be a non-negative integer"
            )
        priority_models[pattern.strip()] = tier

    max_parallel_runs = _optional_int(
        sched_tbl, "max_parallel_runs", 4, "scheduler", min_value=1
    )
    merge_lane_cap: int | None = None
    if "merge_lane_cap" in sched_tbl:
        raw_lane_cap = sched_tbl["merge_lane_cap"]
        # Absent and null both mean unlimited; 0 stays refused (it has no stop meaning).
        merge_lane_cap = (
            None
            if raw_lane_cap is None
            else _optional_int(sched_tbl, "merge_lane_cap", 1, "scheduler", min_value=1)
        )
    pool_capacity = _optional_int(
        sched_tbl, "pool_capacity", 64, "scheduler", min_value=1
    )
    if pool_capacity < max_parallel_runs:
        raise ConfigError(
            f"scheduler.pool_capacity ({pool_capacity}) must be >= "
            f"scheduler.max_parallel_runs ({max_parallel_runs})"
        )

    grant_tbl = _optional_table(sched_tbl, "resume_grant", "scheduler.resume_grant")
    _check_keys(grant_tbl, {"ttl_s"}, "scheduler.resume_grant")
    zone_name = _optional_str(sched_tbl, "time_zone", "America/Detroit", "scheduler")
    try:
        ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"scheduler.time_zone is not a known IANA zone: {zone_name!r}") from exc
    from .scheduled import TASK_SPECS

    try:
        baseline = schedule_store.parse_layer(
            _optional_table(sched_tbl, "tasks", "scheduler.tasks"),
            known=TASK_SPECS,
            label="scheduler.tasks",
        )
        overrides = schedule_store.read_document(
            resolved.parent / schedule_store.FILE_NAME, known=TASK_SPECS
        )
    except ScheduleError as exc:
        raise ConfigError(str(exc)) from exc
    scheduler = SchedulerConfig(
        time_zone=zone_name,
        tasks=schedule_store.merge([baseline, overrides]),
        poll_interval_s=_optional_float(
            sched_tbl, "poll_interval_s", 10.0, "scheduler", strictly_positive=True
        ),
        fleet_probe_ttl_s=_optional_float(
            sched_tbl, "fleet_probe_ttl_s", 20.0, "scheduler", strictly_positive=True
        ),
        discovery_interval_s=_optional_float(
            sched_tbl, "discovery_interval_s", 21600.0, "scheduler", min_value=0.0
        ),
        max_parallel_runs=max_parallel_runs,
        pool_capacity=pool_capacity,
        merge_lane_cap=merge_lane_cap,
        merge_queue_fill=_optional_bool(
            sched_tbl, "merge_queue_fill", True, "scheduler"
        ),
        merge_queue_depth=_optional_int(
            sched_tbl, "merge_queue_depth", 20, "scheduler", min_value=1
        ),
        max_retries=_optional_int(sched_tbl, "max_retries", 3, "scheduler", min_value=1),
        retry_backoff_s=tuple(backoff),
        lease_ttl_s=_optional_float(
            sched_tbl, "lease_ttl_s", 1800.0, "scheduler", strictly_positive=True
        ),
        priority_models=priority_models,
        support_dispatch=_optional_bool(sched_tbl, "support_dispatch", True, "scheduler"),
        support_max_runs=_optional_int(
            sched_tbl, "support_max_runs", 1, "scheduler", min_value=1
        ),
        support_overflow_runs=_optional_int(
            sched_tbl, "support_overflow_runs", 1, "scheduler", min_value=0
        ),
        stall_silence_s=_optional_float(
            sched_tbl, "stall_silence_s", 900.0, "scheduler", strictly_positive=True
        ),
        stall_max_attempts=_optional_int(
            sched_tbl, "stall_max_attempts", 2, "scheduler", min_value=1
        ),
        queue_starve_s=_optional_float(
            sched_tbl, "queue_starve_s", 900.0, "scheduler", min_value=0.0
        ),
        support_queue_alert_depth=_optional_int(
            sched_tbl, "support_queue_alert_depth", 3, "scheduler", min_value=1
        ),
        gate_stuck_s=_optional_float(
            sched_tbl, "gate_stuck_s", 3600.0, "scheduler", min_value=0.0
        ),
        support_max_attempts=_optional_int(
            sched_tbl, "support_max_attempts", 3, "scheduler", min_value=1
        ),
        support_max_episode_cost_usd=_optional_float(
            sched_tbl,
            "support_max_episode_cost_usd",
            10.0,
            "scheduler",
            strictly_positive=True,
        ),
        support_verification_boot=_optional_bool(
            sched_tbl, "support_verification_boot", True, "scheduler"
        ),
        legacy_intake=(
            _parse_intake(_optional_table(sched_tbl, "intake", "scheduler.intake"))
            if "intake" in sched_tbl
            else None
        ),
        repin=_parse_repin(_optional_table(sched_tbl, "repin", "scheduler.repin")),
        repair_batch=_parse_repair_batch(
            _optional_table(sched_tbl, "repair_batch", "scheduler.repair_batch")
        ),
        merge_batch=_parse_merge_batch(
            _optional_table(sched_tbl, "merge_batch", "scheduler.merge_batch")
        ),
        resume_grant=ResumeGrantConfig(
            ttl_s=_optional_float(
                grant_tbl,
                "ttl_s",
                43200.0,
                "scheduler.resume_grant",
                strictly_positive=True,
            )
        ),
        self_deploy=_parse_self_deploy(
            _optional_table(sched_tbl, "self_deploy", "scheduler.self_deploy")
        ),
    )

    sr_tbl = _optional_table(data, "sparkrun", "sparkrun")
    _check_keys(sr_tbl, _SPARKRUN_KEYS, "sparkrun")
    home_override_raw = sr_tbl.get("home_override")
    home_override: Path | None = None
    if home_override_raw is not None:
        if not isinstance(home_override_raw, str) or not home_override_raw.strip():
            raise ConfigError("sparkrun.home_override must be a non-empty path string")
        home_override = Path(home_override_raw.strip()).expanduser().resolve(strict=False)
    sparkrun = SparkrunConfig(
        binary=_optional_str(sr_tbl, "binary", "sparkrun", "sparkrun"),
        home_override=home_override,
    )

    gh_tbl = _optional_table(data, "github", "github")
    _check_keys(gh_tbl, _GITHUB_KEYS, "github")
    github = GitHubConfig(
        remote=_optional_str(gh_tbl, "remote", "origin", "github"),
        base_branch=_optional_str(gh_tbl, "base_branch", "main", "github"),
        branch_prefix=_optional_str(gh_tbl, "branch_prefix", "autofactory", "github"),
        gh_binary=_optional_str(gh_tbl, "gh_binary", "gh", "github"),
    )

    tr_tbl = _optional_table(data, "troubleshooting", "troubleshooting")
    _check_keys(tr_tbl, _TROUBLESHOOTING_KEYS, "troubleshooting")
    tr_actor = _optional_str(tr_tbl, "actor", "triage-agent", "troubleshooting").strip()
    if not tr_actor or tr_actor == "operator":
        raise ConfigError(
            "troubleshooting.actor must be a distinct agent identity, never 'operator'"
        )
    tr_dispatcher = _optional_str(tr_tbl, "dispatcher", "inline", "troubleshooting")
    if tr_dispatcher == "pool":
        raise ConfigError(
            "troubleshooting.dispatcher 'pool' is not implemented; use 'inline'"
        )
    if tr_dispatcher != "inline":
        raise ConfigError(
            f"troubleshooting.dispatcher must be 'inline', got {tr_dispatcher!r}"
        )
    troubleshooting = TroubleshootingConfig(
        actor=tr_actor,
        max_attempts=_optional_int(
            tr_tbl, "max_attempts", 3, "troubleshooting", min_value=1
        ),
        max_reassessments=_optional_int(
            tr_tbl, "max_reassessments", 2, "troubleshooting", min_value=0
        ),
        episode_deadline_s=_optional_int(
            tr_tbl, "episode_deadline_s", 7200, "troubleshooting", min_value=60
        ),
        dispatcher=tr_dispatcher,
    )

    logs_tbl = _optional_table(data, "logs", "logs")
    _check_keys(logs_tbl, _LOGS_KEYS, "logs")
    logs_host = _optional_str(logs_tbl, "host", "127.0.0.1", "logs")
    if logs_host not in {"127.0.0.1", "::1", "localhost"}:
        raise ConfigError(
            f"logs.host must be loopback (127.0.0.1, ::1, localhost), got {logs_host!r}"
        )
    logs = LogsConfig(
        host=logs_host,
        port=_optional_int(logs_tbl, "port", 8422, "logs", min_value=1, max_value=65535),
        backlog_lines=_optional_int(
            logs_tbl, "backlog_lines", 1000, "logs", min_value=1, max_value=100000
        ),
        backlog_bytes=_optional_int(
            logs_tbl, "backlog_bytes", 262144, "logs", min_value=4096
        ),
        max_line_bytes=_optional_int(
            logs_tbl, "max_line_bytes", 65536, "logs", min_value=1024
        ),
        idle_ttl_s=_optional_float(
            logs_tbl, "idle_ttl_s", 120.0, "logs", strictly_positive=True
        ),
        grace_s=_optional_float(logs_tbl, "grace_s", 300.0, "logs", min_value=0.0),
        max_channel_s=_optional_float(
            logs_tbl, "max_channel_s", 43200.0, "logs", strictly_positive=True
        ),
        max_channels=_optional_int(
            logs_tbl, "max_channels", 8, "logs", min_value=1, max_value=64
        ),
        persist_bytes=_optional_int(
            logs_tbl, "persist_bytes", 16 * 1024 * 1024, "logs", min_value=65536
        ),
        reconnect_max_s=_optional_float(
            logs_tbl, "reconnect_max_s", 15.0, "logs", strictly_positive=True
        ),
    )

    gates_tbl = _optional_table(data, "gates", "gates")
    _check_keys(gates_tbl, _GATES_KEYS, "gates")
    auto_tbl = _optional_table(gates_tbl, "auto_approve", "gates.auto_approve")
    _check_keys(auto_tbl, frozenset(POLICY_GATE_TYPES), "gates.auto_approve")
    auto_approve = {
        gate_type: _optional_bool(auto_tbl, gate_type, True, "gates.auto_approve")
        for gate_type in POLICY_GATE_TYPES
    }
    gates_config = GatesConfig(
        auto_approve=auto_approve,
        technical_self_resolve=_optional_bool(
            gates_tbl, "technical_self_resolve", True, "gates"
        ),
        technical_max_self_repairs=_optional_int(
            gates_tbl, "technical_max_self_repairs", 3, "gates", min_value=1
        ),
        technical_park_on_exhaustion=_optional_bool(
            gates_tbl, "technical_park_on_exhaustion", True, "gates"
        ),
    )

    budget_tbl = _optional_table(data, "budget", "budget")
    _check_keys(budget_tbl, _BUDGET_KEYS, "budget")
    budget_config = BudgetConfig(
        file=_optional_str(budget_tbl, "file", "", "budget"),
        item_allowed_h=_optional_float(
            budget_tbl,
            "item_allowed_h",
            DEFAULT_ITEM_BUDGET_H,
            "budget",
            strictly_positive=True,
        ),
        item_allowed_usd=_optional_float(
            budget_tbl,
            "item_allowed_usd",
            DEFAULT_ITEM_BUDGET_USD,
            "budget",
            min_value=0.0,
        ),
    )

    resolver_tbl = _optional_table(data, "resolver", "resolver")
    _check_keys(resolver_tbl, _RESOLVER_KEYS, "resolver")
    resolver_config = ResolverConfig(
        turn_cost_usd=_optional_float(
            resolver_tbl, "turn_cost_usd", 5.0, "resolver", strictly_positive=True
        ),
        turn_time_s=_optional_int(
            resolver_tbl, "turn_time_s", 4 * 3600, "resolver", min_value=1
        ),
        case_cost_usd=_optional_float(
            resolver_tbl, "case_cost_usd", 10.0, "resolver", strictly_positive=True
        ),
        case_time_h=_optional_float(
            resolver_tbl, "case_time_h", 24.0, "resolver", strictly_positive=True
        ),
        grace_s=_optional_float(resolver_tbl, "grace_s", 900.0, "resolver", min_value=0.0),
        stuck_s=_optional_float(
            resolver_tbl, "stuck_s", 3600.0, "resolver", min_value=0.0
        ),
        repeat_n=_optional_int(resolver_tbl, "repeat_n", 3, "resolver", min_value=2),
    )

    gc_tbl = _optional_table(data, "gc", "gc")
    _check_keys(gc_tbl, _GC_KEYS, "gc")
    gc_config = GcConfig(
        enabled=_optional_bool(gc_tbl, "enabled", True, "gc"),
        interval_s=_optional_float(gc_tbl, "interval_s", 3600.0, "gc", min_value=60.0),
        pr_card_grace_s=_optional_float(
            gc_tbl, "pr_card_grace_s", 3600.0, "gc", min_value=0.0
        ),
        receipt_grace_s=_optional_float(
            gc_tbl, "receipt_grace_s", 86400.0, "gc", min_value=0.0
        ),
        shipped_card_grace_s=_optional_float(
            gc_tbl, "shipped_card_grace_s", 10800.0, "gc", min_value=0.0
        ),
        branch_grace_s=_optional_float(
            gc_tbl, "branch_grace_s", 86400.0, "gc", min_value=0.0
        ),
        reclaim_grace_hours=_optional_float(
            gc_tbl, "reclaim_grace_hours", 24.0, "gc", min_value=0.0
        ),
        dry_run=_optional_bool(gc_tbl, "dry_run", False, "gc"),
    )

    watch_tbl = _optional_table(data, "watch", "watch")
    _check_keys(watch_tbl, _WATCH_KEYS, "watch")
    decisions_tbl = _optional_table(watch_tbl, "decisions", "watch.decisions")
    _check_keys(decisions_tbl, _WATCH_DECISION_KEYS, "watch.decisions")
    decision_budget = _optional_float(
        decisions_tbl, "budget_usd", 0.25, "watch.decisions", strictly_positive=True
    )
    pass_budget = _optional_float(
        decisions_tbl, "pass_budget_usd", 1.00, "watch.decisions", strictly_positive=True
    )
    if pass_budget < decision_budget:
        raise ConfigError(
            "watch.decisions.pass_budget_usd "
            f"({pass_budget}) must be >= watch.decisions.budget_usd ({decision_budget})"
        )
    watch_decisions = WatchDecisionsConfig(
        timeout_s=_optional_int(
            decisions_tbl, "timeout_s", 900, "watch.decisions", min_value=1
        ),
        budget_usd=decision_budget,
        pass_budget_usd=pass_budget,
    )
    watch_config = WatchConfig(
        auto_repair=_optional_bool(watch_tbl, "auto_repair", True, "watch"),
        shared_checkout_path=Path(
            _optional_str(
                watch_tbl,
                "shared_checkout_path",
                "~/src/sparkrun-recipe-registry",
                "watch",
            )
        ).expanduser().resolve(strict=False),
        boot_silence_s=_optional_float(
            watch_tbl, "boot_silence_s", 150.0, "watch", min_value=1.0
        ),
        absence_grace_s=_optional_float(
            watch_tbl, "absence_grace_s", 900.0, "watch", min_value=1.0
        ),
        finalize_grace_s=_optional_float(
            watch_tbl, "finalize_grace_s", 600.0, "watch", min_value=1.0
        ),
        heartbeat_fresh_s=_optional_float(
            watch_tbl, "heartbeat_fresh_s", 180.0, "watch", min_value=1.0
        ),
        decisions=watch_decisions,
        gap_drain_alert_s=_optional_float(
            watch_tbl, "gap_drain_alert_s", 21600.0, "watch", min_value=1.0
        ),
        pr_stale_s=_optional_float(
            watch_tbl, "pr_stale_s", 21600.0, "watch", min_value=1.0
        ),
    )

    repo_sync_tbl = _optional_table(data, "repo_sync", "repo_sync")
    _check_keys(repo_sync_tbl, _REPO_SYNC_KEYS, "repo_sync")
    repo_sync_path_raw = repo_sync_tbl.get("path")
    repo_sync_path: Path | None = None
    if repo_sync_path_raw is not None:
        if not isinstance(repo_sync_path_raw, str) or not repo_sync_path_raw.strip():
            raise ConfigError("repo_sync.path must be a non-empty path string")
        repo_sync_path = Path(repo_sync_path_raw.strip()).expanduser().resolve(strict=False)
        if not repo_sync_path.is_dir():
            raise ConfigError(
                f"repo_sync.path does not exist or is not a directory: {repo_sync_path}"
            )
    repo_sync_config = RepoSyncConfig(
        path=repo_sync_path,
        enabled=_optional_bool(repo_sync_tbl, "enabled", False, "repo_sync"),
        remote=_validate_git_name(
            _optional_str(repo_sync_tbl, "remote", "origin", "repo_sync"), "repo_sync.remote"
        ),
        branch=_validate_git_name(
            _optional_str(repo_sync_tbl, "branch", "main", "repo_sync"), "repo_sync.branch"
        ),
    )
    if repo_sync_config.enabled and repo_sync_path is None:
        raise ConfigError("repo_sync.enabled requires repo_sync.path")

    registry_sync_tbl = _optional_table(data, "registry_sync", "registry_sync")
    _check_keys(registry_sync_tbl, _REGISTRY_SYNC_KEYS, "registry_sync")
    raw_registries = registry_sync_tbl.get("registries")
    registries: tuple[str, ...] = ("littlecedar",)
    if raw_registries is not None:
        if not isinstance(raw_registries, list) or not raw_registries:
            raise ConfigError(
                "registry_sync.registries must be a non-empty list of registry names"
            )
        ordered: list[str] = []
        for raw in raw_registries:
            name = raw.strip() if isinstance(raw, str) else ""
            if not name or not _REGISTRY_NAME_RE.fullmatch(name):
                raise ConfigError(
                    f"registry_sync.registries: {raw!r} is not a registry name"
                )
            if name not in ordered:
                ordered.append(name)
        registries = tuple(ordered)
    registry_sync_config = RegistrySyncConfig(
        enabled=_optional_bool(registry_sync_tbl, "enabled", True, "registry_sync"),
        registries=registries,
        branch=_validate_git_name(
            _optional_str(registry_sync_tbl, "branch", "main", "registry_sync"),
            "registry_sync.branch",
        ),
        interval_s=_optional_int(
            registry_sync_tbl, "interval_s", 600, "registry_sync", min_value=60
        ),
    )

    discovery_tbl = _optional_table(data, "discovery", "discovery")
    _check_keys(discovery_tbl, _DISCOVERY_KEYS, "discovery")
    discovery_config = DiscoveryConfig(
        review_per_sweep=_optional_int(
            discovery_tbl,
            "review_per_sweep",
            DISCOVERY_REVIEW_PER_SWEEP,
            "discovery",
            min_value=0,
        ),
    )

    storage_config = _parse_storage(_optional_table(data, "storage", "storage"))

    return AppConfig(
        server=server,
        paths=paths,
        omp=omp,
        scheduler=scheduler,
        sparkrun=sparkrun,
        github=github,
        source_path=resolved,
        troubleshooting=troubleshooting,
        logs=logs,
        gates=gates_config,
        resolver=resolver_config,
        budget=budget_config,
        gc=gc_config,
        watch=watch_config,
        repo_sync=repo_sync_config,
        registry_sync=registry_sync_config,
        discovery=discovery_config,
        storage=storage_config,
    )


def load_fleet_config(path: Path, *, repo_dir: Path | None = None) -> FleetConfig:
    """Load and strictly validate untracked ``fleet.toml``."""
    resolved = path.expanduser().resolve(strict=False)
    if repo_dir is not None and _is_within(resolved, repo_dir):
        raise ConfigError(
            f"fleet.toml ({resolved}) must reside outside repository ({repo_dir}) "
            "so cluster addresses can never be tracked in git"
        )
    data = _read_toml(resolved, "fleet.toml")
    _check_keys(data, _FLEET_TOP_KEYS, "fleet.toml")

    cluster_tbl = _require_table(data, "cluster", "cluster")
    _check_keys(cluster_tbl, _CLUSTER_KEYS, "cluster")
    cluster_name = _require_str(cluster_tbl, "name", "cluster")
    ssh_user = _require_str(cluster_tbl, "ssh_user", "cluster")
    if any(ch.isspace() for ch in ssh_user) or ssh_user.startswith("-"):
        raise ConfigError(f"cluster.ssh_user is invalid: {ssh_user!r}")
    head_node_id = _require_str(cluster_tbl, "head_node_id", "cluster")
    remote_stage_dir = _validate_remote_stage_dir(
        _optional_str(
            cluster_tbl, "remote_stage_dir", "~/.local/share/autofactory-stage", "cluster"
        )
    )
    beegfs_mount = _require_str(cluster_tbl, "beegfs_mount", "cluster")
    if not beegfs_mount.startswith("/") or any(ch.isspace() for ch in beegfs_mount):
        raise ConfigError(f"cluster.beegfs_mount must be an absolute path: {beegfs_mount!r}")
    beegfs_mount = beegfs_mount.rstrip("/") or "/"
    default_hub = f"{beegfs_mount}/huggingface/hub" if beegfs_mount != "/" else "/huggingface/hub"
    beegfs_hf_hub = _optional_str(cluster_tbl, "beegfs_hf_hub", default_hub, "cluster")
    if not beegfs_hf_hub.startswith("/") or any(ch.isspace() for ch in beegfs_hf_hub):
        raise ConfigError(f"cluster.beegfs_hf_hub must be an absolute path: {beegfs_hf_hub!r}")

    identity_raw = cluster_tbl.get("ssh_identity_file")
    identity_file: Path | None = None
    if identity_raw is not None:
        if not isinstance(identity_raw, str) or not identity_raw.strip():
            raise ConfigError("cluster.ssh_identity_file must be a non-empty path string")
        identity_file = Path(identity_raw.strip()).expanduser()

    sparkrun_home = ""
    if "sparkrun_home" in cluster_tbl:
        raw_sr_home = cluster_tbl["sparkrun_home"]
        if not isinstance(raw_sr_home, str):
            raise ConfigError("cluster.sparkrun_home must be a string")
        sparkrun_home = raw_sr_home.strip()
        if sparkrun_home and (
            not sparkrun_home.startswith("/") or any(ch.isspace() for ch in sparkrun_home)
        ):
            raise ConfigError(
                f"cluster.sparkrun_home must be an absolute path: {sparkrun_home!r}"
            )

    cluster = ClusterConfig(
        name=cluster_name,
        ssh_user=ssh_user,
        head_node_id=head_node_id,
        remote_stage_dir=remote_stage_dir,
        beegfs_mount=beegfs_mount,
        beegfs_hf_hub=beegfs_hf_hub.rstrip("/") or "/",
        ssh_connect_timeout_s=_optional_int(
            cluster_tbl, "ssh_connect_timeout_s", 10, "cluster", min_value=1
        ),
        ssh_server_alive_interval_s=_optional_int(
            cluster_tbl, "ssh_server_alive_interval_s", 15, "cluster", min_value=1
        ),
        ssh_server_alive_count_max=_optional_int(
            cluster_tbl, "ssh_server_alive_count_max", 3, "cluster", min_value=1
        ),
        ssh_identity_file=identity_file,
        sparkrun_home=sparkrun_home,
    )

    nodes_raw = data.get("nodes")
    if not isinstance(nodes_raw, list) or not nodes_raw:
        raise ConfigError("fleet.toml must define at least one [[nodes]] entry")

    nodes: list[NodeConfig] = []
    seen_ids: set[str] = set()
    seen_hosts: set[str] = set()
    head_ids: list[str] = []

    for idx, raw_node in enumerate(nodes_raw):
        ctx = f"nodes[{idx}]"
        if not isinstance(raw_node, dict):
            raise ConfigError(f"{ctx} must be a TOML table")
        _check_keys(raw_node, _NODE_KEYS, ctx)
        node_id = _require_str(raw_node, "node_id", ctx)
        if not _NODE_ID_RE.match(node_id):
            raise ConfigError(f"{ctx}.node_id contains invalid characters: {node_id!r}")
        if node_id in seen_ids:
            raise ConfigError(f"duplicate node_id in fleet.toml: {node_id!r}")
        seen_ids.add(node_id)

        host = _validate_host_string(_require_str(raw_node, "host", ctx), f"{ctx}.host")
        if host in seen_hosts:
            raise ConfigError(f"duplicate host in fleet.toml: {host!r}")
        seen_hosts.add(host)

        role_raw = _require_str(raw_node, "role", ctx)
        try:
            role = NodeRole(role_raw)
        except ValueError as exc:
            raise ConfigError(f"{ctx}.role must be 'head' or 'worker', got {role_raw!r}") from exc
        if role is NodeRole.HEAD:
            head_ids.append(node_id)

        ssh_host = ""
        if "ssh_host" in raw_node:
            ssh_host = _validate_host_string(
                _require_str(raw_node, "ssh_host", ctx), f"{ctx}.ssh_host"
            )

        nodes.append(
            NodeConfig(
                node_id=node_id,
                host=host,
                role=role,
                memory_gib=_optional_float(
                    raw_node, "memory_gib", 128.0, ctx, strictly_positive=True
                ),
                ssh_port=_optional_int(
                    raw_node, "ssh_port", 22, ctx, min_value=1, max_value=65535
                ),
                ssh_host=ssh_host,
                gpu_arch=_optional_str(raw_node, "gpu_arch", "sm_121", ctx),
                memory_risky_exclude=_optional_bool(
                    raw_node, "memory_risky_exclude", role is NodeRole.HEAD, ctx
                ),
            )
        )

    if len(head_ids) != 1:
        raise ConfigError(
            f"fleet.toml must declare exactly one node with role='head', found {len(head_ids)}"
        )
    if cluster.head_node_id != head_ids[0]:
        raise ConfigError(
            f"cluster.head_node_id ({cluster.head_node_id!r}) must match the sole head node "
            f"({head_ids[0]!r})"
        )

    return FleetConfig(cluster=cluster, nodes=tuple(nodes), source_path=resolved)


def load_factory_config(
    config_dir: Path | None = None,
    *,
    config_path: Path | None = None,
    fleet_path: Path | None = None,
    require_repo_exists: bool = True,
) -> FactoryConfig:
    """Load both ``config.toml`` and ``fleet.toml`` with cross-file validation."""
    base_dir = config_dir.expanduser() if config_dir is not None else default_config_dir()
    resolved_config = config_path if config_path is not None else base_dir / "config.toml"
    resolved_fleet = fleet_path if fleet_path is not None else base_dir / "fleet.toml"

    app = load_app_config(resolved_config, require_repo_exists=require_repo_exists)
    fleet = load_fleet_config(resolved_fleet, repo_dir=app.paths.repo_dir)
    return FactoryConfig(app=app, fleet=fleet)


def remove_config_section(path: Path, section: str) -> bool:
    """Delete ``[section]`` and its keys from a TOML file, atomically.

    Line surgery, not a round-trip rewrite, so the operator's comments and
    ordering survive. A backup lands beside the file; the write is a tmp +
    ``os.replace``. False when the section was not present.
    """
    path = Path(path)
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    header = f"[{section}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        return False
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].lstrip().startswith("["):
            end = i
            break
    backup = path.with_name(path.name + ".bak-stage-policies")
    backup.write_text("".join(lines), encoding="utf-8")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(lines[:start] + lines[end:]), encoding="utf-8")
    os.replace(tmp, path)
    return True
