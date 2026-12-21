"""Gate classification and the technical-support delegation lifecycle.

A gate is either the operator's decision (``owner``) or a failure the factory
handles itself (``technical``).  Technical gates never enter the owner inbox:
they are delegated to a support-track item that retries, researches, repairs and
verifies, and only a real license/spend/external-access boundary escalates back
to the owner.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from . import failure_classes
from .models import (
    ConflictError,
    Gate,
    GateStatus,
    GateType,
    GateViolationError,
    Item,
    ItemKind,
    ItemStatus,
    ItemSource,
    Stage,
    Track,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)

OWNER_GATE_TYPES: frozenset[GateType] = frozenset(
    {GateType.SHIP_OR_RETIRE, GateType.LICENSE_UNLOCK}
)
_OWNER_KIND_ALIASES: dict[str, str] = {
    "access": "license",
    "credential": "license",
    "credentials": "license",
    "external_access": "license",
    "licence": "license",
    "license": "license",
    "licensing": "license",
    "budget": "spend",
    "item_budget": "spend",
    "money": "spend",
    "spend": "spend",
    "cutover": "cutover",
    "production": "cutover",
    "retire": "cutover",
    "ship": "cutover",
    "ship_or_retire": "cutover",
}
OWNER_BOUNDARIES: frozenset[str] = frozenset(_OWNER_KIND_ALIASES)
SUPPORT_CLASSES: frozenset[str] = frozenset({"owner", "technical"})
OWNER_DECISION_KINDS: frozenset[str] = frozenset({"license", "spend", "cutover"})


def owner_kind_of(raw: Any) -> str:
    """The canonical owner decision kind a boundary or decision name maps to."""
    return _OWNER_KIND_ALIASES.get(str(raw or "").strip().lower(), "")
MAX_TIER = 3

# A requirement's kind names the decision it implies; a cost never does.
# Downloads and builds are asset acquisition, verify/retry of a failed stage or
# boot is failure triage, and only an unpriced money commitment is an owner
# spend boundary. A set made only of the auto-approvable kinds must never
# widen to spend.
ASSET_REQUIREMENT_KINDS: tuple[str, ...] = ("build", "download", "upload")
FAILURE_REQUIREMENT_KINDS: tuple[str, ...] = ("retry", "verify", "rerun", "boot", "probe")
MONEY_REQUIREMENT_KINDS: tuple[str, ...] = ("spend", "money")


@dataclass(frozen=True)
class RequirementDecision:
    """What a requirement set decides, derived from its kinds."""

    gate_type: GateType
    decision_kind: str
    boundary: str = ""


def requirement_kinds(requirements: Iterable[Mapping[str, Any]]) -> list[str]:
    """Requirement kinds in their declared order, deduplicated."""
    kinds: list[str] = []
    for requirement in requirements:
        if not isinstance(requirement, Mapping):
            continue
        kind = str(requirement.get("kind") or "").strip().lower()
        if kind and kind not in kinds:
            kinds.append(kind)
    return kinds


def requirement_decision(
    requirements: Iterable[Mapping[str, Any]],
    *,
    requested_kind: str = "",
) -> RequirementDecision | None:
    """Derive the gate type, decision kind and boundary from requirement kinds.

    A concrete asset or failure kind outranks a bare ``kind: spend`` request: a
    support lead that lists a download, a build or a retry has already said what
    it needs, and the caller's cost estimate is not a decision. Only a set with
    no actionable kind, or a money requirement of its own, stays an owner spend.
    Constraints such as a host name do not widen the decision either; they stay
    in the requirement summary the card names.
    """
    kinds = requirement_kinds(requirements)
    requested = str(requested_kind or "").strip().lower()
    if any(owner_kind_of(kind) == "license" for kind in kinds):
        gate_type = (
            GateType.LICENSE_UNLOCK
            if any(kind in {"licence", "license", "licensing"} for kind in kinds)
            else GateType.FAILURE_TRIAGE
        )
        return RequirementDecision(gate_type, "license", "license")
    if "build" in kinds:
        return RequirementDecision(GateType.ASSET_ACQUISITION, "build")
    if "download" in kinds:
        return RequirementDecision(GateType.ASSET_ACQUISITION, "download")
    if "upload" in kinds:
        return RequirementDecision(GateType.ASSET_ACQUISITION, "upload")
    if any(kind in kinds for kind in FAILURE_REQUIREMENT_KINDS):
        return RequirementDecision(GateType.FAILURE_TRIAGE, "retry")
    if any(kind in kinds for kind in MONEY_REQUIREMENT_KINDS):
        return RequirementDecision(GateType.FAILURE_TRIAGE, "spend", "spend")
    requested_kind = owner_kind_of(requested)
    if requested_kind == "license":
        gate_type = (
            GateType.LICENSE_UNLOCK
            if requested in {"licence", "license", "licensing"}
            else GateType.FAILURE_TRIAGE
        )
        return RequirementDecision(gate_type, "license", "license")
    if requested_kind == "spend":
        return RequirementDecision(GateType.FAILURE_TRIAGE, "spend", "spend")
    if requested_kind == "cutover":
        return RequirementDecision(GateType.SHIP_OR_RETIRE, "cutover", "cutover")
    return None


# The one escalation kind an operator raises by hand: it is an owner decision
# even though it names no authority boundary of its own.
OPERATOR_REQUEST_KIND = "operator_request"


def escalation_is_owner(
    requirements: Iterable[Mapping[str, Any]], *, requested_kind: str = ""
) -> bool:
    """True only when a requested escalation names a real authority boundary.

    A download, build, retry or verify is a class the factory decides, so an
    escalation carrying one is a technical failure and belongs in the failure
    pipeline, never the owner inbox.  Licence, credentials, external access and
    an unpriced spend are boundaries; an operator's own request is theirs.
    """
    decision = requirement_decision(requirements, requested_kind=requested_kind)
    if decision is not None:
        return bool(decision.boundary) and decision.decision_kind in OWNER_DECISION_KINDS
    kind = str(requested_kind or "").strip().lower()
    return owner_kind_of(kind) in OWNER_DECISION_KINDS or kind == OPERATOR_REQUEST_KIND

_SUPPORT_STAGE_TIERS: dict[Stage, int] = {
    Stage.BACKLOG: 1,
    Stage.RESEARCHING: 2,
    Stage.AUTHORING: 2,
    Stage.VERIFYING: 2,
}


def _details(gate: Gate | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(gate, Mapping):
        raw = gate.get("details")
        return dict(raw) if isinstance(raw, Mapping) else dict(gate)
    return dict(gate.details or {})


def _gate_type(gate: Gate | Mapping[str, Any]) -> GateType | None:
    raw = gate.get("gate_type") if isinstance(gate, Mapping) else gate.gate_type
    try:
        return GateType(raw)
    except (TypeError, ValueError):
        return None


def _owner_details_kind(details: Mapping[str, Any]) -> str:
    for value in (details.get("boundary"), details.get("decision_kind")):
        kind = owner_kind_of(value)
        if kind:
            return kind
    if details.get("requires_owner_authority"):
        kind = owner_kind_of(details.get("boundary_kind"))
        if kind:
            return kind
    return ""


def owner_boundary(details: Mapping[str, Any]) -> bool:
    """True only when an explicit three-kind boundary and its question are present."""
    if not str(details.get("question") or "").strip():
        return False
    return _owner_details_kind(details) in OWNER_DECISION_KINDS


def owner_decision_kind(gate: Gate | Mapping[str, Any]) -> str:
    """The canonical owner decision kind of a gate, or ``""`` for a technical one."""
    details = _details(gate)
    kind = _owner_details_kind(details)
    if kind in OWNER_DECISION_KINDS and (
        owner_boundary(details)
        or str(details.get("support_class") or "").strip().lower() == "owner"
    ):
        return kind
    gate_type = _gate_type(gate)
    if gate_type is GateType.LICENSE_UNLOCK:
        return "license"
    if gate_type is GateType.SHIP_OR_RETIRE:
        return "cutover"
    return ""


def support_item_id(gate: Gate | Mapping[str, Any]) -> str:
    """The delegated support item a gate's handling record points at, if any."""
    details = _details(gate)
    handling = details.get("agent_handling")
    if isinstance(handling, Mapping):
        holder = str(handling.get("support_item_id") or "").strip()
        if holder:
            return holder
    return str(details.get("support_item_id") or "").strip()


def escalated_owner_question(gate: Gate | Mapping[str, Any]) -> bool:
    """True when a delegated support handed an owner-class question to the owner."""
    details = _details(gate)
    if not str(details.get("question") or "").strip():
        return False
    if classify_gate(gate) != "owner":
        return False
    history = details.get("tier_history")
    return isinstance(history, list) and any(
        isinstance(entry, Mapping) and str(entry.get("state") or "") == "escalated"
        for entry in history
    )


OWNER_QUESTION_MAX = 160
# Operational work (a daemon deploy) is never owner text; mirrors support.DEPLOY_HINTS.
_OPERATIONAL_QUESTION_HINTS: tuple[str, ...] = (
    "deploy",
    "daemon",
    "systemctl",
    "restart",
    "merge the support branch",
)


def mentions_operational(text: str) -> bool:
    lowered = " ".join(str(text or "").split()).lower()
    return any(hint in lowered for hint in _OPERATIONAL_QUESTION_HINTS)


def owner_question(
    *,
    kind: str = "",
    question: str = "",
    requirements: Sequence[Mapping[str, Any]] = (),
    cost_usd: Any = None,
    duration_h: Any = None,
) -> str:
    """One owner sentence (<=160 chars) naming the concrete spend; rationale lives in why.

    An agent-supplied question is kept only when it is short and carries no
    operational instruction; otherwise the sentence is built from the structured
    requirements so deploy/restart text never reaches the owner.
    """
    clean = " ".join(str(question or "").split())
    if clean and len(clean) <= OWNER_QUESTION_MAX and not mentions_operational(clean):
        return clean
    items = [req for req in requirements if isinstance(req, Mapping)]
    if items:
        parts = []
        for req in items[:2]:
            kind_word = str(req.get("kind") or "item").strip() or "item"
            summary = " ".join(str(req.get("summary") or "").split())
            parts.append(f"{kind_word} ({summary})" if summary else kind_word)
        base = "Approve " + " and ".join(parts) + "?"
    elif kind in {"lic" "ence", "license"}:
        base = "Accept the license terms for this work?"
    elif kind == "spend":
        base = "Approve the spend this work needs?"
    elif kind == "external_access":
        base = "Grant external access for this work?"
    else:
        base = f"Approve the {kind or 'owner'} decision for this work?"
    extras = []
    if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) and cost_usd:
        extras.append(f"${float(cost_usd):.2f}")
    if isinstance(duration_h, (int, float)) and not isinstance(duration_h, bool) and duration_h:
        extras.append(f"{float(duration_h):g} h")
    if extras:
        base = f"{base[:-1]} ({', '.join(extras)})?"
    if len(base) > OWNER_QUESTION_MAX:
        base = base[: OWNER_QUESTION_MAX - 1].rstrip(" ,;:.") + "…"
    return base


