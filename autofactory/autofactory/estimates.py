"""Planned, recorded and remaining effort for cards and the dependency graph."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .config import OMP_STAGE_DEFAULTS
from .models import TRACK_STAGES, Stage, Track

# OMP stage names do not always match the production stage names. Both discovery
# intake stages run the one review turn, whose budget step keeps the name
# ``discovery``; SCOUT is a scheduled sweep, never a card stage, so it maps to
# nothing and contributes no step budget.
_STAGE_OMP_NAMES: dict[str, str] = {
    Stage.INTAKE_NEW.value: "discovery",
    Stage.INTAKE_REPIN.value: "discovery",
    Stage.FIT_ASSESSMENT.value: "fit",
    Stage.PRE_PRODUCTION.value: "preprod",
    Stage.PERFORMANCE_ASSESSMENT.value: "performance",
    Stage.INCLUSION_ASSESSMENT.value: "inclusion",
    Stage.BACKLOG.value: "backlog",
    Stage.RESEARCHING.value: "researching",
    Stage.AUTHORING.value: "authoring",
    Stage.VERIFYING.value: "verifying",
}
def _step_budget(store: Any, stage: str) -> tuple[float, float]:
    """One step's per-turn money and wall clock: the budget store, else the shipped pair."""
    if store is not None:
        resolved = store.resolve_step(stage)
        return (
            float(resolved["max_cost_usd"]["value"]),
            float(resolved["max_time_s"]["value"]),
        )
    cost, seconds = OMP_STAGE_DEFAULTS[stage]
    return float(cost), float(seconds)


def _stage_usd(store: Any, stage: str) -> float:
    name = _STAGE_OMP_NAMES.get(stage)
    return _step_budget(store, name)[0] if name in OMP_STAGE_DEFAULTS else 0.0


def _stage_seconds(store: Any, stage: str) -> float:
    name = _STAGE_OMP_NAMES.get(stage)
    return _step_budget(store, name)[1] if name in OMP_STAGE_DEFAULTS else 0.0


def _parse_ts(text: str) -> datetime | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def run_seconds(run: Any, *, now: datetime | None = None) -> float:
    """Wall seconds for one stage run, excluding interrupted runs.

    Never capped by a per-stage figure: the item's own allowance bounds time.
    """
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
    return max(0.0, (end - start).total_seconds())


def _explicit_budget(item: Any) -> dict[str, Any]:
    spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
    budget = spec.get("budget")
    return budget if isinstance(budget, dict) else {}


def _derived_budget(item: Any, store: Any = None) -> dict[str, float]:
    """The track's declared step budgets summed for the item (the pre-item-budget base)."""
    stages = TRACK_STAGES[Track(getattr(item, "track", Track.PRODUCTION))]
    return {
        "allowed_usd": round(sum(_stage_usd(store, stage.value) for stage in stages), 6),
        "allowed_h": round(
            sum(_stage_seconds(store, stage.value) for stage in stages) / 3600.0, 3
        ),
    }


def item_budget(item: Any, store: Any = None) -> dict[str, float]:
    """The card's own allowance: an explicit spec pair wins, else the derived step base."""
    explicit = _explicit_budget(item)
    derived = _derived_budget(item, store)
    out: dict[str, float] = {}
    for key, label in (("allowed_usd", "allowed_usd"), ("allowed_h", "allowed_h")):
        raw = explicit.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            out[key] = derived[key]
            continue
        value = float(raw)
        if key == "allowed_h" and value <= 0.0 or key == "allowed_usd" and value < 0.0:
            out[key] = derived[key]
            continue
        out[key] = round(value, 6)
    return out


def budget_usd(item: Any, store: Any = None) -> float:
    """The card's money ceiling: its explicit ``spec.budget.allowed_usd`` or the derived base."""
    return item_budget(item, store)["allowed_usd"]


