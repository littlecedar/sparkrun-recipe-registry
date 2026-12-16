"""One UTC day of factory work: money, ships, re-pins, security re-pins, failures, gates, boots.

Read-only by construction: every number is a stored record read through an
existing accessor, the money total is ``spend.budget_state`` (one computation,
the same one every spend surface uses), and nothing here calls a model, GitHub
or a write path. Absence is a sentence the caller renders, never a zero.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import re
from typing import Any, Callable, Iterable

from autofactory import autonomy, gates as gate_rules, repin, spend
from autofactory.models import GateStatus, GateType, ItemKind

GROUP_CAP = 10
BOOT_CAP = 10
# A resolver stop that ends with neither a fix nor a decision: the pair spent
# its whole allowance. A turn-ceiling stop, a reviewer no-fix retirement and an
# operator budget extension are recoverable or decided, so they never appear.
TOTAL_FAILURE_STATES = frozenset({"case_budget_exhausted"})
RESOLVER_STOP_EVENT = "resolver.stopped"
# The events table has no timestamp index; one event type at a bounded limit is
# the only cheap read. Upgrade trigger: a day holding more than 500 bypasses.
BYPASS_LIMIT = 500


def _utc(now: datetime | None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc)


def parse_day(raw: Any, *, now: datetime | None = None) -> date:
    """The selected UTC day; an absent value is the last complete day.

    Raises ``ValueError`` for an unparsable or future date (the API answers 400).
    """
    current = _utc(now)
    text = str(raw or "").strip()
    if not text:
        return current.date() - timedelta(days=1)
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"date must be YYYY-MM-DD, got {text!r}") from exc
    if day > current.date():
        raise ValueError(f"date {text!r} is in the future")
    return day


def _bounds(day: date) -> tuple[str, str]:
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    return spend.window_bounds("daily", noon)


def _in_window(value: Any, start: str, end: str) -> bool:
    """Half-open membership; stored timestamps and window bounds share one ISO form."""
    text = str(value or "")
    return bool(text) and start <= text < end


def _first_line(value: Any) -> str:
    text = str(value or "").strip()
    return text.splitlines()[0] if text else ""


def report(
    db: Any, budget_store: Any, day: date, *, now: datetime | None = None
) -> dict[str, Any]:
    """One UTC day, read through the accessors the other pages already use."""
    current = _utc(now)
    if day > current.date():
        raise ValueError(f"date {day.isoformat()!r} is in the future")
    day_start, day_end = _bounds(day)
    end_at = datetime.fromisoformat(day_end.replace("Z", "+00:00"))
    # A closed day reads as the full day; today prorates to the report moment.
    anchor = min(current, end_at - timedelta(microseconds=1))
    runs = db.list_stage_runs(since=day_start, until=day_end)
    items = db.list_items(include_dismissed=True)
    ships = _ships(items, day_start, day_end)
    return {
        "date": day.isoformat(),
        "day_start": day_start,
        "day_end": day_end,
        "in_progress": day == current.date(),
        "previous_date": (day - timedelta(days=1)).isoformat(),
        "next_date": (day + timedelta(days=1)).isoformat() if day < current.date() else "",
        "notices": _notices(db, day_start, day_end),
        "money": _money(db, budget_store, runs, day_start, day_end, anchor),
        "ships": ships,
        "repins": _repins(db, items, ships),
        "security": _security(items, ships),
        "failures": _failures(runs, db.list_watch_findings(), day_start, day_end),
        "gates": _gates(db, day_start, day_end),
        "outcomes": _outcomes(db, day_start, day_end),
        "boots": _boots(db, day_start, day_end),
        "discoveries": _discoveries(db, day_start, day_end),
    }


# ---------------------------------------------------------------------------
# System notices
# ---------------------------------------------------------------------------


def _notices(db: Any, start: str, end: str) -> dict[str, Any]:
    """Total failures only: a resolver pair that spent its allowance and stopped."""
    events = db.list_recent_events(event_type=RESOLVER_STOP_EVENT, limit=BYPASS_LIMIT)
    truncated = len(events) >= BYPASS_LIMIT and _in_window(events[0].ts, start, end)
    rows: list[dict[str, Any]] = []
    for event in events:
        if not _in_window(event.ts, start, end):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        state = str(payload.get("state") or "")
        if state not in TOTAL_FAILURE_STATES:
            continue
        case_item_id = str(payload.get("case_item_id") or event.entity_id or "")
        case_item = db.get_item(case_item_id) if case_item_id else None
        affected = []
        for item_id in payload.get("affected") or []:
            target = db.get_item(str(item_id))
            affected.append(
                {
                    "item_id": str(item_id),
                    "title": target.title if target is not None else str(item_id),
                }
            )
        rows.append(
            {
                "case_item_id": case_item_id,
                "case_title": case_item.title if case_item is not None else case_item_id,
                "affected": affected,
                "state": state,
                "which": str(payload.get("which") or ""),
                "reason": _first_line(payload.get("reason")),
                "attempts": int(payload.get("attempts") or 0),
                "measured_usd": float(payload.get("measured_usd") or 0.0),
                "allowed_usd": float(payload.get("allowed_usd") or 0.0),
                "measured_h": float(payload.get("measured_h") or 0.0),
                "allowed_h": float(payload.get("allowed_h") or 0.0),
                "conversation_path": str(payload.get("conversation_path") or ""),
                "gate_id": str(payload.get("gate_id") or ""),
                "at": event.ts,
            }
        )
    return {
        "failures": rows[:GROUP_CAP],
        "more": max(0, len(rows) - GROUP_CAP),
        "truncated": truncated,
        "budget": _budget_verdicts(db, start, end),
    }


def _budget_verdicts(db: Any, start: str, end: str) -> list[dict[str, Any]]:
    """Items stopped at their budget ceiling: the recorded verdict, per item."""
    events = db.list_recent_events(
        event_type="item.budget_exhausted", limit=BYPASS_LIMIT
    )
    rows: list[dict[str, Any]] = []
    for event in events:
        if not _in_window(event.ts, start, end):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        item = db.get_item(str(event.entity_id or ""))
        rows.append(
            {
                "item_id": str(event.entity_id or ""),
                "title": item.title if item is not None else str(event.entity_id or ""),
                "stage": str(payload.get("stage") or ""),
                "measured_usd": float(payload.get("measured_usd") or 0.0),
                "allowed_usd": float(payload.get("allowed_usd") or 0.0),
                "ceiling_usd": float(payload.get("ceiling_usd") or 0.0),
                "measured_h": float(payload.get("measured_h") or 0.0),
                "allowed_h": float(payload.get("allowed_h") or 0.0),
                "ceiling_h": float(payload.get("ceiling_h") or 0.0),
                "reason": _first_line(payload.get("reason")),
                "at": event.ts,
            }
        )
    return rows[:GROUP_CAP]


# ---------------------------------------------------------------------------
# Money
# ---------------------------------------------------------------------------


def _group_runs(runs: Iterable[Any], key: Callable[[Any], str]) -> list[dict[str, Any]]:
    totals: dict[str, float] = {}
    for run in runs:
        name = str(key(run) or "").strip()
        if not name:
            continue
        totals[name] = round(totals.get(name, 0.0) + float(run.cost_usd or 0.0), 6)
    rows = [{"name": name, "usd": usd} for name, usd in totals.items()]
    return sorted(rows, key=lambda row: (-row["usd"], row["name"]))


def _sum_usd(rows: Iterable[dict[str, Any]]) -> float:
    return round(sum(float(row["usd"]) for row in rows), 6)


def _reconciles(rows: list[dict[str, Any]], agent_usd: float) -> bool:
    return round(_sum_usd(rows), 2) == round(agent_usd, 2)


def _money(
    db: Any,
    budget_store: Any,
    runs: list[Any],
    day_start: str,
    day_end: str,
    anchor: datetime,
) -> dict[str, Any]:
    state = spend.budget_state(db, budget_store.document(), anchor, window="daily")
    agent_usd = float(state["agent_spend_usd"])
    by_stage = _group_runs(runs, lambda run: run.stage.value)
    by_model = _group_runs(runs, lambda run: str(run.model or ""))
    # The splits group the same rows the total sums; when a write lands between
    # the two reads they disagree and the split is dropped, never re-totalled.
    unattributed = round(agent_usd - _sum_usd(by_model), 6)
    ledger_start = db.earliest_stage_run_start()
    return {
        "spent_usd": state["spent_usd"],
        "agent_spend_usd": agent_usd,
        "fleet_usd": state["fleet_usd"],
        "node_hours": state["node_hours"],
        "window_start": day_start,
        "window_end": day_end,
        "run_count": len(runs),
        "billed_count": sum(1 for run in runs if float(run.cost_usd or 0.0) > 0.0),
        "by_stage": by_stage if _reconciles(by_stage, agent_usd) else [],
        "by_model": by_model if _reconciles(by_model, agent_usd) else [],
        "unattributed_usd": unattributed if abs(unattributed) >= 0.005 else None,
        "ledger_start": ledger_start,
        "before_ledger": bool(ledger_start and day_start < ledger_start),
    }


# ---------------------------------------------------------------------------
# Ships
# ---------------------------------------------------------------------------


def _merge_spec(item: Any) -> dict[str, Any]:
    spec = item.spec if isinstance(item.spec, dict) else {}
    merge = spec.get("merge")
    return merge if isinstance(merge, dict) else {}


def _ship_row(
    job: Any | None,
    source: Any | None,
    merge: dict[str, Any],
    *,
    cached: bool,
) -> dict[str, Any]:
    """One merged PR: the merge job is the factory's record, the source is the card."""
    anchor = source if source is not None else job
    return {
        "item_id": anchor.id if anchor is not None else "",
        "title": anchor.title if anchor is not None else "",
        "job_id": job.id if job is not None else "",
        "kind": anchor.kind.value if anchor is not None else "",
        "recipe_path": anchor.recipe_path if anchor is not None else "",
        "pr_number": merge.get("pr_number") or 0,
        "pr_url": str(merge.get("pr_url") or (anchor.pr_url if anchor is not None else "")),
        "merge_commit": str(merge.get("merge_commit") or ""),
        "shipped_at": str(merge.get("shipped_at") or ""),
        "cached": cached,
    }