def classify_gate(gate: Gate | Mapping[str, Any]) -> str:
    """Return ``owner`` or ``technical``; owner only for the three allowed kinds."""
    details = _details(gate)
    if owner_boundary(details):
        return "owner"
    explicit = str(details.get("support_class") or "").strip().lower()
    if explicit == "technical":
        return "technical"
    if owner_decision_kind(gate) in OWNER_DECISION_KINDS:
        return "owner"
    if (
        str(details.get("origin") or "").strip().lower() == "operator"
        and str(details.get("decision_kind") or "").strip().lower()
        == OPERATOR_REQUEST_KIND
    ):
        # An explicit operator action is a record of the operator's own stop,
        # not a factory question; keep it on the operator's row.
        return "owner"
    return "technical"


def has_pending_owner_gate(db: Any, item_id: str) -> bool:
    """True when the item has a pending gate the owner must decide."""
    return any(
        classify_gate(gate) == "owner"
        for gate in db.list_gates(item_id=item_id, status=GateStatus.PENDING)
    )


def items_awaiting_without_owner_gate(db: Any) -> list[Item]:
    """Every item parked in ``awaiting_approval`` with no pending owner gate."""
    owner_pending: set[str] = {
        gate.item_id
        for gate in db.list_gates(status=GateStatus.PENDING)
        if gate.item_id and classify_gate(gate) == "owner"
    }
    return [
        item
        for item in db.list_items(status=ItemStatus.AWAITING_APPROVAL)
        if item.id not in owner_pending
    ]


LEGACY_UNKNOWN_CLASS_PARK_REASON = (
    "the failure did not match a known class; a person must name the cause"
)


def items_parked_by_legacy_unknown_class(db: Any) -> list[Item]:
    """Items the retired self-repair rule parked as an unknown failure class.

    That rule also parked known failures when its caller named the class instead
    of quoting the failure text.  The current failure pipeline either classifies
    the failure or routes it to the resolver, so these rows can return to their
    queue.  An explicit operator park carries no such ``support.park_reason``,
    and a row still held by a live gate stays put.
    """
    parked: list[Item] = []
    for item in db.list_items(status=ItemStatus.PARKED):
        spec = item.spec if isinstance(item.spec, dict) else {}
        support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
        if (
            str(support.get("park_reason") or "").strip()
            != LEGACY_UNKNOWN_CLASS_PARK_REASON
        ):
            continue
        if any(
            gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
            for gate in db.list_gates(item_id=item.id)
        ):
            continue
        parked.append(item)
    return parked


def support_items_awaiting_without_owner_gate(db: Any) -> list[Item]:
    """Support items parked in ``awaiting_approval`` with no pending owner gate."""
    return [
        item
        for item in items_awaiting_without_owner_gate(db)
        if item.track is Track.SUPPORT
    ]


def pending_gate_duplicates(db: Any) -> list[dict[str, Any]]:
    """Item+stage pairs carrying more than one pending gate.

    The newest gate is the live question; the older ones were superseded and
    may be voided. A gate without a recorded stage cannot be paired.
    """
    groups: dict[tuple[str, str], list[Gate]] = {}
    for gate in db.list_gates(status=GateStatus.PENDING):
        if not gate.item_id:
            continue
        stage = str(_details(gate).get("stage") or "").strip()
        if stage:
            groups.setdefault((gate.item_id, stage), []).append(gate)
    duplicates: list[dict[str, Any]] = []
    for (item_id, stage), gates in groups.items():
        if len(gates) < 2:
            continue
        gates.sort(key=lambda gate: (gate.requested_at, gate.id))
        duplicates.append(
            {"item_id": item_id, "stage": stage, "kept_gate": gates[-1], "superseded": gates[:-1]}
        )
    duplicates.sort(key=lambda row: (row["item_id"], row["stage"]))
    return duplicates


def delegated_owner_gate(db: Any, item_id: str) -> dict[str, str] | None:
    """The deferred owner gate a support item is carrying for this item, if any."""
    for gate in db.list_gates(item_id=item_id, status=GateStatus.DEFERRED):
        if classify_gate(gate) != "owner":
            continue
        details = _details(gate)
        handling = details.get("agent_handling")
        support_id = str(details.get("support_item_id") or "").strip()
        if isinstance(handling, Mapping):
            support_id = str(handling.get("support_item_id") or "").strip() or support_id
        return {"gate_id": gate.id, "support_item_id": support_id}
    return None


def gate_tier(gate: Gate | Mapping[str, Any]) -> int:
    details = _details(gate)
    handling = details.get("agent_handling")
    raw = handling.get("tier") if isinstance(handling, Mapping) else None
    try:
        tier = int(raw)
    except (TypeError, ValueError):
        tier = 1
    return max(1, min(MAX_TIER, tier))


def gate_state(gate: Gate | Mapping[str, Any]) -> str:
    details = _details(gate)
    handling = details.get("agent_handling")
    if isinstance(handling, Mapping):
        state = str(handling.get("state") or "").strip()
        if state:
            return state
    status = gate.get("status") if isinstance(gate, Mapping) else gate.status
    return GateStatus(status).value


def last_agent_update(details: Mapping[str, Any]) -> dict[str, Any] | str:
    updates = details.get("agent_updates")
    if isinstance(updates, list) and updates:
        return updates[-1]
    handling = details.get("agent_handling")
    if isinstance(handling, Mapping):
        return str(handling.get("updated_at") or "")
    return ""


def _technical_tier(
    db: Any,
    item_id: str,
    gate_type: GateType | str,
    details: Mapping[str, Any] | None = None,
) -> int:
    """Tier 1 for a fresh failure, tier 2 for a repeat offender; 3 needs an escalation."""
    del details  # history alone decides the starting tier
    gtype = GateType(gate_type)
    prior = 0
    for gate in db.list_gates(item_id=item_id, gate_type=gtype):
        details = gate.details if isinstance(gate.details, dict) else {}
        if details.get("voided"):
            # An interrupted escalation is void, not a prior real failure.
            continue
        if gate.status in (GateStatus.APPROVED, GateStatus.REJECTED) and classify_gate(
            gate
        ) == "technical":
            prior += 1
    return min(2, 1 + prior)


def default_transition(
    gate_type: GateType | str,
    decision: GateStatus | str,
    next_stage: Stage | str | None = None,
    next_status: ItemStatus | str | None = None,
) -> tuple[Stage | None, ItemStatus | None]:
    """Map a decision to the item transition the DB should apply after resolution."""
    if next_stage is not None or next_status is not None:
        ns = Stage(next_stage) if next_stage else None
        nst = ItemStatus(next_status) if next_status else None
        return ns, nst
    gtype = GateType(gate_type)
    target = GateStatus(decision)
    if target is GateStatus.DEFERRED:
        return None, ItemStatus.AWAITING_APPROVAL
    if target is GateStatus.REJECTED:
        # Retiring needs the store (it happens only on the last blocker); a
        # caller holding the db uses rejection_transition.
        return None, None
    if gtype is GateType.POST_FIT:
        return Stage.PRE_PRODUCTION, ItemStatus.QUEUED
    return None, ItemStatus.QUEUED


def other_blockers(db: Any, gate: Gate | Mapping[str, Any]) -> list[str]:
    """What else still holds the gate's item: other active gates, unresolved blockers."""
    item_id = gate.get("item_id") if isinstance(gate, Mapping) else gate.item_id
    if not item_id:
        return []
    gate_id = gate.get("id") if isinstance(gate, Mapping) else gate.id
    blockers: list[str] = []
    for status in (GateStatus.PENDING, GateStatus.DEFERRED):
        for other in db.list_gates(item_id=item_id, status=status):
            if other.id != gate_id:
                blockers.append(f"gate:{other.id}")
    blockers.extend(f"item:{item.id}" for item in db.get_unresolved_blockers(item_id))
    return blockers


def rejection_transition(
    db: Any, gate: Gate | Mapping[str, Any]
) -> tuple[Stage | None, ItemStatus | None]:
    """A rejected gate retires its item only when this gate is the last blocker."""
    item_id = gate.get("item_id") if isinstance(gate, Mapping) else gate.item_id
    item = db.get_item(item_id) if item_id else None
    if item is not None and item.stage in (Stage.DONE, Stage.RETIRED):
        # A finished card has no legal retirement move; the decision stands alone.
        return None, None
    if other_blockers(db, gate):
        return None, None
    return Stage.RETIRED, ItemStatus.RETIRED


def open_gate(
    db: Any,
    item_id: str,
    gate_type: GateType | str,
    summary: str,
    *,
    details: Mapping[str, Any] | None = None,
    actor: str = "system",
    pause_item: bool = True,
    initial_status: GateStatus | str = GateStatus.PENDING,
) -> Gate | None:
    """Open an owner gate (pending) or an explicitly deferred gate.

    ``None`` means the live autonomy policy resolved the gate at creation:
    the item advanced (or has a recorded decision waiting on another gate) and
    no gate row exists. A deferred or technical gate is always written.
    """
    gate_details = dict(details or {})
    if classify_gate({"gate_type": gate_type, "details": gate_details}) != "owner":
        raise GateViolationError(
            f"open_gate refused non-owner gate {gate_type!r}: owner decisions are "
            f"{sorted(OWNER_DECISION_KINDS)}",
            blocked={"gate_type": str(getattr(gate_type, "value", gate_type))},
        )
    return db.open_gate(
        item_id,
        gate_type,
        summary,
        details=gate_details,
        actor=actor,
        pause_item=pause_item,
        initial_status=initial_status,
    )


