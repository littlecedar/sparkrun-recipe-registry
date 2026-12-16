"""Operator spend budget: a live JSON document, windowed spend and its graph.

The factory already records the authoritative agent spend on ``stage_runs``
(omp's own usage block) and carries declared spend on approved owner gates.
``spend-budget.json`` in the state dir adds exactly one operator policy: how much
measured spend a daily/weekly/monthly window may carry, and what happens when it
nears or crosses that amount. A missing file, or a document whose ``total_usd``
is null, leaves every existing path unchanged.

The file is mtime/size guarded and re-read on every scheduler tick and page
load. A malformed file, or one whose version this build does not know, keeps the
last good policy and is surfaced as ``file_error``; writes are refused until it
is fixed or removed. Every accepted write bumps ``revision`` and appends a
``spend.budget_updated`` event carrying the before/after documents (the API owns
that audit, matching the autonomy precedent).

Money is aggregated through ``Decimal`` so seeded decimal costs add exactly;
node-hours are time x node count and are converted only when the operator sets a
``node_hour_usd`` price.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import threading
from typing import Any, Mapping

from .autonomy import DECISION_CLASSES, decision_class
from .gates import classify_gate
from .models import (
    DEFAULT_ITEM_BUDGET_H,
    DEFAULT_ITEM_BUDGET_USD,
    GateStatus,
    Track,
    normalize_item_budget,
    utc_now_iso,
)

SPEND_BUDGET_FILE_NAME = "spend-budget.json"
BUDGET_VERSION = 1
BUDGET_WINDOWS: tuple[str, ...] = ("daily", "weekly", "monthly")
DEFAULT_WINDOW = "weekly"
DEFAULT_THRESHOLDS: dict[str, float] = {"warn_pct": 80.0, "pause_pct": 100.0, "stop_pct": 120.0}
# The classes a budget may suppress: every class whose approval commits spend.
# A fit check, a ship/retire and a license acceptance commit no measured spend.
BUDGET_SENSITIVE_CLASSES: tuple[str, ...] = (
    "spend",
    "model_download",
    "container_build",
    "external_access",
    "credentials",
)
DEFAULT_PAUSE_CLASSES: tuple[str, ...] = BUDGET_SENSITIVE_CLASSES
_TIERS: tuple[tuple[str, str], ...] = (
    ("stop", "stop_pct"),
    ("pause", "pause_pct"),
    ("warn", "warn_pct"),
)

# Derived spend history. ``stage_runs`` (plus approved owner gates for the
# reserved sum) is the raw truth; ``spend_rollups`` holds one absolute,
# recomputed row per closed day/week/month bucket so a multi-month read is one
# indexed query. ``hour`` has no rollup: 24 points stay a bounded raw read.
ROLLUP_BUCKETS: tuple[str, ...] = ("day", "week", "month")
HISTORY_RANGES: dict[str, dict[str, Any]] = {
    "hour": {"source": "hour", "points": 24, "label": "24 hours"},
    "day": {"source": "day", "points": 30, "label": "30 days"},
    "week": {"source": "week", "points": 12, "label": "12 weeks"},
    "month": {"source": "month", "points": 12, "label": "12 months"},
    "quarter": {"source": "month", "points": 8, "label": "8 quarters"},
    "year": {"source": "month", "points": 5, "label": "5 years"},
}
# A rollup pass recomputes at most this many buckets back from the open one.
ROLLUP_CATCHUP: dict[str, int] = {"day": 400, "week": 60, "month": 60}
_TOP_KEYS = frozenset(
    {
        "version",
        "revision",
        "updated_at",
        "updated_by",
        "window",
        "total_usd",
        "thresholds",
        "pause_classes",
        "limits",
        "node_hour_usd",
        "item_default_budget",
        # The budget store's document carries these beside the brake keys; the
        # measurement paths read the brake and ignore the rest.
        "caps",
        "levels",
        "waits",
    }
)


class SpendBudgetError(ValueError):
    """Raised when a spend budget document does not validate."""


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _non_negative(value: Any, label: str) -> float:
    if not _is_number(value) or value < 0:
        raise SpendBudgetError(f"{label} must be a number >= 0")
    return float(value)


def _optional_non_negative(value: Any, label: str) -> float | None:
    if value is None:
        return None
    return _non_negative(value, label)


def default_document() -> dict[str, Any]:
    """The document written on an operator's first save, and shown when unset."""
    return {
        "version": BUDGET_VERSION,
        "revision": 0,
        "updated_at": "",
        "updated_by": "",
        "window": DEFAULT_WINDOW,
        "total_usd": None,
        "thresholds": dict(DEFAULT_THRESHOLDS),
        "pause_classes": list(DEFAULT_PAUSE_CLASSES),
        "limits": {},
        "node_hour_usd": 0.0,
        "item_default_budget": None,
    }


