"""Pure gap logic: window math, the lift rule, and fail-closed validation.

A gap is a booked window in which one permanent fence's nodes may be handed to
queued work.  This module owns everything that can be decided without the
database: when a recurrence's windows fall, whether a gap lifts its fence at an
instant, and whether a gap or a fence workload record is well-formed.

DST policy.  Recurrence is evaluated in the gap's own timezone as local
wall-clock intervals, and each endpoint is resolved with ``fold=0``.  A window
that crosses a daylight-saving transition keeps its wall-clock endpoints, so
its real duration differs by an hour on that date, and a nonexistent local
time resolves to the instant the zone maps it to.  The stored anchor start/end
are absolute seconds and must agree with this same resolution.
"""

from __future__ import annotations

import math
import re
import shlex
from collections.abc import Iterable, Mapping
from datetime import date as _date
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import Gap, GapState, Lease, LeasePurpose

# A window shorter than this is refused; the one-minute sweep may open a
# window about a minute late, so shorter bookings cannot be honoured.
GAP_MIN_WINDOW_S = 300.0

GAP_KEYS: frozenset[str] = frozenset(
    {
        "start_at",
        "end_at",
        "weekdays",
        "recur_start",
        "recur_end",
        "timezone",
        "recur_until",
        "reason",
        "creator",
    }
)

# Every stop and start names exactly one task, unit or container.
WORKLOAD_KINDS: frozenset[str] = frozenset({"sparkrun", "systemd", "container"})
WORKLOAD_KEYS: frozenset[str] = frozenset(
    {
        "kind",
        "name",
        "stop",
        "gone_check",
        "start",
        "healthy_check",
        "port",
        # A shipped-recipe fence: the recipe path, the sha256 of its bytes and
        # the sparkrun cluster its launch must name.  Its commands are derived
        # from the recipe, never stored beside it.
        "recipe",
        "recipe_revision",
        "cluster",
    }
)
RECIPE_REVISION_RE: re.Pattern[str] = re.compile(r"^[0-9a-f]{64}$")
CLUSTER_RE: re.Pattern[str] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
WORKLOAD_COMMANDS: tuple[tuple[str, str], ...] = (
    ("stop", "no-stop"),
    ("gone_check", "no-gone-check"),
    ("start", "no-start"),
    ("healthy_check", "no-healthy-check"),
)

# Storage keys one fence edit may change; nodes, kind, label and hold never do.
EDITABLE_WORKLOAD_KEYS: frozenset[str] = frozenset(
    {"name", "start", "stop", "gone_check", "healthy_check"}
)


def sparkrun_status_match(identity: str) -> str:
    """The ``sparkrun status`` label component that names this one workload.

    ``sparkrun status`` prints each job's recipe path (the verified live line is
    ``Job: /home/red/.local/share/autofactory-stage/run-…/recipes/decision/x.yaml``),
    not the ``@registry/name`` ref a fence records.  The stable part is the
    trailing ``<name>.yaml`` component; ``fleet.recipe_ref_matches`` (schema 388)
    compares the same component for its container-label and status probes.
    A recipe of the same name in another lane would match too -- status carries
    no lane token -- so this is the narrowest form the label allows.
    """
    name = identity.strip().rstrip("/").rsplit("/", 1)[-1]
    if not name.endswith(".yaml"):
        name += ".yaml"
    return f"/{name}"


def sparkrun_checks(name: str) -> dict[str, str]:
    """The narrowest honest gone/healthy probes for one sparkrun recipe.

    The match is the recipe's ``<name>.yaml`` path component, so it cannot match
    another arm of the same registry (a bare ``@registry`` prefix could, and an
    ``@registry/name`` ref never appears in the human status label).  The gone
    probe is the positive form of the health probe: it exits 0 only when the
    status sweep itself succeeded and the recipe is absent, so an unreadable
    sweep never reads as "gone".  Neither probe can prove which ranks serve the
    recipe, and ``sparkrun status`` without host flags sweeps the default
    cluster, so a fence on another cluster records its own ``--cluster``/``-H``
    flags in the checks.
    """
    quoted = shlex.quote(sparkrun_status_match(name))
    return {
        "gone_check": (
            'out=$(sparkrun status) || exit 1; '
            f'printf "%s\\n" "$out" | grep -qF -- {quoted} && exit 1; exit 0'
        ),
        "healthy_check": f"sparkrun status | grep -qF -- {quoted}",
    }