def _delegated_spec(item: Item, gate: Gate, tier: int) -> dict[str, Any]:
    return {
        "delegation": {
            "tier": tier,
            "source_gate_id": gate.id,
            "source_item_id": item.id,
            "source_stage": item.stage.value,
            "source_track": item.track.value,
            "gate_type": gate.gate_type.value,
            "origin": "technical_gate",
        }
    }


def create_delegated_item(
    db: Any,
    item: Item,
    gate: Gate,
    *,
    tier: int,
    actor: str,
    origin: str = "technical_gate",
    extra: Mapping[str, Any] | None = None,
) -> Item:
    """Create the support-track item that carries out a delegated gate."""
    spec = _delegated_spec(item, gate, tier)
    spec["delegation"]["origin"] = origin
    if extra:
        spec["delegation"].update(dict(extra))
    title = f"Technical support: {item.title}"
    return db.create_item(
        kind=item.kind,
        title=title,
        track=Track.SUPPORT,
        stage=Stage.BACKLOG,
        status=ItemStatus.QUEUED,
        source=ItemSource.MAINTENANCE,
        model_repo=item.model_repo,
        model_revision=item.model_revision,
        runtime_name=item.runtime_name,
        target_lane=item.target_lane,
        recipe_path=item.recipe_path,
        node_cost=item.node_cost,
        tp=item.tp,
        pp=item.pp,
        memory_risky=item.memory_risky,
        license_status=item.license_status,
        priority_tier=item.priority_tier,
        estimate_h=1.0,
        spec=spec,
        actor=actor,
    )


_REPIN_FAILURE_MARKERS = (
    "repin-pin-not-applied",
    "repin_pin_not_applied",
    "the card names no trigger",
)


def _repin_refusal(db: Any, item: Item, gate: Gate) -> str:
    """The refusal code when a re-pin card's failure gate cannot earn a turn.

    A re-pin boots only for a trigger the policy accepts: a security fix or a
    measured improvement.  When the card carries none and its own evidence earns
    none, no agent turn can create one, so the gate is refused here instead of
    delegating a card that can only retire.  Only the re-pin policy signature is
    checked; a boot, build or measurement failure is unaffected.
    """
    from . import repin, repin_ingest

    if item.kind is not ItemKind.REPIN or gate.gate_type is not GateType.FAILURE_TRIAGE:
        return ""
    if not any(marker in _gate_failure_text(gate) for marker in _REPIN_FAILURE_MARKERS):
        return ""
    code = repin.trigger_error(item.spec)
    if code not in (repin.NO_TRIGGER, repin.INVALID_TRIGGER):
        return ""
    if repin_ingest._infer_trigger(db, item) is not None:
        return ""
    return code


def _refuse_repin_card(db: Any, item: Item, gate: Gate, code: str, *, actor: str) -> None:
    """Retire the card exactly as the re-pin reconciler retires it."""
    from . import repin, repin_ingest

    trigger = repin.trigger_of(item.spec)
    outcome = repin.evaluate(
        db, item, {**repin.evidence(db, item), **({"trigger": trigger} if trigger else {})}
    )
    noted = f"{outcome.note()}; {trigger.get('kind') + ' trigger' if trigger else 'no trigger'}"
    repin_ingest.retire_repin_card(
        db,
        item,
        code=code,
        detail=repin.trigger_detail(code),
        note=noted,
        trigger=trigger,
        actor=actor,
    )


def open_technical_gate(
    db: Any,
    item: Item,
    gate_type: GateType | str,
    summary: str,
    *,
    details: Mapping[str, Any] | None = None,
    tier: int | None = None,
    actor: str = "system",
    pause_item: bool = True,
) -> Gate:
    """Open a technical gate deferred to a delegated support item (never owner-pending)."""
    gtype = GateType(gate_type)
    merged = dict(details or {})
    resolved_tier = tier if tier is not None else _technical_tier(db, item.id, gtype, merged)
    resolved_tier = max(1, min(2, int(resolved_tier)))
    now = utc_now_iso()
    merged["support_class"] = "technical"
    merged["agent_handling"] = {
        "state": "waiting",
        "tier": resolved_tier,
        "started_at": now,
        "waiting_reason": "technical gate waiting for a delegated support item",
    }
    support_source = item.track is Track.SUPPORT
    gate = db.open_gate(
        item.id,
        gtype,
        summary,
        details=merged,
        actor=actor,
        pause_item=pause_item,
        # A support item's own failure self-repairs on that item: there is
        # nothing to delegate to, so its gate never waits for the owner.
        initial_status=GateStatus.DEFERRED,
    )
    if gate is None:  # a technical gate is never auto-approved at creation
        raise RuntimeError("a technical gate is never bypassed by gate autonomy")
    if support_source:
        self_repair_item(
            db,
            item,
            _gate_failure_text(gate),
            actor=actor,
            instruction=str(merged.get("agent_reason") or merged.get("question") or ""),
        )
        return db.get_gate(gate.id) or gate
    refusal = _repin_refusal(db, item, gate)
    if refusal:
        _refuse_repin_card(db, item, gate, refusal, actor=actor)
        return db.get_gate(gate.id) or gate
    try:
        _delegate_self_repair(
            db,
            item,
            gate,
            text=failure_classes.instruction_for(_gate_failure_text(gate), summary),
            actor=actor,
            now=now,
            origin="technical_gate",
        )
    except Exception as exc:  # noqa: BLE001 - defer anyway; the next pass retries the create
        LOGGER.warning("could not create a delegated item for gate %s: %s", gate.id, exc)
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {
                "state": "waiting",
                "tier": resolved_tier,
                "waiting_reason": f"delegation create failed: {exc}"[:2000],
            },
            actor=actor,
        )
    return db.get_gate(gate.id) or gate


def settle_budget_overage(
    db: Any,
    item: Item,
    overage: Mapping[str, Any],
    *,
    store: Any = None,
    actor: str = "runtime",
) -> dict[str, Any]:
    """Settle one item-budget overage without an owner gate: extend, or end the card.

    Within the item ceiling (the card's own allowance plus one pass of its
    track's declared step budgets, all from the levels/budget document) the
    allowance is raised by exactly what the waiting turn needs and the grant is
    recorded as ``item.budget_extended``.  Past the ceiling the card retires with
    ``item.budget_exhausted``, the verdict the daily report reads.  Never an
    owner gate: the scheduler's spend fence, not an approval card, bounds the
    operator's money, so this path stops asking rather than spending more.
    """
    from . import estimates

    waiting_stage = str(overage.get("waiting_stage") or item.stage.value)
    measured_usd = float(overage.get("measured_usd") or 0.0)
    measured_h = float(overage.get("measured_h") or 0.0)
    allowed_usd = float(overage.get("allowed_usd") or 0.0)
    allowed_h = float(overage.get("allowed_h") or 0.0)
    extension_usd = float(overage.get("extension_usd") or 0.0)
    extension_h = float(overage.get("extension_h") or 0.0)
    ceiling = estimates.item_ceiling(item, store)
    ceiling_usd = float(ceiling["ceiling_usd"])
    ceiling_h = float(ceiling["ceiling_h"])
    # The grant covers the measured spend plus the queued turn, never more.
    need_usd = round(max(0.0, measured_usd + extension_usd - allowed_usd), 6)
    need_h = round(max(0.0, measured_h + extension_h - allowed_h), 3)
    ahead_usd = measured_usd + extension_usd > ceiling_usd + 1e-9
    ahead_h = measured_h + extension_h > ceiling_h + 1e-9
    payload = {
        "stage": waiting_stage,
        "measured_usd": round(measured_usd, 6),
        "allowed_usd": round(allowed_usd, 6),
        "ceiling_usd": ceiling_usd,
        "measured_h": round(measured_h, 3),
        "allowed_h": round(allowed_h, 3),
        "ceiling_h": ceiling_h,
        "extension_usd": 0.0 if ahead_usd or ahead_h else need_usd,
        "extension_h": 0.0 if ahead_usd or ahead_h else need_h,
    }
    if ahead_usd or ahead_h:
        reason = (
            f"budget exhausted: {measured_h:.2f} h of the {ceiling_h:.2f} h ceiling and "
            f"${measured_usd:.2f} of ${ceiling_usd:.2f}; the next {waiting_stage} turn "
            "does not fit"
        )
        retired = db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=item.version,
            actor=actor,
            reason=reason[:300],
            allow_pending_gates=True,
        )
        db.append_event(
            "item",
            item.id,
            "item.budget_exhausted",
            actor=actor,
            payload={**payload, "reason": reason[:500]},
        )
        return {"action": "retired", "item": retired, "reason": reason, **payload}
    extended = db.extend_item_budget(
        item.id,
        usd=need_usd,
        hours=need_h,
        measured_usd=measured_usd,
        measured_h=measured_h,
        ceiling_usd=ceiling_usd,
        ceiling_h=ceiling_h,
        stage=waiting_stage,
        actor=actor,
    )
    return {"action": "extended", "item": extended, **payload}


