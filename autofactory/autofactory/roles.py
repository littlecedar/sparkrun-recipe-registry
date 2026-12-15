"""Live per-worker model slots: ``omp-roles.json`` plus resolution.

``config.toml`` stays the hand-edited baseline. This file holds choices only,
never resolved values, and is re-read when its mtime/size changes. Resolution
order, highest first: per-step choice, work-stream default (the eight
stream-bound workers only), the screen's global default, a ``config.toml``
per-step pin or the code exception, the config default, nothing (no
``--model``, so ``omp``'s own slots apply).
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Mapping

from autofactory.config import _STAGE_MODEL_DEFAULTS

ROLE_FILE_NAME = "omp-roles.json"
CATALOG_TTL_S = 12 * 3600
# The resolver pair's conversation projection cap, in bytes. A turn is a few KB,
# so the floor keeps several turns of projection; above it the newest turns fit.
CONVERSATION_DEFAULT_MAX_BYTES = 262_144
CONVERSATION_MIN_BYTES = 16_384
CONVERSATION_MAX_BYTES = 16_777_216

# The eight stream-bound workers, then the five with no stream. The roster
# guard asserts the union equals the stage registry exactly once each, so a
# worker added later fails a test instead of silently falling off the page.
ROLE_TRACKS: dict[str, tuple[str, ...]] = {
    "production": ("discovery", "fit", "preprod", "inclusion"),
    "support": ("backlog", "researching", "authoring", "verifying"),
}
GLOBAL_ONLY: tuple[str, ...] = (
    "troubleshooting",
    "updates",
    "watch",
    "resolver",
    "resolver_review",
    "discovery_review",
    "discovery_screen_review",
)
ROLE_STAGES: tuple[str, ...] = tuple(
    [step for steps in ROLE_TRACKS.values() for step in steps] + list(GLOBAL_ONLY)
)
_TRACK_OF: dict[str, str] = {
    step: name for name, steps in ROLE_TRACKS.items() for step in steps
}
_TOP_KEYS = frozenset({"default", "track", "stage", "conversation_max_bytes"})


class RolesError(ValueError):
    """Raised when a roles document does not validate."""


@dataclass(frozen=True)
class ResolvedRole:
    model: str
    source: str


def _slot(value: Any, label: str, slots: set[str] | None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RolesError(f"{label} must be a non-empty slot name")
    text = value.strip()
    if slots is not None and text not in slots:
        raise RolesError(
            f"{label} names unknown slot {text!r}; expected one of "
            f"{', '.join(sorted(slots))}"
        )
    return text


def _max_bytes(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RolesError("roles.conversation_max_bytes must be an integer")
    if not CONVERSATION_MIN_BYTES <= value <= CONVERSATION_MAX_BYTES:
        raise RolesError(
            "roles.conversation_max_bytes must be between "
            f"{CONVERSATION_MIN_BYTES} and {CONVERSATION_MAX_BYTES} bytes"
        )
    return value


def parse_roles(payload: Any, *, slots: set[str] | None = None) -> dict[str, Any]:
    """Validate a roles document; ``slots`` enables the catalog membership check."""
    if not isinstance(payload, Mapping):
        raise RolesError("roles must be a JSON object")
    unknown = set(payload) - _TOP_KEYS
    if unknown:
        raise RolesError(f"unknown roles key(s): {', '.join(sorted(map(str, unknown)))}")
    out: dict[str, Any] = {}
    if "default" in payload:
        out["default"] = _slot(payload["default"], "default", slots)
    if "conversation_max_bytes" in payload:
        out["conversation_max_bytes"] = _max_bytes(payload["conversation_max_bytes"])
    for key, allowed, label in (
        ("track", tuple(ROLE_TRACKS), "stream"),
        ("stage", ROLE_STAGES, "step"),
    ):
        if key not in payload:
            continue
        raw = payload[key]
        if not isinstance(raw, Mapping):
            raise RolesError(f"roles.{key} must be a JSON object")
        section: dict[str, str] = {}
        for name, value in raw.items():
            if not isinstance(name, str) or name not in allowed:
                raise RolesError(
                    f"unknown role {label} {name!r}; expected one of "
                    f"{', '.join(allowed)}"
                )
            section[name] = _slot(value, f"roles.{key}.{name}", slots)
        if section:
            out[key] = section
    return out


def resolve_roles(choices: Mapping[str, Any], omp: Any = None) -> dict[str, ResolvedRole]:
    """Resolve every worker's slot under the six-layer order."""
    stages = getattr(omp, "stages", None) or {}
    configured = set(getattr(omp, "configured_models", ()) or ())
    config_default = str(getattr(omp, "default_model", "") or "").strip()
    file_stage = choices.get("stage") or {}
    file_track = choices.get("track") or {}
    file_default = str(choices.get("default") or "")
    resolved: dict[str, ResolvedRole] = {}
    for stage in ROLE_STAGES:
        if stage in file_stage:
            resolved[stage] = ResolvedRole(file_stage[stage], "stage")
            continue
        track = _TRACK_OF.get(stage)
        if track is not None and track in file_track:
            resolved[stage] = ResolvedRole(file_track[track], "track")
            continue
        # Independence is a separate agent session, not a separate model, so
        # the reviewer inherits the global default like every other step.
        if file_default:
            resolved[stage] = ResolvedRole(file_default, "default")
            continue
        if stage in configured or stage in _STAGE_MODEL_DEFAULTS:
            budget = stages.get(stage)
            model = str(
                getattr(budget, "model", "")
                or _STAGE_MODEL_DEFAULTS.get(stage, "")
            )
            resolved[stage] = ResolvedRole(model, "config")
            continue
        if config_default:
            resolved[stage] = ResolvedRole(config_default, "config_default")
            continue
        resolved[stage] = ResolvedRole("", "none")
    return resolved


