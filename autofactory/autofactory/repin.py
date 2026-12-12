"""Re-pin evidence: a card's recorded proof, checked against its receipts.

A re-pin's ship card auto-approves only under the owner's rule — boots fine,
tests fine, no benchmark regression — and every piece of that rule is read from
a recorded receipt, never inferred:

- **boot**: the referenced receipt reached a healthy serve with the new pin
  recorded in its resolved image/model line;
- **quality**: the arm's own cell scored inside its recorded band, or the lane
  recorded that no quality cell applies to this arm;
- **performance**: a decode cell compared against a same-window paired baseline
  (ABBA or interleaved) inside the recorded tolerance. A cross-window comparison
  is refused: that is how a re-pin looks faster or slower when nothing changed.

``evidence()`` is the producer: it attaches what the receipts and the item spec
already record at gate-open time. ``decide()`` refuses with one of the stable
reason codes below, which the inbox card shows verbatim.

The helpers that make the receipts producible without an agent live here too:
``apply_pin`` moves a recipe onto the card's new pin (Pre-Production, before the
authoring turn), ``resolved_pin`` reads the pin a booted recipe actually names,
``aggregate_cells`` means the two legs of a pair into one measured payload, and
``banded_quality`` turns the baseline's own scores into the candidate's bands.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .models import Gate, GateStatus, GateType

REPIN_CLASS = "repin"
MISSING_PIN_DIFF = "missing_pin_diff"
MISSING_BOOT_RECEIPT = "missing_boot_receipt"
BOOT_UNHEALTHY = "boot_unhealthy"
MISSING_QUALITY_CELL = "missing_quality_cell"
QUALITY_REGRESSION = "quality_regression"
MISSING_PAIRED_BASELINE = "missing_paired_baseline"
PERFORMANCE_REGRESSION = "performance_regression"
LINK_PIN_MISMATCH = "link_pin_mismatch"
LINK_SERVING_MISMATCH = "link_serving_mismatch"
REFUSAL_REASONS: tuple[str, ...] = (
    MISSING_PIN_DIFF,
    MISSING_BOOT_RECEIPT,
    BOOT_UNHEALTHY,
    MISSING_QUALITY_CELL,
    QUALITY_REGRESSION,
    MISSING_PAIRED_BASELINE,
    PERFORMANCE_REGRESSION,
    LINK_PIN_MISMATCH,
    LINK_SERVING_MISMATCH,
)
PAIRED_DESIGNS = frozenset({"abba", "interleaved"})
#: The factory's stated re-pin tolerance, applied to the decode cell and to each
#: quality cell against the paired baseline's own value. Recorded on every card
#: and receipt so the band is visible where it is used; an item that states its
#: own ``spec.repin.tolerance_pct`` overrides it.
TOLERANCE_PCT = 5.0
_SHA_TOKEN = re.compile(r"sha256:[0-9a-f]{64}|\b[0-9a-f]{40,64}\b")
_CONTAINER_LINE = re.compile(
    r"^(?P<prefix>[ \t]*container:[ \t]*)(?P<value>\S+)[ \t]*$", re.MULTILINE
)
_MODEL_REVISION_LINE = re.compile(
    r"^(?P<prefix>[ \t]*model_revision:[ \t]*)(?P<value>\S+)[ \t]*$", re.MULTILINE
)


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


def pin_key(pin: Mapping[str, Any] | None) -> tuple[str, str, str] | None:
    """A pin's identity: every field, so two cards group only on an identical move."""
    if not isinstance(pin, Mapping):
        return None
    old = str(pin.get("from") or "").strip()
    new = str(pin.get("to") or "").strip()
    if not old or not new or old == new:
        return None
    return (str(pin.get("field") or "").strip(), old, new)


def group_of(item: Any) -> dict[str, Any] | None:
    """The measurement group a card is linked into, if any."""
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block = spec.get("repin") if isinstance(spec.get("repin"), Mapping) else {}
    group = block.get("group") if isinstance(block.get("group"), Mapping) else None
    if not group or not str(group.get("owner") or "").strip():
        return None
    return dict(group)


def is_linked(item: Any) -> bool:
    """True when another card owns this pin's measurement."""
    return group_of(item) is not None


def tolerance_pct(item: Any) -> float:
    """The stated tolerance: the item's own when it names one, else the factory's."""
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block = spec.get("repin") if isinstance(spec.get("repin"), Mapping) else {}
    value = block.get("tolerance_pct")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return TOLERANCE_PCT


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


