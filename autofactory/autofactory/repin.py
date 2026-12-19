"""Re-pin evidence: a card's recorded proof, checked against its receipts.

A re-pin's ship card auto-approves only under the owner's rule — boots fine,
tests fine, no benchmark regression — and every piece of that rule is read from
a recorded receipt, never inferred:

- **boot**: the referenced receipt reached a healthy serve with the new pin
  recorded in its resolved image/model line;
- **quality**: the arm's own cell scored inside its recorded band, or the lane
  recorded that no quality cell applies to this arm;
- **security**: a declared CVE patch is verified against GitHub advisories and
  the CISA KEV catalog; a verified critical CVE widens the band, capped at 15 %,
  and a declared CVE with no resolved advisory is a refusal, never a claim;
- **performance**: a decode cell compared against a same-window paired baseline
  (ABBA or interleaved) inside the recorded tolerance. A cross-window comparison
  is refused: that is how a re-pin looks faster or slower when nothing changed.

``evidence()`` is the producer: it attaches what the receipts and the item spec
already record at gate-open time. ``decide()`` refuses with one of the stable
reason codes below, which the inbox card shows verbatim.

The helpers that make the receipts producible without an agent live here too:
``apply_pin`` moves a recipe onto the card's new pin, ``retest_probe`` stages
that pin as a workspace-only ``zz-`` probe (Pre-Production, before the authoring
turn), ``resolved_pin`` reads the pin a booted recipe actually names,
``aggregate_cells`` means the two legs of a pair into one measured payload,
``banded_quality`` turns the baseline's own scores into the candidate's bands,
and ``declare_security`` writes the shipped declaration beside the pin.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from . import security
from .models import Gate, GateStatus, GateType

REPIN_CLASS = "repin"
MISSING_PIN_DIFF = "missing_pin_diff"
MISSING_BOOT_RECEIPT = "missing_boot_receipt"
BOOT_UNHEALTHY = "boot_unhealthy"
MISSING_QUALITY_CELL = "missing_quality_cell"
QUALITY_REGRESSION = "quality_regression"
MISSING_PAIRED_BASELINE = "missing_paired_baseline"
PERFORMANCE_REGRESSION = "performance_regression"
MISSING_SECURITY_EVIDENCE = "missing_security_evidence"
SECURITY_TOLERANCE_EXCEEDED = "security_tolerance_exceeded"
NO_TRIGGER = "no_trigger"
INVALID_TRIGGER = "invalid_trigger"
UNVERIFIED_SECURITY_TRIGGER = "unverified_security_trigger"
NO_MEASURABLE_IMPROVEMENT = "no_measurable_improvement"
NO_MEASURABLE_QUALITY_IMPROVEMENT = "no_measurable_quality_improvement"
MISSING_QUALITY_NOISE_FLOOR = "missing_quality_noise_floor"
SECURITY_AUTHORIZATION_REQUIRED = "security_authorization_required"
REFUSAL_REASONS: tuple[str, ...] = (
    MISSING_PIN_DIFF,
    MISSING_BOOT_RECEIPT,
    BOOT_UNHEALTHY,
    MISSING_QUALITY_CELL,
    QUALITY_REGRESSION,
    MISSING_SECURITY_EVIDENCE,
    SECURITY_TOLERANCE_EXCEEDED,
    MISSING_PAIRED_BASELINE,
    PERFORMANCE_REGRESSION,
    NO_TRIGGER,
    INVALID_TRIGGER,
    UNVERIFIED_SECURITY_TRIGGER,
    NO_MEASURABLE_IMPROVEMENT,
    NO_MEASURABLE_QUALITY_IMPROVEMENT,
    MISSING_QUALITY_NOISE_FLOOR,
    SECURITY_AUTHORIZATION_REQUIRED,
)
PAIRED_DESIGNS = frozenset({"abba", "interleaved"})
#: The four triggers a re-pin card may carry. Absent or any other kind is not a
#: proposal: the card never measures and retires with the code recorded.
TRIGGER_KINDS = ("security", "improvement", "repair", "operator")
#: What an improvement must beat at the paired cell, in percent.
IMPROVEMENT_PCT = 5.0
#: A security trigger's ref is a CVE or a GitHub advisory id, shape-checked at
#: screen time and verified against the advisory feed at decision time.
CVE_RE = re.compile(r"^(?:CVE-\d{4}-\d{4,}|GHSA(?:-[0-9a-z]{4}){3})$", re.I)
#: A CVSS at or below this needs no explicit authorization before the boot.
SECURITY_AUTHORIZATION_CVSS = 7.0
#: The factory's stated re-pin tolerance, applied to the decode cell and to each
#: quality cell against the paired baseline's own value. Recorded on every card
#: and receipt so the band is visible where it is used; an item that states its
#: own ``spec.repin.tolerance_pct`` overrides it.
TOLERANCE_PCT = 5.0
#: A verified security patch widens the band, never past this ceiling.
SECURITY_TOLERANCE_CEILING_PCT = 15.0
_SECURITY_BLOCK_KEYS = ("cves", "max_cvss", "kev", "evidence", "regression")
_SHA_TOKEN = re.compile(r"sha256:[0-9a-f]{64}|\b[0-9a-f]{40,64}\b")
_CONTAINER_LINE = re.compile(
    r"^(?P<prefix>[ \t]*container:[ \t]*)(?P<value>\S+)[ \t]*$", re.MULTILINE
)
_MODEL_REVISION_LINE = re.compile(
    r"^(?P<prefix>[ \t]*model_revision:[ \t]*)(?P<value>\S+)[ \t]*$", re.MULTILINE
)
_YAML_NEEDS_QUOTE = re.compile(r"^[\s\-?:,\[\]{}#&*!|>'\"%@`]|: | #")


REPIN_LIMIT_KEYS: tuple[str, ...] = ("per_tick", "per_day", "max_in_flight")
#: The one environment variable per ceiling; the config file says the same thing
#: in ``[scheduler.repin]`` and a valid env value wins over it.
REPIN_LIMIT_ENV: dict[str, str] = {
    "per_tick": "AUTOFACTORY_REPIN_PER_TICK",
    "per_day": "AUTOFACTORY_REPIN_PER_DAY",
    "max_in_flight": "AUTOFACTORY_REPIN_MAX_IN_FLIGHT",
}


@dataclass(frozen=True)
class RepinLimits:
    """The re-pin promotion ceilings, with where each effective value came from.

    Sources are ``default``, ``file`` (``[scheduler.repin]``) or ``env``; a refusal
    names the ceiling that bound it, its value and that source, so an operator can
    see which knob to turn without reading the code. ``0`` is the sentinel for "no
    ceiling": promotion is then driven only by the operator spend budget.
    """

    per_tick: int = 0
    per_day: int = 0
    max_in_flight: int = 0
    sources: Mapping[str, str] = field(default_factory=dict)

    def source(self, key: str) -> str:
        return str(self.sources.get(key) or "default")

    def of(self, key: str) -> tuple[int, str]:
        return int(getattr(self, key)), self.source(key)

    def effective(self, remaining_usd: float | None = None) -> dict[str, Any]:
        """The one live policy view every surface renders: each ceiling (``null``
        when budget-driven) plus the operator budget's remaining money."""
        view: dict[str, Any] = {
            key: {"value": int(getattr(self, key)) or None, "source": self.source(key)}
            for key in REPIN_LIMIT_KEYS
        }
        view["budget_driven"] = not any(
            int(getattr(self, key)) > 0 for key in REPIN_LIMIT_KEYS
        )
        view["budget"] = {
            "remaining_usd": None if remaining_usd is None else round(float(remaining_usd), 6)
        }
        return view