class GapValidationError(ValueError):
    """A refused gap or workload record; ``reason`` is the stable refusal code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _refuse(reason: str) -> None:
    raise GapValidationError(reason)


def recipe_path_problem(path: str) -> str | None:
    """The stable refusal for a recipe path outside ``recipes/``, or ``None``.

    A recipe fence names one shipped arm under ``recipes/<lane>/<file>.yaml``.
    An archived arm (any ``attic`` path component) and any path that is not a
    plain relative ``.yaml`` under ``recipes/`` are never selectable.
    """
    text = path.strip()
    if not text or text.startswith("/") or "\\" in text:
        return "recipe-path"
    parts = text.split("/")
    if "attic" in parts:
        return "recipe-archived"
    if any(part in ("", ".", "..") for part in parts):
        return "recipe-path"
    if len(parts) < 3 or parts[0] != "recipes" or not text.endswith(".yaml"):
        return "recipe-path"
    return None


def recipe_ref(recipe_path: str) -> str:
    """The ``@littlecedar/<name>`` ref sparkrun uses for one repo-relative recipe."""
    stem = recipe_path.strip().rsplit("/", 1)[-1]
    if stem.endswith(".yaml"):
        stem = stem[: -len(".yaml")]
    return f"@littlecedar/{stem}"


def fence_removal_needs_confirmation(lease: Lease, gaps: Iterable[Gap]) -> bool:
    """Whether removing this fence destroys a serve or a booked window.

    Derived from rows the daemon owns: a recipe fence holds a shipped serve,
    and any non-cancelled gap is a scheduled window that removal would cancel.
    A display label is never evidence, and no cluster probe is needed.
    """
    if lease.workload_spec.get("recipe"):
        return True
    return any(not gap.is_cancelled for gap in gaps)


def _parse_hhmm(value: Any) -> int | None:
    """Minutes after local midnight for ``HH:MM``, or ``None`` when malformed."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23) or not (0 <= minute <= 59):
        return None
    return hour * 60 + minute


def _local_datetime(day: _date, minutes: int, tz: ZoneInfo) -> datetime:
    hour, minute = divmod(minutes, 60)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise GapValidationError("bad-timezone") from exc


def _occurrence(gap: Gap, day: _date, tz: ZoneInfo) -> tuple[float, float] | None:
    """The window a recurrence schedules on local ``day``, if it is in range."""
    if day.weekday() not in gap.weekdays:
        return None
    start_min = _parse_hhmm(gap.recur_start)
    end_min = _parse_hhmm(gap.recur_end)
    if start_min is None or end_min is None:
        return None
    start_dt = _local_datetime(day, start_min, tz)
    end_day = day + timedelta(days=1) if end_min <= start_min else day
    end_dt = _local_datetime(end_day, end_min, tz)
    start_abs = start_dt.timestamp()
    end_abs = end_dt.timestamp()
    if end_abs <= start_abs:
        return None
    if start_abs < gap.start_at - 1.0:
        return None
    if gap.recur_until is not None and start_abs > gap.recur_until + 1.0:
        return None
    return (start_abs, end_abs)


def window_at(gap: Gap, at: float) -> tuple[float, float] | None:
    """The scheduled window containing ``at`` (start inclusive, end exclusive)."""
    if gap.is_cancelled:
        return None
    if not gap.weekdays:
        return (gap.start_at, gap.end_at) if gap.start_at <= at < gap.end_at else None
    tz = _zone(gap.timezone)
    local_day = datetime.fromtimestamp(at, tz).date()
    for offset in (0, 1):
        window = _occurrence(gap, local_day - timedelta(days=offset), tz)
        if window is not None and window[0] <= at < window[1]:
            return window
    return None


def next_window(gap: Gap, at: float) -> tuple[float, float] | None:
    """The first window that starts after ``at``, or ``None`` when none remains."""
    if gap.is_cancelled:
        return None
    if not gap.weekdays:
        return (gap.start_at, gap.end_at) if gap.start_at > at else None
    tz = _zone(gap.timezone)
    local_day = datetime.fromtimestamp(at, tz).date()
    for offset in range(8):
        window = _occurrence(gap, local_day + timedelta(days=offset), tz)
        if window is not None and window[0] > at:
            return window
    return None