def _parse_scope(scope: Any) -> str:
    name = str(scope or "").strip()
    prefix, _, suffix = name.partition(":")
    suffix = suffix.strip()
    if prefix not in {"track", "class", "model", "provider"} or not suffix:
        raise SpendBudgetError(
            f"unknown spend limit scope {name!r}; use track:<t>, class:<c>, model:<id> or provider:<p>"
        )
    if prefix == "track" and suffix not in {track.value for track in Track}:
        raise SpendBudgetError(f"unknown track in spend limit {name!r}")
    if prefix == "class" and suffix not in DECISION_CLASSES:
        raise SpendBudgetError(f"unknown decision class in spend limit {name!r}")
    if len(suffix) > 200:
        raise SpendBudgetError(f"spend limit scope {name!r} is longer than 200 characters")
    return f"{prefix}:{suffix}"


def parse_budget(payload: Any) -> dict[str, Any]:
    """Validate a full document (as stored) and return its normalized form."""
    if not isinstance(payload, Mapping):
        raise SpendBudgetError("spend budget document must be a JSON object")
    unknown = sorted(str(key) for key in set(payload) - _TOP_KEYS)
    if unknown:
        raise SpendBudgetError(f"unknown spend budget key(s): {', '.join(unknown)}")
    version = payload.get("version", BUDGET_VERSION)
    if not isinstance(version, int) or isinstance(version, bool) or version != BUDGET_VERSION:
        raise SpendBudgetError(
            f"unsupported spend budget version {version!r}; this build reads version {BUDGET_VERSION}"
        )
    revision = payload.get("revision", 0)
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        raise SpendBudgetError("revision must be a non-negative integer")
    for key in ("updated_at", "updated_by"):
        if not isinstance(payload.get(key, ""), str):
            raise SpendBudgetError(f"{key} must be a string")
    window = str(payload.get("window", DEFAULT_WINDOW) or "").strip().lower()
    if window not in BUDGET_WINDOWS:
        raise SpendBudgetError(
            f"window must be one of {', '.join(BUDGET_WINDOWS)}; got {window or 'empty'!r}"
        )
    total_usd = _optional_non_negative(payload.get("total_usd"), "total_usd")
    raw_thresholds = payload.get("thresholds", {})
    if not isinstance(raw_thresholds, Mapping):
        raise SpendBudgetError("thresholds must be an object")
    unknown_thresholds = sorted(set(raw_thresholds) - set(DEFAULT_THRESHOLDS))
    if unknown_thresholds:
        raise SpendBudgetError(
            f"unknown threshold(s): {', '.join(map(str, unknown_thresholds))}"
        )
    thresholds = dict(DEFAULT_THRESHOLDS)
    for key in DEFAULT_THRESHOLDS:
        if key in raw_thresholds:
            thresholds[key] = _optional_non_negative(raw_thresholds[key], f"thresholds.{key}")
    raw_classes = payload.get("pause_classes", list(DEFAULT_PAUSE_CLASSES))
    if not isinstance(raw_classes, (list, tuple)):
        raise SpendBudgetError("pause_classes must be a list")
    pause_classes: list[str] = []
    for raw in raw_classes:
        name = str(raw or "").strip().lower()
        if name not in BUDGET_SENSITIVE_CLASSES:
            raise SpendBudgetError(
                f"unknown pause class {raw!r}; spend-bearing classes are "
                f"{', '.join(BUDGET_SENSITIVE_CLASSES)}"
            )
        if name not in pause_classes:
            pause_classes.append(name)
    raw_limits = payload.get("limits", {})
    if not isinstance(raw_limits, Mapping):
        raise SpendBudgetError("limits must be an object of scope -> USD")
    limits: dict[str, float] = {}
    for scope, value in raw_limits.items():
        limits[_parse_scope(scope)] = _non_negative(value, f"limits.{scope}")
    node_hour_usd = _non_negative(payload.get("node_hour_usd", 0.0), "node_hour_usd")
    raw_item_default = payload.get("item_default_budget")
    item_default: dict[str, float] | None = None
    if raw_item_default is not None:
        if not isinstance(raw_item_default, Mapping):
            raise SpendBudgetError(
                "item_default_budget must be an object with allowed_h and allowed_usd"
            )
        unknown_item_keys = sorted(set(raw_item_default) - {"allowed_h", "allowed_usd"})
        if unknown_item_keys:
            raise SpendBudgetError(
                f"unknown item_default_budget key(s): {', '.join(map(str, unknown_item_keys))}"
            )
        for key in ("allowed_h", "allowed_usd"):
            if key not in raw_item_default:
                raise SpendBudgetError(
                    f"item_default_budget.{key} is required when item_default_budget is set"
                )
        try:
            item_default = normalize_item_budget(
                raw_item_default.get("allowed_h"), raw_item_default.get("allowed_usd")
            )
        except ValueError as exc:
            raise SpendBudgetError(f"item_default_budget.{exc}") from exc
    return {
        "version": BUDGET_VERSION,
        "revision": revision,
        "updated_at": str(payload.get("updated_at", "")),
        "updated_by": str(payload.get("updated_by", "")),
        "window": window,
        "total_usd": total_usd,
        "thresholds": thresholds,
        "pause_classes": pause_classes,
        "limits": limits,
        "node_hour_usd": node_hour_usd,
        "item_default_budget": item_default,
    }


