"""The allowlisted repairs, each refusing outside its own precondition.

The list is deliberately closed: state a run or a row, or close an item on a
verdict its delegated card already returned; never dispatch, resume, change a
budget, edit a repository, deploy or arm anything. Every applied repair writes
its finding's evidence into the event log, and every refusal returns the reason
instead of acting on a guess.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Iterable

from autofactory import failure_classes, gates
from autofactory.fleet import reap_and_verify, stop_detached_launcher
from autofactory.logs import tail_capped
from autofactory.models import (
    TERMINAL_STAGES,
    ConflictError,
    GateStatus,
    InvalidTransitionError,
    ItemKind,
    ItemStatus,
    Stage,
)
from autofactory.watch.detectors import Finding
from autofactory.watch.evidence import epoch

REPAIRS = (
    "requeue_item",
    "fail_dead_run",
    "fail_fatal_run",
    "clear_orphan_lease",
    "fail_cadence",
    "self_repair_failure",
    "apply_terminal_verdict",
)


@dataclass(frozen=True)
class RepairResult:
    repair: str
    applied: bool
    detail: str
    refusal: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repair": self.repair,
            "applied": self.applied,
            "detail": self.detail,
            "refusal": self.refusal,
        }


def _refuse(repair: str, why: str) -> RepairResult:
    return RepairResult(repair, False, "", refusal=why[:300])


def _record(db: Any, finding: Finding, repair: str, detail: str) -> None:
    db.append_event(
        "watch_finding",
        finding.key,
        "watch.repair_applied",
        actor="watch",
        payload={
            "repair": repair,
            "detail": detail[:500],
            "detector": finding.detector,
            "subject": finding.subject,
            "evidence": finding.evidence,
        },
    )


def _item_row(snapshot: dict[str, Any], item_id: str) -> dict[str, Any] | None:
    for item in snapshot.get("items", []):
        if str(item.get("id") or "") == item_id:
            return item
    return None


def _pending_gates(snapshot: dict[str, Any], item_id: str) -> list[dict[str, Any]]:
    return [
        gate
        for gate in snapshot.get("gates", [])
        if str(gate.get("item_id") or "") == item_id
        and str(gate.get("status") or "") in {"pending", "deferred"}
    ]


def _open_run(snapshot: dict[str, Any], item_id: str) -> dict[str, Any] | None:
    for run in snapshot.get("open_runs", snapshot.get("runs", [])):
        if str(run.get("item_id") or "") == item_id and not run.get("finished_at"):
            return run
    return None


def requeue_item(db: Any, finding: Finding, snapshot: dict[str, Any]) -> RepairResult:
    """Return a stalled or gate-less awaiting item to its queue; refuses an open gate or run."""
    item_id = str(finding.evidence.get("item_id") or "")
    item = _item_row(snapshot, item_id)
    if item is None:
        return _refuse("requeue_item", f"item {item_id} is not in the snapshot")
    if str(item.get("stage") or "") in TERMINAL_STAGES:
        return _refuse("requeue_item", f"item {item_id} is terminal")
    status = str(item.get("status"))
    if status not in {"queued", "running", "troubleshooting", "blocked", "awaiting_approval"}:
        return _refuse("requeue_item", f"item {item_id} is {status}")
    if status == "queued":
        return _refuse("requeue_item", f"item {item_id} is already queued")
    gates = _pending_gates(snapshot, item_id)
    if gates:
        return _refuse("requeue_item", f"item {item_id} has an open gate {gates[0].get('id')}")
    if _open_run(snapshot, item_id) is not None:
        return _refuse("requeue_item", f"item {item_id} still owns an open run")
    current = db.get_item(item_id)
    if current is None:
        return _refuse("requeue_item", f"item {item_id} is not in the store")
    if current.kind is ItemKind.MERGE_PR:
        return _refuse(
            "requeue_item",
            f"item {item_id} is a merge job; its own retry path owns it",
        )
    try:
        db.transition_item(
            item_id,
            to_status=ItemStatus.QUEUED,
            expected_version=current.version,
            actor="watch",
            reason="watch: item re-queued (no open gate, no open run)",
        )
    except (ConflictError, InvalidTransitionError, ValueError) as exc:
        return _refuse("requeue_item", f"item {item_id} could not be re-queued: {exc}")
    detail = f"item {item_id} re-queued from {item.get('stage')}/{status}"
    _record(db, finding, "requeue_item", detail)
    return RepairResult("requeue_item", True, detail)


def run_lease(leases: Iterable[dict[str, Any]], run_id: str) -> dict[str, Any] | None:
    """The held lease whose launch record names this run or one of its legs."""
    for lease in leases:
        if lease.get("released_at") or str(lease.get("purpose") or "") == "fence":
            continue
        meta = lease.get("launch_meta")
        launched = str((meta if isinstance(meta, dict) else {}).get("run_id") or "")
        if launched == run_id or launched.startswith(f"{run_id}-"):
            return lease
    return None


def _run_lease(snapshot: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    return run_lease(snapshot.get("leases", []), run_id)


def _stop_dead_boot(lease: dict[str, Any], transport: Any) -> tuple[bool, str, str]:
    """Stop a dead run's boot through the executor's own teardown path.

    Returns ``(clean, task_id, detail)``; ``clean`` only when the detached
    launcher is verified stopped, every leased node probed and zero containers
    survived the scoped stop.  The detail names every stop, probe or launcher
    failure.
    """
    meta = lease.get("launch_meta") if isinstance(lease.get("launch_meta"), dict) else {}
    task_id = str(meta.get("sparkrun_task_id") or "").strip()
    recipe_label = str(meta.get("remote_recipe_path") or "").strip()
    stage_dir = str(meta.get("remote_stage_dir") or "").strip()
    node_ids = [str(nid) for nid in (meta.get("node_ids") or lease.get("node_ids") or [])]
    fleet_config = getattr(transport, "fleet_config", None)
    if transport is None or fleet_config is None:
        return False, task_id, "no fleet transport to stop the recorded boot"
    if not task_id and not recipe_label:
        return False, task_id, "lease records no launch identity to stop"
    if not node_ids:
        return False, task_id, "lease records no node to probe"
    try:
        nodes = [fleet_config.node_by_id(nid) for nid in node_ids]
    except Exception as exc:  # noqa: BLE001 - an unresolvable node keeps the lease held
        return False, task_id, f"unknown leased node: {type(exc).__name__}: {exc}"
    errors: list[str] = []
    launcher_ok = True
    if stage_dir:
        try:
            launcher = stop_detached_launcher(stage_dir, transport)
            launcher_ok = launcher.stopped
            if not launcher_ok:
                errors.append(f"launcher-stop({launcher.state}): {launcher.detail}")
        except Exception as exc:  # noqa: BLE001 - the reap below still owns the containers
            launcher_ok = False
            errors.append(f"launcher-stop: {type(exc).__name__}: {exc}")
    try:
        reap = reap_and_verify(
            nodes,
            transport,
            recipe_label=recipe_label or None,
            task_id=task_id or None,
        )
    except Exception as exc:  # noqa: BLE001 - an unverifiable teardown is never clean
        return False, task_id, "; ".join([*errors, f"reap: {type(exc).__name__}: {exc}"])
    for stop in reap.stop_results:
        if not stop.ok:
            errors.append(f"sparkrun-stop({stop.task_id}): rc={stop.returncode} {stop.detail}")
    for node_id, name in reap.survivors:
        errors.append(f"survivor({node_id}): {name}")
    for node_id in reap.unprobeable_nodes:
        errors.append(f"unprobeable({node_id}): teardown could not be verified")
    if not reap.clean or not launcher_ok:
        return False, task_id, "; ".join(errors) or "a container survived the reap"
    return True, task_id, "; ".join(errors)


def stop_run_boot(
    db: Any,
    lease: dict[str, Any],
    *,
    transport: Any,
    actor: str,
    why: str,
    run_id: str,
) -> dict[str, Any]:
    """Stop a finished run's recorded boot; release its lease only when provably gone.

    ``why`` names the sweep in the release reason.  A stop that cannot be
    verified keeps the lease for the orphan-lease repair and its failure rides
    the returned teardown record.
    """
    lease_id = str(lease.get("id") or "")
    clean, task_id, stop_detail = _stop_dead_boot(lease, transport)
    teardown: dict[str, Any] = {
        "clean": clean,
        "task_id": task_id,
        "lease_id": lease_id,
        "detail": stop_detail,
    }
    if clean:
        try:
            db.release_lease(
                lease_id,
                actor=actor,
                reason=(
                    f"{actor}: {why} {run_id} stopped its boot "
                    f"({task_id or 'recorded recipe label'})"
                ),
            )
        except ConflictError:
            pass  # a concurrent pass released it; the stop proved the boot gone
        except Exception as exc:  # noqa: BLE001 - the run still fails; the lease waits
            teardown["clean"] = False
            teardown["detail"] = "; ".join(
                part
                for part in (stop_detail, f"release: {type(exc).__name__}: {exc}")
                if part
            )
    if not teardown["clean"]:
        teardown["left_to"] = "orphan_lease"
    return teardown


def _stop_run_boot(
    db: Any, snapshot: dict[str, Any], run_id: str, *, transport: Any, why: str
) -> dict[str, Any]:
    """Stop a failed run's recorded boot; release its lease only when provably gone."""
    lease = _run_lease(snapshot, run_id)
    if lease is None:
        return {}
    return stop_run_boot(
        db, lease, transport=transport, actor="watch", why=why, run_id=run_id
    )


