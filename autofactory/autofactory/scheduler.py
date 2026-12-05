"""Pull-based priority-weighted scheduler and deterministic gate enforcer.

Implements the owner's scheduling policy:
1. Priority-model tier ascending (lower ``priority_tier`` runs first).
2. Unblocking weight ascending: ``weight = estimate_h - sum(estimate_h of
   transitively blocked non-terminal items)``.
3. Dynamic pull-based placement from one unified queue — a free slot pulls the
   next eligible item whose ``node_cost`` fits available unfenced/unleased nodes,
   eliminating static-slice node stranding.
4. Strict gate enforcement: items with any ``pending`` or ``deferred`` gate are
   never scheduled.
5. Unhandled exception catch-all: any unexpected exception pauses the item cleanly
   and opens an ``unknown_exception`` gate with full diagnostic context.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import time
import traceback
from typing import Any, Callable

from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    Item,
    ItemStatus,
    Stage,
    Track,
)


REQUIRED_PIPELINE_STAGES: tuple[Stage, ...] = (
    Stage.FIT_ASSESSMENT,
    Stage.PRE_PRODUCTION,
    Stage.PERFORMANCE_ASSESSMENT,
    Stage.INCLUSION_ASSESSMENT,
)


class SchedulerNotReadyError(ValueError):
    """Raised when scheduling is resumed without every lifecycle handler."""


@dataclass(frozen=True)
class RankedItem:
    item: Item
    weight: float
    transitively_blocked_ids: tuple[str, ...]
    transitively_blocked_hours: float


@dataclass(frozen=True)
class SchedulerTickReport:
    paused: bool
    dispatched: tuple[str, ...] = ()
    skipped_reasons: dict[str, str] = field(default_factory=dict)
    errors: tuple[str, ...] = ()


def compute_item_weight(db: FactoryDB, item: Item, *, items_by_id: dict[str, Item] | None = None) -> RankedItem:
    """Compute owner priority weight: ``estimate_h - sum(transitively blocked estimate_h)``."""
    blocked_ids = db.get_transitively_blocked(item.id)
    blocked_hours = 0.0
    active_blocked: list[str] = []
    for bid in blocked_ids:
        b_item = items_by_id.get(bid) if items_by_id is not None else db.get_item(bid)
        if b_item is None or b_item.stage in (Stage.DONE, Stage.RETIRED):
            continue
        active_blocked.append(bid)
        blocked_hours += float(b_item.estimate_h)
    weight = float(item.estimate_h) - blocked_hours
    return RankedItem(
        item=item,
        weight=weight,
        transitively_blocked_ids=tuple(active_blocked),
        transitively_blocked_hours=blocked_hours,
    )


def rank_queued_items(db: FactoryDB, *, now: float | None = None) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued items sorted by ``(priority_tier, weight, created_at, id)`` plus skip reasons."""
    ts = time.time() if now is None else float(now)
    all_items = db.list_items()
    by_id = {it.id: it for it in all_items}

    # Pre-fetch unresolved gates per item.
    unresolved_gate_items: set[str] = set()
    for g in db.list_gates(status=GateStatus.PENDING):
        unresolved_gate_items.add(g.item_id)
    for g in db.list_gates(status=GateStatus.DEFERRED):
        unresolved_gate_items.add(g.item_id)

    eligible: list[RankedItem] = []
    skipped: dict[str, str] = {}

    for item in all_items:
        # Support work is operator-driven; it must never be dispatched to a production handler.
        if item.track is not Track.PRODUCTION:
            continue
        if item.status is not ItemStatus.QUEUED:
            continue
        if item.stage in (Stage.DONE, Stage.RETIRED, Stage.DISCOVERY):
            continue
        if item.id in unresolved_gate_items:
            skipped[item.id] = "unresolved_gate"
            continue
        blockers = db.get_unresolved_blockers(item.id)
        if blockers:
            skipped[item.id] = f"blocked_by:{','.join(b.id for b in blockers)}"
            continue
        if item.next_retry_at and item.next_retry_at > ts:
            skipped[item.id] = f"retry_backoff:{item.next_retry_at - ts:.0f}s"
            continue
        eligible.append(compute_item_weight(db, item, items_by_id=by_id))

    eligible.sort(
        key=lambda r: (
            r.item.priority_tier,
            r.weight,
            r.item.created_at,
            r.item.id,
        )
    )
    return eligible, skipped


