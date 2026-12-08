"""Per-gate-type owner autonomy: config defaults plus a live JSON switch file.

Routine owner gates resolve themselves as actor ``policy`` unless the operator
switches that gate type off. Defaults come from ``[gates.auto_approve]`` in
``config.toml``; ``gate-autonomy.json`` in the state dir overrides one gate type
at a time (mtime/size guarded, re-read every scheduler tick and at startup) so a
switch takes effect without a daemon restart. A missing entry means the config
default; a malformed file keeps the last good policy and is surfaced, never
silently flipped.

The same document carries the merge-lane policy: a top-level ``pr_merge``
boolean (default true) switches the scheduler's automatic merge-job queueing.
It lives here because it is one operator policy file, but it is not a gate type
and never appears in the gate map.

Decisions are fail-closed: ``post_fit``, ``license_unlock``, ``asset_acquisition``
and an owner-boundary ``failure_triage`` with an explicit ``on_approval`` action
approve, except that an ``asset_acquisition`` gate carrying a container build
stays pending: builds are manual (``runtime.make_head_asset_acquirer``), so a
support authoring turn that re-emits one cannot loop. A ``failure_triage``
gate whose owner boundary authorizes spend or outside access also stays
pending: that answer is the operator's, and auto-approving it fabricates the
answer, executes nothing and re-asks the same question each cycle. ``ship_or_retire``
approves only the ship/retire recommendation the gate itself carries. A gate
whose decision cannot be determined stays pending and records one
``gate.auto_resolve_skipped`` event. Technical/delegated gates, discovery
candidates and every type outside :data:`POLICY_GATE_TYPES` are never touched.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Mapping

from .gates import classify_gate, default_transition, rejection_transition
from .models import ConflictError, Gate, GateStatus, GateType

LOGGER = logging.getLogger(__name__)

GATE_AUTONOMY_FILE_NAME = "gate-autonomy.json"
PR_MERGE_SWITCH = "pr_merge"
PR_MERGE_DEFAULT = True
AUTONOMY_ACTOR = "policy"
# Owner-capable gate types: the owner inbox decides these; anything else is a
# technical gate the factory delegates and this resolver must never touch.
POLICY_GATE_TYPES: tuple[str, ...] = (
    GateType.POST_FIT.value,
    GateType.LICENSE_UNLOCK.value,
    GateType.SHIP_OR_RETIRE.value,
    GateType.ASSET_ACQUISITION.value,
    GateType.FAILURE_TRIAGE.value,
)
_TOP_KEYS = frozenset({"auto_approve", PR_MERGE_SWITCH})


class AutonomyError(ValueError):
    """Raised when an autonomy document does not validate."""


def default_auto_approve() -> dict[str, bool]:
    """The directive default: every owner-capable gate type auto-approves."""
    return {gate_type: True for gate_type in POLICY_GATE_TYPES}


def parse_autonomy(payload: Any) -> dict[str, bool]:
    """Validate a switch document and return only its explicit overrides."""
    if not isinstance(payload, Mapping):
        raise AutonomyError("gate autonomy document must be a JSON object")
    unknown = sorted(str(key) for key in set(payload) - _TOP_KEYS)
    if unknown:
        raise AutonomyError(f"unknown key(s) in gate autonomy: {', '.join(unknown)}")
    raw_pr_merge = payload.get(PR_MERGE_SWITCH)
    if raw_pr_merge is not None and not isinstance(raw_pr_merge, bool):
        raise AutonomyError(f"{PR_MERGE_SWITCH} must be a boolean")
    raw = payload.get("auto_approve", {})
    if not isinstance(raw, Mapping):
        raise AutonomyError("auto_approve must be an object of gate type -> boolean")
    unknown_types = sorted(str(key) for key in set(raw) - set(POLICY_GATE_TYPES))
    if unknown_types:
        raise AutonomyError(
            f"unknown gate type(s) in auto_approve: {', '.join(unknown_types)}"
        )
    overrides: dict[str, bool] = {}
    for gate_type in POLICY_GATE_TYPES:
        if gate_type not in raw:
            continue
        value = raw[gate_type]
        if not isinstance(value, bool):
            raise AutonomyError(f"auto_approve.{gate_type} must be a boolean")
        overrides[gate_type] = value
    return overrides


class AutonomyStore:
    """One resolution point: config defaults overlaid by the live switch file."""

    def __init__(self, path: Path | None, *, defaults: Mapping[str, bool] | None = None) -> None:
        self._path = Path(path) if path is not None else None
        base = default_auto_approve()
        base.update({str(k): bool(v) for k, v in (defaults or {}).items()})
        self._defaults = base
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._absent = False
        self._overrides: dict[str, bool] = {}
        self._pr_merge_override: bool | None = None
        self._file_error: str | None = None

    @property
    def path(self) -> Path | None:
        return self._path

    def defaults(self) -> dict[str, bool]:
        return dict(self._defaults)

    def file_overrides(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._overrides)

    def file_error(self) -> str | None:
        with self._lock:
            return self._file_error

    def resolve(self) -> dict[str, bool]:
        """Re-read the file when it changed and return each type's live setting."""
        with self._lock:
            self._reload_locked()
            return {
                gate_type: self._overrides.get(gate_type, self._defaults[gate_type])
                for gate_type in POLICY_GATE_TYPES
            }

    def pr_merge(self) -> bool:
        """The live merge-lane switch: auto-queue eligible factory PRs."""
        with self._lock:
            self._reload_locked()
            if self._pr_merge_override is None:
                return PR_MERGE_DEFAULT
            return self._pr_merge_override

    def report(self) -> dict[str, Any]:
        """The operator/UI surface: file, error, defaults, overrides, effective map."""
        effective = self.resolve()
        pr_merge = self.pr_merge()
        with self._lock:
            return {
                "file": str(self._path) if self._path is not None else None,
                "file_error": self._file_error,
                "defaults": dict(self._defaults),
                "file_overrides": dict(self._overrides),
                "auto_approve": effective,
                PR_MERGE_SWITCH: pr_merge,
            }

    def update(self, gate_type: str, auto_approve: bool) -> dict[str, bool]:
        """Persist one switch atomically and return the new effective map."""
        if self._path is None:
            raise AutonomyError("gate autonomy file is not configured")
        try:
            resolved = GateType(gate_type).value
        except ValueError as exc:
            raise AutonomyError(f"unknown gate type: {gate_type!r}") from exc
        if resolved not in POLICY_GATE_TYPES:
            raise AutonomyError(f"gate type {resolved!r} is not owner-decided")
        if not isinstance(auto_approve, bool):
            raise AutonomyError("auto_approve must be a boolean")
        with self._lock:
            self._reload_locked()
            self._require_writable_locked()
            overrides = dict(self._overrides)
            overrides[resolved] = auto_approve
            self._overrides = overrides
            self._write_locked()
            return {
                gate_type: self._overrides.get(gate_type, self._defaults[gate_type])
                for gate_type in POLICY_GATE_TYPES
            }

    def update_pr_merge(self, enabled: bool) -> dict[str, Any]:
        """Persist the merge-lane switch atomically and return the new report."""
        if self._path is None:
            raise AutonomyError("gate autonomy file is not configured")
        if not isinstance(enabled, bool):
            raise AutonomyError("pr_merge must be a boolean")
        with self._lock:
            self._reload_locked()
            self._require_writable_locked()
            self._pr_merge_override = enabled
            self._write_locked()
        return self.report()

    def _require_writable_locked(self) -> None:
        if self._file_error:
            raise AutonomyError(
                f"{self._path.name} is malformed ({self._file_error}); "
                "fix or remove it before changing a switch"
            )

    def _write_locked(self) -> None:
        """Write the whole validated document atomically, preserving the other switch."""
        document: dict[str, Any] = {"auto_approve": dict(self._overrides)}
        if self._pr_merge_override is not None:
            document[PR_MERGE_SWITCH] = self._pr_merge_override
        text = json.dumps(document, indent=2, sort_keys=True) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self._path)
        self._signature = None
        self._absent = False
        self._reload_locked()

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
                self._pr_merge_override = None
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
            overrides = parse_autonomy(data)
        except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            # Keep the last good policy and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._overrides = overrides
        self._pr_merge_override = data.get(PR_MERGE_SWITCH)
        self._file_error = None


