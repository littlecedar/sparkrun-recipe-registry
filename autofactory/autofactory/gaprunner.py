"""The gap lifecycle: stop the protected workload, lift, drain, and start it back.

One sweep per minute drives every booked window through the plan's state
machine.  Opening is evidence-based: the recorded state changes to ``opening``,
every fenced node must answer a live fleet probe, the workload is stopped through
the sanctioned teardown path, the same evidence is re-asserted, and only then does
the fence step aside (``open``).  An unreadable probe is a failed open: the fence
keeps protecting and only an ssh interruption is retried inside the window.

Closing is time-based: the deadline already blocks placement.  State becomes
``closing``; a lease loaned under this gap keeps the workload stopped and the
gap in ``closing`` with one informational audit record, because the serve
staying down while the job drains is the expected outcome of the booking.  When
the nodes clear the workload is started, verified healthy, and the gap returns
to ``idle``.

Every remote call is bounded, every stop names one task/unit/container, and the
database is never written while a transport call is in flight.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path
import shlex
import time
from datetime import datetime, timezone
from typing import Any, Callable

from autofactory.config import NodeConfig
from autofactory.db import FactoryDB
from autofactory.fenceworkload import (
    CUTOVER_GATE_TEXT,
    RecipeGate,
    derive_workload,
    recipe_status,
)
from autofactory.fleet import (
    RECIPE_REF_RE,
    check_port_conflicts,
    find_recipe_containers,
    normalize_bare_task_id,
    probe_node,
    probe_sparkrun_recipe_present,
    reap_and_verify,
    reconcile_dead_claims,
)
from autofactory.gaps import recipe_ref, window_at, window_missed
from autofactory.models import (
    ConflictError,
    Gap,
    GapAuditAction,
    GapState,
    Lease,
    LeasePurpose,
    NotFoundError,
)
from autofactory.registrysync import fence_recipe_ref, recipe_carrying_proof
from autofactory.ssh import SSHTransport

LOGGER = logging.getLogger(__name__)

# A failed start is retried on later sweeps, but never more than this per window.
MAX_START_ATTEMPTS = 5
# A transport interruption (the step never produced an answer) is retried inside
# the live window at growing delay; a refusal of the workload itself is not.
MAX_TRANSPORT_RETRIES = 5
TRANSPORT_RETRY_BASE_S = 60.0
STOP_TIMEOUT_S = 120.0
CHECK_TIMEOUT_S = 30.0
START_TIMEOUT_S = 180.0
HEALTH_ATTEMPTS = 5
HEALTH_RETRY_DELAY_S = 2.0
DETAIL_LIMIT = 300
#: sparkrun's refusal when another owner holds the execution claim.
CLAIM_BUSY_TEXT = "Execution resources are busy"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class StepResult:
    """The outcome of one stop or start, with the evidence that decided it."""

    ok: bool
    detail: str = ""
    # True only when the step never answered: the ssh transport failed (exit
    # 255, timeout), so the window may retry instead of staying dead.
    retryable: bool = False


@dataclass(frozen=True)
class SweepReport:
    """What one reconcile pass did, in the shape a scheduled-task detail reads."""

    opened: tuple[str, ...] = ()
    closed: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    draining: tuple[str, ...] = ()
    missed: tuple[str, ...] = ()

    def detail(self) -> str:
        return (
            f"opened {len(self.opened)}, closed {len(self.closed)}, "
            f"failed {len(self.failed)}, draining {len(self.draining)}, "
            f"missed {len(self.missed)}"
        )


def _fence_nodes(transport: SSHTransport, fence: Lease) -> list[NodeConfig] | None:
    """The fence's nodes, or ``None`` when one is no longer in the fleet config."""
    out: list[NodeConfig] = []
    for node_id in fence.node_ids:
        try:
            out.append(transport.fleet_config.node_by_id(node_id))
        except (KeyError, ValueError):
            return None
    return out


def _fail(reason: str, *, retryable: bool = False) -> StepResult:
    return StepResult(False, reason[:DETAIL_LIMIT], retryable=retryable)


def _recipe_hosts(transport: SSHTransport, fence: Lease) -> list[str]:
    """The fence's own nodes as sparkrun host arguments, in node order."""
    hosts: list[str] = []
    for node_id in fence.node_ids:
        try:
            hosts.append(transport.fleet_config.node_by_id(node_id).host)
        except Exception:  # noqa: BLE001 - a vanished node is caught by _fence_nodes
            continue
    return hosts