def _as_utc(now: datetime | float | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, (int, float)):
        return datetime.fromtimestamp(float(now), tz=timezone.utc)
    if isinstance(now, str):
        parsed = datetime.fromisoformat(now.strip().replace("Z", "+00:00"))
        return (
            parsed.replace(tzinfo=timezone.utc)
            if parsed.tzinfo is None
            else parsed.astimezone(timezone.utc)
        )
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _epoch(text: str) -> float | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def window_bounds(window: str, now: datetime | float | None = None) -> tuple[str, str]:
    """The half-open ``[start, end)`` ISO bounds of one UTC calendar window."""
    current = _as_utc(now)
    day = current.replace(hour=0, minute=0, second=0, microsecond=0)
    if window == "daily":
        start, end = day, day + timedelta(days=1)
    elif window == "weekly":
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=7)
    elif window == "monthly":
        start = day.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1)
    else:
        raise SpendBudgetError(f"unknown window {window!r}")
    return _iso(start), _iso(end)


def _money(value: Decimal | float | int) -> float:
    return round(float(value), 6)


def _sum_usd(values: Any) -> float:
    total = Decimal(0)
    for value in values:
        total += Decimal(str(float(value)))
    return _money(total)


def node_hours(db: Any, since: str, until: str) -> float:
    """Node-hours an item-attributed lease held inside ``[since, until)``."""
    start = _epoch(since)
    end = _epoch(until)
    if start is None or end is None or end <= start:
        return 0.0
    total = Decimal(0)
    for lease in db.list_leases(include_released=True):
        if not lease.item_id or not lease.node_ids:
            continue
        acquired = _epoch(lease.acquired_at)
        if acquired is None:
            continue
        released = _epoch(lease.released_at) if lease.released_at else end
        if released is None:
            continue
        low = max(acquired, start)
        high = min(released, end)
        if high <= low:
            continue
        total += Decimal(str(high - low)) / Decimal(3600) * len(lease.node_ids)
    return round(float(total), 6)


def _declared_gate_cost(gate: Any) -> float:
    details = gate.details if isinstance(gate.details, dict) else {}
    value = details.get("cost_usd")
    return float(value) if _is_number(value) and value >= 0 else 0.0


def remaining_usd(state: Mapping[str, Any]) -> float | None:
    """Money left in the window, or ``None`` when no budget total is configured.

    ``None`` is "unknown", never "unlimited": callers that gate work on it must
    refuse rather than proceed.
    """
    total = state.get("total_usd")
    if not _is_number(total):
        return None
    return round(max(0.0, float(total) - float(state.get("spent_usd") or 0.0)), 6)


