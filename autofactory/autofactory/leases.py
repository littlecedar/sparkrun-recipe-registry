"""Fleet lease placement policy, TTL heartbeats, audited fences, and safe expiry.

All lease state lives in SQLite via :class:`FactoryDB`.  Crucially, this module
NEVER calls ``db.expire_leases()`` blindly: expired non-permanent leases remain
held in SQLite (blocking new allocations fail-closed) until all-rank container
reaping and verifying re-probe succeed across every node in the lease.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Mapping

from .active_time import ActiveClock, parse_epoch
from .config import FleetConfig, NodeConfig
from .db import FactoryDB
from .fleet import (
    LauncherStopResult,
    ReapResult,
    inspect_remaining_containers,
    reap_and_verify,
    stop_detached_launcher,
)
from .gaps import gap_has_future_window
from .guardrails import GuardrailError, GuardrailProof, prove_waiver
from .models import (
    ORIGIN_AGENT,
    ORIGIN_OPERATOR,
    ORIGINS,
    AutofactoryError,
    ConfigError,
    ConflictError,
    ItemStatus,
    Lease,
    LeasePurpose,
    NotFoundError,
    Reservation,
    Stage,
)
from .ssh import SSHTransport

LOGGER = logging.getLogger(__name__)


class LeasePolicyError(AutofactoryError):
    """Raised when a requested placement violates fleet fencing or memory-risk policy."""


GuardrailProver = Callable[[NodeConfig, str], GuardrailProof]
LeaseReaper = Callable[[tuple[NodeConfig, ...], Lease], ReapResult]


@dataclass(frozen=True)
class StaleLeaseFailure:
    """An expired lease whose nodes could not be verified clean and remain held."""

    lease: Lease
    reap_result: ReapResult
    reason: str
    foreign_containers: tuple[tuple[str, str], ...] = ()
    launcher_stop: LauncherStopResult | None = None


@dataclass(frozen=True)
class StaleLeaseReapReport:
    """Result of verified crash-recovery cleanup over expired unreleased leases."""

    released: tuple[Lease, ...]
    failed: tuple[StaleLeaseFailure, ...]

    @property
    def all_clean(self) -> bool:
        return not self.failed


def is_memory_risky_shape(rank_count: int, *, memory_risky: bool = False) -> bool:
    """Return True when a placement carries memory-risky head-node exclusion rules."""
    return bool(memory_risky) or rank_count >= 4


def reservation_priority(reservation: Reservation) -> tuple[int, int, str, str]:
    """Total order over reservations and fence requests.

    Operator holds outrank every agent hold. Inside a class the order is node
    count descending, then request time ascending, then id, so the ranking is
    deterministic and never depends on insertion order.
    """
    class_rank = 0 if reservation.origin == ORIGIN_OPERATOR else 1
    return (
        class_rank,
        -reservation.node_count,
        reservation.requested_at,
        reservation.id,
    )


class LeaseManager:
    """Atomic multi-rank lease manager, permanent fence keeper, and safe reaper."""

    def __init__(
        self,
        db: FactoryDB,
        fleet_config: FleetConfig,
        *,
        transport: SSHTransport | None = None,
        guardrail_prover: GuardrailProver | None = None,
        reaper: LeaseReaper | None = None,
        clock: Callable[[], float] = time.time,
        ttl_gate: Callable[[], tuple[bool, str]] | None = None,
    ) -> None:
        self._db = db
        self._fleet_config = fleet_config
        self._transport = transport
        self._guardrail_prover = guardrail_prover
        self._reaper = reaper
        self._clock = clock
        self._ttl_gate = ttl_gate

    def set_ttl_gate(self, gate: Callable[[], tuple[bool, str]] | None) -> None:
        """Install the factory-availability predicate that freezes lease/reservation TTLs."""
        self._ttl_gate = gate

    def _active_eligible(self) -> tuple[bool, str]:
        if self._ttl_gate is None:
            return True, ""
        return self._ttl_gate()

    def _sync_lease_clock(self, lease: Lease, now: float) -> Lease:
        """Apply the factory gate to a just-created lease's fresh TTL clock."""
        eligible, reason = self._active_eligible()
        ActiveClock(self._db).observe(
            "lease",
            lease.id,
            now=now,
            eligible=eligible,
            reason=reason,
        )
        return lease

    @staticmethod
    def _legacy_ttl_budget(anchor: Any, expires_at: float, ts: float) -> float:
        """Original TTL for a pre-ledger row with no clock: never a zero history."""
        started = parse_epoch(anchor)
        expires = float(expires_at)
        if started is not None and expires > started:
            return expires - started
        remaining = expires - ts
        return remaining if remaining > 0.0 else 1.0

    def maintain_ttls(
        self,
        *,
        now: float | None = None,
        eligible: bool | None = None,
        reason: str = "",
    ) -> None:
        """Rebase lease and reservation wall expiries from active-time clocks.

        Must run before any stale-expiry/reap query: a paused, offline, fenced or
        capacity-blocked interval extends every affected expiry instead of expiring
        job-owned holds. Packaged holds count; pending reservations awaiting nodes
        are frozen until fulfilled. A legacy row with no clock row starts a fresh
        TTL at maintenance instead of expiring on pre-deployment wall time.
        """
        ts = self._clock() if now is None else float(now)
        if eligible is None:
            eligible, reason = self._active_eligible()
        clock = ActiveClock(self._db)
        for lease in self._db.list_leases(include_released=False):
            if lease.permanent or lease.purpose is LeasePurpose.FENCE:
                continue
            if lease.expires_at is None:
                continue
            existing = clock.projected("lease", lease.id, now=ts)
            if existing is None:
                budget = self._legacy_ttl_budget(lease.acquired_at, lease.expires_at, ts)
                state = clock.seed_ttl(
                    "lease",
                    lease.id,
                    now=ts,
                    budget_s=budget,
                    eligible=bool(eligible),
                    reason=reason,
                )
            else:
                budget = existing.budget_s
                state = clock.observe(
                    "lease",
                    lease.id,
                    now=ts,
                    eligible=bool(eligible),
                    budget_s=budget,
                    reason=reason,
                )
            remaining = (
                0.0
                if state.budget_s is None
                else max(0.0, float(state.budget_s) - state.accrued_s)
            )
            new_expires = ts + remaining if remaining > 0.0 else ts
            if abs(new_expires - float(lease.expires_at)) > 1e-6:
                self._db.set_lease_expiry(lease.id, new_expires)
        for reservation in self._db.list_reservations():
            if reservation.fence:
                continue
            existing = clock.projected("reservation", reservation.id, now=ts)
            pending = self._reservation_remaining(reservation) > 0
            res_eligible = bool(eligible) and not pending
            res_reason = reason if not eligible else ("awaiting_capacity" if pending else "")
            if existing is None:
                budget = self._legacy_ttl_budget(
                    reservation.requested_at, reservation.expires_at, ts
                )
                state = clock.seed_ttl(
                    "reservation",
                    reservation.id,
                    now=ts,
                    budget_s=budget,
                    eligible=res_eligible,
                    reason=res_reason,
                )
            else:
                budget = existing.budget_s
                state = clock.observe(
                    "reservation",
                    reservation.id,
                    now=ts,
                    eligible=res_eligible,
                    budget_s=budget,
                    reason=res_reason,
                )
            remaining = (
                0.0
                if state.budget_s is None
                else max(0.0, float(state.budget_s) - state.accrued_s)
            )
            new_expires = ts + remaining if remaining > 0.0 else ts
            if abs(new_expires - float(reservation.expires_at)) > 1e-6:
                self._db.set_reservation_expiry(reservation.id, new_expires)

    def _prove_guardrails(self, node: NodeConfig, window_name: str) -> GuardrailProof:
        if self._guardrail_prover is not None:
            return self._guardrail_prover(node, window_name)
        if self._transport is None:
            raise GuardrailError(
                f"{node.node_id}: cannot prove live guardrails without an SSH transport"
            )
        return prove_waiver(node, window_name=window_name, transport=self._transport)

    def _reap_scoped_benchmark_lease(
        self,
        nodes: tuple[NodeConfig, ...],
        lease: Lease,
        *,
        recipe_label: str | None,
        task_id: str | None,
    ) -> ReapResult:
        if self._reaper is not None:
            return self._reaper(nodes, lease)
        if self._transport is None:
            return ReapResult(
                found=(),
                stopped_tasks=(),
                removed=(),
                survivors=(),
                unprobeable_nodes=tuple(n.node_id for n in nodes),
            )
        return reap_and_verify(
            nodes,
            self._transport,
            recipe_label=recipe_label,
            task_id=task_id,
        )

    def _resolve_nodes(self, node_ids: list[str] | tuple[str, ...]) -> tuple[NodeConfig, ...]:
        if not node_ids:
            raise ValueError("at least one node_id is required")
        seen: set[str] = set()
        resolved: list[NodeConfig] = []
        for nid in node_ids:
            if nid in seen:
                raise ValueError(f"duplicate node_id in request: {nid!r}")
            seen.add(nid)
            try:
                resolved.append(self._fleet_config.node_by_id(nid))
            except ConfigError as exc:
                raise NotFoundError(f"unknown fleet node: {nid!r}") from exc
        return tuple(resolved)

    def _validate_memory_risk_and_prove(
        self,
        nodes: tuple[NodeConfig, ...],
        *,
        memory_risky: bool,
        window_name: str,
        waive_excluded_nodes: list[str] | tuple[str, ...],
    ) -> list[dict[str, Any]]:
        if not is_memory_risky_shape(len(nodes), memory_risky=memory_risky):
            return []
        waived_set = set(waive_excluded_nodes)
        proof_records: list[dict[str, Any]] = []
        for node in nodes:
            if not node.memory_risky_exclude:
                continue
            if node.node_id not in waived_set:
                raise LeasePolicyError(
                    f"node {node.node_id} ({node.host}) is excluded from memory-risky "
                    f"placements (ranks={len(nodes)}, memory_risky={memory_risky}); "
                    "declare an explicit waiver window with live guardrail proof to use it"
                )
            proof = self._prove_guardrails(node, window_name)
            proof_records.extend(proof.to_records())
        return proof_records

    def acquire_nodes(
        self,
        node_ids: list[str] | tuple[str, ...],
        *,
        holder: str,
        purpose: LeasePurpose | str,
        ttl_s: float,
        item_id: str | None = None,
        lease_id: str | None = None,
        memory_risky: bool = False,
        window_name: str = "",
        waive_excluded_nodes: list[str] | tuple[str, ...] = (),
        live_containers_by_node: dict[str, list[str] | tuple[str, ...]] | None = None,
        launch_meta: dict[str, Any] | None = None,
        reason: str = "",
        actor: str | None = None,
    ) -> Lease:
        """Atomically acquire an explicit multi-rank lease in one SQLite transaction."""
        purpose_enum = LeasePurpose(purpose)
        if purpose_enum is LeasePurpose.FENCE:
            raise LeasePolicyError("use fence() to create a permanent production fence")
        if ttl_s <= 0.0:
            raise ValueError("ttl_s must be > 0")

        now = self._clock()
        self.fulfill_reservations(now=now, actor=actor or holder)
        self._release_holder_claims(item_id, actor=actor or holder)
        nodes = self._resolve_nodes(node_ids)
        if live_containers_by_node is not None:
            busy = [
                f"{n.node_id} ({', '.join(live_containers_by_node[n.node_id])})"
                for n in nodes
                if live_containers_by_node.get(n.node_id)
            ]
            if busy:
                raise ConflictError(
                    "refusing to lease node(s) with live running containers: " + "; ".join(busy)
                )

        # Reject fenced nodes immediately before running SSH guardrail probes.
        fenced_nodes = {
            nid: lease for lease in self._db.fence_blockers(now) for nid in lease.node_ids
        }
        hit_fences = [
            f"{n.node_id} (fence {fenced_nodes[n.node_id].id}, workload={fenced_nodes[n.node_id].workload!r})"
            for n in nodes
            if n.node_id in fenced_nodes
        ]
        if hit_fences:
            raise ConflictError(
                "cannot lease permanently fenced node(s) (takeover is impossible; unfence first): "
                + "; ".join(hit_fences)
            )

        claim = self._first_pending_claim(
            [n.node_id for n in nodes], now=now, owner_item_id=item_id
        )
        if claim is not None:
            reservation, overlap = claim
            raise ConflictError(
                self._reservation_refusal(
                    reservation, requested=len(nodes), overlap=overlap
                )
            )

        proof_records = self._validate_memory_risk_and_prove(
            nodes,
            memory_risky=memory_risky,
            window_name=window_name,
            waive_excluded_nodes=waive_excluded_nodes,
        )

        lease = self._db.create_lease(
            holder=holder,
            purpose=purpose_enum,
            node_ids=tuple(n.node_id for n in nodes),
            item_id=item_id,
            lease_id=lease_id,
            permanent=False,
            reason=reason,
            window_name=window_name.strip(),
            guardrail_proof=proof_records,
            launch_meta=launch_meta,
            expires_at=now + float(ttl_s),
            now=now,
            actor=actor,
        )
        return self._sync_lease_clock(lease, now)

    def acquire_for_shape(
        self,
        rank_count: int,
        *,
        holder: str,
        purpose: LeasePurpose | str,
        ttl_s: float,
        item_id: str | None = None,
        lease_id: str | None = None,
        memory_risky: bool = False,
        preferred_nodes: list[str] | tuple[str, ...] = (),
        pin_nodes: tuple[str, ...] = (),
        window_name: str = "",
        waive_excluded_nodes: list[str] | tuple[str, ...] = (),
        live_containers_by_node: dict[str, list[str] | tuple[str, ...]] | None = None,
        unhealthy_nodes: set[str] | frozenset[str] = frozenset(),
        excluded_nodes: set[str] | frozenset[str] = frozenset(),
        launch_meta: dict[str, Any] | None = None,
        reason: str = "",
        actor: str | None = None,
    ) -> Lease:
        """Dynamically select ``rank_count`` (``tp * pp``) free nodes and acquire atomically."""
        if rank_count < 1:
            raise ValueError("rank_count must be >= 1")
        purpose_enum = LeasePurpose(purpose)
        if purpose_enum is LeasePurpose.FENCE:
            raise LeasePolicyError("use fence() to create a permanent production fence")
        if ttl_s <= 0.0:
            raise ValueError("ttl_s must be > 0")

        now = self._clock()
        self.fulfill_reservations(now=now, actor=actor or holder)
        self._release_holder_claims(item_id, actor=actor or holder)
        blocked, blocker = self._ordinary_blocked(now=now, owner_item_id=item_id)
        risky = is_memory_risky_shape(rank_count, memory_risky=memory_risky)
        waived_set = set(waive_excluded_nodes)
        preferred_order = {nid: idx for idx, nid in enumerate(preferred_nodes)}
        # A pin is a HARD placement: an A/B pair whose legs run on different hosts
        # would confound the delta with the host.  Never fall back to another node.
        pinned = tuple(pin_nodes)
        pinned_set = set(pinned)
        if pinned and len(pinned) < rank_count:
            raise ValueError(
                f"pin_nodes names {len(pinned)} node(s) but the shape needs {rank_count}"
            )

        # Pre-select candidates to determine whether any waived excluded node needs live proof
        # before opening the SQLite write transaction (never hold a DB lock across SSH).
        def _eligible_candidates(blocked_ids: set[str]) -> list[NodeConfig]:
            held_ids = self._db.held_node_ids(now)
            eligible: list[NodeConfig] = []
            for node in self._fleet_config.nodes:
                if pinned_set and node.node_id not in pinned_set:
                    continue
                if node.node_id in held_ids:
                    continue
                if node.node_id in blocked_ids:
                    continue
                if node.node_id in unhealthy_nodes:
                    continue
                if node.node_id in excluded_nodes:
                    continue
                if live_containers_by_node and live_containers_by_node.get(node.node_id):
                    continue
                if risky and node.memory_risky_exclude and node.node_id not in waived_set:
                    continue
                eligible.append(node)

            # For risky shapes, prefer non-excluded nodes first so waived .30 is used only when needed.
            # For safe shapes, .30 is a normal worker node and is never deprioritized by role.
            eligible.sort(
                key=lambda n: (
                    1 if (risky and n.memory_risky_exclude) else 0,
                    preferred_order.get(n.node_id, len(preferred_order)),
                    n.node_id,
                )
            )
            return eligible

        candidates = _eligible_candidates(blocked)
        if len(candidates) < rank_count:
            if pinned:
                raise ConflictError(
                    f"pinned host(s) unavailable for rank_count={rank_count}: "
                    f"asked {list(pinned)}, free "
                    f"{[n.node_id for n in candidates]}"
                )
            if blocker is not None and blocked:
                raise ConflictError(
                    self._reservation_refusal(
                        blocker, requested=rank_count, overlap=blocked
                    )
                )
            raise ConflictError(
                f"insufficient free nodes for shape rank_count={rank_count} "
                f"(available={len(candidates)}: {[n.node_id for n in candidates]})"
            )
        chosen = tuple(candidates[:rank_count])
        proof_records = self._validate_memory_risk_and_prove(
            chosen,
            memory_risky=memory_risky,
            window_name=window_name,
            waive_excluded_nodes=waive_excluded_nodes,
        )

        # Perform final check + atomic multi-rank insert inside one BEGIN IMMEDIATE transaction.
        with self._db.transaction():
            self._release_holder_claims(item_id, actor=actor or holder)
            fresh_blocked, fresh_blocker = self._ordinary_blocked(
                now=now, owner_item_id=item_id
            )
            fresh = _eligible_candidates(fresh_blocked)
            chosen_ids = tuple(n.node_id for n in chosen)
            fresh_ids = {n.node_id for n in fresh}
            if not set(chosen_ids).issubset(fresh_ids):
                # Re-pick if a concurrent caller took one of our non-excluded picks.
                if len(fresh) < rank_count:
                    if pinned:
                        raise ConflictError(
                            f"pinned host(s) taken by a concurrent lease: "
                            f"asked {list(pinned)}, free {[n.node_id for n in fresh]}"
                        )
                    if fresh_blocker is not None and fresh_blocked:
                        raise ConflictError(
                            self._reservation_refusal(
                                fresh_blocker, requested=rank_count, overlap=fresh_blocked
                            )
                        )
                    raise ConflictError(
                        f"insufficient free nodes for shape rank_count={rank_count} "
                        f"(available={len(fresh)})"
                    )
                repicked = tuple(fresh[:rank_count])
                if any(
                    risky and n.memory_risky_exclude and n.node_id not in chosen_ids
                    for n in repicked
                ):
                    raise ConflictError(
                        "concurrent lease change requires re-proving memory-risky guardrails"
                    )
                chosen_ids = tuple(n.node_id for n in repicked)

            lease = self._db.create_lease(
                holder=holder,
                purpose=purpose_enum,
                node_ids=chosen_ids,
                item_id=item_id,
                lease_id=lease_id,
                permanent=False,
                reason=reason,
                window_name=window_name.strip(),
                guardrail_proof=proof_records,
                launch_meta=launch_meta,
                expires_at=now + float(ttl_s),
                now=now,
                actor=actor,
            )
            return self._sync_lease_clock(lease, now)

    # ---- reservations: a total-order queue above ordinary dispatch ----

    def _held_nodes(self) -> set[str]:
        """Nodes no lease releases now, including fences and expired-unreaped holds."""
        return self._db.held_node_ids(self._clock())

    def _reservation_leases(self, reservation: Reservation) -> list[Lease]:
        leases: list[Lease] = []
        for lease_id in reservation.lease_ids:
            lease = self._db.get_lease(lease_id)
            if lease is not None and not lease.released_at:
                leases.append(lease)
        return leases

    def _reservation_held(self, reservation: Reservation) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                nid
                for lease in self._reservation_leases(reservation)
                for nid in lease.node_ids
            )
        )

    def _reservation_remaining(self, reservation: Reservation) -> int:
        return max(0, reservation.node_count - len(self._reservation_held(reservation)))

    def _ranked_pending(self, *, now: float | None = None) -> list[Reservation]:
        ts = self._clock() if now is None else float(now)
        pending = [
            reservation
            for reservation in self._db.list_reservations()
            if (reservation.fence or reservation.expires_at > ts)
            and self._reservation_remaining(reservation) > 0
        ]
        pending.sort(key=reservation_priority)
        return pending

    def pending_reservations(self, *, now: float | None = None) -> list[Reservation]:
        """Reservations still waiting for nodes, in the order they will be served."""
        return self._ranked_pending(now=now)

    def waiting_on(self, reservation: Reservation) -> tuple[str, ...]:
        """Nodes the reservation still needs, for the queue and refusal messages."""
        held_by_self = set(self._reservation_held(reservation))
        if reservation.node_ids:
            return tuple(nid for nid in reservation.node_ids if nid not in held_by_self)
        risky = is_memory_risky_shape(
            reservation.node_count, memory_risky=reservation.memory_risky
        )
        return tuple(
            node.node_id
            for node in self._fleet_config.nodes
            if node.node_id not in held_by_self
            and not (risky and node.memory_risky_exclude)
        )

    def blocking_nodes(self, reservation: Reservation) -> list[str]:
        """The held nodes keeping a pending reservation from its full node set."""
        held = self._held_nodes()
        return [nid for nid in self.waiting_on(reservation) if nid in held]

    def blocked_reason(self, reservation: Reservation) -> str:
        """Bounded ``blocked-by:<node>:<holder>`` pairs for a waiting hold."""
        if self._reservation_remaining(reservation) <= 0:
            return ""
        blockers = self.blocking_nodes(reservation)
        if not blockers:
            return "insufficient-free-nodes"
        holders: dict[str, str] = {}
        for lease in self._db.list_leases(include_released=False):
            for nid in lease.node_ids:
                holders.setdefault(nid, lease.holder)
        return ", ".join(
            f"blocked-by:{nid}:{holders.get(nid, 'lease')}" for nid in blockers[:4]
        )

    def _reservation_refusal(
        self,
        reservation: Reservation,
        *,
        requested: int,
        overlap: set[str] | frozenset[str] = frozenset(),
    ) -> str:
        remaining = self._reservation_remaining(reservation)
        parts = [
            f"reservation {reservation.id} (holder={reservation.holder!r}, "
            f"{reservation.node_count} node(s), {remaining} still needed)"
        ]
        if reservation.holder_item_id:
            parts.append(f"held for item {reservation.holder_item_id}")
        if overlap:
            parts.append("has priority on " + ", ".join(sorted(overlap)))
        parts.append("is waiting on " + (", ".join(self.waiting_on(reservation)) or "no free node"))
        parts.append(f"refusing a {requested}-node allocation until it is satisfied")
        return "; ".join(parts)

    def _shape_claim_nodes(self, reservation: Reservation, free: set[str]) -> set[str]:
        """Free nodes a shape reservation can still use, plus the nodes it already holds."""
        risky = is_memory_risky_shape(
            reservation.node_count, memory_risky=reservation.memory_risky
        )
        usable = {
            nid
            for nid in free
            if not (
                risky and self._fleet_config.node_by_id(nid).memory_risky_exclude
            )
        }
        return usable | set(self._reservation_held(reservation))

    def _first_pending_claim(
        self,
        node_ids: list[str] | tuple[str, ...],
        *,
        now: float | None = None,
        owner_item_id: str | None = None,
    ) -> tuple[Reservation, set[str]] | None:
        """The highest-ranked pending reservation with a claim on any requested node.

        A reservation held for ``owner_item_id`` never blocks that item itself.
        """
        requested = set(node_ids)
        held = self._held_nodes()
        free = {node.node_id for node in self._fleet_config.nodes if node.node_id not in held}
        for reservation in self._ranked_pending(now=now):
            if reservation.holder_item_id and reservation.holder_item_id == owner_item_id:
                continue
            if reservation.node_ids:
                overlap = requested.intersection(reservation.node_ids)
            else:
                overlap = requested.intersection(self._shape_claim_nodes(reservation, free))
            if overlap:
                return reservation, overlap
        return None

    def _ordinary_blocked(
        self, *, now: float | None = None, owner_item_id: str | None = None
    ) -> tuple[set[str], Reservation | None]:
        """Free nodes pending reservations still claim, and the highest-ranked claimant.

        A reservation held for ``owner_item_id`` is not a block for that item.
        """
        held = self._held_nodes()
        free = {node.node_id for node in self._fleet_config.nodes if node.node_id not in held}
        blocked: set[str] = set()
        top: Reservation | None = None
        for reservation in self._ranked_pending(now=now):
            if reservation.holder_item_id and reservation.holder_item_id == owner_item_id:
                continue
            if top is None:
                top = reservation
            if reservation.node_ids:
                blocked.update(nid for nid in reservation.node_ids if nid not in held)
            else:
                blocked.update(self._shape_claim_nodes(reservation, free))
        return blocked, top

    def _release_holder_claims(self, item_id: str | None, *, actor: str) -> list[str]:
        """Release the holds an item's own reservations took, so its lease may adopt them."""
        if not item_id:
            return []
        released: list[str] = []
        for reservation in self._db.list_reservations():
            if reservation.holder_item_id != item_id:
                continue
            for lease in self._reservation_leases(reservation):
                if lease.launch_meta:
                    continue
                try:
                    self._db.release_lease(
                        lease.id,
                        actor=actor,
                        reason=f"adopted by holder item {item_id}",
                    )
                except Exception:  # noqa: BLE001 - the next fulfilment retries
                    continue
                released.append(lease.id)
        return released

    def reserve(
        self,
        node_ids: list[str] | tuple[str, ...] = (),
        *,
        holder: str,
        reason: str = "",
        ttl_s: float,
        purpose: LeasePurpose | str = LeasePurpose.MANUAL,
        tp: int = 1,
        node_cost: int | None = None,
        count: int = 1,
        memory_risky: bool = False,
        window_name: str = "",
        item_id: str | None = None,
        holder_item_id: str | None = None,
        actor: str | None = None,
        origin: str = ORIGIN_AGENT,
        workload_spec: Mapping[str, Any] | None = None,
    ) -> Reservation:
        """Queue a reservation; it takes its full node set or nothing, never preempts.

        Operator holds rank before every agent hold. Inside a class the order is
        ``node_count`` descending then ``requested_at`` ascending, with the id as
        the final tie-break, so equal holds never depend on insertion order. A
        reservation takes only nodes no earlier pending hold still needs.
        """
        clean_origin = origin.strip()
        if clean_origin not in ORIGINS:
            raise ValueError(f"reservation origin must be one of {sorted(ORIGINS)}")
        purpose_enum = LeasePurpose(purpose)
        if purpose_enum is LeasePurpose.FENCE:
            raise LeasePolicyError("use fence() to create a permanent production fence")
        if ttl_s <= 0.0:
            raise ValueError("ttl_s must be > 0")
        now = self._clock()
        explicit = list(dict.fromkeys(node_ids))
        if explicit:
            nodes = self._resolve_nodes(explicit)
            # A fenced node may be reserved only while a gap is scheduled for
            # its fence; that booking is how the job gets to run at open.
            scheduled_fences = {
                gap.fence_lease_id
                for gap in self._db.list_gaps(include_cancelled=False)
                if gap_has_future_window(gap, now)
            }
            blockers = {
                nid: lease
                for lease in self._db.fence_blockers(now)
                if lease.id not in scheduled_fences
                for nid in lease.node_ids
            }
            fenced = [
                f"{node.node_id} (fence {blockers[node.node_id].id}, "
                f"workload={blockers[node.node_id].workload!r})"
                for node in nodes
                if node.node_id in blockers
            ]
            if fenced:
                raise ConflictError(
                    "cannot reserve permanently fenced node(s) without a scheduled "
                    "gap (takeover is impossible; unfence first): " + "; ".join(fenced)
                )
            if len(nodes) >= 4 or memory_risky:
                protected = [n.node_id for n in nodes if n.memory_risky_exclude]
                if protected:
                    raise LeasePolicyError(
                        "reservation names memory-risky-protected node(s) "
                        + ", ".join(protected)
                        + "; automatic placement keeps that shape off them"
                    )
            node_cost = len(nodes)
            count = 1
        elif node_cost is None:
            raise ValueError("a reservation needs node_ids or node_cost")
        elif int(node_cost) < 1 or int(count) < 1:
            raise ValueError("reservation node_cost and count must be >= 1")

        reservation = self._db.create_reservation(
            holder=holder,
            reason=reason,
            expires_at=now + float(ttl_s),
            node_ids=explicit,
            tp=int(tp),
            node_cost=int(node_cost),
            count=int(count),
            memory_risky=memory_risky,
            window_name=window_name.strip(),
            purpose=purpose_enum,
            item_id=item_id,
            holder_item_id=holder_item_id,
            now=now,
            actor=actor or holder,
            origin=clean_origin,
            workload_spec=workload_spec,
        )
        self.fulfill_reservations(now=now, actor=actor or holder)
        return self._db.get_reservation(reservation.id) or reservation

    def fulfill_reservations(
        self, *, now: float | None = None, actor: str = "reservation"
    ) -> list[str]:
        """Give every pending hold its full node set, in rank order, or nothing.

        A hold takes only nodes no earlier pending hold still needs and never
        evicts a lease, a stage or a container. A queued fence becomes the
        permanent fence the moment all of its nodes are free.
        """
        ts = self._clock() if now is None else float(now)
        self.expire_reservations(now=ts, actor=actor)
        leased: list[str] = []
        if not self._ranked_pending(now=ts):
            return leased
        with self._db.transaction():
            claimed: set[str] = set()
            for reservation in self._ranked_pending(now=ts):
                remaining = self._reservation_remaining(reservation)
                if remaining <= 0:
                    continue
                held = self._held_nodes()
                free = {
                    node.node_id
                    for node in self._fleet_config.nodes
                    if node.node_id not in held
                }
                if reservation.node_ids:
                    claim = set(reservation.node_ids)
                    candidates = [
                        nid
                        for nid in reservation.node_ids
                        if nid not in held and nid not in claimed
                    ]
                else:
                    risky = is_memory_risky_shape(
                        reservation.node_count, memory_risky=reservation.memory_risky
                    )
                    eligible = [
                        node.node_id
                        for node in self._fleet_config.nodes
                        if node.node_id in free
                        and not (risky and node.memory_risky_exclude)
                    ]
                    claim = set(eligible)
                    candidates = [nid for nid in eligible if nid not in claimed]
                if len(candidates) < remaining:
                    # A lower-ranked hold may not take nodes this one still needs.
                    claimed |= claim
                    reason = self.blocked_reason(reservation)
                    if reason != reservation.blocked_reason:
                        self._db.set_reservation_blocked_reason(reservation.id, reason)
                    continue
                chosen = tuple(candidates[:remaining])
                try:
                    if reservation.fence:
                        lease = self._db.create_lease(
                            holder=reservation.holder,
                            purpose=LeasePurpose.FENCE,
                            node_ids=chosen,
                            permanent=True,
                            workload=reservation.workload,
                            workload_spec=reservation.workload_spec or None,
                            reason=reservation.reason,
                            expires_at=None,
                            now=ts,
                            actor=actor,
                            origin=reservation.origin,
                        )
                    else:
                        lease = self._db.create_lease(
                            holder=reservation.holder,
                            purpose=reservation.purpose,
                            node_ids=chosen,
                            item_id=reservation.item_id,
                            permanent=False,
                            reason=f"reservation {reservation.id}: {reservation.reason}"[:300]
                            if reservation.reason
                            else f"reservation {reservation.id}",
                            window_name=reservation.window_name,
                            workload_spec=reservation.workload_spec or None,
                            expires_at=max(ts + 1.0, reservation.expires_at),
                            now=ts,
                            actor=actor,
                            origin=reservation.origin,
                        )
                except ConflictError:
                    # A concurrent or stale hold consumed the pick; the next pass retries.
                    continue
                if not reservation.fence:
                    self._sync_lease_clock(lease, ts)
                self._db.attach_reservation_lease(reservation.id, lease.id, actor=actor)
                if not reservation.fence:
                    # Capacity is no longer blocking: resume the reservation's
                    # active TTL clock now, without crediting the pending gap.
                    eligible, gate_reason = self._active_eligible()
                    ActiveClock(self._db).observe(
                        "reservation",
                        reservation.id,
                        now=ts,
                        eligible=eligible,
                        reason=gate_reason or "fulfilled",
                    )
                if reservation.fence:
                    # The permanent fence is the durable record; the request is done.
                    self._db.release_reservation(
                        reservation.id, actor=actor, reason="fenced"
                    )
                elif reservation.blocked_reason:
                    self._db.set_reservation_blocked_reason(reservation.id, "")
                leased.append(reservation.id)
        return leased

    def expire_reservations(
        self, *, now: float | None = None, actor: str = "reservation"
    ) -> list[str]:
        """Release a pending hold at TTL expiry; never release a lease a boot holds."""
        ts = self._clock() if now is None else float(now)
        self.maintain_ttls(now=ts)
        expired: list[str] = []
        for reservation in self._db.list_reservations():
            if reservation.fence:
                # A fence request is permanent until it applies or is removed.
                continue
            reason = ""
            if reservation.holder_item_id:
                holder = self._db.get_item(reservation.holder_item_id)
                if (
                    holder is None
                    or holder.stage in (Stage.DONE, Stage.RETIRED)
                    or holder.status is ItemStatus.PARKED
                ):
                    reason = "holder item finished"
            if not reason and reservation.expires_at <= ts:
                reason = "expired"
            if not reason:
                continue
            released = 0
            kept = 0
            for lease in self._reservation_leases(reservation):
                if lease.launch_meta:
                    kept += 1
                    continue
                try:
                    self._db.release_lease(
                        lease.id,
                        actor=actor,
                        reason=f"reservation {reservation.id} {reason}",
                    )
                except Exception:  # noqa: BLE001 - keep the lease; the next sweep retries
                    kept += 1
                    continue
                released += 1
            try:
                self._db.release_reservation(reservation.id, actor=actor, reason=reason)
            except ConflictError:
                continue
            LOGGER.info(
                "reservation %s (%s, %d node(s)) %s: released %d lease(s)%s",
                reservation.id,
                reservation.holder,
                reservation.node_count,
                reason,
                released,
                f"; kept {kept} boot-held lease(s) for the reaper" if kept else "",
            )
            expired.append(reservation.id)
        return expired

    def heartbeat(
        self,
        lease_id: str,
        *,
        ttl_s: float,
        expected_holder: str | None = None,
    ) -> Lease:
        """Extend a live non-permanent lease by ``ttl_s`` seconds."""
        if ttl_s <= 0.0:
            raise ValueError("ttl_s must be > 0")
        now = self._clock()
        self.maintain_ttls(now=now)
        return self._db.renew_lease(
            lease_id,
            new_expires_at=now + float(ttl_s),
            expected_holder=expected_holder,
            now=now,
        )

    def record_launch(
        self,
        lease_id: str,
        launch_meta: dict[str, Any],
        *,
        actor: str = "executor",
    ) -> Lease:
        """Record scoped launch identity (task id, staged recipe label, stage dir) onto a lease."""
        return self._db.update_lease_launch_meta(lease_id, launch_meta, actor=actor)

    def release(self, lease_id: str, *, actor: str, reason: str) -> Lease:
        """Release a non-fence lease; refuses permanent fences (use :meth:`unfence`)."""
        lease = self._db.get_lease(lease_id)
        if lease is None:
            raise NotFoundError(f"lease not found: {lease_id!r}")
        if lease.purpose is LeasePurpose.FENCE:
            raise LeasePolicyError(
                f"lease {lease_id!r} is a permanent fence; use unfence() instead of release()"
            )
        released = self._db.release_lease(lease_id, actor=actor, reason=reason, forced=False)
        # A queued hold takes the freed nodes now, never before the release.
        self.fulfill_reservations(actor=actor)
        return released

    def fence(
        self,
        node_ids: list[str] | tuple[str, ...],
        *,
        workload: str,
        reason: str,
        actor: str,
        origin: str = ORIGIN_AGENT,
        workload_spec: Mapping[str, Any] | None = None,
    ) -> Lease | Reservation:
        """Queue a permanent production fence and apply it as soon as its nodes are free.

        Returns the fence lease when the nodes were free and the request ranked
        first, otherwise the pending fence request. Never evicts a live lease.
        """
        nodes = self._resolve_nodes(node_ids)
        clean_workload = workload.strip()
        clean_reason = reason.strip()
        clean_actor = actor.strip()
        clean_origin = origin.strip()
        if clean_origin not in ORIGINS:
            raise ValueError(f"fence origin must be one of {sorted(ORIGINS)}")
        if not clean_workload:
            raise ValueError("fence requires a non-empty workload")
        if not clean_reason:
            raise ValueError("fence requires a non-empty reason")
        if not clean_actor:
            raise ValueError("fence requires a non-empty actor")

        request = self._db.create_reservation(
            holder=clean_actor,
            reason=clean_reason,
            expires_at=0.0,
            node_ids=tuple(n.node_id for n in nodes),
            purpose=LeasePurpose.MANUAL,
            fence=True,
            workload=clean_workload,
            workload_spec=workload_spec,
            origin=clean_origin,
            actor=clean_actor,
        )
        self.fulfill_reservations(actor=clean_actor)
        current = self._db.get_reservation(request.id) or request
        applied = [
            lease
            for lease in self._reservation_leases(current)
            if lease.purpose is LeasePurpose.FENCE
        ]
        return applied[0] if applied else current

    def unfence(
        self,
        *,
        actor: str,
        reason: str,
        lease_id: str | None = None,
        node_ids: list[str] | tuple[str, ...] | None = None,
        force: bool = False,
    ) -> Lease:
        """Remove a permanent fence by ID or exact node set, appending to ``fence_audit_log``.

        Removing any fence whose workload starts with ``production`` refuses
        unless ``force=True``.
        """
        if bool(lease_id) == bool(node_ids):
            raise ValueError("unfence requires exactly one of lease_id or node_ids")

        target_id = lease_id
        if node_ids is not None:
            wanted = sorted(set(node_ids))
            fences = [
                lease
                for lease in self._db.list_leases(include_released=False)
                if lease.purpose is LeasePurpose.FENCE
            ]
            exact = [lease for lease in fences if sorted(lease.node_ids) == wanted]
            if not exact:
                present = ", ".join(
                    f"{f.id}:{list(f.node_ids)}" for f in fences
                ) or "none"
                raise NotFoundError(
                    f"no active fence covers exact node set {wanted}; active fences: {present}"
                )
            if len(exact) > 1:
                raise ConflictError(
                    f"multiple fences cover {wanted}; specify lease_id explicitly"
                )
            target_id = exact[0].id
        else:
            existing = self._db.get_lease(target_id or "")
            if existing is None:
                raise NotFoundError(f"fence not found: {target_id!r}")
            if existing.purpose is not LeasePurpose.FENCE:
                raise LeasePolicyError(f"lease {target_id!r} is not a fence")

        assert target_id is not None
        released = self._db.release_lease(target_id, actor=actor, reason=reason, forced=force)
        # The freed nodes may satisfy a queued operator hold on the next look.
        self.fulfill_reservations(actor=actor)
        return released

    def list_fences(self) -> list[Lease]:
        """Return all active permanent fences."""
        return [
            lease
            for lease in self._db.list_leases(include_released=False)
            if lease.purpose is LeasePurpose.FENCE
        ]

    def reap_and_expire_stale_leases(
        self,
        *,
        actor: str = "system",
    ) -> StaleLeaseReapReport:
        """Verify scoped cleanup and node cleanliness BEFORE releasing any lease.

        A lease is a candidate once its hold has ended: its TTL expired, or its
        item left ``running`` (:meth:`FactoryDB.list_reapable_leases`).  Never
        invokes ``db.expire_leases()`` and NEVER auto-reaps foreign or
        operator containers.  Only ``benchmark`` leases carrying a recorded
        launch identity (``remote_recipe_path`` and/or ``sparkrun_task_id``) are
        auto-reaped, strictly scoped to that launch identity.  ``manual``,
        ``build``, and unlaunched leases are checked read-only: they are
        released ONLY when every node is verified probeable with zero remaining
        containers, otherwise they remain held and escalate via
        :class:`StaleLeaseFailure`.
        """
        now = self._clock()
        self.maintain_ttls(now=now)
        candidates = self._db.list_reapable_leases(now=now)
        released: list[Lease] = []
        failed: list[StaleLeaseFailure] = []

        for lease in candidates:
            nodes = tuple(self._fleet_config.node_by_id(nid) for nid in lease.node_ids)
            meta = lease.launch_meta or {}
            recipe_label = str(meta.get("remote_recipe_path") or "").strip() or None
            task_id = str(meta.get("sparkrun_task_id") or "").strip() or None
            remote_stage_dir = str(meta.get("remote_stage_dir") or "").strip() or None
            can_auto_reap = (
                lease.purpose is LeasePurpose.BENCHMARK
                and (recipe_label is not None or task_id is not None)
            )

            launcher_stop: LauncherStopResult | None = None
            foreign_containers: list[tuple[str, str]] = []
            extra_unprobeable: list[str] = []

            if can_auto_reap:
                if remote_stage_dir and self._transport is not None and self._reaper is None:
                    try:
                        launcher_stop = stop_detached_launcher(remote_stage_dir, self._transport)
                    except Exception as exc:
                        launcher_stop = LauncherStopResult(
                            stopped=False,
                            state="unverified",
                            detail=f"launcher stop exception: {exc}",
                        )
                reap_res = self._reap_scoped_benchmark_lease(
                    nodes,
                    lease,
                    recipe_label=recipe_label,
                    task_id=task_id,
                )
                if self._transport is not None and self._reaper is None:
                    remaining, rem_unprobeable = inspect_remaining_containers(
                        nodes, self._transport
                    )
                    own_survivors = set(reap_res.survivors)
                    foreign_containers = [
                        pair for pair in remaining if pair not in own_survivors
                    ]
                    extra_unprobeable = [
                        nid
                        for nid in rem_unprobeable
                        if nid not in reap_res.unprobeable_nodes
                    ]
            else:
                if self._transport is None:
                    reap_res = ReapResult(
                        found=(),
                        stopped_tasks=(),
                        removed=(),
                        survivors=(),
                        unprobeable_nodes=tuple(n.node_id for n in nodes),
                    )
                else:
                    remaining, unprobeable = inspect_remaining_containers(
                        nodes, self._transport
                    )
                    foreign_containers = remaining
                    reap_res = ReapResult(
                        found=(),
                        stopped_tasks=(),
                        removed=(),
                        survivors=(),
                        unprobeable_nodes=tuple(unprobeable),
                    )

            all_unprobeable = tuple(
                dict.fromkeys([*reap_res.unprobeable_nodes, *extra_unprobeable])
            )
            launcher_ok = launcher_stop is None or launcher_stop.stopped
            verified_clean = (
                reap_res.clean
                and launcher_ok
                and not foreign_containers
                and not all_unprobeable
            )

            if verified_clean:
                ended_by = (
                    "expired"
                    if lease.expires_at is not None and lease.expires_at <= now
                    else "item-inactive"
                )
                release_reason = (
                    f"{ended_by}-reaped" if can_auto_reap else f"{ended_by}-verified-clean"
                )
                done = self._db.release_lease(
                    lease.id,
                    actor=actor,
                    reason=release_reason,
                )
                released.append(done)
            else:
                parts: list[str] = []
                if not can_auto_reap:
                    if lease.purpose is LeasePurpose.BENCHMARK:
                        parts.append("unlaunched benchmark lease (no recorded launch identity; not auto-reaped)")
                    else:
                        parts.append(f"{lease.purpose.value} lease not auto-reaped")
                if launcher_stop is not None and not launcher_stop.stopped:
                    parts.append(
                        f"launcher_stop={launcher_stop.state}"
                        + (f" ({launcher_stop.detail})" if launcher_stop.detail else "")
                    )
                if reap_res.survivors:
                    parts.append(
                        "survivors="
                        + ",".join(f"{nid}:{ctn}" for nid, ctn in reap_res.survivors)
                    )
                if foreign_containers:
                    parts.append(
                        "foreign_containers="
                        + ",".join(f"{nid}:{ctn}" for nid, ctn in foreign_containers)
                    )
                if all_unprobeable:
                    parts.append("unprobeable=" + ",".join(all_unprobeable))
                if reap_res.claim_reconciliation is not None and not reap_res.claim_reconciliation.ok:
                    if reap_res.claim_reconciliation.error:
                        parts.append(f"claim_error={reap_res.claim_reconciliation.error}")
                    elif reap_res.claim_reconciliation.blocking_claims:
                        bc = ",".join(
                            f"{c.owner}:{c.resource}({c.state})"
                            for c in reap_res.claim_reconciliation.blocking_claims
                        )
                        parts.append(f"blocking_claims={bc}")
                failed_stops = [sr for sr in reap_res.stop_results if not sr.ok]
                if failed_stops:
                    parts.append(
                        "stop_failed="
                        + ",".join(
                            f"{sr.task_id}(rc={sr.returncode}:{sr.detail})"
                            for sr in failed_stops
                        )
                    )
                failed.append(
                    StaleLeaseFailure(
                        lease=lease,
                        reap_result=reap_res,
                        reason="; ".join(parts) or "reap verification failed",
                        foreign_containers=tuple(foreign_containers),
                        launcher_stop=launcher_stop,
                    )
                )

        return StaleLeaseReapReport(released=tuple(released), failed=tuple(failed))
