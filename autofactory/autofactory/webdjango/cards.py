"""Pure card model: short titles, human blocks, evidence, estimates, raw json.

Cards are plain dicts so templates and the JSON drawer share one contract:
``{title, why, class, status_indicator, fields, summary, evidence, evidence_note,
estimates, notes, raw, raw_json}``. Titles derive from gate type and item; a
gate's own summary prose never becomes its title.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Iterable

from autofactory.models import model_card_url
from autofactory.webdjango.labels import field, human_block, human_time, link_for, scalar_value

OWNER_GATE_TYPES = {"ship_or_retire", "license_unlock", "post_fit"}

OWNER_WHY = "The factory needs your decision; no agent has the authority to take this step."
TECHNICAL_WHY = (
    "The factory hit a technical failure it handles itself; you are only asked "
    "if tier 3 needs a boundary only you can cross."
)
TIER3_WHY = (
    "The factory's agent reached a boundary only you can cross. Its question is "
    "below, followed by what it already tried."
)

GATE_TITLES = {
    "ship_or_retire": "Ship or retire",
    "license_unlock": "License approval",
    "post_fit": "Post-fit decision",
    "asset_acquisition": "Asset acquisition",
    "failure_triage": "Owner decision",
    "unknown_exception": "Exception decision",
}

STATE_WORDS = {
    "active": "handling",
    "waiting": "waiting",
    "escalated": "escalated",
    "resolved": "resolved",
}


def _json_text(payload: Any) -> str:
    try:
        return json.dumps(payload, indent=2, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return str(payload)


def _card(
    *,
    title: str,
    why: str = "",
    card_class: str = "",
    status_indicator: str = "",
    status_class: str = "",
    fields: Iterable[dict[str, str]] = (),
    summary: Iterable[dict[str, str]] = (),
    evidence: Iterable[dict[str, str]] = (),
    evidence_note: str = "",
    estimates: dict[str, str] | None = None,
    notes: Iterable[str] = (),
    raw: Any = None,
) -> dict[str, Any]:
    return {
        "title": title,
        "why": why,
        "class": card_class,
        "status_indicator": status_indicator,
        "status_class": status_class,
        "fields": list(fields),
        "summary": list(summary),
        "evidence": list(evidence),
        "evidence_note": evidence_note,
        "estimates": estimates or _estimates(),
        "notes": [str(note) for note in notes if note],
        "raw": raw,
        "raw_json": _json_text(raw),
    }


def _estimates(
    *,
    estimate_h: Any = None,
    recorded_h: Any = None,
    recorded_usd: Any = None,
    remaining_usd: Any = None,
    basis: str = "Item plan versus recorded stage runs (interrupted runs excluded).",
    fallback: str = "No estimate recorded",
) -> dict[str, str]:
    time_parts = []
    if estimate_h is not None:
        time_parts.append(f"{scalar_value('estimate_h', 'estimate_h', estimate_h)} planned")
    if recorded_h is not None:
        time_parts.append(f"{scalar_value('recorded_h', 'recorded_h', recorded_h)} recorded")
    cost_parts = []
    if recorded_usd is not None:
        cost_parts.append(f"{scalar_value('recorded_usd', 'recorded_usd', recorded_usd)} recorded")
    if remaining_usd is not None:
        cost_parts.append(
            f"{scalar_value('remaining_budget_usd', 'remaining_budget_usd', remaining_usd)} budget left"
        )
    return {
        "time": " · ".join(time_parts) if time_parts else fallback,
        "cost": " · ".join(cost_parts) if cost_parts else "No cost recorded",
        "basis": basis,
    }


def _first(*values: Any) -> Any:
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None


def _model_evidence(*sources: Any) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for source in sources:
        if isinstance(source, dict):
            values = [source.get("model_card_url"), *(source.get("source_urls") or [])]
            repo = str(source.get("model_repo") or "")
        else:
            values = list(source or [])
            repo = ""
        if repo and "/" in repo and not repo.startswith(("/", "~")):
            values.append(model_card_url(repo))
        for value in values:
            href = link_for(value)
            if href and href not in seen:
                seen.add(href)
                rows.append(field("Model card" if "huggingface.co" in href else "Source", href, href=href))
    return rows


def _last_update_text(value: Any) -> str:
    if isinstance(value, dict):
        when = human_time(value.get("at") or value.get("ts") or value.get("updated_at"))
        text = str(value.get("text") or value.get("message") or value.get("state") or "")
        parts = [part for part in (when, text) if part]
        return " · ".join(parts) or "updated"
    return human_time(value)


def _age_text(age_s: Any) -> str:
    try:
        seconds = float(age_s)
    except (TypeError, ValueError):
        return ""
    if seconds < 3600:
        return f"{int(seconds // 60)} min"
    if seconds < 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"


def _tier_history_text(entries: Any) -> str:
    if not isinstance(entries, list) or not entries:
        return ""
    lines = []
    for entry in entries:
        if not isinstance(entry, dict):
            lines.append(str(entry))
            continue
        tier = entry.get("tier") or entry.get("gate_tier") or "?"
        state = entry.get("state") or entry.get("status") or "unknown"
        reason = entry.get("reason") or entry.get("agent_reason") or entry.get("summary") or ""
        when = human_time(entry.get("at") or entry.get("resolved_at") or entry.get("requested_at"))
        line = f"Tier {tier} · {state}"
        if when:
            line += f" · {when}"
        if reason:
            line += f" · {reason}"
        lines.append(line)
    return " | ".join(lines)


def _classification(gate: dict[str, Any], gate_class: str | None) -> str:
    explicit = gate_class or gate.get("class") or gate.get("support_class")
    if explicit in {"owner", "technical"}:
        return str(explicit)
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    if details.get("support_class") in {"owner", "technical"}:
        return str(details["support_class"])
    try:  # one classification helper, owned by the factory
        from autofactory.gates import classify_gate

        return str(classify_gate(gate))
    except ImportError:
        gate_type = str(gate.get("gate_type") or details.get("gate_type") or "")
        return "owner" if gate_type in OWNER_GATE_TYPES else "technical"


def _handling(gate: dict[str, Any]) -> dict[str, Any]:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling")
    return handling if isinstance(handling, dict) else {}


def _tier(gate: dict[str, Any], handling: dict[str, Any]) -> int:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    raw = _first(gate.get("tier"), handling.get("tier"), details.get("tier"))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def gate_card(gate: dict[str, Any], gate_class: str | None = None) -> dict[str, Any]:
    """Owner or technical card with a short derived title and human fields."""
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
    gate_type = str(gate.get("gate_type") or details.get("gate_type") or "")
    card_class = _classification(gate, gate_class)
    handling = _handling(gate)
    tier = _tier(gate, handling)
    state = str(_first(gate.get("state"), handling.get("state"), "waiting" if card_class == "technical" else "pending"))
    tier3 = card_class == "technical" and (
        state == "escalated" or bool(gate.get("tier_3") or details.get("tier_3"))
    )
    item_name = str(
        _first(item.get("title"), details.get("model_title"), gate.get("item_title"), gate.get("item_id"), "item")
    )
    question = str(_first(details.get("question"), gate.get("question"), "") or "")
    reason = str(_first(details.get("agent_reason"), gate.get("agent_reason"), "") or "")
    tier_history = _first(gate.get("tier_history"), details.get("tier_history"))
    waiting_reason = str(_first(handling.get("waiting_reason"), details.get("waiting_reason"), "") or "")
    last_update = _first(gate.get("last_agent_update"), details.get("last_agent_update"))
    if not last_update and isinstance(details.get("agent_updates"), list) and details["agent_updates"]:
        last_update = details["agent_updates"][-1]
    age = _age_text(gate.get("age_s"))

    base = GATE_TITLES.get(gate_type, "Decision")
    if card_class == "technical" and gate_type == "failure_triage":
        base = "Technical support"
    title = f"Technical decision — {item_name}" if tier3 else f"{base} — {item_name}"

    if card_class == "owner":
        why = OWNER_WHY
        if str(gate.get("status") or "") == "deferred" or state == "active":
            status = "Agent handling · waiting for the outcome"
            status_class = "ok"
        else:
            status = "Owner approval needed"
            status_class = "warn"
    elif tier3:
        why = TIER3_WHY
        status = "Tier 3 · escalated · owner decision"
        status_class = "err"
    else:
        why = TECHNICAL_WHY
        word = STATE_WORDS.get(state, state)
        status = f"Tier {tier or 1} · {word}"
        status_class = "warn" if word in {"waiting", "handling"} else "err"

    curated = [
        field("Gate", gate.get("id") or ""),
        field("Item", item_name),
        field("Type", gate_type or "unknown"),
        field("Class", card_class),
        field("Status", gate.get("status") or ""),
        field("Requested", human_time(gate.get("requested_at"))),
    ]
    if age:
        curated.append(field("Age", age))
    if card_class == "technical":
        curated.append(field("Tier", tier or 1))
        curated.append(field("Agent state", STATE_WORDS.get(state, state)))
        if last_update:
            curated.append(field("Last agent update", _last_update_text(last_update)))
    curated = [row for row in curated if row["value"] not in ("", None)]
    skip = {
        "gate_type",
        "support_class",
        "question",
        "tier_history",
        "agent_reason",
        "summary",
        "agent_handling",
        "agent_updates",
        "operator_instruction",
    }
    fields = curated + human_block(details, skip=skip)

    summary: list[dict[str, str]] = []
    if tier3:
        summary.append({"label": "Agent question", "text": question or "The agent escalated without a question."})
        tried = _tier_history_text(tier_history)
        if not tried:
            attempts = _first(details.get("attempt_count"), details.get("attempts"))
            tried = f"{attempts} earlier attempt(s); the technical tab carries the history." if attempts else ""
        if tried:
            summary.append({"label": "What the agent tried", "text": tried})
    elif question:
        summary.append({"label": "Question", "text": question})
        if gate.get("summary"):
            summary.append({"label": "Context", "text": str(gate["summary"])})
    elif gate.get("summary"):
        summary.append({"label": "", "text": str(gate["summary"])})

    evidence = _model_evidence(details, item)
    for key, label in (("receipt_dir", "Receipt directory"), ("log_path", "Log path")):
        value = str(details.get(key) or "")
        if value:
            evidence.append(field(label, value))
    evidence_note = "" if evidence else "No linkable evidence was attached to this gate."
    notes = []
    instruction = str(_first(details.get("operator_instruction"), gate.get("operator_instruction"), "") or "")
    if instruction:
        notes.append(f"Your instruction: {instruction}")
    if card_class == "owner" and last_update:
        update_text = _last_update_text(last_update)
        if update_text and update_text != "updated":
            notes.append(f"Agent update: {update_text}")
    if reason and not tier3:
        notes.append(f"Agent reason: {reason}")
    if waiting_reason:
        notes.append(f"Waiting: {waiting_reason}")
    if tier_history and not tier3:
        tried = _tier_history_text(tier_history)
        if tried:
            notes.append(f"Tier history: {tried}")

    estimates = _estimates(
        estimate_h=_first(gate.get("estimate_h"), item.get("estimate_h")),
        recorded_h=_first(gate.get("recorded_h"), item.get("recorded_h")),
        recorded_usd=_first(gate.get("recorded_usd"), item.get("recorded_usd")),
        remaining_usd=_first(gate.get("remaining_budget_usd"), item.get("remaining_budget_usd")),
    )
    return _card(
        title=title,
        why=why,
        card_class=card_class,
        status_indicator=status,
        status_class=status_class,
        fields=fields,
        summary=summary,
        evidence=evidence,
        evidence_note=evidence_note,
        estimates=estimates,
        notes=notes,
        raw=gate,
    )


def item_card(
    item: dict[str, Any],
    *,
    receipts: Iterable[dict[str, Any]] = (),
    blockers: Iterable[dict[str, Any]] = (),
    totals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Work-item card for the drawer; totals come from the estimates module."""
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    fit = item.get("fit") if isinstance(item.get("fit"), dict) else {}
    hf = fit.get("hf_checkpoint") if isinstance(fit.get("hf_checkpoint"), dict) else {}
    totals = totals or {}
    title = str(_first(item.get("title"), item.get("id"), "item"))
    stage = str(item.get("stage") or "")
    status = str(item.get("status") or "")
    fields = [
        field("Item", item.get("id") or ""),
        field("Track", item.get("track") or ""),
        field("Stage", stage),
        field("Status", status),
        field("Lane", item.get("target_lane") or "no lane"),
        field("Tier", item.get("priority_tier") if item.get("priority_tier") is not None else ""),
        field("Nodes requested", item.get("node_cost") if item.get("node_cost") is not None else ""),
        field("Source", item.get("source") or ""),
        field("Model repo", item.get("model_repo") or ""),
        field("Revision", item.get("model_revision") or ""),
        field("License", _first(hf.get("license_name"), spec.get("license"), item.get("license_name"), "")),
        field("License status", item.get("license_status") or ""),
        field("Estimate", scalar_value("estimate_h", "estimate_h", item["estimate_h"]) if item.get("estimate_h") is not None else ""),
    ]
    fields = [row for row in fields if row["value"] not in ("", None)]
    summary = []
    if item.get("last_error_sig"):
        summary.append({"label": "Last error", "text": str(item["last_error_sig"])})
    evidence = _model_evidence({"model_repo": item.get("model_repo") or "", "source_urls": spec.get("source_urls")})
    for receipt in receipts:
        if not isinstance(receipt, dict):
            continue
        receipt_id = str(receipt.get("id") or "")
        if not receipt_id:
            continue
        state, _ = receipt_display_state(receipt)
        href = f"/api/receipts/{receipt_id}/files" if receipt.get("receipt_dir") else ""
        evidence.append(field(f"Receipt {receipt_id} · {state}", receipt.get("recipe_path") or "", href=href))
    evidence_note = "" if evidence else "No receipts or links recorded for this item yet."
    notes = []
    blockers = [b for b in blockers if isinstance(b, dict)]
    if blockers:
        names = ", ".join(str(b.get("blocker_id") or b.get("id") or "?") for b in blockers)
        notes.append(f"Blocked by: {names}")
    estimates = _estimates(
        estimate_h=_first(totals.get("estimate_h"), item.get("estimate_h")),
        recorded_h=_first(totals.get("recorded_h"), item.get("recorded_h")),
        recorded_usd=_first(totals.get("recorded_usd"), item.get("recorded_usd")),
        remaining_usd=_first(totals.get("remaining_budget_usd"), item.get("remaining_budget_usd")),
    )
    return _card(
        title=title,
        card_class="item",
        status_indicator=f"{stage} · {status}" if stage or status else "",
        fields=fields,
        summary=summary,
        evidence=evidence,
        evidence_note=evidence_note,
        estimates=estimates,
        notes=notes,
        raw=item,
    )


