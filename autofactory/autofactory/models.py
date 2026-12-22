"""Typed domain models, enums, transition rules, and exceptions for autofactory."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import math
import re
from typing import Any, Mapping
from urllib.parse import urlparse

SUPPORT_TITLE_PREFIXES = ("Delegated support: ", "Technical support: ")

# Who asked for a fleet hold. Only a human surface (CLI, board UI) creates an
# operator hold; an item's own claim is an agent hold. Stored, never inferred.
ORIGIN_OPERATOR = "operator"
ORIGIN_AGENT = "agent"
ORIGINS: frozenset[str] = frozenset({ORIGIN_OPERATOR, ORIGIN_AGENT})


# Every card carries its own money/time allowance; these are the factory defaults
# (`[budget] item_allowed_*` and the spend-budget document override them).
DEFAULT_ITEM_BUDGET_H: float = 12.0
DEFAULT_ITEM_BUDGET_USD: float = 3.0


def _item_budget_value(raw: Any, label: str, *, strictly_positive: bool) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        raise ValueError(f"{label} must be a finite number")
    value = float(raw)
    if strictly_positive and value <= 0.0:
        raise ValueError(f"{label} must be > 0")
    if not strictly_positive and value < 0.0:
        raise ValueError(f"{label} must be >= 0")
    return value


def normalize_item_budget(
    allowed_h: Any = None,
    allowed_usd: Any = None,
    *,
    fallback: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Validate one item allowance pair; a missing value takes ``fallback`` then the default."""
    base = fallback if isinstance(fallback, Mapping) else {}
    if allowed_h is None:
        allowed_h = base.get("allowed_h", DEFAULT_ITEM_BUDGET_H)
    if allowed_usd is None:
        allowed_usd = base.get("allowed_usd", DEFAULT_ITEM_BUDGET_USD)
    return {
        "allowed_h": _item_budget_value(allowed_h, "allowed_h", strictly_positive=True),
        "allowed_usd": _item_budget_value(allowed_usd, "allowed_usd", strictly_positive=False),
    }



def fold_support_title(title: str) -> str:
    """Collapse stacked support markers to the first one so a doubled title cannot persist."""
    text = str(title).strip()
    first = next((p for p in SUPPORT_TITLE_PREFIXES if text.startswith(p)), "")
    if not first:
        return text
    rest = text
    while True:
        marker = next((p for p in SUPPORT_TITLE_PREFIXES if rest.startswith(p)), "")
        if not marker:
            break
        rest = rest[len(marker):].lstrip()
    return f"{first}{rest}" if rest else first.strip()


def display_support_title(title: str) -> str:
    """Visible card title: drop the marker the card's own chrome already names."""
    text = fold_support_title(title)
    for marker in SUPPORT_TITLE_PREFIXES:
        if text.startswith(marker):
            return text[len(marker):].strip()
    return text


class AutofactoryError(Exception):
    """Base exception for all autofactory errors."""


class ConfigError(AutofactoryError):
    """Raised when operator configuration is missing, malformed, or unsafe."""


class DatabaseError(AutofactoryError):
    """Base exception for SQLite state-store errors."""