def budget_state(
    db: Any,
    document: Mapping[str, Any],
    now: datetime | float | None = None,
    *,
    window: str | None = None,
) -> dict[str, Any]:
    """The live spend surface for one window: measured, committed and per-scope limits.

    Measured spend is ``stage_runs.cost_usd`` started inside the window plus
    priced node-hours; approved owner gates' declared cost is reported beside it
    as ``class_committed`` and is never added to it.

    ``window`` reads another window through the same function; the daily report
    passes ``"daily"`` so its day total is this one computation, not a second.
    """
    doc = parse_budget(document)
    current = _as_utc(now)
    window_name = window or doc["window"]
    start_iso, end_iso = window_bounds(window_name, current)
    start = _epoch(start_iso) or 0.0
    end = _epoch(end_iso) or 0.0
    elapsed = min(max(current.timestamp(), start), end)
    span = max(end - start, 1.0)
    fraction = (elapsed - start) / span

    runs = db.list_stage_runs(since=start_iso, until=end_iso)
    tracks = {item.id: item.track.value for item in db.list_items(include_dismissed=True)}
    by_track: dict[str, float] = {}
    by_model: dict[str, float] = {}
    by_provider: dict[str, float] = {}
    for run in runs:
        cost = float(run.cost_usd or 0.0)
        track = tracks.get(run.item_id)
        if track:
            by_track[track] = _money(Decimal(str(by_track.get(track, 0.0))) + Decimal(str(cost)))
        model = str(run.model or "")
        if model:
            by_model[model] = _money(Decimal(str(by_model.get(model, 0.0))) + Decimal(str(cost)))
        provider = str(run.provider or "")
        if provider:
            by_provider[provider] = _money(
                Decimal(str(by_provider.get(provider, 0.0))) + Decimal(str(cost))
            )

    hours = node_hours(db, start_iso, _iso(datetime.fromtimestamp(elapsed, tz=timezone.utc)))
    fleet_usd = _money(Decimal(str(hours)) * Decimal(str(doc["node_hour_usd"])))
    agent_usd = _sum_usd(run.cost_usd for run in runs)
    spent = _money(Decimal(str(agent_usd)) + Decimal(str(fleet_usd)))

    class_committed: dict[str, float] = {}
    for gate in db.list_gates(status=GateStatus.APPROVED):
        if classify_gate(gate) != "owner":
            continue
        resolved = _epoch(gate.resolved_at)
        if resolved is None or resolved < start or resolved >= end:
            continue
        name = decision_class(gate)
        class_committed[name] = _money(
            Decimal(str(class_committed.get(name, 0.0))) + Decimal(str(_declared_gate_cost(gate)))
        )

    def observed(scope: str) -> float:
        prefix, _, suffix = scope.partition(":")
        if prefix == "track":
            return by_track.get(suffix, 0.0)
        if prefix == "class":
            return class_committed.get(suffix, 0.0)
        if prefix == "model":
            return by_model.get(suffix, 0.0)
        return by_provider.get(suffix, 0.0)

    scopes = {
        scope: {
            "limit_usd": float(limit),
            "spent_usd": observed(scope),
            "over": observed(scope) > float(limit),
        }
        for scope, limit in doc["limits"].items()
    }

    total = doc["total_usd"]
    pct: float | None = None
    status = "unconfigured"
    projected: float | None = None
    if total is not None:
        status = "within"
        if total > 0:
            pct = round(spent / total * 100.0, 2)
            for tier, key in _TIERS:
                threshold = doc["thresholds"].get(key)
                if threshold is not None and pct >= threshold:
                    status = tier
                    break
        elif spent > 0:
            # A zero budget leaves no room: any measured spend is a hard stop.
            status = "stop"
        if fraction >= 0.1 and spent > 0:
            projected = _money(Decimal(str(spent)) / Decimal(str(fraction)))

    series: list[tuple[float, float]] = [(start, 0.0)]
    cumulative = Decimal(0)
    for run in runs:
        cumulative += Decimal(str(float(run.cost_usd or 0.0)))
        at = _epoch(run.finished_at) or _epoch(run.started_at) or start
        series.append((min(max(at, series[-1][0]), elapsed), float(cumulative)))

    return {
        "configured": total is not None,
        "window": window_name,
        "window_start": start_iso,
        "window_end": end_iso,
        "spent_usd": spent,
        "agent_spend_usd": agent_usd,
        "fleet_usd": fleet_usd,
        "node_hours": hours,
        "total_usd": total,
        "remaining_usd": remaining_usd({"total_usd": total, "spent_usd": spent}),
        "pct": pct,
        "projected_usd": projected,
        "status": status,
        "thresholds": dict(doc["thresholds"]),
        "pause_classes": list(doc["pause_classes"]),
        "pause_approvals": status in {"pause", "stop"},
        "class_committed": class_committed,
        "scopes": scopes,
        "attribution": {"tracks": by_track, "models": by_model, "providers": by_provider},
        "series": series,
    }


