"""Planned, recorded and remaining effort for cards and the dependency graph."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .config import OMP_STAGE_DEFAULTS
from .models import TRACK_STAGES, Stage, Track

# OMP stage names do not always match the production stage names.
_STAGE_OMP_NAMES: dict[str, str] = {
    Stage.DISCOVERY.value: "discovery",
    Stage.FIT_ASSESSMENT.value: "fit",
    Stage.PRE_PRODUCTION.value: "preprod",
    Stage.PERFORMANCE_ASSESSMENT.value: "performance",
    Stage.INCLUSION_ASSESSMENT.value: "inclusion",
    Stage.BACKLOG.value: "backlog",
    Stage.RESEARCHING.value: "researching",
    Stage.AUTHORING.value: "authoring",
    Stage.VERIFYING.value: "verifying",
}
_STAGE_TIME_BUDGET_S: dict[str, float] = {
    value: float(OMP_STAGE_DEFAULTS[name][1])
    for value, name in _STAGE_OMP_NAMES.items()
    if name in OMP_STAGE_DEFAULTS
}
_STAGE_USD_BUDGET: dict[str, float] = {
    value: float(OMP_STAGE_DEFAULTS[name][0])
    for value, name in _STAGE_OMP_NAMES.items()
    if name in OMP_STAGE_DEFAULTS
}


def _parse_ts(text: str) -> datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def run_seconds(run: Any, *, now: datetime | None = None) -> float:
    """Wall seconds for one stage run, excluding interrupted runs and capped by the stage budget."""
    if str(getattr(run, "status", "")) == "interrupted":
        return 0.0
    start = _parse_ts(str(getattr(run, "started_at", "") or ""))
    if start is None:
        return 0.0
    finished = _parse_ts(str(getattr(run, "finished_at", "") or ""))
    end = finished or now or datetime.now(timezone.utc)
    if end.tzinfo is None or start.tzinfo is None:
        end = end.replace(tzinfo=None)
        start = start.replace(tzinfo=None)
    seconds = max(0.0, (end - start).total_seconds())
    stage = getattr(run, "stage", "")
    stage_key = str(getattr(stage, "value", stage) or "")
    budget = _STAGE_TIME_BUDGET_S.get(stage_key)
    return min(seconds, budget) if budget else seconds


def budget_usd(item: Any) -> float:
    """The track's whole stage-budget envelope for one item, in dollars."""
    return round(
        sum(
            _STAGE_USD_BUDGET.get(stage.value, 0.0)
            for stage in TRACK_STAGES[Track(getattr(item, "track", Track.PRODUCTION))]
        ),
        6,
    )


def remaining_budget_usd(item: Any, recorded_usd: float = 0.0) -> float:
    """The track's stage-budget envelope minus what the item already recorded."""
    return round(max(0.0, budget_usd(item) - float(recorded_usd)), 6)


def item_totals(db: Any, item: Any) -> dict[str, Any]:
    """Planned hours, recorded agent hours/cost and remaining budget for one item."""
    runs = db.list_stage_runs(item_id=item.id)
    recorded_s = sum(run_seconds(run) for run in runs)
    recorded_usd = sum(float(getattr(run, "cost_usd", 0.0) or 0.0) for run in runs)
    return {
        "estimate_h": round(float(getattr(item, "estimate_h", 0.0) or 0.0), 3),
        "recorded_h": round(recorded_s / 3600.0, 3),
        "recorded_usd": round(recorded_usd, 6),
        "budget_usd": budget_usd(item),
        "remaining_budget_usd": remaining_budget_usd(item, recorded_usd),
        "runs": len(runs),
    }


def sum_totals(totals: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate item totals into one count/hours/cost sum."""
    rows = list(totals)
    return {
        "count": len(rows),
        "estimate_h": round(sum(float(row.get("estimate_h") or 0.0) for row in rows), 3),
        "recorded_h": round(sum(float(row.get("recorded_h") or 0.0) for row in rows), 3),
        "recorded_usd": round(sum(float(row.get("recorded_usd") or 0.0) for row in rows), 6),
    }


def estimate_line(totals: Mapping[str, Any]) -> str:
    """One human line: planned hours, recorded agent hours and money."""
    parts = [
        f"Est {float(totals.get('estimate_h') or 0.0):.1f} h",
        f"recorded {float(totals.get('recorded_h') or 0.0):.2f} h",
        f"${float(totals.get('recorded_usd') or 0.0):.2f} spent",
    ]
    remaining = totals.get("remaining_budget_usd")
    if remaining is not None:
        parts.append(f"${float(remaining):.2f} left")
    return " · ".join(parts)
