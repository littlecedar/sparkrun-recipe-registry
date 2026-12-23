"""The watch pass: snapshot, detect, persist, dedupe, repair, escalate.

One pass reads every surface the detectors need into a plain snapshot (the
daemon is the only writer, and a detector is a pure function of that snapshot),
persists each sighting under its content key, closes rows whose evidence stopped,
applies the closed repair allowlist when the caller allows it, and escalates
everything else to one resolver pair per finding key.

Every pass writes ``sessions/watch/<run_id>/report.json`` and a one-line-per-
finding ``run.log``, so a later reader can see exactly what fired and why.  The
scheduled task runs this in report-only mode (no repairs) until the operator has
compared a live pass with the thread that motivated it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Any, Callable

from autofactory import resolver
from autofactory.deploy import (
    DEPLOY_IN_PROGRESS_FILE_NAME,
    DEPLOY_PENDING_FILE_NAME,
    DEPLOY_STATE_FILE_NAME,
)
from autofactory.models import HOLDING_STAGE_VALUES, TERMINAL_STAGES
from autofactory.scheduler import read_paused
from autofactory.watch import decisions, repairs, suppressions
from autofactory.watch.detectors import Finding, detectors, suppression_reason
from autofactory.watch.evidence import (
    ABSENCE_GRACE_S,
    BOOT_SILENCE_S,
    CONTAINER_SCAN_EVENT,
    FINALIZE_GRACE_S,
    HEARTBEAT_FRESH_S,
    collect_run_evidence,
    container_scan_text,
    epoch,
    github_flakes,
    prior_container_scan,
    registry_freshness_state,
    shared_checkout_state,
)

LOGGER = logging.getLogger(__name__)
REPORT_ACTOR = "watch"
RUN_WINDOW_S = 6 * 3600.0
# Configuration notices describe a setting, not a defect: no repair, no model
# call, and no resolver pair. They stay informational or a standing warning.
# ``registry_freshness`` is inert too: its repair is the registry_sync row, a
# re-pin, or the generic Run-now endpoint — never a resolver turn.
# ``pr_drain_stalled`` is report-only by design: it proves the pass is blind,
# and the fix is the pass itself, not a decision turn.
INERT_DETECTORS = frozenset(
    {
        "role_default_fallback",
        "role_default_missing",
        "stage_budgets_unconfigured",
        "registry_freshness",
        "pr_drain_stalled",
    }
)

# Findings another scheduled pass derives and closes itself. The watch sweep's
# close rule ("not fired this pass") would otherwise close them every tick; the
# storage warden owns its keys and its own thresholds.
EXTERNAL_DETECTORS = frozenset({"storage"})


@dataclass(frozen=True)
class WatchResult:
    run_id: str
    dry_run: bool
    counts: dict[str, int]
    findings: tuple[dict[str, Any], ...] = ()
    repairs: tuple[dict[str, Any], ...] = ()
    escalations: tuple[dict[str, Any], ...] = ()
    decisions: tuple[dict[str, Any], ...] = ()
    decisions_stopped: str = ""
    decisions_spend_usd: float = 0.0
    decisions_rows_left: int = 0
    report_path: str = ""
    detail: str = ""
    suppressed: dict[str, int] = field(default_factory=dict)
    suppressed_findings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "dry_run": self.dry_run,
            "counts": dict(self.counts),
            "suppressed": dict(self.suppressed),
            "suppressed_findings": list(self.suppressed_findings),
            "findings": list(self.findings),
            "repairs": list(self.repairs),
            "escalations": list(self.escalations),
            "decisions": list(self.decisions),
            "decisions_stopped": self.decisions_stopped,
            "decisions_spend_usd": round(self.decisions_spend_usd, 6),
            "decisions_rows_left": self.decisions_rows_left,
            "report_path": self.report_path,
            "detail": self.detail,
        }


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _scheduler_state(state_dir: Path) -> dict[str, Any]:
    record = _read_json(Path(state_dir) / "scheduler-state.json")
    return {
        "paused": bool(record.get("paused")),
        "reason": str(record.get("reason") or ""),
        "actor": str(record.get("actor") or ""),
        "source": str(record.get("source") or ""),
        "at": str(record.get("at") or ""),
    }


def _deploy_evidence(ctx: Any) -> dict[str, Any]:
    state_dir = Path(ctx.state_dir)
    deployed = str(getattr(ctx, "deployed_head", "") or "")
    origin = ""
    error = ""
    try:
        origin = str(ctx.origin_tip() or "")
    except Exception as exc:  # noqa: BLE001 - an unreachable origin is not a drift fact
        error = f"{type(exc).__name__}: {exc}"
    state = _read_json(state_dir / DEPLOY_STATE_FILE_NAME)
    if not deployed:
        deployed = str(state.get("deployed_head") or "")
    drain = state.get("drain") if isinstance(state.get("drain"), dict) else {}
    in_progress = _read_json(state_dir / DEPLOY_IN_PROGRESS_FILE_NAME)
    try:
        drain_bound = float(in_progress.get("drain_bound_s") or 0.0)
    except (TypeError, ValueError):
        drain_bound = 0.0
    pending = _read_json(state_dir / DEPLOY_PENDING_FILE_NAME)
    pending_error = str(pending.get("error") or "")
    since = epoch(pending.get("detected_at")) if pending else 0.0
    if not since:
        since = epoch(state.get("recorded_at"))
    return {
        "deployed_head": deployed,
        "origin_head": origin,
        "pending": bool(pending),
        "since": since,
        "error": error or pending_error,
        "drain_prior_actor": str(drain.get("prior_actor") or ""),
        "in_progress_fence_at": epoch(in_progress.get("fence_at")),
        "in_progress_bound_s": drain_bound,
        "in_progress_from_sha": str(in_progress.get("from_sha") or ""),
        "in_progress_to_sha": str(in_progress.get("to_sha") or ""),
    }


def _gh_bin(ctx: Any) -> str:
    github = getattr(getattr(getattr(ctx, "cfg", None), "app", None), "github", None)
    return str(getattr(github, "gh_binary", "gh") or "gh")


def _shared_checkout_path(ctx: Any) -> Path:
    app = getattr(getattr(ctx, "cfg", None), "app", None)
    configured = getattr(getattr(app, "watch", None), "shared_checkout_path", None)
    return Path(configured) if configured else Path("~/src/sparkrun-recipe-registry").expanduser()


SHARED_CLONE_DIRTY_FILE = "shared-clone-dirty.json"


def shared_clone_dirty_since(
    state_dir: Path, checkout: dict[str, Any], now: float, *, write: bool = True
) -> float:
    """Epoch where the shared clone's tracked dirt began; 0.0 while it is clean.

    Detectors are pure functions of one snapshot, so the pass carries the first
    sighting across ticks here: dirt nobody cleaned up is what the next commit
    sweeps.  A dry run reads the stamp and never writes it.
    """
    path = Path(state_dir) / SHARED_CLONE_DIRTY_FILE
    try:
        dirty = int(checkout.get("dirty") or 0)
    except (TypeError, ValueError):
        dirty = 0
    if dirty <= 0:
        if write:
            try:
                path.unlink()
            except OSError:
                pass
        return 0.0
    since = epoch(_read_json(path).get("since"))
    if since <= 0:
        since = now
        if write:
            try:
                path.write_text(json.dumps({"since": _iso(now)}), encoding="utf-8")
            except OSError:
                # An unwritable state dir is no evidence either way; the next
                # pass retries and the finding simply starts late.
                pass
    return since


def _head_node_id(ctx: Any) -> str:
    transport = getattr(ctx, "transport", None)
    if transport is None:
        return ""
    fleet = getattr(transport, "fleet_config", None)
    try:
        return str(fleet.head_node.node_id)
    except Exception:  # noqa: BLE001
        return ""


def _settings_snapshot(ctx: Any) -> dict[str, Any]:
    """The live role choices and resolution, plus which config rows exist.

    A runner carries the live store the roles page writes; without one the
    choices are empty and resolution uses the config baseline alone.
    """
    from autofactory import roles

    omp_cfg = getattr(getattr(getattr(ctx, "cfg", None), "app", None), "omp", None)
    store = getattr(getattr(ctx, "omp", None), "roles_store", None)
    file_path: str | None = None
    file_error: str | None = None
    if store is not None:
        choices = store.choices()
        resolved = store.resolve()
        file_path = str(store.path) if getattr(store, "path", None) else None
        file_error = store.file_error()
    else:
        choices = {}
        try:
            resolved = roles.resolve_roles({}, omp_cfg)
        except Exception:  # noqa: BLE001 - a bad baseline is no evidence
            resolved = {}
    return {
        "file": file_path,
        "file_error": file_error,
        "choices": choices,
        "default_model": str(getattr(omp_cfg, "default_model", "") or ""),
        "configured_models": sorted(getattr(omp_cfg, "configured_models", ()) or ()),
        "configured_budgets": sorted(getattr(omp_cfg, "configured_budgets", ()) or ()),
        "resolved": {
            str(stage): {"slot": role.model, "source": role.source}
            for stage, role in resolved.items()
        },
    }


def _budget_snapshot(ctx: Any) -> dict[str, Any]:
    """The live budget report; the detectors read resolved sources from it."""
    store = getattr(getattr(ctx, "omp", None), "budget_store", None)
    if store is None:
        store = getattr(ctx, "budget_store", None)
    if store is None:
        return {}
    try:
        return store.report()
    except Exception:  # noqa: BLE001 - a bad document is no evidence, never a crash
        return {}


def _factory_block_reason(ctx: Any, ts: float) -> str:
    """Paused/fenced/spend-stopped/capped/no-capacity is not an item stall."""
    if _scheduler_paused(ctx):
        return "scheduler_paused"
    deploy = _deploy_evidence(ctx)
    if deploy.get("pending"):
        return "deploy_pending"
    store = getattr(getattr(ctx, "omp", None), "budget_store", None)
    if store is None:
        store = getattr(ctx, "budget_store", None)
    if store is not None:
        try:
            document = store.document()
            from autofactory.spend import budget_state as read_budget_state

            state = read_budget_state(ctx.db, document, ts)
            if state.get("status") == "stop":
                return "at_spend_budget"
            caps = document.get("caps") if isinstance(document, dict) else None
            if isinstance(caps, dict):
                if caps.get("max_parallel_runs") == 0 or caps.get("merge_repair") == 0:
                    return "cap_zero"
                for section in ("stages", "tracks"):
                    values = caps.get(section)
                    if isinstance(values, dict) and any(v == 0 for v in values.values()):
                        return "cap_zero"
        except Exception:  # noqa: BLE001 - a bad document is not a block fact
            pass
    try:
        nodes = ctx.db.list_nodes()
        if nodes and len(ctx.db.held_node_ids(ts)) >= len(nodes):
            return "insufficient_nodes"
    except Exception:  # noqa: BLE001 - capacity probe failure is not evidence
        pass
    return ""


def _watch_pass_limit(ctx: Any) -> float | None:
    """The budget-owned wall clock one watch pass may spend, when one is set."""
    store = getattr(getattr(ctx, "omp", None), "budget_store", None)
    if store is None:
        store = getattr(ctx, "budget_store", None)
    if store is not None:
        try:
            limit = float(store.resolve_watch()["timeout_s"]["value"])
        except Exception:  # noqa: BLE001 - a bad document falls back to config
            limit = 0.0
        if limit > 0:
            return limit
    watch_cfg = getattr(getattr(getattr(ctx, "cfg", None), "app", None), "watch", None)
    decisions_cfg = getattr(watch_cfg, "decisions", None)
    try:
        fallback = float(
            getattr(decisions_cfg, "timeout_s", decisions.DEFAULT_TIMEOUT_S)
        )
    except (TypeError, ValueError):
        return None
    return fallback if fallback > 0 else None


def record_container_scans(db: Any, snapshot: dict[str, Any]) -> None:
    """Persist each open run's scan when its state or absence run changed.

    One event per change, not per pass: a healthy run records ``found``/0 once.
    The next pass reads the event back, so two consecutive ``absent`` scans are
    visible even though each pass scans independently.
    """
    for run_id, proof in (snapshot.get("run_evidence") or {}).items():
        if not isinstance(proof, dict):
            continue
        state = str(proof.get("scan_state") or "")
        if not state:
            continue
        streak = max(0, int(proof.get("absent_scans") or 0))
        seen_at = str(proof.get("seen_at") or "")
        if (
            state == str(proof.get("prior_scan_state") or "")
            and streak == max(0, int(proof.get("prior_absent_scans") or 0))
            and bool(seen_at) == bool(proof.get("prior_seen_at"))
        ):
            continue
        nodes = tuple(str(node) for node in (proof.get("node_ids") or ()))
        try:
            db.append_event(
                "stage_run",
                str(run_id),
                CONTAINER_SCAN_EVENT,
                actor=REPORT_ACTOR,
                payload={
                    "state": state,
                    "absent_scans": streak,
                    "seen": bool(seen_at),
                    "seen_at": seen_at,
                    "task_id": str(proof.get("task_id") or ""),
                    "nodes": list(nodes),
                    "detail": container_scan_text(state, streak, nodes),
                },
            )
        except Exception:  # noqa: BLE001 - a lost scan record is not a lost pass
            LOGGER.exception("watch: could not record the container scan for %s", run_id)


def build_snapshot(ctx: Any, *, now: float | None = None) -> dict[str, Any]:
    """Read the DB, the state files and the run ladder into one plain dict."""
    db = ctx.db
    ts = float(ctx.clock() if now is None else now)
    since = _iso(ts - RUN_WINDOW_S)
    factory_blocked = _factory_block_reason(ctx, ts)
    items = [item.to_dict() for item in db.list_items(include_dismissed=True)]
    for item in items:
        # A missing age must never fall back to wall time across a pause/offline gap.
        item["active_age_s"] = 0.0
    try:
        from autofactory.active_time import ActiveClock

        active_clock = ActiveClock(db)
        for item in items:
            started = epoch(item.get("updated_at"))
            item["active_age_s"] = active_clock.active_age(
                "watch_item",
                f"{item.get('id')}|{item.get('updated_at')}",
                now=ts,
                started=started or None,
                eligible=not factory_blocked,
                reason=factory_blocked,
            )
    except Exception:  # noqa: BLE001 - keep the safe zero active age
        pass
    all_runs = [run.to_dict() for run in db.list_stage_runs()]
    runs = [run for run in all_runs if str(run.get("started_at") or "") >= since]
    open_runs = [run for run in all_runs if not run.get("finished_at")]
    by_id = {str(item.get("id")): item for item in items}
    watch_cfg = getattr(getattr(getattr(ctx, "cfg", None), "app", None), "watch", None)
    silence_s = float(getattr(watch_cfg, "boot_silence_s", BOOT_SILENCE_S))
    grace_s = float(getattr(watch_cfg, "absence_grace_s", ABSENCE_GRACE_S))
    finalize_grace_s = float(getattr(watch_cfg, "finalize_grace_s", FINALIZE_GRACE_S))
    heartbeat_fresh_s = float(getattr(watch_cfg, "heartbeat_fresh_s", HEARTBEAT_FRESH_S))
    evidence: dict[str, Any] = {}
    for run in open_runs:
        item = by_id.get(str(run.get("item_id")))
        if item is None:
            continue
        prior_state, prior_absent, prior_seen_at = prior_container_scan(db, str(run.get("id")))
        try:
            proof = collect_run_evidence(
                db,
                _RunRow(run),
                _ItemRow(item),
                now=ts,
                transport=getattr(ctx, "transport", None),
                head_node_id=_head_node_id(ctx),
                silence_s=silence_s,
                prior_absent=prior_absent,
                prior_scan_state=prior_state,
                prior_seen_at=prior_seen_at,
                absence_grace_s=grace_s,
                finalize_grace_s=finalize_grace_s,
                heartbeat_fresh_s=heartbeat_fresh_s,
            )
        except Exception as exc:  # noqa: BLE001 - coverage gap, never a crash
            proof = None
            evidence[str(run.get("id"))] = {
                "run_id": run.get("id"),
                "item_id": run.get("item_id"),
                "verdict": "unresolvable",
                "reason": f"evidence collection failed: {type(exc).__name__}: {exc}"[:300],
                "ladder": [],
            }
        if proof is not None:
            evidence[str(run.get("id"))] = proof.to_dict()
    queued = [
        item
        for item in items
        if str(item.get("status")) == "queued"
        and str(item.get("stage")) not in TERMINAL_STAGES
        and str(item.get("stage")) not in HOLDING_STAGE_VALUES
    ]
    nodes = db.list_nodes()
    online = [
        node for node in nodes if str(getattr(node, "health", "")) in {"healthy", "degraded"}
    ]
    leases = [lease.to_dict() for lease in db.list_leases()]
    return {
        "now": ts,
        "items": items,
        "runs": runs,
        "open_runs": open_runs,
        "gates": [gate.to_dict() for gate in db.list_gates()],
        "leases": leases,
        "gaps": [gap.to_dict() for gap in db.list_gaps()],
        "gap_audit_log": [entry.to_dict() for entry in db.list_gap_audit_log()],
        "thresholds": {
            "gap_drain_alert_s": float(getattr(watch_cfg, "gap_drain_alert_s", 21600.0)),
            "pr_stale_s": float(getattr(watch_cfg, "pr_stale_s", 21600.0)),
            "boot_silence_s": silence_s,
            "absence_grace_s": grace_s,
            "finalize_grace_s": finalize_grace_s,
            "heartbeat_fresh_s": heartbeat_fresh_s,
        },
        "pull_requests": db.list_pull_requests(),
        "scheduled": [task.to_dict() for task in db.list_scheduled_tasks()],
        "nodes": [node.to_dict() for node in nodes],
        "scheduler": _scheduler_state(Path(ctx.state_dir)),
        "factory_blocked": factory_blocked,
        "deploy": _deploy_evidence(ctx),
        "queue": {
            "depth": len(queued),
            "online_runners": len(online),
            "oldest_wait_s": int(
                max(0.0, ts - min(epoch(item.get("updated_at")) for item in queued))
            )
            if queued
            else 0,
        },
        "run_evidence": evidence,
        "settings": _settings_snapshot(ctx),
        "budget": _budget_snapshot(ctx),
        "shared_checkout": shared_checkout_state(_shared_checkout_path(ctx)) or {},
        "registry_freshness": registry_freshness_state(ctx, leases, ts),
        "flaky_gate": github_flakes(
            _gh_bin(ctx), getattr(ctx, "repo_dir", "."), now=ts
        ),
        "logs": _log_snapshot(ctx, ts),
    }


def _log_snapshot(ctx: Any, ts: float) -> dict[str, Any]:
    """One pass of log evidence; a failed scan is no evidence, never a finding."""
    from autofactory.watch import logs as log_evidence

    try:
        return log_evidence.collect(ctx, now=ts) or {}
    except Exception as exc:  # noqa: BLE001 - the pass must survive its own reader
        LOGGER.warning(
            "watch: log scan failed (%s); no log evidence this pass",
            f"{type(exc).__name__}: {exc}"[:200],
        )
        return {}


class _RunRow:
    """A snapshot dict exposed with the attribute names the ladder reads."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.id = str(row.get("id") or "")
        self.item_id = str(row.get("item_id") or "")
        self.stage = str(row.get("stage") or "")
        self.status = str(row.get("status") or "")
        self.started_at = str(row.get("started_at") or "")
        self.finished_at = str(row.get("finished_at") or "")
        self.finalizing_at = str(row.get("finalizing_at") or "")
        self.log_path = str(row.get("log_path") or "")