def _ships(items: list[Any], start: str, end: str) -> list[dict[str, Any]]:
    """Merge jobs whose ``shipped_at`` falls in the day, then the cached fallback.

    A production item's own ``shipped_at`` is the inclusion transition, so only
    a ``merge_pr`` job's shipped_at is a merge. ``spec.pr_merged_at`` is the
    cache the Pull Requests page refreshes; it can lag and is labelled.
    """
    by_id = {item.id: item for item in items}
    ships: dict[str, dict[str, Any]] = {}
    for item in items:
        if item.kind is not ItemKind.MERGE_PR:
            continue
        merge = _merge_spec(item)
        if str(merge.get("state") or "") != "merged":
            continue
        if not _in_window(item.shipped_at, start, end):
            continue
        source_id = str(merge.get("source_item_id") or "")
        source = by_id.get(source_id)
        ships[source_id or item.id] = _ship_row(
            item, source, {**merge, "shipped_at": item.shipped_at}, cached=False
        )
    for item in items:
        if item.kind is ItemKind.MERGE_PR or item.id in ships:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        merged_at = str(spec.get("pr_merged_at") or "")
        if not _in_window(merged_at, start, end):
            continue
        match = re.search(r"/pull/(\d+)", str(item.pr_url or ""))
        ships[item.id] = _ship_row(
            None,
            item,
            {
                "pr_number": int(match.group(1)) if match else 0,
                "pr_url": item.pr_url,
                "shipped_at": merged_at,
            },
            cached=True,
        )
    return sorted(ships.values(), key=lambda row: (row["shipped_at"], row["item_id"]))


