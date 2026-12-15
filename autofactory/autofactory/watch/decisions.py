"""The watch decision turn: one bounded model call over one finding row.

The deterministic allowlist in ``repairs.py`` stays the fallback. With an
``omp`` runner and a finding that names its work card, one ``watch`` turn may
pick the finding's one allowed repair or decline; every call is recorded on the
card's money record as a ``watch`` stage run. A foreign finding key, a foreign
repair, or a bound that fired repairs nothing and keeps the row open.

The candidate map mirrors ``repairs.apply_allowlist``: one repair per detector.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any

from autofactory.models import RunnerKind, Stage
from autofactory.scheduler import read_paused
from autofactory.watch import repairs

DECISION_ACTOR = "watch"
DECLINE = "decline"
DEFAULT_TIMEOUT_S = 900
DEFAULT_BUDGET_USD = 0.25
DEFAULT_PASS_BUDGET_USD = 1.00

CANDIDATE_REPAIRS: dict[str, str] = {
    "stalled_item": "requeue_item",
    "dead_run": "fail_dead_run",
    "log_run_fatal": "fail_fatal_run",
    "orphan_lease": "clear_orphan_lease",
    "cadence_broken": "fail_cadence",
    "loop_with_defect": "apply_terminal_verdict",
}
_REPAIR_FUNCS = {
    "requeue_item": repairs.requeue_item,
    "fail_dead_run": repairs.fail_dead_run,
    "fail_fatal_run": repairs.fail_fatal_run,
    "clear_orphan_lease": repairs.clear_orphan_lease,
    "fail_cadence": repairs.fail_cadence,
    "apply_terminal_verdict": repairs.apply_terminal_verdict,
}


def allowed_repairs(detector: str, state: str = "open") -> tuple[str, ...]:
    """The one repair a detector's finding may choose; empty when there is none."""
    repair = CANDIDATE_REPAIRS.get(str(detector))
    if repair is None:
        return ()
    # A dead run is repairable only once the evidence ladder says so, which the
    # detector carries as the finding's state.
    if repair == "fail_dead_run" and str(state) != "open":
        return ()
    return (repair,)


def apply_decision(
    db: Any,
    finding: Any,
    snapshot: dict[str, Any],
    action: str,
    *,
    transport: Any = None,
) -> repairs.RepairResult:
    """Run the finding's own repair when ``action`` is the one it allows."""
    if action not in allowed_repairs(finding.detector, finding.state):
        return repairs.RepairResult(
            str(action),
            False,
            "",
            refusal=(
                f"{action!r} is not allowed for {finding.detector}; "
                f"allowed {list(allowed_repairs(finding.detector, finding.state)) or 'none'}"
            ),
        )
    if action in {"fail_dead_run", "fail_fatal_run"}:
        # Only the run-failing repairs stop a boot, so only they take the transport.
        return _REPAIR_FUNCS[action](db, finding, snapshot, transport=transport)
    return _REPAIR_FUNCS[action](db, finding, snapshot)


def card_id(snapshot: dict[str, Any], finding: Any) -> str:
    """The finding's work card, when the snapshot holds the item it names."""
    evidence = finding.evidence if isinstance(finding.evidence, dict) else {}
    known = {str(item.get("id") or "") for item in snapshot.get("items", [])}
    for key in ("item_id", "source_item_id"):
        item = str(evidence.get(key) or "")
        if item and item in known:
            return item
    return ""


@dataclass(frozen=True)
class DecisionResult:
    """One decision turn's recorded outcome and its money attribution."""

    key: str
    detector: str
    subject: str
    action: str = ""
    repair: str = ""
    applied: bool = False
    detail: str = ""
    refusal: str = ""
    reason: str = ""
    confidence: str = ""
    evidence_keys: tuple[str, ...] = ()
    # decided | refused | timeout | budget_exceeded | failed | no_card | no_runner
    outcome: str = "decided"
    cost_usd: float = 0.0
    run_id: str = ""
    model: str = ""
    provider: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "detector": self.detector,
            "subject": self.subject,
            "action": self.action,
            "repair": self.repair,
            "applied": self.applied,
            "detail": self.detail,
            "refusal": self.refusal,
            "reason": self.reason,
            "confidence": self.confidence,
            "evidence_keys": list(self.evidence_keys),
            "outcome": self.outcome,
            "cost_usd": round(self.cost_usd, 6),
            "run_id": self.run_id,
            "model": self.model,
            "provider": self.provider,
        }