def effective_spec(
    transport: SSHTransport, fence: Lease, spec: dict[str, Any]
) -> dict[str, Any]:
    """A recipe record as the commands it stands for, on this fence's own hosts."""
    if not spec.get("recipe"):
        return spec
    return derive_workload(None, spec, hosts=_recipe_hosts(transport, fence))


def _start_gate(
    repo_dir: Path | str | None, fence: Lease, spec: dict[str, Any]
) -> tuple[StepResult | None, Any]:
    """Refuse a recipe start until its approved revision is the tree's, or return it."""
    pending = fence.pending_cutover
    if pending:
        return (
            _fail(
                "cutover-pending: "
                f"{pending.get('recipe')}@{str(pending.get('recipe_revision') or '')[:12]} "
                "is recorded and applies at the next gap start"
            ),
            None,
        )
    if repo_dir is None:
        return _fail("probe-unreadable: no repo_dir configured for the recipe fence"), None
    try:
        return None, recipe_status(repo_dir, spec)
    except RecipeGate as exc:
        return _fail(f"cutover-pending: {CUTOVER_GATE_TEXT}: {exc.detail}"), None
def _registry_gate(transport: SSHTransport, fence: Lease) -> StepResult | None:
    """Refuse a sparkrun start until the head's clone carries the recorded recipe.

    The proof runs on the head, as the start's own ssh user and environment; an
    unreadable head is a refusal, never a pass.
    """
    spec = fence.workload_spec
    if str(spec.get("kind") or "") != "sparkrun":
        return None
    ref = fence_recipe_ref(spec)
    if not ref:
        return None  # a bare task id names no registry recipe
    proof = recipe_carrying_proof(
        transport, ref, str(spec.get("recipe_revision") or "")
    )
    if proof.ok:
        return None
    detail = f"path={proof.path} {proof.detail}" if proof.path else proof.detail
    return _fail(f"registry-gate:{proof.outcome}: {detail}")


def _sparkrun_identity(fence: Lease, spec: dict[str, Any]) -> tuple[str, str] | str:
    """Resolve what a sparkrun fence protects: ``("task", tid)`` or ``("recipe", ref)``.

    The recorded stop/start commands are authoritative — they are the commands
    that actually act on the workload, and ``name`` can drift from them.  A
    ``name`` that is already a bare task id keeps the exact-id path unchanged.
    Returns the refusal message when nothing safe can be resolved.
    """
    if spec.get("recipe"):
        return "recipe", recipe_ref(str(spec["recipe"]))
    name = str(spec.get("name") or "").strip()
    try:
        return "task", normalize_bare_task_id(name)
    except ValueError:
        pass
    refs = set(RECIPE_REF_RE.findall(str(spec.get("stop") or "")))
    refs |= set(RECIPE_REF_RE.findall(str(spec.get("start") or "")))
    if len(refs) > 1:
        return (
            f"fence {fence.id}: stop/start commands name different recipes "
            f"({', '.join(sorted(refs))}); refusing to guess which one to stop"
        )
    if refs:
        return "recipe", refs.pop()
    if RECIPE_REF_RE.fullmatch(name):
        return "recipe", name
    return (
        f"fence {fence.id}: workload name {name!r} is neither a bare task id nor an "
        "@registry/recipe label, and its stop/start commands name no recipe"
    )


def _verify_recipe_stopped(
    transport: SSHTransport,
    nodes: list[NodeConfig],
    spec: dict[str, Any],
    recipe_ref: str,
) -> StepResult:
    """Prove a recipe-labelled serve is gone: no labelled container, no status job."""
    survivors, unprobeable = find_recipe_containers(
        nodes, transport, recipe_ref=recipe_ref, timeout=CHECK_TIMEOUT_S
    )
    if survivors:
        return _fail(f"survivors {', '.join(f'{n}:{c}' for n, c in survivors)}")
    if unprobeable:
        return _fail(f"unprobeable nodes {', '.join(unprobeable)}")
    status = probe_sparkrun_recipe_present(recipe_ref, transport, timeout=CHECK_TIMEOUT_S)
    if not status.ok:
        return _fail("sparkrun recipe state unreadable: " + (status.detail or "no probe"))
    if status.workload_id:
        return _fail(f"sparkrun task {status.workload_id} still runs recipe {recipe_ref}")
    port = spec.get("port")
    if port:
        conflicts = check_port_conflicts(nodes, int(port), transport, timeout=CHECK_TIMEOUT_S)
        if conflicts:
            return _fail(
                "port held by "
                + ", ".join(f"{c.node_id}:{c.holder_kind}" for c in conflicts)
            )
    return StepResult(True, f"sparkrun recipe {recipe_ref} stopped on {len(nodes)} node(s)")