def receipt_display_state(receipt: dict[str, Any]) -> tuple[str, str]:
    if bool(receipt.get("measured")):
        return "measured", "ok"
    verdicts = f"{receipt.get('boot_verdict', '')} {receipt.get('oom_verdict', '')}".lower()
    if "fail" in verdicts:
        return "failed", "err"
    return "unmeasured", "warn"


def pr_display_state(pr: dict[str, Any]) -> tuple[str, str]:
    if not pr.get("has_pr"):
        return "branch only", "warn"
    state = str(pr.get("pr_state") or "").strip().upper()
    if not state:
        return "state not cached", "warn"
    if state == "MERGED":
        return "merged", "ok"
    if state == "CLOSED":
        return "closed", "err"
    return state.lower(), "warn"


def receipt_card(receipt: dict[str, Any], *, item_title: str = "") -> dict[str, Any]:
    title = str(_first(receipt.get("recipe_path"), receipt.get("id"), "receipt"))
    state, badge = receipt_display_state(receipt)
    fields = human_block(
        {
            "id": receipt.get("id"),
            "item_id": receipt.get("item_id"),
            "stage_run_id": receipt.get("stage_run_id"),
            "recipe_path": receipt.get("recipe_path"),
            "hosts": receipt.get("hosts"),
            "sparkrun_task_id": receipt.get("sparkrun_task_id"),
            "boot_verdict": receipt.get("boot_verdict"),
            "oom_verdict": receipt.get("oom_verdict"),
            "measured": receipt.get("measured"),
            "ttr_s": receipt.get("ttr_s"),
            "created_at": receipt.get("created_at"),
            "throughput": receipt.get("throughput"),
        },
        skip={"recipe_path"},
    )
    summary = [
        {
            "label": "Verdict",
            "text": f"{state}: boot {receipt.get('boot_verdict') or 'unknown'}, OOM {receipt.get('oom_verdict') or 'unknown'}.",
        }
    ]
    evidence = []
    receipt_id = str(receipt.get("id") or "")
    if receipt.get("receipt_dir"):
        evidence.append(
            field(
                "Stored artifacts",
                str(receipt["receipt_dir"]),
                href=f"/api/receipts/{receipt_id}/files",
            )
        )
    evidence_note = "" if evidence else "No artifact directory was recorded for this receipt."
    estimates = _estimates(
        basis="Receipt time-to-readiness; stage-run cost is shown on the item card.",
        fallback="No readiness time recorded",
    )
    if receipt.get("ttr_s") is not None:
        estimates["time"] = f"{scalar_value('ttr_s', 'ttr_s', receipt['ttr_s'])} time to readiness"
    notes = []
    if item_title:
        notes.append(f"Item: {item_title}")
    return _card(
        title=f"Receipt — {title}",
        card_class="receipt",
        status_indicator=state,
        status_class=badge,
        fields=fields,
        summary=summary,
        evidence=evidence,
        evidence_note=evidence_note,
        estimates=estimates,
        notes=notes,
        raw=receipt,
    )