def remaining_budget_usd(item: Any, recorded_usd: float = 0.0, store: Any = None) -> float:
    """The track's stage-budget envelope (plus grants) minus what the item recorded."""
    total = budget_usd(item, store) + item_budget_grants(item)["usd_extension"]
    return round(max(0.0, total - float(recorded_usd)), 6)


def item_budget_grants(item: Any) -> dict[str, Any]:
    """The item's recorded budget answers and granted extensions (``spec.budget``)."""
    spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
    budget = spec.get("budget") if isinstance(spec.get("budget"), dict) else {}
    return {
        "usd_extension": max(0.0, float(budget.get("usd_extension") or 0.0)),
        "h_extension": max(0.0, float(budget.get("h_extension") or 0.0)),
        "history": list(budget.get("history") or []),
        "answered": budget.get("answered") if isinstance(budget.get("answered"), dict) else {},
    }


def time_envelope_s(item: Any, store: Any = None) -> float:
    """The card's time ceiling in seconds: its explicit ``allowed_h`` or the derived base."""
    return item_budget(item, store)["allowed_h"] * 3600.0


def item_ceiling(item: Any, store: Any = None) -> dict[str, float]:
    """The most one card may ever hold: its own allowance plus one pass of its track's steps.

    Both halves are the levels/budget document the operator tunes (the card's own
    level row and the track's step rows), so a ceiling is a budget edit, never a
    code change.  An overage inside it is extended automatically; past it the card
    ends with a recorded verdict.
    """
    base = item_budget(item, store)
    steps = _derived_budget(item, store)
    return {
        "ceiling_usd": round(base["allowed_usd"] + steps["allowed_usd"], 6),
        "ceiling_h": round(base["allowed_h"] + steps["allowed_h"], 3),
    }


def next_stage_budget(item: Any, store: Any = None) -> tuple[float, float, Stage]:
    """The first declared step budget at or after the item's stage: (usd, seconds, stage)."""
    stages = TRACK_STAGES[Track(getattr(item, "track", Track.PRODUCTION))]
    stage = getattr(item, "stage", None)
    start = stages.index(stage) if stage in stages else 0
    for candidate in stages[start:]:
        usd = _stage_usd(store, candidate.value)
        seconds = _stage_seconds(store, candidate.value)
        if usd > 0 or seconds > 0:
            return round(usd, 6), float(seconds), candidate
    return 0.0, 0.0, stage if isinstance(stage, Stage) else Stage.DONE


def budget_overage(
    db: Any, item: Any, *, now: Any = None, store: Any = None
) -> dict[str, Any] | None:
    """The item's genuine overage against its own allowance, or ``None``.

    The allowance is the card's explicit ``spec.budget.allowed_h/allowed_usd``
    (the derived track base only when no explicit pair exists) plus any granted
    extension. Measured money is every recorded stage-run cost; measured time is
    real elapsed run time (interrupted runs excluded, never capped per stage).
    No new overage is reported when the measured spend/time has not grown since
    the last budget answer — one gate per item per overage window; a later turn
    that spends more opens the next one.
    """
    totals = item_totals(db, item)
    grants = item_budget_grants(item)
    base_usd = budget_usd(item, store)
    allowed_usd = round(base_usd + grants["usd_extension"], 6)
    allowed_h = round(time_envelope_s(item, store) / 3600.0 + grants["h_extension"], 3)
    measured_usd = float(totals["recorded_usd"])
    measured_h = float(totals["recorded_h"])
    over_usd = round(measured_usd - allowed_usd, 6)
    over_h = round(measured_h - allowed_h, 3)
    if over_usd <= 0 and over_h <= 0:
        return None
    answered = grants["answered"]
    if answered:
        answered_usd = float(answered.get("measured_usd") or 0.0)
        answered_h = float(answered.get("measured_h") or 0.0)
        if measured_usd <= answered_usd and measured_h <= answered_h:
            return None
    extension_usd, extension_s, waiting_stage = next_stage_budget(item, store)
    if extension_usd <= 0 and extension_s <= 0:
        return None
    return {
        "measured_usd": measured_usd,
        "allowed_usd": allowed_usd,
        "over_usd": max(0.0, over_usd),
        "measured_h": measured_h,
        "allowed_h": allowed_h,
        "over_h": max(0.0, over_h),
        "extension_usd": extension_usd,
        "extension_h": round(extension_s / 3600.0, 3),
        "extension_s": extension_s,
        "waiting_stage": waiting_stage.value,
        "estimate_h": float(totals["estimate_h"]),
    }


