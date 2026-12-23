"""Read-only stall, starvation, and stuck-gate detection shared by supervisor and API.

A run is stalled only on positive evidence: it has produced no progress event and
no transcript output for ``stall_silence_s`` **and** the process that owned it is
gone. A silent run whose process is still alive is reported, never reaped.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable

from autofactory import dag
from autofactory.active_time import ActiveClock
from autofactory.gates import (
    classify_gate,
    delegated_owner_gate,
    is_tier3_technical,
    pending_gate_duplicates,
)
from autofactory.models import (
    GateStatus,
    HOLDING_STAGES,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
    utc_now_iso,
)


def _epoch(ts: str) -> float:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


WORKTREE_TIMEOUT_S = 2.0


def worktree_status(
    repo_dir: Path | str | None,
    *,
    timeout_s: float = WORKTREE_TIMEOUT_S,
    preview: int = 10,
) -> dict[str, Any]:
    """Best-effort read-only description of the serving worktree; never raises.

    The daemon runs from this worktree, so a restart loads whatever is on disk:
    tracked modifications mean half-landed code can go live. Untracked files are
    reported separately (``tracked_dirty``/``untracked_count``) so a scratch
    directory cannot fence a deploy while tracked edits still refuse one.
    Every git call is bounded so startup cannot hang on a wedged git.
    """
    result: dict[str, Any] = {
        "path": str(repo_dir) if repo_dir is not None else "",
        "state": "unknown",
        "head": "",
        "dirty": False,
        "count": 0,
        "paths": [],
        "tracked_dirty": False,
        "tracked_count": 0,
        "untracked_count": 0,
        "untracked_paths": [],
        "error": "",
    }
    if repo_dir is None:
        result["error"] = "no repo_dir configured"
        return result
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result["error"] = f"git timed out after {timeout_s}s"
        return result
    except OSError as exc:
        result["error"] = str(exc)[:200]
        return result
    if head.returncode != 0:
        result["error"] = "not a git worktree"
        return result
    result["head"] = head.stdout.strip()
    if status.returncode != 0:
        result["error"] = (status.stderr or "git status failed").strip()[:200]
        return result
    lines = [line for line in status.stdout.splitlines() if line.strip()]
    tracked = [line for line in lines if not line.startswith("?? ")]
    untracked = [line for line in lines if line.startswith("?? ")]
    result["dirty"] = bool(lines)
    result["count"] = len(lines)
    result["paths"] = [line[3:] if len(line) > 3 else line for line in lines[:preview]]
    result["tracked_dirty"] = bool(tracked)
    result["tracked_count"] = len(tracked)
    result["untracked_count"] = len(untracked)
    result["untracked_paths"] = [
        line[3:] if len(line) > 3 else line for line in untracked[:preview]
    ]
    result["state"] = "dirty" if lines else "clean"
    return result


@dataclass(frozen=True)
class RunStall:
    run_id: str
    item_id: str
    stage: str
    elapsed_s: float
    silence_s: float
    last_progress_at: str
    pid: int | None
    pid_alive: bool | None
    stalled: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "item_id": self.item_id,
            "stage": self.stage,
            "elapsed_s": int(self.elapsed_s),
            "silence_s": int(self.silence_s),
            "last_progress_at": self.last_progress_at,
            "pid": self.pid,
            "pid_alive": self.pid_alive,
            "stalled": self.stalled,
            "reason": self.reason,
        }


def _run_pid(run_log_path: str) -> int | None:
    if not run_log_path:
        return None
    pid_file = Path(run_log_path).with_suffix(".pid")
    try:
        return int(pid_file.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _last_progress(db: Any, run_id: str) -> tuple[str, float]:
    last = ""
    epoch = 0.0
    for event in db.list_recent_events(entity_type="stage_run", entity_id=run_id, limit=1000):
        if event.event_type == "stage_run.progress" and _epoch(event.ts) > epoch:
            last, epoch = event.ts, _epoch(event.ts)
    return last, epoch


def inspect_runs(
    db: Any,
    *,
    now: float | None = None,
    silence_s: float = 900.0,
    alive: Callable[[int], bool] | None = None,
) -> list[RunStall]:
    """Return one verdict for every open ``omp`` stage run."""
    ts = time.time() if now is None else float(now)
    probe = alive if alive is not None else pid_alive
    verdicts: list[RunStall] = []
    for run in db.list_stage_runs():
        if run.finished_at or run.runner_kind != "omp":
            continue
        started = _epoch(run.started_at)
        last_at, last_epoch = _last_progress(db, run.id)
        activity = max(started, last_epoch)
        try:
            activity = max(activity, Path(run.log_path).stat().st_mtime if run.log_path else 0.0)
        except OSError:
            pass
        silence = max(0.0, ts - activity)
        pid = _run_pid(run.log_path)
        alive_state = probe(pid) if pid is not None else None
        stalled = False
        if silence >= silence_s:
            if alive_state is False:
                stalled = True
                reason = (
                    f"no progress since {last_at or run.started_at} and pid {pid} is gone "
                    f"({int(silence)}s silent)"
                )
            elif alive_state is True:
                reason = f"pid {pid} is alive but silent for {int(silence)}s"
            else:
                reason = f"no pid recorded and no progress for {int(silence)}s (unverified)"
        else:
            reason = "active"
        verdicts.append(
            RunStall(
                run_id=run.id,
                item_id=run.item_id,
                stage=run.stage.value if hasattr(run.stage, "value") else str(run.stage),
                elapsed_s=max(0.0, ts - started),
                silence_s=silence,
                last_progress_at=last_at or run.started_at,
                pid=pid,
                pid_alive=alive_state,
                stalled=stalled,
                reason=reason,
            )
        )
    return verdicts


@dataclass(frozen=True)
class QueueWait:
    item_id: str
    title: str
    track: str
    stage: str
    since: str
    wait_s: float
    reason: str
    blocking_run_id: str
    blocking_item_id: str
    admitted: bool
    starved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "title": self.title,
            "track": self.track,
            "stage": self.stage,
            "since": self.since,
            "wait_s": int(self.wait_s),
            "reason": self.reason,
            "blocking_run_id": self.blocking_run_id,
            "blocking_item_id": self.blocking_item_id,
            "admitted": self.admitted,
            "starved": self.starved,
        }


def _held_nodes_label(node_ids: Any) -> str:
    """``node-31, node-32`` as ``node-31/32``: one readable lease in a sentence."""
    names = [str(node) for node in node_ids]
    stems = {name.rsplit("-", 1)[0] for name in names}
    if len(names) > 1 and len(stems) == 1:
        stem = stems.pop()
        return f"{stem}-{'/'.join(name.rsplit('-', 1)[-1] for name in names)}"
    return "/".join(names)


def _disabled_cap_sentence(
    limits_report: dict[str, Any] | None, key: str, label: str
) -> str:
    """Name a zero cap with its source, actor and timestamp when recorded."""
    row = next(
        (
            entry
            for entry in (limits_report or {}).get("disabled_caps") or []
            if isinstance(entry, dict) and entry.get("key") == key
        ),
        None,
    )
    if row is None:
        return f"Waiting: {label} disabled (cap 0)."
    details = [f"cap 0", f"source {row.get('source') or 'unknown'}"]
    actor = str(row.get("actor") or "")
    stamp = str(row.get("updated_at") or "")
    if actor:
        details.append(f"by {actor}")
    if stamp:
        details.append(f"at {stamp}")
    return f"Waiting: {label} disabled ({', '.join(details)})."


def explain_dispatch_hold(
    db: Any,
    item: Any,
    reason: str,
    *,
    limits_report: dict[str, Any] | None = None,
) -> str:
    """The scheduler's own skip decision as a number-carrying wait sentence.

    ``reason`` is the skip the last tick recorded for ``item``. Only capacity,
    cap and repeated-deferral holds are explained here: they are deliberate
    waits, never starvation (the item is rankable, it simply cannot start yet).
    Anything else returns ``""`` so the caller keeps its usual explanation.
    """
    head, _, body = reason.partition(":")
    if head == "insufficient_nodes":
        values = dict(part.split("=", 1) for part in body.split(",") if "=" in part)
        need = values.get("need", "")
        free = values.get("free", "")
        if not need or not free:
            return ""
        held = [
            f"{_held_nodes_label(lease.node_ids)} {lease.holder}"
            for lease in db.list_active_leases()
            if not lease.permanent and lease.node_ids
        ]
        tail = f" (leases: {', '.join(held)})" if held else ""
        noun = "node" if str(need) == "1" else "nodes"
        return f"Waiting for {need} free {noun}; {free} free{tail}."
    if head == "deferred":
        detail = body.strip() or "previous wait still holds"
        return f"Waiting: deferred — {detail}."
    counts = (limits_report or {}).get("counts") or {}
    if head == "at_track_limit" and limits_report:
        cap = (limits_report.get("tracks") or {}).get(body)
        active = (counts.get("tracks") or {}).get(body)
        if cap == 0:
            return _disabled_cap_sentence(
                limits_report, f"track.{body}", f"{body} track"
            )
        if cap is not None and active is not None:
            return f"Waiting: {body} track at {active}/{cap} running."
    elif head == "at_stage_limit" and limits_report:
        cap = (limits_report.get("stages") or {}).get(body)
        active = (
            counts.get("troubleshooting")
            if body == "troubleshooting"
            else (counts.get("stages") or {}).get(body)
        )
        if cap == 0:
            return _disabled_cap_sentence(
                limits_report, f"stage.{body}", f"{body} stage"
            )
        if cap is not None and active is not None:
            return f"Waiting: {body} stage at {active}/{cap} running."
    elif reason == "at_repair_limit" and limits_report:
        cap = limits_report.get("merge_repair")
        active = counts.get("repair")
        if cap is not None and active is not None:
            return f"Waiting: merge repairs at {active}/{cap} running."
    return ""


def queue_waits(
    db: Any,
    *,
    now: float | None = None,
    starve_s: float = 900.0,
    paused: bool = False,
    deploy_pending: bool = False,
    free_nodes: int | None = None,
    budget_stopped: bool = False,
    skip_reasons: dict[str, str] | None = None,
    scheduler_limits: dict[str, Any] | None = None,
) -> list[QueueWait]:
    """Explain every queued item: what it waits on and for how long."""
    ts = time.time() if now is None else float(now)
    items = db.list_items()
    running = [item for item in items if item.status is ItemStatus.RUNNING]
    oldest_running: dict[Track, Any] = {}
    for item in running:
        prior = oldest_running.get(item.track)
        if prior is None or _epoch(item.updated_at) < _epoch(prior.updated_at):
            oldest_running[item.track] = item
    gated: dict[str, str] = {}
    for status in (GateStatus.PENDING, GateStatus.DEFERRED):
        for gate in db.list_gates(status=status):
            gated.setdefault(gate.item_id, f"unresolved_gate:{gate.id}")

    waits: list[QueueWait] = []
    for item in items:
        if item.status is not ItemStatus.QUEUED:
            continue
        wait_s = max(0.0, ts - _epoch(item.updated_at))
        blocker_item = ""
        blocker_run = ""
        reason = ""
        holding = item.stage in HOLDING_STAGES
        if paused and not holding:
            reason = "scheduler_paused"
        elif deploy_pending and not holding:
            # A deploy gap fences dispatch but is not a starvation: the item is
            # waiting on the operator's deploy, not on fleet capacity.
            reason = "deploy_pending"
        elif item.id in gated:
            reason = gated[item.id]
        else:
            blockers = db.get_unresolved_blockers(item.id)
            if blockers:
                reason = "blocked_by:" + ",".join(b.id for b in blockers)
        if not reason and item.next_retry_at and item.next_retry_at > ts:
            reason = f"retry_backoff:{int(item.next_retry_at - ts)}s"
        if not reason and budget_stopped:
            # A budget hard stop is deliberate; never report it as starvation.
            reason = "spend_budget_reached"
        if not reason and skip_reasons:
            # Surface the scheduler's own dispatch decision (capacity or cap)
            # with its numbers instead of re-deriving it here.
            reason = explain_dispatch_hold(
                db,
                item,
                skip_reasons.get(item.id, ""),
                limits_report=scheduler_limits,
            )
        if not reason and holding:
            # Holding stages admit independently of dispatch pause; name the
            # stored refusal when intake recorded one.
            spec = item.spec if isinstance(item.spec, dict) else {}
            intake = spec.get("intake") if isinstance(spec.get("intake"), dict) else {}
            stored = str(intake.get("reason") or "").strip()
            reason = stored or f"not_yet_admitted:{item.stage.value}"
        if not reason:
            busy = oldest_running.get(item.track)
            if busy is not None:
                reason = f"waiting_behind:{busy.id}"
                blocker_item = busy.id
                open_runs = [
                    run for run in db.list_stage_runs(item_id=busy.id) if not run.finished_at
                ]
                if open_runs:
                    blocker_run = open_runs[-1].id
            else:
                reason = "waiting_for_free_slot"
        # Only the generic waiting reasons starve, and only for admitted items;
        # a capacity or cap hold is a deliberate wait, and holding-stage work
        # was never dispatched, so neither counts as starvation.
        admitted = not holding
        starved = admitted and reason.startswith("waiting_") and wait_s >= starve_s
        waits.append(
            QueueWait(
                item_id=item.id,
                title=item.title,
                track=item.track.value,
                stage=item.stage.value,
                since=item.updated_at,
                wait_s=wait_s,
                reason=reason,
                blocking_run_id=blocker_run,
                blocking_item_id=blocker_item,
                admitted=admitted,
                starved=starved,
            )
        )
    waits.sort(key=lambda w: w.wait_s, reverse=True)
    return waits


def stuck_gates(
    db: Any,
    *,
    now: float | None = None,
    stuck_s: float = 3600.0,
    blocked_reason: str = "",
) -> list[dict[str, Any]]:
    ts = time.time() if now is None else float(now)
    clock = ActiveClock(db)
    stuck: list[dict[str, Any]] = []
    for status in (GateStatus.PENDING, GateStatus.DEFERRED):
        for gate in db.list_gates(status=status):
            started = _epoch(gate.requested_at)
            age_s = clock.active_age(
                "stuck_gate",
                f"{gate.id}|{gate.requested_at}",
                now=ts,
                started=started or None,
                eligible=not blocked_reason,
                reason=blocked_reason,
            )
            if blocked_reason or age_s < stuck_s:
                continue
            stuck.append(
                {
                    "gate_id": gate.id,
                    "item_id": gate.item_id,
                    "gate_type": gate.gate_type.value,
                    "status": gate.status.value,
                    "requested_at": gate.requested_at,
                    "age_s": int(age_s),
                    "summary": gate.summary[:300],
                }
            )
    stuck.sort(key=lambda g: g["age_s"], reverse=True)
    return stuck


def recent_actions(db: Any, *, limit: int = 40) -> list[dict[str, Any]]:
    events = db.list_recent_events(limit=200)
    actions = []
    for event in events:
        if event.event_type in {
            "factory.stall",
            "factory.starve",
            "factory.parked",
            "factory.orphan_run",
        }:
            actions.append(
                {
                    "event_id": event.id,
                    "at": event.ts,
                    "event_type": event.event_type,
                    "entity_id": event.entity_id,
                    "payload": event.payload,
                }
            )
        if len(actions) >= limit:
            break
    return actions


def awaiting_without_owner_gate(db: Any) -> list[dict[str, Any]]:
    """Items parked awaiting approval with no actionable pending owner gate.

    Awaiting approval is the owner's queue, so an item in it with no pending
    owner gate is an invisible approval on any track.  Production work carried
    by a delegated support item waits queued (or blocked for a technical gate);
    ``production_waiting_on_delegation`` reports the delegated waits instead.
    """
    # One scan feeds every item: a per-item gate read turned the health snapshot
    # into one query per parked item.
    gates_by_item: dict[str, list[Any]] = {}
    for gate in db.list_gates():
        gates_by_item.setdefault(gate.item_id, []).append(gate)
    violations: list[dict[str, Any]] = []
    for item in db.list_items(status=ItemStatus.AWAITING_APPROVAL):
        item_gates = gates_by_item.get(item.id, [])
        if any(
            gate.status is GateStatus.PENDING and classify_gate(gate) == "owner"
            for gate in item_gates
        ):
            continue
        violations.append(
            {
                "item_id": item.id,
                "title": item.title,
                "track": item.track.value,
                "stage": item.stage.value,
                "gates": [
                    {
                        "id": gate.id,
                        "gate_type": gate.gate_type.value,
                        "status": gate.status.value,
                        "class": classify_gate(gate),
                    }
                    for gate in item_gates
                    if gate.status in (GateStatus.PENDING, GateStatus.DEFERRED)
                ],
            }
        )
    return violations


def duplicate_pending_gates(db: Any) -> list[dict[str, Any]]:
    """Item+stage pairs still carrying more than one pending gate.

    Recurrence signal: startup supersedes these, so a non-empty list later means
    a gate opened outside the open/dispatch paths.
    """
    return [
        {
            "item_id": row["item_id"],
            "stage": row["stage"],
            "kept_gate_id": row["kept_gate"].id,
            "superseded_gate_ids": [gate.id for gate in row["superseded"]],
        }
        for row in pending_gate_duplicates(db)
    ]


def stage_without_consumer(db: Any) -> list[dict[str, str]]:
    """Non-terminal cards sitting in a stage no pass consumes."""
    if not hasattr(db, "assert_stage_consumers"):
        return []
    return list(db.assert_stage_consumers())


def waiting_on_deploy(db: Any, *, deployed_head: str | None = None) -> list[dict[str, Any]]:
    """Support items waiting on a code deploy, and whether this build satisfies it."""
    from autofactory.identity import code_identity
    from autofactory.pipeline.support import deploy_wait_records

    head = code_identity() if deployed_head is None else str(deployed_head)
    rows: list[dict[str, Any]] = []
    for row in deploy_wait_records(db):
        item = row["item"]
        waited = row["waited_head"]
        rows.append(
            {
                "item_id": item.id,
                "title": item.title,
                "stage": item.stage.value,
                "status": item.status.value,
                "kind": row["kind"],
                "waited_head": waited,
                "deployed_head": head,
                "satisfied": bool(head) and waited != head,
            }
        )
    return rows


def production_waiting_on_delegation(db: Any) -> list[dict[str, Any]]:
    """Production items waiting while a support item carries their owner gate.

    A production item with a deferred owner gate sits ``queued`` at its stage
    (the transition guard never blocks it) or keeps an older
    ``awaiting_approval`` row; both are the expected shape of delegated work and
    are reported for visibility, never flagged as unhealthy.
    """
    waiting: list[dict[str, Any]] = []
    for item in db.list_items():
        if item.track is not Track.PRODUCTION:
            continue
        if item.status not in (ItemStatus.QUEUED, ItemStatus.AWAITING_APPROVAL):
            continue
        delegation = delegated_owner_gate(db, item.id)
        if delegation is None:
            continue
        support_item_id = delegation["support_item_id"]
        who = support_item_id or delegation["gate_id"]
        waiting.append(
            {
                "item_id": item.id,
                "title": item.title,
                "stage": item.stage.value,
                "status": item.status.value,
                "gate_id": delegation["gate_id"],
                "support_item_id": support_item_id,
                "sentence": f"waiting on delegated support item {who}",
            }
        )
    return waiting


def parked_items(db: Any) -> list[dict[str, Any]]:
    """Items stopped by the attempt bound, with the reason that stopped them."""
    parked: list[dict[str, Any]] = []
    for item in db.list_items(status=ItemStatus.PARKED.value):
        reason = ""
        for event in reversed(
            db.list_recent_events(entity_type="item", entity_id=item.id, limit=200)
        ):
            if event.event_type == "factory.parked":
                reason = str(event.payload.get("reason", ""))
                break
        parked.append(
            {
                "item_id": item.id,
                "title": item.title,
                "track": item.track.value,
                "stage": item.stage.value,
                "retry_count": item.retry_count,
                "last_error_sig": item.last_error_sig,
                "reason": reason or "parked",
                "parked_at": item.updated_at,
            }
        )
    return parked


def reservation_states(db: Any, *, now: float | None = None) -> list[dict[str, Any]]:
    """Live item leases (fleet reservations) and whether the item is dispatched."""
    ts = time.time() if now is None else float(now)
    rows: list[dict[str, Any]] = []
    for lease in db.list_active_leases(now=ts):
        if lease.permanent or not lease.item_id:
            continue
        item = db.get_item(lease.item_id)
        if item is None or item.stage in (Stage.DONE, Stage.RETIRED):
            continue
        dispatched = item.status is ItemStatus.RUNNING
        rows.append(
            {
                "item_id": item.id,
                "title": item.title,
                "gate_id": "",
                "stage": item.stage.value,
                "status": item.status.value,
                "node_cost": len(lease.node_ids),
                "tp": item.tp,
                "pp": item.pp,
                "approved_at": lease.acquired_at,
                "age_s": max(0, int(ts - _epoch(lease.acquired_at))),
                "leased": True,
                "dispatched": dispatched,
                "expires_at": (
                    datetime.fromtimestamp(lease.expires_at, timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    if lease.expires_at is not None
                    else ""
                ),
                "window_expired": False,
                "refused_boot": None,
                "reason": "" if dispatched else "reservation held but the item is not dispatched",
            }
        )
    rows.sort(key=lambda row: row["age_s"], reverse=True)
    return rows


def _needs_boot(item: Any, *, support_verification_boot: bool) -> bool:
    if item.track is Track.SUPPORT:
        if item.stage is not Stage.VERIFYING:
            return False
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        boot = support.get("verification_boot") if isinstance(support, dict) else None
        return support_verification_boot or bool(
            isinstance(boot, dict) and str(boot.get("recipe_path") or "").strip()
        )
    return item.stage is Stage.PERFORMANCE_ASSESSMENT


def blocking_boot_work(
    db: Any, *, support_verification_boot: bool = True
) -> list[dict[str, Any]]:
    """For every running item, the queued boot-requiring items waiting behind it."""
    items = db.list_items()
    queued_boot = [
        item
        for item in items
        if item.status is ItemStatus.QUEUED
        and _needs_boot(item, support_verification_boot=support_verification_boot)
    ]
    blocking: list[dict[str, Any]] = []
    for holder in items:
        if holder.status is not ItemStatus.RUNNING:
            continue
        behind = [
            item
            for item in queued_boot
            if item.track is holder.track and item.id != holder.id
        ]
        if not behind:
            continue
        blocking.append(
            {
                "item_id": holder.id,
                "title": holder.title,
                "stage": holder.stage.value,
                "track": holder.track.value,
                "blocking_boot_items": len(behind),
                "blocked_item_ids": [item.id for item in behind],
            }
        )
    blocking.sort(key=lambda row: row["blocking_boot_items"], reverse=True)
    return blocking


_RESOLVER_WORKING_STAGES: frozenset[str] = frozenset(
    {
        "fit_assessment",
        "pre_production",
        "performance_assessment",
        "inclusion_assessment",
        "researching",
        "authoring",
        "verifying",
    }
)
_SYSTEMIC_WINDOW_S = 24 * 3600.0


def _error_signature(run: Any, item: Any) -> str:
    sig = str(getattr(item, "last_error_sig", "") or "").strip()
    if sig:
        return sig
    detail = str(getattr(run, "error_detail", "") or "").strip()
    return detail.splitlines()[0][:200] if detail else ""


def resolver_candidates(
    db: Any,
    *,
    now: float | None = None,
    grace_s: float = 900.0,
    stuck_s: float = 3600.0,
    repeat_n: int = 3,
    blocked_reason: str = "",
) -> list[dict[str, Any]]:
    """Anomalies the routine triage loop structurally cannot fix.

    Four independent triggers: a tier-3 technical gate, a blocked item stuck at
    a working stage with no gate or live run, one repeated failure signature,
    and one defect class failing several distinct items. The daemon computes
    every key; the agent never supplies one.
    """
    ts = time.time() if now is None else float(now)
    active_clock = ActiveClock(db)
    active_eligible = not blocked_reason
    items = db.list_items()
    by_id = {item.id: item for item in items}
    gates = db.list_gates(status=GateStatus.PENDING)
    runs = db.list_stage_runs()
    deploy_waits = {row["item_id"] for row in waiting_on_deploy(db, deployed_head="")}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(candidate: dict[str, Any]) -> None:
        key = str(candidate.get("key") or "")
        if key and key not in seen:
            seen.add(key)
            out.append(candidate)

    for gate in gates:
        if not is_tier3_technical(gate) or blocked_reason:
            continue
        started = _epoch(gate.requested_at)
        age = active_clock.active_age(
            "resolver_gate",
            f"{gate.id}|{gate.requested_at}",
            now=ts,
            started=started or None,
            eligible=active_eligible,
            reason=blocked_reason,
        )
        if age < grace_s:
            continue
        item = by_id.get(gate.item_id)
        details = gate.details if isinstance(gate.details, dict) else {}
        failure = details.get("failure") if isinstance(details.get("failure"), dict) else {}
        stage = str(details.get("stage") or (item.stage.value if item else "") or "")
        error_class = str(
            details.get("error_class") or failure.get("error_class") or "technical"
        )
        _add(
            {
                "key": f"tier3:{gate.item_id}:{gate.id}",
                "family": f"{stage}:{error_class}",
                "kind": "tier3",
                "item_id": gate.item_id,
                "gate_id": gate.id,
                "evidence": {
                    "summary": str(gate.summary or "")[:500],
                    "stage": stage,
                    "error_class": error_class,
                    "age_s": int(age),
                    "gate_id": gate.id,
                },
            }
        )

    open_runs = {run.item_id for run in runs if not run.finished_at}
    gate_held = {gate.item_id for gate in db.list_gates(status=GateStatus.DEFERRED)} | {
        gate.item_id for gate in gates
    }
    for item in items:
        # PARKED is an explicit operator hold / attempt-bound review wait
        # (waits.py reports it as parked_review under operator_hold) and is
        # surfaced by parked_items(); waiting on a human is not a stuck item.
        if item.status is not ItemStatus.BLOCKED:
            continue
        if item.stage.value not in _RESOLVER_WORKING_STAGES:
            continue
        if blocked_reason:
            continue
        started = _epoch(item.updated_at)
        stuck_age = active_clock.active_age(
            "resolver_stuck",
            f"{item.id}|{item.updated_at}",
            now=ts,
            started=started or None,
            eligible=active_eligible,
            reason=blocked_reason,
        )
        if stuck_age < stuck_s:
            continue
        if item.id in gate_held or item.id in open_runs or item.id in deploy_waits:
            continue
        support = item.spec.get("support") if isinstance(item.spec, dict) else None
        if isinstance(support, dict) and support.get("deploy_required"):
            continue
        _add(
            {
                "key": f"stuck:{item.id}:{item.stage.value}",
                "family": f"{item.stage.value}:stuck",
                "kind": "stuck",
                "item_id": item.id,
                "gate_id": "",
                "evidence": {
                    "summary": (
                        f"stuck at {item.stage.value} for {int(stuck_age)}s: "
                        f"{item.last_error_sig or 'no recorded error'}"
                    ),
                    "stage": item.stage.value,
                    "status": item.status.value,
                    "last_error_sig": item.last_error_sig,
                },
            }
        )

    by_item: dict[str, list[Any]] = {}
    for run in runs:
        by_item.setdefault(run.item_id, []).append(run)
    current_failures: list[tuple[Any, Any]] = []
    for item_id, item_runs in by_item.items():
        item = by_id.get(item_id)
        if item is None or item.stage in (Stage.DONE, Stage.RETIRED):
            continue
        item_runs.sort(key=lambda run: (run.started_at, run.id))
        last_success = -1
        for index, run in enumerate(item_runs):
            if run.status == "succeeded":
                last_success = index
        groups: dict[tuple[str, str, str], list[Any]] = {}
        for run in item_runs[last_success + 1 :]:
            if run.status != "failed":
                continue
            current_failures.append((run, item))
            sig = _error_signature(run, item)
            groups.setdefault((run.stage.value, run.error_class or "error", sig), []).append(run)
        for (stage, error_class, sig), failed in groups.items():
            if len(failed) < repeat_n:
                continue
            _add(
                {
                    "key": f"sig:{stage}:{error_class}:{sig}",
                    "family": f"{stage}:{error_class}",
                    "kind": "repeat",
                    "item_id": item_id,
                    "gate_id": "",
                    "evidence": {
                        "summary": (
                            f"{len(failed)} identical {stage} failures: "
                            f"{error_class} {sig}"
                        )[:500],
                        "stage": stage,
                        "error_class": error_class,
                        "error_sig": sig,
                        "run_ids": [run.id for run in failed],
                        "item_id": item_id,
                    },
                }
            )

    window = ts - _SYSTEMIC_WINDOW_S
    systemic: dict[tuple[str, str, str], list[Any]] = {}
    for run, _item in current_failures:
        if _epoch(run.started_at) < window:
            continue
        error_class = run.error_class or "error"
        first_line = str(run.error_detail or "").splitlines()
        seed = first_line[0][:200] if first_line else error_class
        systemic.setdefault((run.stage.value, error_class, seed), []).append(run)
    for (stage, error_class, seed), failed in systemic.items():
        failed.sort(key=lambda run: (run.started_at, run.id))
        distinct: list[str] = []
        for run in failed:
            if run.item_id not in distinct:
                distinct.append(run.item_id)
        if len(distinct) < 2:
            continue
        digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
        _add(
            {
                "key": f"sys:{stage}:{error_class}:{digest}",
                "family": f"{stage}:{error_class}",
                "kind": "systemic",
                "item_id": distinct[0],
                "gate_id": "",
                "evidence": {
                    "summary": (
                        f"{len(distinct)} items fail {stage} with {error_class}: {seed}"
                    )[:500],
                    "stage": stage,
                    "error_class": error_class,
                    "item_ids": distinct,
                    "run_ids": [run.id for run in failed],
                },
            }
        )

    # A merge-queue ejection case stays an active anomaly while the merge job
    # still points at a live case; otherwise the resolver sweep would clear it
    # within seconds of opening.
    from autofactory import resolver as resolver_mod

    for item in items:
        if item.kind is not ItemKind.MERGE_PR:
            continue
        if item.stage in {Stage.DONE, Stage.RETIRED} or item.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if not resolver_mod.merge_queue_case_active(db, merge):
            continue
        case_item = by_id.get(str(merge.get("queue_resolver_case") or ""))
        if case_item is None:
            continue
        case = resolver_mod.case_spec(case_item)
        key = str(case.get("key") or "")
        if not key:
            continue
        family = str(case.get("family") or "merge_queue_ejection")
        _add(
            {
                "key": key,
                "family": family,
                "kind": "merge_queue",
                "item_id": item.id,
                "gate_id": "",
                "evidence": {
                    "summary": (
                        f"merge job {item.id} owns resolver case {case_item.id}: "
                        f"{merge.get('queue_ejection_class') or 'queue'} ejection "
                        f"{merge.get('queue_ejection_reason') or ''}"
                    )[:500],
                    "merge_item_id": item.id,
                    "case_item_id": case_item.id,
                    "pr_number": merge.get("pr_number") or 0,
                    "class": str(merge.get("queue_ejection_class") or ""),
                    "reason": str(merge.get("queue_ejection_reason") or ""),
                },
            }
        )
    return out


def snapshot(
    db: Any,
    *,
    now: float | None = None,
    paused: bool = False,
    stall_silence_s: float = 900.0,
    queue_starve_s: float = 900.0,
    support_queue_alert_depth: int = 3,
    gate_stuck_s: float = 3600.0,
    free_nodes: int | None = None,
    support_verification_boot: bool = True,
    scheduler_limits: dict[str, Any] | None = None,
    deploy_fence: Any = None,
    update_pending: dict[str, Any] | None = None,
    budget_stopped: bool = False,
    skip_reasons: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The health surface: stalled runs, starved items, stuck gates, recent actions."""
    ts = time.time() if now is None else float(now)
    deploy_info = (
        deploy_fence.to_dict()
        if deploy_fence is not None and getattr(deploy_fence, "pending", False)
        else None
    )
    deploy_error = str((deploy_info or {}).get("error") or "")
    update = update_pending or {}
    update_flag = bool(update.get("pending"))
    runs = inspect_runs(db, now=ts, silence_s=stall_silence_s)
    factory_blocked = (
        "scheduler_paused"
        if paused
        else "deploy_pending"
        if deploy_info is not None
        else "at_spend_budget"
        if budget_stopped
        else "cap_zero"
        if (scheduler_limits or {}).get("zero_caps")
        else "at_limit"
        if (scheduler_limits or {}).get("at_limit")
        else "insufficient_nodes"
        if free_nodes is not None and free_nodes <= 0
        else ""
    )
    active_clock = ActiveClock(db)
    item_rows: list[dict[str, Any]] = []
    for item in db.list_items(include_dismissed=True):
        row = item.to_dict()
        started = _epoch(item.updated_at)
        row["active_age_s"] = active_clock.active_age(
            "watch_item",
            f"{item.id}|{item.updated_at}",
            now=ts,
            started=started or None,
            eligible=not factory_blocked,
            reason=factory_blocked,
        )
        item_rows.append(row)
    waits = queue_waits(
        db,
        now=ts,
        starve_s=queue_starve_s,
        paused=paused,
        deploy_pending=deploy_info is not None,
        free_nodes=free_nodes,
        budget_stopped=budget_stopped,
        skip_reasons=skip_reasons,
        scheduler_limits=scheduler_limits,
    )
    support_waits = [w for w in waits if w.track == Track.SUPPORT.value]
    starved = [w for w in waits if w.starved]
    not_yet_admitted = [w for w in waits if not w.admitted]
    gates = stuck_gates(
        db, now=ts, stuck_s=gate_stuck_s, blocked_reason=factory_blocked
    )
    parked = parked_items(db)
    tasks = db.list_scheduled_tasks() if hasattr(db, "list_scheduled_tasks") else []
    failing_tasks = [t for t in tasks if t.last_outcome in {"failed", "timed_out"}]
    awaiting_violations = awaiting_without_owner_gate(db)
    gate_duplicates = duplicate_pending_gates(db)
    stage_orphans = stage_without_consumer(db)
    deploy_waits = waiting_on_deploy(db)
    production_delegated = production_waiting_on_delegation(db)
    reservations = reservation_states(db, now=ts)
    idle_reservations = [row for row in reservations if row["reason"]]
    blocking = blocking_boot_work(
        db, support_verification_boot=support_verification_boot
    )
    dag_unreachable = dag.unreachable(db)
    dead_ends = dag.dead_ends(db)
    stalled = [r for r in runs if r.stalled]
    silent = [
        r
        for r in runs
        if not r.stalled and r.pid_alive is True and r.silence_s >= stall_silence_s
    ]
    depth_alert = len(support_waits) > support_queue_alert_depth
    unhealthy = bool(
        stalled
        or starved
        or gates
        or depth_alert
        or parked
        or awaiting_violations
        or gate_duplicates
        or stage_orphans
        or idle_reservations
        or dag_unreachable
        or dead_ends
        or deploy_info is not None
        or update_flag
        or failing_tasks
        or budget_stopped
    )
    banner = ""
    if budget_stopped:
        banner = (
            "Spend budget reached: new dispatch is stopped until the budget "
            "is raised or the window rolls over"
        )
    elif stalled:
        banner = f"{len(stalled)} stalled run(s) failed and retried automatically"
    elif awaiting_violations:
        banner = (
            f"{len(awaiting_violations)} item(s) awaiting approval without a pending "
            "owner gate; repair them (see awaiting_without_owner_gate)"
        )
    elif gate_duplicates:
        banner = (
            f"{len(gate_duplicates)} item/stage pair(s) carry duplicate pending gates; "
            "repair them (see duplicate_pending_gates)"
        )
    elif stage_orphans:
        banner = (
            f"{len(stage_orphans)} item(s) sit in a stage with no consumer; "
            "route or retire them (see stage_without_consumer)"
        )
    elif idle_reservations:
        banner = (
            f"{len(idle_reservations)} reservation(s) held but the item is not dispatched"
        )
    elif parked:
        banner = f"{len(parked)} item(s) parked at the attempt bound"
    elif starved:
        banner = f"{len(starved)} queued item(s) waiting beyond {int(queue_starve_s)}s"
    elif depth_alert:
        banner = f"support queue depth {len(support_waits)} exceeds {support_queue_alert_depth}"
    elif dag_unreachable:
        banner = (
            f"{len(dag_unreachable)} item(s) cannot be placed on the DAG; "
            "repair them (see dag_unreachable)"
        )
    elif dead_ends:
        banner = f"{len(dead_ends)} item(s) have no next action (see dag_dead_ends)"
    elif gates:
        banner = f"{len(gates)} gate(s) waiting longer than {int(gate_stuck_s)}s"
    cap_skips = (scheduler_limits or {}).get("at_limit") or {}
    if cap_skips:
        held = sum(cap_skips.values())
        first = sorted(cap_skips)[0]
        cap_note = f"{held} item(s) held by scheduler cap ({first})"
        banner = f"{banner}; {cap_note}" if banner else cap_note
    notes: list[str] = []
    disabled_caps = [
        row
        for row in (scheduler_limits or {}).get("disabled_caps") or []
        if isinstance(row, dict)
    ]
    if disabled_caps:
        described = []
        for row in disabled_caps:
            name = str(row.get("stage") or row.get("track") or row.get("key") or "")
            source = str(row.get("source") or "")
            actor = str(row.get("actor") or "")
            stamp = str(row.get("updated_at") or "")
            detail = f"{name}={int(row.get('value') or 0)} source={source}"
            if actor:
                detail += f" actor={actor}"
            if stamp:
                detail += f" at={stamp}"
            described.append(detail)
        notes.append("cap disabled: " + ", ".join(described))
    if deploy_error:
        notes.append(f"deploy fence error: {deploy_error}")
    if update_flag:
        notes.append(
            "update pending: "
            f"{str(update.get('deployed') or '')[:12]} → "
            f"{str(update.get('target') or '')[:12]}"
        )
    if failing_tasks:
        names = ", ".join(task.name for task in failing_tasks[:2])
        more = " and more" if len(failing_tasks) > 2 else ""
        notes.append(f"scheduled task {names}{more} last run failed")
    prefix = "; ".join(notes)
    if prefix:
        banner = f"{prefix}; {banner}" if banner else prefix
    return {
        "generated_at": utc_now_iso(),
        "now": ts,
        "scheduler_paused": paused,
        "budget_stopped": budget_stopped,
        "deploy_pending": deploy_info is not None,
        "free_nodes": free_nodes,
        "factory_blocked": factory_blocked,
        "deploy": deploy_info,
        "update_pending": update_pending,
        "unhealthy": unhealthy,
        "banner": banner,
        "stalled_runs": [r.to_dict() for r in stalled],
        "silent_runs": [r.to_dict() for r in silent],
        "starved_items": [w.to_dict() for w in starved],
        "not_yet_admitted_items": [w.to_dict() for w in not_yet_admitted],
        "parked_items": parked,
        "awaiting_without_owner_gate": awaiting_violations,
        "duplicate_pending_gates": gate_duplicates,
        "stage_without_consumer": stage_orphans,
        "waiting_on_deploy": deploy_waits,
        "production_waiting_on_delegation": production_delegated,
        "reservations": reservations,
        "blocking": blocking,
        "queue": {
            "support_depth": len(support_waits),
            "support_alert_depth": support_queue_alert_depth,
            "depth_alert": depth_alert,
            "support_oldest_wait_s": int(support_waits[0].wait_s) if support_waits else 0,
            "production_depth": len(waits) - len(support_waits),
            "not_yet_admitted_depth": len(not_yet_admitted),
        },
        "waiting_items": [w.to_dict() for w in waits],
        "items": item_rows,
        "dag_unreachable": dag_unreachable,
        "dag_dead_ends": dead_ends,
        "stuck_gates": gates,
        "recent_actions": recent_actions(db),
        "scheduler_limits": scheduler_limits,
    }