def teardown_note(teardown: dict[str, Any]) -> str:
    """The failed-run detail's sentence for a stopped or left-behind boot."""
    if not teardown:
        return ""
    if teardown["clean"]:
        return (
            f"; boot {teardown['task_id'] or 'unrecorded'} stopped and "
            f"lease {teardown['lease_id']} released"
        )
    return (
        f"; boot not stopped ({teardown['detail']}); "
        f"lease {teardown['lease_id']} left to the orphan-lease repair"
    )


def fail_dead_run(
    db: Any, finding: Finding, snapshot: dict[str, Any], *, transport: Any = None
) -> RepairResult:
    """Fail a run only on the ladder's dead or stalled conclusion; silence never qualifies.

    The verdict fires while the boot's container may still be up, and the
    executor releases its lease only on a clean teardown of its own pass — so a
    dead run is stopped before it is failed: the detached launcher's process
    group, then the scoped ``sparkrun stop`` and zero-survivor re-probe the
    executor runs.  The lease is released only when the boot is provably gone;
    otherwise the stop failure rides the failed run's teardown record and the
    lease is left to the orphan-lease repair.
    """
    run_id = str(finding.evidence.get("run_id") or "")
    verdict = str(finding.evidence.get("verdict") or "")
    if verdict not in {"dead", "stalled"}:
        return _refuse(
            "fail_dead_run",
            f"run {run_id} is {finding.evidence.get('verdict')!r}, not dead or stalled",
        )
    run = next(
        (r for r in snapshot.get("runs", []) if str(r.get("id") or "") == run_id), None
    )
    if run is None or run.get("finished_at"):
        return _refuse("fail_dead_run", f"run {run_id} is not open")
    item_id = str(run.get("item_id") or "")
    reason = str(finding.evidence.get("reason") or "watch: run has no live owner")[:300]
    oom = str(finding.evidence.get("oom_verdict") or "")
    if oom and oom != "unknown":
        reason = f"oom_verdict={oom}: {reason}"[:300]
    teardown = _stop_run_boot(db, snapshot, run_id, transport=transport, why="dead run")
    db.finish_stage_run(
        run_id,
        status="failed",
        error_class="watch_stalled_run" if verdict == "stalled" else "watch_dead_run",
        error_detail=reason,
        output={"teardown": teardown} if teardown else None,
        actor="watch",
    )
    item = _item_row(snapshot, item_id)
    if (
        item is not None
        and str(item.get("status")) == "running"
        and str(item.get("stage")) not in TERMINAL_STAGES
    ):
        try:
            db.transition_item(
                item_id,
                to_stage=Stage(str(item.get("stage"))),
                to_status=ItemStatus.QUEUED,
                actor="watch",
                reason=f"watch: run {run_id} was {verdict}; re-queued at {item.get('stage')}",
            )
        except (ConflictError, InvalidTransitionError):
            pass
    detail = f"run {run_id} failed as {verdict}: {reason}"
    detail += teardown_note(teardown)
    _record(db, finding, "fail_dead_run", detail)
    return RepairResult("fail_dead_run", True, detail)