#: The shipped ceilings: none, so the spend budget alone decides how much promotion
#: happens. An operator can still set a number in ``[scheduler.repin]``.
DEFAULT_REPIN_LIMITS = RepinLimits()


def _refuse(code: str, detail: str) -> str:
    """One refusal: the stable code the tests name, then the card's sentence."""
    return f"{code}: {detail}"


def owns_decision(details: Mapping[str, Any], gate_type: str) -> bool:
    """True when this card is a re-pin's ship decision, not a fit or a spend ask."""
    return (
        gate_type == GateType.SHIP_OR_RETIRE.value
        and str(details.get("recommendation") or "").strip().lower() == "ship"
        and isinstance(details.get("repin"), Mapping)
    )


def attaches(gate_type: GateType | str, details: Mapping[str, Any]) -> bool:
    """Whether the producer must record the evidence block on this card."""
    try:
        gtype = GateType(gate_type)
    except (TypeError, ValueError):
        return False
    return (
        gtype is GateType.SHIP_OR_RETIRE
        and str(details.get("support_class") or "") != "technical"
        and "repin" not in details
    )


def _pin_diff(spec: Mapping[str, Any]) -> dict[str, str] | None:
    """The resolved pin diff the item already carries, if any."""
    updates = spec.get("updates") if isinstance(spec.get("updates"), Mapping) else {}
    deterministic = (
        updates.get("deterministic")
        if isinstance(updates.get("deterministic"), Mapping)
        else {}
    )
    item_repin = spec.get("repin") if isinstance(spec.get("repin"), Mapping) else {}
    for candidate in (
        deterministic.get("proposed_change"),
        updates.get("proposed_change"),
        item_repin.get("pin"),
    ):
        if not isinstance(candidate, Mapping):
            continue
        old = str(candidate.get("from") or "").strip()
        new = str(candidate.get("to") or "").strip()
        if old and new and old != new:
            return {"field": str(candidate.get("field") or ""), "from": old, "to": new}
    return None


def pin_of(item: Any) -> dict[str, str] | None:
    """The resolved old → new pin a card carries, if any."""
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    return _pin_diff(spec)


def is_recipe_path(recipe_path: Any) -> bool:
    """True when a re-pin target is a recipe YAML the lane can validate and boot."""
    return Path(str(recipe_path or "").strip()).suffix.lower() in {".yaml", ".yml"}


def pin_key(pin: Mapping[str, Any] | None) -> tuple[str, str, str] | None:
    """A pin's identity: every field, so two cards group only on an identical move."""
    if not isinstance(pin, Mapping):
        return None
    old = str(pin.get("from") or "").strip()
    new = str(pin.get("to") or "").strip()
    if not old or not new or old == new:
        return None
    return (str(pin.get("field") or "").strip(), old, new)


def _spec_of(item_or_spec: Any) -> Mapping[str, Any]:
    """The spec mapping of an item, or the mapping itself."""
    if isinstance(item_or_spec, Mapping):
        return item_or_spec
    spec = getattr(item_or_spec, "spec", None)
    return spec if isinstance(spec, Mapping) else {}


def _repin_block(item_or_spec: Any) -> Mapping[str, Any]:
    block = _spec_of(item_or_spec).get("repin")
    return block if isinstance(block, Mapping) else {}


def trigger_of(item_or_spec: Any) -> dict[str, Any] | None:
    """The card's ``spec.repin.trigger``, or ``None`` when it carries none."""
    trigger = _repin_block(item_or_spec).get("trigger")
    return dict(trigger) if isinstance(trigger, Mapping) else None


def trigger_refs(trigger: Mapping[str, Any] | None) -> list[str]:
    """The trigger's ref: one string, or the list of CVEs/advisories a pin patches."""
    if not isinstance(trigger, Mapping):
        return []
    ref = trigger.get("ref")
    values = ref if isinstance(ref, list) else [ref]
    return [str(value).strip() for value in values if str(value or "").strip()]


def _unresolvable_class(spec: Mapping[str, Any]) -> str:
    """The census class of an unresolvable finding the card was created from, or ""."""
    updates = spec.get("updates") if isinstance(spec.get("updates"), Mapping) else {}
    deterministic = (
        updates.get("deterministic")
        if isinstance(updates.get("deterministic"), Mapping)
        else {}
    )
    candidates = [str(deterministic.get("check_class") or "")]
    for row in updates.get("evidence") or []:
        if isinstance(row, Mapping):
            candidates.append(str(row.get("class") or ""))
    return next((c for c in candidates if c.endswith("-unresolvable")), "")


def _trigger_error(trigger: Mapping[str, Any] | None, spec: Mapping[str, Any]) -> str:
    """The stable code for a missing or malformed trigger; ``""`` when it is valid."""
    if not isinstance(trigger, Mapping) or not trigger:
        return NO_TRIGGER
    kind = str(trigger.get("kind") or "").strip().lower()
    if kind not in TRIGGER_KINDS:
        return INVALID_TRIGGER
    if not str(trigger.get("reason") or "").strip():
        return INVALID_TRIGGER
    refs = trigger_refs(trigger)
    if not refs:
        return INVALID_TRIGGER
    if kind == "security" and not all(CVE_RE.match(ref) for ref in refs):
        return INVALID_TRIGGER
    if kind == "repair" and not _unresolvable_class(spec):
        return INVALID_TRIGGER
    return ""


def trigger_error(item_or_spec: Any) -> str:
    """``""`` when the card carries a well-formed trigger; else its refusal code."""
    spec = _spec_of(item_or_spec)
    return _trigger_error(trigger_of(spec), spec)


TRIGGER_REFUSAL_DETAILS: dict[str, str] = {
    NO_TRIGGER: (
        "the card names no trigger: a re-pin needs a security fix or a measured "
        "serve improvement, never drift alone"
    ),
    INVALID_TRIGGER: (
        "the trigger is malformed: it needs kind security|improvement|repair|operator, "
        "a CVE/advisory ref (security) or a receipt/finding ref, and a reason; repair "
        "only for a pin that no longer resolves"
    ),
}


def trigger_detail(code: str) -> str:
    """The sentence a refusal code shows on the card."""
    return TRIGGER_REFUSAL_DETAILS.get(code, code)


