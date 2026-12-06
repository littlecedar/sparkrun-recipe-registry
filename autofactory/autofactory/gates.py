"""Gate classification and the technical-support delegation lifecycle.

A gate is either the operator's decision (``owner``) or a failure the factory
handles itself (``technical``).  Technical gates never enter the owner inbox:
they are delegated to a support-track item that retries, researches, repairs and
verifies, and only a real licence/spend/external-access boundary escalates back
to the owner.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping

from .models import (
    ConflictError,
    Gate,
    GateStatus,
    GateType,
    Item,
    ItemStatus,
    ItemSource,
    Stage,
    Track,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)

OWNER_GATE_TYPES: frozenset[GateType] = frozenset(
    {GateType.SHIP_OR_RETIRE, GateType.LICENSE_UNLOCK, GateType.POST_FIT}
)
OWNER_BOUNDARIES: frozenset[str] = frozenset(
    {"licence", "license", "spend", "external_access", "credentials"}
)
SUPPORT_CLASSES: frozenset[str] = frozenset({"owner", "technical"})
MAX_TIER = 3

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


def owner_boundary(details: Mapping[str, Any]) -> bool:
    """True only when an explicit authority boundary and its question are present."""
    if not str(details.get("question") or "").strip():
        return False
    boundary = str(details.get("boundary") or "").strip().lower()
    if boundary in OWNER_BOUNDARIES:
        return True
    if details.get("requires_owner_authority"):
        kind = str(details.get("boundary_kind") or "").strip().lower()
        return kind in OWNER_BOUNDARIES
    return False


def classify_gate(gate: Gate | Mapping[str, Any]) -> str:
    """Return ``owner`` or ``technical``; an explicit creation stamp always wins."""
    details = _details(gate)
    explicit = str(details.get("support_class") or "").strip().lower()
    if explicit in SUPPORT_CLASSES:
        return explicit
    gate_type = _gate_type(gate)
    if gate_type in OWNER_GATE_TYPES:
        return "owner"
    if gate_type is GateType.FAILURE_TRIAGE:
        return "owner" if owner_boundary(details) else "technical"
    return "technical"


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
        return Stage.RETIRED, ItemStatus.RETIRED
    if gtype is GateType.POST_FIT:
        return Stage.PRE_PRODUCTION, ItemStatus.QUEUED
    return None, ItemStatus.QUEUED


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
) -> Gate:
    """Open an owner gate (pending) or an explicitly deferred gate."""
    return db.open_gate(
        item_id,
        gate_type,
        summary,
        details=dict(details or {}),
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
    if item.track is Track.SUPPORT:
        title = f"Delegated support: {item.title}"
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
    gate = db.open_gate(
        item.id,
        gtype,
        summary,
        details=merged,
        actor=actor,
        pause_item=pause_item,
        initial_status=GateStatus.DEFERRED,
    )
    try:
        delegated = create_delegated_item(db, item, gate, tier=resolved_tier, actor=actor)
    except Exception as exc:  # noqa: BLE001 - defer anyway; the next pass retries the create
        LOGGER.warning("could not create a delegated item for gate %s: %s", gate.id, exc)
        db.annotate_gate(
            gate.id,
            "agent_handling",
            {
                "state": "waiting",
                "waiting_reason": f"delegation create failed: {exc}"[:2000],
            },
            actor=actor,
        )
        return db.get_gate(gate.id) or gate
    db.annotate_gate(
        gate.id,
        "agent_handling",
        {"support_item_id": delegated.id, "waiting_reason": ""},
        actor=actor,
    )
    return db.get_gate(gate.id) or gate


def open_technical_escalation(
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
    """Open an escalated technical gate (tier 3, pending) that needs a decision."""
    merged = dict(details or {})
    now = utc_now_iso()
    merged["support_class"] = "technical"
    merged["agent_handling"] = {
        "state": "escalated",
        "tier": MAX_TIER,
        "started_at": now,
        "waiting_reason": agent_reason[:2000],
    }
    if agent_reason:
        merged["agent_reason"] = agent_reason[:2000]
    if question:
        merged["question"] = question[:4000]
    if options is not None:
        merged["agent_options"] = [str(opt)[:500] for opt in list(options)[:10]]
    merged["tier_history"] = list(tier_history or [])
    return db.open_gate(
        item_id,
        gate_type,
        summary,
        details=merged,
        actor=actor,
        pause_item=True,
    )


def _delegated_item_for_gate(db: Any, gate: Gate) -> Item | None:
    for candidate in db.list_items(track=Track.SUPPORT):
        spec = candidate.spec if isinstance(candidate.spec, dict) else {}
        delegation = spec.get("delegation")
        if (
            isinstance(delegation, dict)
            and str(delegation.get("source_gate_id") or "") == gate.id
        ):
            return candidate
    return None


def _needs_retry(gate: Gate) -> bool:
    details = _details(gate)
    handling = details.get("agent_handling")
    if not isinstance(handling, Mapping):
        return False
    if handling.get("support_item_id"):
        return False
    return str(handling.get("waiting_reason") or "").startswith("delegation create failed")


TIER_CAP_REASON = "tier 3 is reserved for an explicit escalation or exhausted bounds"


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


def reclassify_pending_gates(
    db: Any,
    *,
    dry_run: bool = True,
    actor: str = "operator",
    max_gates: int = 200,
) -> dict[str, Any]:
    """Move legacy technical pending gates into delegated support, idempotently.

    Owner gates are never touched.  A technical gate is deferred and gets (or
    reuses) one delegated support item; the second pass creates nothing and
    writes no events.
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
        "skipped": 0,
        "failed": 0,
        "support_source": 0,
    }
    for gate in pending[: max(0, int(max_gates))]:
        details = _details(gate)
        if details.get("agent_handling") and not _needs_retry(gate):
            counts["skipped"] += 1
            continue
        classification = classify_gate(gate)
        if classification == "owner":
            counts["owner"] += 1
            results.append(
                {
                    "id": gate.id,
                    "gate_type": gate.gate_type.value,
                    "class": "owner",
                    "reason": "owner gate; left pending",
                    "would_delegate": False,
                    "applied": False,
                }
            )
            continue
        counts["technical"] += 1
        item = db.get_item(gate.item_id)
        if item is None:
            counts["failed"] += 1
            results.append(
                {
                    "id": gate.id,
                    "gate_type": gate.gate_type.value,
                    "class": "technical",
                    "reason": "source item is missing",
                    "would_delegate": False,
                    "applied": False,
                }
            )
            continue
        if item.track is Track.SUPPORT:
            # An item already on the support track must never be turned into a
            # nested "Delegated support: ..." twin; leave its gate owner-pending.
            counts["support_source"] += 1
            results.append(
                {
                    "id": gate.id,
                    "gate_type": gate.gate_type.value,
                    "class": "technical",
                    "reason": "source item is already on the support track; left owner-pending",
                    "would_delegate": False,
                    "applied": False,
                }
            )
            continue
        tier = _technical_tier(db, item.id, gate.gate_type, details)
        existing = _delegated_item_for_gate(db, gate)
        entry = {
            "id": gate.id,
            "gate_type": gate.gate_type.value,
            "class": "technical",
            "reason": "agent-stamped technical failure, not an owner decision",
            "tier": tier,
            "support_item_id": existing.id if existing is not None else "",
            "would_delegate": True,
            "applied": False,
        }
        if dry_run:
            results.append(entry)
            counts["delegated"] += 1
            continue

        delegated = existing
        waiting_reason = ""
        if delegated is None:
            try:
                delegated = create_delegated_item(
                    db,
                    item,
                    gate,
                    tier=tier,
                    actor=actor,
                    origin="reclassified",
                )
                counts["delegated"] += 1
            except Exception as exc:  # noqa: BLE001 - never leave a technical gate pending
                LOGGER.warning("reclassify %s: delegation create failed: %s", gate.id, exc)
                waiting_reason = f"delegation create failed: {exc}"[:2000]
                counts["failed"] += 1
        else:
            counts["delegated"] += 1
        now = utc_now_iso()
        handling = {
            "state": "waiting",
            "tier": tier,
            "support_item_id": delegated.id if delegated is not None else "",
            "started_at": now,
            "waiting_reason": waiting_reason,
        }
        try:
            if gate.status is GateStatus.DEFERRED:
                # Repair a previous delegation-create failure without re-deferring.
                db.annotate_gate(
                    gate.id,
                    "agent_handling",
                    handling,
                    actor=actor,
                )
            else:
                db.defer_gate(
                    gate.id,
                    actor=actor,
                    details={
                        "support_class": "technical",
                        "agent_handling": handling,
                    },
                    event_payload={
                        "from_status": "pending",
                        "to_status": "deferred",
                        "class": "technical",
                        "tier": tier,
                        "support_item_id": delegated.id if delegated is not None else "",
                        "reason": "reclassified: technical gate delegated to support",
                    },
                )
        except Exception as exc:  # noqa: BLE001 - a concurrent resolution wins
            LOGGER.warning("reclassify %s: defer failed: %s", gate.id, exc)
            counts["failed"] += 1
            entry["reason"] = f"defer failed: {exc}"
            results.append(entry)
            continue
        counts["reclassified"] += 1
        entry["support_item_id"] = delegated.id if delegated is not None else ""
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
        "gates reclassify%s: reclassified=%d owner=%d technical=%d delegated=%d tier_capped=%d skipped=%d failed=%d",
        " (dry-run)" if dry_run else "",
        counts["reclassified"],
        counts["owner"],
        counts["technical"],
        counts["delegated"],
        counts["tier_capped"],
        counts["skipped"],
        counts["failed"],
    )
    return report
