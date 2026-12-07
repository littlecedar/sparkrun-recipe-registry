"""Pull-based priority-weighted scheduler and deterministic gate enforcer.

Implements the owner's scheduling policy:
1. Priority-model tier ascending (lower ``priority_tier`` runs first).
2. Unblocking weight ascending: ``weight = estimate_h - sum(estimate_h of
   transitively blocked non-terminal items)``.
3. Dynamic pull-based placement from one unified queue — a free slot pulls the
   next eligible item whose ``node_cost`` fits available unfenced/unleased nodes,
   eliminating static-slice node stranding.
4. Fair queue order: within a tier and weight, the item that entered ``queued``
   earliest runs first (``updated_at``), so an item that loops through stages and
   re-queues cannot keep jumping ahead of an item that has waited longer.
5. Support turns run in a bounded slot set (``support_max_runs`` + one overflow
   turn once a support item has waited past ``support_starvation_s``), so one long
   turn cannot starve the queue behind it.
6. Strict gate enforcement: items with any ``pending`` or ``deferred`` gate are
   never scheduled.
7. Unhandled exception catch-all: any unexpected exception pauses the item cleanly
   and opens an ``unknown_exception`` gate with full diagnostic context.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
import time
import traceback
from typing import Any, Callable

from autofactory import gates
from autofactory.db import FactoryDB
from autofactory.leases import LeaseManager
from autofactory.limits import MAX_LIMIT, EffectiveLimits, LimitsStore
from autofactory.models import (
    SUPPORT_DISPATCH_STAGES,
    GateStatus,
    GateType,
    Item,
    ItemStatus,
    Stage,
    Track,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)


REQUIRED_PIPELINE_STAGES: tuple[Stage, ...] = (
    Stage.FIT_ASSESSMENT,
    Stage.PRE_PRODUCTION,
    Stage.PERFORMANCE_ASSESSMENT,
    Stage.INCLUSION_ASSESSMENT,
)

PRODUCTION_DISPATCH_STAGES: tuple[Stage, ...] = REQUIRED_PIPELINE_STAGES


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
    support_dispatched: tuple[str, ...] = ()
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


def _rank_track(
    db: FactoryDB,
    track: Track,
    stages: tuple[Stage, ...],
    *,
    now: float | None = None,
    max_attempts: int | None = None,
) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued items for one track, sorted by owner priority, plus skip reasons."""
    ts = time.time() if now is None else float(now)
    all_items = db.list_items()
    by_id = {it.id: it for it in all_items}

    # Pre-fetch unresolved gates per item.
    unresolved_gate_items: set[str] = set()
    for g in db.list_gates(status=GateStatus.PENDING):
        unresolved_gate_items.add(g.item_id)
    for g in db.list_gates(status=GateStatus.DEFERRED):
        unresolved_gate_items.add(g.item_id)

    # An approved hardware reservation is a scarce, time-sensitive slot: the item
    # holding one goes to the front of its track so the approved window is used.
    reserved_items: set[str] = set()
    for gate in db.list_gates(status=GateStatus.APPROVED):
        details = gate.details if isinstance(gate.details, dict) else {}
        if gate.gate_type is GateType.FAILURE_TRIAGE and isinstance(
            details.get("reservation"), dict
        ):
            reserved_items.add(gate.item_id)

    eligible: list[RankedItem] = []
    skipped: dict[str, str] = {}

    for item in all_items:
        if item.track is not track:
            continue
        if item.status is not ItemStatus.QUEUED:
            continue
        if item.stage not in stages:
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
        # An approved hardware reservation is the owner's decision to spend the
        # attempt, so it also lifts the automatic retry bound.
        if (
            max_attempts is not None
            and item.retry_count >= max_attempts
            and item.id not in reserved_items
        ):
            skipped[item.id] = f"attempts_exhausted:{item.retry_count}/{max_attempts}"
            continue
        eligible.append(compute_item_weight(db, item, items_by_id=by_id))

    eligible.sort(
        key=lambda r: (
            0 if r.item.id in reserved_items else 1,
            r.item.priority_tier,
            r.weight,
            _queue_entry_epoch(r.item),
            r.item.id,
        )
    )
    return eligible, skipped


