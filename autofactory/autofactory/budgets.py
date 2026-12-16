"""One live JSON document for every budget: money brake, level rows and caps.

The document is the single home for what used to be spread over ``config.toml``
(``[budget]``, ``[omp.stages.<name>]``, ``[watch.decisions]``, ``[resolver]``),
``spend-budget.json`` and ``scheduler-limits.json``. Shape::

    {
      "version": 1, "revision": 0, "updated_at": "", "updated_by": "",
      "window": "weekly", "total_usd": null,
      "thresholds": {"warn_pct": 80.0, "pause_pct": 100.0, "stop_pct": 120.0},
      "pause_classes": ["spend", ...], "limits": {"track:support": 20.0},
      "node_hour_usd": 0.0,
      "caps": {"max_parallel_runs": 4, "stages": {}, "tracks": {}},
      "levels": {
        "factory": {"allowed_h": 12.0, "allowed_usd": 3.0,
                    "turn_usd": 5.0, "turn_time_s": 14400},
        "stream": {"support": {"allowed_h": 6.0, "allowed_usd": 2.0}},
        "step": {"authoring": {"max_cost_usd": 2.0, "max_time_s": 1800}},
        "watch": {"timeout_s": 900, "budget_usd": 0.25, "pass_budget_usd": 1.0}
      }
    }

The brake keys mirror ``spend-budget.json`` so ``spend.budget_state`` reads this
document unchanged; ``item_default_budget`` is gone because the factory row is
its one home. ``caps`` is the former ``scheduler-limits.json`` overlay. An
absent ``levels.stream`` row inherits the factory row.

Seeding: the first load of an absent file writes the document from the config
tables, the old spend file and the old limits file, audited ``budget.seeded``.
Afterwards the seeds are never consulted; ``autofactory budget reseed`` is the
only re-apply. A malformed file keeps the last good document, surfaces
``file_error`` and refuses writes.

Resolution is smallest scope first: a card's allowance is its stored pair, then
its stream row, then the factory row. A step's per-turn money and wall clock are
its step row, then its stream row, then the factory row, then the shipped
default. Every answer carries ``{value, source}``.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping

from . import limits as limits_mod
from . import spend as spend_mod
from . import waits as waits_mod
from .config import OMP_STAGE_DEFAULTS
from .models import (
    DEFAULT_ITEM_BUDGET_H,
    DEFAULT_ITEM_BUDGET_USD,
    ItemStatus,
    normalize_item_budget,
    utc_now_iso,
)
from .roles import ROLE_TRACKS

BUDGET_FILE_NAME = "budget.json"
BUDGET_VERSION = 1
TRACKS: tuple[str, ...] = tuple(ROLE_TRACKS)
# The stream a step belongs to; a streamless step skips the stream fallback.
STEP_TRACK: dict[str, str] = {
    step: track for track, steps in ROLE_TRACKS.items() for step in steps
}
WATCH_DEFAULTS: dict[str, Any] = {
    "timeout_s": 900,
    "task_timeout_s": 960,
    "budget_usd": 0.25,
    "pass_budget_usd": 1.00,
}
TERMINAL_STATUSES = frozenset({ItemStatus.DONE, ItemStatus.RETIRED})
# Origins whose pair is materialised from a level row, never an operator edit.
INHERITED_ORIGINS = frozenset({"factory", *(f"stream:{track}" for track in TRACKS)})

_BRAKE_KEYS = frozenset(
    {"window", "total_usd", "thresholds", "pause_classes", "limits", "node_hour_usd"}
)
_TOP_KEYS = _BRAKE_KEYS | {
    "version",
    "revision",
    "updated_at",
    "updated_by",
    "caps",
    "levels",
    "waits",
    "item_default_budget",
}
_FACTORY_KEYS = frozenset({"allowed_h", "allowed_usd", "turn_usd", "turn_time_s"})
_STREAM_KEYS = frozenset({"allowed_h", "allowed_usd", "turn_usd", "turn_time_s"})
_STEP_KEYS = frozenset({"max_cost_usd", "max_time_s"})
_WATCH_KEYS = frozenset(WATCH_DEFAULTS)
#: The one retest allowance: how many boot attempts a card's pin may spend.
RETEST_DEFAULT: dict[str, Any] = {"per_item": 1}
_RETEST_KEYS = frozenset(RETEST_DEFAULT)
_DEFAULT_TURN_USD = max(cost for cost, _ in OMP_STAGE_DEFAULTS.values())
_DEFAULT_TURN_TIME_S = max(seconds for _, seconds in OMP_STAGE_DEFAULTS.values())


class BudgetsError(ValueError):
    """Raised when a budget document does not validate."""


def _number(value: Any, label: str, *, strictly_positive: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BudgetsError(f"{label} must be a number")
    number = float(value)
    if number != number or number in (float("inf"), float("-inf")):
        raise BudgetsError(f"{label} must be finite")
    if strictly_positive and number <= 0.0:
        raise BudgetsError(f"{label} must be > 0")
    if not strictly_positive and number < 0.0:
        raise BudgetsError(f"{label} must be >= 0")
    return number


def _int(value: Any, label: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise BudgetsError(f"{label} must be an integer >= {minimum}")
    return value


def _keys(raw: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(str(key) for key in set(raw) - allowed)
    if unknown:
        raise BudgetsError(f"unknown {label} key(s): {', '.join(unknown)}")


def _turn_keys(raw: Mapping[str, Any], label: str) -> dict[str, Any]:
    """The optional per-turn pair; both keys or neither."""
    present = [key for key in ("turn_usd", "turn_time_s") if key in raw]
    if not present:
        return {}
    if len(present) != 2:
        raise BudgetsError(f"{label} needs both turn_usd and turn_time_s")
    return {
        "turn_usd": _number(raw["turn_usd"], f"{label}.turn_usd", strictly_positive=True),
        "turn_time_s": _int(raw["turn_time_s"], f"{label}.turn_time_s"),
    }


def _factory_row(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise BudgetsError("levels.factory must be a JSON object")
    _keys(raw, _FACTORY_KEYS, "levels.factory")
    row = {
        "allowed_h": _number(
            raw.get("allowed_h", DEFAULT_ITEM_BUDGET_H),
            "levels.factory.allowed_h",
            strictly_positive=True,
        ),
        "allowed_usd": _number(
            raw.get("allowed_usd", DEFAULT_ITEM_BUDGET_USD),
            "levels.factory.allowed_usd",
            strictly_positive=False,
        ),
        "turn_usd": _number(
            raw.get("turn_usd", _DEFAULT_TURN_USD),
            "levels.factory.turn_usd",
            strictly_positive=True,
        ),
        "turn_time_s": _int(
            raw.get("turn_time_s", _DEFAULT_TURN_TIME_S), "levels.factory.turn_time_s"
        ),
    }
    return row


def _stream_rows(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        raise BudgetsError("levels.stream must be a JSON object")
    out: dict[str, dict[str, Any]] = {}
    for name, row in raw.items():
        if not isinstance(name, str) or name not in TRACKS:
            raise BudgetsError(
                f"unknown stream {name!r}; expected one of {', '.join(TRACKS)}"
            )
        if not isinstance(row, Mapping):
            raise BudgetsError(f"levels.stream.{name} must be a JSON object")
        _keys(row, _STREAM_KEYS, f"levels.stream.{name}")
        for key in ("allowed_h", "allowed_usd"):
            if key not in row:
                raise BudgetsError(f"levels.stream.{name}.{key} is required")
        out[name] = {
            "allowed_h": _number(
                row["allowed_h"], f"levels.stream.{name}.allowed_h", strictly_positive=True
            ),
            "allowed_usd": _number(
                row["allowed_usd"], f"levels.stream.{name}.allowed_usd", strictly_positive=False
            ),
            **_turn_keys(row, f"levels.stream.{name}"),
        }
    return out


def _step_rows(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, Mapping):
        raise BudgetsError("levels.step must be a JSON object")
    out: dict[str, dict[str, Any]] = {}
    for name, row in raw.items():
        if not isinstance(name, str) or name not in OMP_STAGE_DEFAULTS:
            raise BudgetsError(
                f"unknown step {name!r}; expected one of {', '.join(OMP_STAGE_DEFAULTS)}"
            )
        if not isinstance(row, Mapping):
            raise BudgetsError(f"levels.step.{name} must be a JSON object")
        _keys(row, _STEP_KEYS, f"levels.step.{name}")
        for key in _STEP_KEYS:
            if key not in row:
                raise BudgetsError(f"levels.step.{name}.{key} is required")
        out[name] = {
            "max_cost_usd": _number(
                row["max_cost_usd"], f"levels.step.{name}.max_cost_usd", strictly_positive=True
            ),
            "max_time_s": _int(row["max_time_s"], f"levels.step.{name}.max_time_s"),
        }
    return out


def _retest_row(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise BudgetsError("levels.retest must be a JSON object")
    _keys(raw, _RETEST_KEYS, "levels.retest")
    return {
        "per_item": _int(
            raw.get("per_item", RETEST_DEFAULT["per_item"]),
            "levels.retest.per_item",
            minimum=0,
        )
    }


def _watch_row(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise BudgetsError("levels.watch must be a JSON object")
    _keys(raw, _WATCH_KEYS, "levels.watch")
    timeout_s = _int(
        raw.get("timeout_s", WATCH_DEFAULTS["timeout_s"]), "levels.watch.timeout_s"
    )
    row = {
        "timeout_s": timeout_s,
        # The scheduled row's enforced limit: the pass plus the startup margin.
        "task_timeout_s": _int(
            raw.get("task_timeout_s", timeout_s + 60),
            "levels.watch.task_timeout_s",
        ),
        "budget_usd": _number(
            raw.get("budget_usd", WATCH_DEFAULTS["budget_usd"]),
            "levels.watch.budget_usd",
            strictly_positive=True,
        ),
        "pass_budget_usd": _number(
            raw.get("pass_budget_usd", WATCH_DEFAULTS["pass_budget_usd"]),
            "levels.watch.pass_budget_usd",
            strictly_positive=True,
        ),
    }
    if row["pass_budget_usd"] < row["budget_usd"]:
        raise BudgetsError(
            "levels.watch.pass_budget_usd must be >= levels.watch.budget_usd"
        )
    if row["task_timeout_s"] < row["timeout_s"] + 60:
        raise BudgetsError(
            "levels.watch.task_timeout_s must be >= levels.watch.timeout_s + 60"
        )
    return row


def _waits_row(raw: Any) -> dict[str, Any]:
    if raw is None:
        raw = {}
    if not isinstance(raw, Mapping):
        raise BudgetsError("waits must be a JSON object")
    _keys(raw, frozenset({"durations", "explicit"}), "waits")
    durations = {
        state: min(float(seconds), float(waits_mod.CEILING_S))
        for state, seconds in waits_mod.DEFAULT_DURATIONS.items()
    }
    raw_durations = raw.get("durations", {})
    if not isinstance(raw_durations, Mapping):
        raise BudgetsError("waits.durations must be a JSON object")
    raw_explicit = raw.get("explicit", [])
    if not isinstance(raw_explicit, (list, tuple)):
        raise BudgetsError("waits.explicit must be a list")
    explicit: set[str] = set()
    for state in raw_explicit:
        name = str(state)
        if name not in waits_mod.DEFAULT_DURATIONS:
            raise BudgetsError(f"unknown wait state: {name!r}")
        explicit.add(name)
    for state, value in raw_durations.items():
        name = str(state)
        if name not in waits_mod.DEFAULT_DURATIONS:
            raise BudgetsError(f"unknown wait state: {name!r}")
        seconds = _number(
            value, f"waits.durations.{name}", strictly_positive=False
        )
        if seconds > waits_mod.CEILING_S and name not in explicit:
            # A file/default value over the ceiling is clamped; only an explicit
            # operator override (marked through the config page/API) may exceed it.
            seconds = float(waits_mod.CEILING_S)
        durations[name] = seconds
    return {"durations": durations, "explicit": sorted(explicit)}


def parse_budgets(payload: Any, *, max_cap: int = limits_mod.MAX_LIMIT) -> dict[str, Any]:
    """Validate a full document (as stored) and return its normalized form."""
    if not isinstance(payload, Mapping):
        raise BudgetsError("budget document must be a JSON object")
    unknown = sorted(str(key) for key in set(payload) - _TOP_KEYS)
    if unknown:
        raise BudgetsError(f"unknown budget key(s): {', '.join(unknown)}")
    revision = payload.get("revision", 0)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise BudgetsError("revision must be a non-negative integer")
    for key in ("updated_at", "updated_by"):
        if not isinstance(payload.get(key, ""), str):
            raise BudgetsError(f"{key} must be a string")
    brake = spend_mod.parse_budget(
        {
            **{key: payload[key] for key in payload if key in _BRAKE_KEYS},
            "version": BUDGET_VERSION,
            "revision": revision,
            "updated_at": str(payload.get("updated_at", "")),
            "updated_by": str(payload.get("updated_by", "")),
            "item_default_budget": None,
        }
    )
    for owned in ("version", "revision", "updated_at", "updated_by", "item_default_budget"):
        brake.pop(owned, None)

    raw_caps = payload.get("caps", {})
    caps = limits_mod.parse_limits(raw_caps, max_cap=max_cap)

    raw_levels = payload.get("levels", {})
    if not isinstance(raw_levels, Mapping):
        raise BudgetsError("levels must be a JSON object")
    _keys(raw_levels, frozenset({"factory", "stream", "step", "watch", "retest"}), "levels")
    factory = _factory_row(raw_levels.get("factory", {}))
    # The retired spend key is accepted as a factory alias, never stored.
    raw_item_default = payload.get("item_default_budget")
    if raw_item_default is not None:
        if not isinstance(raw_item_default, Mapping):
            raise BudgetsError("item_default_budget must be an object")
        try:
            alias = normalize_item_budget(
                raw_item_default.get("allowed_h"), raw_item_default.get("allowed_usd")
            )
        except ValueError as exc:
            raise BudgetsError(f"item_default_budget.{exc}") from exc
        if "factory" not in raw_levels:
            factory["allowed_h"] = alias["allowed_h"]
            factory["allowed_usd"] = alias["allowed_usd"]
    document = {
        "version": BUDGET_VERSION,
        "revision": revision,
        "updated_at": str(payload.get("updated_at", "")),
        "updated_by": str(payload.get("updated_by", "")),
        **brake,
        "caps": caps,
        "waits": _waits_row(payload.get("waits", {})),
        "levels": {
            "factory": factory,
            "stream": _stream_rows(raw_levels.get("stream", {})),
            "step": _step_rows(raw_levels.get("step", {})),
            "watch": _watch_row(raw_levels.get("watch", {})),
            "retest": _retest_row(raw_levels.get("retest", {})),
        },
    }
    return document


def seed_document(
    cfg: Any = None,
    state_dir: Path | str | None = None,
    *,
    max_cap: int = limits_mod.MAX_LIMIT,
) -> dict[str, Any]:
    """The first-load document: today's numbers, from every home they live in.

    ``cfg`` is the app config (``cfg.omp.stages``, ``cfg.watch.decisions``,
    ``cfg.resolver``, ``cfg.budget``); ``state_dir`` holds the two legacy files.
    A missing or malformed legacy file is simply absent: the shipped defaults
    stand in, and the old file is left untouched for a rollback.
    """
    brake = spend_mod.default_document()
    item_default: Mapping[str, Any] | None = None
    caps: dict[str, Any] = {}
    if state_dir is not None:
        spend_path = Path(state_dir) / spend_mod.SPEND_BUDGET_FILE_NAME
        try:
            brake = spend_mod.parse_budget(
                json.loads(spend_path.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            pass
        item_default = brake.get("item_default_budget")
        limits_path = Path(state_dir) / limits_mod.LIMIT_FILE_NAME
        try:
            caps = limits_mod.parse_limits(
                json.loads(limits_path.read_text(encoding="utf-8")), max_cap=max_cap
            )
        except (OSError, ValueError):
            caps = {}

    budget_cfg = getattr(cfg, "budget", None)
    if item_default is not None:
        allowed_h = float(item_default["allowed_h"])
        allowed_usd = float(item_default["allowed_usd"])
    else:
        allowed_h = float(getattr(budget_cfg, "item_allowed_h", DEFAULT_ITEM_BUDGET_H))
        allowed_usd = float(
            getattr(budget_cfg, "item_allowed_usd", DEFAULT_ITEM_BUDGET_USD)
        )

    stages = getattr(getattr(cfg, "omp", None), "stages", {}) or {}
    steps: dict[str, dict[str, Any]] = {}
    for stage, (cost, seconds) in OMP_STAGE_DEFAULTS.items():
        row = stages.get(stage)
        steps[stage] = {
            "max_cost_usd": float(getattr(row, "max_cost_usd", cost)),
            "max_time_s": int(getattr(row, "max_time_s", seconds)),
        }
    resolver_cfg = getattr(cfg, "resolver", None)
    if resolver_cfg is not None:
        # ``[resolver]`` wins over the inert ``[omp.stages.resolver*]`` keys today.
        turn = {
            "max_cost_usd": float(getattr(resolver_cfg, "turn_cost_usd", 5.0)),
            "max_time_s": int(getattr(resolver_cfg, "turn_time_s", 4 * 3600)),
        }
        steps["resolver"] = dict(turn)
        steps["resolver_review"] = dict(turn)
    decisions = getattr(getattr(cfg, "watch", None), "decisions", None)
    watch = {
        "timeout_s": int(getattr(decisions, "timeout_s", WATCH_DEFAULTS["timeout_s"])),
        "budget_usd": float(
            getattr(decisions, "budget_usd", WATCH_DEFAULTS["budget_usd"])
        ),
        "pass_budget_usd": float(
            getattr(decisions, "pass_budget_usd", WATCH_DEFAULTS["pass_budget_usd"])
        ),
    }
    # The scheduled row outlives the pass by one startup margin, so the row
    # never kills a pass that is still inside its own limit.
    watch["task_timeout_s"] = int(watch["timeout_s"]) + 60
    return parse_budgets(
        {
            **{key: brake[key] for key in _BRAKE_KEYS},
            "caps": caps,
            "levels": {
                "factory": {
                    "allowed_h": allowed_h,
                    "allowed_usd": allowed_usd,
                    "turn_usd": max(row["max_cost_usd"] for row in steps.values()),
                    "turn_time_s": max(row["max_time_s"] for row in steps.values()),
                },
                "step": steps,
                "watch": watch,
                "retest": dict(RETEST_DEFAULT),
            },
        },
        max_cap=max_cap,
    )


def _value(value: Any, source: str) -> dict[str, Any]:
    return {"value": value, "source": source}


def _factory_resolved(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    row = document["levels"]["factory"]
    return {key: _value(row[key], "factory") for key in _FACTORY_KEYS}


def _stream_resolved(
    document: Mapping[str, Any], track: str
) -> dict[str, dict[str, Any]]:
    row = (document["levels"]["stream"] or {}).get(track)
    if row is None:
        return {
            key: _value(document["levels"]["factory"][key], "factory")
            for key in ("allowed_h", "allowed_usd")
        }
    return {key: _value(row[key], f"stream:{track}") for key in ("allowed_h", "allowed_usd")}


def _step_resolved(
    document: Mapping[str, Any], stage: str
) -> dict[str, dict[str, Any]]:
    row = (document["levels"]["step"] or {}).get(stage)
    if row is not None:
        return {
            "max_cost_usd": _value(row["max_cost_usd"], f"step:{stage}"),
            "max_time_s": _value(row["max_time_s"], f"step:{stage}"),
        }
    track = STEP_TRACK.get(stage)
    stream = (document["levels"]["stream"] or {}).get(track) if track else None
    if stream is not None and "turn_usd" in stream:
        return {
            "max_cost_usd": _value(stream["turn_usd"], f"stream:{track}"),
            "max_time_s": _value(stream["turn_time_s"], f"stream:{track}"),
        }
    factory = document["levels"]["factory"]
    shipped = OMP_STAGE_DEFAULTS.get(stage)
    if shipped is None:
        raise BudgetsError(f"unknown step {stage!r}")
    if "turn_usd" in factory:
        return {
            "max_cost_usd": _value(factory["turn_usd"], "factory"),
            "max_time_s": _value(factory["turn_time_s"], "factory"),
        }
    return {
        "max_cost_usd": _value(shipped[0], "default"),
        "max_time_s": _value(shipped[1], "default"),
    }


def _watch_resolved(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    row = document["levels"]["watch"]
    return {key: _value(row[key], "watch") for key in _WATCH_KEYS}


def _retest_resolved(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    row = document["levels"]["retest"]
    return {"per_item": _value(row["per_item"], "levels.retest.per_item")}


def _waits_resolved(
    document: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    raw = document.get("waits") if isinstance(document.get("waits"), Mapping) else {}
    stored = raw.get("durations") if isinstance(raw.get("durations"), Mapping) else {}
    explicit = {str(state) for state in (raw.get("explicit") or [])}
    out: dict[str, dict[str, Any]] = {}
    for state, default in waits_mod.DEFAULT_DURATIONS.items():
        default_value = min(float(default), float(waits_mod.CEILING_S))
        if state in explicit:
            value = stored.get(state, default_value)
            source = "override"
        else:
            value = stored.get(state, default_value)
            source = "override" if float(value) != default_value else "default"
        out[state] = _value(value, source)
    return out


def _cap_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """The cap keys whose effective document value changed in one update."""
    changed: list[str] = []
    for key in ("max_parallel_runs", "merge_repair", "merge_lane_cap"):
        if before.get(key) != after.get(key):
            changed.append(key)
    for group in ("stages", "tracks"):
        old = before.get(group) if isinstance(before.get(group), Mapping) else {}
        new = after.get(group) if isinstance(after.get(group), Mapping) else {}
        for key in sorted(set(old) | set(new)):
            if old.get(key) != new.get(key):
                changed.append(f"{group}.{key}")
    return changed


def _resolved(document: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "factory": _factory_resolved(document),
        "stream": {track: _stream_resolved(document, track) for track in TRACKS},
        "step": {
            stage: _step_resolved(document, stage) for stage in OMP_STAGE_DEFAULTS
        },
        "watch": _watch_resolved(document),
        "retest": _retest_resolved(document),
        "waits": _waits_resolved(document),
    }


class BudgetStore:
    """One resolution point: the last good budget document on disk.

    Mirrors ``RolesStore``: mtime/size guarded, atomic ``tmp`` + ``os.replace``
    writes, and a malformed file keeps the last good document and refuses
    writes. Unlike the roles store it seeds and writes on the first load,
    because it is the only runtime read.
    """

    def __init__(
        self,
        path: Path | None,
        *,
        cfg: Any = None,
        state_dir: Path | str | None = None,
        max_cap: int = limits_mod.MAX_LIMIT,
        clock: Any = time.time,
        audit: Callable[[str, dict[str, Any]], None] | None = None,
        on_write: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._cfg = cfg
        self._state_dir = Path(state_dir) if state_dir is not None else (
            self._path.parent if self._path is not None else None
        )
        self._max_cap = max(1, int(max_cap))
        self._clock = clock
        self._audit = audit
        self._on_write = on_write
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._absent = False
        self._document: dict[str, Any] = {}
        self._file_error: str | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def has_audit(self) -> bool:
        """Whether this store's audit callback records updates itself."""
        return self._audit is not None

    def file_error(self) -> str | None:
        with self._lock:
            self._reload_locked()
            return self._file_error

    def document(self) -> dict[str, Any]:
        """The last good document; callers must treat it as read-only."""
        with self._lock:
            self._reload_locked()
            return json.loads(json.dumps(self._document))

    def revision(self) -> int:
        with self._lock:
            self._reload_locked()
            return int(self._document.get("revision") or 0)

    def caps(self) -> dict[str, Any]:
        """The concurrency overlay (the former ``scheduler-limits.json``)."""
        with self._lock:
            self._reload_locked()
            return dict(self._document.get("caps") or {})

    # ---- resolution ----
    def resolve(
        self,
        scope: str,
        name: str = "",
        *,
        budget: Mapping[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """``{key: {value, source}}`` for one card, stream, step, watch row or factory."""
        if scope == "card":
            return self.resolve_card(name, budget)
        if scope == "stream":
            return self.resolve_stream(name)
        if scope == "step":
            return self.resolve_step(name)
        if scope == "watch":
            return self.resolve_watch()
        if scope == "factory":
            return self.resolve_factory()
        raise BudgetsError(f"unknown budget scope {scope!r}")

    def resolve_factory(self) -> dict[str, dict[str, Any]]:
        return _factory_resolved(self.document())

    def resolve_stream(self, track: str) -> dict[str, dict[str, Any]]:
        """A stream's allowance: its own row, else the factory row."""
        return _stream_resolved(self.document(), track)

    def resolve_card(
        self, track: str, budget: Mapping[str, Any] | None = None
    ) -> dict[str, dict[str, Any]]:
        """A card's allowance: its stored pair, else its stream, else the factory."""
        document = self.document()
        stored = budget if isinstance(budget, Mapping) else {}
        inherited = _stream_resolved(document, track)
        out: dict[str, dict[str, Any]] = {}
        for key in ("allowed_h", "allowed_usd"):
            raw = stored.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                origin = str(stored.get("origin") or "card")
                out[key] = _value(
                    float(raw), origin if origin in INHERITED_ORIGINS else "card"
                )
            else:
                out[key] = inherited[key]
        return out

    def card_default(self, track: str) -> dict[str, Any]:
        """The pair a new card of ``track`` inherits, with its origin."""
        resolved = _stream_resolved(self.document(), track)
        return {
            "origin": resolved["allowed_h"]["source"],
            "allowed_h": resolved["allowed_h"]["value"],
            "allowed_usd": resolved["allowed_usd"]["value"],
        }

    def resolve_step(self, stage: str) -> dict[str, dict[str, Any]]:
        """A step's per-turn money and wall clock, smallest scope first."""
        return _step_resolved(self.document(), stage)

    def resolve_watch(self) -> dict[str, dict[str, Any]]:
        return _watch_resolved(self.document())

    def retest_allowance(self) -> dict[str, Any]:
        """``{value, source}`` for ``levels.retest.per_item``: the only read of it."""
        return _retest_resolved(self.document())["per_item"]

    def wait_durations(self) -> dict[str, float]:
        """The live per-state wait deadlines resolved from this document."""
        return waits_mod.durations_from_document(self.document())

    def resolved(self) -> dict[str, Any]:
        return _resolved(self.document())

    def report(self) -> dict[str, Any]:
        """``{file, file_error, document, resolved, caps}`` for every surface."""
        with self._lock:
            self._reload_locked()
            document = json.loads(json.dumps(self._document))
            file_error = self._file_error
        return {
            "file": str(self._path) if self._path is not None else None,
            "file_error": file_error,
            "document": document,
            "resolved": _resolved(document),
            "caps": document["caps"],
        }

    # ---- writes ----
    def write(self, payload: Any, actor: str = "operator") -> dict[str, Any]:
        """Validate, write atomically (tmp + os.replace), and apply immediately."""
        if self._path is None:
            raise BudgetsError("budget file is not configured")
        with self._lock:
            self._reload_locked()
            self._refuse_malformed_locked()
            base = self._document
            merged = {
                **{key: payload[key] for key in payload if key in _TOP_KEYS},
                "revision": int(base.get("revision") or 0) + 1,
                "updated_at": utc_now_iso(),
                "updated_by": str(actor or ""),
            }
            document = parse_budgets(merged, max_cap=self._max_cap)
            self._persist_locked(document)
            applied = json.loads(json.dumps(self._document))
        self._notify_write(applied)
        return applied

    def update(self, payload: Any, actor: str = "operator") -> dict[str, Any]:
        """Merge one operator edit onto the document, persist it, and apply it now."""
        if self._path is None:
            raise BudgetsError("budget file is not configured")
        if not isinstance(payload, Mapping):
            raise BudgetsError("budget update must be a JSON object")
        with self._lock:
            self._reload_locked()
            self._refuse_malformed_locked()
            before_caps = dict(self._document.get("caps") or {})
            merged = self._merge(self._document, payload)
            merged["revision"] = int(self._document.get("revision") or 0) + 1
            merged["updated_at"] = utc_now_iso()
            merged["updated_by"] = str(actor or "")
            document = parse_budgets(merged, max_cap=self._max_cap)
            self._persist_locked(document)
            applied = json.loads(json.dumps(self._document))
        self._audit_event(
            "budget.updated",
            {
                "actor": str(actor or ""),
                "revision": int(applied.get("revision") or 0),
                "updated_at": str(applied.get("updated_at") or ""),
                "changed_caps": _cap_changes(
                    before_caps, applied.get("caps") or {}
                ),
            },
        )
        self._notify_write(applied)
        return applied

    def _refuse_malformed_locked(self) -> None:
        if self._file_error:
            raise BudgetsError(
                f"{self._path.name} is malformed ({self._file_error}); "
                "fix or remove it before changing the budget"
            )

    @staticmethod
    def _merge(base: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        """Partial edits merge by section; ``stream`` is replaced so rows can be dropped."""
        merged = json.loads(json.dumps(base))
        unknown = sorted(
            str(key)
            for key in set(payload) - (_TOP_KEYS - {"version", "revision", "updated_at", "updated_by"})
        )
        if unknown:
            raise BudgetsError(f"unknown budget key(s): {', '.join(unknown)}")
        for key in _BRAKE_KEYS:
            if key not in payload:
                continue
            if key == "thresholds" and isinstance(payload[key], Mapping):
                merged["thresholds"] = {**merged["thresholds"], **payload[key]}
            else:
                merged[key] = payload[key]
        if "caps" in payload:
            merged["caps"] = payload["caps"]
        if "waits" in payload:
            raw_waits = payload["waits"]
            if not isinstance(raw_waits, Mapping):
                raise BudgetsError("waits must be a JSON object")
            current = merged.get("waits") if isinstance(merged.get("waits"), Mapping) else {}
            durations = dict(current.get("durations") or {})
            explicit = {str(state) for state in (current.get("explicit") or [])}
            raw_durations = raw_waits.get("durations") or {}
            if not isinstance(raw_durations, Mapping):
                raise BudgetsError("waits.durations must be a JSON object")
            for state, value in raw_durations.items():
                name = str(state)
                durations[name] = value
                # Every value written through the API/config page is an
                # explicit operator override, so a >72 h value is honored.
                explicit.add(name)
            for state in raw_waits.get("explicit") or []:
                explicit.add(str(state))
            merged["waits"] = {
                "durations": durations,
                "explicit": sorted(explicit),
            }
        if "item_default_budget" in payload:
            merged["item_default_budget"] = payload["item_default_budget"]
        levels = payload.get("levels") or {}
        if not isinstance(levels, Mapping):
            raise BudgetsError("levels must be a JSON object")
        if "factory" in levels:
            merged["levels"]["factory"] = {
                **merged["levels"]["factory"],
                **levels["factory"],
            }
        if "watch" in levels:
            merged["levels"]["watch"] = {
                **merged["levels"]["watch"],
                **levels["watch"],
            }
        if "retest" in levels:
            merged["levels"]["retest"] = {
                **merged["levels"]["retest"],
                **levels["retest"],
            }
        if "step" in levels:
            steps = merged["levels"]["step"]
            for stage, row in (levels["step"] or {}).items():
                steps[stage] = {**steps.get(stage, {}), **row}
        if "stream" in levels:
            merged["levels"]["stream"] = levels["stream"]
        return merged

    def _notify_write(self, document: dict[str, Any]) -> None:
        """Run the push-down; the write stands even when the cascade fails.

        A failure is logged and audited ``budget.pushdown_failed`` and left for
        the next tick: the caller's revision pointer only moves after a
        successful push-down, so the retry is not lost.
        """
        if self._on_write is None:
            return
        try:
            self._on_write(document)
        except Exception as exc:  # noqa: BLE001 - the operator's write is valid
            detail = f"{type(exc).__name__}: {exc}"[:500]
            logging.getLogger(__name__).exception(
                "budget push-down failed at revision %s", document.get("revision")
            )
            self._audit_event(
                "budget.pushdown_failed",
                {"revision": document.get("revision"), "error": detail},
            )

    def _persist_locked(self, document: dict[str, Any]) -> None:
        assert self._path is not None
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self._path)
        self._signature = None
        self._absent = False
        self._reload_locked()

    def _seed(self) -> dict[str, Any]:
        return seed_document(self._cfg, self._state_dir, max_cap=self._max_cap)

    def _audit_event(self, event: str, payload: dict[str, Any]) -> None:
        if self._audit is None:
            return
        try:
            self._audit(event, payload)
        except Exception:  # noqa: BLE001 - the audit must never block the read
            pass

    def _reload_locked(self) -> None:
        if self._path is None:
            if not self._document:
                self._document = self._seed()
            return
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            if self._absent:
                return
            self._absent = True
            self._signature = None
            self._document = self._seed()
            self._file_error = None
            try:
                self._persist_locked(self._document)
            except OSError as exc:
                self._file_error = f"cannot write {self._path}: {exc}"
                return
            self._audit_event(
                "budget.seeded", {"file": str(self._path), "revision": 0}
            )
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
            document = parse_budgets(data, max_cap=self._max_cap)
        except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            # Keep the last good document and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._document = document
        self._file_error = None


def apply_levels(db: Any, store: BudgetStore, *, actor: str = "runtime") -> dict[str, int]:
    """Re-materialise every inherited card from its level row.

    Only cards whose origin is ``factory`` or ``stream:<track>`` move; an
    operator-edited card (``origin: card``) is never rewritten. Only changed
    pairs are written, through ``db.set_item_budget``.
    """
    changed = unchanged = skipped = 0
    for item in db.list_items(include_dismissed=True):
        if item.status in TERMINAL_STATUSES:
            skipped += 1
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        budget = spec.get("budget") if isinstance(spec.get("budget"), dict) else {}
        origin = str(budget.get("origin") or "")
        if origin not in INHERITED_ORIGINS:
            skipped += 1
            continue
        resolved = store.resolve_card(item.track.value, None)
        pair = {
            "allowed_h": float(resolved["allowed_h"]["value"]),
            "allowed_usd": float(resolved["allowed_usd"]["value"]),
        }
        source = str(resolved["allowed_h"]["source"])
        before = {
            "allowed_h": budget.get("allowed_h"),
            "allowed_usd": budget.get("allowed_usd"),
            "origin": origin,
        }
        if pair == {
            "allowed_h": float(budget.get("allowed_h") or 0.0),
            "allowed_usd": float(budget.get("allowed_usd") or 0.0),
        } and source == origin:
            unchanged += 1
            continue
        db.set_item_budget(
            item.id,
            **pair,
            origin=source,
            actor=actor,
            note=f"inherited from {source}",
        )
        db.append_event(
            "item",
            item.id,
            "item.budget_inherited",
            actor=actor,
            payload={"before": before, "after": {**pair, "origin": source}},
        )
        changed += 1
    return {"changed": changed, "unchanged": unchanged, "skipped": skipped}


def migrate_cards(db: Any, store: BudgetStore, *, actor: str = "runtime") -> dict[str, int]:
    """One pass: copied-in defaults become inherited cards; operator edits pin."""
    return db.migrate_item_budgets(
        lambda track: store.card_default(track), actor=actor
    )