class _ItemRow:
    def __init__(self, row: dict[str, Any]) -> None:
        self.id = str(row.get("id") or "")
        self.updated_at = str(row.get("updated_at") or "")
        self.spec = row.get("spec") if isinstance(row.get("spec"), dict) else {}
        self.runtime_name = str(row.get("runtime_name") or "")
        self.recipe_path = str(row.get("recipe_path") or "")
        self.title = str(row.get("title") or "")


def _counts(findings: list[Finding], extra: dict[str, int] | None = None) -> dict[str, int]:
    counts = {"open": 0, "quiet": 0, "critical": 0, "warn": 0, "info": 0}
    for finding in findings:
        counts["quiet" if finding.state == "quiet" else "open"] += 1
        counts[finding.severity] = counts.get(finding.severity, 0) + 1
    for key, value in (extra or {}).items():
        counts[key] = value
    return counts


def _write_report(
    ctx: Any, run_id: str, payload: dict[str, Any], findings: list[Finding]
) -> str:
    root = Path(ctx.state_dir) / "sessions" / "watch" / run_id
    root.mkdir(parents=True, exist_ok=True)
    report = root / "report.json"
    body = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    report.write_text(body, encoding="utf-8")
    # The same payload at a stable path, so a consumer that is not a browser
    # never has to scan run directories for the newest pass.
    suppressions.atomic_write(root.parent / "latest.json", payload)
    lines = [
        f"{finding.severity:8s} {finding.detector:16s} {finding.subject:40s} "
        f"{finding.state:8s} {str(finding.evidence.get('reason') or '')[:160]}"
        for finding in findings
    ]
    (root / "run.log").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return str(report)