def clear_orphan_lease(db: Any, finding: Finding, snapshot: dict[str, Any]) -> RepairResult:
    """Release a lease whose item is terminal/missing, or expired and held empty."""
    lease_id = str(finding.evidence.get("lease_id") or "")
    reason = str(finding.evidence.get("reason") or "")
    if reason not in {"item_missing", "item_terminal", "expired_held"}:
        return _refuse("clear_orphan_lease", f"lease {lease_id} has no orphan evidence")
    lease = next(
        (row for row in snapshot.get("leases", []) if str(row.get("id") or "") == lease_id),
        None,
    )
    if lease is None or lease.get("released_at"):
        return _refuse("clear_orphan_lease", f"lease {lease_id} is not held")
    if str(lease.get("purpose") or "") == "fence":
        return _refuse("clear_orphan_lease", f"lease {lease_id} is a fence; never cleared")
    if reason == "expired_held" and str(lease.get("workload") or "").strip():
        return _refuse(
            "clear_orphan_lease", f"lease {lease_id} carries workload {lease.get('workload')!r}"
        )
    db.release_lease(
        lease_id,
        actor="watch",
        reason=f"watch: orphan lease ({reason}); item {lease.get('item_id') or 'none'}",
    )
    detail = f"lease {lease_id} released ({reason})"
    _record(db, finding, "clear_orphan_lease", detail)
    return RepairResult("clear_orphan_lease", True, detail)