def pr_card(pr: dict[str, Any]) -> dict[str, Any]:
    title = str(_first(pr.get("pr_title"), pr.get("title"), pr.get("item_id"), "pull request"))
    state, badge = pr_display_state(pr)
    fields = human_block(
        {
            "item_id": pr.get("item_id"),
            "stage": pr.get("stage"),
            "status": pr.get("status"),
            "pr_branch": pr.get("pr_branch"),
            "pr_state": pr.get("pr_state"),
            "pr_merged_at": pr.get("merged_at"),
            "pr_closed_at": pr.get("closed_at"),
        }
    )
    evidence = []
    href = link_for(pr.get("pr_url"))
    if href:
        evidence.append(field("Pull request", href, href=href))
    evidence_note = "" if evidence else "Branch pushed without a pull request."
    return _card(
        title=f"PR — {title}",
        card_class="pr",
        status_indicator=state,
        status_class=badge,
        fields=fields,
        summary=[{"label": "", "text": f"Pull request state: {state}."}],
        evidence=evidence,
        evidence_note=evidence_note,
        estimates=_estimates(basis="PR rows carry no plan or cost; the item card does."),
        raw=pr,
    )


def shipped_card(item: dict[str, Any], *, totals: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    totals = totals or {}
    merged = str(spec.get("pr_merged_at") or "")
    shipped_at = str(item.get("shipped_at") or "")
    effective = merged or shipped_at
    source = "PR merge" if merged else "inclusion"
    title = str(_first(item.get("title"), item.get("id"), "shipped item"))
    fields = [
        field("Shipped", human_time(effective)),
        field("Basis", source),
        field("Track", item.get("track") or ""),
        field("Lane", item.get("target_lane") or "no lane"),
        field("Source", item.get("source") or ""),
        field("Model repo", item.get("model_repo") or ""),
    ]
    fields = [row for row in fields if row["value"] not in ("", None)]
    evidence = _model_evidence({"model_repo": item.get("model_repo") or "", "source_urls": spec.get("source_urls")})
    href = link_for(item.get("pr_url"))
    if href:
        evidence.append(field("Pull request", href, href=href))
    evidence_note = "" if evidence else "No pull request or model card recorded."
    return _card(
        title=title,
        card_class="shipped",
        status_indicator=f"shipped {human_time(effective)} ({source})",
        status_class="ok",
        fields=fields,
        evidence=evidence,
        evidence_note=evidence_note,
        estimates=_estimates(
            estimate_h=_first(totals.get("estimate_h"), item.get("estimate_h")),
            recorded_h=_first(totals.get("recorded_h"), item.get("recorded_h")),
            recorded_usd=_first(totals.get("recorded_usd"), item.get("recorded_usd")),
            remaining_usd=_first(totals.get("remaining_budget_usd"), item.get("remaining_budget_usd")),
        ),
        raw=item,
    )


def graph_node_card(node: dict[str, Any]) -> dict[str, Any]:
    critical = node.get("critical_path") if isinstance(node.get("critical_path"), dict) else {}
    critical_ids = critical.get("ids") if isinstance(critical.get("ids"), list) else []
    fields = [
        field("Track", node.get("track") or ""),
        field("Lane", node.get("target_lane") or "no lane"),
        field("Tier", node.get("priority_tier") if node.get("priority_tier") is not None else ""),
        field("Weight", node.get("weight") if node.get("weight") is not None else ""),
        field(
            "Nodes requested",
            f"{node.get('node_cost')} {'node' if node.get('node_cost') == 1 else 'nodes'}"
            if node.get("node_cost") is not None
            else "",
        ),
        field("Critical path", " → ".join(str(i) for i in critical_ids) or "clear"),
        field(
            "Estimate",
            scalar_value("estimate_h", "estimate_h", node["estimate_h"]) if node.get("estimate_h") is not None else "",
        ),
    ]
    if critical.get("hours") is not None:
        fields.append(field("Critical hours", scalar_value("hours", "hours", critical["hours"])))
    fields = [row for row in fields if row["value"] not in ("", None)]
    notes = []
    lease = node.get("active_lease") if isinstance(node.get("active_lease"), dict) else {}
    if lease:
        hosts = lease.get("node_ids") if isinstance(lease.get("node_ids"), list) else []
        notes.append(f"Active lease · {lease.get('holder') or 'unknown holder'} · {', '.join(hosts) or 'unknown nodes'}")
    gates = node.get("pending_gates") if isinstance(node.get("pending_gates"), list) else []
    if gates:
        kinds = ", ".join(str(gate.get("gate_type") or "gate") for gate in gates if isinstance(gate, dict))
        notes.append(f"Pending gates: {kinds}")
    if node.get("status") == "troubleshooting":
        notes.append(
            f"Troubleshooting: attempt {node.get('troubleshooting_attempts') or 1}/3 · "
            f"{node.get('last_error_sig') or 'no signature'}"
        )
    estimates = _estimates(
        estimate_h=node.get("estimate_h"),
        recorded_h=node.get("recorded_h"),
        recorded_usd=node.get("recorded_usd"),
        remaining_usd=node.get("remaining_budget_usd"),
    )
    return _card(
        title=str(_first(node.get("title"), node.get("id"), "item")),
        card_class="graph",
        status_indicator=(
            f"{node.get('readiness')} · {node.get('stage')} · {node.get('status')}"
            if node.get("readiness")
            else f"{node.get('stage')} · {node.get('status')}"
        ),
        status_class={"blocked": "warn", "shippable": "ok"}.get(str(node.get("readiness") or ""), ""),
        fields=fields,
        evidence_note="Open the item for logs and receipts.",
        estimates=estimates,
        notes=notes,
        raw={key: value for key, value in node.items() if key != "card"},
    )


def source_card(node: dict[str, Any]) -> dict[str, Any]:
    count = node.get("count") or 0
    fields = [
        field("Items", count),
        field(
            "Planned hours",
            scalar_value("estimate_h", "estimate_h", node["estimate_h"]) if node.get("estimate_h") is not None else "",
        ),
        field(
            "Recorded hours",
            scalar_value("recorded_h", "recorded_h", node["recorded_h"]) if node.get("recorded_h") is not None else "",
        ),
        field(
            "Recorded cost",
            scalar_value("recorded_usd", "recorded_usd", node["recorded_usd"])
            if node.get("recorded_usd") is not None
            else "",
        ),
    ]
    fields = [row for row in fields if row["value"] not in ("", None)]
    return _card(
        title=f"{node.get('label') or 'Source'} · {count}",
        card_class="source",
        status_indicator="source",
        fields=fields,
        evidence_note="Open an item for logs and receipts.",
        estimates=_estimates(
            estimate_h=node.get("estimate_h"),
            recorded_h=node.get("recorded_h"),
            recorded_usd=node.get("recorded_usd"),
            basis="Active items in this source.",
        ),
        raw={key: value for key, value in node.items() if key != "card"},
    )


def drain_card(node: dict[str, Any]) -> dict[str, Any]:
    window_days = node.get("window_days") or 7
    count = node.get("count")
    fields = [
        field("Shipped items", count if count is not None else ""),
        field("Window", f"last {window_days} days"),
        field(
            "Planned hours",
            scalar_value("estimate_h", "estimate_h", node["estimate_h"]) if node.get("estimate_h") is not None else "",
        ),
        field(
            "Recorded hours",
            scalar_value("recorded_h", "recorded_h", node["recorded_h"]) if node.get("recorded_h") is not None else "",
        ),
        field(
            "Recorded cost",
            scalar_value("recorded_usd", "recorded_usd", node["recorded_usd"])
            if node.get("recorded_usd") is not None
            else "",
        ),
    ]
    fields = [row for row in fields if row["value"] not in ("", None)]
    return _card(
        title=str(node.get("label") or "Shipped"),
        card_class="drain",
        status_indicator=f"shipped in the last {window_days} days",
        fields=fields,
        evidence_note="Open an item for logs and receipts.",
        estimates=_estimates(
            estimate_h=node.get("estimate_h"),
            recorded_h=node.get("recorded_h"),
            recorded_usd=node.get("recorded_usd"),
            basis=f"Items shipped in the last {window_days} days.",
        ),
        raw={key: value for key, value in node.items() if key != "card"},
    )
