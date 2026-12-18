"""Automatic re-pin ingestion: promote an executed re-pin card into the pipeline.

The `repin` decision class is not only a ship switch. With it on, the factory
pulls re-pin cards out of Discovery itself — no agent claim, no owner click, no
LLM turn — oldest-stale pin first, under the same in-flight cap and item budget
the rest of the pipeline obeys. Promotion is budget-driven: it continues while
the operator spend budget's remaining money covers each item's expected cost and
stops when it does not (or when no budget total is set, so ``remaining`` is
unknown). ``[scheduler.repin]`` ceilings still exist but ship at ``0`` = no cap.

Cards that resolve to the same pin move (every field equal) are still separate
measurements: no card inherits another card's boot. Each is promoted on its own
and boots its own ``zz-`` probe, so a ship card's evidence is always its own.
The in-flight cap counts cards, not measurements.

A card left at `inclusion_assessment` by the old link mechanism carries
``spec.repin.group`` and no receipt of its own; ``requeue_unmeasured`` moves it
back to `fit_assessment` once (the group kept as ``spec.repin.former_group`` for
display), so it gets its own boot instead of refusing `missing_boot_receipt`.

Promotion targets `fit_assessment`: it is the production track's first stage
(`models.TRACK_TRANSITIONS`), it resolves lane/node shape and opens the post_fit
card, and it needs no artifact the census has not already produced. Everything
after it is ordinary dispatch.

A card the factory cannot execute is refused here, on the card, with a stable
code — never silently skipped and never parked at the ship gate later. The
updates ingest never creates a card without a resolved pin (it retires such a
finding at ingest), so `needs_agent` on a live card is legacy work: reconcile
routes it once to the support backlog as kept work and retires it with a verdict
if it spends its declared budget. Every other refusal is recorded on the card
each pass until it clears:

- `needs_agent` — no resolved old → new pin, and no dispatcher resolves one;
- `validation_failed` — the tracked file fails the Pre-Production screen now
  (``error_code``, ``path`` and ``line`` on the card; `validate-unavailable` means
  the validator itself could not run);
- `duplicate_pin` — another open item already covers this pin;
- `recipe_missing` — the recipe the card names is not in the tree (yet);
- `budget_exceeded` — the card's own allowance is already spent;
- `budget_exhausted` — the operator spend budget's remaining money cannot cover
  the item's expected cost (or no total is set, so remaining is unknown); the
  refusal detail carries ``remaining_usd``;
- `nodes_unavailable` — no free node can hold it (a doomed boot is not spent);
- `cap_in_flight` — too many re-pin items are already being processed;
- `retest_budget_spent` — the card already dispatched its own Performance
  Assessment, so ``levels.retest.per_item`` allows no second boot of this pin
  (``0`` refuses every pin boot; raising the ceiling clears it).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import estimates, repin, spend
from .models import GateStatus, GateType, HOLDING_STAGES, Item, ItemKind, ItemStatus, Stage, Track
from .repin import DEFAULT_REPIN_LIMITS, RepinLimits

LOGGER = logging.getLogger(__name__)

#: Bounds come from ``repin.DEFAULT_REPIN_LIMITS`` / ``[scheduler.repin]`` / env;
#: all ship at ``0`` = no ceiling, so the spend budget's remaining money is the
#: binding limit. Never clamped here: the config loader refuses an invalid ceiling.
_TERMINAL_STAGES = frozenset({Stage.DONE, Stage.RETIRED})
_TERMINAL_STATUSES = frozenset(
    {ItemStatus.DONE, ItemStatus.RETIRED}
)
_SEVERITY_RANK = {"high": 0, "normal": 1, "low": 2}
_REFUSAL_REPEAT_S = 3600.0


def _spec(item: Item) -> dict[str, Any]:
    return dict(item.spec) if isinstance(item.spec, dict) else {}


def _repin_spec(item: Item) -> dict[str, Any]:
    block = _spec(item).get("repin")
    return dict(block) if isinstance(block, dict) else {}


def _epoch(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _sort_key(item: Item) -> tuple[int, float, str]:
    """Stalest pin first (severity, then the oldest observation), then oldest card."""
    updates = _spec(item).get("updates")
    updates = updates if isinstance(updates, dict) else {}
    deterministic = updates.get("deterministic")
    deterministic = deterministic if isinstance(deterministic, dict) else {}
    severity = str(updates.get("severity") or "").strip().lower()
    evidence = updates.get("evidence")
    first = evidence[0] if isinstance(evidence, list) and evidence else {}
    as_of = _epoch(first.get("as_of") if isinstance(first, dict) else "")
    return (
        _SEVERITY_RANK.get(severity, 3),
        as_of if as_of is not None else float("inf"),
        str(item.created_at or ""),
    )


def _record_refusal(
    db: Any,
    item: Item,
    code: str,
    detail: str,
    *,
    now: float,
    actor: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record why this card is not promoted, on the card; repeat within an hour is a no-op."""
    block = _repin_spec(item)
    current = block.get("refusal") if isinstance(block.get("refusal"), dict) else {}
    if str(current.get("code") or "") == code:
        recorded = _epoch(current.get("at"))
        if recorded is not None and now - recorded < _REFUSAL_REPEAT_S:
            return
    spec = _spec(item)
    spec["repin"] = {
        **block,
        "refusal": {
            "code": code,
            "detail": detail,
            "at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            **(extra or {}),
        },
    }
    db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
    db.append_event(
        "item",
        item.id,
        "item.repin_promote_refused",
        actor=actor,
        payload={"code": code, "detail": detail, **(extra or {})},
    )


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _refused_row(item: Item, code: str, extra: dict[str, Any]) -> dict[str, Any]:
    """The report row: the stable code, plus the validator's error code when it has one."""
    row: dict[str, Any] = {"item_id": item.id, "code": code}
    if "error_code" in extra:
        row["error_code"] = extra["error_code"]
    return row


