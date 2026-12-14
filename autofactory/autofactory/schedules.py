"""The operator's schedule document: ``<config_dir>/schedules.toml``.

One table per task, keys ``enabled``, ``interval_s`` and ``at_hour``. It sits
above ``config.toml`` in the three-layer schedule authority (seed ->
``config.toml`` -> this file), so a deploy restores the operator's schedule and
a hand edit of the database row is replaced on the next start. Writes are
atomic and audited; a malformed file is refused rather than overwritten.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import tomllib
from typing import Any, Iterable, Mapping

FILE_NAME = "schedules.toml"
HOUR_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
KEYS = ("enabled", "interval_s", "at_hour")


class ScheduleError(ValueError):
    """A schedule document or value that cannot be applied."""


@dataclass(frozen=True)
class TaskSchedule:
    """One task's schedule layer; ``None`` means "not set at this layer"."""

    enabled: bool | None = None
    interval_s: int | None = None
    at_hour: str | None = None


def schedules_path(config_dir: Path | str) -> Path:
    return Path(config_dir) / FILE_NAME


def parse_hour(value: Any) -> str:
    """``HH:MM`` in 24-hour local time; anything else is refused."""
    text = str(value or "").strip()
    if not HOUR_RE.match(text):
        raise ScheduleError(f"at_hour must be HH:MM (00:00-23:59), got {text!r}")
    return text


def hour_minutes(value: str) -> tuple[int, int]:
    hours, minutes = parse_hour(value).split(":", 1)
    return int(hours), int(minutes)


def _parse_table(name: str, table: Mapping[str, Any]) -> TaskSchedule:
    if not isinstance(table, Mapping):
        raise ScheduleError(f"schedules.toml [{name}] must be a table")
    unknown = sorted(set(table) - set(KEYS))
    if unknown:
        raise ScheduleError(f"schedules.toml [{name}] has unknown key(s): {', '.join(unknown)}")
    enabled = table.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ScheduleError(f"schedules.toml [{name}].enabled must be true or false")
    interval = table.get("interval_s")
    if interval is not None:
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 60:
            raise ScheduleError(f"schedules.toml [{name}].interval_s must be an integer >= 60")
    at_hour = table.get("at_hour")
    if at_hour is not None:
        parse_hour(at_hour)
    if interval is not None and at_hour is not None:
        raise ScheduleError(
            f"schedules.toml [{name}] carries both interval_s and at_hour; pick one"
        )
    return TaskSchedule(
        enabled=enabled, interval_s=interval, at_hour=at_hour
    )


def parse_layer(
    table: Mapping[str, Any], *, known: Iterable[str] | None = None, label: str = "scheduler.tasks"
) -> dict[str, TaskSchedule]:
    """One task table layer (the TOML sub-table), validated; unknown names refused."""
    allowed = None if known is None else set(known)
    document: dict[str, TaskSchedule] = {}
    for name, entry in table.items():
        if allowed is not None and name not in allowed:
            raise ScheduleError(f"{label} names unknown task {name!r}")
        document[str(name)] = _parse_table(str(name), entry)
    return document


def read_document(path: Path, *, known: Iterable[str] | None = None) -> dict[str, TaskSchedule]:
    """The parsed document; a missing file is empty, a malformed one is refused."""
    target = Path(path)
    if not target.exists():
        return {}
    try:
        payload = tomllib.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ScheduleError(f"{target}: unreadable ({exc})") from exc
    return parse_layer(payload, known=known, label=str(target))


def merge(layers: Iterable[Mapping[str, TaskSchedule]]) -> dict[str, TaskSchedule]:
    """Lowest layer first; a layer setting one mode clears the other's stale value."""
    merged: dict[str, TaskSchedule] = {}
    for layer in layers:
        for name, schedule in layer.items():
            prior = merged.get(name, TaskSchedule())
            interval_s = prior.interval_s
            at_hour = prior.at_hour
            if schedule.at_hour is not None:
                interval_s, at_hour = None, schedule.at_hour
            if schedule.interval_s is not None:
                interval_s, at_hour = schedule.interval_s, None
            merged[name] = TaskSchedule(
                enabled=prior.enabled if schedule.enabled is None else schedule.enabled,
                interval_s=interval_s,
                at_hour=at_hour,
            )
    return merged


def _render(document: Mapping[str, TaskSchedule]) -> str:
    lines: list[str] = []
    for name in sorted(document):
        schedule = document[name]
        lines.append(f"[{name}]")
        if schedule.enabled is not None:
            lines.append(f"enabled = {'true' if schedule.enabled else 'false'}")
        if schedule.interval_s is not None:
            lines.append(f"interval_s = {int(schedule.interval_s)}")
        if schedule.at_hour is not None:
            lines.append(f'at_hour = "{schedule.at_hour}"')
        lines.append("")
    return "\n".join(lines)


def write_schedule(
    path: Path,
    name: str,
    schedule: TaskSchedule,
    *,
    db: Any | None = None,
    actor: str = "operator",
    known: Iterable[str] | None = None,
) -> dict[str, TaskSchedule]:
    """Merge one task into the document atomically, audit it, and return the document."""
    target = Path(path)
    document = read_document(target, known=known)
    clean = str(name).strip()
    if known is not None and clean not in set(known):
        raise ScheduleError(f"unknown scheduled task {clean!r}")
    document = merge([document, {clean: schedule}])
    if document[clean].interval_s is not None and document[clean].at_hour is not None:
        raise ScheduleError(f"schedules.toml [{clean}] would carry both interval_s and at_hour")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(_render(document), encoding="utf-8")
    os.replace(tmp, target)
    if db is not None:
        db.append_event(
            "scheduled_task",
            clean,
            "scheduled_task.updated",
            actor=actor,
            payload={
                "enabled": document[clean].enabled,
                "interval_s": document[clean].interval_s,
                "at_hour": document[clean].at_hour,
            },
        )
    return document
