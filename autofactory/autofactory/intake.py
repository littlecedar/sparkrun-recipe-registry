"""Policy-driven intake: promote queue cards out of the discovery holding stages.

New candidates land at ``intake_new`` / ``intake_repin`` (``pipeline/discovery.py``,
``pipeline/updates.py``) on the discovery track, and the scheduler never dispatches
those stages: ``REQUIRED_PIPELINE_STAGES`` starts at ``fit_assessment``.  Left alone
the pool grows while the worker pool sits idle.  The live ``intake_new`` policy in
``<state_dir>/stage-policies.json`` turns that pool into work on a human-set budget; it
ships disabled, so nothing moves until an operator enables the stage.

Every decision is recorded on the item itself under ``spec.intake`` (actor
``scheduler:intake``) so the board can explain a queue, and each promotion also appends
``item.intake_promoted`` (the per-day budget counts those events).  A refusal is recorded
only when the item's decision changes, so a stable wait costs no writes.

Two refusals are not waits.  ``source_not_selected`` means the card came from a source
that can never promote out of ``intake_new`` (only a discovery-sourced model, runtime or
combo card has a lane): it is moved to the support backlog as kept work, with the move
on the card and in ``item.intake_routed``.  ``kind_not_supported`` is a discovery card
whose kind no holding lane consumes: it is retired with its reason on the card and in
``item.intake_retired``; ``queue reassess`` reopens one an operator wants back.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping
import logging
import time

from .discovery_screen import ScreenVerdict, screen_candidate, validate_supersede
from .models import (
    CROSS_TRACK_TRANSITIONS,
    GateStatus,
    HOLDING_STAGES,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    Stage,
    Track,
    utc_now_iso,
)
from .recipe_index import scan_recipe_arms

if TYPE_CHECKING:  # db imports config, so importing db here would close a cycle
    from .db import FactoryDB

LOGGER = logging.getLogger(__name__)

INTAKE_ACTOR = "scheduler:intake"
PROMOTION_EVENT = "item.intake_promoted"
REFUSAL_EVENT = "item.intake_refused"
RETIREMENT_EVENT = "item.intake_retired"
ROUTING_EVENT = "item.intake_routed"
HISTORY_DEPTH = 5
DEFAULT_KINDS: tuple[str, ...] = (
    ItemKind.MODEL.value,
    ItemKind.RUNTIME.value,
    ItemKind.COMBO.value,
)
# Only a Discovery proposal of one of these kinds may be lifted; anything else
# arrived from another source or belongs to the support lane.
DISCOVERY_KINDS = frozenset(DEFAULT_KINDS)
TERMINAL_STATUSES = frozenset({ItemStatus.DONE, ItemStatus.RETIRED})

# A discovery card's legal cross-track exits (``CROSS_TRACK_TRANSITIONS``, enforced
# by ``db.transition_item``): production ``fit_assessment`` for a promotable card
# (the fit turn re-confirms the license/size/node shape), and the support backlog
# for a non-discovery source whose work is kept rather than dropped.
PROMOTION_TARGET: tuple[Track, Stage] = (Track.PRODUCTION, Stage.FIT_ASSESSMENT)
SUPPORT_TARGET: tuple[Track, Stage] = (Track.SUPPORT, Stage.BACKLOG)


@dataclass(frozen=True)
class IntakePolicy:
    """The ``intake_new`` stage's knob set; disabled until a human enables it."""

    enabled: bool = False
    # The tick pass runs at most once per this many seconds (0 = every tick).
    min_interval_s: float = 300.0
    # Promotions per scheduler tick, per UTC day, and live intake-promoted items allowed.
    per_tick: int = 1
    per_day: int = 8
    max_in_flight: int = 8
    # Which item kinds the policy may lift.  An empty tuple promotes nothing.
    kinds: tuple[str, ...] = DEFAULT_KINDS
    # A card must have sat in the holding stage at least this long (measured from
    # created_at, so later spec records never reset its age).
    min_age_s: float = 3600.0

    def selects(self, kind: ItemKind) -> bool:
        return kind.value in self.kinds

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> "IntakePolicy":
        """Validate one stored policy document; every key names its own refusal."""
        allowed = {
            "enabled",
            "min_interval_s",
            "per_tick",
            "per_day",
            "max_in_flight",
            "min_age_s",
            "kinds",
        }
        unknown = sorted(set(mapping) - allowed)
        if unknown:
            raise ValueError(f"unknown intake_new key(s): {', '.join(unknown)}")
        enabled = mapping.get("enabled", False)
        if not isinstance(enabled, bool):
            raise ValueError("intake_new.enabled must be true or false")
        kinds = mapping.get("kinds", list(DEFAULT_KINDS))
        if not isinstance(kinds, (list, tuple)) or not all(
            isinstance(kind, str) and kind.strip() for kind in kinds
        ):
            raise ValueError("intake_new.kinds must be a list of non-empty strings")
        lowered = tuple(dict.fromkeys(kind.strip().lower() for kind in kinds))
        bad = sorted(set(lowered) - DISCOVERY_KINDS)
        if bad:
            raise ValueError(
                "intake_new.kinds must be model, runtime or combo; refused: "
                + ", ".join(bad)
            )
        return cls(
            enabled=enabled,
            min_interval_s=_policy_number(mapping, "min_interval_s", 300.0),
            per_tick=_policy_int(mapping, "per_tick", 1, minimum=1),
            per_day=_policy_int(mapping, "per_day", 8, minimum=1),
            max_in_flight=_policy_int(mapping, "max_in_flight", 8, minimum=1),
            kinds=lowered,
            min_age_s=_policy_number(mapping, "min_age_s", 3600.0),
        )