def _recipe_text(item: Any, repo_dir: Any | None = None) -> str | None:
    """The recipe the card would boot: its workspace copy, else the tracked tree."""
    rel = str(getattr(item, "recipe_path", "") or "").strip()
    if not rel:
        return None
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    roots: list[Path] = []
    workspace = str(spec.get("workspace_path") or "").strip()
    if workspace:
        roots.append(Path(workspace))
    if repo_dir:
        roots.append(Path(repo_dir))
    roots.append(Path.cwd())
    for root in roots:
        try:
            path = root / rel
            if path.is_file():
                return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return None


def serving_identity(text: str) -> dict[str, Any] | None:
    """What a recipe actually serves: image digest, weights, engine and geometry.

    A shared pin move is not a shared serving: two cards can carry the same old
    -> new line and still boot different container digests or slot geometry. An
    owner's receipt is evidence for its own identity only.
    """
    pin = resolved_pin(text)
    digest = str(pin.get("digest") or "").strip()
    if not digest:
        return None
    from .executor import parse_recipe_meta

    meta = parse_recipe_meta(text)
    return {
        "digest": digest,
        "model": meta.model,
        "model_revision": meta.model_revision or str(pin.get("model_revision") or ""),
        "runtime": meta.runtime,
        "parallel": meta.parallel,
        "max_num_seqs": meta.max_num_seqs,
        "mods": list(meta.mods),
    }


def serving_identity_of(item: Any, repo_dir: Any | None = None) -> dict[str, Any] | None:
    """The serving identity of the recipe this card would boot, if readable."""
    text = _recipe_text(item, repo_dir)
    return serving_identity(text) if text else None


def serving_identity_mismatch(
    card: Any, owner: Any, *, repo_dir: Any | None = None
) -> dict[str, Any] | None:
    """The two cards' differing identities, or ``None`` when not proven different.

    Only two resolved identities can disagree. A recipe that names no container
    digest (or cannot be read) carries no serving proof either way, so the
    existing pin-level dedupe stands; the guard never refuses on absence.
    """
    card_identity = serving_identity_of(card, repo_dir)
    owner_identity = serving_identity_of(owner, repo_dir)
    if card_identity is None or owner_identity is None:
        return None
    if card_identity == owner_identity:
        return None
    return {"card": card_identity, "owner": owner_identity}