def _iso(epoch: float | None) -> str:
    return "" if epoch is None else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


class RolesStore:
    """One resolution point: live file choices over the config baseline.

    A malformed file keeps the last good choices and is surfaced in
    ``file_error``; it is never applied and never fatal.
    """

    def __init__(
        self,
        path: Path | None,
        *,
        omp: Any = None,
        catalog_ttl_s: float = CATALOG_TTL_S,
        clock: Any = time.time,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._omp = omp
        self._catalog_ttl_s = float(catalog_ttl_s)
        self._clock = clock
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._absent = False
        self._choices: dict[str, Any] = {}
        self._file_error: str | None = None
        self._catalog: dict[str, Any] = {
            "slots": [],
            "fetched_at": "",
            "fetched_epoch": None,
            "error": None,
        }

    @property
    def path(self) -> Path | None:
        return self._path

    def file_error(self) -> str | None:
        with self._lock:
            self._reload_locked()
            return self._file_error

    def _copy_choices(self) -> dict[str, Any]:
        return {
            key: dict(value) if isinstance(value, Mapping) else value
            for key, value in self._choices.items()
        }

    def choices(self) -> dict[str, Any]:
        with self._lock:
            self._reload_locked()
            return self._copy_choices()

    def resolve(self) -> dict[str, ResolvedRole]:
        return resolve_roles(self.choices(), self._omp)

    def resolve_stage(self, stage: str) -> ResolvedRole:
        return self.resolve().get(stage) or ResolvedRole("", "none")

    def conversation_max_bytes(self) -> int:
        """The stored projection cap, else the shipped default."""
        with self._lock:
            self._reload_locked()
            return int(
                self._choices.get("conversation_max_bytes")
                or CONVERSATION_DEFAULT_MAX_BYTES
            )

    def catalog(self) -> dict[str, Any]:
        with self._lock:
            fetched = self._catalog["fetched_epoch"]
            return {
                "slots": [dict(slot) for slot in self._catalog["slots"]],
                "fetched_at": self._catalog["fetched_at"],
                "stale": fetched is None
                or self._clock() - float(fetched) > self._catalog_ttl_s,
                "error": self._catalog["error"],
            }

    def refresh_catalog(self) -> dict[str, Any]:
        """Query ``omp config get modelRoles --json`` once and cache the slots."""
        binary = str(getattr(self._omp, "binary", "") or "omp")
        slots: list[dict[str, str]] = []
        error: str | None = None
        try:
            proc = subprocess.run(
                [binary, "config", "get", "modelRoles", "--json"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()[:200]
                raise RolesError(detail or f"omp exited {proc.returncode}")
            payload = json.loads(proc.stdout)
            value = payload.get("value") if isinstance(payload, Mapping) else None
            if not isinstance(value, Mapping) or not value:
                raise RolesError("omp returned no modelRoles table")
            slots = [
                {"slot": f"@{name}", "model": str(model)}
                for name, model in sorted(value.items())
            ]
        except Exception as exc:  # noqa: BLE001 - surfaced, never fatal
            error = f"{type(exc).__name__}: {exc}"
        with self._lock:
            if slots:
                self._catalog = {
                    "slots": slots,
                    "fetched_at": _iso(self._clock()),
                    "fetched_epoch": self._clock(),
                    "error": None,
                }
            else:
                self._catalog["error"] = error or "omp returned no modelRoles table"
        return self.catalog()

    def _catalog_slots(self) -> set[str] | None:
        with self._lock:
            slots = {slot["slot"] for slot in self._catalog["slots"]}
        return slots or None

    def report(self) -> dict[str, Any]:
        with self._lock:
            self._reload_locked()
            choices = self._copy_choices()
            file_error = self._file_error
        resolved = resolve_roles(choices, self._omp)
        file_track = choices.get("track") or {}
        return {
            "file": str(self._path) if self._path is not None else None,
            "file_error": file_error,
            "choices": choices,
            "conversation_max_bytes": int(
                choices.get("conversation_max_bytes") or CONVERSATION_DEFAULT_MAX_BYTES
            ),
            "tracks": {
                name: {"steps": list(steps), "slot": file_track.get(name, "")}
                for name, steps in ROLE_TRACKS.items()
            },
            "stages": {
                stage: {"slot": role.model, "source": role.source}
                for stage, role in resolved.items()
            },
            "catalog": self.catalog(),
        }

    def write(self, payload: Any) -> dict[str, Any]:
        """Validate, write atomically (tmp + os.replace), and apply immediately."""
        if self._path is None:
            raise RolesError("roles file is not configured")
        choices = parse_roles(payload, slots=self._catalog_slots())
        text = json.dumps(choices, indent=2, sort_keys=True) + "\n"
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._path)
            self._signature = None
            self._absent = False
            self._reload_locked()
        return self.report()

    def _reload_locked(self) -> None:
        if self._path is None:
            return
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            if not self._absent:
                self._absent = True
                self._signature = None
                self._choices = {}
                self._file_error = None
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
            choices = parse_roles(data)
        except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            # Keep the last good choices and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._choices = choices
        self._file_error = None