def _policy_number(mapping: Mapping[str, Any], key: str, default: float) -> float:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"intake_new.{key} must be a number")
    if float(value) < 0.0:
        raise ValueError(f"intake_new.{key} must be 0 or more")
    return float(value)


def _policy_int(mapping: Mapping[str, Any], key: str, default: int, *, minimum: int) -> int:
    value = mapping.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"intake_new.{key} must be an integer")
    if value < minimum:
        raise ValueError(f"intake_new.{key} must be at least {minimum}")
    return int(value)


@dataclass
class IntakeReport:
    """One intake pass: what moved, why the rest did not, and the budget headroom."""

    enabled: bool = False
    promoted: list[str] = field(default_factory=list)
    # Screening refusals: the card was logged, then deleted from the queue.
    screened_out: list[str] = field(default_factory=list)
    # Non-discovery source: kept, moved to the support backlog.
    routed: list[str] = field(default_factory=list)
    # Discovery cards of a kind no holding lane consumes: closed with the reason.
    retired: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    promoted_today: int = 0
    in_flight: int = 0
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "promoted": list(self.promoted),
            "screened_out": list(self.screened_out),
            "routed": list(self.routed),
            "retired": list(self.retired),
            "refused": dict(self.counts),
            "promoted_today": self.promoted_today,
            "in_flight": self.in_flight,
            "error": self.error,
        }


