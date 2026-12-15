"""One bounded, deterministic digest of a support item's prior turns.

Every support turn is handed the same block: the item's own stage runs, newest
first, with its newest few turns intact enough to quote and its older turns one
line each, plus a few finished items that failed the same derived signature.  It
exists so a turn reads the evidence already on disk instead of paying for it
again.  No model writes it and no clock is read, so two turns over the same rows
serialise identically.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Mapping

from .models import Item, ItemStatus, Stage

#: The whole block, measured as its sorted-key JSON, never exceeds this.
SUPPORT_CONTEXT_BUDGET_CHARS = 20_000
#: The newest turns keep all their fields; older turns keep one line each.
SUPPORT_CONTEXT_VERBATIM_TURNS = 4
SUPPORT_CONTEXT_VERBATIM_CHARS = 1_600
SUPPORT_CONTEXT_LINE_CHARS = 300
SUPPORT_CONTEXT_MAX_TURNS = 60
#: Finished items sharing this item's failure signature, newest first.
SUPPORT_CONTEXT_RELATED = 3

_TERMINAL_STAGES = frozenset({Stage.DONE, Stage.RETIRED})
_TERMINAL_STATUSES = frozenset({ItemStatus.DONE, ItemStatus.RETIRED})
_FAILED_STATUSES = ("failed", "interrupted")


def _clip(text: Any, cap: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= cap else value[: cap - 3] + "..."


def _first_line(detail: Any) -> str:
    lines = str(detail or "").strip().splitlines()
    return lines[0] if lines else ""


def _signature(stage: str, error_class: str, first_line: str) -> str:
    """The runtime's own failure signature, so a repeated failure is recognisable."""
    return hashlib.sha256(
        f"{stage}:{error_class}:{first_line[:200]}".encode("utf-8")
    ).hexdigest()[:16]


def _action(payload: Mapping[str, Any]) -> str:
    for key in ("action", "next_stage", "conclusion", "verdict"):
        value = payload.get(key)
        if value:
            return _clip(value, SUPPORT_CONTEXT_LINE_CHARS)
    return ""


def _outcome(status: str, payload: Mapping[str, Any]) -> str:
    parts = [status]
    if payload.get("boot_verdict"):
        parts.append(f"boot={payload['boot_verdict']}")
    for key in ("paths", "checks"):
        value = payload.get(key)
        if isinstance(value, list):
            parts.append(f"{key}={len(value)}")
    pr = payload.get("pr") or payload.get("pr_number")
    if str(pr or "").strip():
        parts.append(f"pr=#{pr}")
    return _clip(" ".join(parts), SUPPORT_CONTEXT_LINE_CHARS)


def _turn(run: Any) -> tuple[dict[str, Any], bool]:
    """One turn's fields plus whether its failure line had to be clipped."""
    output = run.output if isinstance(run.output, dict) else {}
    payload = output.get("payload") if isinstance(output.get("payload"), dict) else {}
    failure = _first_line(run.error_detail)
    turn = {
        "run_id": str(run.id),
        "stage": run.stage.value,
        "attempt": int(run.attempt),
        "status": str(run.status),
        "error_class": str(run.error_class or ""),
        "failure_line": _clip(failure, SUPPORT_CONTEXT_LINE_CHARS),
        "action": _action(payload),
        "outcome": _outcome(str(run.status), payload),
        "transcript": str(run.log_path or ""),
    }
    return turn, len(failure) > SUPPORT_CONTEXT_LINE_CHARS


def _line(turn: Mapping[str, Any]) -> dict[str, str]:
    """One turn on one line; the newest facts lead so the clip keeps them."""
    parts = [f"{turn['stage']} #{turn['attempt']}", str(turn["run_id"]), str(turn["status"])]
    if turn["error_class"]:
        parts.append(f"[{turn['error_class']}]")
    for label, key in (("fail", "failure_line"), ("act", "action"), ("out", "outcome")):
        if turn[key]:
            parts.append(f"{label}: {turn[key]}")
    return {
        "run_id": str(turn["run_id"]),
        "line": _clip(" ".join(parts), SUPPORT_CONTEXT_LINE_CHARS),
    }