def quality_noise_floor(item_or_spec: Any) -> tuple[str, float] | None:
    """The stated paired quality cell and its noise floor, when the card states one."""
    quality = _repin_block(item_or_spec).get("quality")
    if not isinstance(quality, Mapping):
        return None
    cell = str(quality.get("cell") or "").strip()
    floor = quality.get("noise_floor")
    if not cell or isinstance(floor, bool) or not isinstance(floor, (int, float)):
        return None
    return cell, float(floor)


def security_authorization(item_or_spec: Any) -> dict[str, Any] | None:
    """The operator's recorded CVSS>7 authorization for this card, if any."""
    block = _repin_block(item_or_spec).get("security_authorization")
    return dict(block) if isinstance(block, Mapping) else None


def _security_refs(item_or_spec: Any) -> list[str]:
    """The CVEs a security (or operator) trigger asks the feed about."""
    trigger = trigger_of(item_or_spec)
    if not isinstance(trigger, Mapping):
        return []
    kind = str(trigger.get("kind") or "").strip().lower()
    refs = [ref for ref in trigger_refs(trigger) if CVE_RE.match(ref)]
    if kind != "security":
        # An operator trigger may cite release notes; its declared CVE block is
        # the security evidence when the refs are not advisory ids.
        declared = security.declared(_spec_of(item_or_spec).get("security"))
        refs = refs or declared
    return refs


def _verified_security(db: Any, item_or_spec: Any) -> dict[str, Any]:
    refs = _security_refs(item_or_spec)
    if not refs:
        return {}
    return security.verify(_state_dir(db) if db is not None else None, refs)


def authorization_needed(
    db: Any, item: Any
) -> tuple[dict[str, Any], dict[str, str] | None] | None:
    """A verified CVSS>7 security re-pin with no recorded authorization.

    Returns ``(verified, pin)``; ``None`` when no authorization is required, when
    the refs do not verify (the decision refuses then), or when one is recorded.
    """
    trigger = trigger_of(item)
    if not isinstance(trigger, Mapping):
        return None
    if str(trigger.get("kind") or "").strip().lower() not in {"security", "operator"}:
        return None
    if security_authorization(item):
        return None
    verified = _verified_security(db, item)
    if not verified.get("evidence"):
        return None
    scores = [float(entry.get("cvss") or 0.0) for entry in verified["evidence"]]
    if not scores or max(scores) <= SECURITY_AUTHORIZATION_CVSS:
        return None
    return verified, _pin_diff(_spec_of(item))


def _record_security_authorization(
    db: Any,
    item: Any,
    verified: Mapping[str, Any],
    *,
    actor: str,
    gate_id: str = "",
) -> Any:
    """Record the in-budget authorization on the card's spec; no owner ask."""
    from .models import utc_now_iso

    cves = [str(entry.get("cve") or "") for entry in verified.get("evidence") or []]
    max_cvss = max(float(entry.get("cvss") or 0.0) for entry in verified["evidence"])
    current = db.get_item(item.id) or item
    spec = dict(current.spec) if isinstance(current.spec, Mapping) else {}
    block = dict(spec.get("repin")) if isinstance(spec.get("repin"), Mapping) else {}
    if block.get("security_authorization"):
        return current
    block["security_authorization"] = {
        "actor": actor,
        "at": utc_now_iso(),
        "gate": gate_id,
        "max_cvss": max_cvss,
        "cves": cves,
        "automatic": True,
    }
    spec["repin"] = block
    updated = db.update_item(current.id, expected_version=current.version, spec=spec, actor=actor)
    db.append_event(
        "item",
        item.id,
        "item.repin_security_authorized",
        actor=actor,
        payload={
            "gate_id": gate_id,
            "cves": cves,
            "max_cvss": max_cvss,
            "automatic": True,
        },
    )
    return updated


def route_security_to_resolver(
    db: Any,
    item: Any,
    verified: Mapping[str, Any],
    pin: Mapping[str, Any] | None,
    *,
    actor: str,
    cfg: Any = None,
) -> Any:
    """Hand a CVSS>7 security re-pin to the resolver; never the owner inbox."""
    from . import gates as gates_mod
    from .models import GateStatus, Stage

    for gate in db.list_gates(item_id=item.id):
        details = gate.details if isinstance(gate.details, Mapping) else {}
        if (
            gate.gate_type is GateType.FAILURE_TRIAGE
            and gate.status.value in {"pending", "deferred"}
            and (
                "repin_authorization" in details
                or str(details.get("boundary") or "") == "security"
            )
        ):
            return gate  # one card per card: a second approval would say nothing new
    cves = [str(entry.get("cve") or "") for entry in verified.get("evidence") or []]
    max_cvss = max(float(entry.get("cvss") or 0.0) for entry in verified["evidence"])
    where = str(item.recipe_path or item.title)
    summary = (
        f"Verify the security re-pin patch for {where}: {', '.join(cves)} (CVSS {max_cvss:g})"
    )[:300]
    details = {
        "stage": Stage.PRE_PRODUCTION.value,
        "origin": "security_triage",
        "support_class": "technical",
        "cves": cves,
        "max_cvss": max_cvss,
        "recipe_path": item.recipe_path,
        "pin": dict(pin) if isinstance(pin, Mapping) else {},
        "repin_authorization": {"cves": cves, "max_cvss": max_cvss},
        "question": (
            f"Decide the patch for {where}: booting it runs candidate code that pairs "
            f"{', '.join(cves)} (CVSS {max_cvss:g})."
        ),
    }
    gate = db.open_gate(
        item.id,
        GateType.FAILURE_TRIAGE,
        summary,
        details=details,
        actor=actor,
        pause_item=True,
        initial_status=GateStatus.DEFERRED,
    )
    refreshed = _record_security_authorization(
        db, db.get_item(item.id) or item, verified, actor=actor, gate_id=gate.id
    )
    gates_mod.route_technical_escalation(
        db,
        gate,
        refreshed,
        signature=f"security re-pin CVSS {max_cvss:g}: {', '.join(cves)}",
        evidence={
            "cves": cves,
            "max_cvss": max_cvss,
            "recipe_path": item.recipe_path,
            "verified": dict(verified),
        },
        details=details,
        cfg=cfg,
        actor=actor,
    )
    return db.get_gate(gate.id) or gate



def base_tolerance_pct(item: Any) -> float:
    """The stated tolerance before security: the item's own, else the factory's."""
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block = spec.get("repin") if isinstance(spec.get("repin"), Mapping) else {}
    value = block.get("tolerance_pct")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return TOLERANCE_PCT


def security_tolerance(block: Mapping[str, Any] | None) -> float:
    """The band a verified security block licenses, floored at 5 and capped at 15.

    Only resolved evidence counts: an unverified CVE is absent from ``evidence``
    and adds nothing. A KEV hit adds five points on top of the CVSS curve.
    """
    band = TOLERANCE_PCT
    evidence = block.get("evidence") if isinstance(block, Mapping) else None
    for entry in evidence if isinstance(evidence, list) else []:
        if not isinstance(entry, Mapping):
            continue
        cvss = entry.get("cvss")
        if isinstance(cvss, bool) or not isinstance(cvss, (int, float)):
            continue
        score = float(cvss)
        kev = bool(entry.get("kev"))
        if score >= 7.0:
            band = max(band, TOLERANCE_PCT + 2.0 + (score - 7.0) + (5.0 if kev else 0.0))
        elif kev:
            band = max(band, 10.0)
    return min(band, SECURITY_TOLERANCE_CEILING_PCT)