def _container_running(transport: SSHTransport, node: NodeConfig, name: str) -> tuple[bool, str]:
    """Exact-name docker probe: ``(running, detail)``; unreadable fails closed."""
    res = transport.run(
        node,
        f"docker inspect --format '{{{{.State.Running}}}}' {shlex.quote(name)}",
        timeout=CHECK_TIMEOUT_S,
    )
    if res.no_probe:
        return True, f"{node.node_id}: docker probe unreadable ({res.transport_error or 'no probe'})"
    if res.returncode == 0:
        running = res.stdout.strip().lower() == "true"
        return running, "" if not running else f"{node.node_id}: {name} still running"
    if "no such object" in (res.stderr or "").lower():
        return False, ""
    return True, f"{node.node_id}: docker inspect rc={res.returncode}: {res.stderr.strip()[:120]}"


def _unit_active(transport: SSHTransport, node: NodeConfig, unit: str) -> tuple[bool, str]:
    """Exact-unit systemd probe; ``is-active`` rc 3/4 is the proven-gone answer."""
    res = transport.run(
        node,
        f"systemctl is-active --quiet {shlex.quote(unit)}",
        timeout=CHECK_TIMEOUT_S,
    )
    if res.no_probe:
        return True, f"{node.node_id}: systemd probe unreadable ({res.transport_error or 'no probe'})"
    if res.returncode == 0:
        return True, f"{node.node_id}: unit {unit} is active"
    if res.returncode in (3, 4):
        return False, ""
    return True, f"{node.node_id}: systemctl rc={res.returncode}: {res.stderr.strip()[:120]}"


def _recorded_check_present(res: Any) -> bool:
    """A gone-check that exits 0 *and* prints something still reports a holder."""
    return bool(res.ok and res.stdout.strip())


def stop_workload(
    transport: SSHTransport,
    fence: Lease,
    spec: dict[str, Any],
) -> StepResult:
    """Stop the protected workload and prove it, or say why not.

    ``sparkrun`` uses the task-level teardown (stop, reap exact-name survivors on
    every rank, verify none and no task row).  ``container`` and ``systemd`` run
    the recorded stop on each protected node and then verify with both the
    recorded gone-check and an exact-name probe.  A port, when recorded, must be
    free on every node.
    """
    nodes = _fence_nodes(transport, fence)
    if nodes is None:
        return _fail("fence names a node that is not in the fleet config")
    # A recipe record names no commands; derive them on this fence's own hosts.
    # Stopping never waits for the gate: a drifted serve still runs until its
    # window ends, and the gate refuses the next start, not this stop.
    spec = effective_spec(transport, fence, spec)
    kind = str(spec.get("kind") or "")
    name = str(spec.get("name") or "")
    port = spec.get("port")

    if kind == "sparkrun":
        identity = _sparkrun_identity(fence, spec)
        if isinstance(identity, str):
            return _fail(identity)
        mode, value = identity
        head = transport.fleet_config.head_node
        stop = transport.run(head, str(spec["stop"]), timeout=STOP_TIMEOUT_S)
        if stop.no_probe:
            return _fail(
                f"sparkrun stop unreadable: {stop.transport_error or 'no probe'}",
                retryable=True,
            )
        if mode == "recipe":
            return _verify_recipe_stopped(transport, nodes, spec, value)
        reaped = reap_and_verify(
            nodes,
            transport,
            task_id=value,
            reconcile_claims=False,
            port=int(port) if port else None,
            attempts=2,
            timeout=CHECK_TIMEOUT_S,
        )
        status = reaped.task_status
        if reaped.survivors:
            return _fail(f"survivors {', '.join(f'{n}:{c}' for n, c in reaped.survivors)}")
        if reaped.unprobeable_nodes:
            return _fail(f"unprobeable nodes {', '.join(reaped.unprobeable_nodes)}")
        if reaped.port_conflicts:
            return _fail(
                "port held by "
                + ", ".join(f"{c.node_id}:{c.holder_kind}" for c in reaped.port_conflicts)
            )
        if status is None or not status.ok:
            return _fail(
                "sparkrun task state unreadable: "
                + (status.detail if status is not None else "no probe")
            )
        if status.task_present:
            return _fail(f"sparkrun task {value} is still present")
        return StepResult(True, f"sparkrun task {value} stopped")

    for node in nodes:
        stop = transport.run(node, str(spec["stop"]), timeout=STOP_TIMEOUT_S)
        if stop.no_probe:
            return _fail(
                f"{node.node_id}: stop unreadable ({stop.transport_error or 'no probe'})",
                retryable=True,
            )
        if stop.returncode != 0:
            return _fail(f"{node.node_id}: stop rc={stop.returncode}: {stop.stderr.strip()[:120]}")

    for node in nodes:
        check = transport.run(node, str(spec["gone_check"]), timeout=CHECK_TIMEOUT_S)
        if check.no_probe:
            return _fail(f"{node.node_id}: gone check unreadable")
        if _recorded_check_present(check):
            return _fail(f"{node.node_id}: gone check still reports a holder: {check.stdout.strip()[:120]}")
        if kind == "container":
            running, detail = _container_running(transport, node, name)
        else:
            running, detail = _unit_active(transport, node, name)
        if running:
            return _fail(detail)

    if port:
        conflicts = check_port_conflicts(nodes, int(port), transport, timeout=CHECK_TIMEOUT_S)
        if conflicts:
            return _fail(
                "port held by "
                + ", ".join(f"{c.node_id}:{c.holder_kind}" for c in conflicts)
            )
    return StepResult(True, f"{kind} {name} stopped on {len(nodes)} node(s)")