class StageConsumerError(DatabaseError):
    """Raised when startup finds an item in a stage with no consumer."""

    def __init__(self, message: str, *, rows: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.rows = list(rows or [])


class NotFoundError(DatabaseError):
    """Raised when a referenced entity does not exist."""


class ConflictError(DatabaseError):
    """Raised on CAS mismatch, duplicate active resource, or overlapping claim."""


class CycleError(DatabaseError):
    """Raised when adding a dependency edge would introduce a DAG cycle."""


class GateViolationError(DatabaseError):
    """Raised on recursive gate attempts or bypassing an unresolved gate."""

    def __init__(self, message: str, *, blocked: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.blocked = blocked or {}


class InvalidTransitionError(DatabaseError):
    """Raised when a stage or status transition violates the state machine."""


class AssetAcquisitionError(RuntimeError):
    """Raised when an approved asset acquisition cannot be completed."""

    def __init__(
        self, message: str, *, returncode: int | None = None, detail: str = ""
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.detail = detail or message


class ItemKind(str, Enum):
    MODEL = "model"
    RUNTIME = "runtime"
    COMBO = "combo"
    REPIN = "repin"
    MAINTENANCE = "maintenance"
    MERGE_PR = "merge_pr"
    ASSET = "asset"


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


HF_REPO_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")


def model_card_url(model_repo: str) -> str:
    """Return the Hugging Face model page for a strict ``<org>/<name>`` repo id."""
    repo = str(model_repo or "").strip()
    return f"https://huggingface.co/{repo}" if HF_REPO_ID.match(repo) else ""


_GITHUB_PR_URL = re.compile(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/pull/(\d+)")


def pr_slug(url: str) -> str:
    """``owner/repo`` from a GitHub pull-request URL, or ``""`` for any other text."""
    match = _GITHUB_PR_URL.search(str(url or ""))
    return f"{match.group(1)}/{match.group(2)}" if match else ""


def http_urls(values: Any) -> tuple[str, ...]:
    """Return de-duplicated http(s) URLs from a candidate-provided list."""
    out: list[str] = []
    if not isinstance(values, (list, tuple)):
        return ()
    for raw in values:
        try:
            text = str(raw)
            parsed = urlparse(text)
        except (TypeError, ValueError):
            continue
        if parsed.scheme in {"http", "https"} and parsed.netloc and text not in out:
            out.append(text)
    return tuple(out)


@dataclass(frozen=True)
class LicenseSignature:
    id: str
    pattern: re.Pattern[str]
    license_status: LicenseStatus | None = None


# Ordered by precedence: specific license/authorization phrases first, then
# generic HTTP statuses (which require download context in the classifier).
DOWNLOAD_LICENSE_SIGNATURES: tuple[LicenseSignature, ...] = (
    LicenseSignature(
        "gated-repo",
        re.compile(
            r"GatedRepoError|gated repo|repository is gated|\bgated\b|"
            r"access to model .+? is restricted|repository .+? is restricted",
            re.I,
        ),
        LicenseStatus.GATED,
    ),
    LicenseSignature(
        "license-agreement",
        re.compile(
            r"you must be authenticated|agree to share your contact information|"
            r"accept the (?:license|terms)",
            re.I,
        ),
        LicenseStatus.GATED,
    ),
    LicenseSignature("permission-denied", re.compile(r"\bPermissionDenied\b"), None),
    LicenseSignature(
        "http-403",
        re.compile(r"403 Client Error|HTTP 403|403 Forbidden|status code 403", re.I),
        None,
    ),
    LicenseSignature(
        "http-401",
        re.compile(r"401 Client Error|HTTP 401|401 Unauthorized|status code 401", re.I),
        None,
    ),
)

_DOWNLOAD_CONTEXT = re.compile(r"hf download|huggingface|hf_hub|resolve/", re.I)
_DOWNLOAD_NEGATIVES = re.compile(
    r"Still waiting to acquire lock|No space left|ENOSPC|checksum|hash mismatch|"
    r"timed out|timeout|TimeoutError|connection (?:reset|refused|aborted)|"
    r"ConnectionResetError|50[0-4] (?:Server Error|Bad Gateway|Service Unavailable|"
    r"Gateway Timeout)|Too many open files|EMFILE|RepositoryNotFoundError|"
    r"Permission denied",
    re.I,
)
_PLAIN_404 = re.compile(r"404 Client Error|HTTP 404|404 Not Found|not found", re.I)


@dataclass(frozen=True)
class DownloadFailureVerdict:
    kind: str
    signature: str = ""
    license_status: LicenseStatus | None = None
    matched_text: str = ""


def classify_download_failure(
    error_class: str, returncode: int | None, detail: str
) -> DownloadFailureVerdict:
    """Classify an asset-download failure as a license/authorization or other failure.

    ``returncode`` is recorded for audit but never decides the verdict: ``hf download``
    returns rc=255 for lock contention and transport errors too.
    """
    text = str(detail or "")
    haystack = f"{error_class or ''}\n{text}"
    has_context = "AssetAcquisitionError" in str(error_class or "") or bool(
        _DOWNLOAD_CONTEXT.search(haystack)
    )

    for signature in DOWNLOAD_LICENSE_SIGNATURES[:2]:
        match = signature.pattern.search(haystack)
        if match:
            return DownloadFailureVerdict(
                "license", signature.id, signature.license_status, match.group(0)[:200]
            )

    permission = DOWNLOAD_LICENSE_SIGNATURES[2]
    if has_context:
        match = permission.pattern.search(haystack)
        if match:
            return DownloadFailureVerdict(
                "license", permission.id, permission.license_status, match.group(0)[:200]
            )

    if _DOWNLOAD_NEGATIVES.search(haystack) or _PLAIN_404.search(haystack):
        return DownloadFailureVerdict("other")

    for signature in DOWNLOAD_LICENSE_SIGNATURES[3:]:
        match = signature.pattern.search(haystack)
        if match and has_context:
            return DownloadFailureVerdict(
                "license", signature.id, signature.license_status, match.group(0)[:200]
            )

    return DownloadFailureVerdict("other")


_URL_TOKEN = re.compile(r"(?i)([?&](?:token|access_token)=)[^&\s]+")
_AUTH_HEADER = re.compile(r"(?i)(authorization:\s*)(?:bearer\s+)?[^\s,;]+")
_ENV_TOKEN = re.compile(
    r"(?i)\b(HF_TOKEN|HUGGING_FACE_HUB_TOKEN|HF_HUB_TOKEN)=[^\s]+"
)


def redact_secrets(text: str, *, limit: int = 2000) -> str:
    """Redact tokens and Authorization headers before persisting error text."""
    cleaned = _AUTH_HEADER.sub(r"\1REDACTED", str(text or ""))
    cleaned = _URL_TOKEN.sub(r"\1REDACTED", cleaned)
    cleaned = _ENV_TOKEN.sub(r"\1=REDACTED", cleaned)
    return cleaned[:limit]


class Track(str, Enum):
    PRODUCTION = "production"
    SUPPORT = "support"
    DISCOVERY = "discovery"


class Stage(str, Enum):
    # A scout turn only: no card may hold this stage (the items CHECK refuses
    # it), exactly like WATCH. The scout's own OMP runner step keeps the name
    # ``discovery``.
    SCOUT = "scout"
    # The two holding stages of the discovery track: a card waits here until a
    # promotion moves it to production ``fit_assessment``.
    INTAKE_NEW = "intake_new"
    INTAKE_REPIN = "intake_repin"
    # Legacy: historical stage_runs rows recorded the old single holding stage.
    # No track declares it, the items CHECK refuses it, and nothing writes it.
    DISCOVERY = "discovery"
    FIT_ASSESSMENT = "fit_assessment"
    PRE_PRODUCTION = "pre_production"
    PERFORMANCE_ASSESSMENT = "performance_assessment"
    INCLUSION_ASSESSMENT = "inclusion_assessment"
    ASSET_ACQUISITION = "asset_acquisition"
    BACKLOG = "backlog"
    RESEARCHING = "researching"
    AUTHORING = "authoring"
    VERIFYING = "verifying"
    # A watch decision run only: no card may hold this stage, and neither track
    # admits it (``TRACK_STAGES`` omits it and the items CHECK refuses it).
    WATCH = "watch"
    DONE = "done"
    RETIRED = "retired"


class ItemStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    TROUBLESHOOTING = "troubleshooting"
    AWAITING_APPROVAL = "awaiting_approval"
    BLOCKED = "blocked"
    PARKED = "parked"
    AWAITING_MERGE = "awaiting_merge"
    DONE = "done"
    RETIRED = "retired"


# Troubleshooting is daemon-owned: only a running stage may enter it, and the
# daemon leaves it by re-queueing, escalating, or blocking. An operator may
# still retire a card outright; retirement is terminal and voids its gates.
TROUBLESHOOTING_ENTRY_STATUSES: frozenset[ItemStatus] = frozenset({ItemStatus.RUNNING})
TROUBLESHOOTING_EXIT_STATUSES: frozenset[ItemStatus] = frozenset(
    {ItemStatus.QUEUED, ItemStatus.AWAITING_APPROVAL, ItemStatus.BLOCKED, ItemStatus.RETIRED}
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
    EDIT = "edit"


class GapState(str, Enum):
    """The gap lifecycle; only ``open`` lifts a fence, and only inside a window."""

    IDLE = "idle"
    OPENING = "opening"
    OPEN = "open"
    CLOSING = "closing"
    FAILED = "failed"


class GapAuditAction(str, Enum):
    CREATED = "created"
    CANCELLED = "cancelled"
    OPENING = "opening"
    OPENED = "opened"
    FAILED = "failed"
    CLOSING = "closing"
    CLOSED = "closed"
    CLOSE_FAILED = "close_failed"
    LOAN = "loan"
    MISSED = "missed"


class RunnerKind(str, Enum):
    OMP = "omp"
    SSH_EXEC = "ssh_exec"
    GIT_PR = "git_pr"


VALID_NODE_COSTS: frozenset[int] = frozenset(range(1, 7))

TERMINAL_STAGES: frozenset[Stage] = frozenset({Stage.DONE, Stage.RETIRED})

# Stages the scheduler never dispatches: work parked here is not yet admitted
# to the dispatch queue (same predicate as the watch detectors and the TUI's
# "Discovery hold"). Admission is a property of the stage, never the track or
# source: a discovery-sourced card promoted to an admitted stage can starve.
HOLDING_STAGES: frozenset[Stage] = frozenset({Stage.INTAKE_NEW, Stage.INTAKE_REPIN})
# The same predicate for payloads that carry stage values as plain strings.
HOLDING_STAGE_VALUES: frozenset[str] = frozenset(stage.value for stage in HOLDING_STAGES)

SUPPORT_DISPATCH_STAGES: tuple[Stage, ...] = (
    Stage.BACKLOG,
    Stage.RESEARCHING,
    Stage.AUTHORING,
    Stage.VERIFYING,
)

TRACK_STAGES: dict[Track, tuple[Stage, ...]] = {
    Track.PRODUCTION: (
        Stage.FIT_ASSESSMENT,
        Stage.PRE_PRODUCTION,
        Stage.PERFORMANCE_ASSESSMENT,
        Stage.INCLUSION_ASSESSMENT,
        Stage.ASSET_ACQUISITION,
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
    # SCOUT is a run-only stage (like WATCH): declared in the ladder, refused by
    # the items CHECK. A card waits at one of the two intake stages until a
    # promotion moves it to production ``fit_assessment``.
    Track.DISCOVERY: (
        Stage.SCOUT,
        Stage.INTAKE_NEW,
        Stage.INTAKE_REPIN,
        Stage.RETIRED,
    ),
}

_ALL_ITEM_KINDS = frozenset(kind.value for kind in ItemKind)
_ALL_ITEM_SOURCES = frozenset(source.value for source in ItemSource)

# Every item-holding stage names the pass that consumes it and the card
# kinds/sources that pass accepts. Terminal stages have no consumer by design;
# an item in any other stage with no matching entry is an orphaned card.
STAGE_CONSUMERS: dict[tuple[Track, Stage], tuple[str, frozenset[str], frozenset[str]]] = {
    (Track.DISCOVERY, Stage.SCOUT): (
        "discovery_scout",
        frozenset({"model", "runtime", "combo"}),
        frozenset({"discovery"}),
    ),
    (Track.DISCOVERY, Stage.INTAKE_NEW): (
        "intake",
        frozenset({"model", "runtime", "combo"}),
        frozenset({"discovery"}),
    ),
    (Track.DISCOVERY, Stage.INTAKE_REPIN): (
        "intake",
        frozenset({"repin"}),
        _ALL_ITEM_SOURCES,
    ),
    (Track.PRODUCTION, Stage.FIT_ASSESSMENT): ("runtime", _ALL_ITEM_KINDS, _ALL_ITEM_SOURCES),
    (Track.PRODUCTION, Stage.PRE_PRODUCTION): ("runtime", _ALL_ITEM_KINDS, _ALL_ITEM_SOURCES),
    (Track.PRODUCTION, Stage.PERFORMANCE_ASSESSMENT): (
        "runtime",
        _ALL_ITEM_KINDS,
        _ALL_ITEM_SOURCES,
    ),
    (Track.PRODUCTION, Stage.INCLUSION_ASSESSMENT): (
        "runtime",
        _ALL_ITEM_KINDS,
        _ALL_ITEM_SOURCES,
    ),
    (Track.PRODUCTION, Stage.ASSET_ACQUISITION): (
        "runtime",
        frozenset({"asset"}),
        _ALL_ITEM_SOURCES,
    ),
    (Track.SUPPORT, Stage.BACKLOG): ("handle_support", _ALL_ITEM_KINDS, _ALL_ITEM_SOURCES),
    (Track.SUPPORT, Stage.RESEARCHING): ("handle_support", _ALL_ITEM_KINDS, _ALL_ITEM_SOURCES),
    (Track.SUPPORT, Stage.AUTHORING): ("handle_support", _ALL_ITEM_KINDS, _ALL_ITEM_SOURCES),
    (Track.SUPPORT, Stage.VERIFYING): ("handle_support", _ALL_ITEM_KINDS, _ALL_ITEM_SOURCES),
}


def stage_consumer_for(
    track: Track | str,
    stage: Stage | str,
    kind: ItemKind | str,
    source: ItemSource | str,
) -> str:
    """The pass consuming a card at ``(track, stage)``, or ``""`` when none does."""
    try:
        entry = STAGE_CONSUMERS.get((Track(track), Stage(stage)))
    except ValueError:
        return ""
    if entry is None:
        return ""
    consumer, kinds, sources = entry
    if str(ItemKind(kind).value) in kinds and str(ItemSource(source).value) in sources:
        return consumer
    return ""

TRACK_TRANSITIONS: dict[Track, dict[Stage, frozenset[Stage]]] = {
    Track.PRODUCTION: {
        Stage.FIT_ASSESSMENT: frozenset({Stage.PRE_PRODUCTION, Stage.RETIRED}),
        Stage.PRE_PRODUCTION: frozenset({Stage.PERFORMANCE_ASSESSMENT, Stage.RETIRED}),
        Stage.PERFORMANCE_ASSESSMENT: frozenset(
            {Stage.INCLUSION_ASSESSMENT, Stage.PRE_PRODUCTION, Stage.RETIRED}
        ),
        Stage.INCLUSION_ASSESSMENT: frozenset(
            {Stage.DONE, Stage.RETIRED, Stage.PERFORMANCE_ASSESSMENT, Stage.FIT_ASSESSMENT}
        ),
        Stage.ASSET_ACQUISITION: frozenset({Stage.DONE, Stage.RETIRED}),
        Stage.DONE: frozenset(
            {Stage.PERFORMANCE_ASSESSMENT, Stage.INCLUSION_ASSESSMENT}
        ),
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
    Track.DISCOVERY: {
        # No item holds SCOUT; the ladder only names it so stage runs can.
        Stage.SCOUT: frozenset(),
        # The forward exit is production fit_assessment, declared as a
        # cross-track edge below; a same-track move there is impossible.
        Stage.INTAKE_NEW: frozenset({Stage.FIT_ASSESSMENT, Stage.RETIRED}),
        Stage.INTAKE_REPIN: frozenset({Stage.FIT_ASSESSMENT, Stage.RETIRED}),
        Stage.RETIRED: frozenset(),
    },
}

# The only moves that change an item's track: a holding-stage promotion lands on
# production ``fit_assessment``, and a non-discovery source that can never promote
# out of ``intake_new`` moves to the support backlog as kept work. Every other
# cross-track move is refused.
CROSS_TRACK_TRANSITIONS: frozenset[tuple[Track, Stage, Track, Stage]] = frozenset(
    {
        (Track.DISCOVERY, Stage.INTAKE_NEW, Track.PRODUCTION, Stage.FIT_ASSESSMENT),
        (Track.DISCOVERY, Stage.INTAKE_REPIN, Track.PRODUCTION, Stage.FIT_ASSESSMENT),
        (Track.DISCOVERY, Stage.INTAKE_NEW, Track.SUPPORT, Stage.BACKLOG),
        (Track.DISCOVERY, Stage.INTAKE_REPIN, Track.SUPPORT, Stage.BACKLOG),
    }
)


def holding_route_for(
    kind: ItemKind | str, source: ItemSource | str = ItemSource.DISCOVERY
) -> tuple[Track, Stage]:
    """The holding lane a new card of ``kind`` from ``source`` lands in."""
    kind_enum = ItemKind(kind)
    source_enum = ItemSource(source)
    if kind_enum is ItemKind.REPIN:
        return Track.DISCOVERY, Stage.INTAKE_REPIN
    if source_enum is ItemSource.DISCOVERY and kind_enum in {
        ItemKind.MODEL,
        ItemKind.RUNTIME,
        ItemKind.COMBO,
    }:
        return Track.DISCOVERY, Stage.INTAKE_NEW
    return Track.SUPPORT, Stage.BACKLOG


def holding_stage_for(
    kind: ItemKind | str, source: ItemSource | str = ItemSource.DISCOVERY
) -> Stage:
    """The holding stage a new card of ``kind`` from ``source`` waits at."""
    return holding_route_for(kind, source)[1]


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
    stage: Stage = Stage.FIT_ASSESSMENT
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
    dismissed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind.value,
            "title": fold_support_title(self.title),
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
            "dismissed_at": self.dismissed_at,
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
    # The fence's typed workload record (kind, stop/start commands, evidence).
    workload_spec: dict[str, Any] = field(default_factory=dict)
    # A recorded recipe replacement awaiting its next gap (or an immediate apply).
    pending_cutover: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    window_name: str = ""
    guardrail_proof: tuple[dict[str, Any], ...] = ()
    launch_meta: dict[str, Any] = field(default_factory=dict)
    acquired_at: str = ""
    expires_at: float | None = None
    released_at: str = ""
    release_reason: str = ""
    # Meaningful for permanent fences (who asked); internal leases keep the default.
    origin: str = ORIGIN_AGENT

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
            "workload_spec": dict(self.workload_spec),
            "pending_cutover": dict(self.pending_cutover),
            "reason": self.reason,
            "window_name": self.window_name,
            "guardrail_proof": list(self.guardrail_proof),
            "launch_meta": dict(self.launch_meta),
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "released_at": self.released_at,
            "release_reason": self.release_reason,
            "origin": self.origin,
        }


@dataclass(frozen=True)
class Reservation:
    """A queued fleet claim; it takes its full node set at once, never partially."""

    id: str
    holder: str
    reason: str
    node_ids: tuple[str, ...] = ()
    tp: int = 1
    node_cost: int = 1
    count: int = 1
    memory_risky: bool = False
    window_name: str = ""
    purpose: LeasePurpose = LeasePurpose.MANUAL
    item_id: str | None = None
    holder_item_id: str | None = None
    lease_ids: tuple[str, ...] = ()
    requested_at: str = ""
    expires_at: float = 0.0
    released_at: str = ""
    release_reason: str = ""
    actor: str = ""
    origin: str = ORIGIN_AGENT
    # True for a queued "Permanent Production Fence"; expires_at is then unused.
    fence: bool = False
    workload: str = ""
    # A queued fence request carries the workload its eventual lease must keep.
    workload_spec: dict[str, Any] = field(default_factory=dict)
    blocked_reason: str = ""

    @property
    def priority_class(self) -> str:
        """The ordering class: operator holds outrank every agent hold."""
        return ORIGIN_OPERATOR if self.origin == ORIGIN_OPERATOR else ORIGIN_AGENT

    @property
    def node_count(self) -> int:
        """The total nodes this reservation will hold before it is satisfied."""
        return len(self.node_ids) if self.node_ids else self.node_cost * self.count

    @property
    def is_released(self) -> bool:
        return bool(self.released_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "holder": self.holder,
            "reason": self.reason,
            "node_ids": list(self.node_ids),
            "tp": self.tp,
            "node_cost": self.node_cost,
            "count": self.count,
            "node_count": self.node_count,
            "memory_risky": self.memory_risky,
            "window_name": self.window_name,
            "purpose": self.purpose.value,
            "item_id": self.item_id,
            "holder_item_id": self.holder_item_id,
            "lease_ids": list(self.lease_ids),
            "requested_at": self.requested_at,
            "expires_at": self.expires_at,
            "released_at": self.released_at,
            "release_reason": self.release_reason,
            "actor": self.actor,
            "origin": self.origin,
            "priority_class": self.priority_class,
            "fence": self.fence,
            "workload": self.workload,
            "workload_spec": dict(self.workload_spec),
            "blocked_reason": self.blocked_reason,
        }


@dataclass(frozen=True)
class ItemDeferral:
    """The last repeated dispatch deferral for an item, deduped by reason and blockers.

    A deferral that repeats unchanged bumps ``count`` and ``last_seen_at`` only:
    the item keeps its version and the scheduler holds the run for a cooldown.
    A changed reason/blocker set replaces the row and writes the transition.
    """

    item_id: str
    stage: str
    reason: str
    blockers: str = ""
    count: int = 1
    first_seen_at: str = ""
    last_seen_at: str = ""
    last_attempt_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "stage": self.stage,
            "reason": self.reason,
            "blockers": self.blockers,
            "count": self.count,
            "first_seen_at": self.first_seen_at,
            "last_seen_at": self.last_seen_at,
            "last_attempt_at": self.last_attempt_at,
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
    # The fence this entry is about; blank on rows written before it was recorded.
    lease_id: str = ""
    # An edit's field names, before and after values; empty for fence/unfence.
    detail: dict[str, Any] = field(default_factory=dict)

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
            "lease_id": self.lease_id,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class Gap:
    """A booked window in which one fence's nodes are handed to queued work.

    ``start_at``/``end_at`` are the absolute anchor window.  With a recurrence
    the anchor must be one occurrence; ``weekdays`` are local weekdays (Monday
    is 0) and ``recur_start``/``recur_end`` are local ``HH:MM`` in ``timezone``.
    """

    id: str
    fence_lease_id: str
    start_at: float
    end_at: float
    reason: str
    creator: str
    created_at: str = ""
    weekdays: tuple[int, ...] = ()
    recur_start: str = ""
    recur_end: str = ""
    timezone: str = ""
    recur_until: float | None = None
    cancelled_at: str = ""
    cancel_reason: str = ""
    state: GapState = GapState.IDLE
    window_start_at: float | None = None
    window_end_at: float | None = None
    window_opened_at: str = ""
    window_closed_at: str = ""
    last_error: str = ""
    # Failed close-window start attempts for the current window (bounded in gaprunner).
    start_attempts: int = 0
    # The last failure was a transport interruption, not a workload refusal; a
    # live window retries it (bounded, backed off) instead of staying dead.
    last_retryable: bool = False
    last_attempt_at: float = 0.0

    @property
    def is_cancelled(self) -> bool:
        return bool(self.cancelled_at)

    @property
    def recurring(self) -> bool:
        return bool(self.weekdays)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "fence_lease_id": self.fence_lease_id,
            "start_at": self.start_at,
            "end_at": self.end_at,
            "reason": self.reason,
            "creator": self.creator,
            "created_at": self.created_at,
            "weekdays": list(self.weekdays),
            "recur_start": self.recur_start,
            "recur_end": self.recur_end,
            "timezone": self.timezone,
            "recur_until": self.recur_until,
            "cancelled_at": self.cancelled_at,
            "cancel_reason": self.cancel_reason,
            "state": self.state.value,
            "window_start_at": self.window_start_at,
            "window_end_at": self.window_end_at,
            "window_opened_at": self.window_opened_at,
            "window_closed_at": self.window_closed_at,
            "last_error": self.last_error,
            "start_attempts": self.start_attempts,
            "last_retryable": self.last_retryable,
            "last_attempt_at": self.last_attempt_at,
        }


@dataclass(frozen=True)
class GapAuditEntry:
    """One append-only gap record: a lifecycle step, a loan, or a missed window."""

    id: int
    gap_id: str
    fence_lease_id: str
    ts: str
    action: GapAuditAction
    scheduled_start: float | None = None
    scheduled_end: float | None = None
    observed_at: str = ""
    detail: str = ""
    actor: str = ""
    lease_id: str = ""
    node_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "gap_id": self.gap_id,
            "fence_lease_id": self.fence_lease_id,
            "ts": self.ts,
            "action": self.action.value,
            "scheduled_start": self.scheduled_start,
            "scheduled_end": self.scheduled_end,
            "observed_at": self.observed_at,
            "detail": self.detail,
            "actor": self.actor,
            "lease_id": self.lease_id,
            "node_ids": list(self.node_ids),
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
    finalizing_at: str = ""
    cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    provider: str = ""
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
            "finalizing_at": self.finalizing_at,
            "cost_usd": self.cost_usd,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "model": self.model,
            "provider": self.provider,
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
    overrides: tuple[str, ...] = ()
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
            "overrides": list(self.overrides),
            "receipt_dir": self.receipt_dir,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class Reclaim:
    """One superseded pin: the artifact a shipped re-pin replaced."""

    id: str
    item_id: str
    gate_id: str
    recipe_path: str
    kind: str  # 'container' | 'hf'
    old_value: str
    old_ref: str
    new_value: str
    ship_at: str
    reclaim_state: str = "pending"  # pending | reclaimed | failed
    node_id: str = ""
    freed_bytes: int = 0
    command: str = ""
    error: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "item_id": self.item_id,
            "gate_id": self.gate_id,
            "recipe_path": self.recipe_path,
            "kind": self.kind,
            "old_value": self.old_value,
            "old_ref": self.old_ref,
            "new_value": self.new_value,
            "ship_at": self.ship_at,
            "reclaim_state": self.reclaim_state,
            "node_id": self.node_id,
            "freed_bytes": self.freed_bytes,
            "command": self.command,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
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


@dataclass(frozen=True)
class ScheduledTask:
    """One in-daemon periodic task: its cadence, last outcome, and live claim.

    ``name`` is the handler key and the row's identity; ``next_run_at`` is a
    REAL epoch like ``Item.next_retry_at``. A non-empty ``claim_holder`` means a
    run owns the row; ``claim_proc`` is the owner's process signature, so a live
    holder is never displaced and a dead one is recovered at startup.
    """

    name: str
    title: str
    owner: str
    interval_s: int
    at_hour: str
    enabled: bool
    timeout_s: int
    next_run_at: float
    last_started_at: str
    last_finished_at: str
    last_outcome: str
    last_detail: str
    last_duration_s: float
    failures: int
    claim_holder: str
    claim_proc: str
    claim_started_at: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "owner": self.owner,
            "interval_s": self.interval_s,
            "at_hour": self.at_hour,
            "enabled": self.enabled,
            "timeout_s": self.timeout_s,
            "next_run_at": self.next_run_at,
            "last_started_at": self.last_started_at,
            "last_finished_at": self.last_finished_at,
            "last_outcome": self.last_outcome,
            "last_detail": self.last_detail,
            "last_duration_s": self.last_duration_s,
            "failures": self.failures,
            "claim_holder": self.claim_holder,
            "claim_started_at": self.claim_started_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


WATCH_STATES: frozenset[str] = frozenset(
    {"open", "quiet", "repaired", "escalated", "stale", "closed"}
)
WATCH_SEVERITIES: frozenset[str] = frozenset({"info", "warn", "critical"})


@dataclass(frozen=True)
class WatchFinding:
    """One derived sighting of a failure mode no single stage can see.

    ``key`` is ``sha1(detector|subject|signature)[:12]``: a stable signature makes
    a repeated sighting update the row and a changed one open a new key, so
    first/last seen stay meaningful without a history table.
    """

    key: str
    detector: str
    severity: str
    subject: str
    evidence: dict[str, Any]
    state: str
    first_seen: str
    last_seen: str
    action: str = ""
    action_at: str = ""
    agent_run_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "detector": self.detector,
            "severity": self.severity,
            "subject": self.subject,
            "evidence": self.evidence,
            "state": self.state,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "action": self.action,
            "action_at": self.action_at,
            "agent_run_id": self.agent_run_id,
        }


@dataclass(frozen=True)
class StorageEntry:
    """One append-only pool ledger row: an admission or a measured free.

    ``bytes`` is the checkpoint size an admit reserves, or the measured
    ``df -B1`` delta a free recorded. ``models`` is 1 only when a whole repo
    enters or leaves the cache; a re-pin is 0 on both sides. A ``free`` row
    grants credit only while ``paired_id`` is empty; an admit stamps the rows it
    consumed oldest-first with its own id.
    """

    id: str
    created_at: str
    kind: str  # 'admit' | 'free'
    bytes: int
    models: int
    subject: str
    item_id: str = ""
    paired_id: str = ""
    note: str = ""
    receipt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "kind": self.kind,
            "bytes": self.bytes,
            "models": self.models,
            "subject": self.subject,
            "item_id": self.item_id,
            "paired_id": self.paired_id,
            "note": self.note,
            "receipt": self.receipt,
        }
