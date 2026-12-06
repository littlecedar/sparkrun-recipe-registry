"""Typed domain models, enums, transition rules, and exceptions for autofactory."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class AutofactoryError(Exception):
    """Base exception for all autofactory errors."""


class ConfigError(AutofactoryError):
    """Raised when operator configuration is missing, malformed, or unsafe."""


class DatabaseError(AutofactoryError):
    """Base exception for SQLite state-store errors."""


class NotFoundError(DatabaseError):
    """Raised when a referenced entity does not exist."""


class ConflictError(DatabaseError):
    """Raised on CAS mismatch, duplicate active resource, or overlapping claim."""


class CycleError(DatabaseError):
    """Raised when adding a dependency edge would introduce a DAG cycle."""


class GateViolationError(DatabaseError):
    """Raised on recursive gate attempts or bypassing an unresolved gate."""


class InvalidTransitionError(DatabaseError):
    """Raised when a stage or status transition violates the state machine."""


class ItemKind(str, Enum):
    MODEL = "model"
    RUNTIME = "runtime"
    COMBO = "combo"
    REPIN = "repin"
    MAINTENANCE = "maintenance"


class ItemSource(str, Enum):
    DISCOVERY = "discovery"
    OPERATOR = "operator"
    MAINTENANCE = "maintenance"


class LicenseStatus(str, Enum):
    UNKNOWN = "unknown"
    PERMISSIVE = "permissive"
    GATED = "gated"
    NON_COMMERCIAL = "non_commercial"
    RESTRICTED = "restricted"


class Track(str, Enum):
    PRODUCTION = "production"
    SUPPORT = "support"


class Stage(str, Enum):
    DISCOVERY = "discovery"
    FIT_ASSESSMENT = "fit_assessment"
    PRE_PRODUCTION = "pre_production"
    PERFORMANCE_ASSESSMENT = "performance_assessment"
    INCLUSION_ASSESSMENT = "inclusion_assessment"
    BACKLOG = "backlog"
    RESEARCHING = "researching"
    AUTHORING = "authoring"
    VERIFYING = "verifying"
    DONE = "done"
    RETIRED = "retired"


class ItemStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    TROUBLESHOOTING = "troubleshooting"
    AWAITING_APPROVAL = "awaiting_approval"
    BLOCKED = "blocked"
    PARKED = "parked"
    DONE = "done"
    RETIRED = "retired"


# Troubleshooting is daemon-owned: only a running stage may enter it, and the
# daemon always leaves it by re-queueing, escalating, or blocking.
TROUBLESHOOTING_ENTRY_STATUSES: frozenset[ItemStatus] = frozenset({ItemStatus.RUNNING})
TROUBLESHOOTING_EXIT_STATUSES: frozenset[ItemStatus] = frozenset(
    {ItemStatus.QUEUED, ItemStatus.AWAITING_APPROVAL, ItemStatus.BLOCKED}
)


class GateType(str, Enum):
    POST_FIT = "post_fit"
    ASSET_ACQUISITION = "asset_acquisition"
    LICENSE_UNLOCK = "license_unlock"
    FAILURE_TRIAGE = "failure_triage"
    SHIP_OR_RETIRE = "ship_or_retire"
    UNKNOWN_EXCEPTION = "unknown_exception"


class GateStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    DEFERRED = "deferred"


class NodeRole(str, Enum):
    HEAD = "head"
    WORKER = "worker"


class LeasePurpose(str, Enum):
    BENCHMARK = "benchmark"
    BUILD = "build"
    MANUAL = "manual"
    FENCE = "fence"


class FenceAction(str, Enum):
    FENCE = "fence"
    UNFENCE = "unfence"


class RunnerKind(str, Enum):
    OMP = "omp"
    SSH_EXEC = "ssh_exec"
    GIT_PR = "git_pr"


VALID_NODE_COSTS: frozenset[int] = frozenset(range(1, 7))

TERMINAL_STAGES: frozenset[Stage] = frozenset({Stage.DONE, Stage.RETIRED})

TRACK_STAGES: dict[Track, tuple[Stage, ...]] = {
    Track.PRODUCTION: (
        Stage.DISCOVERY,
        Stage.FIT_ASSESSMENT,
        Stage.PRE_PRODUCTION,
        Stage.PERFORMANCE_ASSESSMENT,
        Stage.INCLUSION_ASSESSMENT,
        Stage.DONE,
        Stage.RETIRED,
    ),
    Track.SUPPORT: (
        Stage.BACKLOG,
        Stage.RESEARCHING,
        Stage.AUTHORING,
        Stage.VERIFYING,
        Stage.DONE,
        Stage.RETIRED,
    ),
}

TRACK_TRANSITIONS: dict[Track, dict[Stage, frozenset[Stage]]] = {
    Track.PRODUCTION: {
        Stage.DISCOVERY: frozenset({Stage.FIT_ASSESSMENT, Stage.RETIRED}),
        Stage.FIT_ASSESSMENT: frozenset({Stage.PRE_PRODUCTION, Stage.RETIRED}),
        Stage.PRE_PRODUCTION: frozenset({Stage.PERFORMANCE_ASSESSMENT, Stage.RETIRED}),
        Stage.PERFORMANCE_ASSESSMENT: frozenset(
            {Stage.INCLUSION_ASSESSMENT, Stage.PRE_PRODUCTION, Stage.RETIRED}
        ),
        Stage.INCLUSION_ASSESSMENT: frozenset(
            {Stage.DONE, Stage.RETIRED, Stage.PERFORMANCE_ASSESSMENT}
        ),
        Stage.DONE: frozenset({Stage.PERFORMANCE_ASSESSMENT}),
        Stage.RETIRED: frozenset(),
    },
    Track.SUPPORT: {
        Stage.BACKLOG: frozenset(
            {Stage.RESEARCHING, Stage.AUTHORING, Stage.VERIFYING, Stage.RETIRED}
        ),
        Stage.RESEARCHING: frozenset(
            {Stage.AUTHORING, Stage.VERIFYING, Stage.BACKLOG, Stage.RETIRED}
        ),
        Stage.AUTHORING: frozenset(
            {Stage.VERIFYING, Stage.RESEARCHING, Stage.BACKLOG, Stage.RETIRED}
        ),
        Stage.VERIFYING: frozenset(
            {Stage.DONE, Stage.AUTHORING, Stage.RESEARCHING, Stage.RETIRED}
        ),
        Stage.DONE: frozenset({Stage.VERIFYING}),
        Stage.RETIRED: frozenset(),
    },
}

RESOLVED_GATE_STATUSES: frozenset[GateStatus] = frozenset(
    {GateStatus.APPROVED, GateStatus.REJECTED}
)


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with microsecond precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class Item:
    id: str
    kind: ItemKind
    title: str
    track: Track = Track.PRODUCTION
    model_repo: str = ""
    model_revision: str = ""
    runtime_name: str = ""
    target_lane: str = ""
    recipe_path: str = ""
    node_cost: int = 1
    tp: int = 1
    pp: int = 1
    memory_risky: bool = False
    license_status: LicenseStatus = LicenseStatus.UNKNOWN
    priority_tier: int = 10
    estimate_h: float = 1.0
    stage: Stage = Stage.DISCOVERY
    status: ItemStatus = ItemStatus.QUEUED
    retry_count: int = 0
    last_error_sig: str = ""
    next_retry_at: float = 0.0
    pr_branch: str = ""
    pr_url: str = ""
    spec: dict[str, Any] = field(default_factory=dict)
    fit: dict[str, Any] = field(default_factory=dict)
    inclusion: dict[str, Any] = field(default_factory=dict)
    version: int = 1
    created_at: str = ""
    updated_at: str = ""
    source: ItemSource = ItemSource.OPERATOR
    shipped_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "title": self.title,
            "track": self.track.value,
            "model_repo": self.model_repo,
            "model_revision": self.model_revision,
            "runtime_name": self.runtime_name,
            "target_lane": self.target_lane,
            "recipe_path": self.recipe_path,
            "node_cost": self.node_cost,
            "tp": self.tp,
            "pp": self.pp,
            "memory_risky": self.memory_risky,
            "license_status": self.license_status.value,
            "priority_tier": self.priority_tier,
            "estimate_h": self.estimate_h,
            "stage": self.stage.value,
            "status": self.status.value,
            "retry_count": self.retry_count,
            "last_error_sig": self.last_error_sig,
            "next_retry_at": self.next_retry_at,
            "pr_branch": self.pr_branch,
            "pr_url": self.pr_url,
            "spec": self.spec,
            "fit": self.fit,
            "inclusion": self.inclusion,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "source": self.source.value,
            "shipped_at": self.shipped_at,
        }


@dataclass(frozen=True)
class Dependency:
    blocker_id: str
    blocked_id: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocker_id": self.blocker_id,
            "blocked_id": self.blocked_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class Gate:
    id: str
    item_id: str
    gate_type: GateType
    status: GateStatus
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    requested_at: str = ""
    resolved_at: str = ""
    resolved_by: str = ""
    decision_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item_id": self.item_id,
            "gate_type": self.gate_type.value,
            "status": self.status.value,
            "summary": self.summary,
            "details": self.details,
            "requested_at": self.requested_at,
            "resolved_at": self.resolved_at,
            "resolved_by": self.resolved_by,
            "decision_note": self.decision_note,
        }


@dataclass(frozen=True)
class Node:
    node_id: str
    role: NodeRole
    memory_gib: float = 128.0
    health: str = "unknown"
    mem_avail_pct: float | None = None
    beegfs_ok: bool | None = None
    running_containers: tuple[str, ...] = ()
    last_probed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "role": self.role.value,
            "memory_gib": self.memory_gib,
            "health": self.health,
            "mem_avail_pct": self.mem_avail_pct,
            "beegfs_ok": self.beegfs_ok,
            "running_containers": list(self.running_containers),
            "last_probed_at": self.last_probed_at,
        }


@dataclass(frozen=True)
class Lease:
    id: str
    item_id: str | None
    holder: str
    purpose: LeasePurpose
    node_ids: tuple[str, ...]
    permanent: bool = False
    workload: str = ""
    reason: str = ""
    window_name: str = ""
    guardrail_proof: tuple[dict[str, Any], ...] = ()
    launch_meta: dict[str, Any] = field(default_factory=dict)
    acquired_at: str = ""
    expires_at: float | None = None
    released_at: str = ""
    release_reason: str = ""

    @property
    def is_released(self) -> bool:
        return bool(self.released_at)

    def is_active(self, now: float) -> bool:
        if self.released_at:
            return False
        if self.permanent:
            return True
        return self.expires_at is not None and self.expires_at > now

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item_id": self.item_id,
            "holder": self.holder,
            "purpose": self.purpose.value,
            "node_ids": list(self.node_ids),
            "permanent": self.permanent,
            "workload": self.workload,
            "reason": self.reason,
            "window_name": self.window_name,
            "guardrail_proof": list(self.guardrail_proof),
            "launch_meta": dict(self.launch_meta),
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "released_at": self.released_at,
            "release_reason": self.release_reason,
        }


@dataclass(frozen=True)
class FenceAuditEntry:
    id: int
    ts: str
    action: FenceAction
    actor: str
    node_ids: tuple[str, ...]
    workload: str
    reason: str
    forced: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "action": self.action.value,
            "actor": self.actor,
            "node_ids": list(self.node_ids),
            "workload": self.workload,
            "reason": self.reason,
            "forced": self.forced,
        }


@dataclass(frozen=True)
class StageRun:
    id: str
    item_id: str
    stage: Stage
    attempt: int
    runner_kind: RunnerKind
    run_kind: str
    status: str
    started_at: str
    finished_at: str = ""
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    output: dict[str, Any] = field(default_factory=dict)
    log_path: str = ""
    error_class: str = ""
    error_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item_id": self.item_id,
            "stage": self.stage.value,
            "attempt": self.attempt,
            "runner_kind": self.runner_kind.value,
            "run_kind": self.run_kind,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "cost_usd": self.cost_usd,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "output": self.output,
            "log_path": self.log_path,
            "error_class": self.error_class,
            "error_detail": self.error_detail,
        }


@dataclass(frozen=True)
class Receipt:
    id: str
    item_id: str
    stage_run_id: str | None
    recipe_path: str
    hosts: tuple[str, ...]
    sparkrun_task_id: str = ""
    image_digest: str = ""
    model_revision: str = ""
    ttr_s: float | None = None
    boot_verdict: str = ""
    oom_verdict: str = "unknown"
    measured: bool = False
    throughput: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    metrics_status: dict[str, Any] = field(default_factory=dict)
    serve_logs: tuple[str, ...] = ()
    receipt_dir: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item_id": self.item_id,
            "stage_run_id": self.stage_run_id,
            "recipe_path": self.recipe_path,
            "hosts": list(self.hosts),
            "sparkrun_task_id": self.sparkrun_task_id,
            "image_digest": self.image_digest,
            "model_revision": self.model_revision,
            "ttr_s": self.ttr_s,
            "boot_verdict": self.boot_verdict,
            "oom_verdict": self.oom_verdict,
            "measured": self.measured,
            "throughput": self.throughput,
            "quality": self.quality,
            "metrics_status": self.metrics_status,
            "serve_logs": list(self.serve_logs),
            "receipt_dir": self.receipt_dir,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class Event:
    id: int
    ts: str
    entity_type: str
    entity_id: str
    event_type: str
    actor: str
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ts": self.ts,
            "entity_type": self.entity_type,
            "entity_id": self.entity_id,
            "event_type": self.event_type,
            "actor": self.actor,
            "payload": self.payload,
        }
