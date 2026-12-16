"""Rows and document assembly shared by the three budget surfaces.

This is the ONE row model the web page, the terminal screen and the CLI print.
They all read ``BudgetStore.report()`` (``{file, file_error, document,
resolved}``); only the widget differs.

Public shape
------------
``rows(report) -> list[section]`` where each section is::

    {"key": "every-card" | "per-stream" | "per-step" | "this-window",
     "label": "Every card",
     "rows": [row, ...]}

and each row is::

    {"field": "factory.allowed_h",      # the form field name
     "label": "Card allowance (hours)",
     "value": "12.0",                   # the stored value; "" means inherit/unset
     "effective": "12.0",               # what a card actually gets right now
     "source": "factory",               # which level supplied it
     "kind": "hours" | "money" | "seconds" | "percent" | "count" | "text" | "list"}

``document(fields) -> dict`` turns submitted ``field -> text`` pairs back into a
partial document for ``BudgetStore.update`` (brake scalars, a complete ``limits``
map when limit rows are present, factory, step and retest keys merged per key, and
``levels.stream`` replaced wholesale so a cleared stream pair inherits). A
stream override is a pair: both hours and USD must be present or the row is
dropped. Round-trips with ``rows``: a form built from ``rows`` and saved through
``document`` reads back identical values.
"""

from __future__ import annotations

from typing import Any, Mapping

from autofactory.budgets import TRACKS
from autofactory.config import OMP_STAGE_DEFAULTS
from autofactory.rolepage import TRACK_LABELS, step_label
from autofactory import waits as waits_mod

SECTION_LABELS: dict[str, str] = {
    "every-card": "Every card",
    "per-stream": "Per stream",
    "per-step": "Per step",
    "per-task": "Per task",
    "deadlines": "Wait deadlines",
    "this-window": "This window",
    "disabled-caps": "Disabled caps",
}
THRESHOLD_KEYS: tuple[str, ...] = ("warn_pct", "pause_pct", "stop_pct")


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _row(
    field: str,
    label: str,
    value: Any,
    effective: Any,
    source: str,
    kind: str,
    *,
    note: str = "",
) -> dict[str, str]:
    return {
        "field": field,
        "label": label,
        "value": _text(value),
        "effective": _text(effective),
        "source": source,
        "kind": kind,
        "note": note,
    }


def _cost_note(seconds: Any, nodes: int, node_hour_usd: Any) -> str:
    """A time row's node-hour equivalent at the document's own price."""
    try:
        hours = float(seconds) / 3600.0
        rate = float(node_hour_usd or 0.0)
    except (TypeError, ValueError):
        return ""
    return (
        f"Cost equivalent ${hours * nodes * rate:.2f} at node_hour_usd {rate:g} "
        f"({hours:.2f} h × {nodes} node{'s' if nodes != 1 else ''} × ${rate:g})"
    )


def _resolved(
    report: Mapping[str, Any], scope: str, name: str, key: str
) -> Mapping[str, Any]:
    rows = (report.get("resolved") or {}).get(scope) or {}
    return (rows.get(name) or {}).get(key) or {}


def _disabled_cap_rows(report: Mapping[str, Any]) -> list[dict[str, str]]:
    """Zero caps in the budget document with actor and timestamp provenance."""
    document = report.get("document") or {}
    caps = document.get("caps") or {}
    if not isinstance(caps, Mapping):
        return []
    actor = str(document.get("updated_by") or "")
    stamp = str(document.get("updated_at") or "")
    source = f"budget:{actor}@{stamp}" if actor and stamp else "budget"

    def cap_row(key: str, label: str, scope: str) -> dict[str, str]:
        return _row(
            "",
            label,
            "0",
            "disabled",
            source,
            "count",
            note=f"Disabled: {scope} cap is 0 (source {source}).",
        )

    rows: list[dict[str, str]] = []
    if caps.get("max_parallel_runs") == 0:
        rows.append(cap_row("max_parallel_runs", "Overall stage cap", "overall"))
    if caps.get("merge_repair") == 0:
        rows.append(cap_row("merge_repair", "Merge repair cap", "merge repair"))
    tracks = caps.get("tracks") or {}
    if isinstance(tracks, Mapping):
        for track, value in sorted(tracks.items()):
            if value == 0:
                rows.append(cap_row(f"track.{track}", f"Track {track} cap", f"{track} track"))
    stages = caps.get("stages") or {}
    if isinstance(stages, Mapping):
        for stage, value in sorted(stages.items()):
            if value == 0:
                rows.append(
                    cap_row(
                        f"stage.{stage}",
                        f"Stage {step_label(stage)} cap",
                        f"{step_label(stage)} stage",
                    )
                )
    return rows