class FactoryScheduler:
    """Deterministic pull-based scheduler coordinating all pipeline stages."""

    def __init__(
        self,
        db: FactoryDB,
        *,
        stage_handlers: dict[Stage, Callable[[Item], Any]] | None = None,
        available_nodes_fn: Callable[[], int] | None = None,
        dispatch_slots_fn: Callable[[], int] | None = None,
        clock: Callable[[], float] = time.time,
        initially_paused: bool = False,
    ) -> None:
        self._db = db
        self._handlers: dict[Stage, Callable[[Item], Any]] = dict(stage_handlers or {})
        self._available_nodes_fn = available_nodes_fn
        self._dispatch_slots_fn = dispatch_slots_fn
        self._clock = clock
        self._paused = initially_paused

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def missing_stage_handlers(self) -> tuple[str, ...]:
        return tuple(stage.value for stage in REQUIRED_PIPELINE_STAGES if stage not in self._handlers)

    @property
    def pipeline_ready(self) -> bool:
        return not self.missing_stage_handlers

    def pause(self, *, actor: str = "operator") -> None:
        self._paused = True
        self._db.append_event("scheduler", "scheduler", "scheduler.paused", actor=actor, payload={})

    def resume(self, *, actor: str = "operator") -> None:
        missing = self.missing_stage_handlers
        if missing:
            raise SchedulerNotReadyError(
                "cannot resume scheduling; missing stage handlers: " + ", ".join(missing)
            )
        self._paused = False
        self._db.append_event("scheduler", "scheduler", "scheduler.resumed", actor=actor, payload={})

    def register_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._handlers[stage] = handler

    def tick(self, *, max_dispatches: int = 4) -> SchedulerTickReport:
        """Pull eligible items in priority-weight order and dispatch them dynamically."""
        if self._paused:
            return SchedulerTickReport(paused=True)

        ranked, skipped = rank_queued_items(self._db, now=self._clock())
        dispatched: list[str] = []
        errors: list[str] = []
        if self._dispatch_slots_fn is not None:
            max_dispatches = min(max_dispatches, max(0, int(self._dispatch_slots_fn())))

        for entry in ranked:
            if len(dispatched) >= max_dispatches:
                break
            item = entry.item
            handler = self._handlers.get(item.stage)
            if handler is None:
                skipped[item.id] = f"no_handler:{item.stage.value}"
                continue

            # For Performance Assessment, dynamically skip items larger than currently free nodes
            # so smaller items can still pull into free slots without head-of-line stranding!
            if item.stage is Stage.PERFORMANCE_ASSESSMENT and self._available_nodes_fn is not None:
                free_nodes = self._available_nodes_fn()
                if item.node_cost > free_nodes:
                    skipped[item.id] = f"insufficient_nodes:need={item.node_cost},free={free_nodes}"
                    continue

            # Transition queued -> running transactionally (re-verifies no unresolved gates via DB).
            try:
                running_item = self._db.transition_item(
                    item.id,
                    to_status=ItemStatus.RUNNING,
                    expected_stage=item.stage,
                    expected_status=ItemStatus.QUEUED,
                    expected_version=item.version,
                    actor="scheduler",
                    reason=f"dispatched {item.stage.value} (weight={entry.weight:.2f})",
                )
            except Exception as exc:
                skipped[item.id] = f"dispatch_refused:{type(exc).__name__}"
                continue

            dispatched.append(item.id)
            try:
                handler(running_item)
            except Exception as exc:
                tb = traceback.format_exc()
                errors.append(f"{item.id}: {type(exc).__name__}: {exc}")
                try:
                    self._db.open_gate(
                        item.id,
                        GateType.UNKNOWN_EXCEPTION,
                        summary=f"Unhandled {type(exc).__name__} in {item.stage.value}: {exc}",
                        details={
                            "stage": item.stage.value,
                            "exception": type(exc).__name__,
                            "message": str(exc),
                            "traceback": tb[-2000:],
                        },
                        actor="scheduler",
                        pause_item=True,
                    )
                except Exception:
                    pass

        return SchedulerTickReport(
            paused=False,
            dispatched=tuple(dispatched),
            skipped_reasons=skipped,
            errors=tuple(errors),
        )
