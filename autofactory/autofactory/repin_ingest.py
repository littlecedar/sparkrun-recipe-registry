"""Automatic re-pin ingestion: promote an executed re-pin card into the pipeline.

The `repin` decision class is not only a ship switch. With it on, the factory
pulls re-pin cards out of Discovery itself — no agent claim, no owner click, no
LLM turn — oldest-stale pin first, bounded per tick and per day, and under the
same in-flight cap and item budget the rest of the pipeline obeys.

Promotion targets `fit_assessment`: it is the production track's first stage
(`models.TRACK_TRANSITIONS`), it resolves lane/node shape and opens the post_fit
card, and it needs no artifact the census has not already produced. Everything
after it is ordinary dispatch.

A card the factory cannot execute is refused here, on the card, with a stable
code — never silently skipped and never parked at the ship gate later:

- `needs_agent` — the finding carries no resolved old → new pin
  (``spec.repin.preparation``), so a turn must resolve it first;
- `duplicate_pin` — another open item already covers this pin;
- `recipe_missing` — the recipe the card names is no longer in the tree;
- `budget_exceeded` — the card's own allowance is already spent;
- `nodes_unavailable` — no free node can hold it (a doomed boot is not spent);
- `cap_in_flight` — too many re-pin items are already being processed;
- `validation_failed` — the tracked recipe fails the Pre-Production screen now
  (``sparkrun recipe validate`` plus the tracked-text guards); the refusal carries
  ``error_code``, ``path`` and ``line`` so the queue says what to fix instead of
  spending the daily cap on a card that cannot ship.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from . import estimates, repin
from .models import Item, ItemKind, ItemStatus, Stage

LOGGER = logging.getLogger(__name__)

#: Bounds: one promotion per tick, four per day, two re-pins in flight.
PROMOTE_PER_TICK = 1
PROMOTE_PER_DAY = 4
MAX_IN_FLIGHT = 2
_TERMINAL_STAGES = frozenset({Stage.DONE, Stage.RETIRED})
_TERMINAL_STATUSES = frozenset(
    {ItemStatus.DONE, ItemStatus.RETIRED}
)
_SEVERITY_RANK = {"high": 0, "normal": 1, "low": 2}
_REFUSAL_REPEAT_S = 3600.0


def _spec(item: Item) -> dict[str, Any]:
    return dict(item.spec) if isinstance(item.spec, dict) else {}


def _repin_spec(item: Item) -> dict[str, Any]:
    block = _spec(item).get("repin")
    return dict(block) if isinstance(block, dict) else {}


def _epoch(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _sort_key(item: Item) -> tuple[int, float, str]:
    """Stalest pin first (severity, then the oldest observation), then oldest card."""
    updates = _spec(item).get("updates")
    updates = updates if isinstance(updates, dict) else {}
    deterministic = updates.get("deterministic")
    deterministic = deterministic if isinstance(deterministic, dict) else {}
    severity = str(updates.get("severity") or "").strip().lower()
    evidence = updates.get("evidence")
    first = evidence[0] if isinstance(evidence, list) and evidence else {}
    as_of = _epoch(first.get("as_of") if isinstance(first, dict) else "")
    return (
        _SEVERITY_RANK.get(severity, 3),
        as_of if as_of is not None else float("inf"),
        str(item.created_at or ""),
    )


def _record_refusal(
    db: Any,
    item: Item,
    code: str,
    detail: str,
    *,
    now: float,
    actor: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Record why this card is not promoted, on the card; repeat within an hour is a no-op."""
    block = _repin_spec(item)
    current = block.get("refusal") if isinstance(block.get("refusal"), dict) else {}
    if str(current.get("code") or "") == code:
        recorded = _epoch(current.get("at"))
        if recorded is not None and now - recorded < _REFUSAL_REPEAT_S:
            return
    spec = _spec(item)
    spec["repin"] = {
        **block,
        "refusal": {
            "code": code,
            "detail": detail,
            "at": datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            **(extra or {}),
        },
    }
    db.update_item(item.id, expected_version=item.version, spec=spec, actor=actor)
    db.append_event(
        "item",
        item.id,
        "item.repin_promote_refused",
        actor=actor,
        payload={"code": code, "detail": detail},
    )


def _promoted_today(db: Any, now: float) -> int:
    day = datetime.fromtimestamp(now, timezone.utc).date()
    count = 0
    for event in db.list_recent_events(event_type="item.repin_promoted", limit=200):
        payload = getattr(event, "payload", None)
        stamped = payload.get("at") if isinstance(payload, dict) else ""
        at = _epoch(stamped) or _epoch(getattr(event, "ts", ""))
        if at is not None and datetime.fromtimestamp(at, timezone.utc).date() == day:
            count += 1
    return count


def _in_flight(db: Any) -> int:
    return sum(
        1
        for item in db.list_items()
        if item.kind is ItemKind.REPIN
        and item.stage not in _TERMINAL_STAGES
        and item.stage is not Stage.DISCOVERY
        and item.status not in _TERMINAL_STATUSES
    )