def fail_cadence(db: Any, finding: Finding, snapshot: dict[str, Any]) -> RepairResult:
    """Move a task whose next run predates its own failure to finish + interval."""
    name = str(finding.evidence.get("name") or "")
    if str(finding.evidence.get("reason") or "") != "next_run_predates_failure":
        return _refuse("fail_cadence", f"task {name} has no predating cadence")
    task = next(
        (row for row in snapshot.get("scheduled", []) if str(row.get("name") or "") == name),
        None,
    )
    if task is None:
        return _refuse("fail_cadence", f"task {name} is not in the snapshot")
    finished = epoch(task.get("last_finished_at"))
    interval = int(task.get("interval_s") or 0)
    next_run = float(task.get("next_run_at") or 0.0)
    if not finished or interval < 60 or next_run >= finished:
        return _refuse("fail_cadence", f"task {name} cadence is not broken")
    target = finished + interval
    db.set_scheduled_next_run(
        name, target, actor="watch", reason="watch: next run predated its own failure"
    )
    detail = f"task {name} next run moved to finish + {interval}s"
    _record(db, finding, "fail_cadence", detail)
    return RepairResult("fail_cadence", True, detail)


def _stamp_receipt(run_dir: str, *, line: str, offset: Any) -> None:
    """Record the fatal evidence in a receipt already on disk; never creates one."""
    from autofactory.benchmarks.receipts import (
        boot_failure_class,
        receipt_failure_class,
        write_receipt_json,
    )

    path = Path(run_dir) / "receipt.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    payload["fatal_line"] = line
    payload["fatal_offset"] = offset
    try:
        known = receipt_failure_class(payload)
    except ValueError:
        known = ""
    if not known:
        payload["failure_class"] = boot_failure_class(fatal_line=line)
    try:
        write_receipt_json(Path(run_dir), payload)
    except OSError:
        return


