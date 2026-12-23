"""Iterating resolver for anomalies the routine triage loop cannot fix.

A daemon-computed anomaly key opens one support-track case item.  The daemon
runs a resolver turn that pre-commits an exact changeset, then a fresh reviewer
turn on a separately configured model.  A disagreement is never an escalation:
the pair iterates.  Each turn's money and wall clock are its own step's
per-turn ceilings (the budget store, else ``[resolver]``); a case that exhausts
its declared ceiling retires with a recorded verdict, and only an explicit
owner boundary opens a pending owner card.

Nothing here merges.  An agreed changeset is applied through the normal branch
-> PR -> merge-job lane, and the case closes only on deploy evidence.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any, Callable, Iterable, Mapping

from autofactory import autonomy, estimates, health, identity, roles
from autofactory import gates as gates_mod
from autofactory.commit_message import checklist, pr_body
from autofactory.config import FactoryConfig
from autofactory.db import FactoryDB
from autofactory.models import (
    ConflictError,
    Gate,
    GateStatus,
    GateType,
    InvalidTransitionError,
    Item,
    ItemKind,
    ItemSource,
    ItemStatus,
    NotFoundError,
    RunnerKind,
    Stage,
    Track,
    normalize_item_budget,
    utc_now_iso,
)
from autofactory.workspace import IsolatedWorkspace, WorkspaceError

TURN_COST_USD = 5.0
TURN_TIME_S = 14_400
CASE_COST_USD = 10.0
CASE_TIME_H = 24.0
CONVERSATION_TEXT_LIMIT = 2000
TIER3_GRACE_S = 900.0
STUCK_S = 3600.0
REPEAT_N = 3
SYSTEMIC_WINDOW_S = 24 * 3600.0
VERIFY_DEADLINE_S = 24 * 3600.0
DIFF_MAX_BYTES = 200 * 1024
DIFF_MAX_FILES = 50
LOG_TAIL_BYTES = 64 * 1024
LOG_TOTAL_BYTES = 256 * 1024
DEDUPE_S = 3600.0
NEXT_ITERATION_DELAY_S = 1.0
TERMINAL_STATES = frozenset(
    {
        "verified",
        "resolved",
        "turn_ceiling_exhausted",
        "case_budget_exhausted",
        "rejected",
        "not_fixable",
        "merge_blocked",
        "regressed",
    }
)


def case_id_for(key: str) -> str:
    return f"item-resolver-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:12]}"


def _epoch(value: Any) -> float:
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def case_spec(item: Item) -> dict[str, Any]:
    spec = item.spec if isinstance(item.spec, dict) else {}
    case = spec.get("resolver_case")
    return dict(case) if isinstance(case, dict) else {}


def is_case(item: Item) -> bool:
    return bool(case_spec(item))


def case_is_terminal(item: Item, case: Mapping[str, Any] | None = None) -> bool:
    """True when a resolver case can no longer consume turns."""
    record = case if isinstance(case, Mapping) else case_spec(item)
    state = str(record.get("state") or "new")
    if state in TERMINAL_STATES:
        return True
    return item.stage in {Stage.DONE, Stage.RETIRED} or item.status in {
        ItemStatus.DONE,
        ItemStatus.RETIRED,
    }


def merge_queue_case_active(db: FactoryDB, merge: Mapping[str, Any]) -> bool:
    """True while a merge job's queue resolver case still owns its ejection."""
    case_item_id = str(merge.get("queue_resolver_case") or "")
    if not case_item_id or case_item_id == "unavailable":
        return False
    case_item = db.get_item(case_item_id)
    if case_item is None:
        return False
    case = case_spec(case_item)
    if not case:
        return False
    return not case_is_terminal(case_item, case)


def _merge_job_owns_case(db: FactoryDB, case: Mapping[str, Any]) -> bool:
    key = str(case.get("key") or "")
    family = str(case.get("family") or "")
    for item in db.list_items():
        if item.kind is not ItemKind.MERGE_PR:
            continue
        if item.stage in {Stage.DONE, Stage.RETIRED} or item.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if not merge_queue_case_active(db, merge):
            continue
        ref_item = db.get_item(str(merge.get("queue_resolver_case") or ""))
        ref_case = case_spec(ref_item) if ref_item is not None else {}
        if key and str(ref_case.get("key") or "") == key:
            return True
        if family and str(ref_case.get("family") or "") == family:
            return True
    return False


def _strip_queue_ownership(merge: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in dict(merge).items()
        if not str(key).startswith(("queue_", "batch_"))
    }


def _release_merge_job(
    db: FactoryDB,
    job: Item,
    case_item_id: str,
    *,
    actor: str,
    reason: str,
) -> Item | None:
    """Clear one merge job's resolver ownership, re-queueing it when blocked."""
    for _attempt in range(2):
        current = db.get_item(job.id)
        if current is None:
            return None
        spec = dict(current.spec) if isinstance(current.spec, dict) else {}
        merge = (
            dict(spec.get("merge"))
            if isinstance(spec.get("merge"), dict)
            else {}
        )
        if str(merge.get("queue_resolver_case") or "") != case_item_id:
            return None
        prior_reason = str(merge.get("blocked_reason") or "")
        cleaned = _strip_queue_ownership(merge)
        terminal = current.stage in {Stage.DONE, Stage.RETIRED} or current.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }
        pending_gates = [
            gate
            for gate in db.list_gates(item_id=current.id)
            if gate.status in {GateStatus.PENDING, GateStatus.DEFERRED}
        ]
        requeue = (
            not terminal
            and current.status is ItemStatus.BLOCKED
            and not pending_gates
            and not merge.get("escalated")
            and not merge.get("conflict_verdict")
        )
        if requeue:
            cleaned.update(
                {
                    "state": "queued",
                    "mode": "",
                    "owner": "",
                    "armed_head": "",
                    "armed_at": 0.0,
                    "blocked_reason": "",
                    "prior_blocked_reason": prior_reason
                    or str(cleaned.get("prior_blocked_reason") or ""),
                    "conflict_verdict": False,
                }
            )
            cleaned.pop("conflict_verdict", None)
        new_spec = {**spec, "merge": cleaned}
        try:
            if requeue:
                updated = db.transition_item(
                    current.id,
                    to_status=ItemStatus.QUEUED,
                    expected_status=ItemStatus.BLOCKED,
                    updates={"spec": new_spec, "next_retry_at": 0.0},
                    actor=actor,
                    reason=(
                        f"resolver case {case_item_id} closed; merge job re-queued: "
                        f"{reason}"
                    )[:300],
                )
            else:
                if cleaned == merge:
                    return None
                updated = db.update_item(
                    current.id,
                    expected_version=current.version,
                    actor=actor,
                    spec=new_spec,
                )
            db.append_event(
                "item",
                current.id,
                "item.merge_resolver_released",
                actor=actor,
                payload={
                    "case_item_id": case_item_id,
                    "disposition": "requeued" if requeue else "ownership_cleared",
                    "reason": str(reason)[:500],
                    "prior_blocked_reason": prior_reason,
                },
            )
            return updated
        except (ConflictError, InvalidTransitionError):
            continue
    return None


def release_merge_jobs_for_case(
    db: FactoryDB,
    case_item: Item,
    *,
    actor: str,
    reason: str = "",
) -> list[str]:
    """Release every merge job whose queue ownership points at this case."""
    case = case_spec(case_item)
    if not case:
        return []
    job_ids: list[str] = []
    for value in case.get("affected") or []:
        job_ids.append(str(value))
    for entry in case.get("evidence") or []:
        if not isinstance(entry, Mapping):
            continue
        for field in ("merge_item_id", "item_id"):
            value = str(entry.get(field) or "")
            if value:
                job_ids.append(value)
    for item in db.list_items():
        if item.kind is not ItemKind.MERGE_PR:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        if str(merge.get("queue_resolver_case") or "") == case_item.id:
            job_ids.append(item.id)
    released: list[str] = []
    seen: set[str] = set()
    for job_id in job_ids:
        if not job_id or job_id == case_item.id or job_id in seen:
            continue
        seen.add(job_id)
        job = db.get_item(job_id)
        if job is None or job.kind is not ItemKind.MERGE_PR:
            continue
        updated = _release_merge_job(
            db,
            job,
            case_item.id,
            actor=actor,
            reason=reason or "resolver case closed",
        )
        if updated is None:
            continue
        released.append(job.id)
        _record(
            db,
            case_item.id,
            "resolver.merge_job_released",
            {
                "merge_item_id": job.id,
                "reason": str(reason or "resolver case closed")[:500],
            },
            actor=actor,
        )
    return released


def _turn_ceiling(budget_store: Any = None, stage: str = "resolver") -> tuple[float, int]:
    """A step's live per-turn money and wall clock, else the shipped defaults."""
    if budget_store is not None:
        row = budget_store.resolve_step(stage)
        return (
            float(row["max_cost_usd"]["value"]),
            int(row["max_time_s"]["value"]),
        )
    return TURN_COST_USD, TURN_TIME_S


def _turn_settings(
    cfg: FactoryConfig, omp: Any = None, stage: str = "resolver"
) -> tuple[float, int]:
    """A step's money and wall clock; the live budget store wins.

    Without a budget store the resolver config row feeds both resolver stages;
    in production the store is always attached.
    """
    store = getattr(omp, "budget_store", None)
    if store is not None:
        return _turn_ceiling(store, stage)
    resolver_cfg = getattr(cfg.app, "resolver", None)
    return (
        float(getattr(resolver_cfg, "turn_cost_usd", TURN_COST_USD)),
        int(getattr(resolver_cfg, "turn_time_s", TURN_TIME_S)),
    )


def _models(cfg: FactoryConfig) -> tuple[str, str]:
    stages = getattr(getattr(cfg.app, "omp", None), "stages", {}) or {}
    resolver = str(getattr(stages.get("resolver"), "model", "") or "")
    reviewer = str(getattr(stages.get("resolver_review"), "model", "") or "")
    return resolver, reviewer


def _live_model(omp: Any, stage: str) -> str:
    """The slot the runner resolves this stage to right now, if it can say."""
    resolver = getattr(omp, "model_for", None)
    if not callable(resolver):
        return ""
    try:
        return str(resolver(stage) or "")
    except Exception:  # noqa: BLE001 - evidence must never break the turn
        return ""


def _save(
    db: FactoryDB,
    item: Item,
    case: dict[str, Any],
    *,
    actor: str,
    updates: Mapping[str, Any] | None = None,
) -> Item:
    spec = dict(item.spec) if isinstance(item.spec, dict) else {}
    spec["resolver_case"] = case
    fields = dict(updates or {})
    fields["spec"] = spec
    try:
        return db.update_item(
            item.id, expected_version=item.version, actor=actor, **fields
        )
    except ConflictError:
        # A mid-turn spec write (base move, workspace evidence) advances the
        # dispatch version; the case still owns its own record.
        latest = db.get_item(item.id)
        if latest is None:
            raise
        current = dict(latest.spec) if isinstance(latest.spec, dict) else {}
        current["resolver_case"] = case
        fields["spec"] = current
        return db.update_item(
            latest.id, expected_version=latest.version, actor=actor, **fields
        )


def _record(db: FactoryDB, item_id: str, event: str, payload: dict[str, Any], *, actor: str) -> None:
    db.append_event("item", item_id, event, actor=actor, payload=payload)


def _nudge(previous: Mapping[str, Any], outcome: str, detail: str) -> str:
    kind = str(previous.get("verdict") or "") if previous else ""
    if outcome == "review_disagreed":
        review = previous.get("review") if isinstance(previous.get("review"), dict) else {}
        findings = "; ".join(
            str(x) for x in (review.get("disagreements") or previous.get("disagreements") or [])
        )[:1500]
        return (
            "The independent reviewer did not agree"
            + (f" ({kind})" if kind else "")
            + (f": {findings}." if findings else ".")
            + " Refine the diagnosis or take a different path; the next turn continues from this evidence."
        )
    if outcome == "insufficient_evidence":
        return (
            "The previous attempt ended without sufficient evidence. Gather the missing "
            "evidence from the case inputs or try a different diagnostic path; the next "
            "turn continues from this evidence."
        )
    if outcome in {"apply_failed", "verification_mismatch"}:
        return (
            f"The reviewed changeset could not be applied ({detail[:600]}). Produce a "
            "changeset that applies cleanly to the recorded base and whose verification "
            "commands reproduce the recorded exit codes."
        )
    if outcome in {"tampered_patch", "stale_patch"}:
        return (
            f"The reviewed patch no longer matches its recorded digest ({detail[:400]}). "
            "Regenerate the changeset from current evidence and re-run verification."
        )
    if outcome == "resolver_failed":
        return (
            f"The previous turn failed ({detail[:600]}). Try a different approach; the "
            "next turn continues from this evidence."
        )
    if outcome == "regressed":
        return (
            "The anomaly returned after deploy. The previous diagnosis is wrong or "
            "incomplete; re-diagnose from the fresh evidence and take a different path."
        )
    return detail or "Refine the approach and try again; the next turn continues from this evidence."