def rows(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Five sections over one ``BudgetStore.report()``."""
    document = report.get("document") or {}
    levels = document.get("levels") or {}
    factory = levels.get("factory") or {}
    streams = levels.get("stream") or {}
    steps = levels.get("step") or {}
    node_hour_usd = document.get("node_hour_usd")

    retest_row = ((report.get("resolved") or {}).get("retest") or {}).get("per_item") or {}
    every_card = [
        _row(
            "factory.allowed_h",
            "Card allowance (hours)",
            factory.get("allowed_h"),
            factory.get("allowed_h"),
            "factory",
            "hours",
        ),
        _row(
            "factory.allowed_usd",
            "Card allowance (USD)",
            factory.get("allowed_usd"),
            factory.get("allowed_usd"),
            "factory",
            "money",
        ),
        _row(
            "retest.per_item",
            "Retests per item",
            (levels.get("retest") or {}).get("per_item"),
            retest_row.get("value"),
            str(retest_row.get("source") or ""),
            "count",
        ),
    ]

    per_stream: list[dict[str, str]] = []
    for track in TRACKS:
        stored = streams.get(track) or {}
        hours = _resolved(report, "stream", track, "allowed_h")
        money = _resolved(report, "stream", track, "allowed_usd")
        label = TRACK_LABELS.get(track, track).capitalize()
        per_stream.append(
            _row(
                f"stream.{track}.allowed_h",
                f"{label} stream (hours)",
                stored.get("allowed_h"),
                hours.get("value"),
                str(hours.get("source") or ""),
                "hours",
            )
        )
        per_stream.append(
            _row(
                f"stream.{track}.allowed_usd",
                f"{label} stream (USD)",
                stored.get("allowed_usd"),
                money.get("value"),
                str(money.get("source") or ""),
                "money",
            )
        )

    per_step: list[dict[str, str]] = []
    for stage in OMP_STAGE_DEFAULTS:
        stored = steps.get(stage) or {}
        cost = _resolved(report, "step", stage, "max_cost_usd")
        seconds = _resolved(report, "step", stage, "max_time_s")
        label = step_label(stage)
        per_step.append(
            _row(
                f"step.{stage}.max_cost_usd",
                f"{label} — money per turn (USD)",
                stored.get("max_cost_usd"),
                cost.get("value"),
                str(cost.get("source") or ""),
                "money",
            )
        )
        per_step.append(
            _row(
                f"step.{stage}.max_time_s",
                f"{label} — wall clock per turn (s)",
                stored.get("max_time_s"),
                seconds.get("value"),
                str(seconds.get("source") or ""),
                "seconds",
                note=_cost_note(seconds.get("value"), 1, node_hour_usd),
            )
        )

    per_task: list[dict[str, str]] = []
    watch_levels = levels.get("watch") or {}
    for task in report.get("scheduled") or []:
        if not isinstance(task, Mapping):
            continue
        name = str(task.get("name") or "")
        settable = name == "watch"
        label = str(task.get("title") or name or "task")
        per_task.append(
            _row(
                "watch.task_timeout_s" if settable else "",
                f"{label} — task timeout (s)",
                watch_levels.get("task_timeout_s") if settable else "",
                task.get("timeout_s"),
                "watch" if settable else "scheduled",
                "seconds",
                note=_cost_note(task.get("timeout_s"), 0, node_hour_usd),
            )
        )

    waits_doc = (
        document.get("waits") if isinstance(document.get("waits"), Mapping) else {}
    )
    stored_waits = (
        waits_doc.get("durations")
        if isinstance(waits_doc.get("durations"), Mapping)
        else {}
    )
    explicit_waits = {str(state) for state in (waits_doc.get("explicit") or [])}
    resolved_waits = (report.get("resolved") or {}).get("waits") or {}
    deadlines: list[dict[str, str]] = []
    for state, label in waits_mod.WAIT_LABELS.items():
        resolved = resolved_waits.get(state) or {}
        effective = resolved.get(
            "value", stored_waits.get(state, waits_mod.DEFAULT_DURATIONS[state])
        )
        stored_value = stored_waits.get(state)
        has_override = state in explicit_waits or (
            stored_value is not None
            and float(stored_value) != float(waits_mod.DEFAULT_DURATIONS[state])
        )
        deadlines.append(
            _row(
                f"waits.durations.{state}",
                label,
                stored_value if has_override else "",
                effective,
                str(resolved.get("source") or ("override" if has_override else "default")),
                "seconds",
            )
        )

    this_window = [
        _row(
            "window",
            "Window",
            document.get("window"),
            document.get("window"),
            "budget",
            "text",
        ),
        _row(
            "total_usd",
            "Money brake per window (USD)",
            document.get("total_usd"),
            document.get("total_usd"),
            "budget",
            "money",
        ),
    ]
    thresholds = document.get("thresholds") or {}
    for key in THRESHOLD_KEYS:
        this_window.append(
            _row(
                f"thresholds.{key}",
                f"{key.replace('_pct', '').capitalize()} at (%)",
                thresholds.get(key),
                thresholds.get(key),
                "budget",
                "percent",
            )
        )
    this_window.append(
        _row(
            "node_hour_usd",
            "Node hour price (USD)",
            document.get("node_hour_usd"),
            document.get("node_hour_usd"),
            "budget",
            "money",
        )
    )
    this_window.append(
        _row(
            "pause_classes",
            "Paused classes",
            ",".join(document.get("pause_classes") or []),
            ",".join(document.get("pause_classes") or []),
            "budget",
            "list",
        )
    )
    for scope, limit in sorted((document.get("limits") or {}).items()):
        this_window.append(
            _row(
                f"limit.{scope}",
                f"Limit {scope} (USD)",
                limit,
                limit,
                "budget",
                "money",
            )
        )

    sections = [
        {"key": "every-card", "label": SECTION_LABELS["every-card"], "rows": every_card},
        {"key": "per-stream", "label": SECTION_LABELS["per-stream"], "rows": per_stream},
        {"key": "per-step", "label": SECTION_LABELS["per-step"], "rows": per_step},
    ]
    disabled_caps = _disabled_cap_rows(report)
    if disabled_caps:
        sections.append(
            {
                "key": "disabled-caps",
                "label": SECTION_LABELS["disabled-caps"],
                "rows": disabled_caps,
            }
        )
    if per_task:
        sections.append(
            {"key": "per-task", "label": SECTION_LABELS["per-task"], "rows": per_task}
        )
    sections.append(
        {"key": "deadlines", "label": SECTION_LABELS["deadlines"], "rows": deadlines}
    )
    sections.append(
        {"key": "this-window", "label": SECTION_LABELS["this-window"], "rows": this_window}
    )
    return sections


def document(fields: Mapping[str, Any]) -> dict[str, Any]:
    """Turn submitted ``field -> text`` pairs into a partial budget document."""
    out: dict[str, Any] = {}
    factory: dict[str, Any] = {}
    steps: dict[str, dict[str, Any]] = {}
    retest: dict[str, Any] = {}
    streams: dict[str, dict[str, Any]] = {}
    watch: dict[str, Any] = {}
    thresholds: dict[str, Any] = {}
    limits: dict[str, Any] = {}
    wait_durations: dict[str, Any] = {}
    saw_limits = False
    saw_streams = False

    for field, raw in fields.items():
        value = str(raw if raw is not None else "").strip()
        if field == "factory.allowed_h" and value:
            factory["allowed_h"] = float(value)
        elif field == "factory.allowed_usd" and value:
            factory["allowed_usd"] = float(value)
        elif field == "retest.per_item" and value:
            retest["per_item"] = int(float(value))
        elif field == "watch.task_timeout_s" and value:
            watch["task_timeout_s"] = int(float(value))
        elif field.startswith("waits.durations."):
            state = field.split(".", 2)[2]
            if state not in waits_mod.DEFAULT_DURATIONS:
                raise ValueError(f"unknown wait state: {state!r}")
            if value:
                try:
                    seconds = float(value)
                except ValueError as exc:
                    raise ValueError(f"{field} must be numeric") from exc
                if seconds < 0:
                    raise ValueError(f"{field} must be >= 0")
                wait_durations[state] = seconds
        elif field.startswith("step."):
            _, stage, key = field.split(".", 2)
            if key in {"max_cost_usd", "max_time_s"} and value:
                steps.setdefault(stage, {})[key] = (
                    float(value) if key == "max_cost_usd" else int(float(value))
                )
        elif field.startswith("stream."):
            saw_streams = True
            _, track, key = field.split(".", 2)
            if key in {"allowed_h", "allowed_usd"} and value:
                streams.setdefault(track, {})[key] = float(value)
        elif field == "window" and value:
            out["window"] = value
        elif field == "total_usd":
            out["total_usd"] = float(value) if value else None
        elif field.startswith("thresholds."):
            key = field.partition(".")[2]
            if key in THRESHOLD_KEYS and value:
                thresholds[key] = float(value)
        elif field == "node_hour_usd":
            out["node_hour_usd"] = float(value) if value else 0.0
        elif field == "pause_classes":
            out["pause_classes"] = [
                part.strip() for part in value.split(",") if part.strip()
            ]
        elif field.startswith("limit."):
            saw_limits = True
            scope = field.partition(".")[2]
            if value:
                limits[scope] = float(value)

    levels: dict[str, Any] = {}
    if factory:
        levels["factory"] = factory
    if steps:
        levels["step"] = steps
    if retest:
        levels["retest"] = retest
    if watch:
        levels["watch"] = watch
    if streams or saw_streams:
        # Both keys are required; a half-filled stream row is dropped to inherit.
        levels["stream"] = {
            track: row
            for track, row in streams.items()
            if set(row) == {"allowed_h", "allowed_usd"}
        }
    if levels:
        out["levels"] = levels
    if wait_durations:
        out["waits"] = {"durations": wait_durations}
    if thresholds:
        out["thresholds"] = thresholds
    if saw_limits:
        out["limits"] = limits
    return out