def fail_fatal_run(
    db: Any, finding: Finding, snapshot: dict[str, Any], *, transport: Any = None
) -> RepairResult:
    """Fail an open run on a fatal line in its own log, after stopping its boot.

    The line and its byte offset go into the run's failure text and, when a
    receipt is already on disk, into its failure class.  The boot's container
    may still be up, so it is stopped through the executor's own teardown path
    and the lease released only when the stop is verified; an unverified stop
    keeps the lease and rides the failed run's teardown record.  A second pass
    refuses: the run is no longer open, so the repair is idempotent.
    """
    run_id = str(finding.evidence.get("run_id") or "")
    line = str(finding.evidence.get("line") or "").strip()
    if not line:
        return _refuse("fail_fatal_run", f"finding on {run_id or '?'} carries no fatal line")
    run = next(
        (row for row in snapshot.get("runs", []) if str(row.get("id") or "") == run_id), None
    )
    getter = getattr(db, "get_stage_run", None)
    current = getter(run_id) if callable(getter) else None
    if (
        run is None
        or run.get("finished_at")
        or (current is not None and current.finished_at)
    ):
        return _refuse("fail_fatal_run", f"run {run_id} is not open")
    artifact = str(finding.evidence.get("artifact") or "")
    offset = finding.evidence.get("offset")
    where = f"{artifact}+{offset}" if artifact else f"offset {offset}"
    reason = tail_capped(f"fatal line at {where}: {line}", max_lines=4, max_chars=2000)
    item_id = str(run.get("item_id") or "")
    teardown = _stop_run_boot(
        db, snapshot, run_id, transport=transport, why="fatal run"
    )
    db.finish_stage_run(
        run_id,
        status="failed",
        error_class="watch_fatal_line",
        error_detail=reason,
        output={"teardown": teardown} if teardown else None,
        actor="watch",
    )
    logs = snapshot.get("logs") if isinstance(snapshot.get("logs"), dict) else {}
    run_dir = str(((logs.get("runs") or {}).get(run_id) or {}).get("path") or "")
    if run_dir:
        _stamp_receipt(run_dir, line=line, offset=offset)
    item = _item_row(snapshot, item_id)
    if (
        item is not None
        and str(item.get("status")) == "running"
        and str(item.get("stage")) not in TERMINAL_STAGES
    ):
        try:
            db.transition_item(
                item_id,
                to_stage=Stage(str(item.get("stage"))),
                to_status=ItemStatus.QUEUED,
                actor="watch",
                reason=f"watch: run {run_id} carried a fatal line; re-queued at {item.get('stage')}",
            )
        except (ConflictError, InvalidTransitionError):
            pass
    detail = f"run {run_id} failed on a fatal line: {line[:300]}"
    detail += teardown_note(teardown)
    _record(db, finding, "fail_fatal_run", detail)
    return RepairResult("fail_fatal_run", True, detail)


def self_repair_failure(
    db: Any, finding: Finding, snapshot: dict[str, Any]
) -> RepairResult:
    """Self-repair every affected item of one class; refuse on owner work or no class."""
    cls = failure_classes.by_name(str(finding.evidence.get("class") or ""))
    if cls is None:
        return _refuse("self_repair_failure", "finding names no known failure class")
    entries = (
        finding.evidence.get("items")
        if isinstance(finding.evidence.get("items"), list)
        else []
    )
    if not entries:
        return _refuse("self_repair_failure", "finding carries no affected items")
    targets: list[tuple[Any, dict[str, Any]]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        item_id = str(entry.get("item_id") or "")
        item = db.get_item(item_id)
        if item is None:
            return _refuse("self_repair_failure", f"item {item_id} is missing")
        if item.stage in TERMINAL_STAGES or item.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }:
            return _refuse("self_repair_failure", f"item {item_id} is terminal")
        live = [
            gate
            for gate in db.list_gates(item_id=item_id)
            if gate.status in {GateStatus.PENDING, GateStatus.DEFERRED}
        ]
        if any(gates.classify_gate(gate) == "owner" for gate in live):
            return _refuse("self_repair_failure", f"item {item_id} has an owner gate")
        if not live and item.status is ItemStatus.QUEUED:
            return _refuse("self_repair_failure", f"item {item_id} is already queued")
        targets.append((item, entry))
    if not targets:
        return _refuse("self_repair_failure", "finding carries no usable item")
    for item, entry in targets:
        gates.self_repair_item(
            db,
            item,
            cls.name,
            actor="watch",
            instruction=str(entry.get("instruction") or cls.instruction),
        )
    detail = f"self-repaired {len(targets)} item(s) for {cls.name}"
    _record(db, finding, "self_repair_failure", detail)
    return RepairResult("self_repair_failure", True, detail)