def _finish_iteration(
    db: FactoryDB,
    item: Item,
    case: dict[str, Any],
    *,
    actor: str,
    resolver_outcome: str,
    detail: str = "",
    review: dict[str, Any] | None = None,
    cost_usd: float = 0.0,
    duration_s: float = 0.0,
    next_state: str = "iterating",
) -> Item:
    iterations = list(case.get("iterations") or [])
    n = len(iterations) + 1
    entry = {
        "n": n,
        "attempt": int(case.get("attempt") or n),
        "resolver_outcome": resolver_outcome,
        "verdict": str((review or {}).get("verdict") or ""),
        "model": str((review or {}).get("model") or ""),
        "session_id": str((review or {}).get("session_id") or ""),
        "resolver_session": str(case.get("resolver_session") or ""),
        "conversation_path": str(case.get("conversation_path") or ""),
        "cost_usd": round(float(cost_usd), 6),
        "duration_s": round(float(duration_s), 1),
        "detail": str(detail)[:2000],
        "at": utc_now_iso(),
    }
    if review:
        entry["review"] = review
    iterations.append(entry)
    case["iterations"] = iterations
    if next_state == "iterating":
        case["nudge"] = _nudge(entry, resolver_outcome, detail)
        case["next_iteration_at"] = time.time() + NEXT_ITERATION_DELAY_S
    case["state"] = next_state
    saved = _save(db, item, case, actor=actor)
    if next_state == "iterating" and saved.status is ItemStatus.RUNNING:
        try:
            saved = db.transition_item(
                saved.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
                actor=actor,
                reason=f"resolver iteration {n} ended: {resolver_outcome}; next turn queued"[:300],
            )
        except (ConflictError, InvalidTransitionError):
            saved = db.get_item(saved.id) or saved
    _record(
        db,
        saved.id,
        "resolver.iteration",
        {"n": n, "outcome": resolver_outcome, "verdict": entry["verdict"]},
        actor=actor,
    )
    return saved


def _exhaust(
    db: FactoryDB,
    item: Item,
    case: dict[str, Any],
    which: str,
    *,
    actor: str,
    state: str = "turn_ceiling_exhausted",
    boundary: str = "",
    reason: str = "",
    numbers: Mapping[str, Any] | None = None,
) -> Item:
    """Retire a resolver case with a verdict, or escalate a real owner boundary.

    A turn or case ceiling (time or money) is the declared budget of the work
    and retires the case with a recorded verdict; only an explicit owner
    boundary (license, spend beyond the factory budget, cutover) opens a
    pending owner escalation, and it can never be bypassed.
    """
    case["state"] = state
    case["outcome"] = f"{state}:{which}"
    tb = case.get("turn_budget") if isinstance(case.get("turn_budget"), dict) else {}
    cost_usd = float(tb.get("cost_usd") or TURN_COST_USD)
    time_s = int(tb.get("time_s") or TURN_TIME_S)
    affected = [str(x) for x in case.get("affected") or [] if str(x)]
    target_id = affected[0] if affected else item.id
    measured = dict(numbers or {})
    attempts = int(case.get("attempt") or 0)
    conversation_path = str(case.get("conversation_path") or "")
    rows = _conversation_rows(Path(conversation_path)) if conversation_path else []
    completed = sum(1 for row in rows if str(row.get("role")) == "resolver")
    if completed:
        attempts = completed
    last_exchange = rows[-1] if rows else {}
    if state == "case_budget_exhausted":
        summary = (
            f"Resolver case {item.id} spent its case allowance without consensus or a "
            f"no-fix verdict ({reason[:160]})."
        )[:300]
        boot = "the resolver pair spent its case allowance without consensus or a no-fix verdict"
        question = (
            "The resolver pair spent its whole case allowance with neither an agreed "
            "changeset nor a reviewer no-fix verdict. Extend the allowance, park, or "
            "retire the affected work."
        )
    else:
        summary = (
            f"Resolver case {item.id} stopped when a turn exhausted its {which} ceiling "
            f"(${cost_usd:.2f} / {time_s}s per turn)."
        )[:300]
        boot = "the resolver turn exhausted its own money or wall-clock ceiling"
        question = (
            "A resolver turn exhausted its own money or wall-clock ceiling without a "
            "verified fix. Retry with an instruction, park, or retire the affected work."
        )
    owner_kind = gates_mod.owner_kind_of(boundary)
    verdict = str(case.get("outcome") or f"{state}:{which}")
    case["verdict"] = verdict
    gate: Gate | None = None
    if owner_kind:
        details = {
            "origin": "resolver",
            "boundary": owner_kind,
            "decision_kind": owner_kind,
            "support_class": "owner",
            "needs_boot": True,
            "boot": boot,
            "resolver_case": {
                "case_item_id": item.id,
                "key": case.get("key", ""),
                "family": case.get("family", ""),
                "state": case.get("state", ""),
                "iterations": list(case.get("iterations") or []),
                "turn_budget": {"cost_usd": cost_usd, "time_s": time_s, "which": which},
                "outcome": case.get("outcome", ""),
                "verdict": verdict,
                "conversation_path": conversation_path,
                "attempts": attempts,
                "last_exchange": last_exchange,
                **{
                    key: measured[key]
                    for key in (
                        "measured_usd",
                        "allowed_usd",
                        "measured_h",
                        "allowed_h",
                        "projected_usd",
                        "projected_h",
                    )
                    if key in measured
                },
            },
            "question": question,
            "on_approval": "retry the affected work with your instruction",
            "on_decline": "leave the anomaly in place",
            "options": ["retry", "park", "retire"],
            "stage": "backlog",
        }
        gate = gates_mod.open_owner_escalation(
            db,
            target_id,
            GateType.FAILURE_TRIAGE,
            summary,
            details=details,
            agent_reason=reason or summary,
            question=str(details["question"]),
            options=details["options"],
            actor=actor,
        )
        case["gate_id"] = gate.id
    else:
        case["gate_id"] = ""
    saved = _save(db, item, case, actor=actor)
    _record(
        db,
        saved.id,
        "resolver.stopped",
        {
            "state": state,
            "which": which,
            "verdict": verdict,
            "action": "owner_escalated" if gate is not None else "retired_with_verdict",
            "reason": str(reason or summary)[:2000],
            "case_item_id": saved.id,
            "affected": affected,
            "attempts": attempts,
            "measured_usd": float(measured.get("measured_usd") or 0.0),
            "allowed_usd": float(measured.get("allowed_usd") or 0.0),
            "measured_h": float(measured.get("measured_h") or 0.0),
            "allowed_h": float(measured.get("allowed_h") or 0.0),
            "conversation_path": conversation_path,
            "gate_id": str(gate.id) if gate is not None else "",
        },
        actor=actor,
    )
    if saved.status not in {ItemStatus.RETIRED, ItemStatus.DONE}:
        try:
            saved = db.transition_item(
                saved.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                actor=actor,
                reason=(
                    f"resolver stopped ({state}); owner card opened"
                    if gate is not None
                    else f"resolver stopped ({state}); verdict recorded"
                )[:300],
            )
        except (ConflictError, InvalidTransitionError):
            saved = db.get_item(saved.id) or saved
    release_merge_jobs_for_case(
        db, saved, actor=actor, reason=f"resolver stopped ({state}); verdict recorded"
    )
    return saved


# ---------------------------------------------------------------------------
# Case creation
# ---------------------------------------------------------------------------


def _anomaly_symptom(candidate: Mapping[str, Any]) -> str:
    evidence = candidate.get("evidence") if isinstance(candidate.get("evidence"), dict) else {}
    for key in ("summary", "error", "waiting_reason", "reason"):
        text = str(evidence.get(key) or "").strip()
        if text:
            return text[:500]
    return f"{candidate.get('kind', 'anomaly')} anomaly {candidate.get('key', '')}"[:500]


def _code_head(repo_dir: Path | str | None) -> str:
    value = identity.code_identity()
    if value:
        return value
    repo = Path(repo_dir or "")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _recent_event(db: FactoryDB, item_id: str, event: str, *, within_s: float) -> bool:
    cutoff = time.time() - within_s
    for row in db.list_recent_events(entity_type="item", entity_id=item_id, limit=100):
        if row.event_type == event and _epoch(row.ts) >= cutoff:
            return True
    return False


def _case_target(
    db: FactoryDB, key: str
) -> tuple[str, Item | None, str, bool, bool]:
    """Where ``key`` lands: the case id, the live case holding it, the retired
    prior case and whether it forces an owner card, and a ceiling suppression."""
    base_id = case_id_for(key)
    held = db.get_item(base_id)
    if held is not None and held.stage is not Stage.RETIRED:
        return held.id, held, "", False, False
    prior_case = ""
    force_owner = False
    if held is not None:
        prior = case_spec(held)
        outcome = str(prior.get("outcome") or "")
        if outcome.startswith(("turn_ceiling_exhausted", "case_budget_exhausted")):
            return base_id, None, "", False, True
        prior_case = held.id
        force_owner = outcome == "wrong_diagnosis"
        suffix = 1
        while True:
            candidate_id = f"{base_id}-r{suffix}"
            nxt = db.get_item(candidate_id)
            if nxt is None:
                return candidate_id, None, prior_case, force_owner, False
            if nxt.stage is not Stage.RETIRED:
                return nxt.id, nxt, prior_case, force_owner, False
            suffix += 1
    return base_id, None, "", False, False


def _case_budget(resolver_cfg: Any = None) -> dict[str, float]:
    """The case's whole-conversation allowance, from ``[resolver]`` when available."""
    return normalize_item_budget(
        float(getattr(resolver_cfg, "case_time_h", CASE_TIME_H)),
        float(getattr(resolver_cfg, "case_cost_usd", CASE_COST_USD)),
    )


def ensure_case(
    db: FactoryDB,
    candidate: Mapping[str, Any],
    *,
    repo_dir: Path | str | None = None,
    actor: str = "resolver",
    cfg: FactoryConfig | None = None,
) -> Item | None:
    """Create or fold one anomaly into its case item, or return None when suppressed."""
    key = str(candidate.get("key") or "").strip()
    if not key:
        return None
    family = str(candidate.get("family") or "").strip()
    base_id, held, prior_case, force_owner, suppressed = _case_target(db, key)
    if suppressed:
        if not _recent_event(db, base_id, "resolver.suppressed", within_s=DEDUPE_S):
            _record(
                db,
                base_id,
                "resolver.suppressed",
                {"key": key, "reason": "owner was told the case allowance was exhausted"},
                actor=actor,
            )
        return None
    if held is not None:
        if not _recent_event(db, held.id, "resolver.deduped", within_s=DEDUPE_S):
            _record(
                db,
                held.id,
                "resolver.deduped",
                {"key": key, "family": family},
                actor=actor,
            )
        return held
    if family:
        for other in db.list_items(track=Track.SUPPORT):
            if other.stage is Stage.RETIRED or other.id == base_id:
                continue
            other_case = case_spec(other)
            if str(other_case.get("family") or "") == family:
                affected = [str(x) for x in other_case.get("affected") or []]
                item_id = str(candidate.get("item_id") or "")
                if item_id and item_id not in affected:
                    affected.append(item_id)
                other_case["affected"] = affected
                _save(db, other, other_case, actor=actor)
                _record(
                    db,
                    other.id,
                    "resolver.merged",
                    {"key": key, "item_id": item_id, "family": family},
                    actor=actor,
                )
                return db.get_item(other.id) or other
    item_id = str(candidate.get("item_id") or "")
    case = {
        "key": key,
        "family": family,
        "kind": str(candidate.get("kind") or ""),
        "state": "new",
        "affected": [item_id] if item_id else [],
        "symptom": _anomaly_symptom(candidate),
        "evidence": [candidate.get("evidence") or {}],
        "root_cause": "",
        "existing_paths_failed": "",
        "blast_radius": "",
        "changeset": {},
        "verification": [],
        "rollback": "",
        "not_fixed": [],
        "iterations": [],
        "review": {},
        "review_model": "",
        "gate_id": "",
        "pr_url": "",
        "merge_commit": "",
        "outcome": "",
        "prior_case": prior_case,
        "force_owner": force_owner,
        "base_sha": _code_head(repo_dir),
        "created_at": utc_now_iso(),
    }
    created = db.create_item(
        kind=ItemKind.MAINTENANCE,
        title=f"Resolver case: {case['symptom'][:160]}",
        item_id=base_id,
        track=Track.SUPPORT,
        source=ItemSource.MAINTENANCE,
        stage=Stage.BACKLOG,
        status=ItemStatus.QUEUED,
        priority_tier=1,
        spec={
            "resolver_case": case,
            "budget": _case_budget(getattr(getattr(cfg, "app", None), "resolver", None)),
        },
        actor=actor,
    )
    _record(db, created.id, "resolver.case_opened", {"key": key, "family": family}, actor=actor)
    return created