def _previous_window(gap: Gap, at: float) -> tuple[float, float] | None:
    """The latest window that ended at or before ``at``."""
    if not gap.weekdays:
        return (gap.start_at, gap.end_at) if gap.end_at <= at else None
    tz = _zone(gap.timezone)
    local_day = datetime.fromtimestamp(at, tz).date()
    for offset in range(8):
        window = _occurrence(gap, local_day - timedelta(days=offset), tz)
        if window is not None and window[1] <= at:
            return window
    return None


def gap_lifts(gap: Gap, at: float) -> bool:
    """Whether this gap lifts its fence at ``at``.

    Exactly three conditions: not cancelled, recorded state ``open``, and ``at``
    inside a scheduled window.  Opening requires the recorded state, so a
    window on the clock alone never lifts; ``at`` past the end never lifts.
    """
    return (
        not gap.is_cancelled
        and gap.state is GapState.OPEN
        and window_at(gap, at) is not None
    )


def gap_has_future_window(gap: Gap, at: float) -> bool:
    """Whether a window is still scheduled at or after ``at`` (open or upcoming)."""
    return window_at(gap, at) is not None or next_window(gap, at) is not None


def window_missed(gap: Gap, at: float) -> tuple[float, float] | None:
    """The latest window that elapsed before ``at`` without being recorded.

    Only an idle or failed gap can miss a window: one that is opening, open or
    closing is being handled.  The sweep records the window once, so a window
    already noted on ``window_end_at`` is not reported again.
    """
    if gap.is_cancelled or gap.state not in (GapState.IDLE, GapState.FAILED):
        return None
    if window_at(gap, at) is not None:
        return None
    window = _previous_window(gap, at)
    if window is None:
        return None
    if gap.window_end_at is not None and gap.window_end_at >= window[1] - 1.0:
        return None
    return window


def validate_workload(spec: Any) -> dict[str, Any]:
    """Validate a fence workload record, returning its normalized form.

    One task, unit or exact container name; every command names that one thing.
    A shipped-recipe record names the recipe and the sha256 of its bytes and
    nothing else: its commands are derived from the recipe at every use, so a
    record mixing the two is refused.
    """
    if not spec or not isinstance(spec, Mapping):
        _refuse("no-workload")
    unknown = sorted(str(key) for key in spec if key not in WORKLOAD_KEYS)
    if unknown:
        _refuse(f"unknown-key:{unknown[0]}")
    kind = str(spec.get("kind") or "").strip()
    if kind not in WORKLOAD_KINDS:
        _refuse("bad-kind")
    name = str(spec.get("name") or "").strip()
    if not name:
        _refuse("no-name")
    recipe = str(spec.get("recipe") or "").strip()
    revision = str(spec.get("recipe_revision") or "").strip()
    if recipe or revision:
        if kind != "sparkrun":
            _refuse("recipe-kind")
        problem = recipe_path_problem(recipe) if recipe else "recipe-path"
        if problem:
            _refuse(problem)
        if not RECIPE_REVISION_RE.fullmatch(revision):
            _refuse("recipe-path")
        if any(str(spec.get(field_name) or "").strip() for field_name, _ in WORKLOAD_COMMANDS):
            _refuse("recipe-mixed")
        cluster = str(spec.get("cluster") or "").strip()
        if not cluster:
            # A bare -H launch builds an anonymous cluster with the default
            # distribution prefs, where skip_fan_out is unset: the next start
            # would fan out the whole weight body.  Name the cluster or refuse.
            _refuse("cluster-missing")
        if not CLUSTER_RE.fullmatch(cluster):
            _refuse("bad-cluster")
        normalized: dict[str, Any] = {
            "kind": kind,
            "name": name,
            "recipe": recipe,
            "recipe_revision": revision,
            "cluster": cluster,
        }
        port = spec.get("port")
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                _refuse("bad-port")
            normalized["port"] = port
        return normalized
    if str(spec.get("cluster") or "").strip():
        _refuse("recipe-mixed")
    normalized = {"kind": kind, "name": name}
    checks = sparkrun_checks(name) if kind == "sparkrun" else {}
    for field_name, reason in WORKLOAD_COMMANDS:
        command = str(spec.get(field_name) or "").strip()
        if not command:
            command = checks.get(field_name, "")
        if not command:
            _refuse(reason)
        normalized[field_name] = command
    port = spec.get("port")
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            _refuse("bad-port")
        normalized["port"] = port
    return normalized