def reconcile_gate_lifecycle(
    db: Any,
    *,
    cfg: Any = None,
    store: Any = None,
    dry_run: bool = True,
    actor: str = "operator",
) -> dict[str, Any]:
    """One supported pass over the gate lifecycle: re-home, repair, settle.

    Order matters.  A technical escalation whose delegated holder is gone is
    re-homed to the failure pipeline first, so its item is held by a factory
    gate rather than the inbox.  Then every gate-less ``awaiting_approval`` row
    returns to its queue.  Last, any legacy item-budget overage card is settled
    to its verdict (extend inside the ceiling, retire past it) and voided, so no
    budget question survives in the inbox.  Idempotent: a second pass writes
    nothing.
    """
    from . import estimates

    technical = selfresolve_technical_gates(
        db, cfg=cfg, dry_run=dry_run, actor=actor
    )
    pending_gate_less = [
        {"item_id": item.id, "title": item.title, "stage": item.stage.value}
        for item in items_awaiting_without_owner_gate(db)
    ]
    repaired = (
        pending_gate_less
        if dry_run
        else db.repair_awaiting_without_owner_gate(actor=actor)
    )
    budget_rows: list[dict[str, Any]] = []
    for gate in db.list_gates(status=GateStatus.PENDING):
        details = _details(gate)
        if str(details.get("origin") or "") != "item_budget":
            continue
        item = db.get_item(gate.item_id)
        if item is None:
            continue
        overage = estimates.budget_overage(db, item, store=store)
        if overage is None:
            row = {"gate_id": gate.id, "item_id": item.id, "action": "voided"}
            if not dry_run:
                db.void_gate(
                    gate.id,
                    reason="budget overage no longer applies; settled without a gate",
                    actor=actor,
                )
            budget_rows.append(row)
            continue
        if dry_run:
            ceiling = estimates.item_ceiling(item, store)
            retired = (
                float(overage["measured_usd"]) + float(overage["extension_usd"])
                > float(ceiling["ceiling_usd"]) + 1e-9
                or float(overage["measured_h"]) + float(overage["extension_h"])
                > float(ceiling["ceiling_h"]) + 1e-9
            )
            budget_rows.append(
                {
                    "gate_id": gate.id,
                    "item_id": item.id,
                    "action": "retire" if retired else "extend",
                    "measured_usd": round(float(overage["measured_usd"]), 6),
                    "measured_h": round(float(overage["measured_h"]), 3),
                    "allowed_usd": round(float(overage["allowed_usd"]), 6),
                    "allowed_h": round(float(overage["allowed_h"]), 3),
                    **{
                        key: round(float(value), 6)
                        for key, value in ceiling.items()
                    },
                }
            )
            continue
        settled = settle_budget_overage(
            db, item, overage, store=store, actor=actor
        )
        if settled["action"] == "extended":
            # The extension already landed; the legacy card leaves the inbox as
            # void (an approval would grant its stale extension a second time).
            db.void_gate(
                gate.id,
                reason=(
                    f"budget overage settled automatically: extended by "
                    f"{settled['extension_h']} h / ${settled['extension_usd']} "
                    f"inside the {settled['ceiling_h']} h / ${settled['ceiling_usd']} ceiling"
                ),
                actor=actor,
            )
        budget_rows.append(
            {
                "gate_id": gate.id,
                "item_id": item.id,
                "action": settled["action"],
                "measured_usd": settled["measured_usd"],
                "measured_h": settled["measured_h"],
                "allowed_usd": settled["allowed_usd"],
                "allowed_h": settled["allowed_h"],
                "ceiling_usd": settled["ceiling_usd"],
                "ceiling_h": settled["ceiling_h"],
                "extension_usd": settled["extension_usd"],
                "extension_h": settled["extension_h"],
            }
        )
    return {
        "dry_run": bool(dry_run),
        "technical": technical,
        "repaired": repaired,
        "budget": budget_rows,
    }


def open_owner_escalation(
    db: Any,
    item_id: str,
    gate_type: GateType | str,
    summary: str,
    *,
    details: Mapping[str, Any] | None = None,
    agent_reason: str = "",
    question: str = "",
    options: Iterable[Any] | None = None,
    tier_history: Iterable[Any] | None = None,
    actor: str = "system",
) -> Gate:
    """Open an owner escalation (tier 3, pending); a technical failure never lands here."""
    merged = dict(details or {})
    now = utc_now_iso()
    if agent_reason:
        merged["agent_reason"] = agent_reason[:2000]
    if question:
        merged["question"] = question[:4000]
    if options is not None:
        merged["agent_options"] = [str(opt)[:500] for opt in list(options)[:10]]
    merged["tier_history"] = list(tier_history or [])
    if classify_gate(
        {"gate_type": GateType(gate_type).value, "details": merged}
    ) != "owner":
        raise ValueError(
            "owner escalation needs an owner boundary, decision kind and question"
        )
    merged["support_class"] = "owner"
    merged["agent_handling"] = {
        "state": "escalated",
        "tier": MAX_TIER,
        "started_at": now,
        "waiting_reason": agent_reason[:2000],
    }
    history = list(tier_history or [])
    tried = (
        f"{len(history)} earlier attempt(s) were tried."
        if history
        else str(merged.get("agent_reason") or "")
    )
    merged["story"] = failure_classes.owner_story(
        what=summary,
        tried=tried,
        decide=str(merged.get("question") or ""),
    )
    gate = db.open_gate(
        item_id,
        gate_type,
        summary,
        details=merged,
        actor=actor,
        pause_item=True,
        force_pending=True,
        owner_only=True,
    )
    if gate is None:  # an owner escalation is never auto-approved
        raise RuntimeError("an owner escalation is never bypassed by gate autonomy")
    return gate


def _gate_failure_text(gate: Gate | Mapping[str, Any]) -> str:
    """Every failure-bearing field of a gate, in one string for classification."""
    details = _details(gate)
    summary = gate.summary if isinstance(gate, Gate) else gate.get("summary")
    return " ".join(
        str(part)
        for part in (
            summary,
            details.get("evidence"),
            details.get("agent_reason"),
            details.get("exec_detail"),
            details.get("error"),
            details.get("question"),
        )
        if part
    )


def route_technical_escalation(
    db: Any,
    gate: Gate,
    item: Item,
    *,
    signature: str,
    evidence: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
    cfg: Any = None,
    actor: str = "system",
) -> Gate:
    """Hand a technical escalation to the failure pipeline; it never enters the inbox.

    A delegated turn that cannot finish for a technical reason (a missing asset,
    a dead transport, an unclassified error) names a failure, not a decision.
    The gate stays deferred and its handling points at the resolver case that now
    owns the diagnosis, so no approval card is written for it.  The escalation's
    own evidence is merged onto the gate first so the failure record survives.
    """
    from . import resolver

    if details:
        db.merge_gate_details(gate.id, dict(details), actor=actor)
        gate = db.get_gate(gate.id) or gate
    created = resolver.escalate_failure(
        db,
        item,
        gate,
        signature=str(signature)[:2000],
        evidence=dict(evidence or {}),
        cfg=cfg,
        actor=actor,
    )
    if created is None:
        # No case could be opened (a suppressed family): keep the gate deferred
        # and say why, so the sweep or the operator sees a factory-handled row.
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {
                "state": "waiting",
                "waiting_reason": (
                    "technical escalation had no resolver case to hand to"
                )[:2000],
            },
            actor=actor,
        )
        db.append_event(
            "gate",
            gate.id,
            "gate.technical_escalation",
            actor=actor,
            payload={
                "item_id": item.id,
                "signature": str(signature)[:2000],
                "case_item_id": "",
            },
        )
        return db.get_gate(gate.id) or gate
    db.append_event(
        "gate",
        gate.id,
        "gate.technical_escalation",
        actor=actor,
        payload={
            "item_id": item.id,
            "signature": str(signature)[:2000],
            "case_item_id": created.id,
        },
    )
    return db.get_gate(gate.id) or gate


def _live_technical_gates(db: Any, item_id: str) -> list[Gate]:
    return [
        gate
        for gate in db.list_gates(item_id=item_id)
        if gate.status in {GateStatus.PENDING, GateStatus.DEFERRED}
        and classify_gate(gate) == "technical"
    ]


def _self_repair_text(cls: failure_classes.FailureClass | None, instruction: str) -> str:
    """The turn's instruction: the explicit context, then the class's own repair."""
    text = " ".join(str(instruction or "").split())
    if cls is None:
        return text[:4000]
    if not text or text == cls.instruction:
        return cls.instruction
    return f"{text}\n\n{cls.instruction}"[:4000]


def _self_repair_spec(
    item: Item,
    *,
    cls: failure_classes.FailureClass | None,
    text: str,
    now: str,
) -> dict[str, Any]:
    """The item spec after one self-repair: instruction history, count, state edits."""
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    support = (
        dict(spec.get("support")) if isinstance(spec.get("support"), dict) else {}
    )
    if text:
        history = list(support.get("operator_instructions") or [])[-4:]
        history.append({"instruction": text[:4000], "at": now})
        support["operator_instruction"] = text[:4000]
        support["operator_instructions"] = history
    support["self_repairs"] = int(support.get("self_repairs") or 0) + 1
    if cls is not None:
        support["failure_class"] = cls.name
    spec["support"] = support
    if cls is not None and cls.reset_workspace:
        spec.pop("workspace_path", None)
    if cls is not None and cls.clear_merge_fix_head:
        merge_fix = spec.get("merge_fix")
        if isinstance(merge_fix, Mapping):
            spec["merge_fix"] = {
                key: value for key, value in merge_fix.items() if key != "head_sha"
            }
    return spec


def _resolve_live_technical_gates(
    db: Any, item_id: str, *, note: str, actor: str
) -> None:
    """Close the item's own technical gates: self-repair approved."""
    for gate in _live_technical_gates(db, item_id):
        try:
            db.resolve_gate(
                gate.id,
                GateStatus.APPROVED,
                actor=actor,
                note=f"self-repair: {note}"[:300],
                details={"outcome": "self_repair"},
            )
        except (ConflictError, ValueError):
            continue


def _delegate_self_repair(
    db: Any,
    item: Item,
    gate: Gate,
    *,
    text: str,
    actor: str,
    now: str,
    origin: str = "self_repair",
) -> Item:
    """One delegated support child carries a production item's class instruction."""
    handling = _details(gate).get("agent_handling")
    if (
        isinstance(handling, Mapping)
        and str(handling.get("support_item_id") or "")
        and not _needs_retry(gate)
    ):
        # The gate already has a live delegated holder (a support turn or a
        # resolver case).  Re-queueing it would preempt its open stage_run and
        # collide with its deterministic run id on the next dispatch.
        existing = support_item_for_gate(db, gate)
        if existing is not None:
            return existing
    child = support_item_for_gate(db, gate)
    if child is None:
        child = create_delegated_item(
            db, item, gate, tier=2, actor=actor, origin=origin
        )
    spec = dict(child.spec) if isinstance(child.spec, dict) else {}
    delegation = dict(spec.get("delegation") or {})
    current = str(delegation.get("instruction") or "").strip()
    if text and not current.endswith(text):
        delegation["instruction"] = f"{current}\n\n{text}".strip()[:8000]
    delegation["tier"] = 2
    delegation["self_repair"] = True
    delegation["updated_at"] = now
    spec["delegation"] = delegation
    updates: dict[str, Any] = {
        "spec": spec,
        "retry_count": 0,
        "last_error_sig": "",
        "next_retry_at": 0.0,
    }
    refreshed = db.get_item(child.id) or child
    if refreshed.status is ItemStatus.QUEUED:
        refreshed = db.update_item(
            refreshed.id, expected_version=refreshed.version, **updates
        )
    else:
        try:
            refreshed = db.transition_item(
                refreshed.id,
                to_status=ItemStatus.QUEUED,
                expected_version=refreshed.version,
                updates=updates,
                actor=actor,
                reason="self-repair: delegated support requeued"[:300],
                allow_pending_gates=True,
            )
        except (ConflictError, InvalidTransitionError):
            refreshed = db.update_item(
                refreshed.id, expected_version=refreshed.version, **updates
            )
    handling = {
        "state": "waiting",
        "tier": 2,
        "support_item_id": refreshed.id,
        "started_at": now,
        "waiting_reason": "",
    }
    gate_details = {"support_class": "technical", "agent_handling": handling}
    if gate.status is GateStatus.PENDING:
        try:
            db.defer_gate(
                gate.id,
                actor=actor,
                details=gate_details,
                event_payload={
                    "from_status": "pending",
                    "to_status": "deferred",
                    "class": "technical",
                    "tier": 2,
                    "support_item_id": refreshed.id,
                    "reason": "self-repair: technical gate delegated to support",
                },
            )
        except ConflictError:
            db.annotate_gate(gate.id, "agent_handling", handling, actor=actor)
    else:
        db.annotate_gate(gate.id, "agent_handling", handling, actor=actor)
    return refreshed