def tolerance_pct(item: Any) -> float:
    """The band actually used: the item's own or the factory's, widened by verified security."""
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block = spec.get("security") if isinstance(spec.get("security"), Mapping) else None
    return max(base_tolerance_pct(item), security_tolerance(block))


def retest_of(item: Any) -> dict[str, Any] | None:
    """The workspace probe a re-pin card carries: ``{original, pin}``."""
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block = spec.get("retest")
    return dict(block) if isinstance(block, Mapping) else None


def apply_pin(text: str, pin: Mapping[str, str]) -> str | None:
    """Rewrite the one line that carries the old pin to the card's new pin.

    Returns the new text, or ``None`` when no single line matches — the caller
    then has to author the pin (an agent turn or a human), never guess.
    """
    old = str(pin.get("from") or "").strip()
    new = str(pin.get("to") or "").strip()
    if not old or not new or old == new:
        return None
    field = str(pin.get("field") or "").strip()
    if field == "container":
        patterns = [_CONTAINER_LINE]
    elif field in {"", "model", "model_revision"}:
        patterns = [_MODEL_REVISION_LINE]
    else:
        patterns = [
            re.compile(
                rf"^(?P<prefix>[ \t]*(?:ARG[ \t]+)?{re.escape(field)}[ \t]*[=:][ \t]*)"
                r"(?P<value>\S+)[ \t]*$",
                re.MULTILINE,
            )
        ]
    for pattern in patterns:
        matches = list(pattern.finditer(text))
        if len(matches) != 1:
            continue
        match = matches[0]
        current = match.group("value")
        if current != old and not current.endswith(old):
            continue
        return text[: match.start("value")] + new + text[match.end("value") :]
    return None


def pin_present(text: str, pin: Mapping[str, str]) -> bool:
    """True when the file carries the card's new pin value."""
    new = str(pin.get("to") or "").strip()
    return bool(new) and new in text


def retest_probe(
    recipe_rel: str, text: str, pin: Mapping[str, str]
) -> tuple[str, str] | None:
    """The workspace-only probe: the recipe with the new pin, beside the original."""
    updated = apply_pin(text, pin)
    if updated is None or updated == text:
        return None
    path = Path(recipe_rel)
    return str(path.with_name(f"zz-{path.stem}-retest{path.suffix}")), updated


def refusal_block(reason: str) -> dict[str, str]:
    """Split a ``decide`` refusal into its stable code and the card's sentence."""
    code, _, detail = str(reason).partition(": ")
    return {"code": code, "detail": detail}


def resolved_pin(text: str) -> dict[str, str]:
    """The pin a recipe actually names: its container digest and model revision."""
    out: dict[str, str] = {}
    container = _CONTAINER_LINE.search(text)
    if container is not None:
        ref = container.group("value")
        out["container"] = ref
        token = _SHA_TOKEN.search(ref)
        if token is not None:
            out["digest"] = token.group(0)
            if not out["digest"].startswith("sha256:"):
                out["digest"] = f"sha256:{out['digest']}"
    revision = _MODEL_REVISION_LINE.search(text)
    if revision is not None:
        out["model_revision"] = revision.group("value")
    return out


def cell_rate(cell: Any) -> float | None:
    """The lane's own index unit: decode tok/s, or req/s for a prefill-only decision arm."""
    if not isinstance(cell, Mapping):
        return None
    for key in ("tg_ts_mean", "tg_ts", "units_per_sec", "req_per_sec"):
        value = cell.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    return None


def pair_cell(candidate: Mapping[str, Any], baseline: Mapping[str, Any]) -> Any:
    """The lowest ladder rung both payloads measured, or ``None``."""
    def _rungs(payload: Mapping[str, Any]) -> set[Any]:
        cells = payload.get("cells") if isinstance(payload.get("cells"), list) else []
        return {
            cell.get("concurrency")
            for cell in cells
            if cell_rate(cell) is not None
        }

    common = sorted(
        (rung for rung in _rungs(candidate) & _rungs(baseline) if isinstance(rung, int))
    )
    return common[0] if common else None