def _close_pair(ctx: Any, finding: Any) -> None:
    """A repaired finding closes the resolver pair it was escalated to."""
    if not str(getattr(finding, "agent_run_id", "") or ""):
        return
    case = ctx.db.get_item(finding.agent_run_id)
    if case is None or case.stage in TERMINAL_STAGES:
        return
    # A case that has begun a turn owns its own closure (verified, resolved,
    # rejected...). A finding that stops firing -- a log signature merely aging
    # out of the window -- must not retire a live pair.
    from autofactory import resolver

    if str(resolver.case_spec(case).get("state") or "") not in {"", "new"}:
        return
    try:
        from autofactory.models import ItemStatus, Stage

        ctx.db.transition_item(
            case.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor=REPORT_ACTOR,
            reason=f"watch: finding {finding.key} was repaired",
        )
    except Exception:  # noqa: BLE001 - a stale pair is not worth failing the pass
        pass


def _scheduler_paused(ctx: Any) -> bool:
    return read_paused(Path(ctx.state_dir))


def escalate_finding(ctx: Any, finding: Any, *, actor: str = REPORT_ACTOR) -> dict[str, Any]:
    """One resolver pair per finding key; a live pair for the key is reused.

    A paused scheduler still records the pair, queued and marked
    ``scheduler_paused``, so the finding keeps its evidence and a resume
    dispatches the case instead of the pause being bypassed.
    """
    db = ctx.db
    key = str(getattr(finding, "key", "") or "")
    case_id = str(getattr(finding, "agent_run_id", "") or "") or resolver.case_id_for(
        f"watch:{key}"
    )
    held = db.get_item(case_id)
    if held is not None and held.stage not in TERMINAL_STAGES:
        if str(getattr(finding, "state", "")) != "escalated":
            db.set_watch_finding_action(
                key,
                state="escalated",
                action=f"reused resolver pair {held.id}",
                agent_run_id=held.id,
                actor=actor,
            )
        return {"key": key, "escalated": True, "deduped": True, "case_item_id": held.id}
    cfg = getattr(ctx, "cfg", None)
    if cfg is None:
        return {
            "key": key,
            "escalated": False,
            "refusal": "no factory config in this context; cannot open a resolver pair",
        }
    evidence = dict(getattr(finding, "evidence", {}) or {})
    summary = str(
        evidence.get("reason")
        or evidence.get("summary")
        or f"{finding.detector} on {finding.subject}"
    )
    candidate = {
        "key": f"watch:{key}",
        "family": f"watch:{finding.detector}",
        "kind": finding.detector,
        "item_id": str(evidence.get("item_id") or evidence.get("source_item_id") or ""),
        "evidence": {**evidence, "summary": f"{finding.detector}: {summary}"[:500]},
    }
    paused = _scheduler_paused(ctx)
    case = resolver.ensure_case(
        db, candidate, repo_dir=cfg.app.paths.repo_dir, actor=actor, cfg=cfg
    )
    if case is None:
        return {"key": key, "escalated": False, "refusal": "resolver suppressed the case"}
    action = f"escalated to resolver pair {case.id}"
    if paused:
        db.append_event(
            "item",
            case.id,
            "watch.escalation_deferred",
            actor=actor,
            payload={"reason": "scheduler_paused", "finding": key},
        )
        action += " (deferred: scheduler_paused)"
    db.set_watch_finding_action(
        key,
        state="escalated",
        action=action,
        agent_run_id=case.id,
        actor=actor,
    )
    outcome = {"key": key, "escalated": True, "deduped": False, "case_item_id": case.id}
    if paused:
        outcome["deferred"] = "scheduler_paused"
        outcome["evidence"] = dict(evidence)
    return outcome