def retire_budget_exhausted(
    db: Any,
    item: Item,
    *,
    code_class: str,
    reason: str,
    actor: str,
    evidence: Mapping[str, Any] | None = None,
) -> Item:
    """Retire a repair card that exhausted its declared budget, with a verdict."""
    code = f"technical_budget_exhausted:{code_class}"
    verdict = code
    now = utc_now_iso()
    item = db.get_item(item.id) or item
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    support = dict(spec.get("support")) if isinstance(spec.get("support"), dict) else {}
    support["failure_class"] = support.get("failure_class") or code_class
    support["verdict"] = verdict
    support["budget_exhausted"] = {
        "code": code,
        "verdict": verdict,
        "reason": str(reason)[:1000],
        "at": now,
        **dict(evidence or {}),
    }
    support.pop("park_reason", None)
    spec["support"] = support
    for gate in _live_technical_gates(db, item.id):
        try:
            db.resolve_gate(
                gate.id,
                GateStatus.REJECTED,
                actor=actor,
                note=str(reason)[:300],
                details={
                    "outcome": code,
                    "verdict": verdict,
                    "reason": str(reason)[:500],
                    **dict(evidence or {}),
                },
            )
        except (ConflictError, ValueError):
            continue
    refreshed = db.get_item(item.id) or item
    updates = {
        "spec": spec,
        "retry_count": 0,
        "last_error_sig": "",
        "next_retry_at": 0.0,
    }
    if refreshed.stage not in {Stage.RETIRED, Stage.DONE} and refreshed.status not in {
        ItemStatus.RETIRED,
        ItemStatus.DONE,
    }:
        try:
            refreshed = db.transition_item(
                refreshed.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                expected_version=refreshed.version,
                updates=updates,
                actor=actor,
                reason=f"{code}: {reason}"[:300],
                allow_pending_gates=True,
            )
        except (ConflictError, InvalidTransitionError):
            refreshed = db.update_item(
                refreshed.id, expected_version=refreshed.version, **updates
            )
    else:
        refreshed = db.update_item(
            refreshed.id, expected_version=refreshed.version, **updates
        )
    db.append_event(
        "item",
        refreshed.id,
        "item.budget_exhausted",
        actor=actor,
        payload={
            "code": code,
            "verdict": verdict,
            "class": code_class,
            "reason": str(reason)[:500],
            **dict(evidence or {}),
        },
    )
    return db.get_item(refreshed.id) or refreshed


def _route_failure_to_resolver(
    db: Any, item: Item, failure: Any, *, actor: str
) -> Item:
    """Hand a technical failure with no self-repair class to the resolver."""
    from . import resolver

    now = utc_now_iso()
    gates_live = _live_technical_gates(db, item.id)
    if not gates_live:
        gate = db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            str(failure)[:300] or "technical failure",
            details={
                "support_class": "technical",
                "question": "what next?",
                "agent_handling": {
                    "state": "waiting",
                    "tier": 2,
                    "started_at": now,
                    "waiting_reason": "",
                },
            },
            actor=actor,
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )
        if gate is not None:
            gates_live = [gate]
    text = str(failure)[:2000]
    for gate in gates_live:
        try:
            resolver.escalate_failure(
                db,
                item,
                gate,
                signature=text,
                evidence={"summary": text, "gate_id": gate.id},
                actor=actor,
            )
        except Exception as exc:  # noqa: BLE001 - keep the gate live for sweep retry
            LOGGER.warning("could not route %s to resolver: %s", gate.id, exc)
    return db.get_item(item.id) or item


def self_repair_item(
    db: Any,
    item: Item,
    failure: Any,
    *,
    actor: str,
    instruction: str = "",
) -> tuple[Item, bool]:
    """Retry, repair stored state, delegate, or route one technical failure.

    A support item's own failure self-repairs on that item and closes its gate;
    a production item's failure keeps one delegated support child and a deferred
    gate, and the production item itself is never requeued. A card that spent its
    declared budget retires with a recorded verdict; an unknown class goes to the
    resolver instead of opening an owner card or parking the item. Returns the
    refreshed item and whether anything changed; a gate already waiting on a
    live delegated support child is a no-op with ``False``.
    """
    from . import estimates

    cls = failure_classes.by_name(str(failure or "").strip()) or failure_classes.classify(
        failure, instruction
    )
    now = utc_now_iso()
    text = _self_repair_text(cls, instruction)
    item = db.get_item(item.id) or item
    overrun = estimates.item_budget_overrun(db, item)
    if overrun is not None:
        code_class = cls.name if cls is not None else "unknown"
        reason = (
            f"the card's declared time or money allowance is spent: "
            f"${overrun['measured_usd']:.2f} of ${overrun['allowed_usd']:.2f} and "
            f"{overrun['measured_h']:.2f} h of {overrun['allowed_h']:.2f} h"
        )
        return (
            retire_budget_exhausted(
                db,
                item,
                code_class=code_class,
                reason=reason,
                actor=actor,
                evidence=overrun,
            ),
            True,
        )
    enabled = bool(getattr(db, "technical_self_resolve", True))
    if cls is None or not enabled:
        return _route_failure_to_resolver(db, item, failure, actor=actor), True
    spec = _self_repair_spec(item, cls=cls, text=text, now=now)

    refreshed = db.get_item(item.id) or item
    if refreshed.track is Track.SUPPORT:
        updates = {
            "spec": spec,
            "retry_count": 0,
            "last_error_sig": "",
            "next_retry_at": (
                time.time() + cls.backoff_s
                if cls is not None and cls.backoff_s
                else 0.0
            ),
        }
        if refreshed.status is ItemStatus.QUEUED:
            refreshed = db.update_item(
                refreshed.id, expected_version=refreshed.version, **updates
            )
        else:
            try:
                refreshed = db.transition_item(
                    refreshed.id,
                    to_status=ItemStatus.QUEUED,
                    expected_version=refreshed.version,
                    updates=updates,
                    actor=actor,
                    reason=f"self-repair: {cls.name}"[:300],
                    allow_pending_gates=True,
                )
            except (ConflictError, InvalidTransitionError):
                refreshed = db.update_item(
                    refreshed.id, expected_version=refreshed.version, **updates
                )
        _resolve_live_technical_gates(
            db,
            refreshed.id,
            note=text or (cls.name if cls is not None else "technical failure"),
            actor=actor,
        )
        return db.get_item(refreshed.id) or refreshed, True

    live = _live_technical_gates(db, refreshed.id)

    def _has_live_delegate(gate: Any) -> bool:
        handling = _details(gate).get("agent_handling")
        return (
            isinstance(handling, Mapping)
            and str(handling.get("support_item_id") or "")
            and not _needs_retry(gate)
        )

    if live and all(_has_live_delegate(gate) for gate in live):
        # Every technical gate already waits on its support child: a repeated
        # watch pass must not rewrite the item spec or bump its version.
        return refreshed, False
    refreshed = db.update_item(
        refreshed.id, expected_version=refreshed.version, spec=spec
    )
    for gate in live:
        if _has_live_delegate(gate):
            continue
        _delegate_self_repair(db, refreshed, gate, text=text, actor=actor, now=now)
    return db.get_item(refreshed.id) or refreshed, True


def selfresolve_gate(
    db: Any, gate: Gate, *, actor: str = "system", cfg: Any = None
) -> str:
    """Resolve one technical gate: self-repair, delegate, or hand to the resolver."""
    if classify_gate(gate) != "technical":
        return "leave"
    if gate.status not in {GateStatus.PENDING, GateStatus.DEFERRED}:
        return "leave"
    item = db.get_item(gate.item_id)
    if item is None:
        return "leave"
    if item.stage in {Stage.DONE, Stage.RETIRED} or item.status in {
        ItemStatus.DONE,
        ItemStatus.RETIRED,
    }:
        return "leave"
    failure = _gate_failure_text(gate)
    details = _details(gate)
    instruction = str(details.get("agent_reason") or details.get("question") or "")
    cls = failure_classes.classify(failure, instruction)
    enabled = bool(getattr(db, "technical_self_resolve", True))
    if cls is None or not enabled:
        from . import resolver

        attempts = details.get("attempts")
        evidence = {
            "summary": failure[:2000],
            "signature": failure[:2000],
            "gate_id": gate.id,
            "stage": str(details.get("stage") or ""),
            "tier": _technical_tier(db, item.id, gate.gate_type, details),
            "attempts": len(attempts) if isinstance(attempts, list) else 0,
        }
        created = resolver.escalate_failure(
            db, item, gate, signature=failure, evidence=evidence, cfg=cfg, actor=actor
        )
        return "escalate" if created is not None else "leave"
    self_repair_item(db, item, failure, actor=actor, instruction=instruction)
    return "self_repair" if item.track is Track.SUPPORT else "delegate"


def _delegated_item_for_gate(db: Any, gate: Gate) -> Item | None:
    return db.find_delegated_support_item(gate.id)


