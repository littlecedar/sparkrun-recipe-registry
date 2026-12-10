"""Ten pure detectors over one read-only snapshot.

A detector never reads SQLite, the filesystem or a cluster: the handler builds
the snapshot and passes it in, so every rule is exercised by a fixture dict and
the same code runs in the daemon, the CLI, and a test.  Each rule returns zero or
more :class:`Finding`; ``detectors(snapshot)`` concatenates them in a stable
order.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from typing import Any

TERMINAL_STAGES = frozenset({"done", "retired"})
ACTIVE_STATUSES = frozenset({"queued", "running", "troubleshooting", "blocked"})
# Thresholds live here as defaults and may be overridden per snapshot.
STALLED_ITEM_S = 20 * 60.0
LOOP_WINDOW_S = 6 * 3600.0
LOOP_ENTRIES = 3
REPEAT_FAILURES = 3
DEPLOY_DRIFT_S = 30 * 60.0
DEPLOY_DRAIN_BOUND_S = 30 * 60.0
AGED_GATE_S = 24 * 3600.0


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


def stalled_item(snapshot: dict[str, Any]) -> list[Finding]:
    """An active item with no open run and no state change for 20 minutes.

    A paused scheduler suppresses the whole rule: nothing can be dispatched, so
    the pause itself is the state, not a defect on each item.
    """
    if _suppress(snapshot) and _scheduler(snapshot).get("paused"):
        return []
    now = float(snapshot["now"])
    limit = _threshold(snapshot, "stalled_item_s", STALLED_ITEM_S)
    running_items = {str(run.get("item_id")) for run in _open_runs(snapshot)}
    gated = _pending_gate_items(snapshot)
    out: list[Finding] = []
    for item in snapshot.get("items", []):
        item_id = str(item.get("id") or "")
        stage = str(item.get("stage") or "")
        status = str(item.get("status") or "")
        if (
            not item_id
            or stage in TERMINAL_STAGES
            or stage == "discovery"  # the operator's holding queue; never dispatched
            or status not in ACTIVE_STATUSES
        ):
            continue
        if item_id in gated or item_id in running_items:
            continue
        age = max(0.0, now - _epoch(item.get("updated_at")))
        if age <= limit:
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
    """A run the evidence ladder concluded is dead; quiet and unresolvable differ."""
    out: list[Finding] = []
    evidence = snapshot.get("run_evidence") or {}
    for run in _open_runs(snapshot):
        proof = evidence.get(str(run.get("id") or ""))
        if not isinstance(proof, dict):
            continue
        verdict = str(proof.get("verdict") or "")
        subject = f"run:{run.get('id')}"
        if verdict == "dead":
            out.append(
                Finding(
                    "dead_run",
                    "critical",
                    subject,
                    f"dead|{proof.get('task_id') or ''}",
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
    counts it as suppressed). A deploy-actor pause is critical unless a deploy
    run is live for it; a fence whose actor was never recorded is a warning.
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
    fence_at = float(deploy.get("drain_fence_at") or 0.0)
    recorded_at = float(deploy.get("drain_recorded_at") or 0.0)
    live = bool(fence_at) and fence_at >= (at or 0.0) and not (
        recorded_at and recorded_at >= fence_at
    )
    evidence = {
        "paused": True,
        "reason": reason,
        "actor": actor,
        "source": str(scheduler.get("source") or ""),
        "paused_at": str(scheduler.get("at") or ""),
        "age_s": None if age is None else int(age),
        "deploy_drain": "deploy" in reason.lower() or "drain" in reason.lower(),
        "deploy_live": live,
        "deploy_completed_at": int(recorded_at) if recorded_at else None,
    }
    if _suppress(snapshot) and actor == "operator":
        return []
    if _suppress(snapshot) and actor == "autofactory-deploy" and live:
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
        return [
            Finding(
                "stray_pause",
                "critical",
                "scheduler",
                f"deploy_drain|{int(at)}",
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


DETECTORS = (
    stalled_item,
    dead_run,
    repeat_failure,
    loop,
    orphan_lease,
    stray_pause,
    deploy_drift,
    cadence_broken,
    aged_gate,
    capacity,
    shared_checkout_off_main,
    flaky_gate,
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
    scheduler = _scheduler(snapshot)
    if not scheduler.get("paused"):
        return ""
    if finding.detector == "stalled_item":
        return "scheduler_paused"
    if finding.detector == "stray_pause":
        actor = str(scheduler.get("actor") or "")
        if actor == "operator":
            return "operator_pause"
        if actor == "autofactory-deploy":
            return "deploy_in_progress"
    return ""


def detectors(snapshot: dict[str, Any]) -> list[Finding]:
    """Run every detector over one snapshot, in the module's stable order."""
    out: list[Finding] = []
    for detector in DETECTORS:
        out.extend(detector(snapshot))
    return out