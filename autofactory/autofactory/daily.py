"""One UTC day of factory work: money, ships, re-pins, security re-pins, failures, gates, boots.

Read-only by construction: every number is a stored record read through an
existing accessor, the money total is ``spend.budget_state`` (one computation,
the same one every spend surface uses), and nothing here calls a model, GitHub
or a write path. Absence is a sentence the caller renders, never a zero.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import re
from typing import Any, Callable, Iterable

from autofactory import autonomy, gates as gate_rules, repin, spend
from autofactory.models import GateStatus, GateType, ItemKind, Stage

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
RATCHET_HELD_SENTENCE = "No candidate cleared the bar today; the ratchet held."
STAGE_LABELS: dict[str, str] = {
    Stage.FIT_ASSESSMENT.value: "fit check",
    Stage.PRE_PRODUCTION.value: "boot",
    Stage.PERFORMANCE_ASSESSMENT.value: "benchmark",
}
LABELS: dict[str, str] = {
    "fit": "fit check",
    "pre-production": "boot",
    "performance": "benchmark",
    "waiting_on_owner": "waiting on you",
    "waiting": "waiting on you",
    "converted_gates": "handled automatically",
    "converted": "handled automatically",
    "automatic": "handled automatically",
    **STAGE_LABELS,
}
_SUCCESS_RUN_STATUSES = frozenset({"ok", "succeeded", "done", "completed", "passed"})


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


_SIGNALS = {
    1: "SIGHUP",
    2: "SIGINT",
    6: "SIGABRT",
    9: "SIGKILL",
    11: "SIGSEGV",
    13: "SIGPIPE",
    15: "SIGTERM",
}
_OPERATOR_TEXT_MAX = 300
_EXIT_RE = re.compile(
    r"^([A-Za-z][\w.-]*)\s+exited\s+(?:with\s+)?(?:rc=|code\s+)?(\d+)\b\s*:?\s*(.*)$"
)
_EMBEDDED_RE = re.compile(
    r'\\?"(?:errorMessage|error_message|message|error|detail|reason|summary)\\?"\s*:\s*\\?"((?:[^"\\]|\\.)*)\\?"'
)
_LIST_REPR_RE = re.compile(
    r"\[((?:'[^']*'|\"[^\"]*\")(?:\s*,\s*(?:'[^']*'|\"[^\"]*\"))+)\]"
)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _throughput_summary(throughput: Any) -> str:
    """Plain words for one receipt's throughput block; never a dict repr."""
    if not isinstance(throughput, dict):
        return ""
    cells = throughput.get("cells")
    readings: list[str] = []
    legs_values: list[float] = []
    if isinstance(cells, list):
        for cell in cells:
            if not isinstance(cell, dict):
                continue
            rate = _number(cell.get("tg_ts_mean"))
            if rate is None:
                rate = _number(cell.get("tps"))
            if rate is None:
                continue
            concurrency = cell.get("concurrency")
            if concurrency is not None and not isinstance(concurrency, bool):
                label = f"C{concurrency}"
            else:
                label = str(cell.get("cell") or cell.get("name") or "").strip()
            if not label:
                continue
            readings.append(f"{label} {rate:.0f}")
            cell_legs = _number(cell.get("aggregated_legs"))
            if cell_legs is not None:
                legs_values.append(cell_legs)
    if not readings:
        return ""
    legs = _number(throughput.get("legs"))
    if legs is None and legs_values:
        legs = max(legs_values)
    notes: list[str] = []
    if legs is not None and legs > 0:
        notes.append(f"{legs:.0f} leg{'s' if legs != 1 else ''}")
    paired = throughput.get("paired_baseline")
    if isinstance(paired, dict):
        receipt_id = str(paired.get("receipt_id") or "").strip()
        if receipt_id:
            notes.append(f"paired baseline {receipt_id}")
    suffix = f" ({', '.join(notes)})" if notes else ""
    return f"{' / '.join(readings)} tg t/s{suffix}"


