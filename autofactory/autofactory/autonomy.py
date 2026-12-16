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
approve. Downloads and container builds are executable, so an
``asset_acquisition`` gate carrying them auto-approves under the asset switch;
an asset gate asking for external access, credentials or a license stays
pending because only the owner may grant them. A ``failure_triage``
gate whose owner boundary authorizes spend or outside access also stays
pending: that answer is the operator's, and auto-approving it fabricates the
answer, executes nothing and re-asks the same question each cycle. ``ship_or_retire``
approves only the ship/retire recommendation the gate itself carries. A re-pin
ship card is its own ``repin`` class: the class is on by default and the rule is
the owner's own — ``repin.decide`` approves a resolved pin whose receipts prove
a healthy boot on the new pin, a quality cell inside its band and a paired
baseline inside the (security-widened) tolerance, and every other outcome is a
terminal ``REJECTED`` carrying the refusal code on the gate. A gate whose
decision cannot be determined stays pending and records one
``gate.auto_resolve_skipped`` event. Technical/delegated gates, discovery
candidates and every type outside :data:`POLICY_GATE_TYPES` are never touched.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any, Mapping

from .gates import (
    FAILURE_REQUIREMENT_KINDS,
    MONEY_REQUIREMENT_KINDS,
    classify_gate,
    default_transition,
    rejection_transition,
)
from . import repin
from .models import (
    ConflictError,
    Gate,
    GateStatus,
    GateType,
    utc_now_iso,
)

LOGGER = logging.getLogger(__name__)

GATE_AUTONOMY_FILE_NAME = "gate-autonomy.json"
# The one item event a gate resolved before it was written leaves behind.
GATE_BYPASS_EVENT = "autonomy.auto_approved"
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
CLASS_DOC_KEY = "decision_classes"
_TOP_KEYS = frozenset({"auto_approve", PR_MERGE_SWITCH, CLASS_DOC_KEY, "resolver"})
RESOLVER_SWITCH = "resolver"

# The decision-class registry. Stable keys: the build-capability worker flips
# ``container_build`` to executable by name, so these strings must not change.
# ``default`` preserves today's policy: routine owner types auto-resolve, but
# outside access, credentials and licenses wait for the operator until opted in.
DECISION_CLASSES: dict[str, dict[str, Any]] = {
    "post_fit": {
        "label": "Fit check",
        "risk": "low",
        "default": True,
        "executable": True,
        "enables": "confirms the fit check and lets the build work start",
        "note": "No spend: a wrong fit check only wastes the build that follows.",
    },
    "model_download": {
        "label": "Model download",
        "risk": "medium",
        "default": True,
        "executable": True,
        "enables": "downloads model or asset weights on a fleet node",
        "note": "Spends fleet time and disk; the download publishes nothing.",
    },
    "spend": {
        "label": "Other fleet spend",
        "risk": "medium",
        "default": True,
        "executable": True,
        "enables": "commits other fleet spend the agent named (uploads, fleet time)",
        "note": "The spend is committed when the step runs, even if it then fails.",
    },
    "container_build": {
        "label": "Container build",
        "risk": "medium",
        "default": True,
        "executable": True,
        "enables": "runs approved container image builds on a fleet node",
        "note": (
            "The acquirer runs the build; the switch decides. A failed build "
            "still costs the fleet time."
        ),
    },
    "failure_triage": {
        "label": "Failure triage",
        "risk": "medium",
        "default": True,
        "executable": True,
        "enables": "retries a failed stage or boot on the fleet",
        "note": "A retry spends fleet time; it commits no new money.",
    },
    "repin": {
        "label": "Re-pin",
        "risk": "medium",
        "default": True,
        "executable": True,
        "enables": (
            "promotes executable re-pin cards from Discovery and ships one whose "
            "triggered evidence proves a security fix or a measured improvement"
        ),
        "note": (
            "Drift alone is report-only. A re-pin needs a trigger: a verified "
            "security fix, a measured +5% serve improvement, a repair of an "
            "unresolvable pin, or an operator request; parity retires with its "
            "number. A CVSS>7 security boot always waits for the operator. A "
            "retest recommendation stays on the card for the operator, who "
            "approves the measurement run."
        ),
    },
    "security": {
        "label": "Security authorization",
        "risk": "high",
        "default": False,
        "executable": False,
        "enables": "authorizes booting a CVSS>7 security re-pin to verify its patch",
        "note": (
            "Never auto-approved: booting candidate code that patches a critical "
            "CVE is the operator's plain-language decision, and the card names "
            "the CVE, score and recipe."
        ),
    },
    "supersede": {
        "label": "Supersede a recipe",
        "risk": "high",
        "default": False,
        "executable": True,
        "enables": (
            "removes the recipe an accepted Discovery card supersedes and lands "
            "its replacement"
        ),
        "note": (
            "Off by default: turning it on makes an approved supersede remove the "
            "old recipe automatically when the replacement ships."
        ),
    },
    "ship_or_retire": {
        "label": "Ship or retire",
        "risk": "high",
        "default": True,
        "executable": True,
        "enables": "publishes the agent's ship/retire recommendation",
        "note": "Publishes to the registry, or closes the work for good.",
    },
    "structural_change": {
        "label": "Structural change",
        "risk": "high",
        "default": False,
        "executable": True,
        "enables": "applies a reviewed factory code change through the PR lane",
        "note": (
            "A wrong diagnosis leaves the anomaly in place and is recorded; the "
            "merge lane still runs the repo gate before anything lands."
        ),
    },
    "external_access": {
        "label": "External access",
        "risk": "high",
        "default": False,
        "executable": True,
        "enables": "contacts a system outside the fleet for the step",
        "note": "The outside system sees a request made by the factory on your behalf.",
    },
    "credentials": {
        "label": "Credentials",
        "risk": "high",
        "default": False,
        "executable": True,
        "enables": "uses operator credentials the step needs",
        "note": "The credentials are used by the step and appear in its run log.",
    },
    "licence": {
        "label": "License",
        "risk": "high",
        "default": False,
        "executable": True,
        "enables": "accepts a model license so its weights can be used",
        "note": "The acceptance is recorded against the item; the model's terms then apply to you.",
    },
    "ambiguity": {
        "label": "Not auto-approvable",
        "risk": "high",
        "default": False,
        "executable": False,
        "enables": (
            "a card with no executable decision — no decision kind and no stated action on approval"
        ),
        "note": (
            "A person must read it: nothing about it is pending on a policy. Read the card and "
            "decide, or complete the request so it gains a decision kind or an action."
        ),
    },
}
RISK_LEVELS: tuple[tuple[str, str], ...] = (
    ("low", "Low risk"),
    ("medium", "Medium risk"),
    ("high", "High risk"),
)