def apply_terminal_verdict(
    db: Any, finding: Finding, snapshot: dict[str, Any]
) -> RepairResult:
    """Retire an item whose delegated card already returned a retire verdict.

    The card answered the question the item was waiting on; another dispatch
    would repeat the same failure. Refused unless the item is live, still in a
    working status, and holds no open gate of its own.
    """
    evidence = finding.evidence if isinstance(finding.evidence, dict) else {}
    verdict = evidence.get("terminal_verdict")
    if not isinstance(verdict, dict) or str(verdict.get("verdict") or "") != "retire":
        return _refuse("apply_terminal_verdict", "finding carries no retire verdict")
    item_id = str(evidence.get("item_id") or "")
    item = _item_row(snapshot, item_id)
    if item is None:
        return _refuse("apply_terminal_verdict", f"item {item_id} is not in the snapshot")
    if str(item.get("stage") or "") in TERMINAL_STAGES:
        return _refuse("apply_terminal_verdict", f"item {item_id} is terminal")
    if str(item.get("status") or "") not in {
        "queued",
        "running",
        "troubleshooting",
        "awaiting_approval",
    }:
        return _refuse(
            "apply_terminal_verdict", f"item {item_id} is {item.get('status')}"
        )
    gates = _pending_gates(snapshot, item_id)
    if gates:
        return _refuse(
            "apply_terminal_verdict",
            f"item {item_id} has an open gate {gates[0].get('id')}",
        )
    support_id = str(evidence.get("support_item_id") or "")
    support = db.get_item(support_id) if support_id else None
    if support is None:
        return _refuse(
            "apply_terminal_verdict",
            f"support item {support_id or '(none)'} is missing",
        )
    retired = db._close_with_repin_verdict(item_id, support, verdict, actor="watch")
    if retired is None:
        return _refuse("apply_terminal_verdict", f"item {item_id} is already terminal")
    detail = (
        f"item {item_id} retired: re-pin not required ({verdict.get('code')}), "
        f"from support {support.id}"
    )
    _record(db, finding, "apply_terminal_verdict", detail)
    return RepairResult("apply_terminal_verdict", True, detail)


def apply_allowlist(
    db: Any, finding: Finding, snapshot: dict[str, Any], *, transport: Any = None
) -> RepairResult | None:
    """Dispatch one finding to its one allowlisted repair; None when there is none."""
    if finding.detector == "stalled_item":
        return requeue_item(db, finding, snapshot)
    if finding.detector == "dead_run" and finding.state == "open":
        return fail_dead_run(db, finding, snapshot, transport=transport)
    if finding.detector == "log_run_fatal" and finding.state == "open":
        return fail_fatal_run(db, finding, snapshot, transport=transport)
    if finding.detector == "orphan_lease":
        return clear_orphan_lease(db, finding, snapshot)
    if finding.detector == "cadence_broken":
        return fail_cadence(db, finding, snapshot)
    if finding.detector == "technical_failure":
        return self_repair_failure(db, finding, snapshot)
    if finding.detector == "loop_with_defect":
        return apply_terminal_verdict(db, finding, snapshot)
    return None