def _carries_build(details: Mapping[str, Any]) -> bool:
    """A container build is a manual prerequisite (``runtime.make_head_asset_acquirer``)."""
    if details.get("needs_container_build"):
        return True
    for key in ("requirements", "items"):
        entries = details.get(key)
        if isinstance(entries, list) and any(
            isinstance(entry, Mapping)
            and str(entry.get("kind") or "").strip().lower() == "build"
            for entry in entries
        ):
            return True
    return False


# Owner answers that authorize money or outside access are the operator's to
# give. Auto-approving one fabricates the answer, executes nothing, and the
# support turn that wanted it re-emits the same card: picom-census-end-early
# history shows three such failure_triage spend gates auto-approved in 30 min
# on 2026-12-08 (gate-375a6d8f062e, gate-a2c4702dcae3, gate-19216dc76672). A
# "spend"/"external" boundary therefore stays pending whatever the gate type
# (an executable download is already approved by the asset path above; a build
# is excluded by _carries_build).
_OWNER_ANSWER_KINDS: frozenset[str] = frozenset(
    {
        "spend",
        "external",
        "external_access",
        "credentials",
        "license",
        "licence",
        "license_unlock",
    }
)
_OWNER_ANSWER_BOUNDARIES: frozenset[str] = frozenset(
    {"spend", "external", "external_access", "credentials"}
)


def _owner_answer(details: Mapping[str, Any]) -> bool:
    kind = str(details.get("decision_kind") or "").strip().lower()
    boundary = str(details.get("boundary") or "").strip().lower()
    return kind in _OWNER_ANSWER_KINDS or boundary in _OWNER_ANSWER_BOUNDARIES