# ---------------------------------------------------------------------------
# Re-pins
# ---------------------------------------------------------------------------


def _decision_block(payload: dict[str, Any]) -> dict[str, Any]:
    details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
    evidence = payload.get("evidence") if isinstance(payload.get("evidence"), dict) else {}
    block = details.get("repin")
    if not isinstance(block, dict):
        block = evidence.get("repin")
    return block if isinstance(block, dict) else {}


def _repin_row(db: Any, item: Any, ship: dict[str, Any]) -> dict[str, Any]:
    row = {
        "item_id": item.id,
        "title": item.title,
        "recipe_path": item.recipe_path,
        "pin": repin.pin_of(item),
        "pr_number": ship["pr_number"],
        "pr_url": ship["pr_url"],
        "merge_commit": ship["merge_commit"],
        "shipped_at": ship["shipped_at"],
        "cached": ship["cached"],
        "decision": "",
        "resolved_by": "",
        "resolved_at": "",
        "decision_note": "",
        "boot_receipt": "",
        "performance": {},
    }
    bypass = autonomy.auto_approved_decision(db, item.id, GateType.SHIP_OR_RETIRE)
    payload = bypass["payload"] if bypass else {}
    if bypass and str(payload.get("class") or "") == repin.REPIN_CLASS:
        block = _decision_block(payload)
        row.update(
            {
                "decision": "auto",
                "resolved_at": bypass["ts"],
                "pin": block.get("pin") or row["pin"],
                "boot_receipt": str(block.get("boot_receipt") or ""),
                "performance": block.get("performance") or {},
            }
        )
        return row
    approved = [
        gate
        for gate in db.list_gates(item_id=item.id)
        if gate.gate_type is GateType.SHIP_OR_RETIRE
        and gate.status is GateStatus.APPROVED
        and isinstance(gate.details.get("repin"), dict)
    ]
    gate = max(approved, key=lambda g: (g.resolved_at, g.id), default=None)
    if gate is not None:
        block = gate.details["repin"]
        row.update(
            {
                "decision": "gate",
                "resolved_by": gate.resolved_by,
                "resolved_at": gate.resolved_at,
                "decision_note": gate.decision_note,
                "pin": block.get("pin") or row["pin"],
                "boot_receipt": str(block.get("boot_receipt") or ""),
                "performance": block.get("performance") or {},
            }
        )
    return row


