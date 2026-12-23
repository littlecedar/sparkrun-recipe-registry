"""Live per-stage/per-track scheduler caps: config defaults + the budget document.

Defaults come from ``[scheduler]`` in ``config.toml``. The one budget document's
``caps`` section (``budgets.py::BudgetStore``) overrides them, re-read once per
dispatch tick, so an operator can change concurrency without a daemon restart
and without a second file. ``scheduler-limits.json`` is only a one-time seed,
read when the document is first created; ``autofactory scheduler limits reseed``
is the only way to re-apply it. A malformed document keeps the last good caps
and is surfaced in health, never applied and never fatal. A cap of ``0`` is
valid and fails closed: it refuses dispatch rather than meaning unlimited, and a
zero stage cap is absolute for that stage's agent dispatch paths (neither a
forced turn nor a merge-repair exemption starts work there; the mechanical merge
and asset lanes keep their own stage-cap exemptions). The exceptions are
``merge_repair`` and ``merge_lane_cap``: absent or ``null`` means unlimited (the
shipped default), a positive integer caps starts, and ``merge_repair``'s ``0``
still stops repairs; ``merge_lane_cap`` refuses ``0`` both in config and here.
Merge dispatch is single-flight regardless, so ``merge_lane_cap`` is an upper
bound.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from autofactory.models import Stage, Track

LIMIT_FILE_NAME = "scheduler-limits.json"
# Default ceiling for callers that do not pass one (bare tests, the scheduler's
# fallback store). The daemon passes ``[scheduler] pool_capacity``, so a live
# global raise never marks work running that the pool could not start.
MAX_LIMIT = 32

# The stages a tick actually pulls (production pipeline + support dispatch);
# ``troubleshooting`` is an ItemStatus, not a Stage, but triage turns occupy the
# same worker pool, so it is accepted as a worker type.
DISPATCHABLE_STAGES: tuple[str, ...] = (
    Stage.FIT_ASSESSMENT.value,
    Stage.PRE_PRODUCTION.value,
    Stage.PERFORMANCE_ASSESSMENT.value,
    Stage.INCLUSION_ASSESSMENT.value,
    Stage.ASSET_ACQUISITION.value,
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
_TOP_KEYS = frozenset(
    {"max_parallel_runs", "merge_repair", "merge_lane_cap", "stages", "tracks"}
)


class LimitsError(ValueError):
    """Raised when a limits document does not validate."""


def _normalize_key(raw: str) -> str:
    return raw.strip().lower().replace(" ", "_").replace("-", "_")


def _cap(value: Any, label: str, max_cap: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LimitsError(f"{label} must be a non-negative integer")
    if value < 0:
        raise LimitsError(f"{label} must be a non-negative integer")
    if value > max_cap:
        raise LimitsError(f"{label} must be <= {max_cap}")
    return value


def _section(
    raw: Any,
    allowed: tuple[str, ...],
    aliases: Mapping[str, str],
    label: str,
    max_cap: int,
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
        out[name] = _cap(value, f"{label}s.{name}", max_cap)
    return out


def parse_limits(payload: Any, *, max_cap: int = MAX_LIMIT) -> dict[str, Any]:
    """Validate a limits document and return its normalized overrides."""
    if not isinstance(payload, Mapping):
        raise LimitsError("limits must be a JSON object")
    unknown = set(payload) - _TOP_KEYS
    if unknown:
        raise LimitsError(f"unknown limits key(s): {', '.join(sorted(map(str, unknown)))}")
    overrides: dict[str, Any] = {}
    if "max_parallel_runs" in payload:
        overrides["max_parallel_runs"] = _cap(
            payload["max_parallel_runs"], "max_parallel_runs", max_cap
        )
    if "merge_repair" in payload:
        raw = payload["merge_repair"]
        overrides["merge_repair"] = (
            None if raw is None else _cap(raw, "merge_repair", max_cap)
        )
    if "merge_lane_cap" in payload:
        raw = payload["merge_lane_cap"]
        if raw is None:
            overrides["merge_lane_cap"] = None
        else:
            value = _cap(raw, "merge_lane_cap", max_cap)
            if value == 0:
                # 0 has no "stop" meaning for merges; refusing beats a silent lane shutdown.
                raise LimitsError("merge_lane_cap must be >= 1")
            overrides["merge_lane_cap"] = value
    stages = _section(
        payload.get("stages"), STAGE_LIMIT_KEYS, _STAGE_ALIASES, "stage", max_cap
    )
    if stages:
        overrides["stages"] = stages
    tracks = _section(
        payload.get("tracks"), TRACK_LIMIT_KEYS, {}, "track", max_cap
    )
    if tracks:
        overrides["tracks"] = tracks
    return overrides


@dataclass(frozen=True)
class SchedulerLimits:
    """One resolved cap set; every dispatch check reads only this object.

    ``tracks`` always carries every track cap (production, support and the
    inert discovery track), so a start is gated by exactly one track lever.
    ``stages`` carries only the explicitly capped stages; a missing stage is
    unlimited within its track.
    ``merge_repair`` bounds merge-repair cards, whose work is exempt from the
    track and stage caps but not from ``global_total``: ``None`` is unlimited
    (the shipped default), ``0`` stops repair starts, a positive integer caps.
    ``merge_lane_cap`` bounds merge-job slots the same way; its ``None`` is
    unlimited and ``0`` is refused.
    """

    global_total: int
    tracks: Mapping[str, int]
    stages: Mapping[str, int] = field(default_factory=dict)
    merge_repair: int | None = None
    merge_lane_cap: int | None = None

    def track_cap(self, track: Track | str) -> int:
        return int(self.tracks[Track(track).value])

    def stage_cap(self, stage: str) -> int | None:
        return self.stages.get(stage)

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_parallel_runs": self.global_total,
            "merge_repair": self.merge_repair,
            "repair_cap": "unlimited" if self.merge_repair is None else "capped",
            "merge_lane_cap": self.merge_lane_cap,
            "merge_lane": "unlimited" if self.merge_lane_cap is None else "capped",
            "tracks": dict(self.tracks),
            "stages": dict(self.stages),
        }


class CapsView:
    """The caps section of the one budget document, over the config defaults.

    ``store`` is the live ``budgets.BudgetStore``: this view never holds a file
    of its own. ``default_support_cap`` is the legacy ``support_max_runs +
    support_overflow_runs`` pair; ``autofactory scheduler limits reseed`` writes
    it into the document, so a config edit is not a second live lever.
    """

    def __init__(
        self,
        store: Any,
        *,
        default_global_total: int,
        default_support_cap: int,
        default_merge_lane_cap: int | None = None,
        max_cap: int = MAX_LIMIT,
    ) -> None:
        self._store = store
        self._default_global_total = max(1, int(default_global_total))
        self._default_support_cap = max(0, int(default_support_cap))
        # None is unlimited; a positive integer is the config default the caps may override.
        self._default_merge_lane_cap = (
            None if default_merge_lane_cap is None else max(1, int(default_merge_lane_cap))
        )
        self._max_cap = max(1, int(max_cap))

    @property
    def path(self) -> Any:
        return self._store.path

    @property
    def max_cap(self) -> int:
        """The live ceiling: the runtime pool size the daemon was built with."""
        return self._max_cap

    def defaults(self) -> SchedulerLimits:
        """The config-derived caps, before the document's caps section."""
        return SchedulerLimits(
            global_total=self._default_global_total,
            tracks={
                "production": self._default_global_total,
                "support": self._default_support_cap,
                # Inert: no discovery-track stage is ever dispatched, so this
                # cap can never bind; it resolves like production so a card that
                # is promoted keeps the track lever it had.
                "discovery": self._default_global_total,
            },
            merge_repair=None,
            merge_lane_cap=self._default_merge_lane_cap,
        )

    def file_overrides(self) -> dict[str, Any]:
        return dict(self._store.caps())

    def source(self) -> str:
        return "file" if self._store.caps() else "config"

    def file_error(self) -> str | None:
        return self._store.file_error()

    def provenance(self) -> dict[str, Any]:
        """Who set the cap document and when; config defaults carry no actor."""
        document = self._store.document()
        overrides = document.get("caps") or {}
        return {
            "source": "budget" if overrides else "config",
            "revision": int(document.get("revision") or 0),
            "actor": str(document.get("updated_by") or ""),
            "updated_at": str(document.get("updated_at") or ""),
        }

    def disabled_caps(self, limits: SchedulerLimits | None = None) -> list[dict[str, Any]]:
        """Every effective zero cap with its source, actor and timestamp."""
        limits = limits or self.resolve()
        document = self._store.document()
        overrides = document.get("caps") or {}
        actor = str(document.get("updated_by") or "")
        updated_at = str(document.get("updated_at") or "")
        revision = int(document.get("revision") or 0)

        def entry(key: str, value: int, from_budget: bool, **extra: str) -> dict[str, Any]:
            return {
                "key": key,
                **extra,
                "value": int(value),
                "source": "budget" if from_budget else "config",
                "actor": actor if from_budget else "config",
                "updated_at": updated_at if from_budget else "",
                "revision": revision if from_budget else 0,
            }

        rows: list[dict[str, Any]] = []
        if limits.global_total == 0:
            rows.append(
                entry(
                    "max_parallel_runs",
                    0,
                    "max_parallel_runs" in overrides,
                )
            )
        if limits.merge_repair == 0:
            rows.append(entry("merge_repair", 0, "merge_repair" in overrides))
        stage_overrides = overrides.get("stages") or {}
        for key, cap in sorted(limits.stages.items()):
            if cap == 0:
                rows.append(
                    entry(
                        f"stage.{key}",
                        0,
                        key in stage_overrides,
                        stage=key,
                    )
                )
        track_overrides = overrides.get("tracks") or {}
        for key, cap in sorted(limits.tracks.items()):
            if cap == 0:
                rows.append(
                    entry(
                        f"track.{key}",
                        0,
                        key in track_overrides,
                        track=key,
                    )
                )
        return rows

    def resolve(self) -> SchedulerLimits:
        """The one cap set: the document's caps over the config defaults."""
        overrides = self._store.caps()
        global_total = int(
            overrides.get("max_parallel_runs", self._default_global_total)
        )
        track_overrides = overrides.get("tracks", {})
        return SchedulerLimits(
            global_total=global_total,
            tracks={
                "production": int(
                    track_overrides.get("production", global_total)
                ),
                "support": int(
                    track_overrides.get("support", self._default_support_cap)
                ),
                "discovery": int(
                    track_overrides.get("discovery", global_total)
                ),
            },
            stages=dict(overrides.get("stages", {})),
            merge_repair=overrides.get("merge_repair"),
            # An explicit null override is unlimited; an absent key follows config.
            merge_lane_cap=overrides.get(
                "merge_lane_cap", self._default_merge_lane_cap
            ),
        )

    def write(self, payload: Any, *, actor: str = "operator") -> dict[str, Any]:
        """Validate and merge the caps into the budget document; applies immediately."""
        overrides = parse_limits(payload, max_cap=self._max_cap)
        self._store.update({"caps": overrides}, actor=actor)
        return overrides
