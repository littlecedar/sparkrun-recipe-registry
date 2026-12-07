"""Live per-stage/per-track scheduler limits: config defaults + JSON overlay.

Defaults come from ``[scheduler]`` in ``config.toml``. ``scheduler-limits.json``
in the state dir overrides them (mtime/size guarded, re-read once per dispatch
tick) so an operator can change concurrency without a daemon restart. A malformed
file keeps the last good overlay and is surfaced in health, never applied and
never fatal. A cap of ``0`` is valid and fails closed: it refuses dispatch rather
than meaning unlimited.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
from typing import Any, Mapping

from autofactory.models import Stage, Track

LIMIT_FILE_NAME = "scheduler-limits.json"
# The runtime pool is sized to this ceiling, so a live global raise above it
# would mark work running that the pool could not start.
MAX_LIMIT = 32

# The stages a tick actually pulls (production pipeline + support dispatch);
# ``troubleshooting`` is an ItemStatus, not a Stage, but triage turns occupy the
# same worker pool, so it is accepted as a worker type.
DISPATCHABLE_STAGES: tuple[str, ...] = (
    Stage.FIT_ASSESSMENT.value,
    Stage.PRE_PRODUCTION.value,
    Stage.PERFORMANCE_ASSESSMENT.value,
    Stage.INCLUSION_ASSESSMENT.value,
    Stage.BACKLOG.value,
    Stage.RESEARCHING.value,
    Stage.AUTHORING.value,
    Stage.VERIFYING.value,
)
STAGE_LIMIT_KEYS: tuple[str, ...] = DISPATCHABLE_STAGES + ("troubleshooting",)
TRACK_LIMIT_KEYS: tuple[str, ...] = tuple(track.value for track in Track)

_STAGE_ALIASES: dict[str, str] = {
    "preproduction": "pre_production",
    "inclusion": "inclusion_assessment",
}
_TOP_KEYS = frozenset({"max_parallel_runs", "stages", "tracks"})


class LimitsError(ValueError):
    """Raised when a limits document does not validate."""


def _normalize_key(raw: str) -> str:
    return raw.strip().lower().replace(" ", "_").replace("-", "_")


def _cap(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LimitsError(f"{label} must be a non-negative integer")
    if value < 0:
        raise LimitsError(f"{label} must be a non-negative integer")
    if value > MAX_LIMIT:
        raise LimitsError(f"{label} must be <= {MAX_LIMIT}")
    return value


def _section(
    raw: Any,
    allowed: tuple[str, ...],
    aliases: Mapping[str, str],
    label: str,
) -> dict[str, int]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise LimitsError(f"{label}s must be a JSON object")
    out: dict[str, int] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not key.strip():
            raise LimitsError(f"{label} names must be non-empty strings")
        name = _normalize_key(key)
        name = aliases.get(name, name)
        if name not in allowed:
            raise LimitsError(
                f"unknown {label} {key!r}; expected one of {', '.join(allowed)}"
            )
        out[name] = _cap(value, f"{label}s.{name}")
    return out


def parse_limits(payload: Any) -> dict[str, Any]:
    """Validate a limits document and return its normalized overrides."""
    if not isinstance(payload, Mapping):
        raise LimitsError("limits must be a JSON object")
    unknown = set(payload) - _TOP_KEYS
    if unknown:
        raise LimitsError(f"unknown limits key(s): {', '.join(sorted(map(str, unknown)))}")
    overrides: dict[str, Any] = {}
    if "max_parallel_runs" in payload:
        overrides["max_parallel_runs"] = _cap(
            payload["max_parallel_runs"], "max_parallel_runs"
        )
    stages = _section(payload.get("stages"), STAGE_LIMIT_KEYS, _STAGE_ALIASES, "stage")
    if stages:
        overrides["stages"] = stages
    tracks = _section(payload.get("tracks"), TRACK_LIMIT_KEYS, {}, "track")
    if tracks:
        overrides["tracks"] = tracks
    return overrides


@dataclass(frozen=True)
class EffectiveLimits:
    """The caps a dispatch tick enforces; a missing stage/track key is unlimited."""

    max_parallel_runs: int
    stages: Mapping[str, int] = field(default_factory=dict)
    tracks: Mapping[str, int] = field(default_factory=dict)

    def stage_cap(self, stage: str) -> int | None:
        return self.stages.get(stage)

    def track_cap(self, track: Track | str) -> int | None:
        return self.tracks.get(Track(track).value)

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_parallel_runs": self.max_parallel_runs,
            "stages": dict(self.stages),
            "tracks": dict(self.tracks),
        }


class LimitsStore:
    """Config defaults overlaid by an optional JSON file, re-read on change."""

    def __init__(
        self,
        path: Path | None,
        *,
        default_max_parallel_runs: int,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._defaults = EffectiveLimits(
            max_parallel_runs=int(default_max_parallel_runs),
        )
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._absent = False
        self._overrides: dict[str, Any] = {}
        self._file_error: str | None = None
        self._source = "config"

    @property
    def path(self) -> Path | None:
        return self._path

    def defaults(self) -> EffectiveLimits:
        return self._defaults

    def effective(self) -> EffectiveLimits:
        with self._lock:
            return self._effective_locked()

    def file_overrides(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._overrides)

    def source(self) -> str:
        with self._lock:
            return self._source

    def file_error(self) -> str | None:
        with self._lock:
            return self._file_error

    def refresh(self) -> EffectiveLimits:
        """Re-read the file when mtime/size changed; at most once per tick."""
        with self._lock:
            self._reload_locked()
            return self._effective_locked()

    def _effective_locked(self) -> EffectiveLimits:
        stages = dict(self._defaults.stages)
        stages.update(self._overrides.get("stages", {}))
        tracks = dict(self._defaults.tracks)
        tracks.update(self._overrides.get("tracks", {}))
        return EffectiveLimits(
            max_parallel_runs=int(
                self._overrides.get(
                    "max_parallel_runs", self._defaults.max_parallel_runs
                )
            ),
            stages=stages,
            tracks=tracks,
        )

    def _reload_locked(self) -> None:
        if self._path is None:
            return
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            if not self._absent:
                self._absent = True
                self._signature = None
                self._overrides = {}
                self._file_error = None
                self._source = "config"
            return
        except OSError as exc:
            self._file_error = f"cannot stat {self._path}: {exc}"
            return
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._signature:
            return
        self._signature = signature
        self._absent = False
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            overrides = parse_limits(data)
        except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            # Keep the last good overlay and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._overrides = overrides
        self._file_error = None
        self._source = "file"

    def write(self, payload: Any) -> dict[str, Any]:
        """Validate, write atomically (tmp + os.replace), and apply immediately."""
        if self._path is None:
            raise LimitsError("scheduler limits file is not configured")
        overrides = parse_limits(payload)
        text = json.dumps(overrides, indent=2, sort_keys=True) + "\n"
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._path)
            self._signature = None
            self._absent = False
            self._reload_locked()
        return overrides