def _repins(db: Any, items: list[Any], ships: list[dict[str, Any]]) -> dict[str, Any]:
    by_id = {item.id: item for item in items}
    rows = []
    for ship in ships:
        if ship["kind"] != ItemKind.REPIN.value:
            continue
        item = by_id.get(ship["item_id"])
        if item is not None:
            rows.append(_repin_row(db, item, ship))
    return {"rows": rows}


# ---------------------------------------------------------------------------
# Security re-pins
# ---------------------------------------------------------------------------


def _cve_rows(block: dict[str, Any]) -> list[dict[str, Any]]:
    """The verified CVEs the ship recorded; an unverified claim has no entry."""
    rows = []
    for entry in block.get("evidence") or []:
        if not isinstance(entry, dict) or not str(entry.get("cve") or "").strip():
            continue
        rows.append(
            {
                "id": str(entry["cve"]),
                "cvss": entry.get("cvss"),
                "kev": bool(entry.get("kev")),
            }
        )
    return rows


def _security(items: list[Any], ships: list[dict[str, Any]]) -> dict[str, Any]:
    """Security-tolerated re-pins: the recorded regression block is the evidence.

    The ship writes ``spec.security`` from the verified block, so a declared but
    unverified CVE never carries a ``regression`` block and never appears here.
    """
    by_id = {item.id: item for item in items}
    rows = []
    for ship in ships:
        item = by_id.get(ship["item_id"])
        if item is None:
            continue
        spec = item.spec if isinstance(item.spec, dict) else {}
        block = spec.get("security") if isinstance(spec.get("security"), dict) else {}
        regression = (
            block.get("regression") if isinstance(block.get("regression"), dict) else None
        )
        if regression is None:
            continue
        retest = spec.get("retest") if isinstance(spec.get("retest"), dict) else {}
        rows.append(
            {
                "item_id": item.id,
                "title": item.title,
                "recipe_path": str(retest.get("original") or item.recipe_path),
                "pin": regression.get("pin") or repin.pin_of(item),
                "cves": _cve_rows(block),
                "max_cvss": block.get("max_cvss"),
                "kev": bool(block.get("kev")),
                "metric": str(regression.get("metric") or ""),
                "cell": str(regression.get("cell") or ""),
                "measured": regression.get("measured"),
                "baseline": regression.get("baseline"),
                "delta_pct": regression.get("delta_pct"),
                "tolerated_pct": regression.get("tolerated_pct"),
                "receipt_id": str(regression.get("receipt_id") or ""),
                "pr_number": regression.get("pr_number") or ship["pr_number"],
                "shipped_at": ship["shipped_at"],
            }
        )
    return {"rows": rows}


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