def _quality_summary(quality: Any) -> str:
    """Plain words for one receipt's quality block; never a dict repr."""
    if not isinstance(quality, dict):
        return ""
    axes = quality.get("axes")
    parts: list[str] = []
    notes: list[str] = []
    if isinstance(axes, dict):
        for key, axis in axes.items():
            if not isinstance(axis, dict):
                continue
            name = str(axis.get("axis") or key or "").strip().replace("_", " ")
            if not name:
                continue
            label = "BFCL" if name.lower() == "bfcl" else name
            passed = _number(axis.get("passed"))
            total = _number(axis.get("total"))
            score = _number(axis.get("score"))
            if passed is not None and total is not None:
                text = f"{label} {passed:.0f}/{total:.0f}"
                if (
                    score is not None
                    and total > 0
                    and abs(score - passed / total) > 0.005
                ):
                    text = f"{text} (score {score:g})"
            elif score is not None:
                text = f"{label} score {score:g}"
            elif axis.get("ok") is False:
                text = f"{label} failed"
            else:
                continue
            counts: list[str] = []
            for field, singular, plural in (
                ("error_count", "error", "errors"),
                ("empty_count", "empty reply", "empty replies"),
                ("truncated_count", "truncated", "truncated"),
            ):
                count = _number(axis.get(field))
                if count is not None and count > 0:
                    word = singular if count == 1 else plural
                    counts.append(f"{count:.0f} {word}")
            if counts:
                text = f"{text} [{', '.join(counts)}]"
            parts.append(text)
            metadata = axis.get("metadata")
            if isinstance(metadata, dict):
                for meta_key, meta_value in metadata.items():
                    if isinstance(meta_value, bool):
                        rendered = "yes" if meta_value else "no"
                    elif isinstance(meta_value, (str, int, float)):
                        rendered = str(meta_value).strip()
                        if not rendered or len(rendered) > 40:
                            continue
                    else:
                        continue
                    note = f"{meta_key} {rendered}"
                    if note not in notes and len(notes) < 3:
                        notes.append(note)
    if not parts:
        passed = _number(quality.get("passed"))
        total = _number(quality.get("total"))
        score = _number(quality.get("score"))
        if passed is not None and total is not None:
            parts.append(f"passed {passed:.0f}/{total:.0f}")
        if score is not None:
            parts.append(f"score {score:g}")
    if not parts:
        return ""
    rendered = ", ".join(parts)
    if notes:
        rendered += f" ({', '.join(notes)})"
    return rendered


def _json_message(value: Any, depth: int = 0) -> str:
    if not isinstance(value, dict) or depth > 3:
        return ""
    for key in ("errorMessage", "error_message", "message", "error", "detail", "reason", "summary"):
        item = value.get(key)
        if isinstance(item, str):
            text = _operator_text(item)
            if text and text != "structured error":
                return text
        elif isinstance(item, dict):
            nested = _json_message(item, depth + 1)
            if nested:
                return nested
    return ""


def _structured_summary(value: Any) -> str:
    if isinstance(value, dict):
        message = _json_message(value)
        if message:
            return message
        keys = ", ".join(str(key) for key in list(value)[:4])
        return f"structured error ({keys})" if keys else "structured error"
    return f"structured error ({len(value)} entries)"


def _embedded_message(text: str) -> str:
    for match in _EMBEDDED_RE.finditer(text):
        raw = (
            match.group(1)
            .replace('\\"', '"')
            .replace("\\n", " ")
            .replace("\\t", " ")
        )
        cleaned = _operator_text(raw)
        if cleaned and cleaned != "structured error":
            return cleaned
    return ""


def _looks_like_payload(text: str) -> bool:
    if not text:
        return False
    if text.startswith(("{", "[")) or "\\\"" in text or "{'" in text or '{"' in text:
        return True
    return bool(re.search(r'[{,]\s*"[^"]+"\s*:', text))


def _blob_start(text: str) -> int:
    positions = [
        index
        for marker in ("{'", '{"', '\\"', "[{")
        if (index := text.find(marker)) > 0
    ]
    match = re.search(r'[{,]\s*"[^"]+"\s*:', text)
    if match and match.start() > 0:
        positions.append(match.start())
    return min(positions) if positions else -1