def _promoted_today(db: Any, now: float) -> int:
    day = datetime.fromtimestamp(now, timezone.utc).date()
    count = 0
    for event in db.list_recent_events(event_type="item.repin_promoted", limit=200):
        payload = getattr(event, "payload", None)
        stamped = payload.get("at") if isinstance(payload, dict) else ""
        at = _epoch(stamped) or _epoch(getattr(event, "ts", ""))
        if at is not None and datetime.fromtimestamp(at, timezone.utc).date() == day:
            count += 1
    return count


def _in_flight(db: Any) -> int:
    """Re-pin cards being processed: each one owns its own boot, so all count."""
    return sum(
        1
        for item in db.list_items()
        if item.kind is ItemKind.REPIN
        and item.stage not in _TERMINAL_STAGES
        and item.stage not in HOLDING_STAGES
        and item.status not in _TERMINAL_STATUSES
    )


def requeue_unmeasured(db: Any, *, actor: str = "repin-ingest") -> list[str]:
    """Move every grouped card with no receipt of its own back to ``fit_assessment``.

    The old link mechanism let a card ride an owner's measurement; nothing reads
    ``spec.repin.group`` for a decision any more, so such a card would refuse
    ``missing_boot_receipt`` at its ship gate. It gets its own boot instead, and
    the group is kept as ``spec.repin.former_group`` for display only.
    """
    requeued: list[str] = []
    for item in db.list_items():
        if item.kind is not ItemKind.REPIN or item.stage is not Stage.INCLUSION_ASSESSMENT:
            continue
        if item.status in _TERMINAL_STATUSES:
            continue
        block = _repin_spec(item)
        group = block.get("group") if isinstance(block.get("group"), Mapping) else None
        if not isinstance(group, Mapping):
            continue
        if db.list_receipts(item_id=item.id):
            continue
        spec = _spec(item)
        spec["repin"] = {
            **{key: value for key, value in block.items() if key != "group"},
            "former_group": dict(group),
        }
        # The ship card on this item was opened against evidence the card no
        # longer has; it is stale, not a decision. Void it so the requeue is not
        # blocked by a gate nobody can approve.
        for gate in db.list_gates(
            item_id=item.id,
            gate_type=GateType.SHIP_OR_RETIRE,
            status=GateStatus.PENDING,
        ):
            db.void_gate(
                gate.id,
                reason="re-pin inheritance removed: the card is requeued for its own measurement",
                actor=actor,
            )
        current = db.get_item(item.id) or item
        db.transition_item(
            item.id,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=current.version,
            updates={"spec": spec},
            actor=actor,
            reason="re-pin inheritance removed: this card gets its own boot",
            allow_pending_gates=True,
        )
        db.append_event(
            "item",
            item.id,
            "item.repin_requeued_unmeasured",
            actor=actor,
            payload={"former_group": dict(group)},
        )
        requeued.append(item.id)
        LOGGER.info("repin ingest requeued unmeasured card %s", item.id)
    return requeued