def _epoch(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _day_start(ts: float) -> float:
    return (
        datetime.fromtimestamp(ts, timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )


def _spec(item: Item) -> dict[str, Any]:
    return dict(item.spec) if isinstance(item.spec, dict) else {}


def _intake_entry(item: Item) -> dict[str, Any]:
    intake = _spec(item).get("intake")
    return dict(intake) if isinstance(intake, dict) else {}


def _intake_promoted(item: Item) -> bool:
    return bool(_intake_entry(item).get("promoted_at"))


def subject_key(item: Item) -> str:
    """The dedupe subject: the model repo, else the recipe path (lowercased)."""
    for value in (item.model_repo, item.recipe_path):
        text = str(value or "").strip().lower()
        if text:
            return text
    return ""


def promoted_today(db: "FactoryDB", ts: float) -> int:
    start = _day_start(ts)
    try:
        events = db.list_recent_events(limit=1000, event_type=PROMOTION_EVENT)
    except Exception:  # noqa: BLE001 - an unreadable log must not stop intake
        return 0
    return sum(1 for event in events if _epoch(event.ts) >= start)


def _cap_reason(policy: IntakePolicy, report: IntakeReport) -> str:
    if report.promoted_today >= int(policy.per_day):
        return "daily_cap"
    if report.in_flight >= int(policy.max_in_flight):
        return "in_flight_cap"
    return "per_tick"


def _blocked_reason(
    item: Item,
    policy: IntakePolicy,
    *,
    ts: float,
    budget: Mapping[str, Any] | None,
    usable_nodes: int | None,
    repo_dir: Path | None,
    gated: set[str],
) -> str:
    """The first standing reason this card cannot be promoted now, else ``""``."""
    if item.source is not ItemSource.DISCOVERY:
        return "source_not_selected"
    if item.kind not in DISCOVERY_KINDS:
        return "kind_not_supported"
    if not policy.selects(item.kind):
        return "kind_not_selected"
    spec = _spec(item)
    if item.kind is ItemKind.MERGE_PR or isinstance(spec.get("merge_fix"), dict):
        return "merge_lane"  # never touched: the merge lane has its own queue
    if (item.track, item.stage, *PROMOTION_TARGET) not in CROSS_TRACK_TRANSITIONS:
        return "wrong_track"
    if ts - _epoch(item.created_at) < float(policy.min_age_s):
        return "too_young"
    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
    deploy = support.get("deploy_required") if isinstance(support, dict) else None
    if isinstance(deploy, dict) and deploy.get("requested_at") and not deploy.get("landed_at"):
        return "deploy_pending"
    if repo_dir is not None and item.recipe_path.strip():
        if not (Path(repo_dir) / item.recipe_path).is_file():
            return "recipe_missing"
    if usable_nodes is not None and int(item.node_cost) > int(usable_nodes):
        return "node_capacity"
    if budget:
        if str(budget.get("status") or "") == "stop":
            return "spend_stop"
        scope = (budget.get("scopes") or {}).get(f"track:{PROMOTION_TARGET[0].value}")
        if isinstance(scope, dict) and float(scope.get("spent_usd", 0.0)) >= float(
            scope.get("limit_usd", 0.0)
        ):
            return "spend_limit"
    if item.id in gated:
        return "unresolved_gate"
    return ""


def _candidate(item: Item) -> dict[str, Any]:
    """The card as the scout's screen reads a candidate."""
    spec = _spec(item)
    candidate: dict[str, Any] = {
        "title": item.title,
        "kind": item.kind.value,
        "model_repo": item.model_repo,
        "model_revision": item.model_revision,
        "runtime_name": item.runtime_name,
        "quantization": str(spec.get("quantization") or ""),
        "license": str(spec.get("license") or ""),
        "source_urls": list(spec.get("source_urls") or []),
        "existing_recipe": str(spec.get("existing_recipe") or ""),
        "why_not_duplicate": str(spec.get("why_not_duplicate") or ""),
        "rationale": str(spec.get("rationale") or ""),
    }
    for key in (
        "vector_repo",
        "vector_revision",
        "glp_vector",
        "capability",
        "plugin",
    ):
        if spec.get(key):
            candidate[key] = spec[key]
    return candidate


def _screen(
    item: Item,
    *,
    repo_dir: Path,
    arms: list[Any],
    items: list[Item],
    refused: set[str],
) -> ScreenVerdict:
    """Re-run the scout's screen over a queued card before promotion.

    A card whose recorded ``supersedes`` link re-validates may replace a shipped
    recipe; that is the same excuse the sweep accepts for ``already_published``
    and ``supersede_required``. A card the sweep's reviewer admitted for this
    exact refusal is accepted too, or the admit would die here.
    """
    spec = _spec(item)
    candidate = _candidate(item)
    quality = spec.get("quality") if isinstance(spec.get("quality"), dict) else None
    verdict = screen_candidate(
        candidate, arms=arms, items=items, quality=quality, refused=refused
    )
    link = spec.get("supersedes")
    if (
        not verdict.accepted
        and verdict.reason in {"already_published", "supersede_required"}
        and isinstance(link, dict)
    ):
        revalidated = validate_supersede(
            link, card=candidate, repo_dir=repo_dir, arms=arms, items=items
        )
        if revalidated.accepted:
            return ScreenVerdict(accepted=True)
    review = spec.get("screen_review")
    if (
        not verdict.accepted
        and isinstance(review, dict)
        and str(review.get("decision") or "") == "admit"
        and str(review.get("screen_reason") or "") == verdict.reason
    ):
        # The sweep's reviewer already adjudicated this exact refusal. A supersede
        # verdict is excused by the link above, which revalidates the arm.
        return ScreenVerdict(accepted=True)
    return verdict


def _refuse_screen(
    db: "FactoryDB", item: Item, verdict: ScreenVerdict, *, key: str
) -> None:
    """Terminal refusal: log the key so the scout never re-offers it, then delete."""
    db.record_discovery_refusal(
        key,
        kind=item.kind.value,
        title=item.title,
        model_repo=item.model_repo,
        reason=verdict.reason,
        detail=verdict.detail,
        item_id=item.id,
    )
    db.append_event(
        "discovery",
        item.id,
        "discovery.screened_out",
        actor=INTAKE_ACTOR,
        payload={
            "key": key,
            "reason": verdict.reason,
            "detail": verdict.detail,
            "title": item.title,
        },
    )
    db.delete_item(item.id, actor=INTAKE_ACTOR)


def _write_decision(
    db: "FactoryDB", item: Item, *, decision: str, reason: str, target_stage: Stage | None
) -> bool:
    """Record a decision on the item, but only when it changes.  False on a lost race."""
    intake = _intake_entry(item)
    if str(intake.get("decision") or "") == decision and str(intake.get("reason") or "") == reason:
        return False
    now = utc_now_iso()
    history = list(intake.get("history") or [])
    history.append({"at": now, "decision": decision, "reason": reason})
    entry = dict(intake)
    entry.update(
        {
            "decision": decision,
            "reason": reason,
            "at": now,
            "actor": INTAKE_ACTOR,
            "target_stage": target_stage.value if target_stage is not None else "",
            "history": history[-HISTORY_DEPTH:],
        }
    )
    spec = _spec(item)
    spec["intake"] = entry
    # shortcut: this write bumps updated_at, which health's wait_s reads; the intake
    # age itself is measured from created_at, so promotion order stays stable.
    try:
        db.update_item(item.id, expected_version=item.version, actor=INTAKE_ACTOR, spec=spec)
    except Exception:  # noqa: BLE001 - a concurrent edit already changed the item
        return False
    if decision == "refused":
        db.append_event(
            "item", item.id, REFUSAL_EVENT, actor=INTAKE_ACTOR, payload={"reason": reason}
        )
    return True


def _route_to_support(
    db: "FactoryDB", item: Item, *, detail: str, reason: str = "source_not_selected"
) -> bool:
    """Keep a card no lane can promote: move it to the support backlog as work."""
    intake = _intake_entry(item)
    now = utc_now_iso()
    history = list(intake.get("history") or [])
    history.append({"at": now, "decision": "routed", "reason": reason})
    intake.update(
        {
            "decision": "routed",
            "reason": reason,
            "detail": detail,
            "at": now,
            "actor": INTAKE_ACTOR,
            "target_stage": SUPPORT_TARGET[1].value,
            "history": history[-HISTORY_DEPTH:],
        }
    )
    spec = _spec(item)
    spec["intake"] = intake
    try:
        db.transition_item(
            item.id,
            to_track=SUPPORT_TARGET[0],
            to_stage=SUPPORT_TARGET[1],
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            updates={"spec": spec},
            actor=INTAKE_ACTOR,
            reason=detail[:200],
            allow_pending_gates=True,
        )
    except Exception:  # noqa: BLE001 - a gate or CAS race routes on a later pass
        return False
    db.append_event(
        "item",
        item.id,
        ROUTING_EVENT,
        actor=INTAKE_ACTOR,
        payload={
            "reason": reason,
            "detail": detail,
            "from_stage": item.stage.value,
            "to_track": SUPPORT_TARGET[0].value,
            "to_stage": SUPPORT_TARGET[1].value,
        },
    )
    return True


def _retire(
    db: "FactoryDB",
    item: Item,
    *,
    reason: str,
    detail: str,
    actor: str = INTAKE_ACTOR,
    strict: bool = False,
) -> bool:
    """Close a card no pass can promote, with the reason on the card and in an event."""
    intake = _intake_entry(item)
    now = utc_now_iso()
    history = list(intake.get("history") or [])
    history.append({"at": now, "decision": "retired", "reason": reason})
    intake.update(
        {
            "decision": "retired",
            "reason": reason,
            "detail": detail,
            "at": now,
            "actor": actor,
            "target_stage": "",
            "history": history[-HISTORY_DEPTH:],
        }
    )
    spec = _spec(item)
    spec["intake"] = intake
    try:
        db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=item.version,
            updates={"spec": spec},
            actor=actor,
            reason=detail[:200],
            allow_pending_gates=True,
        )
    except Exception:  # noqa: BLE001 - a gate or CAS race retires on a later pass
        if strict:
            raise
        return False
    db.append_event(
        "item",
        item.id,
        RETIREMENT_EVENT,
        actor=actor,
        payload={"reason": reason, "detail": detail, "stage": item.stage.value},
    )
    return True


def is_discovery_hold(item: Item) -> bool:
    """True for a discovery-sourced card waiting in a discovery holding stage."""
    return (
        item.track is Track.DISCOVERY
        and item.stage in HOLDING_STAGES
        and item.source is ItemSource.DISCOVERY
    )


def decline(
    db: "FactoryDB", item: Item, *, reason: str, actor: str = "operator"
) -> Item:
    """Operator decline: retire a discovery hold card and stop sweeps re-offering it.

    The refusal row is written before the retire so an identical candidate is
    hard-refused by ``screen_candidate`` even if a later write loses a race.
    """
    clean = str(reason or "").strip()
    if not clean:
        raise ValueError("a reason is required to decline a discovery card")
    if len(clean) > 500:
        raise ValueError("the decline reason must be at most 500 characters")
    if not is_discovery_hold(item):
        raise ValueError(
            f"item {item.id!r} is not a discovery-sourced holding card; cannot decline it"
        )
    # Local import: pipeline.discovery imports db -> config -> intake.
    from .pipeline.discovery import _candidate_identity

    key = _candidate_identity(item.model_repo, _spec(item).get("source_urls")) or item.id
    db.record_discovery_refusal(
        key,
        kind=item.kind.value,
        title=item.title,
        model_repo=item.model_repo,
        reason="operator_declined",
        detail=clean,
        item_id=item.id,
    )
    if not _retire(
        db,
        item,
        reason="operator_declined",
        detail=clean,
        actor=actor,
        strict=True,
    ):
        raise ValueError(f"item {item.id!r} could not be retired")
    db.append_event(
        "discovery",
        item.id,
        "discovery.operator_declined",
        actor=actor,
        payload={
            "key": key,
            "reason": "operator_declined",
            "detail": clean,
            "title": item.title,
            "model_repo": item.model_repo,
        },
    )
    return db.get_item(item.id) or item


def _promote(db: "FactoryDB", item: Item, target_track: Track, target_stage: Stage) -> bool:
    spec = _spec(item)
    intake = _intake_entry(item)
    now = utc_now_iso()
    history = list(intake.get("history") or [])
    history.append({"at": now, "decision": "promoted", "reason": target_stage.value})
    intake.update(
        {
            "decision": "promoted",
            "reason": "promoted",
            "at": now,
            "actor": INTAKE_ACTOR,
            "target_stage": target_stage.value,
            "promoted_from": item.stage.value,
            "promoted_at": now,
            "history": history[-HISTORY_DEPTH:],
        }
    )
    spec["intake"] = intake
    try:
        db.transition_item(
            item.id,
            to_track=target_track,
            to_stage=target_stage,
            to_status=ItemStatus.QUEUED,
            expected_stage=item.stage,
            expected_status=ItemStatus.QUEUED,
            expected_version=item.version,
            actor=INTAKE_ACTOR,
            reason=f"intake policy: {item.stage.value} -> {target_stage.value}",
            updates={"spec": spec, "next_retry_at": 0.0},
        )
    except Exception:  # noqa: BLE001 - a gate or CAS race is a refusal, not a crash
        return False
    db.append_event(
        "item",
        item.id,
        PROMOTION_EVENT,
        actor=INTAKE_ACTOR,
        payload={"target_stage": target_stage.value, "kind": item.kind.value},
    )
    return True


def run_intake(
    db: "FactoryDB",
    policy: IntakePolicy,
    *,
    stage: Stage = Stage.INTAKE_NEW,
    now: float | None = None,
    budget: Mapping[str, Any] | None = None,
    usable_nodes: int | None = None,
    repo_dir: Path | None = None,
) -> IntakeReport:
    """Promote aged ``stage`` candidates in ``(priority_tier, age)`` order, within budget.

    Only cards waiting at exactly ``stage`` are read; the re-pin queue has its own
    pass. Screening runs after every cheap check and only with headroom: it scans
    the tree once per pass, and a refusal is terminal (logged, then deleted). A card
    whose source can never promote here moves to the support backlog; a discovery
    card of a kind with no holding lane is retired, never refused forever.
    """
    if not policy.enabled:
        return IntakeReport(enabled=False)
    ts = time.time() if now is None else float(now)
    report = IntakeReport(enabled=True, promoted_today=promoted_today(db, ts))
    items = db.list_items()
    try:
        gated = {
            gate.item_id
            for status in (GateStatus.PENDING, GateStatus.DEFERRED)
            for gate in db.list_gates(status=status)
        }
    except Exception:  # noqa: BLE001 - conservative: treat every candidate as gated
        report.error = "gate read failed"
        gated = None
    if gated is None:
        report.in_flight = sum(
            1
            for item in items
            if _intake_promoted(item) and item.status not in TERMINAL_STATUSES
        )
    else:
        report.in_flight = sum(
            1
            for item in items
            if _intake_promoted(item)
            and item.status in {ItemStatus.QUEUED, ItemStatus.RUNNING}
            and item.stage not in HOLDING_STAGES
            and item.id not in gated
        )
    candidates = sorted(
        (
            item
            for item in items
            if item.stage is stage and item.status is ItemStatus.QUEUED
        ),
        key=lambda item: (int(item.priority_tier), str(item.created_at), item.id),
    )
    # Dedupe subjects already moving: a live card outside this holding stage owns its
    # subject, and within this pass the first (highest-ranked) candidate wins.
    claimed: dict[str, str] = {}
    for item in items:
        if item.status in TERMINAL_STATUSES:
            continue
        if item.stage is stage and item.status is ItemStatus.QUEUED:
            continue
        key = subject_key(item)
        if key:
            claimed.setdefault(key, item.id)
    headroom = min(
        max(0, int(policy.per_tick)),
        max(0, int(policy.per_day) - report.promoted_today),
        max(0, int(policy.max_in_flight) - report.in_flight),
    )
    if gated is None:
        gated = {item.id for item in candidates}
    arms: list[Any] | None = None
    refused: set[str] = set()
    if repo_dir is not None:
        # Local import: db imports config, which imports this module.
        from .pipeline.discovery import collect_refused_keys

        refused = collect_refused_keys(db)
    for item in candidates:
        reason = _blocked_reason(
            item,
            policy,
            ts=ts,
            budget=budget,
            usable_nodes=usable_nodes,
            repo_dir=repo_dir,
            gated=gated,
        )
        if reason == "source_not_selected":
            # A non-discovery source can never promote out of this holding stage;
            # its work is kept, so the card moves to the support backlog.
            detail = (
                f"a {item.source.value}-source {item.kind.value} card cannot promote out "
                f"of {item.stage.value}: only a discovery-sourced model, runtime or combo "
                f"card has a lane; kept as support/backlog work"
            )
            if _route_to_support(db, item, detail=detail):
                report.routed.append(item.id)
                LOGGER.info("intake: routed %s to support/backlog", item.id)
            continue
        if reason == "kind_not_supported":
            # A discovery card of a kind no holding lane consumes has no lane at all.
            detail = (
                f"a discovery-source {item.kind.value} card has no holding lane: only a "
                "model, runtime or combo card can promote out of intake_new; `queue "
                "reassess` reopens it"
            )
            if _retire(db, item, reason=reason, detail=detail):
                report.retired.append(item.id)
                LOGGER.info("intake: retired %s (%s)", item.id, detail)
            continue
        if not reason and headroom <= 0:
            reason = _cap_reason(policy, report)
        key = subject_key(item)
        if not reason and key and claimed.get(key, item.id) != item.id:
            reason = f"duplicate:{claimed[key]}"
        if reason:
            _write_decision(db, item, decision="refused", reason=reason, target_stage=None)
            report.refused[item.id] = reason
            bucket = reason.split(":", 1)[0]
            report.counts[bucket] = report.counts.get(bucket, 0) + 1
            continue
        if repo_dir is not None and headroom > 0:
            if arms is None:
                arms = scan_recipe_arms(repo_dir)
            verdict = _screen(
                item,
                repo_dir=repo_dir,
                arms=arms,
                # The holding queue is not yet pipeline work; a card is
                # screened against admitted items, never against its siblings.
                items=[
                    other
                    for other in items
                    if not (other.stage in HOLDING_STAGES and other.status is ItemStatus.QUEUED)
                ],
                refused=refused,
            )
            if not verdict.accepted:
                _refuse_screen(db, item, verdict, key=key or item.id)
                report.screened_out.append(item.id)
                report.counts["screened_out"] = report.counts.get("screened_out", 0) + 1
                LOGGER.info(
                    "intake: screened out %s (%s: %s)",
                    item.id,
                    verdict.reason,
                    verdict.detail,
                )
                continue
        target_track, target_stage = PROMOTION_TARGET
        if not _promote(db, item, target_track, target_stage):
            _write_decision(db, item, decision="refused", reason="race", target_stage=None)
            report.refused[item.id] = "race"
            report.counts["race"] = report.counts.get("race", 0) + 1
            continue
        report.promoted.append(item.id)
        report.promoted_today += 1
        report.in_flight += 1
        headroom -= 1
        if key:
            claimed[key] = item.id
        LOGGER.info(
            "intake: promoted %s (%s) discovery -> %s",
            item.id,
            item.kind.value,
            target_stage.value,
        )
    return report