def _healthy(
    transport: SSHTransport,
    nodes: list[NodeConfig],
    command: str,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> StepResult:
    """Run the recorded healthy check on every target, bounded and retried."""
    last = ""
    for attempt in range(1, HEALTH_ATTEMPTS + 1):
        bad: list[str] = []
        for node in nodes:
            res = transport.run(node, command, timeout=CHECK_TIMEOUT_S)
            if res.no_probe or not res.ok:
                bad.append(f"{node.node_id}: rc={res.returncode}")
        if not bad:
            return StepResult(True, f"healthy on {len(nodes)} node(s)")
        last = "; ".join(bad)
        if attempt < HEALTH_ATTEMPTS:
            sleep_fn(HEALTH_RETRY_DELAY_S)
    return _fail(f"health check failed after {HEALTH_ATTEMPTS} attempts: {last}")


def _release_dead_claims(transport: SSHTransport, fence: Lease) -> tuple[bool, str]:
    """Release provably dead sparkrun claims on the head; name what happened.

    A sparkrun process killed while it held its reservation (SIGKILL, or a
    launch cut off with its ssh client) never runs the reservation's
    ``finally``, so the claim outlives it and refuses every later start.  Only
    owners whose every row is provably dead are reconciled; a live or
    unreadable owner is named, never touched.  Returns ``(released_any, note)``.
    """
    nodes = _fence_nodes(transport, fence) or []
    result = reconcile_dead_claims(transport, target_hosts=[node.host for node in nodes])
    if result.error:
        return False, f"; claim reconcile failed: {result.error}"
    if result.reconciled_claims:
        named = ", ".join(
            f"{claim.owner} (pid {claim.pid}, {claim.resource})"
            for claim in result.reconciled_claims
        )
        return True, f"; released dead claim {named}"
    if result.blocking_claims:
        named = ", ".join(
            f"{claim.owner} (pid {claim.pid}, {claim.resource}, {claim.state})"
            for claim in result.blocking_claims
        )
        return False, f"; claim still held by {named}"
    return False, ""


def start_workload(
    transport: SSHTransport,
    fence: Lease,
    spec: dict[str, Any],
    *,
    repo_dir: Path | str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> StepResult:
    """Start the workload, then verify the recorded health evidence.

    A sparkrun serve is launched from the head node; container and systemd
    workloads start on every protected node.  A recipe record is resolved
    against the tree at every start: drift refuses the start with
    ``cutover-pending`` until the operator records and applies a replacement.
    A sparkrun start refused on an execution claim releases only provably dead
    owners and retries once, so a killed process cannot burn the attempt budget.
    """
    nodes = _fence_nodes(transport, fence)
    if nodes is None:
        return _fail("fence names a node that is not in the fleet config")
    receipt = ""
    if spec.get("recipe"):
        gate, state = _start_gate(repo_dir, fence, spec)
        if gate is not None:
            return gate
        spec = effective_spec(transport, fence, spec)
        receipt = f"; recipe={state.path}@{state.revision}"
    kind = str(spec.get("kind") or "")
    targets = [transport.fleet_config.head_node] if kind == "sparkrun" else nodes
    note = ""
    for node in targets:
        res = transport.run(node, str(spec["start"]), timeout=START_TIMEOUT_S)
        if (
            kind == "sparkrun"
            and res.returncode not in (None, 0)
            and CLAIM_BUSY_TEXT in (res.stderr or res.stdout)
        ):
            released, note = _release_dead_claims(transport, fence)
            if released:
                res = transport.run(node, str(spec["start"]), timeout=START_TIMEOUT_S)
        if res.no_probe:
            return _fail(
                f"{node.node_id}: start unreadable ({res.transport_error or 'no probe'}){note}",
                retryable=True,
            )
        if res.returncode != 0:
            return _fail(
                f"{node.node_id}: start rc={res.returncode}: {res.stderr.strip()[:120]}{note}"
            )
    result = _healthy(transport, targets, str(spec["healthy_check"]), sleep_fn=sleep_fn)
    if note:
        result = StepResult(
            result.ok, (result.detail + note)[:DETAIL_LIMIT], retryable=result.retryable
        )
    if result.ok and receipt:
        result = StepResult(True, (result.detail + receipt)[:DETAIL_LIMIT])
    return result


def _active_loans(db: FactoryDB, gap: Gap, now: float) -> list[Lease]:
    """Leases loaned under this gap's current window that are still unreleased."""
    window_start = gap.window_start_at
    out: list[Lease] = []
    seen: set[str] = set()
    for entry in db.list_gap_audit_log(gap_id=gap.id):
        if entry.action is not GapAuditAction.LOAN or not entry.lease_id:
            continue
        if window_start is not None and entry.scheduled_start is not None:
            if entry.scheduled_start < window_start - 1.0:
                continue
        if entry.lease_id in seen:
            continue
        seen.add(entry.lease_id)
        lease = db.get_lease(entry.lease_id)
        if lease is not None and not lease.released_at:
            out.append(lease)
    return out


def _record_drain_once(db: FactoryDB, gap: Gap, loans: list[Lease], now: float) -> None:
    """One informational record per window naming the leases being drained."""
    for entry in db.list_gap_audit_log(gap_id=gap.id):
        if (
            entry.action is GapAuditAction.CLOSING
            and entry.scheduled_start is None
            and entry.detail.startswith("draining ")
        ):
            return
    names = ", ".join(f"{lease.id}({lease.holder})" for lease in loans)
    db.append_gap_audit(
        gap.id,
        GapAuditAction.CLOSING,
        scheduled_start=None,
        scheduled_end=gap.window_end_at,
        observed_at=_iso(now),
        detail=f"draining {len(loans)} lease(s): {names}"[:DETAIL_LIMIT],
    )


def _preopen_fleet_probe(
    db: FactoryDB,
    transport: SSHTransport,
    gap: Gap,
    fence: Lease,
) -> StepResult:
    """Prove every fenced node answers before the fence steps aside.

    The recorded workload evidence cannot tell an empty node from an unreadable
    one, so the open is refused unless a live probe answers on each fenced node.
    Each probe result is persisted (the failing one too) so the fleet board shows
    what decided the open.  Only an ssh interruption is retryable; a docker error
    or an empty/truncated probe is a readable refusal with no in-window retry.  A
    probe that reads the container list and only reports BeeGFS unavailable is a
    readable answer and does not block: the requirement is visibility.
    """
    nodes = _fence_nodes(transport, fence)
    if nodes is None:
        return _fail("fence names a node that is not in the fleet config")
    for node in nodes:
        probe = probe_node(node, transport, timeout=CHECK_TIMEOUT_S)
        db.update_node_probe(
            node.node_id,
            health=probe.health,
            mem_avail_pct=probe.mem_avail_pct,
            beegfs_ok=probe.beegfs_ok,
            running_containers=list(probe.running_containers),
            probed_at=probe.probed_at,
        )
        if probe.health == "unreachable":
            LOGGER.warning(
                "gap %s: fleet probe unreadable on %s: %s; the window stays closed",
                gap.id,
                node.node_id,
                probe.detail,
            )
            return _fail(
                f"fleet probe unreadable on {node.node_id}: {probe.detail}",
                retryable=True,
            )
        if probe.detail.startswith("docker ps failed") or probe.detail.startswith(
            "incomplete probe output"
        ):
            LOGGER.warning(
                "gap %s: fleet probe unreadable on %s: %s; the window stays closed",
                gap.id,
                node.node_id,
                probe.detail,
            )
            return _fail(
                f"fleet probe unreadable on {node.node_id}: {probe.detail}",
                retryable=False,
            )
    return StepResult(True, f"fleet probe answered on {len(nodes)} fenced node(s)")
def _apply_pending_cutover(
    db: FactoryDB, gap: Gap, fence: Lease
) -> tuple[Lease, str]:
    """Rewrite the fence onto its recorded replacement, or leave it untouched.

    Called at both safe instants — after a proven stop and immediately before
    a close's start — so a pin recorded while a gap is open still boots the
    pinned recipe when the window ends.  Returns the fence and an audit note
    naming the recipe the record moved to.
    """
    if not fence.pending_cutover:
        return fence, ""
    updated = db.apply_fence_cutover(
        gap.fence_lease_id, actor="gap-sweep", reason="next gap"
    )
    return updated, f"; cut over to {updated.workload_spec.get('recipe')}"


def _begin_open(
    db: FactoryDB,
    transport: SSHTransport,
    gap: Gap,
    fence: Lease,
    window: tuple[float, float],
    now: float,
) -> str:
    """Record opening, probe the fenced nodes, stop the workload, and open only on the same evidence."""
    start_at, end_at = window
    # A retry of the same window keeps its attempt count; a new window starts
    # the count over.
    prior = gap.start_attempts if gap.window_start_at == start_at else 0
    db.set_gap_state(
        gap.id,
        GapState.OPENING,
        window_start_at=start_at,
        window_end_at=end_at,
        last_error="",
        start_attempts=prior,
        last_retryable=False,
        last_attempt_at=now,
    )
    db.append_gap_audit(
        gap.id,
        GapAuditAction.OPENING,
        scheduled_start=start_at,
        scheduled_end=end_at,
        observed_at=_iso(now),
        detail=f"attempt {prior + 1} of {MAX_TRANSPORT_RETRIES}"
        if prior
        else "",
    )
    outcome = _preopen_fleet_probe(db, transport, gap, fence)
    if outcome.ok:
        outcome = stop_workload(transport, fence, fence.workload_spec)
    if outcome.ok:
        fence, note = _apply_pending_cutover(db, gap, fence)
        if note:
            outcome = StepResult(True, (outcome.detail + note)[:DETAIL_LIMIT])
    if outcome.ok:
        db.set_gap_state(
            gap.id,
            GapState.OPEN,
            window_opened_at=_iso(now),
            last_error="",
        )
        db.append_gap_audit(
            gap.id,
            GapAuditAction.OPENED,
            scheduled_start=start_at,
            scheduled_end=end_at,
            observed_at=_iso(now),
            detail=outcome.detail,
        )
        return "opened"
    attempts = prior + 1
    db.set_gap_state(
        gap.id,
        GapState.FAILED,
        window_start_at=start_at,
        window_end_at=end_at,
        window_opened_at="",
        last_error=outcome.detail,
        start_attempts=attempts,
        last_retryable=outcome.retryable,
        last_attempt_at=now,
    )
    db.append_gap_audit(
        gap.id,
        GapAuditAction.FAILED,
        scheduled_start=start_at,
        scheduled_end=end_at,
        observed_at=_iso(now),
        detail=(
            f"attempt {attempts} of {MAX_TRANSPORT_RETRIES}: "
            + ("transport interruption; will retry in this window: "
               if outcome.retryable
               else "workload refusal; the window stays closed: ")
            + outcome.detail
        )[:DETAIL_LIMIT],
    )
    return "failed"


def _missed(
    db: FactoryDB, gap: Gap, window: tuple[float, float], now: float
) -> str:
    """Record one elapsed window that was never opened, leaving the fence protecting."""
    start_at, end_at = window
    db.set_gap_state(
        gap.id,
        GapState.IDLE,
        window_start_at=start_at,
        window_end_at=end_at,
        window_opened_at="",
        last_error="",
        start_attempts=0,
    )
    db.append_gap_audit(
        gap.id,
        GapAuditAction.MISSED,
        scheduled_start=start_at,
        scheduled_end=end_at,
        observed_at=_iso(now),
    )
    return "missed"


def _close(
    db: FactoryDB,
    transport: SSHTransport,
    gap: Gap,
    fence: Lease,
    now: float,
    *,
    sleep_fn: Callable[[float], None],
    repo_dir: Path | str | None = None,
) -> str:
    """Drain loans, then start the workload and verify it healthy."""
    start_at = gap.window_start_at
    end_at = gap.window_end_at if gap.window_end_at is not None else gap.end_at
    if gap.state is not GapState.CLOSING:
        db.set_gap_state(gap.id, GapState.CLOSING, last_error="")
        db.append_gap_audit(
            gap.id,
            GapAuditAction.CLOSING,
            scheduled_start=start_at,
            scheduled_end=end_at,
            observed_at=_iso(now),
        )
    loans = _active_loans(db, gap, now)
    if loans:
        _record_drain_once(db, gap, loans, now)
        return "draining"

    # A pin recorded while the gap is open must boot at this close; without
    # this the start would read the un-pinned record and be refused.
    fence, cutover_note = _apply_pending_cutover(db, gap, fence)
    outcome = _registry_gate(transport, fence)
    if outcome is None:
        outcome = start_workload(
            transport, fence, fence.workload_spec, repo_dir=repo_dir, sleep_fn=sleep_fn
        )
    if outcome.ok:
        db.set_gap_state(
            gap.id,
            GapState.IDLE,
            window_closed_at=_iso(now),
            last_error="",
            start_attempts=0,
        )
        db.append_gap_audit(
            gap.id,
            GapAuditAction.CLOSED,
            scheduled_start=start_at,
            scheduled_end=end_at,
            observed_at=_iso(now),
            detail=(outcome.detail + cutover_note)[:DETAIL_LIMIT],
        )
        return "closed"

    attempts = gap.start_attempts + 1
    terminal = attempts >= MAX_START_ATTEMPTS
    db.set_gap_state(
        gap.id,
        GapState.FAILED if terminal else GapState.CLOSING,
        last_error=outcome.detail,
        start_attempts=attempts,
    )
    db.append_gap_audit(
        gap.id,
        GapAuditAction.CLOSE_FAILED,
        scheduled_start=start_at,
        scheduled_end=end_at,
        observed_at=_iso(now),
        detail=f"attempt {attempts}/{MAX_START_ATTEMPTS}: {outcome.detail}"[:DETAIL_LIMIT],
    )
    return "failed"


def _advance(
    db: FactoryDB,
    transport: SSHTransport,
    gap: Gap,
    now: float,
    *,
    sleep_fn: Callable[[float], None],
    repo_dir: Path | str | None = None,
) -> str | None:
    fence = db.get_lease(gap.fence_lease_id)
    if fence is None or fence.released_at:
        return None

    if gap.state in (GapState.IDLE, GapState.FAILED):
        if gap.is_cancelled:
            return None
        window = window_at(gap, now)
        if window is None:
            elapsed = window_missed(gap, now)
            return None if elapsed is None else _missed(db, gap, elapsed, now)
        # A window already attempted and recorded is not retried while it
        # lasts, unless the step was interrupted by the transport (never
        # answered): that retries, bounded and backed off, inside the window.
        if (
            gap.state is GapState.FAILED
            and gap.window_end_at is not None
            and now < gap.window_end_at
        ):
            if not (
                gap.last_retryable
                and gap.start_attempts < MAX_TRANSPORT_RETRIES
                and now - gap.last_attempt_at
                >= TRANSPORT_RETRY_BASE_S * max(1, gap.start_attempts)
            ):
                return None
        return _begin_open(db, transport, gap, fence, window, now)

    if gap.state is GapState.OPENING:
        start_at = gap.window_start_at
        end_at = gap.window_end_at
        window = window_at(gap, now)
        if window is None or end_at is None or now >= end_at:
            if start_at is None or end_at is None:
                db.set_gap_state(gap.id, GapState.IDLE, last_error="")
                return "idle"
            return _missed(db, gap, (start_at, end_at), now)
        return _begin_open(db, transport, gap, fence, window, now)

    if gap.state is GapState.OPEN:
        if fence.pending_cutover:
            # The serve is down for the window, so this is the safe instant to
            # rewrite the fence; the close starts whatever the tree holds then.
            fence = db.apply_fence_cutover(
                gap.fence_lease_id, actor="gap-sweep", reason="next gap"
            )
        end_at = gap.window_end_at if gap.window_end_at is not None else gap.end_at
        if gap.is_cancelled or now >= end_at:
            return _close(
                db, transport, gap, fence, now, sleep_fn=sleep_fn, repo_dir=repo_dir
            )
        return None

    if gap.state is GapState.CLOSING:
        return _close(
            db, transport, gap, fence, now, sleep_fn=sleep_fn, repo_dir=repo_dir
        )
    return None


def _record_step_failure(db: FactoryDB, gap_id: str, exc: Exception, now: float) -> None:
    """Make a raised lifecycle step visible in the gap's own state, not only the log.

    An open that raised leaves ``opening`` as ``failed`` with its attempt
    counted; a raise in any later state keeps that state so the next sweep
    still retries it (a failed close must not strand the serve down).
    """
    try:
        gap = db.get_gap(gap_id)
        if gap is None:
            return
        detail = f"{type(exc).__name__}: {exc}"[:DETAIL_LIMIT]
        attempts = gap.start_attempts + 1
        db.set_gap_state(
            gap_id,
            GapState.FAILED if gap.state is GapState.OPENING else gap.state,
            last_error=detail,
            start_attempts=attempts,
            last_retryable=False,
            last_attempt_at=now,
        )
        db.append_gap_audit(
            gap_id,
            GapAuditAction.FAILED,
            scheduled_start=gap.window_start_at,
            scheduled_end=gap.window_end_at,
            observed_at=_iso(now),
            detail=f"attempt {attempts}: {detail}"[:DETAIL_LIMIT],
        )
    except Exception:  # noqa: BLE001 - recording must never break the sweep
        LOGGER.exception("gap %s failure could not be recorded", gap_id)


def reconcile(
    db: FactoryDB,
    transport: SSHTransport,
    now: float,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    repo_dir: Path | str | None = None,
) -> SweepReport:
    """Drive every gap one step along its lifecycle at ``now``.

    Also the restart path: durable state alone decides what a gap must do, so an
    open window the daemon missed closes and restarts its serve, and a window
    that elapsed untouched is recorded once as missed with the fence protecting.
    """
    opened: list[str] = []
    closed: list[str] = []
    failed: list[str] = []
    draining: list[str] = []
    missed: list[str] = []
    for gap in db.list_gaps():
        try:
            outcome = _advance(
                db, transport, gap, now, sleep_fn=sleep_fn, repo_dir=repo_dir
            )
        except Exception as exc:  # noqa: BLE001 - one bad gap must not stop the sweep
            LOGGER.exception("gap %s lifecycle step failed", gap.id)
            failed.append(gap.id)
            _record_step_failure(db, gap.id, exc, now)
            continue
        if outcome == "opened":
            opened.append(gap.id)
        elif outcome == "closed":
            closed.append(gap.id)
        elif outcome == "failed":
            failed.append(gap.id)
        elif outcome == "draining":
            draining.append(gap.id)
        elif outcome == "missed":
            missed.append(gap.id)
    return SweepReport(
        opened=tuple(opened),
        closed=tuple(closed),
        failed=tuple(failed),
        draining=tuple(draining),
        missed=tuple(missed),
    )


def cutover_now(
    db: FactoryDB,
    transport: SSHTransport,
    lease_id: str,
    *,
    repo_dir: Path | str | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Apply a fence's recorded replacement now: stop, rewrite, start, verify.

    The pending row is already durable, so a crash between these steps leaves
    the replacement recorded; the next gap open finishes it.  The serve is
    never left silently changed: a failed stop keeps the old recipe, a failed
    start reports the new one with the tree's own detail.
    """
    fence = db.get_lease(lease_id)
    if fence is None:
        raise NotFoundError(f"lease not found: {lease_id!r}")
    if fence.purpose is not LeasePurpose.FENCE:
        raise ConflictError(f"lease {lease_id!r} is not a fence")
    if not fence.pending_cutover:
        raise ConflictError(f"fence {lease_id!r} has no recorded replacement to apply")
    stopped = stop_workload(transport, fence, fence.workload_spec)
    if not stopped.ok:
        return {
            "ok": False,
            "stage": "stop",
            "detail": stopped.detail,
            "fence": fence.to_dict(),
        }
    updated = db.apply_fence_cutover(
        lease_id, actor="operator", reason="cutover now"
    )
    started = start_workload(
        transport,
        updated,
        updated.workload_spec,
        repo_dir=repo_dir,
        sleep_fn=sleep_fn,
    )
    return {
        "ok": started.ok,
        "stage": "start",
        "detail": f"{stopped.detail}; {started.detail}"[:DETAIL_LIMIT],
        "fence": updated.to_dict(),
    }