def _needs_retry(gate: Gate) -> bool:
    details = _details(gate)
    handling = details.get("agent_handling")
    if not isinstance(handling, Mapping):
        return False
    if gate.status is GateStatus.PENDING and str(gate.resolved_at or "").strip():
        # A pending gate carrying a resolution stamp was never answered: the
        # reopen used to leave the stamp behind.  Re-run the sweep on it.
        return True
    if handling.get("support_item_id"):
        return False
    if str(handling.get("state") or "") == "escalated":
        # An escalation whose delegated holder is gone waits on nobody: it is a
        # technical failure with no live turn, so the sweep re-homes it.
        return True
    return str(handling.get("waiting_reason") or "").startswith("delegation create failed")


def support_item_for_gate(db: Any, gate: Gate) -> Item | None:
    """The support-track item carrying this gate's work, if it still exists."""
    handling = _details(gate).get("agent_handling")
    if isinstance(handling, Mapping):
        support_id = str(handling.get("support_item_id") or "")
        if support_id:
            item = db.get_item(support_id)
            if item is not None:
                return item
    return _delegated_item_for_gate(db, gate)


def _require_technical(db: Any, gate_id: str) -> Gate:
    gate = db.get_gate(gate_id)
    if gate is None:
        raise ConflictError(f"gate not found: {gate_id!r}")
    if classify_gate(gate) != "technical":
        raise ValueError("only technical support cards accept these actions")
    return gate


def retry_support(
    db: Any, gate_id: str, *, actor: str = "operator", reason: str = ""
) -> tuple[Gate, Item]:
    """Re-queue the delegated support turn (creating it again if delegation was lost)."""
    gate = _require_technical(db, gate_id)
    if gate.status is not GateStatus.DEFERRED:
        raise ConflictError("only a gate the factory is handling can be retried")
    item = support_item_for_gate(db, gate)
    if item is None:
        source = db.get_item(gate.item_id)
        if source is None:
            raise ConflictError(f"gate item not found: {gate.item_id!r}")
        item = create_delegated_item(
            db, source, gate, tier=gate_tier(gate), actor=actor, origin="operator_retry"
        )
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {"support_item_id": item.id, "waiting_reason": ""},
            actor=actor,
        )
        db.append_event(
            "gate",
            gate.id,
            "gate.support_retry_requested",
            actor=actor,
            payload={"support_item_id": item.id, "reason": reason[:500], "recreated": True},
        )
        return db.get_gate(gate.id) or gate, db.get_item(item.id) or item

    refreshed = db.get_item(item.id) or item
    if refreshed.status in {ItemStatus.DONE, ItemStatus.RETIRED}:
        raise ConflictError("the support task is already finished; it cannot be retried")
    updates: dict[str, Any] = {}
    if float(refreshed.next_retry_at or 0):
        updates["next_retry_at"] = 0.0
    if refreshed.status in {
        ItemStatus.BLOCKED,
        ItemStatus.PARKED,
        ItemStatus.AWAITING_APPROVAL,
        ItemStatus.TROUBLESHOOTING,
    }:
        db.transition_item(
            refreshed.id,
            to_status=ItemStatus.QUEUED,
            updates=updates,
            actor=actor,
            reason=(f"operator retry: {reason}" if reason else "operator retry")[:300],
        )
    elif updates:
        db.update_item(refreshed.id, actor=actor, **updates)
    db.annotate_gate(
        gate.id,
        "agent_handling",
        {
            "state": "waiting",
            "waiting_reason": "",
            "last_operator_action": "retry",
        },
        actor=actor,
    )
    db.append_event(
        "gate",
        gate.id,
        "gate.support_retry_requested",
        actor=actor,
        payload={"support_item_id": refreshed.id, "reason": reason[:500]},
    )
    return db.get_gate(gate.id) or gate, db.get_item(refreshed.id) or refreshed


def clarify_support(
    db: Any, gate_id: str, text: str, *, actor: str = "operator"
) -> tuple[Gate, Item]:
    """Append operator clarification to the instruction the agent reads next turn."""
    clean = str(text or "").strip()
    if not clean:
        raise ValueError("clarification text must be non-empty")
    if len(clean) > 4000:
        raise ValueError("clarification text must be at most 4000 characters")
    gate = db.get_gate(gate_id)
    if gate is None:
        raise ConflictError(f"gate not found: {gate_id!r}")
    if gate.status is not GateStatus.DEFERRED:
        raise ConflictError("only a gate the factory is handling accepts clarification")
    item = support_item_for_gate(db, gate)
    if item is None:
        raise ConflictError("the support task is missing; retry first")
    spec = dict(item.spec)
    delegation = dict(spec.get("delegation") or {})
    note = f"Operator clarification: {clean}"
    instruction = str(delegation.get("instruction") or "").strip()
    if instruction.endswith(note):
        return gate, item
    delegation["instruction"] = f"{instruction}\n\n{note}".strip()[:8000]
    delegation["updated_at"] = utc_now_iso()
    spec["delegation"] = delegation
    updated = db.update_item(item.id, actor=actor, spec=spec)
    db.append_event(
        "gate",
        gate.id,
        "gate.support_clarified",
        actor=actor,
        payload={"support_item_id": updated.id, "text": clean[:2000]},
    )
    return gate, updated


def cancel_support(
    db: Any, gate_id: str, reason: str, *, actor: str = "operator"
) -> Gate:
    """Close the support work, marking the source item needs-attention (never silent)."""
    clean = str(reason or "").strip()
    if not clean:
        raise ValueError("a one-line reason is required to cancel support")
    if len(clean) > 500:
        raise ValueError("the cancel reason must be at most 500 characters")
    gate = _require_technical(db, gate_id)
    if gate.status is GateStatus.REJECTED and gate.details.get("cancelled"):
        return gate
    if gate.status not in {GateStatus.PENDING, GateStatus.DEFERRED}:
        raise ConflictError(f"gate {gate_id!r} is already resolved ({gate.status.value})")
    item = support_item_for_gate(db, gate)
    handling = _details(gate).get("agent_handling")
    handling = dict(handling) if isinstance(handling, Mapping) else {}
    handling.update({"state": "cancelled", "waiting_reason": ""})
    resolved = db.resolve_gate(
        gate.id,
        GateStatus.REJECTED,
        actor=actor,
        note=clean[:300],
        next_item_status=ItemStatus.BLOCKED,
        details={
            "cancelled": True,
            "cancel_reason": clean[:500],
            "agent_handling": handling,
        },
    )
    if item is not None and item.status not in {ItemStatus.DONE, ItemStatus.RETIRED}:
        db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor=actor,
            reason="technical support cancelled by the operator"[:300],
        )
    db.append_event(
        "gate",
        gate.id,
        "gate.support_cancelled",
        actor=actor,
        payload={"reason": clean[:500], "support_item_id": item.id if item else ""},
    )
    return resolved


def escalate_support(
    db: Any, gate_id: str, *, reason: str = "", question: str = "", actor: str = "operator"
) -> Gate:
    """Escalate a delegated gate to a tier-3 owner decision carrying plain context."""
    gate = _require_technical(db, gate_id)
    if gate.status is GateStatus.PENDING and gate_state(gate) == "escalated":
        return gate
    if gate.status is not GateStatus.DEFERRED:
        raise ConflictError("only a gate the factory is handling can be escalated")
    handling = _details(gate).get("agent_handling")
    if not isinstance(handling, Mapping) or str(handling.get("state") or "") not in {
        "waiting",
        "active",
    }:
        raise ConflictError("gate is not actively delegated; nothing to escalate")
    item = support_item_for_gate(db, gate)
    source = db.get_item(gate.item_id)
    title = source.title if source is not None else "this task"
    stage_word = item.stage.value.replace("_", " ") if item is not None else "support"
    attempts = item.retry_count if item is not None else 0
    waiting = str(handling.get("waiting_reason") or "").strip()
    prompt = str(question or "").strip() or (
        f"Please decide how to unblock “{title}”. "
        f"The support task is at the {stage_word} step after {attempts} attempt(s)"
        + (f"; it reports: {waiting}" if waiting else "")
        + "."
    )
    return db.escalate_gate(
        gate.id,
        kind="operator_request",
        question=prompt[:4000],
        options=["retry", "retire", "approve"],
        reason=(str(reason or "").strip() or "operator asked for a decision")[:2000],
        tiers_tried=list(range(1, gate_tier(gate) + 1)),
        actor=actor,
    )


TIER_CAP_REASON = "tier 3 is reserved for an explicit escalation or exhausted bounds"

TECHNICAL_ACTIONS: tuple[dict[str, str], ...] = (
    {
        "id": "retry",
        "label": "Retry with an instruction",
        "requires": "instruction",
        "hint": "The instruction joins the item's context and the attempt budget resets.",
    },
    {
        "id": "park",
        "label": "Park with a reason",
        "requires": "reason",
        "hint": "Stops work on this item and records why.",
    },
    {
        "id": "retire",
        "label": "Retire with a reason",
        "requires": "reason",
        "hint": "Retires the item and records why.",
    },
)
TECHNICAL_ACTION_IDS: frozenset[str] = frozenset(a["id"] for a in TECHNICAL_ACTIONS)


def technical_actions(gate_id: str) -> list[dict[str, str]]:
    """The one action model the card form and the API both read."""
    return [
        {
            **action,
            "endpoint": f"/api/gates/{gate_id}/technical",
            "form": f"/board/gates/{gate_id}/technical/",
        }
        for action in TECHNICAL_ACTIONS
    ]


def is_tier3_technical(gate: Gate | Mapping[str, Any]) -> bool:
    """A technical escalation awaiting the owner: a diagnosis, not an authority boundary."""
    if classify_gate(gate) != "technical":
        return False
    return gate_state(gate) == "escalated" or gate_tier(gate) == MAX_TIER