@dataclass(frozen=True)
class GatePolicySnapshot:
    """The live autonomy policy, read once when a gate is about to be written."""

    auto_approve: Mapping[str, bool]
    decision_classes: Mapping[str, bool]
    budget: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CreationDecision:
    """Creation-time autonomy: bypass the gate, or record why the evidence refused.

    ``enabled`` means the type and class switches are both on. ``bypass`` means
    the decision was reached, so the gate is never written. When ``enabled`` is
    true and ``bypass`` false, ``reason`` is the stable refusal the pending gate
    carries (the same text the next resolver pass would record).
    """

    enabled: bool = False
    bypass: bool = False
    decision: GateStatus | None = None
    details: dict[str, Any] | None = None
    subject: str = ""
    reason: str = ""
    next_stage: str = ""
    next_status: str = ""

# The one label/enablement registry every autonomy surface renders: gate-type
# master switches, the non-gate switches, then the decision classes. Keys in
# the view model are composite (``<kind>:<name>``) because ``post_fit`` is both
# a gate type and a decision class; every surface shows and accepts those keys.
GATE_TYPE_ROWS: dict[str, dict[str, str]] = {
    "post_fit": {
        "label": "Fit check",
        "enables": "confirms the fit check so build work can start",
    },
    "license_unlock": {
        "label": "License approval",
        "enables": "accepts a model license so its weights can be used",
    },
    "ship_or_retire": {
        "label": "Ship or retire",
        "enables": "publishes the ship/retire recommendation",
    },
    "asset_acquisition": {
        "label": "Build or download",
        "enables": "downloads weights or runs an image build",
    },
    "failure_triage": {
        "label": "Recovery",
        "enables": "retries a failed stage or boot",
    },
}
SWITCH_ROWS: dict[str, dict[str, str]] = {
    PR_MERGE_SWITCH: {
        "label": "Merge pull requests",
        "enables": "eligible factory PRs queue themselves for merge",
        "on_text": "eligible factory PRs queue themselves for merge",
        "off_text": "PRs wait for a manual merge click",
    }
}
HOLDING_TITLES = 3
_GATE_TYPE_NOTE = "Master switch: the decision class below must also be on."
_ON_TEXT = "resolves automatically as a policy decision"
_OFF_TEXT = "waits for you"


def default_decision_classes() -> dict[str, bool]:
    """The class directive: routine classes on, outside access and licenses off."""
    return {name: bool(meta["default"]) for name, meta in DECISION_CLASSES.items()}


def _details_of(gate: Gate | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(gate, Mapping):
        raw = gate.get("details")
        return raw if isinstance(raw, Mapping) else {}
    return gate.details if isinstance(gate.details, Mapping) else {}


def _gate_type_of(gate: Gate | Mapping[str, Any]) -> str:
    raw = gate.get("gate_type") if isinstance(gate, Mapping) else gate.gate_type
    try:
        return GateType(raw).value
    except (TypeError, ValueError):
        return ""


RETEST_PENDING_REASON = (
    "the factory recommends a retest; only the operator may approve it"
)


def _retest_pending(gate: Gate | Mapping[str, Any]) -> bool:
    """A ship_or_retire gate whose own recommendation is a retest.

    A retest re-runs a measurement; it publishes nothing, so the decision stays
    on the operator's card instead of resolving under the autonomy policy.
    """
    return (
        _gate_type_of(gate) == GateType.SHIP_OR_RETIRE.value
        and str(_details_of(gate).get("recommendation") or "").strip().lower()
        == "retest"
    )


def _decision_kinds(details: Mapping[str, Any]) -> set[str]:
    kinds: set[str] = set()
    for key in ("items", "requirements"):
        entries = details.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, Mapping):
                kind = str(entry.get("kind") or "").strip().lower()
                if kind:
                    kinds.add(kind)
    if details.get("needs_container_build"):
        kinds.add("build")
    if details.get("needs_download"):
        kinds.add("download")
    return kinds


