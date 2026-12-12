"""Automatic re-pin ingestion: promote an executed re-pin card into the pipeline.

The `repin` decision class is not only a ship switch. With it on, the factory
pulls re-pin cards out of Discovery itself — no agent claim, no owner click, no
LLM turn — oldest-stale pin first, under the same in-flight cap and item budget
the rest of the pipeline obeys. Promotion is budget-driven: it continues while
the operator spend budget's remaining money covers each item's expected cost and
stops when it does not (or when no budget total is set, so ``remaining`` is
unknown). ``[scheduler.repin]`` ceilings still exist but ship at ``0`` = no cap.

Cards that resolve to the same pin move (every field equal) are one measurement:
the owner takes the boots, the others are linked into it (``spec.repin.group``)
and each still ships its own recipe PR against the owner's receipts. Promotions
and the in-flight cap count measurements, not cards, because a link spends no
fleet capacity.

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
- `budget_exhausted` — the operator spend budget's remaining money cannot cover
  the item's expected cost (or no total is set, so remaining is unknown); the
  refusal detail carries ``remaining_usd``;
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
from typing import Any, Callable, Mapping, Sequence

from . import estimates, repin, spend
from .models import Item, ItemKind, ItemStatus, Stage
from .repin import DEFAULT_REPIN_LIMITS, RepinLimits

LOGGER = logging.getLogger(__name__)

#: Bounds come from ``repin.DEFAULT_REPIN_LIMITS`` / ``[scheduler.repin]`` / env;
#: all ship at ``0`` = no ceiling, so the spend budget's remaining money is the
#: binding limit. Never clamped here: the config loader refuses an invalid ceiling.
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
        payload={"code": code, "detail": detail, **(extra or {})},
    )


def _iso(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _refused_row(item: Item, code: str, extra: dict[str, Any]) -> dict[str, Any]:
    """The report row: the stable code, plus the validator's error code when it has one."""
    row: dict[str, Any] = {"item_id": item.id, "code": code}
    if "error_code" in extra:
        row["error_code"] = extra["error_code"]
    return row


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
    """Measurements in flight: a linked card owns no boots, so it is not counted."""
    return sum(
        1
        for item in db.list_items()
        if item.kind is ItemKind.REPIN
        and item.stage not in _TERMINAL_STAGES
        and item.stage is not Stage.DISCOVERY
        and item.status not in _TERMINAL_STATUSES
        and not repin.is_linked(item)
    )


def _live_owners(db: Any, candidates: set[str]) -> dict[tuple[str, str, str], str]:
    """Pin → the id of a card already measuring it (a candidate to link into)."""
    owners: dict[tuple[str, str, str], str] = {}
    for other in db.list_items():
        if other.id in candidates or other.status in _TERMINAL_STATUSES:
            continue
        if other.stage in _TERMINAL_STAGES or other.stage is Stage.DISCOVERY:
            continue
        if repin.is_linked(other):
            continue
        key = repin.pin_key(repin.pin_of(other))
        if key:
            owners.setdefault(key, other.id)
    return owners