def promote_repin_discovery(
    db: Any,
    *,
    enabled: bool,
    repo_dir: Path,
    available_nodes: Callable[[], int] | None = None,
    recipe_validator: Callable[[str], Sequence[Any]] | None = None,
    limits: RepinLimits | None = None,
    budget: Mapping[str, Any] | None = None,
    retest_allowance: int | None = None,
    now: float | None = None,
    actor: str = "repin-ingest",
) -> dict[str, Any]:
    """Promote executable re-pin cards from the intake_repin queue; record every refusal.

    ``enabled`` is the live ``intake_repin`` policy switch (slice B); the old
    autonomy class is audit-only once the policy store exists.
    ``retest_allowance`` is ``BudgetStore.retest_allowance()["value"]``: a card
    that already dispatched its own Performance Assessment is refused
    ``retest_budget_spent`` when that count is spent. ``None`` means the budget
    is not wired (tests); the scheduler always supplies it.
    """
    report: dict[str, Any] = {
        "promoted": [],
        "requeued": [],
        "refused": [],
        "enabled": bool(enabled),
    }
    if not enabled:
        return report
    stamp = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    report["requeued"] = requeue_unmeasured(db, actor=actor)
    ceilings = limits or DEFAULT_REPIN_LIMITS
    remaining = spend.remaining_usd(budget or {})
    report["limits"] = ceilings.effective(remaining)

    def headroom(ceiling: int, used: int) -> int | None:
        """Room left under one ceiling; ``None`` when it is unbounded (``0``)."""
        return None if int(ceiling) <= 0 else max(0, int(ceiling) - used)

    headroom_by = {
        "per_tick": headroom(ceilings.per_tick, 0),
        "per_day": headroom(
            ceilings.per_day, _promoted_today(db, stamp) if ceilings.per_day > 0 else 0
        ),
        "max_in_flight": headroom(
            ceilings.max_in_flight, _in_flight(db) if ceilings.max_in_flight > 0 else 0
        ),
    }
    bounded = {name: room for name, room in headroom_by.items() if room is not None}
    slots = min(bounded.values()) if bounded else None
    # Whichever bounded ceiling leaves the least room is the one that refused this tick.
    ceiling = min(bounded, key=lambda name: bounded[name]) if bounded else ""
    candidates = sorted(
        (
            item
            for item in db.list_items(status=ItemStatus.QUEUED)
            if item.kind is ItemKind.REPIN and item.stage is Stage.INTAKE_REPIN
        ),
        key=_sort_key,
    )
    if slots == 0:
        if candidates:
            value, source = ceilings.of(ceiling)
            detail = (
                f"no promotion slot this tick: {ceiling}={value} ({source}) "
                f"is the binding ceiling"
            )
            _record_refusal(
                db,
                candidates[0],
                "cap_in_flight",
                detail,
                now=stamp,
                actor=actor,
                extra={"ceiling": ceiling, "value": value, "source": source},
            )
            report["refused"].append(
                {
                    "item_id": candidates[0].id,
                    "code": "cap_in_flight",
                    "ceiling": ceiling,
                    "value": value,
                    "source": source,
                }
            )
        return report

    # One item per pin: another open card for the same recipe+target already runs.
    open_pins: dict[tuple[str, str], str] = {}
    for other in db.list_items():
        if other.status in _TERMINAL_STATUSES or other.id in {c.id for c in candidates}:
            continue
        pin = repin.pin_of(other)
        if pin:
            open_pins.setdefault((other.recipe_path, pin["to"]), other.id)

    free_nodes = available_nodes() if available_nodes is not None else None
    handled: set[str] = set()
    spent_this_tick = 0.0

    def retests_spent(item: Item) -> int:
        """The card's own Performance Assessment dispatches: one boot is one retest."""
        return sum(
            1
            for run in db.list_stage_runs(
                item_id=item.id, stage=Stage.PERFORMANCE_ASSESSMENT
            )
            if run.run_kind == "stage"
        )

    def screen(
        item: Item, pin: dict[str, str], *, needs_nodes: bool
    ) -> tuple[str, str, dict[str, Any]] | None:
        """The checks every executable card must pass; a refusal code or ``None``."""
        trigger_code = repin.trigger_error(item)
        if trigger_code:
            return (trigger_code, repin.trigger_detail(trigger_code), {})
        validation_error: Any = None
        if recipe_validator is not None:
            try:
                findings = list(recipe_validator(item.recipe_path) or ())
            except Exception as exc:  # noqa: BLE001 - an unproven recipe must not promote
                findings = []
                validation_error = f"{type(exc).__name__}: {exc}"
            if validation_error is None:
                validation_error = next(
                    (
                        finding
                        for finding in findings
                        if str(getattr(finding, "severity", "")) == "error"
                    ),
                    None,
                )
            if validation_error is not None:
                first = validation_error
                if isinstance(first, str):
                    code, path, line = "validate-unavailable", item.recipe_path, 0
                else:
                    path = str(getattr(first, "path", "") or item.recipe_path)
                    line = int(getattr(first, "line", 0) or 0)
                    code = str(getattr(first, "code", "") or "validation_failed")
                return (
                    "validation_failed",
                    f"{code} at {path}:{line}",
                    {"error_code": code, "path": path, "line": line},
                )
        if not (Path(repo_dir) / item.recipe_path).is_file():
            return ("recipe_missing", f"{item.recipe_path} is not in the tracked tree", {})
        duplicate = open_pins.get((item.recipe_path, pin["to"]))
        if duplicate:
            return ("duplicate_pin", f"{duplicate} already carries this pin", {})
        if estimates.budget_overage(db, item) is not None:
            return (
                "budget_exceeded",
                "the card's own time or money allowance is already spent",
                {},
            )
        if retest_allowance is not None and retests_spent(item) >= int(retest_allowance):
            return (
                "retest_budget_spent",
                f"levels.retest.per_item={int(retest_allowance)} allows "
                f"{int(retest_allowance)} boot(s) of this pin and the card already "
                f"dispatched {retests_spent(item)}",
                {"allowance": int(retest_allowance)},
            )
        if needs_nodes and free_nodes is not None and free_nodes < item.node_cost:
            return (
                "nodes_unavailable",
                f"needs {item.node_cost} node(s); {free_nodes} free",
                {},
            )
        return None

    def promote(item: Item, block: dict[str, Any], pin: dict[str, str], **extra: Any) -> None:
        spec = _spec(item)
        spec["repin"] = {
            **block,
            "promoted_at": datetime.fromtimestamp(stamp, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "promoted_by": actor,
            **extra,
        }
        spec["repin"].pop("refusal", None)
        db.transition_item(
            item.id,
            to_track=Track.PRODUCTION,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_stage=Stage.INTAKE_REPIN,
            expected_version=item.version,
            updates={"spec": spec},
            actor=actor,
            reason="repin class on: promoted from intake_repin by the ingest pass",
        )

    for item in candidates:
        if item.id in handled:
            continue
        block = _repin_spec(item)
        pin = repin.pin_of(item)
        if block.get("preparation") or pin is None:
            # New cards are never born without a pin (the ingest retires those);
            # a legacy card is real work the operator resolves, so it waits here
            # with the code recorded instead of being deleted.
            _record_refusal(
                db,
                item,
                "needs_agent",
                "no resolved old -> new pin; a turn must resolve it before the factory can execute it",
                now=stamp,
                actor=actor,
            )
            report["refused"].append({"item_id": item.id, "code": "needs_agent"})
            handled.add(item.id)
            continue

        if slots is not None and slots <= 0:
            break
        expected = estimates.budget_usd(item)
        # Promotions earlier in this tick already commit their expected cost.
        available = None if remaining is None else round(remaining - spent_this_tick, 6)
        if available is None:
            _record_refusal(
                db,
                item,
                "budget_exhausted",
                "the spend budget sets no total, so the remaining budget is unknown",
                now=stamp,
                actor=actor,
                extra={"remaining_usd": None, "expected_usd": expected},
            )
            report["refused"].append(
                {
                    "item_id": item.id,
                    "code": "budget_exhausted",
                    "remaining_usd": None,
                    "expected_usd": expected,
                }
            )
            handled.add(item.id)
            continue
        if available <= 0 or available < expected:
            _record_refusal(
                db,
                item,
                "budget_exhausted",
                f"remaining budget ${available:.2f} does not cover the item's "
                f"expected ${expected:.2f}",
                now=stamp,
                actor=actor,
                extra={"remaining_usd": available, "expected_usd": expected},
            )
            report["refused"].append(
                {
                    "item_id": item.id,
                    "code": "budget_exhausted",
                    "remaining_usd": available,
                    "expected_usd": expected,
                }
            )
            handled.add(item.id)
            continue
        refusal = screen(item, pin, needs_nodes=True)
        if refusal is not None:
            code, detail, extra = refusal
            _record_refusal(db, item, code, detail, now=stamp, actor=actor, extra=extra)
            report["refused"].append(_refused_row(item, code, extra))
            handled.add(item.id)
            continue

        promote(item, block, pin)
        db.append_event(
            "item",
            item.id,
            "item.repin_promoted",
            actor=actor,
            payload={
                "recipe_path": item.recipe_path,
                "pin": pin,
                "to_stage": Stage.FIT_ASSESSMENT.value,
                "at": _iso(stamp),
            },
        )
        report["promoted"].append({"item_id": item.id, "pin": pin})
        open_pins[(item.recipe_path, pin["to"])] = item.id
        handled.add(item.id)
        if slots is not None:
            slots -= 1
        spent_this_tick += expected
        LOGGER.info(
            "repin ingest promoted %s (%s)",
            item.id,
            item.recipe_path,
        )
    return report


def _infer_trigger(db: Any, item: Item) -> dict[str, Any] | None:
    """The trigger the card's own evidence earns, or ``None`` when it earns none.

    A census finding whose pinned ref no longer resolves is a ``repair``; a card
    whose recorded pair already clears +5 % (or its stated quality floor) earns
    the ``improvement`` trigger that authorizes its measurement/ship.
    """
    spec = _spec(item)
    finding_class = ""
    updates = spec.get("updates") if isinstance(spec.get("updates"), dict) else {}
    deterministic = (
        updates.get("deterministic")
        if isinstance(updates.get("deterministic"), dict)
        else {}
    )
    finding_class = str(deterministic.get("check_class") or "")
    if finding_class.endswith("-unresolvable"):
        return {
            "kind": "repair",
            "ref": str(updates.get("key") or item.id),
            "reason": f"{finding_class}: the pinned ref no longer resolves",
        }
    block = repin.evidence(db, item)
    probe = {
        "kind": "improvement",
        "ref": str(item.id),
        "reason": "inferred at reconcile from a recorded paired measurement",
    }
    outcome = repin.evaluate(db, item, {**block, "trigger": probe})
    if outcome.verdict != "ship" or outcome.metric not in {"performance", "quality"}:
        return None
    refs = list(outcome.receipts) or [str(item.id)]
    if outcome.metric == "performance" and outcome.delta_pct is not None:
        reason = (
            f"{outcome.delta_pct:+.2f}% at c{outcome.cell} clears the "
            f"{repin.IMPROVEMENT_PCT:g}% threshold"
        )
    else:
        reason = (
            f"cell {outcome.cell} gained {float(outcome.delta_pct or 0.0):+.3f} over "
            f"its {float(outcome.noise_floor or 0.0):g} noise floor"
        )
    return {"kind": "improvement", "ref": refs, "reason": reason}


def _pending_gates(db: Any, item_id: str) -> list[Any]:
    return [
        gate
        for gate in db.list_gates(item_id=item_id)
        if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
    ]


def retire_repin_card(
    db: Any,
    item: Item,
    *,
    code: str,
    detail: str,
    note: str,
    trigger: dict[str, Any] | None,
    actor: str,
    stamp: float | None = None,
) -> None:
    """Close a card the policy never proposes: outcome on the card, gates rejected, event."""
    stamp = float(stamp) if stamp is not None else datetime.now(timezone.utc).timestamp()
    current = db.get_item(item.id) or item
    spec = _spec(current)
    block = dict(spec.get("repin") or {})
    block["outcome"] = {
        "verdict": "retire",
        "code": code,
        "detail": detail,
        "note": note,
        "at": _iso(stamp),
        "by": actor,
        **({"trigger": trigger} if trigger else {}),
    }
    spec["repin"] = block
    db.update_item(item.id, expected_version=current.version, spec=spec, actor=actor)
    for gate in _pending_gates(db, item.id):
        db.resolve_gate(gate.id, GateStatus.REJECTED, actor=actor, note=note)
    current = db.get_item(item.id) or current
    if current.stage not in _TERMINAL_STAGES and current.status not in _TERMINAL_STATUSES:
        db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=current.version,
            actor=actor,
            reason=note[:200],
            allow_pending_gates=True,
        )
    db.append_event(
        "item",
        item.id,
        "item.repin_not_required",
        actor=actor,
        payload={
            "code": code,
            "note": note,
            "trigger": trigger,
            "stage": item.stage.value,
        },
    )