def aggregate_cells(payloads: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Mean each ladder rung across a pair's legs into one measured payload."""
    legs = [p for p in payloads if isinstance(p, Mapping)]
    if not legs:
        return {"ok": False, "detail": "no legs to aggregate", "cells": []}
    rungs: dict[Any, list[Mapping[str, Any]]] = {}
    for payload in legs:
        cells = payload.get("cells") if isinstance(payload.get("cells"), list) else []
        for cell in cells:
            if not isinstance(cell, Mapping):
                continue
            if cell_rate(cell) is None:
                continue
            rungs.setdefault(cell.get("concurrency"), []).append(cell)
    mean_cells: list[dict[str, Any]] = []
    for concurrency, cells in rungs.items():
        first = dict(cells[0])
        values = [cell_rate(c) or 0.0 for c in cells]
        if any("tg_ts_mean" in c or "tg_ts" in c for c in cells):
            first["tg_ts_mean"] = sum(values) / len(values)
            first["tg_ts_median"] = sum(
                float(c.get("tg_ts_median", c.get("tg_ts_mean", c.get("tg_ts"))))
                for c in cells
            ) / len(cells)
        elif all("units_per_sec" in c and "req_per_sec" not in c for c in cells):
            first["units_per_sec"] = sum(values) / len(values)
        else:
            first["req_per_sec"] = sum(values) / len(values)
        first["samples"] = sum(int(c.get("samples") or 0) for c in cells)
        first["aggregated_legs"] = len(cells)
        mean_cells.append(first)
    mean_cells.sort(key=lambda cell: cell.get("concurrency") or 0)
    if not mean_cells:
        # No rung was measured: carry the legs' own diagnostics so the receipt
        # names the failing surface instead of only "decision.cells is empty".
        details: list[str] = []
        errors: list[str] = []
        for payload in legs:
            detail = payload.get("detail")
            if isinstance(detail, str) and detail.strip() and detail.strip() not in details:
                details.append(detail.strip())
            for item in payload.get("errors") or []:
                if isinstance(item, str) and item.strip() and item.strip() not in errors:
                    errors.append(item.strip())
        return {
            "ok": False,
            "cells": [],
            "detail": "; ".join(details) if details else "no ladder rung measured",
            "errors": errors[:10] or details[:10],
            "aggregate": "mean",
            "legs": len(legs),
            "rungs": 0,
        }
    result: dict[str, Any] = {
        "ok": True,
        "cells": mean_cells,
        "aggregate": "mean",
        "legs": len(legs),
        "rungs": len(mean_cells),
    }
    working = [leg.get("working_conditions") for leg in legs]
    if working and all(isinstance(wc, Mapping) for wc in working):
        cold_agg = aggregate_cells([wc.get("cold", {}) for wc in working])  # type: ignore[union-attr]
        warm_agg = aggregate_cells([wc.get("warm", {}) for wc in working])  # type: ignore[union-attr]
        preheats = [wc.get("preheat") for wc in working if isinstance(wc.get("preheat"), Mapping)]
        merged_preheat: dict[str, Any] = {}
        if preheats and len(preheats) == len(working):
            first_preheat = dict(preheats[0])
            total_requests = sum(int(p.get("requests") or 0) for p in preheats)
            total_completed = sum(int(p.get("completed") or 0) for p in preheats)
            first_preheat["requests"] = total_requests
            first_preheat["completed"] = total_completed
            first_preheat["failed"] = max(0, total_requests - total_completed)
            first_preheat["ok"] = (
                total_requests > 0
                and total_completed == total_requests
                and all(p.get("ok") is True for p in preheats)
            )
            first_preheat["elapsed_s"] = round(
                sum(float(p.get("elapsed_s") or 0.0) for p in preheats), 4
            )
            first_preheat["telemetry"] = {
                **(first_preheat.get("telemetry") or {}),
                "legs": [p.get("telemetry") for p in preheats],
            }
            merged_preheat = first_preheat
        first_wc = working[0]
        context = dict(first_wc.get("context") or {})  # type: ignore[union-attr]
        telemetry = dict(context.get("telemetry") or {})
        telemetry["legs"] = len(working)
        context["telemetry"] = telemetry
        result["working_conditions"] = {
            "methodology": first_wc.get("methodology"),  # type: ignore[union-attr]
            "primary": first_wc.get("primary"),  # type: ignore[union-attr]
            "order": first_wc.get("order"),  # type: ignore[union-attr]
            "cold": cold_agg,
            "warm": warm_agg,
            "preheat": merged_preheat,
            "context": context,
        }
        result["ok"] = bool(
            result["ok"]
            and cold_agg.get("ok")
            and warm_agg.get("ok")
            and merged_preheat.get("ok")
        )
    return result


def banded_quality(
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
    tolerance: float,
) -> dict[str, Any]:
    """Copy the candidate's quality payload with each cell's band taken from the baseline.

    The band is the baseline's own score minus the stated tolerance — the owner's
    "tests fine" read from the same-window baseline, never an invented constant.
    """
    out = dict(candidate)
    axes = out.get("axes") if isinstance(out.get("axes"), Mapping) else None
    base_axes = (
        baseline.get("axes") if isinstance(baseline.get("axes"), Mapping) else {}
    )
    if axes is None:
        return out
    scored: dict[str, Any] = {}
    for name, axis in axes.items():
        cell = dict(axis) if isinstance(axis, Mapping) else axis
        score = cell.get("score") if isinstance(cell, Mapping) else None
        base = base_axes.get(name) if isinstance(base_axes, Mapping) else None
        base_score = base.get("score") if isinstance(base, Mapping) else None
        if (
            isinstance(cell, Mapping)
            and isinstance(score, (int, float))
            and not isinstance(score, bool)
            and isinstance(base_score, (int, float))
            and not isinstance(base_score, bool)
        ):
            cell["band"] = round(float(base_score) * (1.0 - tolerance / 100.0), 4)
        scored[name] = cell
    out["axes"] = scored
    out["bands_from"] = "paired_baseline"
    return out


def _yaml_scalar(value: Any) -> str:
    """A YAML scalar that reads back as the same value; JSON quoting is valid YAML."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"{float(value):g}" if isinstance(value, float) else str(value)
    text = str(value)
    if not text:
        return '""'
    if _YAML_NEEDS_QUOTE.search(text) or text != text.strip():
        return json.dumps(text)
    return text


def _security_lines(block: Mapping[str, Any]) -> list[str]:
    """The ``metadata.security`` sub-block as YAML lines relative to ``security:``."""
    out: list[str] = []
    cves = [str(cve).strip() for cve in block.get("cves") or [] if str(cve).strip()]
    if cves:
        out.append("cves:")
        out.extend(f"  - {_yaml_scalar(cve)}" for cve in cves)
    else:
        out.append("cves: []")
    max_cvss = block.get("max_cvss")
    if isinstance(max_cvss, (int, float)) and not isinstance(max_cvss, bool):
        out.append(f"max_cvss: {_yaml_scalar(float(max_cvss))}")
    out.append(f"kev: {'true' if block.get('kev') else 'false'}")
    evidence = [e for e in block.get("evidence") or [] if isinstance(e, Mapping)]
    if evidence:
        out.append("evidence:")
        for entry in evidence:
            out.append(f"  - cve: {_yaml_scalar(entry.get('cve', ''))}")
            out.append(f"    cvss: {_yaml_scalar(float(entry.get('cvss') or 0.0))}")
            out.append(f"    kev: {'true' if entry.get('kev') else 'false'}")
            out.append(f"    source: {_yaml_scalar(entry.get('source', ''))}")
            out.append(f"    fetched_at: {_yaml_scalar(entry.get('fetched_at', ''))}")
    regression = block.get("regression")
    if isinstance(regression, Mapping):
        out.append("regression:")
        pin = regression.get("pin")
        if isinstance(pin, Mapping):
            out.append("  pin:")
            for key in ("field", "from", "to"):
                if pin.get(key):
                    out.append(f"    {key}: {_yaml_scalar(pin[key])}")
        for key in (
            "metric",
            "cell",
            "measured",
            "baseline",
            "delta_pct",
            "tolerated_pct",
            "receipt_id",
            "pr_number",
        ):
            value = regression.get(key)
            if value is not None and value != "":
                out.append(f"  {key}: {_yaml_scalar(value)}")
    return out


def declare_security(text: str, block: Mapping[str, Any]) -> str | None:
    """Rewrite ``metadata.security`` in a recipe's text; ``None`` when the shape is ambiguous.

    Autofactory is stdlib-only, so this is text surgery beside ``apply_pin``: a
    single top-level ``metadata:`` mapping with no ``security:`` child gets one
    inserted, an existing child is replaced, and anything else (an inline
    mapping, two ``metadata`` keys, a nested ``security``) is refused rather
    than guessed.
    """
    rendered = _security_lines(block)
    lines = text.splitlines()
    metadata = [i for i, line in enumerate(lines) if re.match(r"^metadata:\s*(#.*)?$", line)]
    if len(metadata) > 1:
        return None
    if any(re.match(r"^metadata:\s*\S", line) for line in lines):
        return None
    if not metadata:
        body = "\n".join(["metadata:", "  security:", *(f"    {line}" for line in rendered)])
        return text.rstrip("\n") + "\n\n" + body + "\n"
    start = metadata[0]
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i] and not lines[i][0].isspace():
            end = i
            break
    children = [
        i for i in range(start + 1, end) if re.match(r"^  security:\s*(#.*)?$", lines[i])
    ]
    if len(children) > 1:
        return None
    if any(
        re.match(r"^\s+security:", lines[i]) and not re.match(r"^  security:", lines[i])
        for i in range(start + 1, end)
    ):
        return None
    if any(re.match(r"^  security:\s*\S", lines[i]) for i in range(start + 1, end)):
        return None
    new = ["  security:", *(f"    {line}" for line in rendered)]
    if children:
        first = children[0]
        stop = end
        for i in range(first + 1, end):
            if lines[i].strip() and not lines[i].startswith("    "):
                stop = i
                break
        lines[first:stop] = new
    else:
        lines[start + 1 : start + 1] = new
    return "\n".join(lines) + "\n"


def paired_regression(db: Any, block: Mapping[str, Any]) -> dict[str, Any] | None:
    """The paired cell's regression below the factory band, if it regressed.

    Only a security-widened band can let such a card ship, so a non-``None``
    result is exactly the tolerated regression the recipe and lane README declare.
    """
    performance = block.get("performance") if isinstance(block, Mapping) else None
    if not isinstance(performance, Mapping):
        return None
    cell = performance.get("cell")
    candidate = db.get_receipt(str(performance.get("candidate_receipt") or ""))
    baseline = db.get_receipt(str(performance.get("baseline_receipt") or ""))
    if candidate is None or baseline is None:
        return None
    cand_tp = candidate.throughput if isinstance(candidate.throughput, Mapping) else {}
    base_tp = baseline.throughput if isinstance(baseline.throughput, Mapping) else {}
    measured = _cell_tg(cand_tp, cell)
    base = _cell_tg(base_tp, cell)
    if measured is None or base is None or base <= 0:
        return None
    delta = (measured - base) / base * 100.0
    if delta >= -TOLERANCE_PCT:
        return None
    tolerance = performance.get("tolerance_pct")
    return {
        "metric": _cell_unit(cand_tp, cell),
        "cell": cell,
        "measured": round(measured, 3),
        "baseline": round(base, 3),
        "delta_pct": round(delta, 2),
        "tolerated_pct": float(tolerance) if isinstance(tolerance, (int, float)) else TOLERANCE_PCT,
        "receipt_id": candidate.id,
    }


def _boot_block(receipts: list[Any]) -> dict[str, str] | None:
    for receipt in reversed(receipts):
        if str(receipt.boot_verdict or "").strip():
            return {"receipt": receipt.id}
    return None


def _quality_block(receipts: list[Any]) -> dict[str, Any] | None:
    """The lane's recorded quality statement: a banded cell, or a stated exemption."""
    for receipt in reversed(receipts):
        if not receipt.measured:
            continue
        quality = receipt.quality if isinstance(receipt.quality, Mapping) else {}
        if str(quality.get("not_applicable") or "").strip():
            return {
                "not_applicable": str(quality["not_applicable"]).strip(),
                "recorded_by": str(quality.get("recorded_by") or "lane").strip(),
            }
        axes = quality.get("axes") if isinstance(quality.get("axes"), Mapping) else {}
        for cell, axis in axes.items():
            band = axis.get("band") if isinstance(axis, Mapping) else None
            if isinstance(band, (int, float)) and not isinstance(band, bool):
                return {"receipt": receipt.id, "cell": str(cell), "band": float(band)}
    return None


def _performance_block(receipts: list[Any]) -> dict[str, Any] | None:
    """The candidate receipt's own recorded pairing with a same-window baseline."""
    for receipt in reversed(receipts):
        if not receipt.measured:
            continue
        throughput = receipt.throughput if isinstance(receipt.throughput, Mapping) else {}
        paired = throughput.get("paired_baseline")
        if not isinstance(paired, Mapping):
            continue
        return {
            "candidate_receipt": receipt.id,
            "baseline_receipt": str(paired.get("receipt_id") or "").strip(),
            "design": str(paired.get("design") or "").strip().lower(),
            "cell": paired.get("cell"),
            "tolerance_pct": paired.get("tolerance_pct"),
        }
    return None


def evidence(db: Any, item: Any) -> dict[str, Any]:
    """The evidence block the producer records on a re-pin's ship card.

    Everything is read off the item's own receipts and spec: no card inherits
    another card's boot. The verified security block and both bands ride along
    so the decision can recompute the policy band from the recorded facts.
    """
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block: dict[str, Any] = {}
    pin = _pin_diff(spec)
    if pin:
        block["pin"] = pin
    block["base_tolerance_pct"] = base_tolerance_pct(item)
    block["tolerance_pct"] = tolerance_pct(item)
    declared = security.declared(spec.get("security"))
    if declared:
        block["security"] = dict(spec["security"])
    receipts = db.list_receipts(item_id=item.id)
    boot = _boot_block(receipts)
    if boot:
        block["boot_receipt"] = boot["receipt"]
    quality = _quality_block(receipts)
    if quality:
        block["quality"] = quality
    performance = _performance_block(receipts)
    if performance:
        block["performance"] = performance
    trigger = trigger_of(item)
    if trigger:
        block["trigger"] = trigger
    return block


def _state_dir(db: Any) -> Path | None:
    """The daemon state dir beside ``factory.db``; ``None`` for an in-memory DB."""
    path = getattr(db, "db_path", None)
    if path is None or str(path) == ":memory:":
        return None
    return Path(path).parent


def _pin_token(value: str) -> str:
    match = _SHA_TOKEN.search(value)
    return match.group(0) if match else value.strip()


def _cell_tg(throughput: Mapping[str, Any], cell: Any) -> float | None:
    """The paired cell's rate in the lane's own unit (decode tok/s, req/s for decision)."""
    cells = throughput.get("cells") if isinstance(throughput.get("cells"), list) else []
    for row in cells:
        if isinstance(row, Mapping) and row.get("concurrency") == cell:
            return cell_rate(row)
    return None


def _cell_unit(throughput: Mapping[str, Any], cell: Any) -> str:
    """The cell's own unit, for a refusal the lane's owner can read."""
    cells = throughput.get("cells") if isinstance(throughput.get("cells"), list) else []
    for row in cells:
        if isinstance(row, Mapping) and row.get("concurrency") == cell:
            return "tok/s" if ("tg_ts_mean" in row or "tg_ts" in row) else "req/s"
    return "rate"


@dataclass(frozen=True)
class Outcome:
    """One evidence verdict: what the receipts prove, in the policy's vocabulary."""

    verdict: str  # ship | retire | incomplete | authorize
    metric: str = ""
    code: str = ""
    detail: str = ""
    cell: Any = None
    unit: str = ""
    candidate: float | None = None
    baseline: float | None = None
    delta_pct: float | None = None
    threshold_pct: float | None = None
    noise_floor: float | None = None
    receipts: tuple[str, ...] = ()
    trigger: str = ""
    security: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Only what is known: a card never shows a fabricated zero."""
        out: dict[str, Any] = {"verdict": self.verdict}
        for key in (
            "metric",
            "code",
            "detail",
            "cell",
            "unit",
            "candidate",
            "baseline",
            "delta_pct",
            "threshold_pct",
            "noise_floor",
            "trigger",
        ):
            value = getattr(self, key)
            if value not in ("", None):
                out[key] = value
        if self.receipts:
            out["receipts"] = list(self.receipts)
        return out

    def note(self) -> str:
        """The one line a disposition shows: the measured delta or the refusal sentence."""
        threshold = float(self.threshold_pct or TOLERANCE_PCT)
        if self.metric == "performance" and self.delta_pct is not None:
            if self.delta_pct >= threshold:
                return (
                    f"{self.delta_pct:+.2f}% at c{self.cell}, above the "
                    f"{threshold:g}% threshold"
                )
            return (
                f"neutral: {self.delta_pct:+.2f}% at c{self.cell}, inside the "
                f"{threshold:g}% threshold"
            )
        if self.metric == "quality" and self.delta_pct is not None:
            return (
                f"cell {self.cell} gained {self.delta_pct:+.3f} over its "
                f"{float(self.noise_floor or 0.0):g} noise floor"
            )
        return self.detail or self.code or self.verdict


def _paired_rates(
    db: Any, block: Mapping[str, Any]
) -> tuple[Any, Any, Any, float | None, str] | Outcome:
    """The paired candidate/baseline receipts, their shared cell and the delta."""
    performance = block.get("performance") if isinstance(block.get("performance"), Mapping) else {}
    design = str(performance.get("design") or "").strip().lower()
    baseline_id = str(performance.get("baseline_receipt") or "").strip()
    candidate_id = str(performance.get("candidate_receipt") or "").strip()
    cell = performance.get("cell")
    tolerance = performance.get("tolerance_pct")
    if (
        design not in PAIRED_DESIGNS
        or not baseline_id
        or not candidate_id
        or cell is None
        or not isinstance(tolerance, (int, float))
        or isinstance(tolerance, bool)
    ):
        return Outcome(
            "incomplete",
            code=MISSING_PAIRED_BASELINE,
            detail="no same-window paired baseline (abba or interleaved) is recorded",
        )
    candidate = db.get_receipt(candidate_id)
    baseline = db.get_receipt(baseline_id)
    cand_tg = (
        _cell_tg(candidate.throughput, cell)
        if candidate is not None and isinstance(candidate.throughput, Mapping)
        else None
    )
    base_tg = (
        _cell_tg(baseline.throughput, cell)
        if baseline is not None and isinstance(baseline.throughput, Mapping)
        else None
    )
    if cand_tg is None or base_tg is None:
        return Outcome(
            "incomplete",
            code=MISSING_PAIRED_BASELINE,
            detail=f"the paired receipts carry no rate cell at concurrency {cell!r}",
        )
    unit = _cell_unit(candidate.throughput if candidate is not None else {}, cell)
    delta = (cand_tg - base_tg) / base_tg * 100.0 if base_tg > 0 else None
    return candidate, baseline, cell, delta, unit


def evaluate(db: Any, item: Any, block: Mapping[str, Any] | None = None) -> Outcome:
    """The one evidence evaluator a re-pin decision reads.

    The trigger decides the rule: a security fix inside its widened band, a
    measured improvement above +5 % (or above its paired quality noise floor), a
    repair at parity, an operator request by the same improvement rule. Parity is
    neutral: it retires with its number, never a ship gate.
    """
    spec = _spec_of(item)
    block = dict(block) if isinstance(block, Mapping) else evidence(db, item)
    trigger = (
        block.get("trigger")
        if isinstance(block.get("trigger"), Mapping)
        else trigger_of(item)
    )
    code = _trigger_error(trigger, spec)
    if code:
        # No trigger is not a measurement: retire with the code, and carry the
        # paired delta when one exists so the card shows the number it retires on.
        outcome = Outcome(
            "retire", metric="performance", code=code, detail=trigger_detail(code),
            threshold_pct=IMPROVEMENT_PCT,
        )
        paired = _paired_rates(db, block)
        if not isinstance(paired, Outcome):
            candidate, baseline, cell, delta, unit = paired
            outcome = Outcome(
                "retire", metric="performance", code=code, detail=trigger_detail(code),
                cell=cell, unit=unit, delta_pct=delta,
                threshold_pct=IMPROVEMENT_PCT,
                receipts=(candidate.id, baseline.id),
            )
        return outcome

    kind = str(trigger.get("kind") or "").strip().lower()
    refs = trigger_refs(trigger)
    base_band = block.get("base_tolerance_pct")
    if isinstance(base_band, bool) or not isinstance(base_band, (int, float)):
        base_band = base_tolerance_pct(item)
    base_band = float(base_band)

    # 1. The pin and the boot: every path needs the new pin served healthy.
    pin = block.get("pin") if isinstance(block.get("pin"), Mapping) else _pin_diff(spec)
    if pin is None:
        return Outcome("incomplete", code=MISSING_PIN_DIFF,
                       detail="the card names no old → new pin")
    old = str(pin.get("from") or "").strip()
    new = str(pin.get("to") or "").strip()
    if not old or not new or old == new:
        return Outcome("incomplete", code=MISSING_PIN_DIFF,
                       detail="the pin diff is not resolved")
    boot_id = str(block.get("boot_receipt") or "").strip()
    boot = db.get_receipt(boot_id) if boot_id else None
    if boot is None:
        return Outcome("incomplete", code=MISSING_BOOT_RECEIPT,
                       detail="no boot receipt is recorded for the new pin")
    if str(boot.boot_verdict or "").strip() != "healthy":
        return Outcome(
            "incomplete", code=BOOT_UNHEALTHY,
            detail=f"the boot receipt verdict is {str(boot.boot_verdict or 'absent')!r}",
        )
    served = f"{boot.image_digest or ''} {boot.model_revision or ''}"
    if _pin_token(new) not in served:
        return Outcome("incomplete", code=BOOT_UNHEALTHY,
                       detail="the boot receipt does not record the new pin")

    # 2. The quality cell: a scored regression blocks every path that ships.
    security_refs = _security_refs(item)
    security_path = kind == "security" or (kind == "operator" and bool(security_refs))
    quality = block.get("quality") if isinstance(block.get("quality"), Mapping) else {}
    noise = (
        quality_noise_floor(item)
        if kind in {"improvement", "operator"} and not security_path
        else None
    )
    if not noise and not str(quality.get("not_applicable") or "").strip():
        q_receipt_id = str(quality.get("receipt") or "").strip()
        q_receipt = db.get_receipt(q_receipt_id) if q_receipt_id else None
        q_cell = str(quality.get("cell") or "").strip()
        band = quality.get("band")
        axes = (
            q_receipt.quality.get("axes")
            if q_receipt is not None and isinstance(q_receipt.quality, Mapping)
            else None
        )
        axis = axes.get(q_cell) if isinstance(axes, Mapping) else None
        score = axis.get("score") if isinstance(axis, Mapping) else None
        if (
            q_receipt is None
            or not q_cell
            or not isinstance(band, (int, float))
            or isinstance(band, bool)
            or not isinstance(score, (int, float))
            or isinstance(score, bool)
        ):
            return Outcome(
                "incomplete", code=MISSING_QUALITY_CELL,
                detail="no quality cell with its band is recorded for this arm",
            )
        if float(score) < float(band):
            return Outcome(
                "retire", metric="quality", code=QUALITY_REGRESSION,
                detail=f"cell {q_cell} scored {float(score):.3f} below its band "
                       f"{float(band):.3f}",
                cell=q_cell, candidate=float(score), baseline=float(band),
                threshold_pct=base_band,
            )

    # 3. The paired measurement: mandatory for every re-pin, security included.
    paired = _paired_rates(db, block)
    if isinstance(paired, Outcome):
        return paired
    candidate, baseline, cell, delta, unit = paired
    receipts = (candidate.id, baseline.id)

    def _performance(
        verdict: str, code: str, detail: str, threshold: float,
        security: dict[str, Any] | None = None,
    ) -> Outcome:
        return Outcome(
            verdict, metric="performance", code=code, detail=detail, cell=cell,
            unit=unit, candidate=_cell_tg(candidate.throughput, cell),
            baseline=_cell_tg(baseline.throughput, cell), delta_pct=delta,
            threshold_pct=threshold, receipts=receipts, trigger=kind,
            security=dict(security) if security else {},
        )

    if security_path:
        verified = security.verify(_state_dir(db), security_refs)
        if not verified.get("evidence") or verified.get("unverified"):
            reasons = ", ".join(
                f"{row.get('cve')} ({row.get('reason')})"
                for row in verified.get("unverified") or []
            )
            return Outcome(
                "incomplete", metric="security", code=UNVERIFIED_SECURITY_TRIGGER,
                detail=(f"{', '.join(security_refs)} resolved to no advisory"
                        + (f": {reasons}" if reasons else ""))[:400],
                receipts=receipts,
            )
        band = security_tolerance(verified)
        max_cvss = verified.get("max_cvss")
        if (
            isinstance(max_cvss, (int, float))
            and float(max_cvss) > SECURITY_AUTHORIZATION_CVSS
            and not security_authorization(item)
        ):
            return Outcome(
                "authorize", metric="security", code=SECURITY_AUTHORIZATION_REQUIRED,
                detail=(f"CVSS {float(max_cvss):g} on a security pin needs the "
                        "operator's authorization before any boot"),
                threshold_pct=band, receipts=receipts, trigger=kind,
                security=dict(verified),
            )
        cand_rate = _cell_tg(candidate.throughput, cell)
        base_rate = _cell_tg(baseline.throughput, cell) or 0.0
        floor = base_rate * (1.0 - band / 100.0)
        if cand_rate is None or cand_rate < floor:
            return _performance(
                "retire", SECURITY_TOLERANCE_EXCEEDED,
                f"{unit} {cand_rate} is outside the security band ({band:g}%) "
                f"around {floor:.2f} {unit}",
                band, verified,
            )
        return _performance(
            "ship", "", f"security patch verified inside the {band:g}% band", band, verified
        )

    if noise is not None:
        q_cell, floor = noise
        cand_axes = candidate.quality.get("axes") if isinstance(candidate.quality, Mapping) else None
        base_axes = baseline.quality.get("axes") if isinstance(baseline.quality, Mapping) else None
        cand = cand_axes.get(q_cell) if isinstance(cand_axes, Mapping) else None
        base = base_axes.get(q_cell) if isinstance(base_axes, Mapping) else None
        cand_score = cand.get("score") if isinstance(cand, Mapping) else None
        base_score = base.get("score") if isinstance(base, Mapping) else None
        if not isinstance(cand_score, (int, float)) or not isinstance(base_score, (int, float)):
            return Outcome(
                "incomplete", metric="quality", code=MISSING_QUALITY_CELL,
                detail=f"the paired receipts carry no quality cell {q_cell!r}",
                receipts=receipts,
            )
        gain = float(cand_score) - float(base_score)
        if gain < floor - 1e-9:
            return Outcome(
                "retire", metric="quality", code=NO_MEASURABLE_QUALITY_IMPROVEMENT,
                detail=(f"cell {q_cell} gained {gain:+.3f}, below its "
                        f"{floor:g} noise floor"),
                cell=q_cell, candidate=float(cand_score), baseline=float(base_score),
                delta_pct=gain, threshold_pct=floor, noise_floor=floor,
                receipts=receipts, trigger=kind,
            )
        return Outcome(
            "ship", metric="quality", detail=f"cell {q_cell} gained {gain:+.3f} over "
                                             f"its {floor:g} noise floor",
            cell=q_cell, candidate=float(cand_score), baseline=float(base_score),
            delta_pct=gain, threshold_pct=floor, noise_floor=floor,
            receipts=receipts, trigger=kind,
        )

    if kind == "repair":
        base_rate = _cell_tg(baseline.throughput, cell)
        floor = (base_rate or 0.0) * (1.0 - IMPROVEMENT_PCT / 100.0)
        if _cell_tg(candidate.throughput, cell) is None or _cell_tg(candidate.throughput, cell) < floor:
            return _performance(
                "retire", PERFORMANCE_REGRESSION,
                f"{unit} {_cell_tg(candidate.throughput, cell)} is below the paired "
                f"baseline minus {IMPROVEMENT_PCT:g}%", IMPROVEMENT_PCT,
            )
        return _performance("ship", "", "repair at parity with its paired baseline",
                            IMPROVEMENT_PCT)

    # improvement, operator-on-the-improvement-path: the +5 % rule at the cell.
    if delta is None or delta < IMPROVEMENT_PCT - 1e-9:
        return _performance(
            "retire", NO_MEASURABLE_IMPROVEMENT,
            f"the paired cell moved {delta:+.2f}%, short of the +{IMPROVEMENT_PCT:g}% "
            "an improvement needs" if delta is not None else
            "the paired cell carries no rate",
            IMPROVEMENT_PCT,
        )
    return _performance(
        "ship", "", f"the paired cell gained {delta:+.2f}% over its baseline",
        IMPROVEMENT_PCT,
    )


def decide(db: Any, gate: Gate) -> tuple[GateStatus | None, dict[str, Any] | None, str]:
    """Auto-approve a ship only when the evaluator says the evidence proves it.

    A retest recommendation is never approved here: it resolves under the
    operator's own verb, and a missed policy skip yields no decision at all.
    """
    details = gate.details if isinstance(gate.details, dict) else {}
    if str(details.get("recommendation") or "").strip().lower() == "retest":
        return None, None, ""
    block = details.get("repin") if isinstance(details.get("repin"), Mapping) else {}
    if not block:
        return None, None, _refuse(MISSING_PIN_DIFF, "the card records no evidence block")
    item = db.get_item(gate.item_id)
    outcome = evaluate(db, item, block)
    if outcome.verdict == "ship":
        approval = {
            **dict(block),
            "trigger": trigger_of(item),
            "outcome": outcome.to_dict(),
        }
        if outcome.security:
            approval["security"] = outcome.security
        return GateStatus.APPROVED, {"repin": approval}, ""
    return None, None, _refuse(
        outcome.code or NO_MEASURABLE_IMPROVEMENT,
        outcome.detail or outcome.note(),
    )