def promote_repin_discovery(
    db: Any,
    *,
    class_on: bool,
    repo_dir: Path,
    available_nodes: Callable[[], int] | None = None,
    recipe_validator: Callable[[str], Sequence[Any]] | None = None,
    limits: RepinLimits | None = None,
    budget: Mapping[str, Any] | None = None,
    now: float | None = None,
    actor: str = "repin-ingest",
) -> dict[str, Any]:
    """Promote executable re-pin cards from Discovery; record every refusal."""
    report: dict[str, Any] = {
        "promoted": [],
        "linked": [],
        "refused": [],
        "class_on": bool(class_on),
    }
    if not class_on:
        return report
    stamp = float(now) if now is not None else datetime.now(timezone.utc).timestamp()
    ceilings = limits or DEFAULT_REPIN_LIMITS
    remaining = spend.remaining_usd(budget or {})
    report["limits"] = ceilings.effective(remaining)

    def headroom(ceiling: int, used: int) -> int | None:
        """Room left under one ceiling; ``None`` when it is unbounded (``0``)."""
        return None if int(ceiling) <= 0 else max(0, int(ceiling) - used)

    headroom_by = {
        "per_tick": headroom(ceilings.per_tick, 0),
        "per_day": headroom(
            ceilings.per_day, _promoted_today(db, stamp) if ceilings.per_day > 0 else 0
        ),
        "max_in_flight": headroom(
            ceilings.max_in_flight, _in_flight(db) if ceilings.max_in_flight > 0 else 0
        ),
    }
    bounded = {name: room for name, room in headroom_by.items() if room is not None}
    slots = min(bounded.values()) if bounded else None
    # Whichever bounded ceiling leaves the least room is the one that refused this tick.
    ceiling = min(bounded, key=lambda name: bounded[name]) if bounded else ""
    candidates = sorted(
        (
            item
            for item in db.list_items(status=ItemStatus.QUEUED)
            if item.kind is ItemKind.REPIN and item.stage is Stage.DISCOVERY
        ),
        key=_sort_key,
    )
    if slots == 0:
        if candidates:
            value, source = ceilings.of(ceiling)
            detail = (
                f"no promotion slot this tick: {ceiling}={value} ({source}) "
                f"is the binding ceiling"
            )
            _record_refusal(
                db,
                candidates[0],
                "cap_in_flight",
                detail,
                now=stamp,
                actor=actor,
                extra={"ceiling": ceiling, "value": value, "source": source},
            )
            report["refused"].append(
                {
                    "item_id": candidates[0].id,
                    "code": "cap_in_flight",
                    "ceiling": ceiling,
                    "value": value,
                    "source": source,
                }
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
    live_owners = _live_owners(db, {c.id for c in candidates})
    handled: set[str] = set()
    spent_this_tick = 0.0

    def screen(
        item: Item, pin: dict[str, str], *, needs_nodes: bool
    ) -> tuple[str, str, dict[str, Any]] | None:
        """The checks every member of a group must pass; a refusal code or ``None``."""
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
                return (
                    "validation_failed",
                    f"{code} at {path}:{line}",
                    {"error_code": code, "path": path, "line": line},
                )
        if not (Path(repo_dir) / item.recipe_path).is_file():
            return ("recipe_missing", f"{item.recipe_path} is not in the tracked tree", {})
        duplicate = open_pins.get((item.recipe_path, pin["to"]))
        if duplicate:
            return ("duplicate_pin", f"{duplicate} already carries this pin", {})
        if estimates.budget_overage(db, item) is not None:
            return (
                "budget_exceeded",
                "the card's own time or money allowance is already spent",
                {},
            )
        if needs_nodes and free_nodes is not None and free_nodes < item.node_cost:
            return (
                "nodes_unavailable",
                f"needs {item.node_cost} node(s); {free_nodes} free",
                {},
            )
        return None

    def promote(item: Item, block: dict[str, Any], pin: dict[str, str], **extra: Any) -> None:
        spec = _spec(item)
        spec["repin"] = {
            **block,
            "promoted_at": datetime.fromtimestamp(stamp, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%fZ"
            ),
            "promoted_by": actor,
            **extra,
        }
        spec["repin"].pop("refusal", None)
        db.transition_item(
            item.id,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            updates={"spec": spec},
            actor=actor,
            reason="repin class on: promoted from discovery by the ingest pass",
        )

    for item in candidates:
        if item.id in handled:
            continue
        block = _repin_spec(item)
        pin = repin.pin_of(item)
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
            handled.add(item.id)
            continue
        key = repin.pin_key(pin)
        owner_id = live_owners.get(key) if key else None
        if owner_id:
            owner = db.get_item(owner_id)
            if owner is not None and repin.serving_identity_mismatch(
                item, owner, repo_dir=repo_dir
            ) is not None:
                # Same pin move, different serving: this card pays for its own
                # measurement instead of riding another identity's receipt.
                owner_id = ""
        if owner_id:
            # This pin is already being measured: link instead of paying for a
            # second four-boot measurement of the same image change. The card's
            # own recipe still needs its own edit, so a same-recipe card is a
            # duplicate rather than a link.
            same_recipe = open_pins.get((item.recipe_path, pin["to"]))
            if same_recipe and same_recipe != owner_id:
                _record_refusal(
                    db,
                    item,
                    "duplicate_pin",
                    f"{same_recipe} already carries this pin",
                    now=stamp,
                    actor=actor,
                )
                report["refused"].append({"item_id": item.id, "code": "duplicate_pin"})
                handled.add(item.id)
                continue
            refusal = screen(item, pin, needs_nodes=False)
            if refusal is not None:
                code, detail, extra = refusal
                _record_refusal(db, item, code, detail, now=stamp, actor=actor, extra=extra)
                report["refused"].append(_refused_row(item, code, extra))
                handled.add(item.id)
                continue
            promote(item, block, pin, group={"owner": owner_id, "pin": pin})
            db.append_event(
                "item",
                item.id,
                "item.repin_linked",
                actor=actor,
                payload={"owner": owner_id, "pin": pin, "at": _iso(stamp)},
            )
            report["linked"].append({"item_id": item.id, "owner": owner_id})
            handled.add(item.id)
            LOGGER.info("repin ingest linked %s to live owner %s", item.id, owner_id)
            continue

        if slots is not None and slots <= 0:
            break
        expected = estimates.budget_usd(item)
        # Promotions earlier in this tick already commit their expected cost.
        available = None if remaining is None else round(remaining - spent_this_tick, 6)
        if available is None:
            _record_refusal(
                db,
                item,
                "budget_exhausted",
                "the spend budget sets no total, so the remaining budget is unknown",
                now=stamp,
                actor=actor,
                extra={"remaining_usd": None, "expected_usd": expected},
            )
            report["refused"].append(
                {
                    "item_id": item.id,
                    "code": "budget_exhausted",
                    "remaining_usd": None,
                    "expected_usd": expected,
                }
            )
            handled.add(item.id)
            continue
        if available <= 0 or available < expected:
            _record_refusal(
                db,
                item,
                "budget_exhausted",
                f"remaining budget ${available:.2f} does not cover the item's "
                f"expected ${expected:.2f}",
                now=stamp,
                actor=actor,
                extra={"remaining_usd": available, "expected_usd": expected},
            )
            report["refused"].append(
                {
                    "item_id": item.id,
                    "code": "budget_exhausted",
                    "remaining_usd": available,
                    "expected_usd": expected,
                }
            )
            handled.add(item.id)
            continue
        refusal = screen(item, pin, needs_nodes=True)
        if refusal is not None:
            code, detail, extra = refusal
            _record_refusal(db, item, code, detail, now=stamp, actor=actor, extra=extra)
            report["refused"].append(_refused_row(item, code, extra))
            handled.add(item.id)
            continue

        # The group: every other queued card resolving to the identical pin move.
        links: list[Item] = []
        for other in candidates:
            if other.id == item.id or other.id in handled:
                continue
            other_pin = repin.pin_of(other)
            if repin.pin_key(other_pin) != key:
                continue
            if repin.serving_identity_mismatch(other, item, repo_dir=repo_dir) is not None:
                continue
            if _repin_spec(other).get("preparation"):
                continue
            other_refusal = screen(other, other_pin, needs_nodes=False)
            if other_refusal is not None:
                code, detail, extra = other_refusal
                _record_refusal(db, other, code, detail, now=stamp, actor=actor, extra=extra)
                report["refused"].append(_refused_row(other, code, extra))
                handled.add(other.id)
                continue
            links.append(other)

        promote(
            item,
            block,
            pin,
            **(
                {"group": {"pin": pin, "members": [link.id for link in links]}}
                if links
                else {}
            ),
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
                "linked": [link.id for link in links],
                "at": _iso(stamp),
            },
        )
        report["promoted"].append({"item_id": item.id, "pin": pin})
        open_pins[(item.recipe_path, pin["to"])] = item.id
        handled.add(item.id)
        if slots is not None:
            slots -= 1
        spent_this_tick += expected
        LOGGER.info(
            "repin ingest promoted %s (%s) with %d linked card(s)",
            item.id,
            item.recipe_path,
            len(links),
        )
        for link in links:
            promote(link, _repin_spec(link), pin, group={"owner": item.id, "pin": pin})
            db.append_event(
                "item",
                link.id,
                "item.repin_linked",
                actor=actor,
                payload={"owner": item.id, "pin": pin, "at": _iso(stamp)},
            )
            report["linked"].append({"item_id": link.id, "owner": item.id})
            handled.add(link.id)
            open_pins[(link.recipe_path, pin["to"])] = link.id
    return report