def run_watch(
    ctx: Any,
    *,
    dry_run: bool = False,
    apply_repairs: bool = False,
    escalate: bool = False,
    escalate_fn: Callable[[Any, Finding], dict[str, Any]] | None = None,
) -> WatchResult:
    """One pass. ``dry_run`` reads and writes nothing but its report.

    The timer runs this with ``apply_repairs`` set from ``watch.auto_repair``
    (deployed default on) and ``escalate`` false: the deterministic allowlist
    applies inside the pass, while a resolver pair waits for the explicit
    ``watch escalate`` verb or the board's Escalate button. The pass itself is
    bounded by the budget store's watch limit; every decision is clamped to the
    time that remains.
    """
    started = float(ctx.clock())
    # The pass ends at the earlier of its budget-owned limit and the scheduled
    # row's own hard deadline; 0.0 means no bound (a CLI run with no store).
    deadline = 0.0
    pass_limit_s = _watch_pass_limit(ctx)
    if pass_limit_s is not None:
        deadline = started + pass_limit_s
    row_deadline = float(getattr(ctx, "deadline_at", 0.0) or 0.0)
    if row_deadline and (not deadline or row_deadline < deadline):
        deadline = row_deadline
    run_id = "watch-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(started))
    snapshot = build_snapshot(ctx, now=started)
    # The dirt-age finding needs the first sighting, which no single snapshot
    # carries; a dry run reads the stamp but never advances it.
    if isinstance(snapshot.get("shared_checkout"), dict):
        since = shared_clone_dirty_since(
            Path(ctx.state_dir), snapshot["shared_checkout"], started, write=not dry_run
        )
        snapshot["shared_checkout"]["dirty_since"] = _iso(since) if since > 0 else ""
    if not dry_run:
        # The scan happened on this pass even if the scheduler is paused: record
        # it so the next pass can count a second consecutive absence.
        record_container_scans(ctx.db, snapshot)
    entries = suppressions.load(suppressions.suppressions_path(ctx.state_dir))
    suppressions.prune(suppressions.suppressions_path(ctx.state_dir), entries, started)
    snapshot["suppressed_keys"] = sorted(suppressions.active(entries, started))
    active = set(snapshot["suppressed_keys"])
    findings = [f for f in detectors(snapshot) if f.key not in active]
    suppressed: dict[str, int] = {}
    suppressed_findings: list[dict[str, Any]] = []
    final_keys = {finding.key for finding in findings}
    for candidate in detectors({**snapshot, "suppress": False}):
        if candidate.key in final_keys:
            continue
        reason = suppression_reason(candidate, snapshot) or "withheld"
        suppressed[reason] = suppressed.get(reason, 0) + 1
        suppressed_findings.append(
            {
                "key": candidate.key,
                "detector": candidate.detector,
                "subject": candidate.subject,
                "reason": reason,
                "evidence": candidate.evidence,
            }
        )
    repairs_out: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    decisions_out: list[dict[str, Any]] = []
    decisions_stopped = ""
    decisions_spent = 0.0
    decisions_rows_left = 0
    closed = 0
    fired = {finding.key: finding for finding in findings}
    db = ctx.db
    bounds = decisions.decision_bounds(ctx)
    decide_with_runner = bool(apply_repairs and getattr(ctx, "omp", None) is not None)
    counts = _counts(findings)
    findings_payload = [
        {
            "key": finding.key,
            "detector": finding.detector,
            "severity": finding.severity,
            "subject": finding.subject,
            "state": finding.state,
            "evidence": finding.evidence,
        }
        for finding in findings
    ]
    payload: dict[str, Any] = {
        "run_id": run_id,
        "generated_at": _iso(started),
        "dry_run": dry_run,
        "apply_repairs": apply_repairs,
        "counts": counts,
        "suppressed": suppressed,
        "suppressed_findings": suppressed_findings,
        "detail": "",
        "findings": findings_payload,
        "repairs": [],
        "escalations": [],
        "decisions": [],
        "decisions_stopped": "",
        "decisions_spend_usd": 0.0,
        "decisions_rows_left": 0,
    }

    if not dry_run:
        for finding in findings:
            db.upsert_watch_finding(
                key=finding.key,
                detector=finding.detector,
                severity=finding.severity,
                subject=finding.subject,
                evidence=finding.evidence,
                state=finding.state,
                actor=REPORT_ACTOR,
            )
        for row in db.list_watch_findings():
            if (
                row.key not in fired
                and row.state in {"open", "quiet", "escalated"}
                and row.detector not in EXTERNAL_DETECTORS
            ):
                db.close_watch_finding(row.key, actor=REPORT_ACTOR)
                _close_pair(ctx, db.get_watch_finding(row.key) or row)
                closed += 1
        # The decision turn reads this report, so it must exist before the loop.
        _write_report(ctx, run_id, payload, findings)
        pending: list[tuple[Finding, Any]] = []
        for finding in findings:
            row = db.get_watch_finding(finding.key)
            if row is None or row.state == "quiet" or finding.severity == "info":
                continue
            if finding.detector in INERT_DETECTORS:
                continue
            pending.append((finding, row))
        opener = escalate_fn or (
            lambda _ctx, _finding: escalate_finding(_ctx, _finding)
        )
        reserved = 0.0
        for index, (finding, row) in enumerate(pending):
            # A fresh file read, not the pass-start snapshot: a deploy pauses the
            # queue mid-pass, and a turn spawned after that is exactly the residue
            # the 05:36 window was audited for.  The row keeps its evidence and
            # the next pass re-decides it; escalation is unaffected.
            if not decisions_stopped:
                if _scheduler_paused(ctx):
                    decisions_stopped = "scheduler_paused"
                elif deadline and ctx.clock() >= deadline:
                    decisions_stopped = "pass_deadline"
                if decisions_stopped:
                    decisions_rows_left = len(pending) - index
            if decisions_stopped == "pass_deadline":
                # The pass spent its time limit: no repair may outlive it either.
                break
            decided = False
            if (
                not decisions_stopped
                and decide_with_runner
                and decisions.allowed_repairs(finding.detector, finding.state)
                and decisions.card_id(snapshot, finding)
            ):
                remaining = bounds["pass_budget_usd"] - reserved
                if remaining < bounds["budget_usd"]:
                    decisions_stopped = "pass_budget"
                    decisions_rows_left = len(pending) - index
                    break
                # Reserve one worst-case decision before spending on it: a free
                # answer must not let a pass outrun its own budget.
                reserved += bounds["budget_usd"]
                remaining_s = deadline - ctx.clock() if deadline else None
                decision = decisions.decide(
                    ctx,
                    finding,
                    snapshot,
                    report_run_id=run_id,
                    snapshot_counts=dict(counts),
                    # A decision never outlives the pass; with time to spare the
                    # configured bound stands.
                    max_time_s=(
                        remaining_s
                        if remaining_s is not None and remaining_s < bounds["timeout_s"]
                        else None
                    ),
                )
                decided = True
                decisions_spent += decision.cost_usd
                decisions_out.append(decision.to_dict())
                if decision.applied:
                    repairs_out.append(
                        {
                            "repair": decision.repair,
                            "applied": True,
                            "detail": decision.detail,
                            "refusal": "",
                        }
                    )
                    updated = db.set_watch_finding_action(
                        finding.key,
                        state="repaired",
                        action=decision.detail,
                        agent_run_id=row.agent_run_id,
                        actor=REPORT_ACTOR,
                    )
                    _close_pair(ctx, updated)
                    continue
                if decision.repair and decision.refusal:
                    repairs_out.append(
                        {
                            "repair": decision.repair,
                            "applied": False,
                            "detail": "",
                            "refusal": decision.refusal,
                        }
                    )
                if decision.outcome in {"timeout", "budget_exceeded", "refused", "failed"}:
                    db.set_watch_finding_action(
                        finding.key,
                        state=row.state,
                        action=f"decision {decision.outcome}: {decision.refusal}"[:500],
                        agent_run_id=row.agent_run_id,
                        actor=REPORT_ACTOR,
                    )
                elif decision.action == decisions.DECLINE:
                    db.set_watch_finding_action(
                        finding.key,
                        state=row.state,
                        action=f"declined: {decision.reason}"[:500],
                        agent_run_id=row.agent_run_id,
                        actor=REPORT_ACTOR,
                    )
            if not decided:
                result = None
                if apply_repairs:
                    result = repairs.apply_allowlist(
                        db, finding, snapshot, transport=getattr(ctx, "transport", None)
                    )
                if result is not None and result.applied:
                    repairs_out.append(result.to_dict())
                    updated = db.set_watch_finding_action(
                        finding.key,
                        state="repaired",
                        action=result.detail,
                        agent_run_id=row.agent_run_id,
                        actor=REPORT_ACTOR,
                    )
                    _close_pair(ctx, updated)
                    continue
                if result is not None and result.refusal:
                    repairs_out.append(result.to_dict())
            if not escalate:
                continue
            try:
                outcome = opener(ctx, finding)
            except Exception as exc:  # noqa: BLE001 - escalation failure is a row, not a crash
                outcome = {
                    "key": finding.key,
                    "escalated": False,
                    "refusal": f"{type(exc).__name__}: {exc}"[:300],
                }
            escalations.append(outcome)

    counts = _counts(
        findings,
        {
            "closed": closed,
            "repaired": sum(1 for row in repairs_out if row.get("applied")),
            "escalated": sum(
                1
                for row in escalations
                if row.get("escalated") and not row.get("deduped")
            ),
        },
    )
    unresolvable = sum(
        1
        for proof in (snapshot.get("run_evidence") or {}).values()
        if str(proof.get("verdict")) == "unresolvable"
    )
    counts["unresolvable"] = unresolvable
    suppressed_total = sum(suppressed.values())
    withheld = ", ".join(f"{reason} {count}" for reason, count in sorted(suppressed.items()))
    detail = (
        f"open {counts['open']} (critical {counts['critical']}), quiet {counts['quiet']}, "
        f"closed {counts['closed']}, repaired {counts['repaired']}, "
        f"escalated {counts['escalated']}, unresolvable {unresolvable}, "
        f"suppressed {suppressed_total}" + (f" ({withheld})" if withheld else "")
        + f", decisions {len(decisions_out)} (${decisions_spent:.2f})"
        + (", dry-run" if dry_run else "")
    )
    if decisions_stopped:
        detail += f", stopped: {decisions_stopped}, {decisions_rows_left} row(s) left"
    payload.update(
        {
            "counts": counts,
            "detail": detail,
            "repairs": repairs_out,
            "escalations": escalations,
            "decisions": decisions_out,
            "decisions_stopped": decisions_stopped,
            "decisions_spend_usd": round(decisions_spent, 6),
            "decisions_rows_left": decisions_rows_left,
        }
    )
    report_path = _write_report(ctx, run_id, payload, findings)
    return WatchResult(
        run_id=run_id,
        dry_run=dry_run,
        counts=counts,
        findings=tuple(findings_payload),
        repairs=tuple(repairs_out),
        escalations=tuple(escalations),
        decisions=tuple(decisions_out),
        decisions_stopped=decisions_stopped,
        decisions_spend_usd=decisions_spent,
        decisions_rows_left=decisions_rows_left,
        report_path=report_path,
        detail=detail,
        suppressed=suppressed,
        suppressed_findings=tuple(suppressed_findings),
    )