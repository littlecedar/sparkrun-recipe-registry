"""Fleet lease placement policy, TTL heartbeats, audited fences, and safe expiry.

All lease state lives in SQLite via :class:`FactoryDB`.  Crucially, this module
NEVER calls ``db.expire_leases()`` blindly: expired non-permanent leases remain
held in SQLite (blocking new allocations fail-closed) until all-rank container
reaping and verifying re-probe succeed across every node in the lease.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import FleetConfig, NodeConfig
from .db import FactoryDB
from .fleet import (
    LauncherStopResult,
    ReapResult,
    inspect_remaining_containers,
    reap_and_verify,
    stop_detached_launcher,
)
from .guardrails import GuardrailError, GuardrailProof, prove_waiver
from .models import AutofactoryError, ConfigError, ConflictError, Lease, LeasePurpose, NotFoundError
from .ssh import SSHTransport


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
    ) -> None:
        self._db = db
        self._fleet_config = fleet_config
        self._transport = transport
        self._guardrail_prover = guardrail_prover
        self._reaper = reaper
        self._clock = clock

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
        now = self._clock()
        fenced_nodes: dict[str, Lease] = {}
        for existing in self._db.list_leases(include_released=False):
            if existing.purpose is LeasePurpose.FENCE:
                for nid in existing.node_ids:
                    fenced_nodes[nid] = existing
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

        proof_records = self._validate_memory_risk_and_prove(
            nodes,
            memory_risky=memory_risky,
            window_name=window_name,
            waive_excluded_nodes=waive_excluded_nodes,
        )

        return self._db.create_lease(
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
        def _eligible_candidates() -> list[NodeConfig]:
            held_ids: set[str] = set()
            for existing in self._db.list_leases(include_released=False):
                held_ids.update(existing.node_ids)
            eligible: list[NodeConfig] = []
            for node in self._fleet_config.nodes:
                if pinned_set and node.node_id not in pinned_set:
                    continue
                if node.node_id in held_ids:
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

        candidates = _eligible_candidates()
        if len(candidates) < rank_count:
            if pinned:
                raise ConflictError(
                    f"pinned host(s) unavailable for rank_count={rank_count}: "
                    f"asked {list(pinned)}, free "
                    f"{[n.node_id for n in candidates]}"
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
        now = self._clock()
        with self._db.transaction():
            fresh = _eligible_candidates()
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

            return self._db.create_lease(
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
        return self._db.release_lease(lease_id, actor=actor, reason=reason, forced=False)

    def fence(
        self,
        node_ids: list[str] | tuple[str, ...],
        *,
        workload: str,
        reason: str,
        actor: str,
        lease_id: str | None = None,
    ) -> Lease:
        """Create a permanent production/operator fence recorded in ``fence_audit_log``."""
        nodes = self._resolve_nodes(node_ids)
        clean_workload = workload.strip()
        clean_reason = reason.strip()
        clean_actor = actor.strip()
        if not clean_workload:
            raise ValueError("fence requires a non-empty workload")
        if not clean_reason:
            raise ValueError("fence requires a non-empty reason")
        if not clean_actor:
            raise ValueError("fence requires a non-empty actor")

        return self._db.create_lease(
            holder=clean_actor,
            purpose=LeasePurpose.FENCE,
            node_ids=tuple(n.node_id for n in nodes),
            lease_id=lease_id,
            permanent=True,
            workload=clean_workload,
            reason=clean_reason,
            expires_at=None,
            now=self._clock(),
            actor=clean_actor,
        )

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
        return self._db.release_lease(target_id, actor=actor, reason=reason, forced=force)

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