def reconcile_untriaged(
    db: Any, *, actor: str = "repin-reconcile", apply: bool = False, now: float | None = None
) -> dict[str, Any]:
    """Apply the re-pin policy to every live card: infer or repair, ship, or retire.

    Dry-run by default: ``apply=False`` records every disposition in the report
    and writes nothing. The tick calls it with ``apply=True`` before promotion,
    so a card with no trigger never spends a boot; the migration calls it dry
    first. A card already running finishes its measurement, and inclusion then
    applies the same rule.
    """
    stamp = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    report: dict[str, Any] = {"applied": bool(apply), "dispositions": [], "gates": []}

    def disposition(item: Item, name: str, **extra: Any) -> None:
        report["dispositions"].append(
            {
                "item_id": item.id,
                "stage": item.stage.value,
                "status": item.status.value,
                "disposition": name,
                **{key: value for key, value in extra.items() if value not in ("", None)},
            }
        )

    def retire(item: Item, code: str, detail: str, trigger: dict[str, Any] | None,
               name: str) -> None:
        outcome = repin.evaluate(db, item, {**repin.evidence(db, item),
                                            **({"trigger": trigger} if trigger else {})})
        note = outcome.note()
        if trigger:
            note = f"{note}; {trigger.get('kind')} trigger"
        else:
            note = f"{note}; no trigger"
        disposition(item, name, code=code, note=note)
        if apply:
            retire_repin_card(db, item, code=code, detail=detail, note=note,
                         trigger=trigger, actor=actor, stamp=stamp)

    for item in sorted(db.list_items(), key=lambda it: str(it.created_at or "")):
        if item.kind is not ItemKind.REPIN:
            continue
        if item.stage in _TERMINAL_STAGES or item.status in _TERMINAL_STATUSES:
            continue
        if item.status is ItemStatus.RUNNING:
            # A running card finishes; inclusion applies the same rule to its receipt.
            disposition(item, "running")
            continue
        spec = _spec(item)
        code = repin.trigger_error(spec)
        trigger = repin.trigger_of(spec)
        delegated_support = (
            item.track is Track.SUPPORT
            and isinstance(spec.get("delegation"), Mapping)
        )
        if code and not delegated_support:
            inferred = _infer_trigger(db, item) if code == repin.NO_TRIGGER else None
            if inferred is None:
                retire(item, code, repin.trigger_detail(code), trigger,
                       "retired" if code == repin.NO_TRIGGER else "retired_invalid")
                continue
            trigger = inferred
            disposition(item, "trigger_inferred", trigger=inferred.get("kind"),
                        detail=inferred.get("reason"))
            if apply:
                current = db.get_item(item.id) or item
                updated = _spec(current)
                block = dict(updated.get("repin") or {})
                block["trigger"] = inferred
                updated["repin"] = block
                db.update_item(item.id, expected_version=current.version,
                               spec=updated, actor=actor)

        pin = repin.pin_of(item)
        if pin is None or not repin.is_recipe_path(item.recipe_path):
            # Cards the re-pin lane cannot validate (pinless legacy, or a target
            # that is not a recipe YAML such as a mod script) are kept as support
            # backlog work; once moved they retire when their budget is spent.
            spec_now = _spec(item)
            intake = (
                spec_now.get("intake")
                if isinstance(spec_now.get("intake"), dict)
                else {}
            )
            already_kept = (
                item.track is Track.SUPPORT
                or str(intake.get("decision") or "") == "routed"
            )
            if already_kept:
                overrun = estimates.item_budget_overrun(db, item)
                if overrun is None:
                    continue
                detail = (
                    "kept card spent its declared budget: "
                    f"${overrun['measured_usd']:.2f} of ${overrun['allowed_usd']:.2f} "
                    f"and {overrun['measured_h']:.2f} h of {overrun['allowed_h']:.2f} h"
                )
                disposition(
                    item,
                    "retired",
                    code="budget_exceeded",
                    detail=detail,
                    note=detail,
                )
                if apply:
                    retire_repin_card(
                        db,
                        item,
                        code="budget_exceeded",
                        detail=detail,
                        note=f"{detail}; kept work retired",
                        trigger=trigger,
                        actor=actor,
                        stamp=stamp,
                    )
                continue
            if pin is None:
                code = "needs_agent"
                detail = (
                    "legacy re-pin card has no resolved old -> new pin; "
                    "kept as support/backlog work"
                )
            else:
                code = "not_a_recipe"
                detail = (
                    f"re-pin card targets {item.recipe_path}, which is not a recipe YAML "
                    "the re-pin lane can validate; kept as support/backlog work"
                )
            disposition(
                item,
                "routed",
                code=code,
                detail=detail,
                note=detail,
            )
            if apply:
                from . import intake as intake_mod

                current = db.get_item(item.id) or item
                intake_mod._route_to_support(
                    db, current, detail=detail, reason=code
                )
            continue

        block = {**repin.evidence(db, item),
                 **({"trigger": trigger} if trigger else {})}
        outcome = repin.evaluate(db, item, block)
        note = outcome.note()
        record = {
            "verdict": outcome.verdict,
            "metric": outcome.metric,
            "code": outcome.code,
            "detail": outcome.detail,
            "note": note,
            "receipts": list(outcome.receipts),
            "trigger": trigger,
            "at": _iso(stamp),
            "by": actor,
        }
        if outcome.verdict == "ship":
            gate = next(
                (g for g in _pending_gates(db, item.id)
                 if g.gate_type is GateType.SHIP_OR_RETIRE),
                None,
            )
            disposition(item, "ship" if gate else "kept_measurement",
                        code=outcome.code, note=note,
                        gate=gate.id if gate is not None else "")
            if apply:
                current = db.get_item(item.id) or item
                updated = _spec(current)
                repin_block = dict(updated.get("repin") or {})
                existing = (
                    repin_block.get("outcome")
                    if isinstance(repin_block.get("outcome"), dict)
                    else {}
                )
                same = (
                    existing.get("verdict") == "ship"
                    and existing.get("note") == note
                    and (existing.get("code") or "") == (outcome.code or "")
                    and (existing.get("trigger") or {}).get("kind")
                    == (trigger or {}).get("kind")
                )
                if not same:
                    repin_block["outcome"] = {**record, "verdict": "ship"}
                    updated["repin"] = repin_block
                    db.update_item(item.id, expected_version=current.version,
                                   spec=updated, actor=actor)
                if gate is not None:
                    db.resolve_gate(
                        gate.id,
                        GateStatus.APPROVED,
                        actor=actor,
                        note=note,
                        next_item_status=ItemStatus.QUEUED,
                        details={
                            "recommendation": "ship",
                            "repin": {**block, "outcome": record},
                        },
                    )
                    report["gates"].append({"gate_id": gate.id, "decision": "approved"})
        elif outcome.verdict == "retire":
            retire(item, outcome.code or repin.NO_MEASURABLE_IMPROVEMENT,
                   outcome.detail or note, trigger, "retired")
        elif outcome.verdict == "authorize":
            needed = repin.authorization_needed(db, item)
            gate = (
                repin.route_security_to_resolver(db, item, needed[0], needed[1], actor=actor)
                if needed is not None and apply
                else None
            )
            disposition(item, "authorize", code=outcome.code, note=note,
                        gate=gate.id if gate is not None else "")
        else:
            disposition(item, "incomplete", code=outcome.code, detail=outcome.detail)
    return report