def _unquote_list(match: re.Match[str]) -> str:
    return ", ".join(
        left or right
        for left, right in re.findall(r"'([^']*)'|\"([^\"]*)\"", match.group(1))
    )


def _clean_operator_text(text: str) -> str:
    text = _LIST_REPR_RE.sub(_unquote_list, text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > _OPERATOR_TEXT_MAX:
        cut = text[: _OPERATOR_TEXT_MAX - 1]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        text = cut.rstrip(" :,;.-") + "…"
    return text


def _operator_text(value: Any) -> str:
    """First readable operator line; raw JSON/dict payloads become words."""
    if isinstance(value, (dict, list)):
        return _structured_summary(value)
    text = _first_line(value)
    if not text:
        return ""
    if text[0] in "{[":
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            return _structured_summary(parsed)
        return _embedded_message(text) or "structured error"
    match = _EXIT_RE.match(text)
    if match:
        who, code_text, rest = match.groups()
        code = int(code_text)
        if code >= 128 and code - 128 in _SIGNALS:
            return f"{who} exited {code}: {_SIGNALS[code - 128]}"
        rest = rest.strip()
        if rest and not _looks_like_payload(rest):
            return _clean_operator_text(f"{who} exited {code}: {rest}")
        return f"{who} exited {code}"
    if _looks_like_payload(text):
        embedded = _embedded_message(text)
        if embedded:
            return embedded
        cut = _blob_start(text)
        if cut > 0:
            text = text[:cut].rstrip(" :,;.-")
        else:
            return "structured error"
    return _clean_operator_text(text)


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
        "mission": _mission(db, items, runs, day_start, day_end, anchor),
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
# Mission / ratchet
# ---------------------------------------------------------------------------


def _lane_for(item: Any, recipe_path: str) -> str:
    lane = str(getattr(item, "target_lane", "") or "").strip()
    if lane:
        return lane
    parts = [part for part in str(recipe_path or "").split("/") if part]
    if len(parts) >= 3 and parts[0] in {"recipes", "attic"}:
        return parts[1]
    return parts[-2] if len(parts) >= 2 else ""


def _replacement(db: Any, item: Any) -> tuple[str, dict[str, Any]]:
    spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
    link = spec.get("supersedes")
    if isinstance(link, dict) and str(link.get("recipe_path") or "").strip():
        path = str(link["recipe_path"]).strip()
        return path, {"recipe_path": path, "supersedes": dict(link)}
    pin = repin.pin_of(item)
    if pin:
        field = str(pin.get("field") or "pin")
        return f"{field}: {pin['from']} -> {pin['to']}", {"pin": pin}
    retest = repin.retest_of(item)
    if retest and str(retest.get("original") or "").strip():
        original = str(retest["original"]).strip()
        return original, {"recipe_path": original, "pin": retest.get("pin") or {}}
    try:
        reclaims = [row for row in db.list_reclaims() if row.item_id == item.id]
    except Exception:  # noqa: BLE001 - a partial store still renders the rest
        reclaims = []
    if reclaims:
        row = reclaims[-1]
        text = f"{row.kind}: {row.old_value} -> {row.new_value}"
        return text, {
            "recipe_path": row.recipe_path,
            "kind": row.kind,
            "old_value": row.old_value,
            "new_value": row.new_value,
        }
    for gate in db.list_gates(item_id=item.id):
        details = gate.details if isinstance(getattr(gate, "details", None), dict) else {}
        supersede = details.get("supersede")
        if isinstance(supersede, dict) and str(supersede.get("existing_recipe") or "").strip():
            path = str(supersede["existing_recipe"]).strip()
            return path, {"recipe_path": path, "supersede": dict(supersede)}
    return "", {}


def _evidence_receipt(receipts: list[Any]) -> Any | None:
    candidates = [
        receipt
        for receipt in receipts
        if (isinstance(receipt.throughput, dict) and receipt.throughput)
        or (isinstance(receipt.quality, dict) and receipt.quality)
    ]
    if not candidates:
        return None
    measured = [receipt for receipt in candidates if receipt.measured]
    pool = measured or candidates
    return max(pool, key=lambda receipt: (receipt.created_at, receipt.id))


def _baseline_receipt(db: Any, item: Any, receipt: Any, by_id: dict[str, Any]) -> Any | None:
    baseline_id = ""
    if isinstance(receipt.throughput, dict):
        paired = receipt.throughput.get("paired_baseline")
        if isinstance(paired, dict):
            baseline_id = str(paired.get("receipt_id") or "")
    if not baseline_id:
        spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
        performance = spec.get("performance") if isinstance(spec.get("performance"), dict) else {}
        baseline_id = str(performance.get("baseline_receipt") or "")
    return by_id.get(baseline_id) if baseline_id else None


def _ship_evidence(ship: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": ship.get("job_id", ""),
        "pr_number": ship.get("pr_number", 0),
        "pr_url": ship.get("pr_url", ""),
        "merge_commit": ship.get("merge_commit", ""),
        "shipped_at": ship.get("shipped_at", ""),
        "cached": bool(ship.get("cached")),
    }


def _receipt_evidence(receipt: Any) -> dict[str, Any]:
    return {
        "id": receipt.id,
        "recipe_path": receipt.recipe_path,
        "boot_verdict": receipt.boot_verdict,
        "oom_verdict": receipt.oom_verdict,
        "measured": bool(receipt.measured),
        "ttr_s": receipt.ttr_s,
        "throughput": dict(receipt.throughput or {}),
        "quality": dict(receipt.quality or {}),
        "created_at": receipt.created_at,
    }


def _stage_label(stage: str) -> str:
    return LABELS.get(stage, stage.replace("_", " "))


def _top_defect(
    db: Any,
    items: list[Any],
    runs: list[Any],
    ships: list[dict[str, Any]],
    start: str,
    end: str,
) -> str:
    by_id = {item.id: item for item in items}
    failed = [run for run in runs if str(run.status or "") == "failed"]
    if failed:
        run = max(failed, key=lambda row: (str(row.finished_at or row.started_at or ""), row.id))
        item = by_id.get(run.item_id)
        title = item.title if item is not None else run.item_id
        stage = _stage_label(str(run.stage.value if hasattr(run.stage, "value") else run.stage))
        detail = _operator_text(run.error_detail)
        error_class = str(run.error_class or "error")
        return f"{stage} failed for {title}: {error_class}" + (
            f" — {detail}" if detail else ""
        )
    shipped_ids = {str(ship.get("item_id") or "") for ship in ships}
    for item in items:
        if item.id not in shipped_ids:
            continue
        spec = item.spec if isinstance(getattr(item, "spec", None), dict) else {}
        security = spec.get("security") if isinstance(spec.get("security"), dict) else {}
        regression = security.get("regression")
        if isinstance(regression, dict):
            metric = str(regression.get("metric") or "performance")
            delta = regression.get("delta_pct")
            suffix = f" ({delta}%)" if delta is not None else ""
            return f"Regression shipped on {item.title}: {metric}{suffix}"
    try:
        events = db.list_recent_events(limit=BYPASS_LIMIT)
    except Exception:  # noqa: BLE001 - a partial event log still renders the rest
        events = []
    for event in events:
        if event.event_type != "item.repin_not_required" or not _in_window(event.ts, start, end):
            continue
        payload = event.payload if isinstance(event.payload, dict) else {}
        code = str(payload.get("code") or "")
        if "regression" not in code.lower():
            continue
        item = by_id.get(event.entity_id)
        title = item.title if item is not None else str(event.entity_id)
        return f"Re-pin rejected for {code.replace('_', ' ')} on {title}"
    try:
        findings = db.list_watch_findings()
    except Exception:  # noqa: BLE001 - a partial finding table still renders the rest
        findings = []
    for finding in findings:
        if not (
            _in_window(finding.first_seen, start, end)
            or _in_window(finding.last_seen, start, end)
        ):
            continue
        severity = str(finding.severity or "")
        if severity not in {"warn", "warning", "error", "critical"}:
            continue
        return f"Watch finding: {finding.detector} {severity} on {finding.subject}"
    for gate in db.list_gates():
        if not _in_window(gate.resolved_at, start, end):
            continue
        if gate.status is not GateStatus.REJECTED:
            continue
        return f"Gate failed: {gate.gate_type.value} — {gate.summary}"
    return ""


def _mission(
    db: Any,
    items: list[Any],
    runs: list[Any],
    start: str,
    end: str,
    anchor: datetime,
) -> dict[str, Any]:
    """The day's ratchet: evidence-backed advances, motion counts, held verdict."""
    by_id = {item.id: item for item in items}
    ships = _ships(items, start, end)
    all_receipts = db.list_receipts()
    receipts_by_item: dict[str, list[Any]] = {}
    receipts_by_id: dict[str, Any] = {}
    for receipt in all_receipts:
        receipts_by_item.setdefault(receipt.item_id, []).append(receipt)
        receipts_by_id[receipt.id] = receipt

    advanced: list[dict[str, Any]] = []
    for ship in ships:
        item = by_id.get(str(ship.get("item_id") or ""))
        if item is None:
            continue
        receipt = _evidence_receipt(receipts_by_item.get(item.id, []))
        if receipt is None:
            continue
        replaced_text, replaced_detail = _replacement(db, item)
        baseline = _baseline_receipt(db, item, receipt, receipts_by_id)
        throughput = dict(receipt.throughput or {})
        quality = dict(receipt.quality or {})
        evidence: dict[str, Any] = {
            "ship": _ship_evidence(ship),
            "receipt_id": receipt.id,
            "receipt": _receipt_evidence(receipt),
            "throughput": throughput,
            "quality": quality,
            "throughput_summary": _throughput_summary(throughput),
            "quality_summary": _quality_summary(quality),
            "replaced": replaced_detail,
        }
        if baseline is not None:
            evidence["baseline"] = _receipt_evidence(baseline)
        advanced.append(
            {
                "item_id": item.id,
                "title": item.title,
                "lane": _lane_for(item, str(item.recipe_path or ship.get("recipe_path") or "")),
                "recipe_path": item.recipe_path or str(ship.get("recipe_path") or ""),
                "replaced": replaced_text,
                "evidence": evidence,
            }
        )

    fitted: set[str] = {str(row["item_id"]) for row in advanced}
    booted: set[str] = set()
    benchmarked: set[str] = set()
    for run in runs:
        status = str(getattr(run.status, "value", run.status) or "")
        if status not in _SUCCESS_RUN_STATUSES:
            continue
        stage = str(getattr(run.stage, "value", run.stage) or "")
        if stage == Stage.FIT_ASSESSMENT.value:
            fitted.add(run.item_id)
        elif stage == Stage.PRE_PRODUCTION.value:
            booted.add(run.item_id)
        elif stage == Stage.PERFORMANCE_ASSESSMENT.value:
            benchmarked.add(run.item_id)
    for receipt in all_receipts:
        if not _in_window(receipt.created_at, start, end):
            continue
        if str(receipt.boot_verdict or "").strip():
            booted.add(receipt.item_id)
        if receipt.throughput or receipt.quality:
            benchmarked.add(receipt.item_id)
    top_defect = _top_defect(db, items, runs, ships, start, end)
    held = not advanced
    return {
        "advanced": advanced,
        "counts": {
            "fitted": len(fitted),
            "booted": len(booted),
            "benchmarked": len(benchmarked),
        },
        "held": held,
        "sentence": RATCHET_HELD_SENTENCE if held else "",
        "top_defect": top_defect,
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
                "reason": _operator_text(payload.get("reason")),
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
                "reason": _operator_text(payload.get("reason")),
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
    a ``merge_pr`` job's shipped_at is a merge; a done ``asset`` card is also a
    completed acquisition. ``spec.pr_merged_at`` is the cache the Pull
    Requests page refreshes; it can lag and is labelled.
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
        if item.kind is not ItemKind.ASSET or item.stage is not Stage.DONE:
            continue
        if not _in_window(item.shipped_at, start, end):
            continue
        ships[item.id] = _ship_row(
            None,
            item,
            {"shipped_at": item.shipped_at},
            cached=False,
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
            entry["detail"] = _operator_text(run.error_detail)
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