def technical_action(
    db: Any,
    gate_id: str,
    action: str,
    *,
    instruction: str = "",
    reason: str = "",
    actor: str = "operator",
) -> tuple[Gate, Item, bool]:
    """Answer a tier-3 technical escalation: retry, park or retire (idempotent).

    Retry resets the item's attempt budget and puts the instruction in its
    context.  Park and retire close the card with the stated reason.  A repeat
    call for the same answered gate returns its current rows unchanged.
    """
    if action not in TECHNICAL_ACTION_IDS:
        raise ValueError(f"unknown technical action: {action!r}")
    gate = _require_technical(db, gate_id)
    if not is_tier3_technical(gate):
        raise ValueError("only a tier-3 technical escalation accepts retry, park or retire")
    clean_instruction = " ".join(str(instruction or "").split())
    clean_reason = " ".join(str(reason or "").split())
    if action == "retry" and not clean_instruction:
        raise ValueError("retry needs an instruction for the next turn")
    if action in {"park", "retire"} and not clean_reason:
        raise ValueError(f"{action} needs a reason")
    if len(clean_instruction) > 4000:
        raise ValueError("instruction must be at most 4000 characters")
    if len(clean_reason) > 500:
        raise ValueError("reason must be at most 500 characters")
    item = db.get_item(gate.item_id)
    if item is None:
        raise ConflictError(f"gate item not found: {gate.item_id!r}")
    details = _details(gate)
    already = details.get("technical_response")
    if isinstance(already, Mapping):
        return gate, item, True
    if gate.status is not GateStatus.PENDING:
        raise ConflictError(f"gate {gate_id!r} is already resolved ({gate.status.value})")

    response = {
        "action": action,
        "actor": actor,
        "instruction": clean_instruction[:4000],
        "reason": clean_reason[:500],
        "at": utc_now_iso(),
    }
    if action == "retry":
        spec = dict(item.spec) if isinstance(item.spec, dict) else {}
        support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
        history = list(support.get("operator_instructions") or [])[-4:]
        history.append({"instruction": clean_instruction[:4000], "at": response["at"]})
        support = {
            **support,
            "operator_instruction": clean_instruction[:4000],
            "operator_instructions": history,
            "attempt_budget_reset": {
                "at": response["at"],
                "note": "operator retry: fresh turn budget for this stage",
            },
        }
        spec["support"] = support
        db.update_item(
            item.id,
            expected_version=item.version,
            spec=spec,
            retry_count=0,
            next_retry_at=0.0,
            last_error_sig="",
            actor=actor,
        )
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {"state": "resolved", "waiting_reason": "", "last_operator_action": "retry"},
            actor=actor,
        )
        resolved = db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor=actor,
            note=clean_instruction[:300],
            next_item_status=ItemStatus.QUEUED,
            details={"technical_response": response, "outcome": "retry"},
        )
    elif action == "park":
        resolved = db.resolve_gate(
            gate.id,
            GateStatus.REJECTED,
            actor=actor,
            note=clean_reason[:300],
            next_item_status=ItemStatus.PARKED,
            details={"technical_response": response, "parked": True, "park_reason": clean_reason[:500]},
        )
    else:
        resolved = db.resolve_gate(
            gate.id,
            GateStatus.REJECTED,
            actor=actor,
            note=clean_reason[:300],
            next_item_stage=Stage.RETIRED,
            next_item_status=ItemStatus.RETIRED,
            details={"technical_response": response, "retired": True, "retire_reason": clean_reason[:500]},
        )
    db.append_event(
        "gate",
        gate.id,
        f"gate.technical_{action}",
        actor=actor,
        payload={
            "item_id": item.id,
            "instruction": clean_instruction[:2000],
            "reason": clean_reason[:500],
            "attempt_budget_reset": action == "retry",
        },
    )
    return db.get_gate(gate.id) or resolved, db.get_item(item.id) or item, False


def repair_interrupted_escalation(
    db: Any, gate_id: str, *, actor: str = "operator", note: str = ""
) -> dict[str, Any]:
    """Void a tier-3 card opened on a force-majeure kill and retry the item free.

    The interrupted run is reclassified, the item gets an ``interruptions`` entry,
    its attempt budget is left untouched, and the gate is closed as void so it
    never counts as a prior failure.
    """
    from . import escalation as escalation_evidence

    gate = _require_technical(db, gate_id)
    if not is_tier3_technical(gate):
        raise ValueError("only a tier-3 technical escalation can be voided as interrupted")
    if gate.status is not GateStatus.PENDING:
        raise ConflictError(f"gate {gate_id!r} is already resolved ({gate.status.value})")
    item = db.get_item(gate.item_id)
    if item is None:
        raise ConflictError(f"gate item not found: {gate.item_id!r}")
    details = _details(gate)
    runs = db.list_stage_runs(item_id=item.id)
    interruptions: list[dict[str, Any]] = []
    for run in runs:
        entry = escalation_evidence.run_interruption(run)
        if entry["cause"]:
            interruptions.append(entry)
    known = {entry["cause"] for entry in interruptions}
    raw_attempts = details.get("attempts")
    if isinstance(raw_attempts, list):
        for entry in escalation_evidence.classify_interruptions(
            [a for a in raw_attempts if isinstance(a, dict)]
        ):
            if entry["cause"] not in known:
                interruptions.append(entry)
                known.add(entry["cause"])
    if not interruptions:
        raise ConflictError("no interruption evidence on this escalation; leave it for a decision")
    for run in runs:
        if run.status != "failed":
            continue
        entry = escalation_evidence.run_interruption(run)
        if not entry["cause"]:
            continue
        db.reclassify_stage_run(
            run.id,
            expected_status="failed",
            status="interrupted",
            output=run.output,
            log_path=run.log_path,
            error_class="interrupted",
            error_detail=(
                f"interrupted: {entry['cause']}; {entry.get('key_line') or 'external termination'}"
            )[:2000],
            actor=actor,
            reason="repair interrupted escalation",
        )
    for entry in interruptions:
        escalation_evidence.record_interruption(db, item, entry, actor=actor)
    reason = note.strip() or (
        f"voided: {len(interruptions)} interruption(s) from force majeure, not attempts"
    )
    db.annotate_gate(
        gate.id,
        "agent_handling",
        {"state": "voided", "waiting_reason": ""},
        actor=actor,
    )
    resolved = db.resolve_gate(
        gate.id,
        GateStatus.REJECTED,
        actor=actor,
        note=reason[:300],
        details={
            "voided": True,
            "void_reason": reason[:2000],
            "interruptions": interruptions,
        },
    )
    db.append_event(
        "gate",
        gate.id,
        "gate.voided",
        actor=actor,
        payload={
            "reason": reason[:2000],
            "interruptions": interruptions,
            "counted_as_failure": False,
        },
    )
    current = db.get_item(item.id) or item
    if current.status in {
        ItemStatus.BLOCKED,
        ItemStatus.PARKED,
        ItemStatus.AWAITING_APPROVAL,
        ItemStatus.TROUBLESHOOTING,
    }:
        db.transition_item(
            current.id,
            to_status=ItemStatus.QUEUED,
            expected_status=current.status,
            updates={"last_error_sig": "", "next_retry_at": 0.0},
            actor=actor,
            reason="interrupted by force majeure; requeued free with the attempt budget untouched"[:300],
        )
    db.append_event(
        "item",
        item.id,
        "support.requeued_interrupted",
        actor=actor,
        payload={"gate_id": gate.id, "reason": reason[:500], "retry_count": current.retry_count},
    )
    return {
        "gate": db.get_gate(gate.id) or resolved,
        "item": db.get_item(item.id) or current,
        "interruptions": interruptions,
    }


def cap_formula_tiers(
    db: Any, *, dry_run: bool = True, actor: str = "startup"
) -> list[dict[str, Any]]:
    """Lower delegated tier-3 gates that were never escalated; tier 3 means the agent gave up.

    The creation formula cannot produce tier 3 any more.  Older gates created by
    the previous formula are capped to tier 2 together with their delegated item.
    """
    changes: list[dict[str, Any]] = []
    for gate in db.list_gates(status=GateStatus.DEFERRED):
        details = _details(gate)
        handling = details.get("agent_handling")
        if not isinstance(handling, Mapping):
            continue
        if str(handling.get("state") or "") == "escalated":
            continue
        try:
            tier = int(handling.get("tier"))
        except (TypeError, ValueError):
            continue
        if tier != MAX_TIER:
            continue
        entry = {
            "id": gate.id,
            "gate_type": gate.gate_type.value,
            "from_tier": MAX_TIER,
            "to_tier": 2,
            "support_item_id": str(handling.get("support_item_id") or ""),
            "applied": False,
        }
        if dry_run:
            changes.append(entry)
            continue
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {"tier": 2, "waiting_reason": TIER_CAP_REASON},
            actor=actor,
        )
        delegated = None
        support_id = str(handling.get("support_item_id") or "")
        if support_id:
            delegated = db.get_item(support_id)
        if delegated is None:
            delegated = _delegated_item_for_gate(db, gate)
        if delegated is not None and isinstance(delegated.spec, dict):
            delegation = delegated.spec.get("delegation")
            if isinstance(delegation, Mapping):
                try:
                    db.update_item(
                        delegated.id,
                        expected_version=delegated.version,
                        spec={
                            **delegated.spec,
                            "delegation": {**delegation, "tier": 2},
                        },
                        actor=actor,
                    )
                except ConflictError:
                    pass
        db.append_event(
            "gate",
            gate.id,
            "gate.reclassified",
            actor=actor,
            payload={
                "from_tier": MAX_TIER,
                "to_tier": 2,
                "reason": TIER_CAP_REASON,
                "support_item_id": delegated.id if delegated is not None else "",
            },
        )
        entry["support_item_id"] = delegated.id if delegated is not None else ""
        entry["applied"] = True
        changes.append(entry)
    return changes


def _owner_story_from_gate(gate: Gate, item: Item) -> str:
    """The plain-language story for an owner gate, from its measured fields."""
    details = _details(gate)
    spent: list[str] = []
    try:
        if details.get("measured_usd") is not None and details.get("allowed_usd") is not None:
            spent.append(
                f"${float(details['measured_usd']):.2f} of "
                f"${float(details['allowed_usd']):.2f}"
            )
    except (TypeError, ValueError):
        pass
    try:
        if details.get("measured_h") is not None and details.get("allowed_h") is not None:
            spent.append(
                f"{float(details['measured_h']):.2f} h of "
                f"{float(details['allowed_h']):.2f} h"
            )
    except (TypeError, ValueError):
        pass
    attempts = details.get("attempts")
    tried = (
        f"{len(attempts)} earlier attempt(s) were tried."
        if isinstance(attempts, list) and attempts
        else ""
    )
    question = str(details.get("question") or "").strip()
    return failure_classes.owner_story(
        what=(
            f"{item.title} needs your decision: "
            f"{' and '.join(spent) or str(gate.summary or '').strip()}"
        ),
        tried=tried,
        decide=question or "Approve the next step or decline; nothing else is asked.",
    )