def decision_bounds(ctx: Any) -> dict[str, float]:
    """The configured per-decision and per-pass bounds (never a count)."""
    decisions = getattr(getattr(getattr(ctx, "cfg", None), "app", None), "watch", None)
    bounds = getattr(decisions, "decisions", None)

    def _num(name: str, default: float) -> float:
        try:
            value = float(getattr(bounds, name, default))
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    return {
        "timeout_s": int(_num("timeout_s", DEFAULT_TIMEOUT_S)),
        "budget_usd": _num("budget_usd", DEFAULT_BUDGET_USD),
        "pass_budget_usd": _num("pass_budget_usd", DEFAULT_PASS_BUDGET_USD),
    }


def _finish(
    db: Any,
    run_id: str,
    *,
    status: str,
    result: Any = None,
    output: dict[str, Any] | None = None,
    error_class: str = "",
    error_detail: str = "",
    log_path: str = "",
) -> None:
    """Close the run with the cost, model and provider the turn reported."""
    db.finish_stage_run(
        run_id,
        status=status,
        cost_usd=float(getattr(result, "cost_usd", 0.0) or 0.0),
        tokens_in=int(getattr(result, "tokens_in", 0) or 0),
        tokens_out=int(getattr(result, "tokens_out", 0) or 0),
        model=str(getattr(result, "model", "") or ""),
        provider=str(getattr(result, "provider", "") or ""),
        output=output or {},
        log_path=str(
            getattr(result, "transcript_path", "") or log_path or ""
        ),
        error_class=error_class,
        error_detail=error_detail[:500],
        actor=DECISION_ACTOR,
    )