def gate_decision(gate: Gate) -> tuple[GateStatus | None, dict[str, Any] | None, str]:
    """The automatic decision for one owner gate, or ``(None, None, reason)``."""
    details = gate.details if isinstance(gate.details, dict) else {}
    if gate.gate_type is GateType.ASSET_ACQUISITION and _carries_build(details):
        return (
            None,
            None,
            "asset_acquisition gate carries a container build; builds are manual",
        )
    if (
        gate.gate_type is GateType.FAILURE_TRIAGE
        and classify_gate(gate) == "owner"
        and _owner_answer(details)
    ):
        return (
            None,
            None,
            "owner spend/external answer is the operator's; never auto-approved",
        )
    if gate.gate_type in (
        GateType.POST_FIT,
        GateType.LICENSE_UNLOCK,
        GateType.ASSET_ACQUISITION,
    ):
        return GateStatus.APPROVED, None, ""
    if gate.gate_type is GateType.SHIP_OR_RETIRE:
        recommendation = str(details.get("recommendation") or "").strip().lower()
        if recommendation in {"ship", "retire"}:
            # Mirrors the operator's explicit ship/retire verb: an approved gate
            # whose recommendation the inclusion handler publishes.
            return GateStatus.APPROVED, {"recommendation": recommendation}, ""
        return (
            None,
            None,
            "ship_or_retire gate carries no ship/retire recommendation "
            f"(recommendation={recommendation or 'absent'})",
        )
    if gate.gate_type is GateType.FAILURE_TRIAGE:
        action = str(
            details.get("on_approval") or details.get("requested_action") or ""
        ).strip()
        if action:
            return GateStatus.APPROVED, None, ""
        return (
            None,
            None,
            "failure_triage owner boundary carries no explicit on_approval action",
        )
    return None, None, f"gate type {gate.gate_type.value!r} has no automatic decision"


def _record_skip(db: Any, gate: Gate, reason: str, *, actor: str) -> None:
    """Warn once per gate and reason; a stuck gate must not flood the event log."""
    existing = db.list_recent_events(
        entity_type="gate",
        entity_id=gate.id,
        event_type="gate.auto_resolve_skipped",
        limit=100,
    )
    if any(str(event.payload.get("reason") or "") == reason for event in existing):
        return
    db.append_event(
        "gate",
        gate.id,
        "gate.auto_resolve_skipped",
        actor=actor,
        payload={
            "gate_id": gate.id,
            "item_id": gate.item_id,
            "gate_type": gate.gate_type.value,
            "reason": reason,
        },
    )


def resolve_owner_gates(
    db: Any, policy: Mapping[str, bool], *, actor: str = AUTONOMY_ACTOR
) -> dict[str, Any]:
    """Resolve every pending owner gate whose type is switched on; idempotent.

    Uses ``FactoryDB.resolve_gate`` and ``gates.default_transition`` exactly as
    the manual approval route does, so item transitions and repairs match. The
    resolve CAS makes a second pass and a concurrent operator decision safe: a
    raced gate is reported, never resolved twice.
    """
    report: dict[str, Any] = {"resolved": [], "skipped": [], "raced": []}
    for gate in db.list_gates(status=GateStatus.PENDING):
        gate_type = gate.gate_type.value
        if gate_type not in POLICY_GATE_TYPES:
            continue
        if classify_gate(gate) != "owner":
            continue
        if not policy.get(gate_type, False):
            continue
        decision, extra_details, reason = gate_decision(gate)
        if decision is None:
            _record_skip(db, gate, reason, actor=actor)
            report["skipped"].append(
                {"gate_id": gate.id, "gate_type": gate_type, "reason": reason}
            )
            continue
        if decision is GateStatus.REJECTED:
            next_stage, next_status = rejection_transition(db, gate)
        else:
            next_stage, next_status = default_transition(gate.gate_type, decision)
        try:
            db.resolve_gate(
                gate.id,
                decision,
                actor=actor,
                note="auto-approved by gate autonomy policy",
                next_item_stage=next_stage,
                next_item_status=next_status,
                details=extra_details,
            )
        except ConflictError:
            # An operator (or a sibling pass) won the resolution race.
            report["raced"].append({"gate_id": gate.id, "gate_type": gate_type})
            continue
        except Exception:  # noqa: BLE001 - one bad gate must not stop the pass
            LOGGER.exception("gate autonomy could not resolve gate %s", gate.id)
            _record_skip(db, gate, "resolution failed; left pending", actor=actor)
            report["skipped"].append(
                {
                    "gate_id": gate.id,
                    "gate_type": gate_type,
                    "reason": "resolution failed; left pending",
                }
            )
            continue
        db.append_event(
            "gate",
            gate.id,
            "gate.auto_resolved",
            actor=actor,
            payload={
                "gate_id": gate.id,
                "item_id": gate.item_id,
                "gate_type": gate_type,
                "decision": decision.value,
                "policy": {"auto_approve": True, "details": extra_details or {}},
            },
        )
        report["resolved"].append(
            {
                "gate_id": gate.id,
                "item_id": gate.item_id,
                "gate_type": gate_type,
                "decision": decision.value,
            }
        )
    return report