def _failures(
    runs: list[Any], findings: list[Any], start: str, end: str
) -> dict[str, Any]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        if str(run.status or "") != "failed":
            continue
        key = (run.stage.value, str(run.error_class or ""))
        entry = groups.setdefault(
            key,
            {
                "stage": key[0],
                "error_class": key[1],
                "count": 0,
                "items": [],
                "detail": "",
            },
        )
        entry["count"] += 1
        if run.item_id not in entry["items"]:
            entry["items"].append(run.item_id)
        if not entry["detail"]:
            entry["detail"] = _first_line(run.error_detail)
    rows = sorted(groups.values(), key=lambda row: (-row["count"], row["stage"], row["error_class"]))

    finding_groups: dict[tuple[str, str], dict[str, Any]] = {}
    for finding in findings:
        raised = _in_window(finding.first_seen, start, end)
        if not raised and not _in_window(finding.last_seen, start, end):
            continue
        key = (finding.detector, finding.severity)
        entry = finding_groups.setdefault(
            key, {"detector": key[0], "severity": key[1], "raised": 0, "firing": 0}
        )
        entry["raised" if raised else "firing"] += 1
    finding_rows = sorted(
        finding_groups.values(),
        key=lambda row: (-(row["raised"] + row["firing"]), row["detector"], row["severity"]),
    )
    return {
        "runs": rows[:GROUP_CAP],
        "run_more": max(0, len(rows) - GROUP_CAP),
        "findings": finding_rows[:GROUP_CAP],
        "finding_more": max(0, len(finding_rows) - GROUP_CAP),
    }


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def _gates(db: Any, start: str, end: str) -> dict[str, Any]:
    resolved = [gate for gate in db.list_gates() if _in_window(gate.resolved_at, start, end)]
    counts: dict[tuple[str, str], int] = {}
    owner_gates = []
    for gate in resolved:
        gate_class = gate_rules.classify_gate(gate)
        key = (gate_class, gate.gate_type.value)
        counts[key] = counts.get(key, 0) + 1
        if gate_class == "owner":
            owner_gates.append(
                {
                    "gate_id": gate.id,
                    "item_id": gate.item_id,
                    "gate_type": gate.gate_type.value,
                    "summary": gate.summary,
                    "resolved_by": gate.resolved_by,
                    "resolved_at": gate.resolved_at,
                    "decision_note": gate.decision_note,
                }
            )
    decisions = [
        {"class": key[0], "gate_type": key[1], "count": count}
        for key, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]

    events = db.list_recent_events(event_type=autonomy.GATE_BYPASS_EVENT, limit=BYPASS_LIMIT)
    truncated = len(events) >= BYPASS_LIMIT and _in_window(events[0].ts, start, end)
    auto_counts: dict[tuple[str, str], int] = {}
    for event in events:
        if not _in_window(event.ts, start, end):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        key = (str(payload.get("class") or ""), str(payload.get("gate_type") or ""))
        auto_counts[key] = auto_counts.get(key, 0) + 1
    auto = [
        {"class": key[0], "gate_type": key[1], "count": count}
        for key, count in sorted(auto_counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]
    waiting = sum(
        1
        for gate in db.list_gates(status=GateStatus.PENDING)
        if gate_rules.classify_gate(gate) == "owner"
    )
    return {
        "decisions": decisions,
        "owner_gates": owner_gates,
        "auto": auto,
        "bypass_truncated": truncated,
        "waiting": waiting,
    }


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


_OUTCOME_WORDS = {
    "proceed": "moved on",
    "proceeded": "moved on",
    "moved_on": "moved on",
    "retire": "retired",
    "retired": "retired",
    "ask_once": "asked once",
    "asked_once": "asked once",
    "asked": "asked once",
    "parked_review": "parked for review",
}


def _outcomes(db: Any, start: str, end: str) -> dict[str, Any]:
    """Expired waits resolved in this window, in plain words."""
    events = db.list_recent_events(event_type="wait.resolved", limit=BYPASS_LIMIT)
    rows: list[dict[str, Any]] = []
    for event in events:
        if not _in_window(event.ts, start, end):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        item_id = str(event.entity_id or payload.get("item_id") or "")
        item = db.get_item(item_id) if item_id else None
        outcome = str(payload.get("outcome") or "")
        rows.append(
            {
                "item_id": item_id,
                "title": item.title if item is not None else item_id,
                "state": str(payload.get("state") or ""),
                "outcome": outcome,
                "result": _OUTCOME_WORDS.get(outcome, outcome or "resolved"),
                "reason": str(payload.get("reason") or ""),
                "at": event.ts,
            }
        )
    return {
        "rows": rows[:GROUP_CAP],
        "total": len(rows),
        "more": max(0, len(rows) - GROUP_CAP),
    }


def _discoveries(db: Any, start: str, end: str) -> dict[str, Any]:
    """The day's sweeps, accepted cards, and refused candidates grouped by reason."""
    events = db.list_recent_events(event_type="discovery.finished", limit=BYPASS_LIMIT)
    truncated = len(events) >= BYPASS_LIMIT and _in_window(events[0].ts, start, end)
    sweeps = accepted = refused = 0
    groups: dict[str, dict[str, Any]] = {}
    for event in events:
        if not _in_window(event.ts, start, end):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        sweeps += 1
        accepted += len(payload.get("discovered") or [])
        for row in payload.get("screen_report") or []:
            if not isinstance(row, dict) or str(row.get("decision") or "") == "accepted":
                continue
            reason = str(row.get("reason") or "unknown")
            group = groups.setdefault(reason, {"reason": reason, "count": 0, "examples": []})
            group["count"] += 1
            refused += 1
            title = str(row.get("title") or row.get("model_repo") or "").strip()
            if title and len(group["examples"]) < 5:
                group["examples"].append(title)
    for group in groups.values():
        group["more"] = max(0, int(group["count"]) - len(group["examples"]))
    by_reason = sorted(groups.values(), key=lambda row: (-row["count"], row["reason"]))
    return {
        "available": not truncated,
        "sweeps": sweeps,
        "accepted": accepted,
        "refused": refused,
        "by_reason": by_reason,
    }


# ---------------------------------------------------------------------------
# Boots
# ---------------------------------------------------------------------------


def _boots(db: Any, start: str, end: str) -> dict[str, Any]:
    receipts = [
        receipt
        for receipt in db.list_receipts()
        if _in_window(receipt.created_at, start, end)
    ]
    receipts.sort(key=lambda receipt: (receipt.created_at, receipt.id), reverse=True)
    return {
        "total": len(receipts),
        "rows": [
            {
                "id": receipt.id,
                "item_id": receipt.item_id,
                "recipe_path": receipt.recipe_path,
                "boot_verdict": receipt.boot_verdict,
                "measured": bool(receipt.measured),
                "ttr_s": receipt.ttr_s,
            }
            for receipt in receipts[:BOOT_CAP]
        ],
    }