def promote_repin_discovery(
    db: Any,
    *,
    class_on: bool,
    repo_dir: Path,
    available_nodes: Callable[[], int] | None = None,
    recipe_validator: Callable[[str], Sequence[Any]] | None = None,
    now: float | None = None,
    actor: str = "repin-ingest",
) -> dict[str, Any]:
    """Promote executable re-pin cards from Discovery; record every refusal."""
    report: dict[str, Any] = {"promoted": [], "refused": [], "class_on": bool(class_on)}
    if not class_on:
        return report
    stamp = float(now) if now is not None else datetime.now(timezone.utc).timestamp()

    slots = min(
        PROMOTE_PER_TICK,
        max(0, PROMOTE_PER_DAY - _promoted_today(db, stamp)),
        max(0, MAX_IN_FLIGHT - _in_flight(db)),
    )
    candidates = sorted(
        (
            item
            for item in db.list_items(status=ItemStatus.QUEUED)
            if item.kind is ItemKind.REPIN and item.stage is Stage.DISCOVERY
        ),
        key=_sort_key,
    )
    if slots <= 0:
        if candidates:
            _record_refusal(
                db,
                candidates[0],
                "cap_in_flight",
                "no promotion slot this tick (per-tick, per-day or in-flight cap)",
                now=stamp,
                actor=actor,
            )
            report["refused"].append(
                {"item_id": candidates[0].id, "code": "cap_in_flight"}
            )
        return report

    # One item per pin: another open card for the same recipe+target already runs.
    open_pins: dict[tuple[str, str], str] = {}
    for other in db.list_items():
        if other.status in _TERMINAL_STATUSES or other.id in {c.id for c in candidates}:
            continue
        pin = repin.pin_of(other)
        if pin:
            open_pins.setdefault((other.recipe_path, pin["to"]), other.id)

    free_nodes = available_nodes() if available_nodes is not None else None
    for item in candidates:
        if slots <= 0:
            break
        pin = repin.pin_of(item)
        block = _repin_spec(item)
        if block.get("preparation") or pin is None:
            _record_refusal(
                db,
                item,
                "needs_agent",
                "no resolved old -> new pin; a turn must resolve it before the factory can execute it",
                now=stamp,
                actor=actor,
            )
            report["refused"].append({"item_id": item.id, "code": "needs_agent"})
            continue
        validation_error: Any = None
        if recipe_validator is not None:
            try:
                findings = list(recipe_validator(item.recipe_path) or ())
            except Exception as exc:  # noqa: BLE001 - an unproven recipe must not promote
                findings = []
                validation_error = f"{type(exc).__name__}: {exc}"
            if validation_error is None:
                validation_error = next(
                    (
                        finding
                        for finding in findings
                        if str(getattr(finding, "severity", "")) == "error"
                    ),
                    None,
                )
            if validation_error is not None:
                first = validation_error
                if isinstance(first, str):
                    code, path, line = "validate-unavailable", item.recipe_path, 0
                else:
                    path = str(getattr(first, "path", "") or item.recipe_path)
                    line = int(getattr(first, "line", 0) or 0)
                    code = str(getattr(first, "code", "") or "validation_failed")
                _record_refusal(
                    db,
                    item,
                    "validation_failed",
                    f"{code} at {path}:{line}",
                    now=stamp,
                    actor=actor,
                    extra={"error_code": code, "path": path, "line": line},
                )
                report["refused"].append(
                    {"item_id": item.id, "code": "validation_failed", "error_code": code}
                )
                continue
        if not (Path(repo_dir) / item.recipe_path).is_file():
            _record_refusal(
                db,
                item,
                "recipe_missing",
                f"{item.recipe_path} is not in the tracked tree",
                now=stamp,
                actor=actor,
            )
            report["refused"].append({"item_id": item.id, "code": "recipe_missing"})
            continue
        duplicate = open_pins.get((item.recipe_path, pin["to"]))
        if duplicate:
            _record_refusal(
                db,
                item,
                "duplicate_pin",
                f"{duplicate} already carries this pin",
                now=stamp,
                actor=actor,
            )
            report["refused"].append({"item_id": item.id, "code": "duplicate_pin"})
            continue
        if estimates.budget_overage(db, item) is not None:
            _record_refusal(
                db,
                item,
                "budget_exceeded",
                "the card's own time or money allowance is already spent",
                now=stamp,
                actor=actor,
            )
            report["refused"].append({"item_id": item.id, "code": "budget_exceeded"})
            continue
        if free_nodes is not None and free_nodes < item.node_cost:
            _record_refusal(
                db,
                item,
                "nodes_unavailable",
                f"needs {item.node_cost} node(s); {free_nodes} free",
                now=stamp,
                actor=actor,
            )
            report["refused"].append({"item_id": item.id, "code": "nodes_unavailable"})
            continue
        spec = _spec(item)
        spec["repin"] = {
            **block,
            "promoted_at": datetime.fromtimestamp(stamp, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "promoted_by": actor,
        }
        spec["repin"].pop("refusal", None)
        promoted = db.transition_item(
            item.id,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            updates={"spec": spec},
            actor=actor,
            reason="repin class on: promoted from discovery by the ingest pass",
        )
        db.append_event(
            "item",
            item.id,
            "item.repin_promoted",
            actor=actor,
            payload={
                "recipe_path": item.recipe_path,
                "pin": pin,
                "to_stage": Stage.FIT_ASSESSMENT.value,
                "at": datetime.fromtimestamp(stamp, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ"
                ),
            },
        )
        report["promoted"].append({"item_id": item.id, "pin": pin})
        open_pins[(item.recipe_path, pin["to"])] = item.id
        slots -= 1
        LOGGER.info("repin ingest promoted %s (%s)", item.id, item.recipe_path)
    return report