_SUPERSEDE_DETAIL_KEYS = ("existing_recipe", "served_model_name", "change")


def _supersede_gate(details: Mapping[str, Any]) -> bool:
    """True for a gate that removes the recipe a replacement card supersedes."""
    if str(details.get("boundary") or "").strip().lower() == "supersede":
        return True
    if details.get("supersede"):
        return True
    return all(str(details.get(key) or "").strip() for key in _SUPERSEDE_DETAIL_KEYS)


def decision_class(gate: Gate | Mapping[str, Any]) -> str:
    """The class a gate's decision belongs to, from its boundary, kind and type.

    One total mapping: every owner gate lands in exactly one registry class, so
    the switch set can be per decision rather than per gate type.
    """
    details = _details_of(gate)
    gate_type = _gate_type_of(gate)
    boundary = str(details.get("boundary") or details.get("decision_kind") or "").strip().lower()
    kinds = _decision_kinds(details)
    if boundary == "structural_change":
        return "structural_change"
    if _supersede_gate(details):
        # A supersede card's decision is the removal itself; it has its own
        # switch, off by default, rather than riding ship_or_retire.
        return "supersede"
    if boundary == "security":
        return "security"
    if gate_type == GateType.LICENSE_UNLOCK.value or boundary in {"licence", "license"}:
        return "licence"
    if kinds & {"licence", "license"}:
        return "licence"
    if boundary == "cutover" or "cutover" in kinds:
        return "ship_or_retire"
    if boundary == "external_access" or "external_access" in kinds:
        return "external_access"
    if boundary == "credentials" or "credentials" in kinds:
        return "credentials"
    if repin.owns_decision(details, gate_type):
        # A re-pin's ship decision is its own class: the owner's rule reads the
        # card's boot, quality and paired-benchmark receipts, not the gate type.
        return repin.REPIN_CLASS
    if gate_type == GateType.SHIP_OR_RETIRE.value:
        recommendation = str(details.get("recommendation") or "").strip().lower()
        return (
            "ship_or_retire"
            if recommendation in {"ship", "retire", "retest"}
            else "ambiguity"
        )
    if gate_type == GateType.POST_FIT.value:
        return "post_fit"
    if gate_type in (GateType.ASSET_ACQUISITION.value, GateType.FAILURE_TRIAGE.value):
        # Requirement kinds decide the class; a cost label never widens them.
        if "build" in kinds:
            return "container_build"
        if "download" in kinds:
            return "model_download"
        if "upload" in kinds:
            return "spend"
        if kinds & set(FAILURE_REQUIREMENT_KINDS):
            return "failure_triage"
        if kinds & set(MONEY_REQUIREMENT_KINDS):
            return "spend"
        if gate_type == GateType.ASSET_ACQUISITION.value or boundary == "spend":
            return "spend"
        action = str(
            details.get("on_approval") or details.get("requested_action") or ""
        ).strip()
        return "spend" if action else "ambiguity"
    return "ambiguity"


def parse_decision_classes(payload: Any) -> dict[str, bool]:
    """Validate a document's ``decision_classes`` block; return explicit overrides.

    An unknown class key is not a malformed document: a newer build wrote it, the
    older one keeps the keys it knows and names the rest in ``ignored_keys``
    (``parse_decision_classes_detail``). A known key with a non-boolean value is
    still refused wholesale.
    """
    overrides, _ignored = parse_decision_classes_detail(payload)
    return overrides