def _queue_entry_epoch(item: Item) -> float:
    """Epoch the item last became ``queued``; an item that re-queues goes to the back."""
    try:
        return datetime.fromisoformat(item.updated_at.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def active_run_counts(
    db: FactoryDB,
) -> tuple[dict[str, int], dict[str, int], int, int]:
    """Count active work by stage and track: (stages, tracks, total, troubleshooting).

    Triage turns run on the same pool as stage turns, so ``troubleshooting``
    status counts as active work under its stage and track.
    """
    stage_counts: dict[str, int] = {}
    track_counts = {track.value: 0 for track in Track}
    total = 0
    troubleshooting = 0
    for status in (ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING):
        for item in db.list_items(status=status):
            stage_counts[item.stage.value] = stage_counts.get(item.stage.value, 0) + 1
            track_counts[item.track.value] = track_counts.get(item.track.value, 0) + 1
            total += 1
            if status is ItemStatus.TROUBLESHOOTING:
                troubleshooting += 1
    return stage_counts, track_counts, total, troubleshooting


def rank_queued_items(db: FactoryDB, *, now: float | None = None) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued production items sorted by ``(priority_tier, weight, created_at, id)``."""
    return _rank_track(db, Track.PRODUCTION, PRODUCTION_DISPATCH_STAGES, now=now)


def rank_support_items(
    db: FactoryDB, *, now: float | None = None, max_attempts: int | None = None
) -> tuple[list[RankedItem], dict[str, str]]:
    """Return eligible queued support items; the support dispatcher owns their handlers."""
    return _rank_track(
        db, Track.SUPPORT, SUPPORT_DISPATCH_STAGES, now=now, max_attempts=max_attempts
    )


class FactoryScheduler:
    """Deterministic pull-based scheduler coordinating production and support work."""

    def __init__(
        self,
        db: FactoryDB,
        *,
        stage_handlers: dict[Stage, Callable[[Item], Any]] | None = None,
        available_nodes_fn: Callable[[], int] | None = None,
        dispatch_slots_fn: Callable[[], int] | None = None,
        clock: Callable[[], float] = time.time,
        initially_paused: bool = False,
        support_handlers: dict[Stage, Callable[[Item], Any]] | None = None,
        support_slots_fn: Callable[[], int] | None = None,
        support_dispatch: bool = False,
        support_max_runs: int = 1,
        support_starvation_s: float = 900.0,
        support_overflow_runs: int = 1,
        support_max_attempts: int = 3,
        state_path: Path | None = None,
        lease_manager: LeaseManager | None = None,
        limits_store: LimitsStore | None = None,
    ) -> None:
        self._db = db
        self._handlers: dict[Stage, Callable[[Item], Any]] = dict(stage_handlers or {})
        self._support_handlers: dict[Stage, Callable[[Item], Any]] = dict(
            support_handlers or {}
        )
        self._leases = lease_manager
        self._available_nodes_fn = available_nodes_fn
        self._dispatch_slots_fn = dispatch_slots_fn
        self._support_slots_fn = support_slots_fn
        self._clock = clock
        self._paused = initially_paused
        self._support_dispatch = bool(support_dispatch)
        self._support_max_runs = max(1, int(support_max_runs))
        self._support_overflow_runs = max(0, int(support_overflow_runs))
        self._support_max_attempts = max(1, int(support_max_attempts))
        self._support_starvation_s = max(0.0, float(support_starvation_s))
        self._state_path = state_path
        self._limits = limits_store or LimitsStore(
            None, default_max_parallel_runs=MAX_LIMIT
        )
        self._last_skipped: dict[str, str] = {}

    @property
    def state_path(self) -> Path | None:
        return self._state_path

    @property
    def effective_limits(self) -> EffectiveLimits:
        """The caps currently enforced (no file re-read; the tick does that)."""
        return self._limits.effective()

    def limits_report(self) -> dict[str, Any]:
        """Effective limits, live active counts, source, and what a cap is holding."""
        effective = self._limits.refresh()
        stage_counts, track_counts, total, troubleshooting = active_run_counts(self._db)
        cap_skips: dict[str, int] = {}
        for reason in self._last_skipped.values():
            if reason.startswith(("at_stage_limit:", "at_track_limit:")):
                cap_skips[reason] = cap_skips.get(reason, 0) + 1
        zero_caps: list[str] = []
        if effective.max_parallel_runs == 0:
            zero_caps.append("max_parallel_runs")
        zero_caps += [
            f"stage.{key}" for key, cap in sorted(effective.stages.items()) if cap == 0
        ]
        zero_caps += [
            f"track.{key}" for key, cap in sorted(effective.tracks.items()) if cap == 0
        ]
        return {
            "source": self._limits.source(),
            "file": str(self._limits.path) if self._limits.path is not None else None,
            "file_error": self._limits.file_error(),
            "defaults": self._limits.defaults().as_dict(),
            "file_limits": self._limits.file_overrides(),
            "max_parallel_runs": effective.max_parallel_runs,
            "stages": dict(effective.stages),
            "tracks": dict(effective.tracks),
            "counts": {
                "stages": stage_counts,
                "tracks": track_counts,
                "total": total,
                "troubleshooting": troubleshooting,
            },
            "zero_caps": zero_caps,
            "at_limit": cap_skips,
        }

    def update_limits(self, payload: Any, *, actor: str = "operator") -> dict[str, Any]:
        """Validate and persist a limits document, then report the new effective set."""
        overrides = self._limits.write(payload)
        self._db.append_event(
            "scheduler",
            "scheduler",
            "scheduler.limits_updated",
            actor=actor,
            payload={
                "file": str(self._limits.path) if self._limits.path is not None else None,
                "limits": overrides,
            },
        )
        return self.limits_report()

    def persisted_state(self) -> dict[str, Any] | None:
        """Return the last persisted intentional state, or ``None`` on a first run."""
        if self._state_path is None:
            return None
        try:
            raw = self._state_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _persist_state(self, *, actor: str, reason: str) -> None:
        """Write the intentional state atomically; persistence failure never blocks dispatch."""
        if self._state_path is None:
            return
        record = {
            "paused": self._paused,
            "actor": actor,
            "at": utc_now_iso(),
            "reason": reason,
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError:
            LOGGER.exception("could not persist scheduler state to %s", self._state_path)

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def missing_stage_handlers(self) -> tuple[str, ...]:
        return tuple(stage.value for stage in REQUIRED_PIPELINE_STAGES if stage not in self._handlers)

    @property
    def missing_support_handlers(self) -> tuple[str, ...]:
        if not self._support_dispatch:
            return ()
        return tuple(
            stage.value
            for stage in SUPPORT_DISPATCH_STAGES
            if stage not in self._support_handlers
        )

    @property
    def pipeline_ready(self) -> bool:
        return not self.missing_stage_handlers

    @property
    def support_dispatch(self) -> bool:
        return self._support_dispatch

    def pause(self, *, actor: str = "operator", reason: str = "") -> None:
        self._paused = True
        self._db.append_event("scheduler", "scheduler", "scheduler.paused", actor=actor, payload={})
        self._persist_state(actor=actor, reason=reason)

    def resume(self, *, actor: str = "operator", reason: str = "") -> None:
        missing = self.missing_stage_handlers
        if missing:
            raise SchedulerNotReadyError(
                "cannot resume scheduling; missing stage handlers: " + ", ".join(missing)
            )
        self._paused = False
        self._db.append_event("scheduler", "scheduler", "scheduler.resumed", actor=actor, payload={})
        self._persist_state(actor=actor, reason=reason)

    def register_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._handlers[stage] = handler

    def register_support_handler(self, stage: Stage, handler: Callable[[Item], Any]) -> None:
        self._support_handlers[stage] = handler

    def _support_slot_count(self, extra: int = 0) -> int:
        if not self._support_dispatch:
            return 0
        cap = self._support_max_runs + max(0, extra)
        if self._support_slots_fn is not None:
            try:
                free = int(self._support_slots_fn(max(0, extra)))
            except Exception:
                return 0
        else:
            free = cap
        return min(max(0, free), cap)

    def _support_wait_s(self, support_ranked: list[RankedItem], now: float) -> float:
        """Seconds the longest-waiting eligible support item has been queued."""
        if not support_ranked:
            return 0.0
        oldest = min(_queue_entry_epoch(entry.item) for entry in support_ranked)
        return max(0.0, now - oldest)

    @staticmethod
    def _support_boot_pending(item: Item) -> bool:
        if item.stage is not Stage.VERIFYING:
            return False
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        boot = support.get("verification_boot") if isinstance(support, dict) else None
        return isinstance(boot, dict) and bool(str(boot.get("recipe_path") or "").strip())

    def _item_holds_nodes(self, item: Item) -> bool:
        """True when an approved reservation holds the item's nodes."""
        try:
            return any(
                lease.item_id == item.id
                and not lease.permanent
                and lease.window_name.startswith("reservation:")
                and len(lease.node_ids) >= item.node_cost
                for lease in self._db.list_active_leases()
            )
        except Exception:  # noqa: BLE001 - fall back to the free-node probe
            return False

    def materialize_reservation_holds(self, now: float | None = None) -> list[str]:
        """Lease approved reservations that could not get nodes when approved.

        A hold is granted once per approval: the recorded ``reservation_hold``
        marks a window that was already delivered (or is running), so an expired
        hold is reaped and never renewed over the head of the next approval.
        """
        if self._leases is None:
            return []
        ts = self._clock() if now is None else now
        for lease in self._db.list_leases(include_released=False):
            if (
                lease.window_name.startswith("reservation:")
                and lease.expires_at is not None
                and lease.expires_at <= ts
                and not lease.launch_meta
            ):
                try:
                    self._db.release_lease(
                        lease.id, actor="scheduler", reason="reservation hold expired"
                    )
                except Exception:  # noqa: BLE001 - the next attempt retries
                    continue
        held: list[str] = []
        for gate in self._db.list_gates(status=GateStatus.APPROVED):
            details = gate.details if isinstance(gate.details, dict) else {}
            if (
                gate.gate_type is not GateType.FAILURE_TRIAGE
                or not isinstance(details.get("reservation"), dict)
                or isinstance(details.get("reservation_hold"), dict)
            ):
                continue
            item = self._db.get_item(gate.item_id)
            if item is None or item.stage in (Stage.DONE, Stage.RETIRED):
                continue
            try:
                hold = gates.apply_reservation_hold(
                    self._db, self._leases, gate, actor="scheduler"
                )
            except Exception:  # noqa: BLE001 - capacity or proof; keep waiting
                continue
            if hold:
                held.append(item.id)
        return held

    def _support_block_reason(self, item: Item) -> str:
        """A deploy wait or an owner question on the source gate holds the item back."""
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        deploy = support.get("deploy_required") if isinstance(support, dict) else None
        if (
            isinstance(deploy, dict)
            and deploy.get("requested_at")
            and not deploy.get("landed_at")
        ):
            return "deploy_pending"
        delegation = item.spec.get("delegation") if isinstance(item.spec, dict) else None
        gate_id = (
            str(delegation.get("source_gate_id") or "")
            if isinstance(delegation, dict)
            else ""
        )
        if gate_id:
            gate = self._db.get_gate(gate_id)
            if gate is not None and gate.status is GateStatus.PENDING:
                return "source_gate_pending"
        return ""

    def _dispatch_one(
        self,
        kind: Track,
        entry: RankedItem,
        *,
        skipped: dict[str, str],
        errors: list[str],
        dispatched: list[str],
        support_dispatched: list[str],
    ) -> bool:
        item = entry.item
        handlers = self._support_handlers if kind is Track.SUPPORT else self._handlers
        handler = handlers.get(item.stage)
        if handler is None:
            prefix = "no_support_handler" if kind is Track.SUPPORT else "no_handler"
            skipped[item.id] = f"{prefix}:{item.stage.value}"
            return False

        if kind is Track.SUPPORT:
            blocked = self._support_block_reason(item)
            if blocked:
                skipped[item.id] = blocked
                return False

        # Performance Assessment and support boot verification are the only stages
        # whose dispatch depends on free fleet capacity. Everything else is CPU work.
        needs_nodes = (
            kind is Track.PRODUCTION and item.stage is Stage.PERFORMANCE_ASSESSMENT
        ) or (kind is Track.SUPPORT and self._support_boot_pending(item))
        if (
            needs_nodes
            and self._available_nodes_fn is not None
            and not self._item_holds_nodes(item)
        ):
            free_nodes = self._available_nodes_fn()
            if item.node_cost > free_nodes:
                skipped[item.id] = f"insufficient_nodes:need={item.node_cost},free={free_nodes}"
                return False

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
            return False

        dispatched.append(item.id)
        if kind is Track.SUPPORT:
            support_dispatched.append(item.id)
        try:
            handler(running_item)
        except Exception as exc:
            tb = traceback.format_exc()
            errors.append(f"{item.id}: {type(exc).__name__}: {exc}")
            try:
                gates.open_technical_gate(
                    self._db,
                    running_item,
                    GateType.UNKNOWN_EXCEPTION,
                    f"Unhandled {type(exc).__name__} in {item.stage.value}: {exc}",
                    details={
                        "stage": item.stage.value,
                        "exception": type(exc).__name__,
                        "message": str(exc),
                        "traceback": tb[-2000:],
                    },
                    actor="scheduler",
                )
            except Exception:
                pass
        return True

    def _limit_skip(
        self,
        kind: Track,
        item: Item,
        limits: EffectiveLimits,
        *,
        stage_active: dict[str, int],
        track_active: dict[str, int],
        trouble_active: int,
    ) -> str:
        """The recorded skip reason when a live cap blocks this item, else ``""``."""
        stage = item.stage.value
        stage_cap = limits.stage_cap(stage)
        if stage_cap is not None and stage_active.get(stage, 0) >= stage_cap:
            return f"at_stage_limit:{stage}"
        track_cap = limits.track_cap(kind)
        if track_cap is not None and track_active.get(kind.value, 0) >= track_cap:
            return f"at_track_limit:{kind.value}"
        triage_cap = limits.stage_cap("troubleshooting")
        if triage_cap is not None and trouble_active >= triage_cap:
            return "at_stage_limit:troubleshooting"
        return ""

    def tick(self, *, max_dispatches: int = 4) -> SchedulerTickReport:
        """Pull eligible production/support items in priority-weight order and dispatch them."""
        if self._paused:
            self._last_skipped = {}
            return SchedulerTickReport(paused=True)

        now = self._clock()
        limits = self._limits.refresh()
        stage_active, track_active, total_active, trouble_active = active_run_counts(
            self._db
        )
        try:
            self.materialize_reservation_holds(now)
        except Exception:  # noqa: BLE001 - dispatch must not fail on a hold retry
            LOGGER.exception("reservation hold retry failed")
        ranked, skipped = rank_queued_items(self._db, now=now)
        support_ranked: list[RankedItem] = []
        if self._support_dispatch:
            support_ranked, support_skipped = rank_support_items(
                self._db, now=now, max_attempts=self._support_max_attempts
            )
            skipped.update(support_skipped)

        dispatched: list[str] = []
        support_dispatched: list[str] = []
        errors: list[str] = []
        if self._dispatch_slots_fn is not None:
            max_dispatches = min(max_dispatches, max(0, int(self._dispatch_slots_fn())))

        support_wait_s = self._support_wait_s(support_ranked, now)
        starved = bool(support_ranked) and support_wait_s >= self._support_starvation_s
        overflow = self._support_overflow_runs if starved else 0
        support_slots = min(
            self._support_slot_count(overflow),
            self._support_max_runs + overflow,
            max_dispatches,
            len(support_ranked),
        )
        prod_entries = [(Track.PRODUCTION, entry) for entry in ranked]
        sup_entries = [(Track.SUPPORT, entry) for entry in support_ranked]
        if starved:
            # Reserve the support slot first so a production backlog cannot starve it.
            sequence = sup_entries[:support_slots] + prod_entries + sup_entries[support_slots:]
        else:
            sequence = prod_entries + sup_entries

        support_count = 0
        for kind, entry in sequence:
            if len(dispatched) >= max_dispatches:
                break
            if total_active >= limits.max_parallel_runs:
                break
            reason = self._limit_skip(
                kind,
                entry.item,
                limits,
                stage_active=stage_active,
                track_active=track_active,
                trouble_active=trouble_active,
            )
            if reason:
                skipped[entry.item.id] = reason
                continue
            if kind is Track.SUPPORT and support_count >= support_slots:
                continue
            if self._dispatch_one(
                kind,
                entry,
                skipped=skipped,
                errors=errors,
                dispatched=dispatched,
                support_dispatched=support_dispatched,
            ):
                stage = entry.item.stage.value
                stage_active[stage] = stage_active.get(stage, 0) + 1
                track_active[kind.value] = track_active.get(kind.value, 0) + 1
                total_active += 1
                if kind is Track.SUPPORT:
                    support_count += 1

        self._last_skipped = dict(skipped)
        return SchedulerTickReport(
            paused=False,
            dispatched=tuple(dispatched),
            support_dispatched=tuple(support_dispatched),
            skipped_reasons=skipped,
            errors=tuple(errors),
        )