def escalate_failure(
    db: FactoryDB,
    item: Item,
    gate: Gate,
    *,
    signature: str,
    evidence: Mapping[str, Any],
    cfg: FactoryConfig | None = None,
    actor: str = "system",
) -> Item | None:
    """Hand one technical failure with no known repair to the resolver.

    The case's ``affected`` list is the ownership edge; the gate is deferred to
    the case item so the sweep never re-delegates it to a support turn.
    """
    from autofactory import failure_classes

    cls = failure_classes.classify(signature)
    candidate = {
        "key": f"technical:{gate.id}",
        "family": f"technical:{cls.name if cls is not None else 'unknown'}",
        "kind": "technical_failure",
        "item_id": item.id,
        "evidence": {
            **dict(evidence),
            "summary": str(evidence.get("summary") or signature)[:2000],
            "signature": str(signature)[:2000],
            "gate_id": gate.id,
        },
    }
    repo_dir = getattr(getattr(cfg, "app", None), "paths", None)
    case_item = ensure_case(
        db,
        candidate,
        repo_dir=getattr(repo_dir, "repo_dir", None),
        actor=actor,
        cfg=cfg,
    )
    if case_item is None:
        return None
    now = utc_now_iso()
    handling = {
        "state": "waiting",
        "tier": 2,
        "support_item_id": case_item.id,
        "started_at": now,
        "updated_at": now,
        "waiting_reason": "",
    }
    gate_details = {"support_class": "technical", "agent_handling": handling}
    if gate.status is GateStatus.PENDING:
        try:
            db.defer_gate(
                gate.id,
                actor=actor,
                details=gate_details,
                event_payload={
                    "from_status": "pending",
                    "to_status": "deferred",
                    "class": "technical",
                    "tier": 2,
                    "support_item_id": case_item.id,
                    "reason": "technical failure handed to the resolver",
                },
            )
        except ConflictError:
            db.annotate_gate(gate.id, "agent_handling", handling, actor=actor)
    else:
        db.annotate_gate(gate.id, "agent_handling", handling, actor=actor)
    _record(
        db,
        item.id,
        "resolver.escalated",
        {
            "gate_id": gate.id,
            "case_item_id": case_item.id,
            "key": candidate["key"],
            "family": candidate["family"],
        },
        actor=actor,
    )
    return case_item


@dataclass(frozen=True)
class EvictPreview:
    """The exact handoff a confirmed eviction performs, and why it cannot."""

    allowed: bool
    reason: str
    case_id: str
    case_exists: bool
    turn_cost_usd: float
    turn_time_s: int
    resolver_enabled: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "case_id": self.case_id,
            "case_exists": self.case_exists,
            "turn": {"cost_usd": self.turn_cost_usd, "time_s": self.turn_time_s},
            "resolver_enabled": self.resolver_enabled,
        }


def _evict_refusal(
    db: FactoryDB, item: Item, *, enabled: bool, suppressed: bool
) -> str:
    """Why this item cannot be handed to the resolver right now; empty when it can."""
    if is_case(item):
        return f"{item.id} is a resolver case; a case cannot be evicted into a case"
    if item.stage is Stage.RETIRED or item.status in {
        ItemStatus.DONE,
        ItemStatus.RETIRED,
    }:
        return f"{item.id} is already {item.status.value}; there is nothing to evict"
    live = [run for run in db.list_stage_runs(item_id=item.id) if not run.finished_at]
    if live or item.status in {ItemStatus.RUNNING, ItemStatus.TROUBLESHOOTING}:
        where = (
            f"stage run {live[-1].id} on {live[-1].stage.value}"
            if live
            else f"its {item.stage.value} turn"
        )
        return f"{item.id} is {item.status.value} ({where}); evict after it settles"
    for gate in db.list_gates(item_id=item.id):
        # An unanswered row stores resolved_at as the empty string, not NULL;
        # only a real stamp (the half-resolved writer) counts as answered.
        if gate.status in {GateStatus.PENDING, GateStatus.DEFERRED} and not gate.resolved_at:
            return (
                f"{item.id} holds {gate.gate_type.value} gate {gate.id} "
                f"({gate.status.value}); answer or dismiss it first, or resolving it "
                "would requeue the item out of the handoff"
            )
    if not enabled:
        return "the resolver is switched off; turn it on in Autonomy first"
    if suppressed:
        return (
            f"{item.id}'s prior case exhausted its turn ceiling; an owner card holds "
            "that decision, so the resolver will not open another case"
        )
    return ""


def evict_preview(
    db: FactoryDB,
    item: Item,
    *,
    budget_store: Any = None,
    enabled: bool = True,
) -> EvictPreview:
    """What ``evict`` would do, computed without writes; the TUI's modal text."""
    cost_usd, time_s = _turn_ceiling(budget_store)
    case_id, held, _prior, _force, suppressed = _case_target(db, f"operator:{item.id}")
    reason = _evict_refusal(db, item, enabled=enabled, suppressed=suppressed)
    return EvictPreview(
        allowed=not reason,
        reason=reason,
        case_id=case_id,
        case_exists=held is not None,
        turn_cost_usd=cost_usd,
        turn_time_s=time_s,
        resolver_enabled=enabled,
    )


def evict(
    db: FactoryDB,
    item: Item,
    *,
    actor: str,
    reason: str,
    repo_dir: Path | str | None = None,
    budget_store: Any = None,
    enabled: bool = True,
) -> tuple[Item, Item, EvictPreview]:
    """Park one item and open the resolver case that repairs it.

    The case row and the PARKED transition land in one transaction, so no tick
    can dispatch the item between the handoff and the case opening. A live case
    holding this item's key is reused; an already-parked handoff writes nothing
    but the deduped event.
    """
    preview = evict_preview(db, item, budget_store=budget_store, enabled=enabled)
    if not preview.allowed:
        raise ConflictError(preview.reason)
    key = f"operator:{item.id}"
    with db.transaction():
        current = db.get_item(item.id)
        if current is None:
            raise NotFoundError(f"item not found: {item.id!r}")
        _case_id, _held, _prior, _force, suppressed = _case_target(db, key)
        refusal = _evict_refusal(db, current, enabled=enabled, suppressed=suppressed)
        if refusal:
            raise ConflictError(refusal)
        case = ensure_case(
            db,
            {
                "key": key,
                "family": "",
                "kind": "operator_evict",
                "item_id": current.id,
                "evidence": {
                    "summary": f"operator evicted {current.id}: {reason}"[:500],
                    "reason": reason,
                    "actor": actor,
                },
            },
            repo_dir=repo_dir,
            actor=actor,
        )
        if case is None:
            raise ConflictError(
                f"{current.id}'s prior case exhausted its turn ceiling; the resolver "
                "will not open another"
            )
        marker = current.spec.get("resolver_evict") if isinstance(current.spec, dict) else None
        already = (
            current.status is ItemStatus.PARKED
            and isinstance(marker, dict)
            and str(marker.get("case_item_id") or "") == case.id
        )
        if already:
            saved = current
        else:
            spec = dict(current.spec) if isinstance(current.spec, dict) else {}
            spec["resolver_evict"] = {
                "case_item_id": case.id,
                "at": utc_now_iso(),
                "actor": actor,
                "reason": reason,
            }
            saved = db.transition_item(
                current.id,
                to_status=ItemStatus.PARKED,
                expected_version=current.version,
                updates={"spec": spec},
                actor=actor,
                reason=f"evicted to resolver case {case.id}: {reason}"[:300],
            )
        _record(
            db,
            saved.id,
            "resolver.evicted",
            {
                "case_item_id": case.id,
                "key": key,
                "deduped": already,
                "actor": actor,
                "reason": reason,
            },
            actor=actor,
        )
    return (
        saved,
        case,
        evict_preview(db, saved, budget_store=budget_store, enabled=enabled),
    )


# ---------------------------------------------------------------------------
# The resolver turn
# ---------------------------------------------------------------------------


@dataclass
class _Turn:
    cost_usd: float = 0.0
    duration_s: float = 0.0
    error_class: str = ""
    error: str = ""
    paused: bool = False
    model: str = ""
    session_id: str = ""


def _clone(cfg: FactoryConfig, item_id: str, run_id: str) -> IsolatedWorkspace:
    workspace = IsolatedWorkspace(
        source_repo=Path(cfg.app.paths.repo_dir),
        workspaces_root=Path(cfg.app.paths.workspaces_dir),
        item_id=item_id,
        run_id=run_id,
        sparkrun_bin=cfg.app.sparkrun.binary,
        gh_bin=cfg.app.github.gh_binary,
        sparkrun_home=cfg.app.sparkrun.home_override,
    )
    workspace.clone()
    return workspace


def _git(path: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, timeout=120, check=False
    )
    if check and proc.returncode != 0:
        raise WorkspaceError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()[:300]}"
        )
    return proc