def _fit(turn: dict[str, Any], cap: int) -> tuple[dict[str, Any], bool]:
    """One verbatim turn, its text fields shortened until the turn fits ``cap``."""
    trimmed = False
    for key in ("action", "failure_line", "outcome"):
        if len(json.dumps(turn, sort_keys=True)) <= cap:
            break
        half = max(40, len(turn[key]) // 2)
        turn[key] = _clip(turn[key], half)
        trimmed = True
    return turn, trimmed


def _terminal_reason(db: Any, item: Item) -> str:
    for event in reversed(
        db.list_recent_events(
            entity_type="item",
            entity_id=item.id,
            event_type="item.transitioned",
            limit=5,
        )
    ):
        reason = str((event.payload or {}).get("reason") or "")
        if reason:
            return _clip(reason, SUPPORT_CONTEXT_LINE_CHARS)
    support = item.spec.get("support") if isinstance(item.spec, dict) else None
    return _clip((support or {}).get("park_reason") if isinstance(support, dict) else "", SUPPORT_CONTEXT_LINE_CHARS)


def _related(db: Any, item: Item, keys: set[str]) -> list[dict[str, Any]]:
    """Finished support items that failed one of this item's stage runs the same way."""
    if not keys:
        return []
    candidates = [
        other
        for other in db.list_items(track="support")
        if other.id != item.id
        and other.stage in _TERMINAL_STAGES
        and other.status in _TERMINAL_STATUSES
    ]
    if not candidates:
        return []
    by_id = {other.id: other for other in candidates}
    runs: dict[str, Any] = {}
    for run in db.list_stage_runs(status=_FAILED_STATUSES):
        if run.item_id in by_id:
            if _signature(run.stage.value, str(run.error_class or ""), _first_line(run.error_detail)) in keys:
                runs[run.item_id] = run  # oldest-first scan, so the newest match wins
    matched = sorted(
        (by_id[item_id] for item_id in runs), key=lambda it: (str(it.updated_at), it.id), reverse=True
    )
    related: list[dict[str, Any]] = []
    for other in matched[:SUPPORT_CONTEXT_RELATED]:
        run = runs[other.id]
        related.append(
            {
                "item_id": other.id,
                "stage": run.stage.value,
                "status": f"{other.stage.value}/{other.status.value}",
                "error_class": str(run.error_class or ""),
                "failure_line": _clip(_first_line(run.error_detail), SUPPORT_CONTEXT_LINE_CHARS),
                "reason": _terminal_reason(db, other),
            }
        )
    return related


def _size(block: Mapping[str, Any]) -> int:
    return len(json.dumps(block, sort_keys=True))


def build_support_history(
    db: Any, item: Item, *, exclude_run_id: str | None = None
) -> dict[str, Any]:
    """The bounded digest of every prior turn on ``item``.

    ``list_stage_runs`` is oldest-first, so the reversal happens here, once.  An
    item with no prior turn gets an explicit empty block, never an error.
    """
    runs = [
        run
        for run in reversed(db.list_stage_runs(item_id=item.id))
        if run.run_kind == "stage" and run.id != exclude_run_id
    ]
    if not runs:
        return {"runs": [], "total": 0, "truncated": False, "first_turn": True}
    kept = runs[:SUPPORT_CONTEXT_MAX_TURNS]
    turns: list[dict[str, Any]] = []
    clipped = False
    for run in kept:
        turn, cut = _turn(run)
        turns.append(turn)
        clipped = clipped or cut
    keys = {
        _signature(turn["stage"], turn["error_class"], turn["failure_line"])
        for turn in turns
        if turn["error_class"]
    }
    entries: list[dict[str, Any]] = []
    trimmed = False
    for index, turn in enumerate(turns):
        if index < SUPPORT_CONTEXT_VERBATIM_TURNS:
            entry, cut = _fit(turn, SUPPORT_CONTEXT_VERBATIM_CHARS)
            trimmed = trimmed or cut
            entries.append(entry)
        else:
            entries.append(_line(turn))
    block: dict[str, Any] = {
        "runs": [],
        "total": len(runs),
        "truncated": clipped or trimmed or len(kept) < len(runs),
        "first_turn": False,
    }
    related = _related(db, item, keys)
    if related:
        block["related"] = related
    while True:
        block["runs"] = entries
        if not entries or _size(block) <= SUPPORT_CONTEXT_BUDGET_CHARS:
            break
        # Over budget: drop the oldest one-line turns first, then demote the
        # oldest verbatim turn to one line. Never mid-line.
        block["truncated"] = True
        if "line" in entries[-1]:
            entries.pop()
        elif len(entries) == 1:
            entries[0] = _line(turns[0])
            block["runs"] = entries
            break
        else:
            entries[-1] = _line(turns[len(entries) - 1])
    return block