def decide(
    ctx: Any,
    finding: Any,
    snapshot: dict[str, Any],
    *,
    report_run_id: str,
    snapshot_counts: dict[str, Any] | None = None,
    max_time_s: float | None = None,
) -> DecisionResult:
    """One bounded turn over one finding; a bound or a bad answer repairs nothing.

    ``max_time_s`` is the pass's remaining time, clamped to the configured
    per-decision bound so no call outlives the watch pass that started it.
    """
    base = DecisionResult(
        key=str(finding.key),
        detector=str(finding.detector),
        subject=str(finding.subject),
    )
    state_dir = Path(ctx.state_dir)
    if read_paused(state_dir):
        return replace(
            base,
            outcome="paused",
            refusal="the scheduler is paused; the next pass re-decides this finding",
        )
    deadline = float(getattr(ctx, "deadline_at", 0.0) or 0.0)
    if deadline and float(ctx.clock()) >= deadline:
        return replace(
            base,
            outcome="deadline",
            refusal="the watch pass passed its deadline; the next pass re-decides this finding",
        )
    omp = getattr(ctx, "omp", None)
    if omp is None:
        return replace(
            base, outcome="no_runner", refusal="no omp runner in this context"
        )
    card = card_id(snapshot, finding)
    if not card:
        return replace(
            base,
            outcome="no_card",
            refusal="the finding names no work card to carry the money record",
        )
    bounds = decision_bounds(ctx)
    time_limit_s = float(bounds["timeout_s"])
    if max_time_s is not None:
        time_limit_s = max(1.0, min(time_limit_s, float(max_time_s)))
    db = ctx.db
    transcript_dir = state_dir / "sessions" / "watch" / report_run_id
    run_id = db.new_run_id()
    log_path = str(omp.transcript_path("watch", run_id, transcript_dir))
    db.create_stage_run(
        item_id=card,
        stage=Stage.WATCH,
        attempt=1,
        runner_kind=RunnerKind.OMP,
        run_id=run_id,
        run_kind="watch",
        log_path=log_path,
        actor=DECISION_ACTOR,
    )
    evidence = finding.evidence if isinstance(finding.evidence, dict) else {}
    inputs = {
        "run_id": report_run_id,
        "snapshot_counts": dict(snapshot_counts or {}),
        "findings": [
            {
                "key": str(finding.key),
                "detector": str(finding.detector),
                "severity": str(finding.severity),
                "subject": str(finding.subject),
                "evidence": evidence,
                "state": str(finding.state),
            }
        ],
    }
    cwd = Path(getattr(ctx, "repo_dir", "") or ctx.state_dir)
    try:
        result = omp.run_stage(
            "watch",
            context_block=json.dumps(inputs, indent=2, sort_keys=True),
            cwd=cwd,
            transcript_dir=transcript_dir,
            run_id=run_id,
            max_cost_usd=bounds["budget_usd"],
            max_time_s=time_limit_s,
            prompt_vars={"state_dir": str(state_dir), "run_id": report_run_id},
        )
    except Exception as exc:  # noqa: BLE001 - a runner failure is a row, not a crash
        _finish(
            db,
            run_id,
            status="failed",
            output={"outcome": "failed"},
            error_class="runner_error",
            error_detail=f"{type(exc).__name__}: {exc}",
            log_path=log_path,
        )
        return replace(
            base,
            outcome="failed",
            refusal=f"{type(exc).__name__}: {exc}"[:300],
            run_id=run_id,
        )

    cost = float(getattr(result, "cost_usd", 0.0) or 0.0)
    model = str(getattr(result, "model", "") or "")
    provider = str(getattr(result, "provider", "") or "")

    if not result.ok:
        outcome = str(getattr(result, "error_class", "") or "failed")
        if int(getattr(result, "returncode", 0) or 0) == 124:
            outcome = "timeout"
        elif int(getattr(result, "returncode", 0) or 0) == 3:
            outcome = "budget_exceeded"
        detail = str(getattr(result, "error_detail", "") or outcome)[:300]
        _finish(
            db,
            run_id,
            status="failed",
            result=result,
            output={"outcome": outcome, "error": detail},
            error_class=outcome,
            error_detail=detail,
            log_path=log_path,
        )
        return replace(
            base,
            outcome=outcome,
            refusal=detail,
            cost_usd=cost,
            run_id=run_id,
            model=model,
            provider=provider,
        )

    payload = dict(getattr(result, "payload", None) or {})
    action = str(payload.get("action") or "")
    allowed = allowed_repairs(finding.detector, finding.state)
    refusal = ""
    if str(payload.get("finding_key") or "") != str(finding.key):
        refusal = (
            f"answer names finding_key {payload.get('finding_key')!r}, "
            f"not this row {finding.key!r}"
        )
    elif action != DECLINE and action not in allowed:
        refusal = (
            f"answer picks {action!r}, which is not allowed for "
            f"{finding.detector} (allowed {list(allowed) or 'none'})"
        )
    if refusal:
        _finish(
            db,
            run_id,
            status="failed",
            result=result,
            output={"outcome": "refused", "decision": payload},
            error_class="foreign_decision",
            error_detail=refusal,
            log_path=log_path,
        )
        return replace(
            base,
            outcome="refused",
            action=action,
            refusal=refusal,
            reason=str(payload.get("reason") or ""),
            confidence=str(payload.get("confidence") or ""),
            evidence_keys=tuple(str(k) for k in payload.get("evidence_keys") or ()),
            cost_usd=cost,
            run_id=run_id,
            model=model,
            provider=provider,
        )

    applied = repairs.RepairResult("", False, "")
    if action != DECLINE:
        applied = apply_decision(
            db, finding, snapshot, action, transport=getattr(ctx, "transport", None)
        )
    _finish(
        db,
        run_id,
        status="succeeded",
        result=result,
        output={
            "outcome": "decided",
            "decision": payload,
            "repair": applied.to_dict(),
        },
        log_path=log_path,
    )
    return DecisionResult(
        key=str(finding.key),
        detector=str(finding.detector),
        subject=str(finding.subject),
        action=action,
        repair=applied.repair,
        applied=bool(applied.applied),
        detail=applied.detail,
        refusal=applied.refusal,
        reason=str(payload.get("reason") or ""),
        confidence=str(payload.get("confidence") or ""),
        evidence_keys=tuple(str(k) for k in payload.get("evidence_keys") or ()),
        outcome="decided",
        cost_usd=cost,
        run_id=run_id,
        model=model,
        provider=provider,
    )