def _log_tails(db: FactoryDB, affected: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    total = 0
    for item_id in affected:
        for run in db.list_stage_runs(item_id=item_id):
            path = str(run.log_path or "")
            if not path or path in out or total >= LOG_TOTAL_BYTES:
                continue
            try:
                data = Path(path).read_bytes()
            except OSError:
                continue
            tail = data[-min(LOG_TAIL_BYTES, LOG_TOTAL_BYTES - total):]
            out[path] = tail.decode("utf-8", "replace")
            total += len(tail)
    return out


def _gate_escalation(db: FactoryDB, case: Mapping[str, Any]) -> dict[str, Any]:
    for item_id in case.get("affected") or []:
        for gate in db.list_gates(item_id=str(item_id)):
            details = gate.details if isinstance(gate.details, dict) else {}
            escalation = details.get("escalation")
            if isinstance(escalation, dict):
                return escalation
    return {}


def _subject_gate_id(db: FactoryDB, case: Mapping[str, Any]) -> str:
    for candidate in case.get("evidence") or []:
        if isinstance(candidate, Mapping) and candidate.get("gate_id"):
            return str(candidate["gate_id"])
    return ""


def _conversation_path(cfg: FactoryConfig, item: Item) -> Path:
    """The case's append-only JSONL, a sibling of the per-iteration patch dirs."""
    return Path(cfg.app.paths.state_dir) / "resolver" / item.id / "conversation.jsonl"


def _bounded(value: Any, limit: int = CONVERSATION_TEXT_LIMIT) -> str:
    return str(value or "")[:limit]


def _append_conversation(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(dict(row), sort_keys=True) + "\n")


def _conversation_rows(path: Path) -> list[dict[str, Any]]:
    """Every intact row; a torn or corrupt line is skipped, never fatal."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _conversation_context(
    rows: list[dict[str, Any]], max_bytes: int
) -> list[dict[str, Any]]:
    """Newest-first fit under ``max_bytes``, returned oldest-first; the newest row is trimmed, never dropped."""
    kept: list[dict[str, Any]] = []
    for row in reversed(rows):
        candidate = [row, *kept]
        if len(json.dumps(candidate, sort_keys=True).encode("utf-8")) <= max_bytes:
            kept = candidate
            continue
        if not kept:
            trimmed = {
                key: row[key]
                for key in (
                    "n",
                    "attempt",
                    "role",
                    "model",
                    "session_id",
                    "outcome",
                    "verdict",
                    "cost_usd",
                    "at",
                )
                if key in row
            }
            trimmed["truncated"] = True
            if len(json.dumps([trimmed], sort_keys=True).encode("utf-8")) <= max_bytes:
                kept = [trimmed]
        break
    return kept


def _conversation_limit(omp: Any) -> int:
    """The stored projection cap, floored at the minimum so a projection always fits a few turns."""
    store = getattr(omp, "roles_store", None)
    value: int | None = None
    if store is not None:
        try:
            value = int(store.conversation_max_bytes())
        except (TypeError, ValueError):
            value = None
    if value is None:
        return roles.CONVERSATION_DEFAULT_MAX_BYTES
    return max(roles.CONVERSATION_MIN_BYTES, value)


def _note(path: Path, attempt: int, role: str, **fields: Any) -> None:
    """Append one conversation row with the next index."""
    row = {
        "n": len(_conversation_rows(path)) + 1,
        "attempt": attempt,
        "role": role,
        "at": utc_now_iso(),
        **fields,
    }
    _append_conversation(path, row)


def _budget_stop(
    db: FactoryDB, omp: Any, item: Item, cost_usd: float, max_time_s: int
) -> dict[str, Any] | None:
    """The case allowance this turn's ceiling would exceed, or ``None``.

    Grants (an operator-approved overage) extend the allowance, exactly as the
    overage card computes it.
    """
    store = getattr(omp, "budget_store", None)
    totals = estimates.item_totals(db, item)
    grants = estimates.item_budget_grants(item)
    allowed_usd = round(estimates.budget_usd(item, store) + grants["usd_extension"], 6)
    allowed_h = round(
        estimates.time_envelope_s(item, store) / 3600.0 + grants["h_extension"], 3
    )
    measured_usd = float(totals["recorded_usd"])
    measured_h = float(totals["recorded_h"])
    projected_usd = round(measured_usd + float(cost_usd), 6)
    projected_h = round(measured_h + float(max_time_s) / 3600.0, 3)
    if projected_usd <= allowed_usd and projected_h <= allowed_h:
        return None
    return {
        "measured_usd": measured_usd,
        "measured_h": measured_h,
        "allowed_usd": allowed_usd,
        "allowed_h": allowed_h,
        "projected_usd": projected_usd,
        "projected_h": projected_h,
    }


def _write_inputs(
    db: FactoryDB,
    cfg: FactoryConfig,
    case_item: Item,
    case: dict[str, Any],
    clone: Path,
    *,
    iteration: int,
    max_bytes: int,
    review: bool = False,
    patch_path: Path | None = None,
) -> dict[str, Any]:
    root = clone / ".resolver"
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "verify").mkdir(parents=True, exist_ok=True)
    conversation = _conversation_rows(_conversation_path(cfg, case_item))
    payload: dict[str, Any] = {
        "case_item_id": case_item.id,
        "anomaly_key": case.get("key", ""),
        "family": case.get("family", ""),
        "kind": case.get("kind", ""),
        "base_sha": case.get("base_sha", ""),
        "symptom": case.get("symptom", ""),
        "evidence": case.get("evidence") or [],
        "escalation": _gate_escalation(db, case),
        "affected": case.get("affected") or [],
        "subject": {
            "affected_item": (case.get("affected") or [""])[0],
            "gate_id": _subject_gate_id(db, case),
            "symptom": case.get("symptom", ""),
            "evidence": case.get("evidence") or [],
        },
        "scope_rule": (
            "Diagnose only the subject anomaly. Do not inspect autofactory/resolver.py, "
            "autofactory/tests/test_resolver.py, the resolver/reviewer prompts, or the "
            "resolver's own implementation and tests; they are not the subject of this case."
        ),
        "iteration": iteration,
        "conversation": _conversation_context(conversation, max_bytes),
        "turn_budget": case.get("turn_budget")
        or {"cost_usd": TURN_COST_USD, "time_s": TURN_TIME_S},
    }
    payload["turn_notice"] = _turn_notice(
        float(payload["turn_budget"].get("cost_usd") or TURN_COST_USD),
        int(payload["turn_budget"].get("time_s") or TURN_TIME_S),
    )
    if review:
        payload.update(
            {
                "diagnosis": {
                    "root_cause": case.get("root_cause", ""),
                    "existing_paths_failed": case.get("existing_paths_failed", ""),
                    "blast_radius": case.get("blast_radius", ""),
                    "rollback": case.get("rollback", ""),
                    "not_fixed": case.get("not_fixed") or [],
                    "verification": case.get("verification") or [],
                },
                "changeset_sha": (case.get("changeset") or {}).get("sha256", ""),
            }
        )
        if patch_path is None:
            payload["proposal"] = {
                "recommendation": "no_fix",
                "reason": case.get("no_fix_reason", ""),
            }
    else:
        payload["previous_outcome"] = case.get("nudge", "")
        payload["previous_iterations"] = [
            {
                "n": entry.get("n"),
                "resolver_outcome": entry.get("resolver_outcome"),
                "verdict": entry.get("verdict"),
                "detail": str(entry.get("detail") or "")[:1200],
            }
            for entry in (case.get("iterations") or [])[-3:]
        ]
    (root / "case.json").write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    if conversation:
        (root / "conversation.jsonl").write_text(
            "".join(json.dumps(row, sort_keys=True) + "\n" for row in conversation),
            encoding="utf-8",
        )
    _copy_previous_patches(cfg, case_item, root, iteration=iteration)
    for idx, (path, tail) in enumerate(_log_tails(db, case.get("affected") or []).items()):
        (root / "logs" / f"{idx:02d}-{Path(path).name}").write_text(tail, encoding="utf-8")
    snapshot = root / "db-snapshot.db"
    db.snapshot_to(snapshot)
    tool_dir = root / "bin"
    tool_dir.mkdir(parents=True, exist_ok=True)
    tool = tool_dir / "resolver-db"
    tool.write_bytes(Path(__file__).with_name("resolver_db.py").read_bytes())
    tool.chmod(0o755)
    if patch_path is not None and patch_path.is_file():
        (root / "changeset.patch").write_bytes(patch_path.read_bytes())
    (root / "verify").mkdir(exist_ok=True)
    return payload


def _copy_previous_patches(
    cfg: FactoryConfig, case_item: Item, root: Path, *, iteration: int
) -> None:
    """Every earlier changeset, so an old finding reaches a turn the projection dropped."""
    base = Path(cfg.app.paths.state_dir) / "resolver" / case_item.id
    for path in sorted(base.glob("iter-*/changeset.patch")):
        try:
            number = int(path.parent.name.split("-", 1)[1])
        except (IndexError, ValueError):
            continue
        if number >= iteration:
            continue
        target = root / "previous" / f"iter-{number}.patch"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())


def _diff_files(diff: str) -> list[str]:
    files: list[str] = []
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:].strip()
            if path.startswith("b/"):
                path = path[2:]
        elif line.startswith("--- "):
            path = line[4:].strip()
            if path.startswith("a/"):
                path = path[2:]
        else:
            continue
        if path in {"", "/dev/null"}:
            continue
        if path not in files:
            files.append(path)
    return files


def _validate_changeset(
    payload: Mapping[str, Any], *, case: Mapping[str, Any], repo: Path
) -> dict[str, Any]:
    diff = payload.get("diff")
    if not isinstance(diff, str) or not diff.strip():
        raise ValueError("resolver payload requires a non-empty 'diff'")
    data = diff.encode("utf-8")
    if len(data) > DIFF_MAX_BYTES:
        raise ValueError(f"changeset diff exceeds {DIFF_MAX_BYTES} bytes")
    if "Binary files" in diff or "GIT binary patch" in diff:
        raise ValueError("binary changes are not accepted in a resolver changeset")
    files = _diff_files(diff)
    if not files:
        raise ValueError("changeset diff names no files")
    if len(files) > DIFF_MAX_FILES:
        raise ValueError(f"changeset touches more than {DIFF_MAX_FILES} files")
    for path in files:
        if path.startswith("/") or "\\" in path:
            raise ValueError(f"changeset path is not repository-relative: {path!r}")
        parts = path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError(f"changeset path escapes the repository: {path!r}")
        if path == "autofactory/state" or path.startswith("autofactory/state/"):
            raise ValueError("changes to autofactory/state are refused")
        if path.startswith(".git/") or path == ".git":
            raise ValueError("changes to .git are refused")
    if str(payload.get("base_sha") or "") != str(case.get("base_sha") or ""):
        raise ValueError("resolver payload base_sha does not match the case base")
    if str(payload.get("anomaly_key") or "") != str(case.get("key") or ""):
        raise ValueError("resolver payload anomaly_key does not match the case key")
    noted = payload.get("not_fixed")
    if not isinstance(noted, list):
        raise ValueError("resolver payload requires a 'not_fixed' list")
    verification = payload.get("verification")
    if not isinstance(verification, list) or not verification:
        raise ValueError("resolver payload requires at least one verification command")
    checks: list[dict[str, Any]] = []
    for entry in verification:
        if not isinstance(entry, Mapping):
            raise ValueError("verification entries must be objects")
        command = str(entry.get("command") or "").strip()
        if not command:
            raise ValueError("verification command must be non-empty")
        code = entry.get("exit_code")
        if not isinstance(code, int) or isinstance(code, bool):
            raise ValueError("verification exit_code must be an integer")
        checks.append({"command": command, "exit_code": code})
    return {
        "diff": diff,
        "files": files,
        "verification": checks,
        "not_fixed": [str(x)[:500] for x in noted],
        "sha256": hashlib.sha256(data).hexdigest(),
        "stat": f"{len(files)} files, {len(data)} bytes",
    }


def _review_verdict(
    payload: Mapping[str, Any],
    *,
    sha: str,
    forbidden: Iterable[Path],
    no_patch: bool = False,
) -> dict[str, Any]:
    verdict = str(payload.get("verdict") or "").strip()
    if no_patch:
        # A no-fix proposal has nothing to diff: the reviewer either accepts the
        # claim or sends the pair back to the conversation.
        if verdict not in {"no_fix", "disagree"}:
            raise ValueError("a no-fix proposal is answered no_fix or disagree")
        for key in ("diagnosis", "reason", "model"):
            if not isinstance(payload.get(key), str) or not str(payload[key]).strip():
                raise ValueError(f"reviewer payload requires non-empty {key!r}")
        for key in ("disagreements", "inspected"):
            if not isinstance(payload.get(key), list):
                raise ValueError(f"reviewer payload requires list {key!r}")
        _check_inspected(payload, forbidden)
        return dict(payload)
    if verdict not in {"agree", "disagree", "insufficient_evidence"}:
        raise ValueError("reviewer verdict must be agree, disagree or insufficient_evidence")
    for key in ("diagnosis", "verification", "falsifier_tested", "reason", "model"):
        if not isinstance(payload.get(key), str) or not str(payload[key]).strip():
            raise ValueError(f"reviewer payload requires non-empty {key!r}")
    for key in ("diff_entails_diagnosis", "root_cause_supported", "verification_falsifies", "rollback_executable", "not_fixed_honest"):
        if not isinstance(payload.get(key), bool):
            raise ValueError(f"reviewer payload requires boolean {key!r}")
    if str(payload.get("changeset_sha") or "") != sha:
        raise ValueError("reviewer changeset_sha does not match the reviewed patch")
    for key in ("disagreements", "inspected"):
        if not isinstance(payload.get(key), list):
            raise ValueError(f"reviewer payload requires list {key!r}")
    _check_inspected(payload, forbidden)
    if verdict == "agree" and not all(
        bool(payload.get(key))
        for key in (
            "diff_entails_diagnosis",
            "root_cause_supported",
            "verification_falsifies",
            "rollback_executable",
            "not_fixed_honest",
        )
    ):
        raise ValueError("agree requires every reviewer sub-verdict to agree")
    return dict(payload)


def _check_inspected(payload: Mapping[str, Any], forbidden: Iterable[Path]) -> None:
    roots = [str(path.resolve()) for path in forbidden if str(path)]
    for entry in payload.get("inspected") or []:
        text = str(entry)
        resolved = str(Path(text).expanduser().resolve()) if text else ""
        for root in roots:
            if root and (text == root or text.startswith(root + "/") or resolved.startswith(root + "/")):
                raise ValueError("reviewer inspected a tainted resolver path")


def _run_reviewer(
    db: FactoryDB,
    cfg: FactoryConfig,
    omp: Any,
    case_item: Item,
    case: dict[str, Any],
    *,
    iteration: int,
    patch_path: Path | None,
    sha: str,
    cost_usd: float,
    max_time_s: int,
    max_bytes: int,
    transcript_dir: Path,
    actor: str,
    is_paused: Callable[[], bool] | None = None,
    pause_identity: Callable[[], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], _Turn]:
    turn = _Turn()
    if is_paused is not None and is_paused():
        at = pause_identity() if pause_identity is not None else {}
        run = db.create_stage_run(
            item_id=case_item.id,
            stage=Stage.BACKLOG,
            attempt=iteration,
            runner_kind=RunnerKind.OMP,
            status="paused",
            run_id=f"{case_item.id}-review-i{iteration}",
            actor=actor,
        )
        db.finish_stage_run(
            run.id,
            status="paused",
            output={"iteration": iteration, "refused": True, "pause": dict(at)},
            error_class="paused",
            error_detail="scheduler paused before the resolver review",
            actor=actor,
        )
        turn.error_class = "paused"
        turn.error = "paused before the resolver review"
        turn.paused = True
        return {}, turn
    try:
        workspace = _clone(cfg, case_item.id, f"resolve-review-{iteration}")
    except WorkspaceError as exc:
        turn.error_class = "workspace_error"
        turn.error = str(exc)[:2000]
        return {}, turn
    started = time.time()
    # The runner writes omp-resolver_review-<id>-review-<iter>-a<attempt>.jsonl:
    # attempt 1 first, so the live row names a real file, then the result's.
    transcript = omp.transcript_path(
        "resolver_review", f"{case_item.id}-review-{iteration}-a1", transcript_dir
    )
    run = db.create_stage_run(
        item_id=case_item.id,
        stage=Stage.BACKLOG,
        attempt=iteration,
        runner_kind=RunnerKind.OMP,
        run_id=f"{case_item.id}-review-i{iteration}",
        log_path=str(transcript),
        actor=actor,
    )
    verdict_ok = False
    try:
        if patch_path is not None:
            _git(workspace.path, ["apply", "--index", str(patch_path)])
        data = _write_inputs(
            db,
            cfg,
            case_item,
            case,
            workspace.path,
            iteration=iteration,
            max_bytes=max_bytes,
            review=True,
            patch_path=patch_path,
        )
        request = {
            "rubric": (
                [
                    "does the no-fix claim hold: is the blocked work obsolete or unfixable here",
                    "did the resolver support it from the case evidence",
                ]
                if patch_path is None
                else [
                    "does the diff entail the diagnosis",
                    "is the root cause supported by the cited pointers",
                    "does the recorded verification falsify the named alternatives",
                    "is the rollback executable",
                    "is not_fixed honest",
                ]
            ),
            "patch": ".resolver/changeset.patch" if patch_path is not None else "",
            "case": ".resolver/case.json",
            "db_snapshot": ".resolver/db-snapshot.db (read-only)",
            "db_tool": ".resolver/bin/resolver-db",
            "changeset_sha": sha,
            "turn_budget": {"cost_usd": cost_usd, "time_s": max_time_s},
            "notice": _turn_notice(cost_usd, max_time_s),
        }
        if patch_path is None:
            request["proposal"] = "no_fix"
        (workspace.path / ".resolver" / "review-request.json").write_text(
            json.dumps(request, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        forbidden = [Path(cfg.app.paths.sessions_dir), transcript_dir]
        for attempt in (1, 2):
            result = omp.run_stage(
                "resolver_review",
                context_block=json.dumps(data, indent=2, sort_keys=True),
                cwd=workspace.path,
                transcript_dir=transcript_dir,
                run_id=f"{case_item.id}-review-{iteration}-a{attempt}",
                max_cost_usd=cost_usd,
                max_time_s=max_time_s,
            )
            transcript = result.transcript_path or transcript
            turn.cost_usd += float(result.cost_usd or 0.0)
            turn.duration_s = time.time() - started
            turn.model = str(getattr(result, "model", "") or "")
            turn.session_id = str(getattr(result, "session_id", "") or "")
            if result.ok:
                resolver_session = str(case.get("resolver_session") or "")
                if not turn.session_id or turn.session_id == resolver_session:
                    turn.error_class = "reviewer_session_not_independent"
                    turn.error = (
                        "the reviewer must run in its own agent session; "
                        f"session {turn.session_id or '(absent)'} "
                        f"matches the resolver's {resolver_session or '(absent)'}"
                    )[:2000]
                    break
                try:
                    verdict = _review_verdict(
                        result.payload,
                        sha=sha,
                        forbidden=forbidden,
                        no_patch=patch_path is None,
                    )
                    turn.duration_s = time.time() - started
                    verdict_ok = True
                    return verdict, turn
                except ValueError as exc:
                    turn.error = str(exc)[:2000]
                    data["previous_error"] = str(exc)
                    continue
            turn.error_class = result.error_class or turn.error_class
            turn.error = (result.error_detail or turn.error or "reviewer turn failed")[:2000]
            break
    except (WorkspaceError, OSError) as exc:
        turn.error_class = "workspace_error"
        turn.error = str(exc)[:2000]
    finally:
        turn.duration_s = time.time() - started
        db.finish_stage_run(
            run.id,
            status="succeeded" if verdict_ok else "failed",
            cost_usd=turn.cost_usd,
            output={"iteration": iteration, "verdict": verdict_ok},
            log_path=str(transcript),
            error_class="" if verdict_ok else (turn.error_class or "schema_error"),
            error_detail="" if verdict_ok else turn.error,
            actor=actor,
        )
        workspace.cleanup()
    return {}, turn


def _ceiling_error(turn: Any) -> str:
    """Which per-turn ceiling the runner reported, if any."""
    cls = str(getattr(turn, "error_class", "") or "")
    code = getattr(turn, "returncode", None)
    if cls == "budget_exceeded" or code == 3:
        return "money"
    if cls == "timeout" or code == 124:
        return "time"
    return ""


def _turn_notice(cost_usd: float, time_s: int) -> str:
    hours = time_s / 3600.0
    return f"${cost_usd:.2f} and {hours:g}h per turn"


def _budget_reason(stop: Mapping[str, Any]) -> str:
    return (
        f"recorded ${stop['measured_usd']:.2f} of ${stop['allowed_usd']:.2f} and "
        f"{stop['measured_h']:.2f} h of {stop['allowed_h']:.2f} h; the next turn's "
        f"ceiling would reach ${stop['projected_usd']:.2f} / {stop['projected_h']:.2f} h"
    )


def _review_exchange(
    db: FactoryDB,
    cfg: FactoryConfig,
    omp: Any,
    item: Item,
    case: dict[str, Any],
    *,
    iteration: int,
    turn: _Turn,
    no_fix: str,
    max_bytes: int,
    transcript_dir: Path,
    actor: str,
    is_paused: Callable[[], bool] | None,
    pause_identity: Callable[[], dict[str, Any]] | None,
) -> Any:
    """One reviewer turn on the latest proposal, then the case's next state."""
    from autofactory.pipeline.support import SupportStageResult

    conversation_path = Path(str(case.get("conversation_path") or ""))
    attempt = int(case.get("attempt") or 0)
    reviewed_sha = "" if no_fix else str((case.get("changeset") or {}).get("sha256") or "")
    patch_path = (
        None
        if no_fix
        else Path(str((case.get("changeset") or {}).get("path") or ""))
    )
    review_cost_usd, review_time_s = _turn_settings(cfg, omp, "resolver_review")
    # The reviewer's prompt, request file, and any ceiling card all read this.
    case["turn_budget"] = {"cost_usd": review_cost_usd, "time_s": review_time_s}
    stop = _budget_stop(db, omp, item, review_cost_usd, review_time_s)
    if stop is not None:
        saved = _finish_iteration(
            db,
            item,
            case,
            actor=actor,
            resolver_outcome="case_budget_exhausted",
            detail=_budget_reason(stop),
            cost_usd=turn.cost_usd,
            duration_s=turn.duration_s,
            next_state="case_budget_exhausted",
        )
        return SupportStageResult(
            ok=True,
            item=_exhaust(
                db,
                saved,
                case_spec(saved),
                "budget",
                actor=actor,
                state="case_budget_exhausted",
                reason=_budget_reason(stop),
                numbers=stop,
            ),
        )
    review, review_turn = _run_reviewer(
        db,
        cfg,
        omp,
        item,
        case,
        iteration=iteration,
        patch_path=patch_path,
        sha=reviewed_sha,
        cost_usd=review_cost_usd,
        max_time_s=review_time_s,
        max_bytes=max_bytes,
        transcript_dir=transcript_dir,
        actor=actor,
        is_paused=is_paused,
        pause_identity=pause_identity,
    )
    if getattr(review_turn, "paused", False):
        saved = _finish_iteration(
            db,
            item,
            case,
            actor=actor,
            resolver_outcome="paused",
            detail=review_turn.error,
            cost_usd=turn.cost_usd,
            duration_s=turn.duration_s,
        )
        return SupportStageResult(
            ok=False,
            item=saved,
            error="paused before the resolver review",
            error_class="paused",
            exec_status="paused",
        )
    _note(
        conversation_path,
        attempt,
        "reviewer",
        model=review_turn.model,
        session_id=review_turn.session_id,
        verdict=str((review or {}).get("verdict") or ""),
        reason=_bounded(review_turn.error or (review or {}).get("reason") or ""),
        disagreements=[
            _bounded(entry) for entry in ((review or {}).get("disagreements") or [])
        ][:50],
        changeset={"sha256": reviewed_sha} if reviewed_sha else {},
        cost_usd=review_turn.cost_usd,
    )
    case["review_session"] = review_turn.session_id
    # The model that ran the review, from the stream; the agent's own report
    # and the live slot are fallbacks, config last.
    review_model = review_turn.model or str(review.get("model") or "")
    case["review_model"] = (
        review_model or _live_model(omp, "resolver_review") or _models(cfg)[1]
    )
    if review:
        review = {
            **review,
            "model": case["review_model"],
            "session_id": review_turn.session_id,
        }
    case["review"] = review
    total_cost = turn.cost_usd + review_turn.cost_usd
    total_duration = turn.duration_s + review_turn.duration_s
    ceiling = _ceiling_error(review_turn)
    if ceiling:
        saved = _finish_iteration(
            db,
            item,
            case,
            actor=actor,
            resolver_outcome="reviewer_turn_ceiling",
            detail=review_turn.error,
            review=review or None,
            cost_usd=total_cost,
            duration_s=total_duration,
            next_state="turn_ceiling_exhausted",
        )
        return SupportStageResult(
            ok=True,
            item=_exhaust(db, saved, case_spec(saved), ceiling, actor=actor),
        )
    if no_fix:
        if review and str(review.get("verdict")) == "no_fix":
            case["no_fix_by"] = "reviewer"
            saved = _finish_iteration(
                db,
                item,
                case,
                actor=actor,
                resolver_outcome="not_fixable",
                detail=str(case.get("no_fix_reason") or "")[:2000],
                review=review,
                cost_usd=total_cost,
                duration_s=total_duration,
                next_state="not_fixable",
            )
            return SupportStageResult(ok=True, item=saved)
        detail = review_turn.error or "the reviewer did not accept the no-fix proposal"
        outcome = "insufficient_evidence" if not review else "review_disagreed"
        saved = _finish_iteration(
            db,
            item,
            case,
            actor=actor,
            resolver_outcome=outcome,
            detail=detail,
            review=review,
            cost_usd=total_cost,
            duration_s=total_duration,
        )
        return SupportStageResult(ok=True, item=saved)
    if review and str(review.get("verdict")) == "agree":
        saved = _finish_iteration(
            db,
            item,
            case,
            actor=actor,
            resolver_outcome="reviewed_agree",
            review=review,
            cost_usd=total_cost,
            duration_s=total_duration,
            next_state="reviewed_agree",
        )
        saved = _reviewed_agree(db, saved, case_spec(saved), actor=actor, review=review)
        return SupportStageResult(ok=True, item=db.get_item(saved.id) or saved)
    detail = review_turn.error or "reviewer did not agree"
    outcome = "insufficient_evidence" if not review else "review_disagreed"
    saved = _finish_iteration(
        db,
        item,
        case,
        actor=actor,
        resolver_outcome=outcome,
        detail=detail,
        review=review,
        cost_usd=total_cost,
        duration_s=total_duration,
    )
    return SupportStageResult(ok=True, item=saved)


def _run_iteration(
    db: FactoryDB,
    cfg: FactoryConfig,
    omp: Any,
    item: Item,
    case: dict[str, Any],
    *,
    repo_dir: Path,
    transcript_dir: Path,
    actor: str,
    is_paused: Callable[[], bool] | None,
    pause_identity: Callable[[], dict[str, Any]] | None = None,
) -> Any:
    from autofactory.pipeline.support import SupportStageResult

    if is_paused is not None and is_paused():
        return SupportStageResult(
            ok=False,
            item=item,
            error="paused before the resolver turn",
            error_class="paused",
            exec_status="paused",
        )
    head = _code_head(repo_dir)
    if head and case.get("base_sha") and head != case.get("base_sha"):
        case["base_sha"] = head
        item = _save(db, item, case, actor=actor)
        _record(db, item.id, "resolver.base_moved", {"base_sha": head}, actor=actor)
    iteration = len(case.get("iterations") or []) + 1
    cost_usd, max_time_s = _turn_settings(cfg, omp)
    case["turn_budget"] = {"cost_usd": cost_usd, "time_s": max_time_s}
    conversation_path = _conversation_path(cfg, item)
    attempt = 1 + sum(
        1
        for row in _conversation_rows(conversation_path)
        if str(row.get("role")) == "resolver"
    )
    case["attempt"] = attempt
    case["conversation_path"] = str(conversation_path)
    max_bytes = _conversation_limit(omp)
    stop = _budget_stop(db, omp, item, cost_usd, max_time_s)
    if stop is not None:
        return SupportStageResult(
            ok=True,
            item=_exhaust(
                db,
                item,
                case,
                "budget",
                actor=actor,
                state="case_budget_exhausted",
                reason=_budget_reason(stop),
                numbers=stop,
            ),
        )
    no_fix = ""
    workspace: IsolatedWorkspace | None = None
    started = time.time()
    run = db.create_stage_run(
        item_id=item.id,
        stage=Stage.BACKLOG,
        attempt=iteration,
        runner_kind=RunnerKind.OMP,
        run_id=f"{item.id}-i{iteration}",
        log_path=str(omp.transcript_path("resolver", f"{item.id}-i{iteration}", transcript_dir)),
        actor=actor,
    )
    turn = _Turn()
    try:
        workspace = _clone(cfg, item.id, f"resolve-{iteration}")
        if case.get("base_sha"):
            _git(workspace.path, ["checkout", "--detach", str(case["base_sha"])])
        inputs = _write_inputs(
            db, cfg, item, case, workspace.path, iteration=iteration, max_bytes=max_bytes
        )
        (workspace.path / ".resolver" / "turn-request.json").write_text(
            json.dumps(
                {
                    "case": ".resolver/case.json",
                    "db_snapshot": ".resolver/db-snapshot.db (read-only)",
                    "db_tool": ".resolver/bin/resolver-db",
                    "logs": ".resolver/logs/",
                    "turn_budget": case["turn_budget"],
                    "notice": _turn_notice(cost_usd, max_time_s),
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        result = omp.run_stage(
            "resolver",
            context_block=json.dumps(inputs, indent=2, sort_keys=True),
            cwd=workspace.path,
            transcript_dir=transcript_dir,
            run_id=f"{item.id}-i{iteration}",
            max_cost_usd=cost_usd,
            max_time_s=max_time_s,
        )
        turn.cost_usd = float(result.cost_usd or 0.0)
        turn.duration_s = time.time() - started
        # Evidence of what actually ran: the stream's model and session, with
        # the live slot only as a model fallback.
        turn.model = str(getattr(result, "model", "") or "") or _live_model(omp, "resolver")
        turn.session_id = str(getattr(result, "session_id", "") or "")
        case["resolver_model"] = turn.model
        case["resolver_session"] = turn.session_id
        if not result.ok:
            turn.error_class = result.error_class or "resolver_failed"
            turn.error = (result.error_detail or "resolver turn failed")[:2000]
            _note(
                conversation_path,
                attempt,
                "resolver",
                model=turn.model,
                session_id=turn.session_id,
                outcome="failed",
                reason=_bounded(turn.error),
                cost_usd=turn.cost_usd,
            )
            db.finish_stage_run(
                run.id,
                status="failed",
                cost_usd=turn.cost_usd,
                tokens_in=int(result.tokens_in or 0),
                tokens_out=int(result.tokens_out or 0),
                output={"iteration": iteration, "error": turn.error},
                log_path=result.transcript_path or run.log_path,
                error_class=turn.error_class,
                error_detail=turn.error,
                actor=actor,
            )
            saved = _finish_iteration(
                db,
                item,
                case,
                actor=actor,
                resolver_outcome="resolver_failed",
                detail=turn.error,
                cost_usd=turn.cost_usd,
                duration_s=turn.duration_s,
                next_state="turn_ceiling_exhausted" if _ceiling_error(result) else "iterating",
            )
            ceiling = _ceiling_error(result)
            if ceiling:
                return SupportStageResult(
                    ok=True,
                    item=_exhaust(db, saved, case_spec(saved), ceiling, actor=actor),
                )
            return SupportStageResult(ok=True, item=saved)
        payload = dict(result.payload)
        if payload.get("insufficient_evidence"):
            _note(
                conversation_path,
                attempt,
                "resolver",
                model=turn.model,
                session_id=turn.session_id,
                outcome="insufficient_evidence",
                reason=_bounded(payload.get("reason")),
                cost_usd=turn.cost_usd,
            )
            db.finish_stage_run(
                run.id,
                status="succeeded",
                cost_usd=turn.cost_usd,
                tokens_in=int(result.tokens_in or 0),
                tokens_out=int(result.tokens_out or 0),
                output={"iteration": iteration, "insufficient_evidence": True},
                log_path=result.transcript_path or run.log_path,
                actor=actor,
            )
            saved = _finish_iteration(
                db,
                item,
                case,
                actor=actor,
                resolver_outcome="insufficient_evidence",
                detail=str(payload.get("reason") or "")[:2000],
                cost_usd=turn.cost_usd,
                duration_s=turn.duration_s,
            )
            return SupportStageResult(ok=True, item=saved)
        if str(payload.get("recommendation") or "").strip() == "no_fix":
            reason = str(payload.get("reason") or "").strip()
            db.finish_stage_run(
                run.id,
                status="succeeded",
                cost_usd=turn.cost_usd,
                tokens_in=int(result.tokens_in or 0),
                tokens_out=int(result.tokens_out or 0),
                output={"iteration": iteration, "recommendation": "no_fix"},
                log_path=result.transcript_path or run.log_path,
                actor=actor,
            )
            if not reason:
                _note(
                    conversation_path,
                    attempt,
                    "resolver",
                    model=turn.model,
                    session_id=turn.session_id,
                    outcome="invalid_no_fix",
                    reason="a no-fix reply needs a non-empty reason",
                    cost_usd=turn.cost_usd,
                )
                saved = _finish_iteration(
                    db,
                    item,
                    case,
                    actor=actor,
                    resolver_outcome="invalid_no_fix",
                    detail="a no-fix reply needs a non-empty reason",
                    cost_usd=turn.cost_usd,
                    duration_s=turn.duration_s,
                )
                return SupportStageResult(ok=True, item=saved)
            case["no_fix_reason"] = reason[:2000]
            _note(
                conversation_path,
                attempt,
                "resolver",
                model=turn.model,
                session_id=turn.session_id,
                outcome="no_fix",
                reason=_bounded(reason),
                cost_usd=turn.cost_usd,
            )
            # A proposal, not a verdict: the reviewer confirms or sends it back.
            return _review_exchange(
                db,
                cfg,
                omp,
                item,
                case,
                iteration=iteration,
                turn=turn,
                no_fix=reason,
                max_bytes=max_bytes,
                transcript_dir=transcript_dir,
                actor=actor,
                is_paused=is_paused,
                pause_identity=pause_identity,
            )
        case.update(
            {
                "symptom": str(payload.get("symptom") or case.get("symptom") or ""),
                "root_cause": str(payload.get("root_cause") or ""),
                "existing_paths_failed": str(payload.get("existing_paths_failed") or ""),
                "blast_radius": str(payload.get("blast_radius") or ""),
                "rollback": str(payload.get("rollback") or ""),
                "not_fixed": list(payload.get("not_fixed") or []),
                "verification": list(payload.get("verification") or []),
            }
        )
        try:
            changeset = _validate_changeset(payload, case=case, repo=workspace.path)
        except ValueError as exc:
            turn.error_class = "invalid_changeset"
            turn.error = str(exc)[:2000]
            _note(
                conversation_path,
                attempt,
                "resolver",
                model=turn.model,
                session_id=turn.session_id,
                outcome="invalid_changeset",
                reason=_bounded(turn.error),
                cost_usd=turn.cost_usd,
            )
            db.finish_stage_run(
                run.id,
                status="failed",
                cost_usd=turn.cost_usd,
                tokens_in=int(result.tokens_in or 0),
                tokens_out=int(result.tokens_out or 0),
                output={"iteration": iteration, "error": turn.error},
                log_path=result.transcript_path or run.log_path,
                error_class=turn.error_class,
                error_detail=turn.error,
                actor=actor,
            )
            saved = _finish_iteration(
                db,
                item,
                case,
                actor=actor,
                resolver_outcome="invalid_changeset",
                detail=turn.error,
                cost_usd=turn.cost_usd,
                duration_s=turn.duration_s,
            )
            return SupportStageResult(ok=True, item=saved)
        patch_dir = (
            Path(cfg.app.paths.state_dir) / "resolver" / item.id / f"iter-{iteration}"
        )
        patch_dir.mkdir(parents=True, exist_ok=True)
        patch_path = patch_dir / "changeset.patch"
        patch_path.write_bytes(changeset["diff"].encode("utf-8"))
        (patch_dir / "verification.json").write_text(
            json.dumps(changeset["verification"], indent=2, sort_keys=True), encoding="utf-8"
        )
        case["changeset"] = {
            "path": str(patch_path),
            "sha256": changeset["sha256"],
            "files": changeset["files"],
            "stat": changeset["stat"],
        }
        case["verification"] = changeset["verification"]
        _note(
            conversation_path,
            attempt,
            "resolver",
            model=turn.model,
            session_id=turn.session_id,
            outcome="proposed",
            diagnosis={
                "symptom": _bounded(case.get("symptom")),
                "root_cause": _bounded(case.get("root_cause")),
                "existing_paths_failed": _bounded(case.get("existing_paths_failed")),
                "blast_radius": _bounded(case.get("blast_radius")),
                "rollback": _bounded(case.get("rollback")),
                "not_fixed": [_bounded(x) for x in case.get("not_fixed") or []][:50],
            },
            changeset=dict(case["changeset"]),
            cost_usd=turn.cost_usd,
        )
        db.finish_stage_run(
            run.id,
            status="succeeded",
            cost_usd=turn.cost_usd,
            tokens_in=int(result.tokens_in or 0),
            tokens_out=int(result.tokens_out or 0),
            output={"iteration": iteration, "changeset": case["changeset"]},
            log_path=result.transcript_path or run.log_path,
            actor=actor,
        )
    except (WorkspaceError, OSError) as exc:
        turn.error_class = "workspace_error"
        turn.error = str(exc)[:2000]
        turn.duration_s = time.time() - started
        _note(
            conversation_path,
            attempt,
            "resolver",
            model=turn.model,
            session_id=turn.session_id,
            outcome="workspace_error",
            reason=_bounded(turn.error),
            cost_usd=turn.cost_usd,
        )
        if not run.finished_at:
            db.finish_stage_run(
                run.id,
                status="failed",
                cost_usd=turn.cost_usd,
                output={"iteration": iteration, "error": turn.error},
                error_class=turn.error_class,
                error_detail=turn.error,
                actor=actor,
            )
        saved = _finish_iteration(
            db,
            item,
            case,
            actor=actor,
            resolver_outcome="workspace_error",
            detail=turn.error,
            cost_usd=turn.cost_usd,
            duration_s=turn.duration_s,
        )
        return SupportStageResult(ok=True, item=saved)
    finally:
        if workspace is not None:
            workspace.cleanup()

    return _review_exchange(
        db,
        cfg,
        omp,
        item,
        case,
        iteration=iteration,
        turn=turn,
        no_fix=no_fix,
        max_bytes=max_bytes,
        transcript_dir=transcript_dir,
        actor=actor,
        is_paused=is_paused,
        pause_identity=pause_identity,
    )


def _reviewed_agree(
    db: FactoryDB, item: Item, case: dict[str, Any], *, actor: str, review: dict[str, Any]
) -> Item:
    changeset = case.get("changeset") or {}
    sha = str(changeset.get("sha256") or "")
    case["state"] = "approved"
    case["gate_id"] = ""
    saved = _save(db, item, case, actor=actor)
    if saved.status is ItemStatus.RUNNING:
        try:
            saved = db.transition_item(
                saved.id,
                to_status=ItemStatus.BLOCKED,
                expected_status=ItemStatus.RUNNING,
                actor=actor,
                reason="reviewer agreed; resolver changeset applies in budget"[:300],
            )
        except (ConflictError, InvalidTransitionError):
            saved = db.get_item(saved.id) or saved
    _record(
        db,
        saved.id,
        "resolver.reviewed_agree",
        {
            "changeset_sha": sha,
            "resolver_model": case.get("resolver_model", ""),
            "review_model": case.get("review_model", ""),
            "resolver_session": case.get("resolver_session", ""),
            "review_session": case.get("review_session", ""),
            "applied_in_budget": True,
        },
        actor=actor,
    )
    return saved


def run_case_turn(
    db: FactoryDB,
    cfg: FactoryConfig,
    omp: Any,
    item: Item,
    *,
    repo_dir: Path,
    transcript_dir: Path,
    actor: str = "support",
    is_paused: Callable[[], bool] | None = None,
    pause_identity: Callable[[], dict[str, Any]] | None = None,
) -> Any:
    """One dispatch of a resolver case item: either an iteration or a park."""
    from autofactory.pipeline.support import SupportStageResult

    case = case_spec(item)
    if not case:
        return SupportStageResult(
            ok=False,
            item=item,
            error="not a resolver case",
            error_class="resolver_error",
        )
    state = str(case.get("state") or "new")
    if state in {"new", "iterating"} and _anomaly_clear(db, cfg, case):
        saved = _close_cleared(db, item, case, actor=actor)
        return SupportStageResult(ok=True, item=saved)
    if state in {"new", "iterating"}:
        return _run_iteration(
            db,
            cfg,
            omp,
            item,
            case,
            repo_dir=repo_dir,
            transcript_dir=transcript_dir,
            actor=actor,
            is_paused=is_paused,
            pause_identity=pause_identity,
        )
    saved = item
    if item.status is ItemStatus.RUNNING:
        try:
            saved = db.transition_item(
                item.id,
                to_status=ItemStatus.BLOCKED,
                expected_status=ItemStatus.RUNNING,
                actor=actor,
                reason=f"resolver case is {state}; the sweep owns the next step"[:300],
            )
        except (ConflictError, InvalidTransitionError):
            saved = db.get_item(item.id) or item
    return SupportStageResult(ok=True, item=saved)


# ---------------------------------------------------------------------------
# Apply
# ---------------------------------------------------------------------------


def _pr_number(url: str) -> int | None:
    match = re.search(r"/pull/(\d+)", str(url or ""))
    return int(match.group(1)) if match else None


def _apply_iteration_failure(
    db: FactoryDB, item: Item, case: dict[str, Any], outcome: str, detail: str, *, actor: str
) -> Item:
    return _finish_iteration(
        db, item, case, actor=actor, resolver_outcome=outcome, detail=detail
    )


def _run_verification(workspace: Path, checks: Iterable[Mapping[str, Any]]) -> str:
    for entry in checks:
        command = str(entry.get("command") or "").strip()
        expected = entry.get("exit_code")
        proc = subprocess.run(
            ["/bin/sh", "-lc", command],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
        if proc.returncode != expected:
            return (
                f"verification mismatch for {command!r}: expected exit {expected}, "
                f"got {proc.returncode}"
            )
    return ""


def apply_case(db: FactoryDB, cfg: FactoryConfig, item: Item, *, actor: str = "resolver") -> Item:
    """Apply an approved, reviewed changeset through the normal PR lane."""
    case = case_spec(item)
    if str(case.get("state")) not in {"approved", "awaiting_approval", "reviewed_agree"}:
        return item
    changeset = case.get("changeset") if isinstance(case.get("changeset"), dict) else {}
    patch_path = Path(str(changeset.get("path") or ""))
    if not patch_path.is_file():
        return _apply_iteration_failure(
            db, item, case, "stale_patch", "the reviewed patch file is missing", actor=actor
        )
    data = patch_path.read_bytes()
    sha = hashlib.sha256(data).hexdigest()
    if sha != str(changeset.get("sha256") or ""):
        return _apply_iteration_failure(
            db, item, case, "tampered_patch", "the reviewed patch digest changed", actor=actor
        )
    iteration = len(case.get("iterations") or [])
    workspace = None
    try:
        workspace = _clone(cfg, item.id, f"apply-{iteration}")
        check = _git(workspace.path, ["apply", "--check", str(patch_path)], check=False)
        if check.returncode != 0:
            return _apply_iteration_failure(
                db,
                item,
                case,
                "apply_failed",
                f"git apply --check failed: {(check.stderr or check.stdout).strip()[:600]}",
                actor=actor,
            )
        _git(workspace.path, ["apply", "--index", str(patch_path)])
        mismatch = _run_verification(workspace.path, case.get("verification") or [])
        if mismatch:
            return _apply_iteration_failure(
                db, item, case, "verification_mismatch", mismatch, actor=actor
            )
        files = [str(path) for path in changeset.get("files") or []]
        message = f"resolver: {str(case.get('symptom') or case.get('key') or 'fix anomaly')}"[:72]
        commit_sha = workspace.commit_and_push(paths=files, message=message)
        title = f"Resolver: {str(case.get('symptom') or case.get('key') or 'fix anomaly')}"[:120]
        review = case.get("review") if isinstance(case.get("review"), dict) else {}
        checks = [
            f"`{check.get('command', '')}` exited {check.get('exit_code', '')}"
            for check in case.get("verification") or []
        ]
        checks.append(
            f"reviewer verdict {review.get('verdict') or 'none'} "
            f"({case.get('review_model', '')}, iteration {iteration})"
        )
        body = pr_body(
            what_why=f"Resolver case `{item.id}` (anomaly `{case.get('key', '')}`): "
            f"{case.get('symptom') or case.get('key') or 'fix anomaly'}. "
            f"Root cause: {case.get('root_cause', '')}",
            mechanism="Changed " + ", ".join(f"`{path}`" for path in files) + ". "
            f"Earlier paths failed: {case.get('existing_paths_failed', '')}",
            verification="; ".join(checks) + ".",
            risk=f"Blast radius: {case.get('blast_radius', '')}. "
            f"Rollback: {case.get('rollback', '')}",
            not_covered="; ".join(case.get("not_fixed") or []) or "nothing",
            checklist=checklist(tests=True, push_gate=False, docs=False),
        )
        published = workspace.open_or_update_pr(title=title, body=body, commit_sha=commit_sha)
        db.record_published_pr(
            item.id,
            published.pr_url,
            branch=published.branch,
            commit_sha=published.commit_sha,
            base=workspace.base_branch,
        )
    except (WorkspaceError, OSError) as exc:
        return _apply_iteration_failure(
            db, item, case, "apply_failed", str(exc)[:2000], actor=actor
        )
    finally:
        if workspace is not None:
            workspace.cleanup()
    number = _pr_number(published.pr_url)
    if number is None:
        return _apply_iteration_failure(
            db, item, case, "apply_failed", "the published PR has no number", actor=actor
        )
    case["state"] = "applied"
    case["outcome"] = "applied"
    case["pr_url"] = published.pr_url
    case["merge_commit"] = ""
    case["applied_at"] = utc_now_iso()
    saved = _save(
        db,
        item,
        case,
        actor=actor,
        updates={"pr_url": published.pr_url, "pr_branch": published.branch},
    )
    try:
        db.request_pr_merge(number, requester="resolver")
        job_id = f"item-merge-pr-{number}"
        case = case_spec(db.get_item(saved.id) or saved)
        case["merge_job_id"] = job_id
        saved = _save(db, db.get_item(saved.id) or saved, case, actor=actor)
    except (ConflictError, ValueError) as exc:
        _record(db, saved.id, "resolver.merge_request_failed", {"error": str(exc)[:500]}, actor=actor)
    _record(
        db,
        saved.id,
        "resolver.applied",
        {"pr_url": published.pr_url, "changeset_sha": sha, "commit_sha": published.commit_sha},
        actor=actor,
    )
    _record(
        db,
        saved.id,
        "resolver.changeset_applied",
        {
            "pr_url": published.pr_url,
            "changeset_sha": sha,
            "commit_sha": published.commit_sha,
            "affected": [str(x) for x in case.get("affected") or []],
        },
        actor=actor,
    )
    if saved.status not in {ItemStatus.RETIRED, ItemStatus.DONE}:
        try:
            saved = db.transition_item(
                saved.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                actor=actor,
                reason="reviewed resolver changeset applied and queued for merge"[:300],
            )
        except (ConflictError, InvalidTransitionError):
            saved = db.get_item(saved.id) or saved
    return saved


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------


def _anomaly_clear(db: FactoryDB, cfg: FactoryConfig, case: Mapping[str, Any]) -> bool:
    """True when the trigger that opened the case no longer holds."""
    key = str(case.get("key") or "")
    family = str(case.get("family") or "")
    if key.startswith("technical:"):
        gate_id = key.split(":", 1)[1].strip()
        gate = db.get_gate(gate_id) if gate_id else None
        if gate is None:
            return True
        if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
            return True
        host = db.get_item(gate.item_id)
        if host is None:
            return True
        return host.stage in {Stage.DONE, Stage.RETIRED} or host.status in {
            ItemStatus.DONE,
            ItemStatus.RETIRED,
        }
    if key.startswith(("watch:", "operator:")) or family.startswith("watch:"):
        # The watch and the operator evict inject cases outside the daemon's
        # four triggers, so the candidate list cannot speak for them: the watch
        # closes its own never-started case, and an evicted case iterates until
        # it is verified, rejected, or a ceiling opens an owner card.
        return False
    if family == "merge_queue_ejection" or key.startswith("merge_queue:"):
        # The merge job keeps the anomaly alive while it still owns the case;
        # once it merges, retires, or releases the ownership the case clears.
        return not _merge_job_owns_case(db, case)
    resolver_cfg = getattr(cfg.app, "resolver", None)
    candidates = health.resolver_candidates(
        db,
        now=time.time(),
        grace_s=float(getattr(resolver_cfg, "grace_s", TIER3_GRACE_S)),
        stuck_s=float(getattr(resolver_cfg, "stuck_s", STUCK_S)),
        repeat_n=int(getattr(resolver_cfg, "repeat_n", REPEAT_N)),
    )
    return not any(
        str(candidate.get("key")) == key
        or (family and str(candidate.get("family")) == family)
        for candidate in candidates
    )


def _close_cleared(
    db: FactoryDB, item: Item, case: dict[str, Any], *, actor: str
) -> Item:
    """Close a case whose subject anomaly was fixed or retired elsewhere."""
    case["state"] = "resolved"
    case["outcome"] = "anomaly_cleared"
    saved = _save(db, item, case, actor=actor)
    _record(
        db,
        saved.id,
        "resolver.anomaly_cleared",
        {"key": case.get("key", ""), "family": case.get("family", "")},
        actor=actor,
    )
    if saved.status not in {ItemStatus.RETIRED, ItemStatus.DONE}:
        try:
            saved = db.transition_item(
                saved.id,
                to_stage=Stage.RETIRED,
                to_status=ItemStatus.RETIRED,
                actor=actor,
                reason="resolver anomaly cleared elsewhere; case closed with no changeset"[:300],
            )
        except (ConflictError, InvalidTransitionError):
            saved = db.get_item(saved.id) or saved
    release_merge_jobs_for_case(
        db, saved, actor=actor, reason="resolver anomaly cleared elsewhere"
    )
    return saved


def _retire_case(db: FactoryDB, item: Item, *, reason: str, actor: str) -> Item:
    """Retire one case item; a stale status or an illegal move is not worth failing."""
    if item.status in {ItemStatus.RETIRED, ItemStatus.DONE}:
        return item
    try:
        saved = db.transition_item(
            item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor=actor,
            reason=reason[:300],
        )
    except (ConflictError, InvalidTransitionError):
        saved = db.get_item(item.id) or item
    release_merge_jobs_for_case(db, saved, actor=actor, reason=reason)
    return saved


def _linked_gates(db: FactoryDB, item: Item, case: Mapping[str, Any]) -> list[Gate]:
    """Open gates that point at this case: its own owner gate and its handoffs."""
    own = str(case.get("gate_id") or "")
    return [
        gate
        for gate in db.list_gates()
        if gate.status in {GateStatus.PENDING, GateStatus.DEFERRED}
        and (gate.id == own or gates_mod.support_item_id(gate) == item.id)
    ]


def _retire_unfixable(
    db: FactoryDB,
    item: Item,
    case: dict[str, Any],
    *,
    verdict: str,
    actor: str,
    by: str = "resolver",
) -> Item:
    """A no-fix verdict: reject the linked gates, retire the work."""
    reason = f"not fixable: {verdict}"
    for gate in _linked_gates(db, item, case):
        try:
            db.resolve_gate(
                gate.id, GateStatus.REJECTED, actor=actor, note=reason[:300]
            )
        except (ConflictError, ValueError):
            continue
    affected = [str(x) for x in case.get("affected") or [] if str(x)]
    for affected_id in affected:
        target = db.get_item(affected_id)
        if target is None or target.stage is Stage.RETIRED or target.status is ItemStatus.RETIRED:
            continue
        _retire_case(db, target, reason=reason, actor=actor)
    _record(
        db,
        item.id,
        "resolver.no_fix",
        {
            "key": case.get("key", ""),
            "family": case.get("family", ""),
            "reason": verdict[:1000],
            "affected": affected,
            "by": by,
        },
        actor=actor,
    )
    saved = _save(db, item, case, actor=actor)
    return _retire_case(db, saved, reason=reason, actor=actor)


def _reopen_rejected(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    case: dict[str, Any],
    *,
    linked: Iterable[Gate],
    note: str,
    actor: str,
) -> list[str]:
    """An owner rejection steers the next attempt: a fresh case keeps the note.

    Retiring the old case voids the gates that pointed at it, so each affected
    item's handoff is opened again on the new case.
    """
    evidence: dict[str, Any] = {}
    for entry in case.get("evidence") or []:
        if isinstance(entry, Mapping):
            evidence.update(entry)
    evidence.update({"rejection_note": note, "prior_case": item.id})
    reopened: list[str] = []
    for affected_id in [str(x) for x in case.get("affected") or [] if str(x)]:
        target = db.get_item(affected_id)
        if target is None or target.stage is Stage.RETIRED or target.status is ItemStatus.RETIRED:
            continue
        candidate = {
            "key": case.get("key", ""),
            "family": case.get("family", ""),
            "kind": case.get("kind", ""),
            "item_id": target.id,
            "evidence": evidence,
        }
        created = ensure_case(
            db, candidate, repo_dir=cfg.app.paths.repo_dir, actor=actor, cfg=cfg
        )
        if created is None:
            continue
        now = utc_now_iso()
        gate_ids: list[str] = []
        for gate in linked:
            if gate.item_id != target.id:
                continue
            details = {
                key: value
                for key, value in (gate.details or {}).items()
                if key not in {"voided", "void_reason", "superseded_by", "agent_handling"}
            }
            details.update(
                {
                    "support_class": "technical",
                    "agent_handling": {
                        "state": "waiting",
                        "tier": 2,
                        "support_item_id": created.id,
                        "started_at": now,
                        "updated_at": now,
                        "waiting_reason": "",
                    },
                }
            )
            try:
                fresh = db.open_gate(
                    target.id,
                    gate.gate_type,
                    gate.summary,
                    details=details,
                    actor=actor,
                    pause_item=False,
                    initial_status=GateStatus.DEFERRED,
                )
            except (ConflictError, ValueError):
                continue
            if fresh is not None:
                gate_ids.append(fresh.id)
        _record(
            db,
            target.id,
            "resolver.reopened_after_rejection",
            {
                "prior_case": item.id,
                "case_item_id": created.id,
                "rejection_note": note[:1000],
                "gate_ids": gate_ids,
            },
            actor=actor,
        )
        reopened.append(created.id)
    return reopened


def _case_gate(db: FactoryDB, case: Mapping[str, Any]) -> Gate | None:
    gate_id = str(case.get("gate_id") or "")
    return db.get_gate(gate_id) if gate_id else None


def _contains(cfg: FactoryConfig, sha: str) -> bool:
    if not sha:
        return False
    head = _code_head(cfg.app.paths.repo_dir)
    if not head:
        return False
    if head == sha:
        return True
    repo = Path(cfg.app.paths.repo_dir)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, head],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _requeue(db: FactoryDB, item: Item, *, actor: str, reason: str) -> Item:
    try:
        return db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=item.status,
            updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
            actor=actor,
            reason=reason[:300],
        )
    except (ConflictError, InvalidTransitionError):
        return db.get_item(item.id) or item


def _clear_tier3(db: FactoryDB, item_id: str, *, actor: str) -> list[str]:
    cleared: list[str] = []
    for gate in db.list_gates(item_id=item_id, status=GateStatus.PENDING):
        if not gates_mod.is_tier3_technical(gate):
            continue
        try:
            db.resolve_gate(
                gate.id,
                GateStatus.APPROVED,
                actor=actor,
                note="resolver deploy landed; anomaly cleared",
                next_item_status=ItemStatus.QUEUED,
                details={"cleared_by": "resolver"},
            )
            cleared.append(gate.id)
        except ConflictError:
            continue
    return cleared


def _verification_pending(db: FactoryDB, cfg: FactoryConfig, case: Mapping[str, Any]) -> tuple[bool, bool]:
    """(anomaly_clear, a stage run completed after deploy)."""
    clear = _anomaly_clear(db, cfg, case)
    deployed = _epoch(case.get("deployed_at"))
    affected = {str(x) for x in case.get("affected") or []}
    completed = any(
        run.status == "succeeded"
        and run.item_id in affected
        and _epoch(run.finished_at) >= deployed
        for run in db.list_stage_runs()
    )
    return clear, completed


def _advance_case(
    db: FactoryDB,
    cfg: FactoryConfig,
    item: Item,
    case: dict[str, Any],
    *,
    now: float,
    actor: str,
    report: dict[str, Any],
) -> tuple[Item, dict[str, Any]]:
    state = str(case.get("state") or "new")
    if state == "not_fixable":
        if item.stage is Stage.RETIRED or item.status in {
            ItemStatus.RETIRED, ItemStatus.DONE
        }:
            return item, case
        reason = str(case.get("no_fix_reason") or "").strip() or "the resolver reported no fix"
        case["outcome"] = "not_fixable"
        case["no_fix_reason"] = reason
        report["no_fix"].append(item.id)
        return (
            _retire_unfixable(
                db,
                item,
                case,
                verdict=reason,
                actor=actor,
                by=str(case.get("no_fix_by") or "resolver"),
            ),
            case,
        )
    if state in TERMINAL_STATES:
        return item, case
    if state in {"new", "iterating"} and item.status is not ItemStatus.RUNNING:
        if _anomaly_clear(db, cfg, case):
            report["cleared"].append(item.id)
            return _close_cleared(db, item, case, actor=actor), case
    if item.status is ItemStatus.RUNNING:
        live = [
            run
            for run in db.list_stage_runs(item_id=item.id)
            if not run.finished_at
        ]
        if not live:
            # The dispatched turn ended without settling (a dropped result or a
            # runner stop). Recover the case into the next iteration instead of
            # leaving it in ``new`` with a running item.
            iterations = list(case.get("iterations") or [])
            runs = db.list_stage_runs(item_id=item.id)
            failed = [run for run in runs if run.status in {"failed", "interrupted"}]
            if not iterations and failed:
                last = failed[-1]
                iterations.append(
                    {
                        "n": 1,
                        "resolver_outcome": last.error_class or "failed",
                        "verdict": "",
                        "model": "",
                        "cost_usd": round(float(last.cost_usd or 0.0), 6),
                        "duration_s": 0.0,
                        "detail": str(last.error_detail or "recovered after a dropped result")[:2000],
                        "at": utc_now_iso(),
                    }
                )
            case["iterations"] = iterations
            case["state"] = "iterating"
            case["next_iteration_at"] = now
            saved = _save(db, item, case, actor=actor)
            try:
                saved = db.transition_item(
                    saved.id,
                    to_status=ItemStatus.QUEUED,
                    expected_status=ItemStatus.RUNNING,
                    updates={"retry_count": 0, "last_error_sig": "", "next_retry_at": 0.0},
                    actor=actor,
                    reason="resolver case recovered; next iteration queued"[:300],
                )
            except (ConflictError, InvalidTransitionError):
                saved = db.get_item(saved.id) or saved
            _record(
                db,
                saved.id,
                "resolver.recovered",
                {"iterations": len(iterations)},
                actor=actor,
            )
            report["requeued"].append(saved.id)
            return saved, case
    if state == "applied":
        job_id = str(case.get("merge_job_id") or "")
        job = db.get_item(job_id) if job_id else None
        merge = (job.spec.get("merge") if job and isinstance(job.spec, dict) else None) or {}
        merge_state = str(merge.get("state") or "")
        if merge_state == "merged":
            case["state"] = "merged_pending_deploy"
            case["merge_commit"] = str(merge.get("merge_commit") or "")
            case["merged_at"] = utc_now_iso()
            case["outcome"] = "merged"
            _record(db, item.id, "resolver.merged", {"merge_commit": case["merge_commit"]}, actor=actor)
            report["merged"].append(item.id)
            return _save(db, item, case, actor=actor), case
        if merge_state == "blocked":
            case["state"] = "merge_blocked"
            case["outcome"] = "merge_blocked"
            _record(
                db,
                item.id,
                "resolver.merge_blocked",
                {"reason": str(merge.get("blocked_reason") or "")[:1000]},
                actor=actor,
            )
            report["blocked"].append(item.id)
            return _save(db, item, case, actor=actor), case
        # The merge job is still queued: nothing changed, so do not re-save the
        # retired case row and bump its version on every supervisor tick.
        return item, case
    if state == "merged_pending_deploy":
        commit = str(case.get("merge_commit") or "")
        if not _contains(cfg, commit):
            return item, case
        for affected in case.get("affected") or []:
            affected_item = db.get_item(str(affected))
            if affected_item is None or affected_item.stage in {Stage.DONE, Stage.RETIRED}:
                continue
            cleared = _clear_tier3(db, affected_item.id, actor=actor)
            _requeue(db, affected_item, actor=actor, reason="resolver deploy landed; retry")
            _record(
                db,
                affected_item.id,
                "resolver.gate_cleared",
                {"case_item_id": item.id, "gates": cleared},
                actor=actor,
            )
        case["state"] = "verifying"
        case["deployed_at"] = utc_now_iso()
        report["deployed"].append(item.id)
        return _save(db, item, case, actor=actor), case
    if state == "verifying":
        clear, completed = _verification_pending(db, cfg, case)
        if clear and completed:
            case["state"] = "verified"
            case["outcome"] = "verified"
            _record(db, item.id, "resolver.verified", {"key": case.get("key", "")}, actor=actor)
            report["verified"].append(item.id)
            return _save(db, item, case, actor=actor), case
        if now - _epoch(case.get("deployed_at")) >= VERIFY_DEADLINE_S:
            case["state"] = "regressed"
            case["outcome"] = "wrong_diagnosis"
            _record(
                db,
                item.id,
                "resolver.regressed",
                {"key": case.get("key", ""), "family": case.get("family", "")},
                actor=actor,
            )
            report["regressed"].append(item.id)
            return _save(db, item, case, actor=actor), case
        return item, case
    if state in {"reviewed_agree", "awaiting_approval", "approved"}:
        gate = _case_gate(db, case)
        if gate is not None and gate.status is GateStatus.REJECTED:
            note = str(gate.decision_note or "").strip() or "owner rejected the proposed fix"
            case["state"] = "rejected"
            case["outcome"] = "rejected"
            _record(
                db,
                item.id,
                "resolver.rejected",
                {"gate_id": gate.id, "note": note[:1000]},
                actor=actor,
            )
            report["rejected"].append(item.id)
            linked = _linked_gates(db, item, case)
            saved = _retire_case(
                db,
                _save(db, item, case, actor=actor),
                reason=f"owner rejected the proposed fix: {note}",
                actor=actor,
            )
            reopened = _reopen_rejected(
                db, cfg, saved, case, linked=linked, note=note, actor=actor
            )
            report["requeued"].extend(reopened)
            return saved, case
        if gate is not None and gate.status is GateStatus.APPROVED:
            case["state"] = "approved"
            _save(db, item, case, actor=actor)
            saved = apply_case(db, cfg, db.get_item(item.id) or item, actor=actor)
            report["applied"].append(item.id)
            return saved, case_spec(saved)
        if gate is None and state == "approved":
            # A reviewed changeset applies inside the case budget; no owner ask.
            saved = apply_case(db, cfg, item, actor=actor)
            report["applied"].append(item.id)
            return saved, case_spec(saved)
        if state == "reviewed_agree":
            case["state"] = "awaiting_approval"
            return _save(db, item, case, actor=actor), case
        return item, case
    if state in {"new", "iterating"}:
        due = float(case.get("next_iteration_at") or 0.0)
        if item.status is ItemStatus.BLOCKED and now >= due:
            saved = _requeue(db, item, actor=actor, reason="resolver next iteration due")
            report["requeued"].append(item.id)
            return saved, case
        return item, case
    return item, case


def open_case_exists(db: FactoryDB) -> bool:
    """True while a case is still consuming resolver turns.

    A case waiting on the owner gate, a merge or a deploy does not hold the
    one-running-case cap.
    """
    for item in db.list_items(track=Track.SUPPORT):
        case = case_spec(item)
        if case and str(case.get("state") or "new") in {"new", "iterating"}:
            return True
    return False


def sweep(
    db: FactoryDB,
    cfg: FactoryConfig,
    snap: Mapping[str, Any] | None = None,
    *,
    actor: str = "resolver",
    autonomy: Any | None = None,
    blocked_reason: str = "",
) -> dict[str, Any]:
    """One supervisor tick: advance cases, then open at most one new case."""
    report: dict[str, Any] = {
        "enabled": True,
        "created": [],
        "advanced": [],
        "applied": [],
        "merged": [],
        "blocked": [],
        "deployed": [],
        "verified": [],
        "regressed": [],
        "rejected": [],
        "no_fix": [],
        "exhausted": [],
        "requeued": [],
        "cleared": [],
    }
    if autonomy is not None:
        try:
            if not bool(autonomy.resolver()):
                report["enabled"] = False
                return report
        except Exception:  # noqa: BLE001 - a broken switch must not crash the supervisor
            report["enabled"] = False
            return report
    now = time.time()
    for item in db.list_items(track=Track.SUPPORT):
        case = case_spec(item)
        if not case:
            continue
        if case_is_terminal(item, case):
            try:
                release_merge_jobs_for_case(
                    db,
                    item,
                    actor=actor,
                    reason=f"resolver case {case.get('state') or 'terminal'}",
                )
            except Exception as exc:  # noqa: BLE001 - one case must not stop the sweep
                _record(
                    db,
                    item.id,
                    "resolver.sweep_error",
                    {"error": str(exc)[:1000]},
                    actor=actor,
                )
        before = str(case.get("state") or "new")
        try:
            saved, case = _advance_case(
                db, cfg, item, case, now=now, actor=actor, report=report
            )
        except Exception as exc:  # noqa: BLE001 - one case must not stop the sweep
            _record(db, item.id, "resolver.sweep_error", {"error": str(exc)[:1000]}, actor=actor)
            continue
        if str(case.get("state") or before) != before or saved is not item:
            report["advanced"].append(item.id)
    if open_case_exists(db):
        return report
    resolver_cfg = getattr(cfg.app, "resolver", None)
    candidates = health.resolver_candidates(
        db,
        now=now,
        grace_s=float(getattr(resolver_cfg, "grace_s", TIER3_GRACE_S)),
        stuck_s=float(getattr(resolver_cfg, "stuck_s", STUCK_S)),
        repeat_n=int(getattr(resolver_cfg, "repeat_n", REPEAT_N)),
        blocked_reason=blocked_reason,
    )
    for candidate in candidates:
        created = ensure_case(
            db, candidate, repo_dir=cfg.app.paths.repo_dir, actor=actor, cfg=cfg
        )
        if created is not None:
            report["created"].append(created.id)
            break
    return report