def _planned_selfresolve(db: Any, gate: Gate, item: Item) -> str:
    """What the pass would do for one technical gate, without writing."""
    details = _details(gate)
    instruction = str(details.get("agent_reason") or details.get("question") or "")
    cls = failure_classes.classify(_gate_failure_text(gate), instruction)
    if cls is None or not bool(getattr(db, "technical_self_resolve", True)):
        return "escalate"
    return "self_repair" if item.track is Track.SUPPORT else "delegate"


def selfresolve_technical_gates(
    db: Any,
    *,
    cfg: Any = None,
    dry_run: bool = True,
    actor: str = "operator",
    max_gates: int = 200,
) -> dict[str, Any]:
    """Resolve every live technical gate once: self-repair, delegate, or park.

    Owner gates are never touched; the pass only backfills their plain-language
    story. A technical gate is never left pending. The second pass sees no live
    technical gate it has not already handled, so it creates and writes nothing.
    """
    pending = [
        gate
        for gate in db.list_gates()
        if gate.status is GateStatus.PENDING
        or (gate.status is GateStatus.DEFERRED and _needs_retry(gate))
    ]
    results: list[dict[str, Any]] = []
    counts = {
        "reclassified": 0,
        "owner": 0,
        "technical": 0,
        "delegated": 0,
        "self_repair": 0,
        "parked": 0,
        "escalated": 0,
        "story_backfilled": 0,
        "skipped": 0,
        "failed": 0,
        "support_source": 0,
    }
    for gate in pending[: max(0, int(max_gates))]:
        details = _details(gate)
        classification = classify_gate(gate)
        item = db.get_item(gate.item_id)
        if classification == "owner":
            counts["owner"] += 1
            entry = {
                "id": gate.id,
                "gate_type": gate.gate_type.value,
                "class": "owner",
                "action": "leave",
                "reason": "owner gate; left pending",
                "applied": False,
            }
            if item is not None and not str(details.get("story") or "").strip():
                story = _owner_story_from_gate(gate, item)
                entry["story"] = story
                if dry_run:
                    entry["would_backfill_story"] = True
                else:
                    try:
                        db.annotate_gate(gate.id, "story", story, actor=actor)
                        counts["story_backfilled"] += 1
                        entry["story_backfilled"] = True
                    except (ConflictError, ValueError):
                        entry["reason"] = "owner gate changed while backfilling its story"
            results.append(entry)
            continue
        counts["technical"] += 1
        if details.get("agent_handling") and not _needs_retry(gate):
            counts["skipped"] += 1
            results.append(
                {
                    "id": gate.id,
                    "gate_type": gate.gate_type.value,
                    "class": "technical",
                    "action": "leave",
                    "reason": "already handled by a live delegated turn",
                    "applied": False,
                }
            )
            continue
        if item is None:
            counts["failed"] += 1
            results.append(
                {
                    "id": gate.id,
                    "gate_type": gate.gate_type.value,
                    "class": "technical",
                    "action": "leave",
                    "reason": "source item is missing",
                    "applied": False,
                }
            )
            continue
        if item.track is Track.SUPPORT:
            counts["support_source"] += 1
        action = _planned_selfresolve(db, gate, item)
        entry = {
            "id": gate.id,
            "gate_type": gate.gate_type.value,
            "class": "technical",
            "action": action,
            "reason": "agent-stamped technical failure, not an owner decision",
            "tier": _technical_tier(db, item.id, gate.gate_type, details),
            "support_item_id": "",
            "applied": False,
        }
        if dry_run:
            counts[
                {
                    "self_repair": "self_repair",
                    "delegate": "delegated",
                    "escalate": "escalated",
                }[action]
            ] += 1
            results.append(entry)
            continue
        try:
            applied_action = selfresolve_gate(db, gate, actor=actor, cfg=cfg)
        except Exception as exc:  # noqa: BLE001 - one bad gate never blocks the rest
            LOGGER.warning("selfresolve %s failed: %s", gate.id, exc)
            counts["failed"] += 1
            entry["reason"] = f"self-repair failed: {exc}"
            results.append(entry)
            continue
        entry["action"] = applied_action
        if applied_action == "leave":
            counts["skipped"] += 1
            results.append(entry)
            continue
        counts["reclassified"] += 1
        counts[
            {
                "self_repair": "self_repair",
                "delegate": "delegated",
                "escalate": "escalated",
            }.get(applied_action, "skipped")
        ] += 1
        refreshed = db.get_gate(gate.id)
        if refreshed is not None:
            entry["status"] = refreshed.status.value
            entry["support_item_id"] = support_item_id(refreshed)
        entry["applied"] = True
        results.append(entry)

    tier_caps = cap_formula_tiers(db, dry_run=dry_run, actor=actor)
    counts["tier_capped"] = len(tier_caps)
    report = {
        "dry_run": bool(dry_run),
        "max_gates": max(0, int(max_gates)),
        **counts,
        "gates": results,
        "tier_caps": tier_caps,
    }
    LOGGER.info(
        "gates selfresolve%s: resolved=%d owner=%d technical=%d delegated=%d self_repair=%d parked=%d escalated=%d story_backfilled=%d tier_capped=%d skipped=%d failed=%d",
        " (dry-run)" if dry_run else "",
        counts["reclassified"],
        counts["owner"],
        counts["technical"],
        counts["delegated"],
        counts["self_repair"],
        counts["parked"],
        counts["escalated"],
        counts["story_backfilled"],
        counts["tier_capped"],
        counts["skipped"],
        counts["failed"],
    )
    return report


# ---------------------------------------------------------------------------
# Awaiting-approval placement: the partition the board pages and the live nav
# counts share.  Keeping it here lets ``FactoryAPI.get_status`` count the same
# buckets the pages render without a second item scan.
# ---------------------------------------------------------------------------

AWAITING_STATUS = "awaiting_approval"
RETIRED_SUPPORT_STATUSES = frozenset({"retired"})


def _gate_class(gate: dict[str, Any]) -> str:
    explicit = str(gate.get("class") or gate.get("support_class") or "")
    if explicit in {"owner", "technical"}:
        return explicit
    return classify_gate(gate)


def _gate_state(gate: dict[str, Any]) -> str:
    explicit = str(gate.get("state") or "")
    if explicit:
        return explicit
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = (
        details.get("agent_handling")
        if isinstance(details.get("agent_handling"), dict)
        else {}
    )
    return str(handling.get("state") or gate.get("status") or "")


def _support_of(gate: dict[str, Any]) -> dict[str, Any]:
    support = gate.get("support_item")
    return support if isinstance(support, dict) else {}


def _support_live(gate: dict[str, Any]) -> bool:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = (
        details.get("agent_handling")
        if isinstance(details.get("agent_handling"), dict)
        else {}
    )
    support = _support_of(gate)
    support_id = str(
        support.get("id")
        or handling.get("support_item_id")
        or gate.get("support_item_id")
        or ""
    )
    if not support_id:
        return False
    if support:
        return str(support.get("status") or "") not in RETIRED_SUPPORT_STATUSES
    return True


def _support_retired(gate: dict[str, Any]) -> bool:
    support = _support_of(gate)
    return bool(support) and str(support.get("status") or "") == "retired"


def _owner_handled_gate(gate: dict[str, Any]) -> bool:
    if _gate_class(gate) != "owner" or _support_retired(gate):
        return False
    return _support_live(gate) or _gate_state(gate) in {"active", "waiting"}


def placement_buckets(
    items: list[dict[str, Any]], gates: list[dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    """Partition every awaiting-approval item into exactly one page bucket."""
    from autofactory.webdjango.cards import actionable_owner_gate

    by_item: dict[str, list[dict[str, Any]]] = {}
    for gate in gates:
        if isinstance(gate, dict) and gate.get("item_id"):
            by_item.setdefault(str(gate["item_id"]), []).append(gate)
    buckets: dict[str, list[dict[str, Any]]] = {
        "waiting": [],
        "handled": [],
        "technical": [],
        "repair": [],
    }
    for item in items:
        if not isinstance(item, dict) or str(item.get("status") or "") != AWAITING_STATUS:
            continue
        live = [
            gate
            for gate in by_item.get(str(item.get("id")), [])
            if str(gate.get("status") or "") in {"pending", "deferred"}
        ]
        waiting = [
            gate
            for gate in live
            if _gate_class(gate) == "owner"
            and str(gate.get("status") or "") == "pending"
            and actionable_owner_gate(gate)
        ]
        handled = [
            gate for gate in live if gate not in waiting and _owner_handled_gate(gate)
        ]
        technical = [
            gate
            for gate in live
            if gate not in waiting
            and gate not in handled
            and (
                _gate_class(gate) == "technical"
                or gate_tier(gate) >= 3
                or _gate_state(gate) == "escalated"
            )
        ]
        entry = {"item": item, "gates": live}
        if waiting:
            buckets["waiting"].extend({**entry, "gate": gate} for gate in waiting)
        elif handled:
            buckets["handled"].extend({**entry, "gate": gate} for gate in handled)
        elif technical:
            buckets["technical"].extend({**entry, "gate": gate} for gate in technical)
        else:
            buckets["repair"].append({**entry, "gate": None})
    awaiting_ids = {
        str(entry["item"].get("id"))
        for entries in buckets.values()
        for entry in entries
    }
    for item_id, item_gates in by_item.items():
        if item_id in awaiting_ids:
            continue
        for gate in item_gates:
            if (
                str(gate.get("status") or "") in {"pending", "deferred"}
                and _owner_handled_gate(gate)
                and not actionable_owner_gate(gate)
            ):
                item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
                buckets["handled"].append(
                    {
                        "item": item
                        or {"id": item_id, "title": gate.get("item_title") or item_id},
                        "gate": gate,
                        "gates": item_gates,
                    }
                )
                break
    # Factory-handled technical gates stay visible on Technical Support even
    # though their items wait blocked, never in the owner's queue.
    for item_id, item_gates in by_item.items():
        if item_id in awaiting_ids:
            continue
        for gate in item_gates:
            if str(gate.get("status") or "") not in {"pending", "deferred"}:
                continue
            if _gate_class(gate) != "technical":
                continue
            item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
            buckets["technical"].append(
                {
                    "item": item
                    or {"id": item_id, "title": gate.get("item_title") or item_id},
                    "gate": gate,
                    "gates": item_gates,
                }
            )
            break
    return buckets