def cell_rate(cell: Any) -> float | None:
    """The lane's own index unit: decode tok/s, or req/s for a prefill-only decision arm."""
    if not isinstance(cell, Mapping):
        return None
    for key in ("tg_ts_mean", "tg_ts", "req_per_sec"):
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
    return {
        "ok": True,
        "cells": mean_cells,
        "aggregate": "mean",
        "legs": len(legs),
        "rungs": len(mean_cells),
    }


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

    A linked card owns no boots: its block is the measurement owner's receipts,
    and only once the two pins are asserted equal in every field. A mismatch is
    recorded in the block so the gate refuses by name instead of guessing. A
    card that carries a group but owns it (``is_linked`` false) is the
    measurement owner and reports its own receipts.
    """
    spec = item.spec if isinstance(getattr(item, "spec", None), Mapping) else {}
    block: dict[str, Any] = {}
    pin = _pin_diff(spec)
    if pin:
        block["pin"] = pin
    group = group_of(item)
    if group and is_linked(item):
        owner_id = str(group.get("owner") or "").strip()
        owner = db.get_item(owner_id) if owner_id else None
        owner_pin = pin_of(owner) if owner is not None else None
        if owner is None or pin_key(pin) is None or pin_key(pin) != pin_key(owner_pin):
            block["link_pin_mismatch"] = {
                "owner": owner_id,
                "card_pin": pin,
                "owner_pin": owner_pin,
            }
            return block
        renting = serving_identity_mismatch(item, owner)
        if renting is not None:
            block["link_serving_mismatch"] = {"owner": owner_id, **renting}
            return block
        receipts = db.list_receipts(item_id=owner.id)
    else:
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
    return block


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


def decide(db: Any, gate: Gate) -> tuple[GateStatus | None, dict[str, Any] | None, str]:
    """Auto-approve the ship only when every recorded receipt proves the rule."""
    details = gate.details if isinstance(gate.details, dict) else {}
    block = details.get("repin") if isinstance(details.get("repin"), Mapping) else {}

    pin = block.get("pin") if isinstance(block.get("pin"), Mapping) else None
    if pin is None:
        return None, None, _refuse(MISSING_PIN_DIFF, "the card names no old → new pin")
    old = str(pin.get("from") or "").strip()
    new = str(pin.get("to") or "").strip()
    if not old or not new or old == new:
        return None, None, _refuse(MISSING_PIN_DIFF, "the pin diff is not resolved")

    mismatch = block.get("link_pin_mismatch")
    if isinstance(mismatch, Mapping):
        return None, None, _refuse(
            LINK_PIN_MISMATCH,
            f"linked measurement owner {mismatch.get('owner')!r} carries a different pin "
            f"(card {mismatch.get('card_pin')}, owner {mismatch.get('owner_pin')})",
        )

    serving = block.get("link_serving_mismatch")
    if isinstance(serving, Mapping):
        return None, None, _refuse(
            LINK_SERVING_MISMATCH,
            f"linked measurement owner {serving.get('owner')!r} serves a different "
            "identity (container digest or engine/geometry)",
        )

    boot_id = str(block.get("boot_receipt") or "").strip()
    boot = db.get_receipt(boot_id) if boot_id else None
    if boot is None:
        return None, None, _refuse(
            MISSING_BOOT_RECEIPT, "no boot receipt is recorded for the new pin"
        )
    if str(boot.boot_verdict or "").strip() != "healthy":
        return None, None, _refuse(
            BOOT_UNHEALTHY,
            f"the boot receipt verdict is {str(boot.boot_verdict or 'absent')!r}",
        )
    served = f"{boot.image_digest or ''} {boot.model_revision or ''}"
    if _pin_token(new) not in served:
        return None, None, _refuse(
            BOOT_UNHEALTHY, "the boot receipt does not record the new pin"
        )

    quality = block.get("quality") if isinstance(block.get("quality"), Mapping) else {}
    if str(quality.get("not_applicable") or "").strip():
        pass
    else:
        q_receipt_id = str(quality.get("receipt") or "").strip()
        q_receipt = db.get_receipt(q_receipt_id) if q_receipt_id else None
        cell = str(quality.get("cell") or "").strip()
        band = quality.get("band")
        axes = (
            q_receipt.quality.get("axes")
            if q_receipt is not None and isinstance(q_receipt.quality, Mapping)
            else None
        )
        axis = axes.get(cell) if isinstance(axes, Mapping) else None
        score = axis.get("score") if isinstance(axis, Mapping) else None
        if (
            q_receipt is None
            or not cell
            or not isinstance(band, (int, float))
            or isinstance(band, bool)
            or not isinstance(score, (int, float))
            or isinstance(score, bool)
        ):
            return None, None, _refuse(
                MISSING_QUALITY_CELL,
                "no quality cell with its band is recorded for this arm",
            )
        if float(score) < float(band):
            return None, None, _refuse(
                QUALITY_REGRESSION,
                f"cell {cell} scored {float(score):.3f} below its band {float(band):.3f}",
            )

    performance = (
        block.get("performance")
        if isinstance(block.get("performance"), Mapping)
        else {}
    )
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
        return None, None, _refuse(
            MISSING_PAIRED_BASELINE,
            "no same-window paired baseline (abba or interleaved) is recorded",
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
        return None, None, _refuse(
            MISSING_PAIRED_BASELINE,
            f"the paired receipts carry no rate cell at concurrency {cell!r}",
        )
    floor = base_tg * (1.0 - float(tolerance) / 100.0)
    if cand_tg < floor:
        unit = _cell_unit(candidate.throughput if candidate is not None else {}, cell)
        return None, None, _refuse(
            PERFORMANCE_REGRESSION,
            f"{unit} {cand_tg:.2f} is below the paired baseline "
            f"{base_tg:.2f} {unit} minus {float(tolerance):g}%",
        )
    return (
        GateStatus.APPROVED,
        {
            "repin": {
                "pin": {"field": pin.get("field", ""), "from": old, "to": new},
                "boot_receipt": boot.id,
                "performance": {
                    "candidate_receipt": candidate_id,
                    "baseline_receipt": baseline_id,
                    "design": design,
                    "cell": cell,
                    "tolerance_pct": float(tolerance),
                },
            }
        },
        "",
    )