def svg_plot(
    series: list[tuple[float, float]],
    *,
    window_start: float,
    window_end: float,
    budget_usd: float | None,
    projected_usd: float | None,
    width: float = 480.0,
    height: float = 80.0,
) -> dict[str, Any]:
    """Inline-SVG geometry for the spend band and the budget page.

    Returns viewBox-sized path strings, the budget line, its y, and label
    positions; the template only paints them. Line style (solid/dashed/dotted)
    and the always-present status words keep colour from being the only signal.
    """
    span = max(window_end - window_start, 1.0)
    peak = max(
        [value for _, value in series] + [budget_usd or 0.0, projected_usd or 0.0, 0.0]
    )
    max_usd = peak if peak > 0 else 1.0

    def point_x(at: float) -> float:
        return round((min(max(at, window_start), window_end) - window_start) / span * width, 2)

    def point_y(value: float) -> float:
        return round(height - min(max(value, 0.0), max_usd) / max_usd * height, 2)

    path = ""
    if series:
        moves = " ".join(
            f"{'M' if index == 0 else 'L'}{point_x(at)},{point_y(value)}"
            for index, (at, value) in enumerate(series)
        )
        path = moves
    projection_path = ""
    labels: list[dict[str, Any]] = []
    if projected_usd is not None:
        projection_path = (
            f"M{point_x(window_start)},{point_y(0.0)} "
            f"L{point_x(window_end)},{point_y(projected_usd)}"
        )
        labels.append(
            {
                "kind": "projection",
                "text": f"${projected_usd:,.2f} projected",
                "x": round(width - 2, 2),
                "y": max(9.0, point_y(projected_usd) - 3),
                "anchor": "end",
            }
        )
    budget_path = ""
    budget_y: float | None = None
    if budget_usd is not None:
        budget_y = point_y(budget_usd)
        budget_path = f"M0,{budget_y} L{width},{budget_y}"
        labels.append(
            {
                "kind": "budget",
                "text": f"${budget_usd:,.2f} budget",
                "x": 2.0,
                "y": max(9.0, budget_y - 3),
                "anchor": "start",
            }
        )
    return {
        "width": width,
        "height": height,
        "max_usd": max_usd,
        "path": path,
        "projection_path": projection_path,
        "budget_path": budget_path,
        "budget_y": budget_y,
        "labels": labels,
    }


def bucket_start(bucket: str, at: datetime | float | str) -> datetime:
    """The UTC start of the day/week/month (or hour) bucket containing ``at``."""
    moment = _as_utc(at)
    if bucket == "hour":
        return moment.replace(minute=0, second=0, microsecond=0)
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    if bucket == "day":
        return day
    if bucket == "week":
        return day - timedelta(days=day.weekday())
    if bucket == "month":
        return day.replace(day=1)
    raise SpendBudgetError(f"unknown rollup bucket {bucket!r}")


def next_bucket_start(bucket: str, start: datetime) -> datetime:
    """The start of the bucket after ``start`` in the same bucket size."""
    if bucket == "hour":
        return start + timedelta(hours=1)
    if bucket == "day":
        return start + timedelta(days=1)
    if bucket == "week":
        return start + timedelta(days=7)
    if bucket == "month":
        return _add_months(start, 1)
    raise SpendBudgetError(f"unknown rollup bucket {bucket!r}")


