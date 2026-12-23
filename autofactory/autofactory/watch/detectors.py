"""Pure detectors over one read-only snapshot.

A detector never reads SQLite, the filesystem or a cluster: the handler builds
the snapshot and passes it in, so every rule is exercised by a fixture dict and
the same code runs in the daemon, the CLI, and a test.  Each rule returns zero or
more :class:`Finding`; ``detectors(snapshot)`` concatenates them in a stable
order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
from typing import Any

from autofactory.models import HOLDING_STAGE_VALUES
from autofactory.roles import GLOBAL_ONLY, ROLE_TRACKS
from autofactory.waits import AGED_GATE_S

TERMINAL_STAGES = frozenset({"done", "retired"})
ACTIVE_STATUSES = frozenset({"queued", "running", "troubleshooting", "blocked"})
# Thresholds live here as defaults and may be overridden per snapshot.
STALLED_ITEM_S = 20 * 60.0
LOOP_WINDOW_S = 6 * 3600.0
LOOP_ENTRIES = 3
REPEAT_FAILURES = 3
# The retry budget an item may spend before a repeated defect becomes a finding.
MAX_RETRIES = 3
LOOP_DEFECT_STATUSES = frozenset(
    {"queued", "running", "troubleshooting", "awaiting_approval"}
)
DEPLOY_DRIFT_S = 30 * 60.0
DEPLOY_DRAIN_BOUND_S = 30 * 60.0
# A factory PR record the reconcile pass has not observed for this long means
# the pass stopped seeing it: gh unreachable, pr_merge off, or the daemon down.
PR_STALE_S = 6 * 3600.0
PR_RECORD_TERMINAL = frozenset({"merged", "closed"})
# A teardown that leaves survivors is expected to settle within the normal stop
# window (sparkrun stop 120 s + bounded reap); past it the node is held blind.
DIRTY_TEARDOWN_GRACE_S = 300.0
# Tracked dirt left in the shared clone for this long is the residue a later
# commit sweeps; the finding is age-gated so a passing edit is not an alarm.
SHARED_CLONE_DIRTY_S = 10 * 60.0
# A deploy writes its in-progress marker within this window of the pause it
# describes; a marker outside it belongs to a different (stale) window.
DEPLOY_FENCE_MATCH_S = 120.0
_CONTAINER_TASK_RE = re.compile(
    r"^sparkrun_(?P<task>[A-Za-z0-9][A-Za-z0-9_.-]*)_(?:solo|node_\d+)$"
)
# Log evidence (watch/logs.py): the recurrence window the board's loop rule uses,
# and the thresholds the three log rules climb.
LOG_WINDOW_S = 6 * 3600.0
LOG_RECUR_RUNS = 3
LOG_RECUR_CRITICAL_RUNS = 10
LOG_DAEMON_COUNT = 3
LOG_DAEMON_CRITICAL_COUNT = 20
LOG_SOURCE_STALE_S = 2 * 3600.0
# A class that means the run is already gone, not merely noisy.
CRITICAL_LOG_CLASSES = frozenset(
    {
        "OOMKill",
        "Segmentation fault",
        "CUDA error",
        "OutOfMemoryError",
        # The Aneda vocabulary: each names a process that has already exited.
        "WatchdogAbort",
        "LauncherRefusal",
        "ServeExited",
        "EngineStart",
    }
)


@dataclass(frozen=True)
class Finding:
    """One detector sighting, before the handler persists it."""

    detector: str
    severity: str
    subject: str
    signature: str
    evidence: dict[str, Any] = field(default_factory=dict)
    state: str = "open"

    @property
    def key(self) -> str:
        raw = f"{self.detector}|{self.subject}|{self.signature}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def _epoch(value: Any) -> float:
    from autofactory.watch.evidence import epoch

    return epoch(value)


def _iso(ts: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _threshold(snapshot: dict[str, Any], name: str, default: float) -> float:
    thresholds = snapshot.get("thresholds") if isinstance(snapshot.get("thresholds"), dict) else {}
    try:
        return float(thresholds.get(name, default))
    except (TypeError, ValueError):
        return default


def _scheduler(snapshot: dict[str, Any]) -> dict[str, Any]:
    return snapshot.get("scheduler") if isinstance(snapshot.get("scheduler"), dict) else {}


def _suppress(snapshot: dict[str, Any]) -> bool:
    """False only for the handler's raw pass, which counts suppressions."""
    return bool(snapshot.get("suppress", True))


def _deploy_state(snapshot: dict[str, Any]) -> dict[str, Any]:
    deploy = snapshot.get("deploy")
    return deploy if isinstance(deploy, dict) else {}