def validate_gap(
    raw: Mapping[str, Any],
    *,
    fence: Lease | None,
    workload_spec: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Validate a gap request fail-closed, returning its normalized fields."""
    unknown = sorted(str(key) for key in raw if key not in GAP_KEYS)
    if unknown:
        _refuse(f"unknown-key:{unknown[0]}")
    if fence is None:
        _refuse("fence-missing")
    if fence.purpose is not LeasePurpose.FENCE:
        _refuse("fence-not-a-fence")
    if fence.released_at:
        _refuse("fence-released")
    validate_workload(workload_spec)

    reason = str(raw.get("reason") or "").strip()
    if not reason:
        _refuse("no-reason")
    creator = str(raw.get("creator") or "").strip()
    if not creator:
        _refuse("no-creator")

    start_raw = raw.get("start_at")
    end_raw = raw.get("end_at")
    if start_raw is None or end_raw is None:
        _refuse("missing-window")
    if (
        isinstance(start_raw, bool)
        or isinstance(end_raw, bool)
        or not isinstance(start_raw, (int, float))
        or not isinstance(end_raw, (int, float))
        or not math.isfinite(float(start_raw))
        or not math.isfinite(float(end_raw))
    ):
        _refuse("bad-window")
    start_at = float(start_raw)
    end_at = float(end_raw)
    if end_at <= start_at:
        _refuse("end-not-after-start")
    if end_at - start_at < GAP_MIN_WINDOW_S:
        _refuse("window-too-short")

    weekdays_raw = raw.get("weekdays")
    recur_start_raw = raw.get("recur_start")
    recur_end_raw = raw.get("recur_end")
    timezone_raw = raw.get("timezone")
    recur_until_raw = raw.get("recur_until")
    recurrence = (
        weekdays_raw,
        recur_start_raw,
        recur_end_raw,
        timezone_raw,
    )
    given = sum(1 for value in recurrence if value not in (None, "", [], ()))
    weekdays: list[int] = []
    recur_start = ""
    recur_end = ""
    timezone_name = ""
    recur_until: float | None = None
    if given:
        if given != len(recurrence):
            _refuse("incomplete-recurrence")
        if not isinstance(weekdays_raw, (list, tuple)) or not weekdays_raw:
            _refuse("bad-weekday")
        for value in weekdays_raw:
            if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 6):
                _refuse("bad-weekday")
            if value in weekdays:
                _refuse("bad-weekday")
            weekdays.append(value)
        recur_start = str(recur_start_raw or "").strip()
        recur_end = str(recur_end_raw or "").strip()
        if _parse_hhmm(recur_start) is None or _parse_hhmm(recur_end) is None:
            _refuse("bad-time")
        timezone_name = str(timezone_raw or "").strip()
        tz = _zone(timezone_name)
        if recur_until_raw is not None:
            if (
                isinstance(recur_until_raw, bool)
                or not isinstance(recur_until_raw, (int, float))
                or not math.isfinite(float(recur_until_raw))
            ):
                _refuse("bad-until")
            recur_until = float(recur_until_raw)
            if recur_until < start_at - 1.0:
                _refuse("bad-until")
        draft = Gap(
            id="",
            fence_lease_id=fence.id,
            start_at=start_at,
            end_at=end_at,
            reason=reason,
            creator=creator,
            weekdays=tuple(weekdays),
            recur_start=recur_start,
            recur_end=recur_end,
            timezone=timezone_name,
            recur_until=recur_until,
        )
        anchor_day = datetime.fromtimestamp(start_at, tz).date()
        anchor = _occurrence(draft, anchor_day, tz)
        if (
            anchor is None
            or abs(anchor[0] - start_at) > 1.0
            or abs(anchor[1] - end_at) > 1.0
        ):
            _refuse("anchor-mismatch")

    return {
        "start_at": start_at,
        "end_at": end_at,
        "weekdays": tuple(weekdays),
        "recur_start": recur_start,
        "recur_end": recur_end,
        "timezone": timezone_name,
        "recur_until": recur_until,
        "reason": reason,
        "creator": creator,
    }
