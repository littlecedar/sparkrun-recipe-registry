"""The live stage-policy store: one document, one authority, three edit surfaces.

``<state_dir>/stage-policies.json`` holds the two tick-driven discovery stages
(``intake_new`` and ``intake_repin``); the scout keeps its scheduled-task row.
The store mirrors ``RolesStore``: an mtime/size guard, atomic tmp +
``os.replace``, and a malformed file keeps the last good document and refuses
writes until it is repaired. Every successful write is audited by the caller's
``audit`` hook as ``stage_policies.updated``.

The autonomy class seeds ``intake_repin.enabled`` once, when the file is first
created (``ensure_seed``); afterwards the class is audit-only and this file is
what the scheduler, the API and every surface read.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Mapping

from .trackpolicy import (
    STAGES,
    TrackPolicies,
    parse_policies,
    policy_document,
)

STAGE_POLICY_FILE_NAME = "stage-policies.json"
STAGE_POLICY_MARKER_FILE_NAME = "stage-policies.migrated.json"
STAGE_POLICY_EVENT = "stage_policies.updated"

AuditHook = Callable[[str, str, Mapping[str, Any]], None]


class StagePolicyError(ValueError):
    """A refused policy document or store write."""


class StagePolicyStore:
    """The live policy pair over the code defaults, reloaded on file change."""

    def __init__(
        self,
        path: Path | None,
        *,
        defaults: TrackPolicies | None = None,
        audit: AuditHook | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path) if path is not None else None
        self._defaults = defaults or TrackPolicies()
        self._audit = audit
        self._clock = clock
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._absent = False
        self._document: dict[str, dict[str, Any]] = {}
        self._file_error: str | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def file_error(self) -> str | None:
        with self._lock:
            self._reload_locked()
            return self._file_error

    def policies(self) -> TrackPolicies:
        with self._lock:
            self._reload_locked()
            try:
                return parse_policies(self._document, self._defaults)
            except ValueError as exc:  # a partial file is surfaced, never applied
                self._file_error = f"{self._path.name if self._path else 'store'}: {exc}"
                return parse_policies({}, self._defaults)

    def report(self) -> dict[str, Any]:
        with self._lock:
            self._reload_locked()
            file_error = self._file_error
            try:
                policies = parse_policies(self._document, self._defaults)
            except ValueError as exc:
                file_error = f"{self._path.name if self._path else 'store'}: {exc}"
                policies = parse_policies({}, self._defaults)
        return {
            "file": str(self._path) if self._path is not None else None,
            "file_error": file_error,
            "policies": policy_document(policies),
            "defaults": policy_document(self._defaults),
        }

    def ensure_seed(
        self, document: Mapping[str, Any] | None = None, *, actor: str = "startup"
    ) -> bool:
        """Write the first document once; True when this call created the file."""
        if self._path is None:
            return False
        with self._lock:
            self._reload_locked()
            if not self._absent:
                return False
            policies = parse_policies(document or {}, self._defaults)
            self._write_locked(policy_document(policies))
            self._audit_locked(STAGE_POLICY_EVENT, actor, {"seeded": True, "after": policy_document(policies)})
            return True

    def write(self, document: Mapping[str, Any], *, actor: str = "operator") -> dict[str, Any]:
        """Merge a partial per-stage document, validate, write atomically, apply."""
        if self._path is None:
            raise StagePolicyError("the stage-policy store is not configured")
        with self._lock:
            self._reload_locked()
            if self._file_error:
                raise StagePolicyError(
                    f"the policy file is malformed and was left unchanged: {self._file_error}"
                )
            before = policy_document(parse_policies(self._document, self._defaults))
            partial = dict(document or {})
            # Validate the stage names before merging, so a typo is refused whole.
            parse_policies(partial, self._defaults)
            # A partial document merges onto what is already stored, not onto the
            # defaults, or one surface's edit would silently reset the other stage.
            merged = parse_policies(
                {stage: {**before[stage], **dict(partial.get(stage) or {})} for stage in STAGES},
                self._defaults,
            )
            after = policy_document(merged)
            self._write_locked(after)
            self._audit_locked(STAGE_POLICY_EVENT, actor, {"before": before, "after": after})
        return self.report()

    # ---- internals ----
    def _write_locked(self, document: Mapping[str, Any]) -> None:
        assert self._path is not None
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self._path)
        self._signature = None
        self._absent = False
        self._document = json.loads(text)
        self._file_error = None

    def _audit_locked(
        self, event: str, actor: str, payload: Mapping[str, Any]
    ) -> None:
        if self._audit is None:
            return
        try:
            self._audit(event, actor, dict(payload))
        except Exception:  # noqa: BLE001 - the audit trail must not undo a good write
            logging.getLogger(__name__).exception("stage policy audit write failed")

    def _reload_locked(self) -> None:
        if self._path is None:
            return
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            if not self._absent:
                self._absent = True
                self._signature = None
                self._document = {}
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
            if not isinstance(data, dict):
                raise ValueError("the document must be a JSON object")
            parse_policies(data, self._defaults)
        except (OSError, ValueError) as exc:
            # Keep the last good document and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._document = data
        self._file_error = None