def _open_runs(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(snapshot.get("open_runs"), list):
        return snapshot["open_runs"]
    return [run for run in snapshot.get("runs", []) if not run.get("finished_at")]


def _pending_gate_items(snapshot: dict[str, Any]) -> set[str]:
    return {
        str(gate.get("item_id") or "")
        for gate in snapshot.get("gates", [])
        if str(gate.get("status") or "") in {"pending", "deferred"}
    }


def _factory_block(snapshot: dict[str, Any]) -> str:
    """The factory-wide block reason that makes active-item age meaningless."""
    scheduler = _scheduler(snapshot)
    if scheduler.get("paused"):
        return "scheduler_paused"
    explicit = str(snapshot.get("factory_blocked") or "")
    if explicit:
        return explicit
    deploy = _deploy_state(snapshot)
    if deploy.get("pending") or snapshot.get("deploy_pending"):
        return "deploy_pending"
    if snapshot.get("budget_stopped"):
        return "at_spend_budget"
    budget = snapshot.get("budget") if isinstance(snapshot.get("budget"), dict) else {}
    if str(budget.get("status") or "") == "stop":
        return "at_spend_budget"
    limits = (
        snapshot.get("scheduler_limits")
        if isinstance(snapshot.get("scheduler_limits"), dict)
        else {}
    )
    if limits.get("zero_caps"):
        return "cap_zero"
    if limits.get("at_limit"):
        return "at_limit"
    if snapshot.get("free_nodes") == 0:
        return "insufficient_nodes"
    return ""


def stalled_item(snapshot: dict[str, Any]) -> list[Finding]:
    """An active item with no open run and no state change for 20 minutes.

    A row parked at ``awaiting_approval`` with no pending or deferred gate is
    also sighted here, without the age bound: nothing can approve it, so it is
    an invisible approval until the repair returns it to its queue.  A factory
    block (pause, deploy fence, spend stop, zero/saturated cap or no capacity)
    suppresses the active-stall rule: nothing can progress, so the block itself
    is the state, not a defect on each item.
    """
    blocked = _factory_block(snapshot) if _suppress(snapshot) else ""
    now = float(snapshot["now"])
    limit = _threshold(snapshot, "stalled_item_s", STALLED_ITEM_S)
    running_items = {str(run.get("item_id")) for run in _open_runs(snapshot)}
    gated = _pending_gate_items(snapshot)
    out: list[Finding] = []
    for item in snapshot.get("items", []):
        item_id = str(item.get("id") or "")
        stage = str(item.get("stage") or "")
        status = str(item.get("status") or "")
        gateless_await = status == "awaiting_approval" and item_id not in gated
        if blocked and not gateless_await:
            continue
        if (
            not item_id
            or stage in TERMINAL_STAGES
            or stage in HOLDING_STAGE_VALUES  # the operator's holding queue
            or (status not in ACTIVE_STATUSES and not gateless_await)
        ):
            continue
        if item_id in gated or item_id in running_items:
            continue
        if _suppress(snapshot) and item.get("active_age_s") is not None:
            age = max(0.0, float(item.get("active_age_s") or 0.0))
        else:
            age = max(0.0, now - _epoch(item.get("updated_at")))
        if age <= limit and not gateless_await:
            continue
        out.append(
            Finding(
                detector="stalled_item",
                severity="warn",
                subject=f"item:{item_id}",
                signature=f"{stage}|{status}",
                evidence={
                    "item_id": item_id,
                    "title": str(item.get("title") or "")[:200],
                    "stage": stage,
                    "status": status,
                    "last_change_at": str(item.get("updated_at") or ""),
                    "age_s": int(age),
                    "open_gate": False,
                },
            )
        )
    return out


def dead_run(snapshot: dict[str, Any]) -> list[Finding]:
    """A run the evidence ladder concluded is dead or stalled; quiet differs."""
    out: list[Finding] = []
    evidence = snapshot.get("run_evidence") or {}
    for run in _open_runs(snapshot):
        proof = evidence.get(str(run.get("id") or ""))
        if not isinstance(proof, dict):
            continue
        verdict = str(proof.get("verdict") or "")
        subject = f"run:{run.get('id')}"
        if verdict in {"dead", "stalled"}:
            out.append(
                Finding(
                    "dead_run",
                    "critical",
                    subject,
                    f"{verdict}|{proof.get('task_id') or ''}",
                    dict(proof),
                )
            )
        elif verdict == "quiet":
            out.append(
                Finding(
                    "dead_run",
                    "info",
                    subject,
                    f"quiet|{proof.get('task_id') or ''}",
                    dict(proof),
                    state="quiet",
                )
            )
        elif verdict == "never_appeared":
            # Past the boot grace with no sighting: a warning an operator reads,
            # never a critical (and so never a repair).
            out.append(
                Finding(
                    "dead_run",
                    "warn",
                    subject,
                    f"never_appeared|{proof.get('task_id') or ''}",
                    dict(proof),
                )
            )
        elif verdict == "unresolvable":
            out.append(
                Finding(
                    "dead_run",
                    "warn",
                    subject,
                    f"unresolvable|{proof.get('task_id') or ''}",
                    {
                        **dict(proof),
                        "coverage_warning": "no rung could resolve this run; it is not dead",
                    },
                )
            )
    return out


def _first_line_hash(text: Any) -> str:
    first = str(text or "").strip().splitlines()
    head = first[0][:300] if first else ""
    return hashlib.sha1(head.encode("utf-8")).hexdigest()[:8]


def repeat_failure(snapshot: dict[str, Any]) -> list[Finding]:
    """The same failure signature (stage + error class + first line) three times."""
    now = float(snapshot["now"])
    window = _threshold(snapshot, "loop_window_s", LOOP_WINDOW_S)
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for run in snapshot.get("runs", []):
        if str(run.get("status") or "") != "failed":
            continue
        if now - _epoch(run.get("started_at")) > window:
            continue
        key = (
            str(run.get("stage") or ""),
            str(run.get("error_class") or ""),
            _first_line_hash(run.get("error_detail")),
        )
        groups.setdefault(key, []).append(run)
    out: list[Finding] = []
    for (stage, error_class, digest), runs in groups.items():
        if len(runs) < REPEAT_FAILURES:
            continue
        out.append(
            Finding(
                "repeat_failure",
                "warn",
                f"stage:{stage}",
                f"{error_class or 'unknown'}|{digest}",
                {
                    "stage": stage,
                    "error_class": error_class or "unknown",
                    "occurrences": [
                        {
                            "run_id": run.get("id"),
                            "item_id": run.get("item_id"),
                            "started_at": run.get("started_at"),
                            "error_detail": str(run.get("error_detail") or "")[:300],
                        }
                        for run in runs
                    ],
                    "count": len(runs),
                },
            )
        )
    return out


def loop(snapshot: dict[str, Any]) -> list[Finding]:
    """The same stage entered three times in six hours without a terminal state."""
    now = float(snapshot["now"])
    window = _threshold(snapshot, "loop_window_s", LOOP_WINDOW_S)
    terminal = {
        str(item.get("id"))
        for item in snapshot.get("items", [])
        if str(item.get("stage") or "") in TERMINAL_STAGES
    }
    entries: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for run in snapshot.get("runs", []):
        if str(run.get("run_kind") or "stage") != "stage":
            continue
        item_id = str(run.get("item_id") or "")
        if not item_id or item_id in terminal:
            continue
        if now - _epoch(run.get("started_at")) > window:
            continue
        entries.setdefault((item_id, str(run.get("stage") or "")), []).append(run)
    out: list[Finding] = []
    for (item_id, stage), runs in entries.items():
        if len(runs) < LOOP_ENTRIES:
            continue
        out.append(
            Finding(
                "loop",
                "warn",
                f"item:{item_id}",
                stage,
                {
                    "item_id": item_id,
                    "stage": stage,
                    "entries": len(runs),
                    "transitions": [
                        {
                            "run_id": run.get("id"),
                            "started_at": run.get("started_at"),
                            "status": run.get("status"),
                        }
                        for run in runs
                    ],
                },
            )
        )
    return out


def _delegated_support_id(gate: dict[str, Any]) -> str:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling")
    if not isinstance(handling, dict):
        return ""
    return str(handling.get("support_item_id") or "")


def _repin_retire_outcome(item: dict[str, Any]) -> dict[str, Any]:
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    block = spec.get("repin") if isinstance(spec.get("repin"), dict) else {}
    outcome = block.get("outcome") if isinstance(block.get("outcome"), dict) else {}
    return dict(outcome) if str(outcome.get("verdict") or "") == "retire" else {}


def loop_with_defect(snapshot: dict[str, Any]) -> list[Finding]:
    """A production item at its retry cap that already lost a gate or repeated a failure.

    The item will not be fixed by another identical dispatch: the finding names
    the signature so a terminal verdict can close it or a fixer can take it.
    """
    now = float(snapshot["now"])
    window = _threshold(snapshot, "loop_window_s", LOOP_WINDOW_S)
    budget = _threshold(snapshot, "max_retries", MAX_RETRIES)
    items = {
        str(item.get("id") or ""): item for item in snapshot.get("items", [])
    }
    gates_by_item: dict[str, list[dict[str, Any]]] = {}
    for gate in snapshot.get("gates", []):
        gates_by_item.setdefault(str(gate.get("item_id") or ""), []).append(gate)
    runs_by_item: dict[str, list[dict[str, Any]]] = {}
    for run in snapshot.get("runs", []):
        runs_by_item.setdefault(str(run.get("item_id") or ""), []).append(run)
    out: list[Finding] = []
    for item_id, item in items.items():
        if not item_id or str(item.get("track") or "") != "production":
            continue
        stage = str(item.get("stage") or "")
        status = str(item.get("status") or "")
        if stage in TERMINAL_STAGES or status not in LOOP_DEFECT_STATUSES:
            continue
        retry_count = int(item.get("retry_count") or 0)
        if retry_count < budget:
            continue
        item_gates = gates_by_item.get(item_id, [])
        voided_gates = [
            gate
            for gate in item_gates
            if bool((gate.get("details") or {}).get("voided"))
        ]
        failed_runs = [
            run
            for run in runs_by_item.get(item_id, [])
            if str(run.get("status") or "") == "failed"
            and now - _epoch(run.get("started_at")) <= window
        ]
        if not voided_gates and len(failed_runs) < REPEAT_FAILURES:
            continue
        latest = max(
            failed_runs, key=lambda run: _epoch(run.get("started_at")), default={}
        )
        error_class = str(latest.get("error_class") or "")
        last_error_sig = str(item.get("last_error_sig") or "")
        signature = f"{stage}|{error_class}|{last_error_sig}"
        support_id, terminal_verdict = "", {}
        for gate in sorted(
            item_gates,
            key=lambda row: str(row.get("requested_at") or ""),
            reverse=True,
        ):
            holder = _delegated_support_id(gate)
            if holder and holder in items:
                support_id = holder
                terminal_verdict = _repin_retire_outcome(items[holder])
                break
        out.append(
            Finding(
                "loop_with_defect",
                "critical",
                f"item:{item_id}",
                signature,
                {
                    "item_id": item_id,
                    "stage": stage,
                    "status": status,
                    "retry_count": retry_count,
                    "budget": int(budget),
                    "signature": signature,
                    "failed_run_ids": [run.get("id") for run in failed_runs],
                    "voided_gate_ids": [gate.get("id") for gate in voided_gates],
                    "support_item_id": support_id,
                    "terminal_verdict": terminal_verdict,
                },
            )
        )
    return out


def _terminal_items(snapshot: dict[str, Any]) -> dict[str, str]:
    return {
        str(item.get("id")): str(item.get("stage") or "")
        for item in snapshot.get("items", [])
        if str(item.get("stage") or "") in TERMINAL_STAGES
    }


def orphan_lease(snapshot: dict[str, Any]) -> list[Finding]:
    """A lease whose item is terminal/missing, or one expired and held empty."""
    now = float(snapshot["now"])
    terminal = _terminal_items(snapshot)
    known = {str(item.get("id")) for item in snapshot.get("items", [])}
    out: list[Finding] = []
    for lease in snapshot.get("leases", []):
        if lease.get("released_at"):
            continue
        lease_id = str(lease.get("id") or "")
        item_id = str(lease.get("item_id") or "")
        if item_id and item_id not in known:
            reason = "item_missing"
        elif item_id and item_id in terminal:
            reason = "item_terminal"
        elif (
            not lease.get("permanent")
            and lease.get("expires_at") is not None
            and float(lease["expires_at"]) < now
            and not str(lease.get("workload") or "").strip()
            and not lease.get("launch_meta")
        ):
            reason = "expired_held"
        else:
            continue
        out.append(
            Finding(
                "orphan_lease",
                "warn",
                f"lease:{lease_id}",
                reason,
                {
                    "lease_id": lease_id,
                    "item_id": item_id,
                    "item_stage": terminal.get(item_id, "missing"),
                    "node_ids": list(lease.get("node_ids") or []),
                    "purpose": str(lease.get("purpose") or ""),
                    "workload": str(lease.get("workload") or "")[:160],
                    "expires_at": lease.get("expires_at"),
                    "reason": reason,
                },
            )
        )
    return out


def stray_pause(snapshot: dict[str, Any]) -> list[Finding]:
    """A pause nobody meant, or a deploy drain held past its bound.

    A human pause is intentional: `actor=operator` raises nothing (the handler
    counts it as suppressed). A deploy-actor pause is informational while the
    deploy's own in-progress marker names that pause and is inside the drain
    bound it carries; with no marker, or past the bound, it is critical. A
    fence whose actor was never recorded is a warning.
    """
    scheduler = _scheduler(snapshot)
    if not scheduler.get("paused"):
        return []
    now = float(snapshot["now"])
    reason = str(scheduler.get("reason") or "")
    actor = str(scheduler.get("actor") or "")
    at = _epoch(scheduler.get("at") or scheduler.get("paused_at"))
    age = max(0.0, now - at) if at else None
    deploy = _deploy_state(snapshot)
    marker_at = float(deploy.get("in_progress_fence_at") or 0.0)
    marker_bound = float(deploy.get("in_progress_bound_s") or 0.0)
    marker_age = now - marker_at if marker_at else None
    matches = bool(marker_at and at and abs(marker_at - at) <= DEPLOY_FENCE_MATCH_S)
    in_flight = bool(
        matches
        and marker_bound > 0
        and marker_age is not None
        and 0 <= marker_age < marker_bound
    )
    evidence = {
        "paused": True,
        "reason": reason,
        "actor": actor,
        "source": str(scheduler.get("source") or ""),
        "paused_at": str(scheduler.get("at") or ""),
        "age_s": None if age is None else int(age),
        "deploy_drain": "deploy" in reason.lower() or "drain" in reason.lower(),
        "deploy_in_flight": in_flight,
        "deploy_marker_age_s": None if marker_age is None else int(marker_age),
        "deploy_drain_bound_s": int(marker_bound) if marker_bound > 0 else None,
        "deploy_from_sha": str(deploy.get("in_progress_from_sha") or ""),
        "deploy_to_sha": str(deploy.get("in_progress_to_sha") or ""),
    }
    if _suppress(snapshot) and actor == "operator":
        return []
    if not actor:
        if evidence["deploy_drain"]:
            return [
                Finding(
                    "stray_pause",
                    "warn",
                    "scheduler",
                    f"unattributed_drain|{reason[:120]}",
                    evidence,
                )
            ]
        return [Finding("stray_pause", "warn", "scheduler", f"paused|{reason[:120]}", evidence)]
    if actor == "autofactory-deploy":
        if in_flight:
            return [
                Finding(
                    "stray_pause",
                    "info",
                    "scheduler",
                    f"deploy_drain|{int(at or 0.0)}",
                    evidence,
                )
            ]
        if matches:
            evidence["reason"] = "deploy exceeded its drain bound"
        return [
            Finding(
                "stray_pause",
                "critical",
                "scheduler",
                f"deploy_drain|{int(at or 0.0)}",
                evidence,
            )
        ]
    return [Finding("stray_pause", "warn", "scheduler", f"paused|{reason[:120]}", evidence)]


def deploy_drift(snapshot: dict[str, Any]) -> list[Finding]:
    """Deployed head behind origin/main for more than thirty minutes."""
    deploy = snapshot.get("deploy") if isinstance(snapshot.get("deploy"), dict) else {}
    deployed = str(deploy.get("deployed_head") or "")
    origin = str(deploy.get("origin_head") or "")
    if not deployed or not origin or deployed == origin:
        return []
    now = float(snapshot["now"])
    since = float(deploy.get("since") or 0.0)
    age = max(0.0, now - since) if since else None
    pending = bool(deploy.get("pending"))
    bound = _threshold(snapshot, "deploy_drift_s", DEPLOY_DRIFT_S)
    if not pending and (age is None or age <= bound):
        return []
    return [
        Finding(
            "deploy_drift",
            "warn",
            "deploy",
            f"{deployed[:12]}|{origin[:12]}",
            {
                "deployed_head": deployed,
                "origin_head": origin,
                "pending": pending,
                "since": _iso(since) if since else "",
                "age_s": None if age is None else int(age),
                "error": str(deploy.get("error") or ""),
            },
        )
    ]


SUCCESS_OUTCOMES = frozenset({"ok", "in_sync", "behind"})


def cadence_broken(snapshot: dict[str, Any]) -> list[Finding]:
    """A task's next pass predates its own failure, or it keeps failing while disabled."""
    now = float(snapshot["now"])
    out: list[Finding] = []
    for task in snapshot.get("scheduled", []):
        name = str(task.get("name") or "")
        if not name:
            continue
        failures = int(task.get("failures") or 0)
        next_run = float(task.get("next_run_at") or 0.0)
        finished = _epoch(task.get("last_finished_at"))
        reason = ""
        if finished and next_run < finished and failures > 0:
            reason = "next_run_predates_failure"
        elif failures >= 3:
            reason = "consecutive_failures"
        elif not task.get("enabled") and next_run and next_run <= now:
            reason = "disabled_while_due"
        if not reason:
            continue
        out.append(
            Finding(
                "cadence_broken",
                "warn",
                f"task:{name}",
                reason,
                {
                    "name": name,
                    "reason": reason,
                    "enabled": bool(task.get("enabled")),
                    "interval_s": task.get("interval_s"),
                    "next_run_at": next_run,
                    "next_run_due": next_run <= now,
                    "last_finished_at": str(task.get("last_finished_at") or ""),
                    "last_outcome": str(task.get("last_outcome") or ""),
                    "last_detail": str(task.get("last_detail") or "")[:300],
                    "failures": failures,
                },
            )
        )
    return out


def aged_gate(snapshot: dict[str, Any]) -> list[Finding]:
    """An owner gate with no decision for a day; report only."""
    now = float(snapshot["now"])
    limit = _threshold(snapshot, "aged_gate_s", AGED_GATE_S)
    out: list[Finding] = []
    for gate in snapshot.get("gates", []):
        if str(gate.get("status") or "") not in {"pending", "deferred"}:
            continue
        age = max(0.0, now - _epoch(gate.get("requested_at")))
        if age <= limit:
            continue
        out.append(
            Finding(
                "aged_gate",
                "info",
                f"gate:{gate.get('id')}",
                str(gate.get("gate_type") or ""),
                {
                    "gate_id": gate.get("id"),
                    "item_id": gate.get("item_id"),
                    "gate_type": gate.get("gate_type"),
                    "summary": str(gate.get("summary") or "")[:300],
                    "requested_at": str(gate.get("requested_at") or ""),
                    "age_s": int(age),
                    "report_only": True,
                },
            )
        )
    return out


def capacity(snapshot: dict[str, Any]) -> list[Finding]:
    """Queue depth against online runners; informational, never a repair."""
    queue = snapshot.get("queue") if isinstance(snapshot.get("queue"), dict) else {}
    depth = int(queue.get("depth") or 0)
    runners = int(queue.get("online_runners") or 0)
    if depth <= 0:
        return []
    ratio = float(queue.get("alert_ratio") or 3.0)
    if runners > 0 and depth <= ratio * runners:
        return []
    return [
        Finding(
            "capacity",
            "info",
            "queue",
            f"{runners}",
            {
                "depth": depth,
                "online_runners": runners,
                "queue_depth": depth,
                "oldest_wait_s": int(queue.get("oldest_wait_s") or 0),
                "informational": True,
            },
        )
    ]


def shared_checkout_off_main(snapshot: dict[str, Any]) -> list[Finding]:
    """The operator's shared clone left off main, worse when it is dirty."""
    state = snapshot.get("shared_checkout")
    if not isinstance(state, dict):
        return []
    branch = str(state.get("branch") or "").strip()
    if not branch:
        return []
    try:
        dirty = int(state.get("dirty") or 0)
    except (TypeError, ValueError):
        dirty = 0
    path = str(state.get("path") or "")
    on_main = branch in {"main", "master"}
    evidence = {
        "path": path,
        "branch": branch,
        "dirty": dirty,
        "untracked": state.get("untracked"),
        "first_dirty_line": str(state.get("first") or ""),
        "on_main": on_main,
        # Never a severity input: being behind origin is not a defect.
        "behind_by": state.get("behind_by"),
    }
    if on_main and dirty == 0:
        return []
    return [
        Finding(
            "shared_checkout_off_main",
            "critical" if (not on_main and dirty > 0) else "warn",
            "shared_checkout",
            f"{branch}|{dirty}",
            evidence,
        )
    ]


def shared_clone_dirty(snapshot: dict[str, Any]) -> list[Finding]:
    """The shared clone has carried tracked edits past the commit window.

    ``shared_checkout_off_main`` names the dirt the moment it appears; this
    age-gated twin is the one that says nobody cleaned it up, which is what
    makes the next commit there sweep a peer's staged work.  ``dirty_since``
    is the handler's first-sighting stamp, so one episode of dirt is one row.
    """
    state = snapshot.get("shared_checkout")
    if not isinstance(state, dict):
        return []
    try:
        dirty = int(state.get("dirty") or 0)
    except (TypeError, ValueError):
        return []
    since = _epoch(state.get("dirty_since"))
    age = float(snapshot.get("now") or 0.0) - since
    window = _threshold(snapshot, "shared_clone_dirty_s", SHARED_CLONE_DIRTY_S)
    if dirty <= 0 or since <= 0 or age <= window:
        return []
    paths = [str(path) for path in state.get("paths") or []][:3]
    return [
        Finding(
            "shared_clone_dirty",
            "warn",
            "shared_clone",
            "dirty",
            {
                "path": str(state.get("path") or ""),
                "dirty": dirty,
                "paths": paths,
                "dirty_since": _iso(since),
                "age_s": int(age),
                "reason": f"{dirty} tracked path(s) dirty for {int(age // 60)} min: "
                + ", ".join(paths),
            },
        )
    ]


def pr_drain_stalled(snapshot: dict[str, Any]) -> list[Finding]:
    """A factory PR record the reconcile pass stopped observing; report only.

    The record's ``last_checked_at`` is the pass's heartbeat for that PR, not
    the PR's age: a stale stamp means the drain is blind, so the PR would rot
    silently. Never repairs; the operator sees one finding per PR.
    """
    rows = snapshot.get("pull_requests")
    if not isinstance(rows, list):
        return []
    thresholds = (
        snapshot.get("thresholds") if isinstance(snapshot.get("thresholds"), dict) else {}
    )
    stale_s = float(thresholds.get("pr_stale_s") or PR_STALE_S)
    now = float(snapshot.get("now") or 0.0)
    out: list[Finding] = []
    for row in rows:
        if not isinstance(row, dict) or int(row.get("factory") or 0) != 1:
            continue
        state = str(row.get("state") or "")
        if state in PR_RECORD_TERMINAL:
            continue
        checked = _epoch(row.get("last_checked_at"))
        age = max(0.0, now - checked)
        if checked <= 0 or age <= stale_s:
            continue
        number = int(row.get("number") or 0)
        branch = str(row.get("head_branch") or "")
        out.append(
            Finding(
                "pr_drain_stalled",
                "warn",
                f"pr_drain_stalled:{number}",
                f"{branch}|{state}|{row.get('last_checked_at')}",
                {
                    "pr_number": number,
                    "branch": branch,
                    "state": state,
                    "last_checked_at": str(row.get("last_checked_at") or ""),
                    "age_s": int(age),
                    "reason": (
                        "the reconcile pass has not observed this PR within "
                        f"{int(stale_s)} s; the drain is blind to it"
                    ),
                },
            )
        )
    return out


def registry_freshness(snapshot: dict[str, Any]) -> list[Finding]:
    """A configured registry clone that cannot serve, and a fence the gate refuses.

    Both arms are content-based — the live clone probe and the last sync fact,
    never a timestamp.  One subject per registry and target and one per fence,
    so one registry's failure never hides another's.
    """
    state = snapshot.get("registry_freshness")
    if not isinstance(state, dict):
        return []
    out: list[Finding] = []
    fact = state.get("fact") if isinstance(state.get("fact"), dict) else {}
    recorded: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in (fact.get("targets") if isinstance(fact, dict) else None) or []:
        if isinstance(entry, dict):
            recorded[(str(entry.get("registry") or ""), str(entry.get("kind") or ""))] = entry
    live: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in state.get("targets") or []:
        if isinstance(entry, dict):
            live[(str(entry.get("registry") or ""), str(entry.get("kind") or ""))] = entry
    registries = [str(name) for name in state.get("registries") or []]
    for registry in registries:
        if not any(key[0] == registry for key in recorded):
            out.append(
                Finding(
                    "registry_freshness",
                    "critical",
                    f"registry_freshness:{registry}:sync",
                    "no-fact",
                    {
                        "registry": registry,
                        "reason": (
                            "no registry_sync fact names this registry yet; "
                            "nothing has proven its clones current"
                        ),
                    },
                )
            )
        for kind in ("head", "local"):
            probe = live.get((registry, kind))
            fact_row = recorded.get((registry, kind))
            if probe is None and fact_row is None:
                continue
            severity = ""
            reason = ""
            if probe is not None:
                probe_state = str(probe.get("state") or "")
                if probe_state == "absent":
                    severity, reason = "critical", f"no clone at {probe.get('path') or '?'}"
                elif probe_state != "present":
                    severity, reason = "critical", (
                        f"clone unreadable at {probe.get('path') or '?'}"
                    )
                elif probe.get("detached"):
                    severity, reason = "critical", "clone is on a detached HEAD"
                elif int(probe.get("dirty") or 0) > 0:
                    severity, reason = "critical", (
                        f"{int(probe.get('dirty') or 0)} tracked path(s) modified"
                    )
            if not severity and fact_row is not None:
                outcome = str(fact_row.get("outcome") or "")
                if outcome not in {"ok", "in_sync"}:
                    severity = "critical"
                    reason = f"last sync {outcome}: {fact_row.get('detail') or ''}".strip()
            if not severity:
                continue
            source = probe or fact_row or {}
            evidence = {
                "registry": registry,
                "kind": kind,
                "host": str(source.get("host") or ""),
                "path": str(source.get("path") or ""),
                "outcome": str((fact_row or {}).get("outcome") or source.get("state") or ""),
                "head": str(source.get("head") or ""),
                "origin": str((fact_row or {}).get("origin") or ""),
                "behind_by": int((fact_row or {}).get("behind_by") or 0),
                "dirty": int(source.get("dirty") or 0),
                "reason": reason,
            }
            out.append(
                Finding(
                    "registry_freshness",
                    severity,
                    f"registry_freshness:{registry}:{kind}",
                    f"{evidence['outcome']}|{evidence['head'][:12]}|{evidence['dirty']}",
                    evidence,
                )
            )
    for fence in state.get("fences") or []:
        if not isinstance(fence, dict):
            continue
        outcome = str(fence.get("outcome") or "")
        if outcome in {"", "carried"}:
            continue
        recorded_sha = str(fence.get("recipe_revision") or "")
        found = str(fence.get("found") or "")
        out.append(
            Finding(
                "registry_freshness",
                "critical"
                if outcome in {"recipe-revision-missing", "registry-clone-unreadable"}
                else "warn",
                f"registry_freshness:fence:{fence.get('fence_id')}",
                f"{outcome}|{recorded_sha[:12]}|{found[:12]}",
                {
                    "fence_id": str(fence.get("fence_id") or ""),
                    "ref": str(fence.get("ref") or ""),
                    "outcome": outcome,
                    "path": str(fence.get("path") or ""),
                    "recipe_revision": recorded_sha,
                    "found": found,
                    "reason": str(fence.get("detail") or outcome),
                },
            )
        )
    return out


def flaky_gate(snapshot: dict[str, Any]) -> list[Finding]:
    """A job that failed and then passed for the same head is a flake."""
    data = snapshot.get("flaky_gate")
    if not isinstance(data, dict):
        return []
    suppressed = set(snapshot.get("suppressed_keys") or ())
    out: list[Finding] = []
    seen: set[str] = set()
    for pair in data.get("pairs") or []:
        if not isinstance(pair, dict):
            continue
        job = str(pair.get("job") or "")
        test_id = str(pair.get("test_id") or "") or "unknown"
        finding = Finding(
            "flaky_gate",
            "warn",
            f"job:{job}",
            test_id,
            {
                "head_sha": str(pair.get("head_sha") or ""),
                "workflow": str(pair.get("workflow") or ""),
                "job": job,
                "test_id": test_id,
                "failed_attempt": pair.get("failed_attempt"),
                "passed_attempt": pair.get("passed_attempt"),
                "failed_at": str(pair.get("failed_at") or ""),
                "passed_at": str(pair.get("passed_at") or ""),
            },
        )
        if finding.key in seen:
            continue
        if _suppress(snapshot) and finding.key in suppressed:
            continue
        seen.add(finding.key)
        out.append(finding)
    return out


# ---------------------------------------------------------------------------
# Log evidence. ``watch/logs.py`` builds ``snapshot["logs"]``; these four rules
# group it. None of them re-derives liveness (that is ``dead_run``'s ladder) and
# none of them reads a file.
# ---------------------------------------------------------------------------


def _logs(snapshot: dict[str, Any]) -> dict[str, Any]:
    logs = snapshot.get("logs")
    return logs if isinstance(logs, dict) else {}


def _log_evidence(logs: dict[str, Any], sig: dict[str, Any]) -> dict[str, Any]:
    evidence = {
        "exception": sig.get("exception"),
        "message": sig.get("message"),
        "count": int(sig.get("count") or 0),
        "first_at": sig.get("first_at"),
        "last_at": sig.get("last_at"),
        "raw_lines": list(sig.get("raw_lines") or [])[:5],
        "line": sig.get("line") or "",
        "offset": sig.get("offset"),
        "artifact": sig.get("artifact") or "",
        "window_s": logs.get("window_s"),
        "summary": f"{sig.get('exception')}: {sig.get('message')}"[:500],
    }
    if sig.get("license_signature"):
        evidence["license_signature"] = sig["license_signature"]
    return evidence


def log_run_fatal(snapshot: dict[str, Any]) -> list[Finding]:
    """A fatal line in one run's own artifacts.

    Open runs climb by class (an OOM kill is already gone); a terminal run whose
    recorded failure never named the line is ``info`` — real evidence the factory
    did not record. A line its recorded failure does name is withheld as
    ``run_outcome_recorded``, and its evidence still reaches ``report.json``.
    """
    logs = _logs(snapshot)
    out: list[Finding] = []
    for run in (logs.get("runs") or {}).values():
        if not isinstance(run, dict):
            continue
        for sig in run.get("signatures") or []:
            if not isinstance(sig, dict):
                continue
            accounted = bool(sig.get("accounted"))
            if accounted and _suppress(snapshot):
                continue
            if run.get("open"):
                severity = "critical" if sig.get("exception") in CRITICAL_LOG_CLASSES else "warn"
            else:
                severity = "info"
            evidence = _log_evidence(logs, sig)
            evidence.update(
                {
                    "run_id": run.get("run_id"),
                    "item_id": run.get("item_id"),
                    "stage": run.get("stage"),
                    "run_status": run.get("status"),
                    "run_open": bool(run.get("open")),
                    "run_error_class": run.get("error_class"),
                    "run_error_detail": str(run.get("error_detail") or "")[:300],
                    "accounted": accounted,
                    "artifacts": list(run.get("artifacts") or [])[:4],
                }
            )
            out.append(
                Finding(
                    "log_run_fatal",
                    severity,
                    f"run:{run.get('run_id')}",
                    f"{sig.get('exception')}|{sig.get('digest')}",
                    evidence,
                )
            )
    return out


def log_signature_recurring(snapshot: dict[str, Any]) -> list[Finding]:
    """One signature in several distinct runs, regardless of stage.

    ``repeat_failure`` groups database rows by stage; this groups log bytes
    across runs, which is how a systemic defect shows itself when each stage
    records its own error class.
    """
    logs = _logs(snapshot)
    recur = _threshold(snapshot, "log_recur_runs", LOG_RECUR_RUNS)
    critical_at = _threshold(snapshot, "log_recur_critical_runs", LOG_RECUR_CRITICAL_RUNS)
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for run in (logs.get("runs") or {}).values():
        if not isinstance(run, dict):
            continue
        for sig in run.get("signatures") or []:
            if not isinstance(sig, dict):
                continue
            key = (str(sig.get("exception") or ""), str(sig.get("digest") or ""))
            held = groups.get(key)
            if held is None:
                held = groups[key] = {
                    "exception": key[0],
                    "message": sig.get("message"),
                    "digest": key[1],
                    "count": 0,
                    "runs": set(),
                    "items": set(),
                    "stages": set(),
                    "raw_lines": [],
                    "artifacts": [],
                    "first_at": sig.get("first_at") or "",
                    "last_at": sig.get("last_at") or "",
                    "accounted": True,
                }
            held["count"] += int(sig.get("count") or 0)
            held["runs"].add(str(run.get("run_id") or ""))
            if run.get("item_id"):
                held["items"].add(str(run["item_id"]))
            if run.get("stage"):
                held["stages"].add(str(run["stage"]))
            held["accounted"] = held["accounted"] and bool(sig.get("accounted"))
            held["raw_lines"] = (held["raw_lines"] + list(sig.get("raw_lines") or []))[:5]
            held["artifacts"] = (held["artifacts"] + list(run.get("artifacts") or []))[:4]
            if sig.get("first_at") and (not held["first_at"] or str(sig["first_at"]) < held["first_at"]):
                held["first_at"] = str(sig["first_at"])
            if sig.get("last_at") and str(sig["last_at"]) > held["last_at"]:
                held["last_at"] = str(sig["last_at"])
    out: list[Finding] = []
    for held in groups.values():
        if len(held["runs"]) < int(recur):
            continue
        if held["accounted"] and _suppress(snapshot):
            continue
        severity = "critical" if len(held["runs"]) >= int(critical_at) else "warn"
        evidence = _log_evidence(logs, held)
        evidence.update(
            {
                # The protocol's handoff reads ``item_id`` (the pair's affected
                # item) and ``run_ids``; the full set stays beside them.
                "item_id": (sorted(held["items"]) or [""])[0],
                "run_id": (sorted(held["runs"]) or [""])[0],
                "runs": sorted(held["runs"])[:20],
                "run_ids": sorted(held["runs"])[:20],
                "item_ids": sorted(held["items"])[:20],
                "stages": sorted(held["stages"]),
                "run_count": len(held["runs"]),
                "accounted": held["accounted"],
                "artifacts": held["artifacts"],
            }
        )
        out.append(
            Finding(
                "log_signature_recurring",
                severity,
                f"signature:{held['exception']}:{held['digest']}",
                "recurring",
                evidence,
            )
        )
    return out


def engine_stall(snapshot: dict[str, Any]) -> list[Finding]:
    """An engine artifact carries EngineLoopWatchdog stall diagnostics.

    The boot is still alive and may eventually answer, so this is an unhealthy
    measurement warning with the stack evidence, not a fabricated death.  It is
    deliberately not a ``log_run_fatal`` repair target: the perf receipt guard
    refuses the measured number and an operator sees the block's leaf frames.
    """
    logs = _logs(snapshot)
    out: list[Finding] = []
    for run in (logs.get("runs") or {}).values():
        if not isinstance(run, dict):
            continue
        stalls = run.get("stalls")
        if not isinstance(stalls, dict) or not stalls.get("present"):
            continue
        evidence = {
            "run_id": run.get("run_id"),
            "item_id": run.get("item_id"),
            "stage": run.get("stage"),
            "run_status": run.get("status"),
            "run_open": bool(run.get("open")),
            "count": int(stalls.get("count") or 0),
            "max_spent_s": float(stalls.get("max_spent_s") or 0.0),
            "total_spent_s": float(stalls.get("total_spent_s") or 0.0),
            "first_at": stalls.get("first_at"),
            "last_at": stalls.get("last_at"),
            "stages": list(stalls.get("stages") or []),
            "leaf_signature": str(stalls.get("leaf_signature") or ""),
            "leaf_frames": list(stalls.get("leaf_frames") or []),
            "samples": list(stalls.get("samples") or [])[:2],
            "files": [entry.get("path") for entry in stalls.get("files") or [] if isinstance(entry, dict)],
        }
        out.append(
            Finding(
                "engine_stall",
                "warn",
                f"run:{run.get('run_id')}",
                f"stalled|{stalls.get('leaf_signature') or 'engine-step'}",
                evidence,
            )
        )
    return out


def log_daemon_signature(snapshot: dict[str, Any]) -> list[Finding]:
    """The daemon's own ERROR/WARNING message repeated in the window."""
    logs = _logs(snapshot)
    daemon = logs.get("daemon") if isinstance(logs.get("daemon"), dict) else {}
    least = _threshold(snapshot, "log_daemon_count", LOG_DAEMON_COUNT)
    critical_at = _threshold(snapshot, "log_daemon_critical_count", LOG_DAEMON_CRITICAL_COUNT)
    out: list[Finding] = []
    for sig in daemon.get("signatures") or []:
        if not isinstance(sig, dict):
            continue
        count = int(sig.get("count") or 0)
        if count < int(least):
            continue
        severity = "critical" if count >= int(critical_at) else "warn"
        evidence = _log_evidence(logs, sig)
        evidence["logger"] = str(sig.get("exception") or "").split(".")[0]
        out.append(
            Finding(
                "log_daemon_signature",
                severity,
                f"daemon:{sig.get('exception')}",
                f"recurring|{sig.get('digest')}",
                evidence,
            )
        )
    return out


def log_source_stale(snapshot: dict[str, Any]) -> list[Finding]:
    """The daemon log file stopped while the journal kept receiving lines.

    A coverage warning, not a diagnosis: it says this pass's daemon evidence is
    the file only, which is the log-source analogue of ``unresolvable``.
    """
    logs = _logs(snapshot)
    limit = _threshold(snapshot, "log_source_stale_s", LOG_SOURCE_STALE_S)
    out: list[Finding] = []
    for source in logs.get("stale") or []:
        if not isinstance(source, dict):
            continue
        age = source.get("age_s")
        if age is None or float(age) < float(limit):
            continue
        if not source.get("journal_ok") or int(source.get("journal_lines") or 0) <= 0:
            continue
        out.append(
            Finding(
                "log_source_stale",
                "warn",
                f"source:{source.get('kind')}",
                "stale",
                {
                    "path": source.get("path"),
                    "age_s": int(age),
                    "journal_lines": int(source.get("journal_lines") or 0),
                    "stale_after_s": int(limit),
                    "summary": (
                        f"daemon log file is {int(age)}s old while the journal has "
                        f"{int(source.get('journal_lines') or 0)} recent lines"
                    ),
                },
            )
        )
    return out


def _teardown_record(run: dict[str, Any]) -> dict[str, Any]:
    """The teardown evidence a boot wrote into the stage run's ``output``."""
    output = run.get("output")
    if not isinstance(output, dict):
        return {}
    record = output.get("teardown")
    return record if isinstance(record, dict) else {}


def dirty_teardown(snapshot: dict[str, Any]) -> list[Finding]:
    """A boot whose teardown left survivors, or node telemetry still holding its task.

    The run's recorded before/after is the primary source: a dirty record names
    the survivors, the port conflicts, and the unverified ranks.  A run that
    recorded clean still links its task id to the node probe, so a container
    that reappeared after the assertion is caught by name.
    """
    now = float(snapshot["now"])
    grace = _threshold(snapshot, "dirty_teardown_grace_s", DIRTY_TEARDOWN_GRACE_S)
    out: list[Finding] = []
    ended: dict[str, tuple[str, float]] = {}
    dirty_tasks: set[str] = set()
    for run in snapshot.get("runs", []):
        record = _teardown_record(run)
        run_id = str(run.get("id") or "")
        dirty_class = str(run.get("error_class") or "") == "teardown_dirty"
        if not record and not dirty_class:
            continue
        finished = _epoch(run.get("finished_at"))
        age = max(0.0, now - (finished or _epoch(run.get("started_at"))))
        task_id = str(record.get("task_id") or "")
        if task_id and finished:
            ended[task_id] = (run_id, age)
        survivors = [
            f"{node}:{name}"
            for node, name in (record.get("survivors") or [])
            if isinstance(node, str) and isinstance(name, str)
        ]
        conflicts = [
            f"{c.get('node_id')}:{c.get('port')} {c.get('holder_kind')}"
            for c in (record.get("port_conflicts") or [])
            if isinstance(c, dict)
        ]
        unprobeable = [str(n) for n in (record.get("unprobeable_nodes") or [])]
        if record.get("clean") is True and not dirty_class:
            continue
        severity = "info" if age <= grace else "critical"
        reason = "; ".join(
            part
            for part in (
                f"survivors {', '.join(survivors)}" if survivors else "",
                f"port {', '.join(conflicts)}" if conflicts else "",
                f"unprobeable {', '.join(unprobeable)}" if unprobeable else "",
                str(run.get("error_detail") or "")[:200],
            )
            if part
        )
        if survivors or conflicts or unprobeable:
            dirty_tasks.add(task_id)
        out.append(
            Finding(
                "dirty_teardown",
                severity,
                f"run:{run_id}",
                f"{task_id}|{len(survivors)}|{len(conflicts)}|{len(unprobeable)}",
                {
                    "run_id": run_id,
                    "item_id": str(run.get("item_id") or ""),
                    "task_id": task_id,
                    "survivors": survivors,
                    "port_conflicts": conflicts,
                    "unprobeable_nodes": unprobeable,
                    "age_s": int(age),
                    "reason": reason or "teardown recorded a dirty result",
                },
            )
        )
    for node in snapshot.get("nodes") or []:
        node_id = str(node.get("node_id") or "")
        if not node_id:
            continue
        for name in node.get("running_containers") or []:
            match = _CONTAINER_TASK_RE.match(str(name).strip())
            if match is None:
                continue
            task_id = match.group("task")
            hit = ended.get(task_id)
            if hit is None or task_id in dirty_tasks:
                continue
            run_id, age = hit
            severity = "info" if age <= grace else "critical"
            out.append(
                Finding(
                    "dirty_teardown",
                    severity,
                    f"node:{node_id}",
                    task_id,
                    {
                        "node_id": node_id,
                        "container": str(name),
                        "task_id": task_id,
                        "run_id": run_id,
                        "age_s": int(age),
                        "reason": f"node still runs {name} from ended run {run_id}",
                    },
                )
            )
    return out


def _roles_settings(snapshot: dict[str, Any]) -> dict[str, Any]:
    settings = snapshot.get("settings")
    return settings if isinstance(settings, dict) else {}


def _role_choices(snapshot: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    choices = _roles_settings(snapshot).get("choices")
    choices = choices if isinstance(choices, dict) else {}
    tracks = choices.get("track") if isinstance(choices.get("track"), dict) else {}
    stages = choices.get("stage") if isinstance(choices.get("stage"), dict) else {}
    return tracks, stages


def role_default_fallback(snapshot: dict[str, Any]) -> list[Finding]:
    """One warning per role setting still falling through to the generic default.

    A stream row fires while any of its steps has no per-step choice; a step
    that inherits a configured stream default raises nothing. The five streamless
    steps get one row each. A worker with no explicit choice is a warning even
    on a shipped ceiling, because it has no budget tuned for its own work.
    """
    settings = _roles_settings(snapshot)
    generic = str(settings.get("default_model") or "")
    if not generic:
        # No generic default at all: ``role_default_missing`` reports that absence.
        return []
    track_choices, stage_choices = _role_choices(snapshot)
    out: list[Finding] = []
    for track, steps in ROLE_TRACKS.items():
        if track in track_choices:
            continue
        missing = [step for step in steps if step not in stage_choices]
        if not missing:
            continue
        out.append(
            Finding(
                "role_default_fallback",
                "warn",
                f"track:{track}",
                f"track.{track}",
                {
                    "setting": f"track.{track}",
                    "inherits": generic,
                    "steps": missing,
                    "reason": (
                        f"{len(missing)} {track} step(s) fall through to the generic "
                        f"default {generic}: {', '.join(missing)}"
                    ),
                },
            )
        )
    for stage in GLOBAL_ONLY:
        if stage in stage_choices:
            continue
        out.append(
            Finding(
                "role_default_fallback",
                "warn",
                f"stage:{stage}",
                f"stage.{stage}",
                {
                    "setting": f"stage.{stage}",
                    "inherits": generic,
                    "reason": (
                        f"{stage} is still on the generic default {generic}; "
                        f"add stage.{stage} to choose its slot"
                    ),
                },
            )
        )
    return out


def role_default_missing(snapshot: dict[str, Any]) -> list[Finding]:
    """Informational: a worker resolves to no model slot at all."""
    resolved = _roles_settings(snapshot).get("resolved")
    resolved = resolved if isinstance(resolved, dict) else {}
    out: list[Finding] = []
    for stage, row in sorted(resolved.items()):
        row = row if isinstance(row, dict) else {}
        if str(row.get("source") or "") != "none":
            continue
        out.append(
            Finding(
                "role_default_missing",
                "info",
                f"stage:{stage}",
                f"stage.{stage}|none",
                {
                    "setting": "default",
                    "slot": "",
                    "reason": (
                        f"{stage} resolves to no model slot; omp's own default "
                        "applies. Set roles.default or a per-worker choice."
                    ),
                },
            )
        )
    return out


def stage_budgets_unconfigured(snapshot: dict[str, Any]) -> list[Finding]:
    """Informational: a step has no budget-store row and runs on the shipped pair."""
    budget = snapshot.get("budget") or {}
    resolved = (budget.get("resolved") or {}).get("step") or {}
    missing = sorted(
        stage
        for stage, row in resolved.items()
        if str(((row or {}).get("max_cost_usd") or {}).get("source") or "") == "default"
    )
    if not missing:
        return []
    return [
        Finding(
            "stage_budgets_unconfigured",
            "info",
            "budget:levels.step",
            "empty",
            {
                "steps": missing,
                "reason": (
                    f"{', '.join(missing)} has no budget row; it runs on its shipped "
                    "cost and time ceiling. Set it on the budget page."
                ),
            },
        )
    ]


GAP_OPENING_STUCK_S = 600.0
GAP_DRAIN_ALERT_S = 21600.0
GAP_MISSED_RETENTION_S = 86400.0


def gap_state(snapshot: dict[str, Any]) -> list[Finding]:
    """Gap lifecycle health: stop failures, stuck states, drains, and failed starts.

    A gap closing while a loaned job drains is informational with its wait; only
    past ``gap_drain_alert_s`` does it warn. A workload start that exhausted its
    five attempts *after the window opened* is the one critical: the protected
    serve did not come back. A failed open — an unreadable pre-open fleet probe
    or a stop that did not prove the workload gone — warns with the fence still
    protecting.
    """
    from autofactory.gaprunner import MAX_START_ATTEMPTS

    now = float(snapshot["now"])
    drain_bound = _threshold(snapshot, "gap_drain_alert_s", GAP_DRAIN_ALERT_S)
    active = {
        str(lease.get("id")): lease
        for lease in snapshot.get("leases") or []
        if not lease.get("released_at")
    }
    loans: dict[str, list[str]] = {}
    for entry in snapshot.get("gap_audit_log") or []:
        if str(entry.get("action")) != "loan":
            continue
        lease_id = str(entry.get("lease_id") or "")
        if lease_id and lease_id in active:
            loans.setdefault(str(entry.get("gap_id") or ""), []).append(lease_id)
    out: list[Finding] = []
    for gap in snapshot.get("gaps") or []:
        if gap.get("cancelled_at"):
            continue
        gap_id = str(gap.get("id") or "")
        if not gap_id:
            continue
        state = str(gap.get("state") or "")
        attempts = int(gap.get("start_attempts") or 0)
        base = {
            "gap_id": gap_id,
            "fence_lease_id": str(gap.get("fence_lease_id") or ""),
            "state": state,
            "start_attempts": attempts,
            "window_start_at": gap.get("window_start_at"),
            "window_end_at": gap.get("window_end_at"),
        }
        signature_window = gap.get("window_start_at") or gap.get("start_at")
        if state == "failed" and attempts and gap.get("window_opened_at"):
            out.append(
                Finding(
                    "gap_state",
                    "critical",
                    f"gap:{gap_id}",
                    f"start-failed|{signature_window}",
                    {
                        **base,
                        "reason": (
                            f"workload start failed {attempts} time(s); the protected "
                            f"serve did not come back: {str(gap.get('last_error') or '')[:200]}"
                        ),
                    },
                )
            )
            continue
        if state == "failed":
            out.append(
                Finding(
                    "gap_state",
                    "warn",
                    f"gap:{gap_id}",
                    f"failed|{signature_window}",
                    {
                        **base,
                        "reason": (
                            "the window did not open; the fence still "
                            f"protects: {str(gap.get('last_error') or '')[:200]}"
                        ),
                    },
                )
            )
            continue
        if state == "opening":
            started = gap.get("window_start_at")
            age = now - float(started) if started is not None else 0.0
            if age > GAP_OPENING_STUCK_S:
                out.append(
                    Finding(
                        "gap_state",
                        "warn",
                        f"gap:{gap_id}",
                        f"opening-stuck|{signature_window}",
                        {
                            **base,
                            "age_s": int(age),
                            "reason": f"gap has been opening for {int(age)}s",
                        },
                    )
                )
            continue
        if state == "closing":
            draining = sorted(set(loans.get(gap_id, [])))
            if not draining:
                continue
            end = gap.get("window_end_at")
            wait = max(0.0, now - float(end)) if end is not None else 0.0
            out.append(
                Finding(
                    "gap_state",
                    "warn" if wait > drain_bound else "info",
                    f"gap:{gap_id}",
                    f"draining|{signature_window}",
                    {
                        **base,
                        "drain_wait_s": int(wait),
                        "leases": draining,
                        "reason": (
                            f"gap closed its window {int(wait)}s ago; "
                            f"{len(draining)} loaned lease(s) still drain"
                        ),
                    },
                )
            )
            continue
        if state == "open":
            end = gap.get("window_end_at")
            if end is None:
                end = gap.get("end_at")
            if end is not None and now >= float(end):
                overdue = max(0.0, now - float(end))
                out.append(
                    Finding(
                        "gap_state",
                        "warn",
                        f"gap:{gap_id}",
                        f"stuck-open|{signature_window}",
                        {
                            **base,
                            "overdue_s": int(overdue),
                            "reason": (
                                f"gap is still open {int(overdue)}s past its window; "
                                "placement is already refused"
                            ),
                        },
                    )
                )
    for entry in snapshot.get("gap_audit_log") or []:
        if str(entry.get("action")) != "missed":
            continue
        ended = entry.get("scheduled_end")
        stamped = _epoch(entry.get("ts"))
        if ended is not None:
            if now - float(ended) > GAP_MISSED_RETENTION_S:
                continue
        elif stamped and now - stamped > GAP_MISSED_RETENTION_S:
            continue
        out.append(
            Finding(
                "gap_state",
                "info",
                f"gap:{entry.get('gap_id')}",
                f"missed|{entry.get('scheduled_start')}",
                {
                    "gap_id": str(entry.get("gap_id") or ""),
                    "fence_lease_id": str(entry.get("fence_lease_id") or ""),
                    "scheduled_start": entry.get("scheduled_start"),
                    "scheduled_end": ended,
                    "observed_at": entry.get("observed_at"),
                    "reason": "a booked window elapsed without opening; the fence protected",
                },
            )
        )
    return out


def technical_failure(snapshot: dict[str, Any]) -> list[Finding]:
    """Technical failures grouped by class: one finding per class, never owner work.

    Live gates and failed runs are classified with the shared table. Owner gates,
    terminal items and items carrying a pending owner gate are skipped: those are
    the owner's decisions, not a repair the watcher may apply.
    """
    from autofactory import failure_classes
    from autofactory.gates import classify_gate

    items = {
        str(row.get("id") or ""): row
        for row in snapshot.get("items", [])
        if isinstance(row, dict)
    }
    owner_gated = {
        str(row.get("item_id") or "")
        for row in snapshot.get("gates", [])
        if isinstance(row, dict)
        and str(row.get("status") or "") in {"pending", "deferred"}
        and classify_gate(row) == "owner"
    }
    terminal = {
        item_id
        for item_id, row in items.items()
        if str(row.get("stage") or "") in TERMINAL_STAGES
        or str(row.get("status") or "") in {"done", "retired"}
    }
    groups: dict[str, dict[str, Any]] = {}

    def note(item_id: str, gate_id: str, text: str) -> None:
        if not item_id or item_id in terminal or item_id in owner_gated:
            return
        cls = failure_classes.classify(text)
        if cls is None:
            return
        entry = groups.setdefault(
            cls.name, {"class": cls, "items": {}}
        )["items"].setdefault(
            item_id,
            {"item_id": item_id, "gate_ids": [], "instruction": cls.instruction},
        )
        if gate_id and gate_id not in entry["gate_ids"]:
            entry["gate_ids"].append(gate_id)

    for gate in snapshot.get("gates", []):
        if not isinstance(gate, dict):
            continue
        if str(gate.get("status") or "") not in {"pending", "deferred"}:
            continue
        if classify_gate(gate) != "technical":
            continue
        details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
        text = " ".join(
            str(part)
            for part in (
                gate.get("summary"),
                details.get("evidence"),
                details.get("agent_reason"),
                details.get("exec_detail"),
                details.get("error"),
                details.get("question"),
            )
            if part
        )
        note(str(gate.get("item_id") or ""), str(gate.get("id") or ""), text)

    for run in snapshot.get("runs", []):
        if not isinstance(run, dict) or str(run.get("status") or "") != "failed":
            continue
        text = " ".join(
            str(part)
            for part in (run.get("error_class"), run.get("error_detail"))
            if part
        )
        note(str(run.get("item_id") or ""), "", text)

    out: list[Finding] = []
    for cls in failure_classes.CLASSES:
        group = groups.get(cls.name)
        if not group:
            continue
        entries = list(group["items"].values())
        out.append(
            Finding(
                detector="technical_failure",
                severity="warn",
                subject=f"class:{cls.name}",
                signature="open",
                evidence={
                    "class": cls.name,
                    "instruction": cls.instruction,
                    "item_id": entries[0]["item_id"],
                    "items": entries,
                    "reason": f"{len(entries)} item(s) failed with {cls.name}",
                },
            )
        )
    return out


DETECTORS = (
    stalled_item,
    dead_run,
    repeat_failure,
    loop,
    loop_with_defect,
    orphan_lease,
    stray_pause,
    deploy_drift,
    cadence_broken,
    aged_gate,
    capacity,
    shared_checkout_off_main,
    shared_clone_dirty,
    registry_freshness,
    pr_drain_stalled,
    flaky_gate,
    log_run_fatal,
    engine_stall,
    log_signature_recurring,
    log_daemon_signature,
    log_source_stale,
    dirty_teardown,
    role_default_fallback,
    role_default_missing,
    stage_budgets_unconfigured,
    technical_failure,
    gap_state,
)


WATCH_DETECTORS: tuple[str, ...] = tuple(
    detector.__name__ for detector in DETECTORS
)


def suppression_reason(finding: Finding, snapshot: dict[str, Any]) -> str:
    """Why a detector's candidate was withheld; empty when it was not.

    The handler evaluates the same snapshot with ``suppress: False`` and maps
    every extra candidate through this so ``last_detail`` counts by reason.
    """
    if finding.key in set(snapshot.get("suppressed_keys") or ()):
        return "operator_ack"
    if finding.detector == "log_run_fatal":
        return "run_outcome_recorded"
    if finding.detector == "log_signature_recurring":
        return "window_accounted"
    scheduler = _scheduler(snapshot)
    if finding.detector == "stalled_item":
        reason = _factory_block(snapshot)
        if reason:
            return reason
    if not scheduler.get("paused"):
        return ""
    if finding.detector == "stray_pause":
        actor = str(scheduler.get("actor") or "")
        if actor == "operator":
            return "operator_pause"
    return ""


def detectors(snapshot: dict[str, Any]) -> list[Finding]:
    """Run every detector over one snapshot, in the module's stable order."""
    out: list[Finding] = []
    for detector in DETECTORS:
        out.extend(detector(snapshot))
    return out