def default_budget_backfill(item: Any, allowed_h: float, allowed_usd: float) -> dict[str, Any] | None:
    """The one-off write that puts a card on the default allowance, or ``None``.

    Idempotent: a card already carrying this pair and the extensions this pass
    settled is left alone. When the newest history entry is a directive-level
    write (it recorded ``prior_h_extension``/``prior_usd_extension`` but no new
    values), the extensions it replaced are restored — that directive only
    aimed at the ceiling, and a following gate approval is newer history and
    therefore kept.
    """
    budget = _explicit_budget(item)
    history = list(budget.get("history") or [])
    last = history[-1] if history and isinstance(history[-1], dict) else {}
    current_h = float(budget.get("h_extension") or 0.0)
    current_usd = float(budget.get("usd_extension") or 0.0)
    tried = (float(allowed_h), float(allowed_usd))
    if (last.get("new_allowed_h"), last.get("new_allowed_usd")) == tried and (
        current_h,
        current_usd,
    ) == (float(last.get("new_h_extension") or 0.0), float(last.get("new_usd_extension") or 0.0)):
        return None
    restored = (current_h, current_usd)
    if "prior_h_extension" in last and "new_h_extension" not in last:
        restored = (
            float(last.get("prior_h_extension") or 0.0),
            float(last.get("prior_usd_extension") or 0.0),
        )
    if (float(budget.get("allowed_h") or 0.0), float(budget.get("allowed_usd") or 0.0)) == tried and restored == (
        current_h,
        current_usd,
    ):
        return None
    return {
        "allowed_h": tried[0],
        "allowed_usd": tried[1],
        "h_extension": restored[0],
        "usd_extension": restored[1],
    }


def item_budget_overrun(db: Any, item: Any, *, store: Any = None) -> dict[str, float] | None:
    """The declared allowance overrun (strictly past both granted and own limits)."""
    budget = item_budget(item, store)
    grants = item_budget_grants(item)
    allowed_usd = round(float(budget["allowed_usd"]) + float(grants["usd_extension"]), 6)
    allowed_h = round(float(budget["allowed_h"]) + float(grants["h_extension"]), 3)
    totals = item_totals(db, item)
    measured_usd = float(totals["recorded_usd"])
    measured_h = float(totals["recorded_h"])
    if measured_usd <= allowed_usd + 1e-9 and measured_h <= allowed_h + 1e-9:
        return None
    return {
        "measured_usd": round(measured_usd, 6),
        "allowed_usd": allowed_usd,
        "measured_h": round(measured_h, 3),
        "allowed_h": allowed_h,
    }


def run_effective_seconds(db: Any, run: Any, *, now: datetime | None = None) -> float:
    """Run seconds for budget math: open runs count active time only.

    An open run with no active-clock row has no proven active interval yet; it
    counts zero, never wall time, until a scheduler tick observes it.
    """
    if str(getattr(run, "status", "")) == "interrupted":
        return 0.0
    finished = _parse_ts(str(getattr(run, "finished_at", "") or ""))
    if finished is not None:
        return run_seconds(run, now=now)
    from .active_time import open_run_seconds

    moment = now or datetime.now(timezone.utc)
    active = open_run_seconds(db, run, now=moment.timestamp())
    return 0.0 if active is None else max(0.0, float(active))


def item_totals(db: Any, item: Any) -> dict[str, Any]:
    """Planned hours, recorded agent hours/cost and remaining budget for one item."""
    runs = db.list_stage_runs(item_id=item.id)
    recorded_s = sum(run_effective_seconds(db, run) for run in runs)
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