def parse_decision_classes_detail(payload: Any) -> tuple[dict[str, bool], dict[str, Any]]:
    """Return (known overrides, unknown key -> raw value) for a class block."""
    if not isinstance(payload, Mapping):
        raise AutonomyError("gate autonomy document must be a JSON object")
    raw = payload.get(CLASS_DOC_KEY, {})
    if not isinstance(raw, Mapping):
        raise AutonomyError(f"{CLASS_DOC_KEY} must be an object of class -> boolean")
    overrides: dict[str, bool] = {}
    ignored: dict[str, Any] = {}
    for name, value in raw.items():
        if str(name) not in DECISION_CLASSES:
            ignored[str(name)] = value
            continue
        if not isinstance(value, bool):
            raise AutonomyError(f"{CLASS_DOC_KEY}.{name} must be a boolean")
        overrides[str(name)] = value
    return overrides, ignored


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

    def __init__(
        self,
        path: Path | None,
        *,
        defaults: Mapping[str, bool] | None = None,
        class_defaults: Mapping[str, bool] | None = None,
    ) -> None:
        self._path = Path(path) if path is not None else None
        base = default_auto_approve()
        base.update({str(k): bool(v) for k, v in (defaults or {}).items()})
        self._defaults = base
        class_base = default_decision_classes()
        class_base.update({str(k): bool(v) for k, v in (class_defaults or {}).items()})
        self._class_defaults = class_base
        self._class_overrides: dict[str, bool] = {}
        # Unknown class keys a newer build wrote: kept verbatim so a toggle here
        # never drops them, and surfaced as ``ignored_keys``.
        self._ignored_classes: dict[str, Any] = {}
        self._ignored_logged: tuple[str, ...] = ()
        self._lock = threading.Lock()
        self._signature: tuple[int, int] | None = None
        self._absent = False
        self._overrides: dict[str, bool] = {}
        self._pr_merge_override: bool | None = None
        self._resolver_override: bool | None = None
        self._resolver_switch = True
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

    def resolve_classes(self) -> dict[str, bool]:
        """Re-read the file when it changed and return each class's live setting."""
        with self._lock:
            self._reload_locked()
            return {
                name: self._class_overrides.get(name, self._class_defaults[name])
                for name in DECISION_CLASSES
            }

    def class_overrides(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._class_overrides)

    def pr_merge(self) -> bool:
        """The live merge-lane switch: auto-queue eligible factory PRs."""
        with self._lock:
            self._reload_locked()
            if self._pr_merge_override is None:
                return PR_MERGE_DEFAULT
            return self._pr_merge_override

    def resolver(self) -> bool:
        """The live resolver kill switch; default on."""
        with self._lock:
            self._reload_locked()
            return self._resolver_switch

    def report(self) -> dict[str, Any]:
        """The operator/UI surface: file, error, defaults, overrides, effective map."""
        effective = self.resolve()
        classes = self.resolve_classes()
        pr_merge = self.pr_merge()
        with self._lock:
            return {
                "file": str(self._path) if self._path is not None else None,
                "file_error": self._file_error,
                "defaults": dict(self._defaults),
                "file_overrides": dict(self._overrides),
                "auto_approve": effective,
                "decision_classes": classes,
                "class_defaults": dict(self._class_defaults),
                "class_overrides": dict(self._class_overrides),
                "ignored_keys": sorted(self._ignored_classes),
                PR_MERGE_SWITCH: pr_merge,
                RESOLVER_SWITCH: self._resolver_switch,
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

    def update_class(self, name: str, auto_approve: bool) -> dict[str, bool]:
        """Persist one decision-class switch atomically; return the new map."""
        if self._path is None:
            raise AutonomyError("gate autonomy file is not configured")
        resolved = str(name or "").strip().lower()
        if resolved not in DECISION_CLASSES:
            raise AutonomyError(f"unknown decision class: {name!r}")
        if not isinstance(auto_approve, bool):
            raise AutonomyError("auto_approve must be a boolean")
        meta = DECISION_CLASSES[resolved]
        if auto_approve and not meta["executable"]:
            raise AutonomyError(
                f"decision class {resolved!r} cannot be auto-approved: {meta['enables']}"
            )
        with self._lock:
            self._reload_locked()
            self._require_writable_locked()
            overrides = dict(self._class_overrides)
            overrides[resolved] = auto_approve
            self._class_overrides = overrides
            self._write_locked()
            return {
                class_name: self._class_overrides.get(
                    class_name, self._class_defaults[class_name]
                )
                for class_name in DECISION_CLASSES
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

    def update_resolver(self, enabled: bool) -> dict[str, Any]:
        """Persist the resolver kill switch atomically and return the report."""
        if self._path is None:
            raise AutonomyError("gate autonomy file is not configured")
        if not isinstance(enabled, bool):
            raise AutonomyError("resolver must be a boolean")
        with self._lock:
            self._reload_locked()
            self._require_writable_locked()
            self._resolver_override = enabled
            self._resolver_switch = enabled
            self._write_locked()
        return self.report()

    def _require_writable_locked(self) -> None:
        if self._file_error:
            raise AutonomyError(
                f"{self._path.name} is malformed ({self._file_error}); "
                "fix or remove it before changing a switch"
            )

    def _write_locked(self) -> None:
        """Write the whole validated document atomically, preserving the other switches."""
        document: dict[str, Any] = {"auto_approve": dict(self._overrides)}
        class_keys = {**self._ignored_classes, **self._class_overrides}
        if class_keys:
            document[CLASS_DOC_KEY] = dict(class_keys)
        if self._pr_merge_override is not None:
            document[PR_MERGE_SWITCH] = self._pr_merge_override
        if self._resolver_override is not None:
            document[RESOLVER_SWITCH] = self._resolver_override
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
                self._class_overrides = {}
                self._ignored_classes = {}
                self._ignored_logged = ()
                self._pr_merge_override = None
                self._resolver_override = None
                self._resolver_switch = True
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
            class_overrides, ignored = parse_decision_classes_detail(data)
            resolver_switch = parse_resolver_switch(data)
        except (OSError, ValueError) as exc:  # json.JSONDecodeError is a ValueError
            # Keep the last good policy and surface the error; never apply garbage.
            self._file_error = f"{self._path.name}: {exc}"
            return
        self._overrides = overrides
        self._class_overrides = class_overrides
        self._ignored_classes = ignored
        if tuple(sorted(ignored)) != self._ignored_logged:
            self._ignored_logged = tuple(sorted(ignored))
            if ignored:
                LOGGER.warning(
                    "%s carries decision class key(s) this build does not know: "
                    "%s; they are kept and ignored — upgrade the daemon to apply them",
                    self._path.name,
                    ", ".join(sorted(ignored)),
                )
        self._pr_merge_override = data.get(PR_MERGE_SWITCH)
        self._resolver_override = data.get(RESOLVER_SWITCH)
        self._resolver_switch = resolver_switch
        self._file_error = None


def _unresolved_titles(db: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """One pass over live gates: titles held per gate type and per decision class."""
    by_type: dict[str, list[str]] = {}
    by_class: dict[str, list[str]] = {}
    if db is None:
        return by_type, by_class
    try:
        gates = db.list_gates()
    except Exception:  # noqa: BLE001 - the view must render even without a DB read
        return by_type, by_class
    for gate in gates:
        status = getattr(gate, "status", "")
        if str(getattr(status, "value", status)) not in {"pending", "deferred"}:
            continue
        title = str(getattr(gate, "summary", "") or getattr(gate, "id", "") or "")
        try:
            item = db.get_item(gate.item_id)
        except Exception:  # noqa: BLE001 - one bad row must not drop the overview
            item = None
        if item is not None and str(getattr(item, "title", "") or ""):
            title = str(item.title)
        gate_type = str(getattr(gate, "gate_type", ""))
        gate_type = str(getattr(gate_type, "value", gate_type))
        by_type.setdefault(gate_type, []).append(title)
        try:
            by_class.setdefault(decision_class(gate), []).append(title)
        except Exception:  # noqa: BLE001 - a gate the classifier cannot read holds nothing
            continue
    for titles in list(by_type.values()) + list(by_class.values()):
        titles.sort()
    return by_type, by_class


def _holdings(titles: list[str] | None) -> dict[str, Any]:
    held = list(titles or [])
    return {
        "held_count": len(held),
        "held_titles": held[:HOLDING_TITLES],
        "held_more": max(0, len(held) - HOLDING_TITLES),
    }


def _bypass_counts_today(db: Any) -> tuple[dict[str, int], dict[str, int], int]:
    """Gates an enabled class approved before writing them, counted per surface row."""
    by_type: dict[str, int] = {}
    by_class: dict[str, int] = {}
    today = utc_now_iso()[:10]
    total = 0
    if db is None:
        return by_type, by_class, total
    try:
        events = db.list_recent_events(event_type=GATE_BYPASS_EVENT, limit=1000)
    except Exception:  # noqa: BLE001 - the view must render even without a DB read
        return by_type, by_class, total
    for event in events:
        if not str(event.ts or "").startswith(today):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        gate_type = str(payload.get("gate_type") or "")
        subject = str(payload.get("class") or "")
        if gate_type:
            by_type[gate_type] = by_type.get(gate_type, 0) + 1
        if subject:
            by_class[subject] = by_class.get(subject, 0) + 1
        total += 1
    return by_type, by_class, total


def overview(
    store: AutonomyStore | None,
    db: Any,
    *,
    budget: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The one autonomy view model every surface renders.

    Rows cover the gate-type masters, the non-gate switches and the decision
    classes, each with its composite ``key``, label, effective on/off value,
    whether it is executable, what it enables, and the live cards it holds. The
    effective switches come from :meth:`AutonomyStore.report` — the same file
    the setters write — and the holdings from the same ``decision_class``
    classifier the resolver uses, so no surface can drift on its own.
    """
    if store is None:
        return {
            "available": False,
            "file": None,
            "file_error": "",
            "ignored_keys": [],
            "bypasses_today": 0,
            "rows": [],
        }
    report = store.report()
    by_type, by_class = _unresolved_titles(db)
    bypass_type, bypass_class, bypass_total = _bypass_counts_today(db)
    budget = budget or {}
    paused: set[str] = set()
    if budget.get("pause_approvals"):
        paused = {str(name) for name in (budget.get("pause_classes") or ())}
    budget_status = str(budget.get("status") or "")
    rows: list[dict[str, Any]] = []
    for gate_type in POLICY_GATE_TYPES:
        meta = GATE_TYPE_ROWS[gate_type]
        rows.append(
            {
                "key": f"gate_type:{gate_type}",
                "kind": "gate_type",
                "name": gate_type,
                "label": meta["label"],
                "risk": "",
                "risk_label": "",
                "on": bool(report["auto_approve"].get(gate_type, True)),
                "default": bool(report["defaults"].get(gate_type, True)),
                "executable": True,
                "enables": meta["enables"],
                "note": _GATE_TYPE_NOTE,
                "on_text": _ON_TEXT,
                "off_text": _OFF_TEXT,
                "budget_paused": False,
                "budget_status": budget_status,
                "bypassed_today": bypass_type.get(gate_type, 0),
                **_holdings(by_type.get(gate_type)),
            }
        )
    for name, meta in SWITCH_ROWS.items():
        rows.append(
            {
                "key": f"switch:{name}",
                "kind": "switch",
                "name": name,
                "label": meta["label"],
                "risk": "",
                "risk_label": "",
                "on": bool(report.get(name, PR_MERGE_DEFAULT)),
                "default": PR_MERGE_DEFAULT,
                "executable": True,
                "enables": meta["enables"],
                "note": "",
                "on_text": meta["on_text"],
                "off_text": meta["off_text"],
                "budget_paused": False,
                "budget_status": budget_status,
                "bypassed_today": 0,
                **_holdings(None),
            }
        )
    risk_labels = dict(RISK_LEVELS)
    for name, meta in DECISION_CLASSES.items():
        rows.append(
            {
                "key": f"class:{name}",
                "kind": "class",
                "name": name,
                "label": meta["label"],
                "risk": meta["risk"],
                "risk_label": risk_labels.get(meta["risk"], meta["risk"]),
                "on": bool(report["decision_classes"].get(name, meta["default"])),
                "default": bool(report["class_defaults"].get(name, meta["default"])),
                "executable": bool(meta["executable"]),
                "enables": meta["enables"],
                "note": meta["note"],
                "on_text": "",
                "off_text": "",
                "budget_paused": name in paused,
                "budget_status": budget_status,
                "bypassed_today": bypass_class.get(name, 0),
                **_holdings(by_class.get(name)),
            }
        )
    return {
        "available": True,
        "file": report.get("file"),
        "file_error": str(report.get("file_error") or ""),
        "ignored_keys": list(report.get("ignored_keys") or []),
        "bypasses_today": bypass_total,
        "rows": rows,
    }


# Requirements the factory cannot satisfy itself: external access, credentials and
# licenses stay an owner decision even though downloads and container builds are
# executable. Builds used to hold here; they no longer do.
OWNER_HELD_REQUIREMENT_KINDS: frozenset[str] = frozenset(
    {"access", "credential", "credentials", "license", "licence", "licensing"}
)
_OWNER_HELD_BOUNDARIES: frozenset[str] = frozenset(
    {"access", "external_access", "credential", "credentials", "licence", "license"}
)


def _owner_held_asset(details: Mapping[str, Any]) -> bool:
    """True when an asset gate asks for something only the owner may grant."""
    boundary = str(details.get("boundary") or "").strip().lower()
    if boundary in _OWNER_HELD_BOUNDARIES:
        return True
    for key in ("requirements", "items"):
        entries = details.get(key)
        if isinstance(entries, list) and any(
            isinstance(entry, Mapping)
            and str(entry.get("kind") or "").strip().lower() in OWNER_HELD_REQUIREMENT_KINDS
            for entry in entries
        ):
            return True
    return False


# Owner answers that authorize money or outside access are the operator's to
# give. Auto-approving one fabricates the answer, executes nothing, and the
# support turn that wanted it re-emits the same card: picom-census-end-early
# history shows three such failure_triage spend gates auto-approved in 30 min
# on 2026-12-08 (gate-375a6d8f062e, gate-a2c4702dcae3, gate-19216dc76672). A
# "spend"/"external" boundary therefore stays pending for failure triage
# (an executable download or build is already approved by the asset path above).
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
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _structural_decision(
    details: Mapping[str, Any],
) -> tuple[GateStatus | None, dict[str, Any] | None, str]:
    """Auto-apply a reviewed structural change only under every guard."""
    if details.get("force_owner"):
        return None, None, "this case is owner-forced; it never auto-applies"
    review = details.get("review") if isinstance(details.get("review"), Mapping) else {}
    if str(review.get("verdict") or "") != "agree":
        return None, None, "structural change has no agreeing review"
    if not _HEX64.match(str(details.get("changeset_sha") or "")):
        return None, None, "structural change changeset_sha is not a 64-hex digest"
    if not str(details.get("on_approval") or "").strip():
        return None, None, "structural change carries no on_approval action"
    return GateStatus.APPROVED, None, ""


def parse_resolver_switch(payload: Any) -> bool:
    """Validate the top-level resolver kill switch; absent means on."""
    if not isinstance(payload, Mapping):
        raise AutonomyError("gate autonomy document must be a JSON object")
    raw = payload.get(RESOLVER_SWITCH, True)
    if not isinstance(raw, bool):
        raise AutonomyError(f"{RESOLVER_SWITCH} must be a boolean")
    return raw


def gate_decision(
    gate: Gate,
    *,
    force_pending: bool = False,
    owner_only: bool = False,
) -> tuple[GateStatus | None, dict[str, Any] | None, str]:
    """The automatic decision for one owner gate, or ``(None, None, reason)``."""
    details = gate.details if isinstance(gate.details, dict) else {}
    if (
        force_pending
        or owner_only
        or details.get("force_pending")
        or details.get("owner_only")
        or details.get("force_owner")
    ):
        return (
            None,
            None,
            "owner escalation stays pending for the operator; never auto-approved",
        )
    if str(details.get("boundary") or "").strip().lower() == "security":
        return (
            None,
            None,
            "security authorization for a CVSS>7 re-pin boot is the operator's; "
            "never auto-approved",
        )
    if str(details.get("boundary") or "").strip().lower() == "structural_change":
        return _structural_decision(details)
    if gate.gate_type is GateType.ASSET_ACQUISITION and _owner_held_asset(details):
        return (
            None,
            None,
            "asset_acquisition gate carries an owner-held access, credential or license "
            "requirement",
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
        if recommendation == "retest":
            return None, None, RETEST_PENDING_REASON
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


def _declared_cost(gate: Gate) -> float:
    """The spend a gate's approval commits, as the owner ask declared it."""
    details = gate.details if isinstance(gate.details, dict) else {}
    value = details.get("cost_usd")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value) if value >= 0 else 0.0


def _budget_skip_reason(
    subject: str, declared_usd: float, budget: Mapping[str, Any]
) -> str:
    """A stable reason (no money amounts) the per-gate skip record can dedupe."""
    if budget.get("pause_approvals") and subject in (budget.get("pause_classes") or ()):
        return f"spend budget pause: {subject} approvals are paused"
    scope = (budget.get("scopes") or {}).get(f"class:{subject}")
    if scope is None:
        return ""
    spent = float(scope.get("spent_usd", 0.0) or 0.0)
    limit = float(scope.get("limit_usd", 0.0) or 0.0)
    if declared_usd > 0 and spent + declared_usd > limit:
        return f"spend budget limit: {subject} declared spend would exceed its limit"
    return ""


def _provisional_gate(
    gate_type: GateType, summary: str, details: Mapping[str, Any]
) -> Gate:
    """The gate shape the decision functions read, before any row exists."""
    return Gate(
        id="",
        item_id="",
        gate_type=gate_type,
        status=GateStatus.PENDING,
        summary=summary,
        details=dict(details),
    )


def creation_decision(
    db: Any,
    gate_type: GateType | str,
    summary: str,
    details: Mapping[str, Any],
    *,
    policy: GatePolicySnapshot,
    force_pending: bool = False,
    owner_only: bool = False,
) -> CreationDecision | None:
    """Decide an owner gate before it is written, from the live policy.

    Returns ``None`` when the gate is not an owner decision, or its type or
    class switch is off: the caller writes it exactly as before. A decision
    with ``bypass`` is the approval the item takes in the same transaction; one
    without it is the named refusal the written gate must carry instead.
    """
    try:
        gtype = GateType(gate_type)
    except (TypeError, ValueError):
        return None
    gate_type_value = gtype.value
    if gate_type_value not in POLICY_GATE_TYPES:
        return None
    shape = {"gate_type": gate_type_value, "details": dict(details)}
    if classify_gate(shape) != "owner":
        return None
    if (
        force_pending
        or owner_only
        or details.get("force_pending")
        or details.get("owner_only")
        or details.get("force_owner")
    ):
        return CreationDecision(
            enabled=True,
            subject=decision_class(shape),
            reason="owner escalation stays pending for the operator; never auto-approved",
        )
    if not policy.auto_approve.get(gate_type_value, False):
        return None
    subject = decision_class(shape)
    if not policy.decision_classes.get(subject, False):
        return None
    gate = _provisional_gate(gtype, summary, details)
    if _retest_pending(gate):
        # The card is written and waits: the retest re-runs a measurement the
        # operator asked for, so the policy never approves it on its own.
        return CreationDecision(
            enabled=True, subject=subject, reason=RETEST_PENDING_REASON
        )
    if policy.budget:
        suppressed = _budget_skip_reason(subject, _declared_cost(gate), policy.budget)
        if suppressed:
            return CreationDecision(enabled=True, subject=subject, reason=suppressed)
    decision, extra, reason = (
        repin.decide(db, gate) if subject == repin.REPIN_CLASS else gate_decision(gate)
    )
    if decision is None:
        if subject == repin.REPIN_CLASS:
            # The evidence rule is the decision: a refused re-pin is terminal.
            # The gate row is still written (bypass stays false) and the next
            # resolver pass records this same refusal on it.
            block = details.get("repin") if isinstance(details.get("repin"), Mapping) else {}
            return CreationDecision(
                enabled=True,
                subject=subject,
                decision=GateStatus.REJECTED,
                details={"repin": {**dict(block), "refusal": repin.refusal_block(reason)}},
                reason=reason,
            )
        return CreationDecision(enabled=True, subject=subject, reason=reason)
    if decision is GateStatus.REJECTED:
        next_stage, next_status = rejection_transition(db, gate)
    else:
        next_stage, next_status = default_transition(gtype, decision)
    return CreationDecision(
        enabled=True,
        bypass=True,
        decision=decision,
        details=extra,
        subject=subject,
        next_stage=next_stage.value if next_stage is not None else "",
        next_status=next_status.value if next_status is not None else "",
    )


def auto_approved_decision(
    db: Any, item_id: str, gate_type: GateType | str | None = None
) -> dict[str, Any] | None:
    """The newest creation-time approval recorded on the item, if any.

    The replacement for an approved gate row on a bypassed decision: the
    inclusion and resolver readers ask this when no gate carries the decision.
    """
    wanted = None
    if gate_type is not None:
        try:
            wanted = GateType(gate_type).value
        except (TypeError, ValueError):
            return None
    events = db.list_recent_events(
        entity_type="item",
        entity_id=item_id,
        event_type=GATE_BYPASS_EVENT,
        limit=50,
    )
    for event in reversed(events):
        payload = event.payload if isinstance(event.payload, dict) else {}
        if wanted is not None and str(payload.get("gate_type") or "") != wanted:
            continue
        return {"event_id": event.id, "ts": event.ts, "payload": payload}
    return None


def apply_deferred_auto_approvals(
    db: Any,
    *,
    item_ids: set[str] | None = None,
    actor: str = AUTONOMY_ACTOR,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Finish a creation-time approval another gate still held at that moment.

    A bypassed gate records its decision and target at creation. When another
    pending owner gate holds the item, the move waits; this pass takes it the
    moment the last gate clears. It only touches an item still parked
    ``awaiting_approval`` at the event's own stage with no gate left, so a
    reworked card that returned to the stage is never moved by a stale record.
    """
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    for event in reversed(
        db.list_recent_events(event_type=GATE_BYPASS_EVENT, limit=limit)
    ):
        payload = event.payload if isinstance(event.payload, dict) else {}
        item_id = str(event.entity_id or "")
        key = (item_id, str(payload.get("gate_type") or ""))
        if not item_id or key in newest:
            continue
        newest[key] = payload
    applied: list[dict[str, Any]] = []
    for (item_id, _gate_type), payload in newest.items():
        if item_ids is not None and item_id not in item_ids:
            continue
        item = db.get_item(item_id)
        if item is None or item.status.value != "awaiting_approval":
            continue
        if db.list_gates(item_id=item_id, status=GateStatus.PENDING) or db.list_gates(
            item_id=item_id, status=GateStatus.DEFERRED
        ):
            continue
        if str(payload.get("from_stage") or "") != item.stage.value:
            continue
        stage = str(payload.get("to_stage") or "")
        status = str(payload.get("to_status") or "")
        if not status or (stage == item.stage.value and status == item.status.value):
            continue
        try:
            db.transition_item(
                item_id,
                to_stage=stage or None,
                to_status=status,
                actor=actor,
                reason=(
                    f"auto-approved {payload.get('class')} gate applied after "
                    "the holding gate cleared"
                )[:300],
            )
        except Exception:  # noqa: BLE001 - one stuck row must not stop the pass
            LOGGER.exception("deferred auto-approval could not move item %s", item_id)
            continue
        applied.append(
            {
                "item_id": item_id,
                "class": str(payload.get("class") or ""),
                "gate_type": str(payload.get("gate_type") or ""),
            }
        )
    return applied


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
    db: Any,
    policy: Mapping[str, bool],
    class_policy: Mapping[str, bool] | None = None,
    *,
    budget: Mapping[str, Any] | None = None,
    actor: str = AUTONOMY_ACTOR,
) -> dict[str, Any]:
    """Resolve every pending owner gate whose type and decision class are on.

    ``policy`` is the per-gate-type master switch; ``class_policy`` is the
    per-decision-class switch; ``budget`` may only suppress a class, never
    enable one (a spend hard stop pauses its spend-bearing classes and a
    ``class:<c>`` limit keeps a gate pending when its declared cost would cross
    the limit). A gate resolves only when all layers are on. Uses
    ``FactoryDB.resolve_gate`` and ``gates.default_transition`` exactly as the
    manual approval route does, so item transitions and repairs match. The
    resolve CAS makes a second pass and a concurrent operator decision safe: a
    raced gate is reported, never resolved twice.
    """
    apply_deferred_auto_approvals(db, actor=actor)
    report: dict[str, Any] = {"resolved": [], "skipped": [], "raced": []}
    for gate in db.list_gates(status=GateStatus.PENDING):
        gate_type = gate.gate_type.value
        if gate_type not in POLICY_GATE_TYPES:
            continue
        if classify_gate(gate) != "owner":
            continue
        if not policy.get(gate_type, False):
            continue
        subject = decision_class(gate)
        if class_policy is not None and not class_policy.get(subject, False):
            continue
        if _retest_pending(gate):
            # Never auto-resolved: a retest is the operator's answer, and the
            # card offers the retest verb that re-runs the measurement.
            _record_skip(db, gate, RETEST_PENDING_REASON, actor=actor)
            report["skipped"].append(
                {
                    "gate_id": gate.id,
                    "gate_type": gate_type,
                    "class": subject,
                    "reason": RETEST_PENDING_REASON,
                }
            )
            continue
        if budget:
            budget_reason = _budget_skip_reason(subject, _declared_cost(gate), budget)
            if budget_reason:
                _record_skip(db, gate, budget_reason, actor=actor)
                report["skipped"].append(
                    {
                        "gate_id": gate.id,
                        "gate_type": gate_type,
                        "class": subject,
                        "reason": budget_reason,
                    }
                )
                continue
        decision, extra_details, reason = (
            repin.decide(db, gate) if subject == repin.REPIN_CLASS else gate_decision(gate)
        )
        note = "auto-approved by gate autonomy policy"
        if decision is None and subject == repin.REPIN_CLASS:
            # A re-pin refusal is terminal: the code lands on the gate and the
            # item retires when this is its last blocker.
            block = gate.details.get("repin") if isinstance(gate.details.get("repin"), Mapping) else {}
            refusal = repin.refusal_block(reason)
            extra_details = {"repin": {**dict(block), "refusal": refusal}}
            decision = GateStatus.REJECTED
            note = f"auto-rejected by the re-pin evidence rule: {refusal['code']}"
        if decision is None:
            _record_skip(db, gate, reason, actor=actor)
            report["skipped"].append(
                {
                    "gate_id": gate.id,
                    "gate_type": gate_type,
                    "class": subject,
                    "reason": reason,
                }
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
                note=note,
                next_item_stage=next_stage,
                next_item_status=next_status,
                details=extra_details,
            )
        except ConflictError:
            # An operator (or a sibling pass) won the resolution race.
            report["raced"].append(
                {"gate_id": gate.id, "gate_type": gate_type, "class": subject}
            )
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
                "class": subject,
                "decision": decision.value,
                "policy": {"auto_approve": True, "details": extra_details or {}},
                "spend_budget": (
                    {
                        "status": budget.get("status"),
                        "window": budget.get("window"),
                        "spent_usd": budget.get("spent_usd"),
                        "total_usd": budget.get("total_usd"),
                    }
                    if budget
                    else None
                ),
            },
        )
        report["resolved"].append(
            {
                "gate_id": gate.id,
                "item_id": gate.item_id,
                "gate_type": gate_type,
                "class": subject,
                "decision": decision.value,
            }
        )
    return report