def _add_months(start: datetime, count: int) -> datetime:
    index = start.month - 1 + count
    return start.replace(year=start.year + index // 12, month=index % 12 + 1, day=1)


def _shift_buckets(bucket: str, start: datetime, count: int) -> datetime:
    if bucket == "hour":
        return start + timedelta(hours=count)
    if bucket == "day":
        return start + timedelta(days=count)
    if bucket == "week":
        return start + timedelta(weeks=count)
    return _add_months(start, count)


def display_bucket_start(label: str, at: datetime | float | str) -> datetime:
    """The start of one range label's bucket (quarter/year start on month edges)."""
    moment = _as_utc(at)
    if label in ROLLUP_BUCKETS or label == "hour":
        return bucket_start(label, moment)
    day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    if label == "quarter":
        return day.replace(month=((day.month - 1) // 3) * 3 + 1, day=1)
    if label == "year":
        return day.replace(month=1, day=1)
    raise SpendBudgetError(f"unknown history range {label!r}")


def _next_display_start(label: str, start: datetime) -> datetime:
    if label == "quarter":
        return _add_months(start, 3)
    if label == "year":
        return _add_months(start, 12)
    return next_bucket_start(label, start)


def _display_starts(label: str, points: int, now: datetime) -> list[datetime]:
    starts = [display_bucket_start(label, now)]
    for _ in range(max(points - 1, 0)):
        starts.append(_previous_display_start(label, starts[-1]))
    return list(reversed(starts))


def _previous_display_start(label: str, start: datetime) -> datetime:
    if label == "hour":
        return start - timedelta(hours=1)
    if label == "day":
        return start - timedelta(days=1)
    if label == "week":
        return start - timedelta(days=7)
    if label == "month":
        return _add_months(start, -1)
    if label == "quarter":
        return _add_months(start, -3)
    return _add_months(start, -12)


def _bucket_rows(
    db: Any, bucket: str, since: datetime, until: datetime
) -> list[dict[str, Any]]:
    """Recompute one bucket size's rows from the raw ledger in ``[since, until)``."""
    starts: list[datetime] = []
    cursor = bucket_start(bucket, since)
    while cursor < until:
        starts.append(cursor)
        cursor = next_bucket_start(bucket, cursor)
    if not starts:
        return []
    spend: dict[datetime, Decimal] = {start: Decimal(0) for start in starts}
    reserved: dict[datetime, Decimal] = {start: Decimal(0) for start in starts}
    turns: dict[datetime, int] = {start: 0 for start in starts}
    items: dict[datetime, set[str]] = {start: set() for start in starts}

    for run in db.list_stage_runs(since=_iso(since), until=_iso(until)):
        at = _epoch(run.started_at)
        if at is None:
            continue
        key = bucket_start(bucket, at)
        if key not in spend:
            continue
        spend[key] += Decimal(str(float(run.cost_usd or 0.0)))
        turns[key] += 1
        items[key].add(run.item_id)

    for gate in db.approved_gates_resolved(_iso(since), _iso(until)):
        at = _epoch(gate.resolved_at)
        if at is None:
            continue
        if classify_gate(gate) != "owner":
            continue
        cost = _declared_gate_cost(gate)
        if cost <= 0:
            continue
        key = bucket_start(bucket, at)
        if key in reserved:
            reserved[key] += Decimal(str(cost))

    return [
        {
            "bucket": bucket,
            "bucket_start": _iso(start),
            "spend_usd": _money(spend[start]),
            "reserved_usd": _money(reserved[start]),
            "turn_count": turns[start],
            "item_count": len(items[start]),
        }
        for start in starts
    ]


def backfill_rollups(db: Any, now: datetime | float | None = None) -> dict[str, Any]:
    """Rebuild every rollup bucket in the catch-up window from the raw rows.

    Idempotent: absolute values are upserted keyed by ``(bucket, bucket_start)``,
    so a repeat run or a second process converges on the same rows.
    """
    current = _as_utc(now)
    written = 0
    with db.transaction():
        for bucket in ROLLUP_BUCKETS:
            open_start = bucket_start(bucket, current)
            earliest = db.earliest_stage_run_start()
            start = bucket_start(bucket, earliest) if earliest else open_start
            floor = _shift_buckets(bucket, open_start, -ROLLUP_CATCHUP[bucket])
            start = max(start, floor)
            if start > current:
                start = current
            written += db.save_spend_rollups(_bucket_rows(db, bucket, start, current))
    return {"buckets": written}


def rollup_tick(db: Any, now: datetime | float | None = None) -> dict[str, Any]:
    """Refresh the open bucket and any closed buckets a missed tick left behind.

    The raw read and the upsert share one ``BEGIN IMMEDIATE`` transaction, so two
    racing ticks serialize and the later one reads the earlier one's rows.
    """
    current = _as_utc(now)
    written = 0
    with db.transaction():
        for bucket in ROLLUP_BUCKETS:
            open_start = bucket_start(bucket, current)
            latest = db.latest_spend_rollup_start(bucket)
            if latest:
                start = next_bucket_start(bucket, _as_utc(latest))
            else:
                earliest = db.earliest_stage_run_start()
                start = bucket_start(bucket, earliest) if earliest else open_start
            # The open bucket changes between ticks, so it is always recomputed
            # from its own start even when a previous tick already wrote it.
            start = min(start, open_start)
            floor = _shift_buckets(bucket, open_start, -ROLLUP_CATCHUP[bucket])
            start = max(start, floor)
            if start > current:
                start = current
            written += db.save_spend_rollups(_bucket_rows(db, bucket, start, current))
    return {"buckets": written}


def history(
    db: Any, range_name: str = "day", now: datetime | float | None = None
) -> dict[str, Any]:
    """One dense spend series for a named range, backed by rollups plus the open bucket.

    Closed buckets come from ``spend_rollups`` in one indexed read; the open
    bucket (the current day/week/month, or every hour for ``hour``) is a bounded
    raw read. A missing closed bucket falls back to one grouped raw pass for the
    whole range, never one query per bucket.
    """
    spec = HISTORY_RANGES.get(str(range_name))
    if spec is None:
        raise SpendBudgetError(f"unknown history range {range_name!r}")
    current = _as_utc(now)
    starts = _display_starts(range_name, int(spec["points"]), current)
    start = starts[0]
    end = _next_display_start(range_name, starts[-1])
    source = str(spec["source"])
    open_source = bucket_start(source, current)

    values: dict[datetime, dict[str, Any]] = {}
    if source != "hour":
        stored = {
            _as_utc(row["bucket_start"]): row
            for row in db.list_spend_rollups(
                source, since=_iso(bucket_start(source, start)), until=_iso(open_source)
            )
        }
        expected: list[datetime] = []
        cursor = bucket_start(source, start)
        while cursor < open_source:
            expected.append(cursor)
            cursor = next_bucket_start(source, cursor)
        if all(key in stored for key in expected):
            for key in expected:
                row = stored[key]
                values[key] = {
                    "spend": Decimal(str(row["spend_usd"])),
                    "reserved": Decimal(str(row["reserved_usd"])),
                    "turns": int(row["turn_count"] or 0),
                }
        else:
            for row in _bucket_rows(
                db, source, bucket_start(source, start), open_source
            ):
                values[_as_utc(row["bucket_start"])] = {
                    "spend": Decimal(str(row["spend_usd"])),
                    "reserved": Decimal(str(row["reserved_usd"])),
                    "turns": int(row["turn_count"]),
                }

    # The open source bucket (every hour for the hour range) is always raw.
    raw_start = start if source == "hour" else open_source
    for row in _bucket_rows(db, source, raw_start, current):
        values[_as_utc(row["bucket_start"])] = {
            "spend": Decimal(str(row["spend_usd"])),
            "reserved": Decimal(str(row["reserved_usd"])),
            "turns": int(row["turn_count"]),
        }

    points: list[dict[str, Any]] = []
    total = Decimal(0)
    total_reserved = Decimal(0)
    for point_start in starts:
        point_end = _next_display_start(range_name, point_start)
        spend = Decimal(0)
        reserved = Decimal(0)
        turns = 0
        cursor = point_start if source == "hour" else bucket_start(source, point_start)
        while cursor < point_end:
            entry = values.get(cursor)
            if entry is not None:
                spend += entry["spend"]
                reserved += entry["reserved"]
                turns += entry["turns"]
            cursor = next_bucket_start(source, cursor)
        total += spend
        total_reserved += reserved
        points.append(
            {
                "start": _iso(point_start),
                "end": _iso(point_end),
                "spend_usd": _money(spend),
                "reserved_usd": _money(reserved),
                "turn_count": turns,
            }
        )

    return {
        "range": range_name,
        "bucket": range_name,
        "source_bucket": "raw" if source == "hour" else source,
        "start": _iso(start),
        "end": _iso(end),
        "total_usd": _money(total),
        "total_reserved_usd": _money(total_reserved),
        "points": points,
        "generated_at": _iso(current),
    }


def history_plot(
    points: list[Mapping[str, Any]], *, width: float = 480.0, height: float = 80.0
) -> dict[str, Any]:
    """Inline-SVG bars for one history series, with dollar labels for the axis."""
    values = [float(point.get("spend_usd") or 0.0) for point in points]
    peak = max([0.0, *values])
    max_usd = peak if peak > 0 else 1.0
    baseline = height - 14.0
    slot = width / len(values) if values else width
    bars: list[dict[str, Any]] = []
    for index, value in enumerate(values):
        bar_height = round(baseline * min(max(value, 0.0), max_usd) / max_usd, 2)
        bars.append(
            {
                "x": round(index * slot + 1.0, 2),
                "y": round(baseline - bar_height, 2),
                "width": round(max(slot - 2.0, 1.0), 2),
                "height": bar_height,
                "usd": value,
                "start": str(points[index].get("start") or ""),
            }
        )
    return {
        "width": width,
        "height": height,
        "max_usd": max_usd,
        "bars": bars,
        "labels": [
            {"text": f"${peak:,.2f}", "x": 2.0, "y": 10.0, "anchor": "start"},
            {"text": "$0", "x": 2.0, "y": round(height - 2.0, 2), "anchor": "start"},
        ],
    }


def spend_report(db: Any, store: "SpendBudgetStore", now: datetime | float | None = None) -> dict[str, Any]:
    """The one read surface: live state, the stored document and its graph."""
    document = store.document()
    state = budget_state(db, document, now)
    current = _as_utc(now)
    start_iso, end_iso = state["window_start"], state["window_end"]
    graph = svg_plot(
        state.pop("series"),
        window_start=_epoch(start_iso) or 0.0,
        window_end=_epoch(end_iso) or 0.0,
        budget_usd=document["total_usd"],
        projected_usd=state["projected_usd"],
    )
    state.update(
        {
            "file": str(store.path) if store.path is not None else None,
            "file_error": store.file_error(),
            "document": document,
            "graph": graph,
            "generated_at": _iso(current),
        }
    )
    return state


def first_stream_attribution(log_path: str | Path) -> tuple[str, str]:
    """The first assistant ``message_start`` model/provider in one omp transcript."""
    model = ""
    provider = ""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    event = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "message_start":
                    continue
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                if message.get("role") != "assistant":
                    continue
                model = model or str(message.get("model") or "").strip()
                provider = provider or str(message.get("provider") or "").strip()
                if model and provider:
                    break
    except OSError:
        return "", ""
    return model, provider


def backfill_attribution(db: Any, *, since: str | None = None) -> dict[str, Any]:
    """Fill model/provider on recorded runs from their transcripts; idempotent."""
    runs = db.list_stage_runs(since=since) if since else db.list_stage_runs()
    updated = 0
    for run in runs:
        if run.model and run.provider:
            continue
        if not run.log_path:
            continue
        model, provider = first_stream_attribution(run.log_path)
        if not model and not provider:
            continue
        db.set_stage_run_attribution(run.id, model=model, provider=provider)
        updated += 1
    return {"runs": updated, "scanned": len(runs), "since": since or ""}


def item_default_budget(document: Mapping[str, Any]) -> dict[str, float] | None:
    """The document's item allowance default, validated; ``None`` when unset."""
    raw = document.get("item_default_budget") if isinstance(document, Mapping) else None
    if raw is None:
        return None
    try:
        return normalize_item_budget(raw.get("allowed_h"), raw.get("allowed_usd"))
    except (AttributeError, ValueError):
        return None


class SpendBudgetStore:
    """One resolution point: the last good spend budget document on disk."""

    def __init__(self, path: Path | None) -> None:
        self._path = Path(path) if path is not None else None
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._document = default_document()
        self._file_error: str | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def file_error(self) -> str | None:
        with self._lock:
            self._reload_locked()
            return self._file_error

    def document(self) -> dict[str, Any]:
        """The last good document; callers must treat it as read-only."""
        with self._lock:
            self._reload_locked()
            return self._document

    def report(self) -> dict[str, Any]:
        with self._lock:
            self._reload_locked()
            return {
                "file": str(self._path) if self._path is not None else None,
                "file_error": self._file_error,
                "configured": self._document["total_usd"] is not None,
                "document": self._document,
            }

    def update(self, payload: Any, actor: str = "operator") -> dict[str, Any]:
        """Validate one operator edit, persist it atomically, and apply it now."""
        if self._path is None:
            raise SpendBudgetError("spend budget file is not configured")
        if not isinstance(payload, Mapping):
            raise SpendBudgetError("spend budget update must be a JSON object")
        with self._lock:
            self._reload_locked()
            if self._file_error:
                raise SpendBudgetError(
                    f"{self._path.name} is malformed ({self._file_error}); "
                    "fix or remove it before changing the budget"
                )
            merged = dict(self._document)
            unknown = sorted(str(key) for key in set(payload) - (_TOP_KEYS - {"version", "revision", "updated_at", "updated_by"}))
            if unknown:
                raise SpendBudgetError(f"unknown spend budget key(s): {', '.join(unknown)}")
            for key in ("window", "total_usd", "node_hour_usd"):
                if key in payload:
                    merged[key] = payload[key]
            if "thresholds" in payload:
                raw = payload["thresholds"]
                if not isinstance(raw, Mapping):
                    raise SpendBudgetError("thresholds must be an object")
                thresholds = dict(self._document["thresholds"])
                thresholds.update(raw)
                merged["thresholds"] = thresholds
            if "pause_classes" in payload:
                merged["pause_classes"] = payload["pause_classes"]
            if "limits" in payload:
                merged["limits"] = payload["limits"]
            if "item_default_budget" in payload:
                merged["item_default_budget"] = payload["item_default_budget"]
            merged["revision"] = int(self._document["revision"]) + 1
            merged["updated_at"] = utc_now_iso()
            merged["updated_by"] = str(actor or "")
            document = parse_budget(merged)
            text = json.dumps(document, indent=2, sort_keys=True) + "\n"
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._path)
            self._signature = None
            self._reload_locked()
            return self._document

    def _reload_locked(self) -> None:
        if self._path is None:
            return
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            if self._signature is not None or self._file_error is not None:
                self._document = default_document()
            self._signature = None
            self._file_error = None
            return
        except OSError as exc:
            self._file_error = f"cannot stat {self._path}: {exc}"
            return
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._signature:
            return
        self._signature = signature
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            self._document = parse_budget(data)
        except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            # Keep the last good policy and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._file_error = None
