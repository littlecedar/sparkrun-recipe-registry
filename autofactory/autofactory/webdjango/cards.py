"""Pure card model: short titles, human blocks, evidence, estimates, raw json.

Cards are plain dicts so templates and the JSON drawer share one contract:
``{title, why, class, status_indicator, fields, summary, evidence, evidence_note,
estimates, notes, raw, raw_json}``. Titles derive from gate type and item; a
gate's own summary prose never becomes its title.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any, Iterable

from autofactory.models import display_support_title, model_card_url
from autofactory.webdjango.labels import (
    field,
    human_block,
    human_gate_type,
    human_kind,
    human_stage,
    human_status,
    human_time,
    human_track,
    link_for,
    scalar_value,
)

OWNER_GATE_TYPES = {"ship_or_retire", "license_unlock"}

OWNER_WHY = "The factory needs your decision; no agent has the authority to take this step."
INCONSISTENT_WAIT = (
    "System alert: this task is marked “waiting for approval”, but no owner decision is "
    "pending on it."
)
INCONSISTENT_SENTENCE = (
    INCONSISTENT_WAIT + " The factory must repair the item state before it can run."
)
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
# Short plain-English nouns for the card's kicker line.
GATE_KICKERS = {
    "ship_or_retire": "ship or retire",
    "license_unlock": "license approval",
    "post_fit": "fit check",
    "asset_acquisition": "build or download",
    "failure_triage": "recovery",
    "unknown_exception": "unexpected failure",
}

STATE_WORDS = {
    "active": "handling",
    "waiting": "waiting",
    "escalated": "escalated",
    "resolved": "resolved",
}

# The decision stages of each track, in order. ``done``/``retired`` are the
# terminal states, not stages, so they are handled separately.
PIPELINE_STAGES = {
    "production": (
        "fit_assessment",
        "pre_production",
        "performance_assessment",
        "inclusion_assessment",
        "asset_acquisition",
    ),
    "support": ("backlog", "researching", "authoring", "verifying"),
}
STATUS_TONES = {
    "running": "running",
    "queued": "queued",
    "awaiting_approval": "awaiting",
    "blocked": "blocked",
    "parked": "blocked",
    "troubleshooting": "troubleshooting",
    "done": "done",
    "retired": "done",
}
ORIGIN_WORDS = {
    "support_agent": "a factory support agent",
    "discovery": "the discovery sweep",
    "operator": "you",
    "maintenance": "scheduled maintenance",
}


def status_tone(status: Any) -> str:
    """Semantic colour key for a status; the word always renders beside it."""
    return STATUS_TONES.get(str(status or ""), "")


def stage_progress(stage: Any, status: Any, track: Any = "production") -> dict[str, Any] | None:
    """Honest stage bar: stages completed over the track's stage list.

    A discovery holding stage has nothing started, so it reports 0 of N.
    An unknown stage returns None and the card simply omits the bar.
    """
    key = str(track or "production")
    ladder = PIPELINE_STAGES.get(key, PIPELINE_STAGES["production"])
    unit = "stage" if key != "support" else "step"
    total = len(ladder)
    current = str(stage or "")
    if current in {"done", "retired"} or str(status or "") in {"done", "retired"}:
        retired = "retired" in {current, str(status or "")}
        return {
            "done": total,
            "total": total,
            "percent": 100,
            "label": "Closed · retired" if retired else f"All {total} {unit}s done",
            "tone": "done",
        }
    if current in ladder:
        done = ladder.index(current)
        return {
            "done": done,
            "total": total,
            "percent": round(100 * done / total),
            "label": f"{done} of {total} {unit}s done · now at {human_stage(current)}",
            "tone": status_tone(status) or "queued",
        }
    if current in {"intake_new", "intake_repin", "discovery"}:
        return {
            "done": 0,
            "total": total,
            "percent": 0,
            "label": "Waiting in the discovery hold · no stage started",
            "tone": "queued",
        }
    return None


def effort_progress(estimate_h: Any, recorded_h: Any) -> dict[str, Any] | None:
    """Second bar: work hours used against the plan; only when both exist."""
    try:
        planned = float(estimate_h)
        used = float(recorded_h)
    except (TypeError, ValueError):
        return None
    if planned <= 0 or used <= 0:
        return None
    percent = min(100, round(100 * used / planned))
    return {
        "percent": percent,
        "label": (
            f"Work used: {scalar_value('recorded_h', 'recorded_h', used)} "
            f"of {scalar_value('estimate_h', 'estimate_h', planned)} planned"
        ),
        "tone": "done" if percent >= 100 else "running",
    }


def money_progress(budget_usd: Any, recorded_usd: Any) -> dict[str, Any] | None:
    """Money used against the item's envelope; nothing when there is no envelope.

    Same shape as the stage and effort bars: a percent, a label that always
    carries the numbers next to the colour, and a semantic tone. The envelope is
    the card's own item budget, so an overspend is named rather than clamped.
    """
    try:
        allowed = float(budget_usd)
        spent = float(recorded_usd)
    except (TypeError, ValueError):
        return None
    if not allowed or allowed <= 0:
        return None
    spent = max(0.0, spent)
    remaining = max(0.0, allowed - spent)
    over = max(0.0, spent - allowed)
    percent = min(100, round(100 * spent / allowed))
    if over > 0:
        tone, status = "blocked", "Over budget"
    elif spent >= allowed:
        tone, status = "done", "At the limit"
    else:
        tone, status = "running", "Within budget"
    label = (
        f"Money used: ${spent:.2f} of ${allowed:.2f} · "
        f"${remaining:.2f} left · {status}"
    )
    if over > 0:
        label += f" · over by ${over:.2f}"
    return {
        "percent": percent,
        "label": label,
        "tone": tone,
        "spent": round(spent, 2),
        "allowed": round(allowed, 2),
        "remaining": round(remaining, 2),
        "over": round(over, 2),
        "status": status,
    }


TERMINAL_BUDGET_STATES = frozenset({"done", "retired"})


def _budget_input(value: float, places: int) -> str:
    """The figure as a form value: no trailing zeros, never an exponent for cents."""
    text = f"{value:.{places}f}".rstrip("0").rstrip(".")
    return text or "0"


def budget_editor(
    item_id: Any,
    allowed_h: Any,
    allowed_usd: Any,
    *,
    stage: Any = "",
    status: Any = "",
) -> dict[str, Any] | None:
    """The per-card budget handle: current figures plus the edit form target.

    Terminal work gets no handle: a done or retired item cannot spend again.
    """
    ident = str(item_id or "")
    if not ident or str(status or "") in TERMINAL_BUDGET_STATES:
        return None
    if str(stage or "") in TERMINAL_BUDGET_STATES:
        return None
    try:
        hours = float(allowed_h)
        dollars = float(allowed_usd)
    except (TypeError, ValueError):
        return None
    return {
        "item_id": ident,
        "allowed_h": _budget_input(hours, 3),
        "allowed_usd": _budget_input(dollars, 6),
        "label": f"Budget: {_budget_input(hours, 3)} h · ${dollars:.2f}",
        "href": f"/board/items/{ident}/detail/#budget-{ident}",
        "action": f"/board/items/{ident}/budget/",
    }


def _human_title(value: Any, fallback: str = "this item") -> str:
    """Visible title: a slug or hash is replaced by the caller's fallback."""
    text = display_support_title(str(value or "")).strip()
    core = text.replace("—", " ").replace("-", " ").strip().lower()
    if not text or re.fullmatch(r"(item |gate |run )?[0-9a-f]{6,}", core):
        return fallback
    return text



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
    purpose: str = "",
    state_sentence: str = "",
    alert: str = "",
    last_attempt: str = "",
    actions: Iterable[dict[str, str]] = (),
    kicker: str = "",
    ask: str = "",
    decision: Iterable[dict[str, str]] = (),
    resolver: Iterable[dict[str, str]] = (),
    retest: bool = False,
    tone: str = "",
    progress: dict[str, Any] | None = None,
    effort: dict[str, Any] | None = None,
    budget: dict[str, Any] | None = None,
    budget_editor_data: dict[str, Any] | None = None,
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
        "purpose": purpose,
        "state_sentence": state_sentence,
        "alert": alert,
        "last_attempt": last_attempt,
        "actions": list(actions),
        "kicker": kicker,
        "ask": ask,
        # The operator's first screen: what, why now, approve effect, risk,
        # decline, expiry, link. Everything else stays in the collapsed body.
        "decision": list(decision),
        # The resolver's own argument: subject, cause, reviewer verdict,
        # recent iterations, changed files, full dialogue.
        "resolver": list(resolver),
        "retest": bool(retest),
        "tone": tone,
        "progress": progress,
        "effort": effort,
        "budget": budget,
        "budget_editor": budget_editor_data,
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
    explicit = gate_class or gate.get("class")
    if explicit in {"owner", "technical"}:
        return str(explicit)
    try:  # one classification helper, owned by the factory
        from autofactory.gates import classify_gate

        return str(classify_gate(gate))
    except ImportError:
        details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
        gate_type = str(gate.get("gate_type") or details.get("gate_type") or "")
        return "owner" if gate_type in OWNER_GATE_TYPES else "technical"


def _handling(gate: dict[str, Any]) -> dict[str, Any]:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling")
    return handling if isinstance(handling, dict) else {}


def _gate_delegated(gate: dict[str, Any]) -> bool:
    """A pending/deferred gate an agent is carrying out on the owner's behalf."""
    handling = _handling(gate)
    state = str(_first(gate.get("state"), handling.get("state"), ""))
    status = str(gate.get("status") or "")
    delegated_to = str(_first(handling.get("support_item_id"), gate.get("support_item_id"), ""))
    return bool(delegated_to) and state in {"active", "waiting"} and status in {
        "pending",
        "deferred",
    }


def _support_retired(gate: dict[str, Any]) -> bool:
    support = gate.get("support_item") if isinstance(gate.get("support_item"), dict) else {}
    if not support:
        return False
    return str(support.get("status") or "") == "retired"


def actionable_owner_gate(gate: dict[str, Any]) -> bool:
    """Whether this gate is an owner decision the cards may ask for right now.

    Only an unresolved gate the owner can answer counts: a pending owner gate
    that is not delegated, or a tier-3 escalation carrying the agent's question.
    """
    if not gate or str(gate.get("status") or "") != "pending":
        return False
    state = str(_first(gate.get("state"), _handling(gate).get("state"), ""))
    if state == "escalated":
        # A tier-3 card whose delegated support task was retired has no agent
        # left to carry it; it is technical work, never an owner decision.
        return not _support_retired(gate)
    if _classification(gate, None) == "owner":
        return not _gate_delegated(gate)
    return False


def _gate_question(gate: dict[str, Any]) -> str:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    return str(_first(gate.get("question"), details.get("question"), "") or "")


def _gate_wait_reason(gate: dict[str, Any]) -> str:
    return str(
        _first(gate.get("waiting_reason"), _handling(gate).get("waiting_reason"), "")
        or ""
    )


def _tier(gate: dict[str, Any], handling: dict[str, Any]) -> int:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    raw = _first(gate.get("tier"), handling.get("tier"), details.get("tier"))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


PLAIN_GATE_STATUS = {
    "deferred": "handed to technical support",
    "pending": "needs your decision",
    "approved": "approved",
    "rejected": "closed without a decision",
}


def _plain_gate_status(status: Any, card_class: str) -> str:
    text = str(status or "")
    if card_class == "owner":
        return {
            "deferred": "delegated to an agent",
            "pending": "needs your decision",
            "approved": "approved",
            "rejected": "closed without a decision",
        }.get(text, human_status(text))
    if text == "pending":
        return "needs your decision"
    return PLAIN_GATE_STATUS.get(text, human_status(text))


def _support_state_sentence(
    card_class: str,
    tier3: bool,
    state: str,
    waiting_reason: str,
    support: dict[str, Any],
    gate: dict[str, Any],
) -> str:
    """One plain sentence saying what, if anything, this card is waiting on."""
    status = str(gate.get("status") or "")
    if card_class == "owner":
        if state == "active" or status == "deferred":
            return "The factory's agent is handling this; it will report back here."
        if tier3:
            return "Blocked: needs your decision."
        return "Waiting for your decision." if status == "pending" else ""
    if tier3:
        return "Blocked: needs your decision."
    if state == "blocked":
        # A blocked handling state means no agent turn is running or claimed;
        # saying it waits for the agent's next turn would be a lie.
        reason = _short(waiting_reason)
        return (
            f"Blocked: {reason}."
            if reason
            else "Blocked: no agent is handling this; the factory has to clear the block first."
        )
    item_status = str(support.get("status") or "")
    item_stage = human_stage(support.get("stage"))
    if item_status == "running" and support.get("active_run"):
        where = f" on the {item_stage} step" if item_stage else ""
        return f"The agent is working{where} now."
    if item_status == "running" or state == "active":
        where = f" on the {item_stage} step" if item_stage else ""
        return f"The factory is handling this{where}; no run is active yet."
    if item_status in {"blocked", "parked"}:
        detail = waiting_reason or str(support.get("last_error_sig") or "")
        return f"Blocked: {detail}." if detail else "Blocked: the support task needs attention."
    if item_status == "troubleshooting":
        return "The factory is diagnosing a failed attempt."
    if item_status == "awaiting_approval":
        return "The factory is waiting on its own approval step before the next turn."
    if item_status == "queued":
        if item_stage:
            return f"Waiting for the agent's next turn ({item_stage})."
        return "Waiting for the agent's next turn."
    if waiting_reason:
        return f"Waiting: {waiting_reason}."
    return "Waiting for the agent's next turn."


def _last_attempt_text(gate: dict[str, Any], support: dict[str, Any]) -> str:
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    updates = details.get("agent_updates") if isinstance(details.get("agent_updates"), list) else []
    last = updates[-1] if updates else gate.get("last_agent_update")
    piece = ""
    if isinstance(last, dict):
        when = human_time(last.get("at") or last.get("ts"))
        text = str(
            last.get("text")
            or last.get("message")
            or last.get("outcome")
            or last.get("stage")
            or ""
        )
        piece = " · ".join(part for part in (when, text) if part)
    elif last:
        piece = human_time(last)
    if not piece:
        signature = str(support.get("last_error_sig") or "")
        piece = f"the last run failed ({signature})" if signature else ""
    try:
        attempts = int(support.get("retry_count") or 0)
    except (TypeError, ValueError):
        attempts = 0
    if not piece:
        return f"The agent tried {attempts} time(s) so far." if attempts else "No agent attempt recorded yet."
    if attempts:
        return f"Agent tried {attempts} time(s): {piece}."
    return f"Last attempt: {piece}."


def _support_actions(card_class: str, gate: dict[str, Any], state: str, tier3: bool) -> list[dict[str, str]]:
    """Action handles that apply right now; the rest are hidden, never failed."""
    if card_class != "technical":
        return []
    status = str(gate.get("status") or "")
    gate_id = str(gate.get("id") or "")
    cancel = {
        "id": "cancel",
        "label": "Cancel support",
        "hint": "Stops the support task and marks the source item needs-attention.",
        "endpoint": f"/board/support/{gate_id}/cancel/",
    }
    if status not in {"pending", "deferred"}:
        return []
    if tier3 or state not in {"waiting", "active"}:
        return [cancel]
    return [
        {
            "id": "retry",
            "label": "Retry now",
            "hint": "Ask the support agent to take another turn.",
            "endpoint": f"/board/support/{gate_id}/retry/",
        },
        {
            "id": "clarify",
            "label": "Add clarification",
            "hint": "Free text the agent reads on its next turn.",
            "endpoint": f"/board/support/{gate_id}/clarify/",
        },
        cancel,
        {
            "id": "escalate",
            "label": "Escalate to owner",
            "hint": "Put a plain-language decision card in the owner inbox.",
            "endpoint": f"/board/support/{gate_id}/escalate/",
        },
    ]


def _short(text: Any, limit: int = 220) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _reason_phrase(text: Any, limit: int = 180) -> str:
    """One clean reason: the first sentence, word-truncated at the limit."""
    flat = " ".join(str(text or "").split())
    if not flat:
        return ""
    for index, char in enumerate(flat):
        if char in ".!?" and (index + 1 == len(flat) or flat[index + 1] == " "):
            flat = flat[: index + 1]
            break
    else:
        flat = flat.rstrip(".") + "."
    if len(flat) > limit:
        flat = flat[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return flat


def _needs_text(
    card_class: str,
    state: str,
    tier3: bool,
    status: str,
    support: dict[str, Any],
    question: str,
    waiting_reason: str,
    delegated: bool,
) -> str:
    """The concrete next action or decision, in plain words."""
    if tier3 or state == "escalated":
        detail = _short(question) or "the agent needs a boundary only you can cross"
        return f"your decision — {detail}."
    if card_class == "owner":
        if delegated:
            return "nothing; a factory agent is handling it."
        return "your decision." if status == "pending" else "nothing; an agent is handling it."
    item_status = str(support.get("status") or "")
    if item_status == "running" and support.get("active_run"):
        return "nothing; the agent is working now."
    if item_status in {"blocked", "parked"}:
        detail = _short(waiting_reason or support.get("last_error_sig"))
        if detail:
            return f"{detail}."
        if support.get("pending_gates"):
            return "its own technical escalation to clear."
        return "the support task needs attention."
    if item_status == "queued":
        return "a free slot for the agent's next turn."
    if item_status == "running":
        return "an active run (the item is marked running, but none is active)."
    if item_status == "troubleshooting":
        return "the diagnosis to finish."
    if item_status == "awaiting_approval":
        return "the factory's own approval step before the next turn."
    if item_status in {"done", "retired"}:
        return "nothing; this task is finished."
    return "the agent's next turn."


def _asset_words(details: dict[str, Any]) -> list[str]:
    """What the gate would actually acquire, from its structured items."""
    words: list[str] = []
    rows = details.get("items") if isinstance(details.get("items"), list) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "").lower()
        word = {"build": "build", "download": "download", "upload": "upload"}.get(
            kind, human_kind(kind) or kind
        )
        if word and word not in words:
            words.append(word)
    return words


DECISION_ASKS = {
    "spend": "Approve the spending this task needs before it can continue.",
    "external_access": "Approve the outside access this task needs.",
    "license": "Approve the model license this task needs.",
}


def _ask_steps(details: dict[str, Any], limit: int = 2) -> list[str]:
    """The gate's own concrete steps, short enough for the ask sentence."""
    return [_short(step.rstrip("."), 120) for step in _decision_commands(details)[:limit]]


def _gate_ask(
    gate_type: str, details: dict[str, Any], *, card_class: str, delegated: bool
) -> str:
    """One plain sentence: what this card is asking a human to do."""
    if card_class == "technical":
        return "The factory is handling this failure itself; you are asked only if it escalates."
    if delegated:
        return "Nothing right now — a factory agent is carrying this out for you."
    decision_kind = str(details.get("decision_kind") or "").lower()
    if gate_type == "asset_acquisition":
        words = _asset_words(details)
        steps = _ask_steps(details)
        if steps:
            noun = f"the {' and '.join(words)}" if words else "the asset steps"
            return f"Approve {noun}: {'; '.join(steps)}?"
        if words:
            return f"Approve the {' and '.join(words)} this task needs before it can continue."
        return "Approve the build or download this task needs before it can continue."
    if gate_type == "license_unlock":
        return "Approve using this model's weights; its license needs your authority."
    if gate_type == "ship_or_retire":
        return "Decide whether this work should ship to the registry or be retired."
    if gate_type == "post_fit":
        return "Confirm the fit check so the factory can start the build work."
    if decision_kind in DECISION_ASKS:
        steps = _ask_steps(details)
        if steps:
            return f"Approve {'; '.join(steps)}?"
        return DECISION_ASKS[decision_kind]
    if gate_type == "failure_triage":
        return "Decide how the factory should recover from a failed step."
    if gate_type == "unknown_exception":
        return "Decide whether the factory should retry after an unexpected failure."
    return "Decide whether the factory should take the next step."


def _action_text(details: dict[str, Any]) -> str:
    """The concrete action the gate covers, deduplicated across its item rows."""
    rows = details.get("items") if isinstance(details.get("items"), list) else []
    seen: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        text = " ".join(str(row.get("summary") or "").split())
        if text and all(text[:60] != other[:60] for other in seen):
            seen.append(text)
    return " · ".join(seen)


def _repeats(text: str, *others: str) -> bool:
    """True when text only restates one of the others (same 40-character head)."""
    flat = " ".join(str(text or "").split())
    if not flat:
        return True
    for other in others:
        other_flat = " ".join(str(other or "").split())
        if len(other_flat) >= 40 and other_flat[:40] in flat:
            return True
    return False


def _origin_words(value: Any) -> str:
    text = str(value or "").strip()
    return ORIGIN_WORDS.get(text, text.replace("_", " "))


def _cost_text(cost_usd: Any, duration_h: Any) -> str:
    """What approving it would spend; "no new spending" is said, not implied."""
    try:
        cost = float(cost_usd) if cost_usd is not None else 0.0
    except (TypeError, ValueError):
        cost = 0.0
    try:
        hours = float(duration_h) if duration_h is not None else 0.0
    except (TypeError, ValueError):
        hours = 0.0
    if cost <= 0 and hours <= 0:
        return "No new spending" if cost_usd is not None or duration_h is not None else ""
    parts = [f"${cost:.2f}" if cost > 0 else "no new spending"]
    if hours > 0:
        parts.append(f"{hours:g} h of fleet time")
    return " · ".join(parts)


# The support pipeline stores these two fallbacks; they name no concrete
# effect, so the decision card states the effect itself.
DEFAULT_ON_APPROVAL = "The item resumes at its current stage with the decision recorded."
DEFAULT_ON_DECLINE = "Declining leaves the work unstarted."

DECISION_LABELS = (
    ("what", "What this decides"),
    ("why", "Why it needs you"),
    ("approve", "If you approve"),
    ("risk", "Risk of approving"),
    ("decline", "If you decline"),
    ("expiry", "Expiry"),
    ("link", "Item"),
)


def _decision_boundary(details: dict[str, Any]) -> str:
    return str(details.get("boundary") or details.get("decision_kind") or "").strip().lower()


def _decision_items(details: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key in ("items", "requirements"):
        raw = details.get(key)
        if isinstance(raw, list):
            rows.extend(row for row in raw if isinstance(row, dict))
    return rows


def _carries_build(details: dict[str, Any]) -> bool:
    if details.get("needs_container_build"):
        return True
    return any(
        str(row.get("kind") or "").strip().lower() == "build"
        for row in _decision_items(details)
    )


def _decision_command(details: dict[str, Any]) -> str:
    commands = _decision_commands(details)
    return commands[0] if commands else ""


def _decision_commands(details: dict[str, Any]) -> list[str]:
    """Every distinct step the approval releases, in the gate's own order."""
    seen: list[str] = []
    for row in _decision_items(details):
        text = " ".join(str(row.get("summary") or "").split())
        if text and all(text[:80] != other[:80] for other in seen):
            seen.append(text)
    return seen


def _recommendation(details: dict[str, Any]) -> str:
    value = str(details.get("recommendation") or "").strip().lower()
    return value if value in {"ship", "retire", "retest"} else ""


def _repin_evidence_sentence(details: dict[str, Any]) -> str:
    """What a re-pin's trigger and outcome measured, in one plain sentence."""
    block = details.get("repin") if isinstance(details.get("repin"), dict) else {}
    trigger = block.get("trigger") if isinstance(block.get("trigger"), dict) else {}
    outcome = block.get("outcome") if isinstance(block.get("outcome"), dict) else {}
    if not trigger:
        return ""
    kind = str(trigger.get("kind") or "").strip().lower()
    cell = outcome.get("cell")
    delta = outcome.get("delta_pct")
    if kind == "security":
        cves = ", ".join(str(ref) for ref in trigger.get("ref") or []) or "a verified CVE"
        measured = (
            f" and the boot measured {float(delta):+.2f}% at c{cell}"
            if isinstance(delta, (int, float)) else ""
        )
        return f"a security trigger patches {cves}{measured}."
    if kind in {"improvement", "operator"}:
        metric = str(outcome.get("metric") or "")
        if metric == "quality" and isinstance(delta, (int, float)):
            return (
                f"the {kind} trigger gained {float(delta):+.3f} on quality cell "
                f"`{cell}`, above its stated noise floor."
            )
        if isinstance(delta, (int, float)):
            return (
                f"the {kind} trigger measured {float(delta):+.2f}% at c{cell} "
                "against its paired baseline."
            )
        return f"an {kind} trigger authorizes this measurement."
    if kind == "repair":
        return "a repair trigger restores a pin that no longer resolves, at parity."
    return ""


def _decision_what(gate_type: str, details: dict[str, Any], ask: str) -> str:
    """One line: the exact step this gate releases."""
    command = _decision_command(details)
    if command:
        head = command.split(": ", 1)[0]
        if len(head) >= 40:
            return head.rstrip(".") + "."
        return _reason_phrase(command, 160)
    if gate_type == "ship_or_retire":
        recommendation = _recommendation(details)
        if recommendation:
            return f"{recommendation.capitalize()} this work."
        return "Choose whether this work ships to the registry or is retired."
    boundary = _decision_boundary(details)
    if boundary == "structural_change":
        stored = str(details.get("on_approval") or "").strip()
        return stored or "Apply the reviewed factory code changeset."
    if boundary == "security":
        cves = ", ".join(str(cve) for cve in details.get("cves") or []) or "a security patch"
        score = details.get("max_cvss")
        where = str(details.get("recipe_path") or "the recipe")
        at = f" (CVSS {float(score):g})" if isinstance(score, (int, float)) else ""
        return f"Authorize booting `{where}` to verify {cves}{at}."
    if boundary and gate_type == "failure_triage":
        return {
            "spend": "Commit the spend the failed step needs.",
            "external_access": "Grant the outside access the failed step needs.",
            "credentials": "Use the operator credentials the failed step needs.",
            "licence": "Accept the license the failed step needs.",
            "license": "Accept the license the failed step needs.",
        }.get(boundary, ask)
    return ask


# An exception detail is anything shaped like a stack trace or a bare exception
# repr. The test is on the shape, never one message, so a new failure still
# matches; human-written prose never does.
_TRACEBACK_HEAD = re.compile(r"^\s*Traceback \(most recent call last\):", re.M)
_FRAME_LINE = re.compile(r'^\s*File "[^"]+", line \d+', re.M)
_EXCEPTION_LINE = re.compile(
    r"^\s*(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*"
    r"(?:Error|Exception|Interrupt|Exit|Failure|Warning)\b(?::.*)?\s*$",
    re.M,
)
EXCEPTION_KEYS = (
    "exec_detail",
    "traceback",
    "exception",
    "detail",
    "why",
    "summary",
    "agent_reason",
)


def is_traceback_text(value: Any) -> bool:
    """True for a stack trace or a bare exception repr, whatever the message."""
    text = str(value or "").strip()
    if not text:
        return False
    if _TRACEBACK_HEAD.search(text):
        return True
    if _FRAME_LINE.search(text) and _EXCEPTION_LINE.search(text):
        return True
    return "\n" not in text and bool(_EXCEPTION_LINE.fullmatch(text))


def exception_detail(details: dict[str, Any]) -> str:
    """The first stored detail shaped like an exception, or ""."""
    for key in EXCEPTION_KEYS:
        value = details.get(key)
        if isinstance(value, str) and is_traceback_text(value):
            return value
    return ""


def _failed_step(details: dict[str, Any]) -> str:
    stage = str(details.get("stage") or details.get("exec_stage") or "").strip()
    return f"the {human_stage(stage) or stage} stage" if stage else "the failed step"


def _exception_why(details: dict[str, Any]) -> str:
    """One sentence a human can decide on, naming the step and the retry."""
    extra = {
        "external_access": " It also reaches outside the fleet.",
        "credentials": " It also uses operator credentials.",
        "licence": " It also needs a license accepted.",
    }.get(_decision_boundary(details), "")
    return (
        f"{_failed_step(details).capitalize()} crashed with an exception; "
        f"approving retries it with the same payload.{extra}"
    )


def _decision_why(gate_type: str, details: dict[str, Any], skip: str) -> str:
    """The boundary that makes a human necessary, not the generic card why."""
    if exception_detail(details):
        return _exception_why(details)
    boundary = _decision_boundary(details)
    if boundary == "structural_change":
        return (
            "A factory code change is a structural change no agent applies on its own, "
            "even after an independent review."
        )
    if boundary == "security":
        cves = ", ".join(str(cve) for cve in details.get("cves") or []) or "a security patch"
        score = details.get("max_cvss")
        where = str(details.get("recipe_path") or "the recipe")
        at = f" (CVSS {float(score):g})" if isinstance(score, (int, float)) else ""
        return (
            f"`{where}` carries a security fix for {cves}{at}; booting candidate "
            "code that patches it is your plain-language decision."
        )
    decision_kind = str(details.get("decision_kind") or "").lower()
    if gate_type == "asset_acquisition":
        steps = _ask_steps(details, limit=3)
        tail = "No agent may commit fleet resources on its own."
        if steps:
            return f"Approving runs {'; '.join(steps)}. {tail}"
        if _carries_build(details):
            return f"The acquirer runs the container build. {tail}"
        words = _asset_words(details)
        if words:
            return f"The {' and '.join(words)} spends fleet resources. {tail}"
        return f"Acquiring the asset spends fleet resources. {tail}"
    if gate_type == "license_unlock" or boundary in {"licence", "license"}:
        return "The model's license needs an operator's acceptance before its weights can be used."
    if boundary == "external_access":
        return "The step reaches outside the fleet; granting that access is an operator decision."
    if boundary == "credentials":
        return "The step needs credentials only the operator holds."
    if decision_kind in {"retry", "verify", "rerun", "boot", "probe"}:
        steps = _ask_steps(details)
        if steps:
            return (
                f"Approving retries {'; '.join(steps)}. "
                "A retry spends fleet time; it commits no new money."
            )
        return "The factory retries a failed step on the fleet; the failure-triage switch decides."
    if boundary == "spend":
        steps = _ask_steps(details)
        if steps:
            return f"No agent may commit this fleet spend on its own: {'; '.join(steps)}."
        return "No agent may commit fleet money, so this spend needs your authority."
    if gate_type == "ship_or_retire":
        recommendation = _recommendation(details)
        if recommendation == "retest":
            return (
                "The factory recommends retest — another measurement run on the same "
                "pin — instead of shipping or retiring; only you can approve that."
            )
        if recommendation:
            evidence = _repin_evidence_sentence(details)
            if evidence:
                return (
                    f"The factory recommends “{recommendation}”: {evidence} Publishing "
                    "a registry change still needs your authority."
                )
            return (
                f"The factory recommends “{recommendation}”, but changing what the "
                "registry ships needs your authority."
            )
        return "The factory has no ship-or-retire recommendation, so it cannot decide this alone."
    if gate_type == "post_fit":
        return "The fit check gates the build work and needs an operator's confirmation."
    if skip:
        if is_traceback_text(skip):
            return (
                "The factory hit an exception and needs your decision; "
                "the detail is behind the disclosure."
            )
        return f"The autonomy policy left it for you: {_short(skip, 200).rstrip('.')}."
    return OWNER_WHY


def _decision_approve(gate_type: str, details: dict[str, Any], what: str) -> str:
    """The concrete effect and command, then what it costs."""
    if str(details.get("origin") or "") == "item_budget":
        effect = str(details.get("on_approval") or "").strip() or (
            "Approving extends this item's budget and lets it continue."
        )
        parts = [effect]
        cost = _cost_text(details.get("cost_usd"), details.get("duration_h"))
        if cost:
            if parts[-1][-1] not in ".!?…":
                parts[-1] += "."
            parts.append(f"Cost: {cost[0].lower() + cost[1:]}.")
        return " ".join(parts)
    boundary = _decision_boundary(details)
    recommendation = _recommendation(details)
    if gate_type == "ship_or_retire":
        effect = {
            "ship": "The promotion PR merges and the item is marked done.",
            "retire": "The attic PR merges and the item is retired.",
            "retest": (
                "The item re-runs its performance assessment on the same pin; "
                "nothing ships or retires."
            ),
        }.get(recommendation, "The chosen outcome is published to the registry.")
    elif gate_type == "post_fit":
        effect = "The item moves to pre-production and the build work starts."
    elif gate_type == "asset_acquisition":
        actions = {
            "build": "runs the build on a fleet node",
            "download": "downloads the asset",
            "upload": "uploads the asset",
        }
        steps = [actions[word] for word in _asset_words(details) if word in actions]
        effect = (
            f"The factory {' and '.join(steps)}, then the item resumes."
            if steps
            else "The factory acquires the asset, then the item resumes."
        )
    elif gate_type == "license_unlock" or boundary in {"licence", "license"}:
        effect = "The license is recorded as accepted and the item continues."
    elif boundary == "security":
        effect = "The security authorization is recorded and the boot proceeds."
    elif boundary == "external_access":
        effect = "The factory makes the outside request for this step, then the item resumes."
    elif boundary == "credentials":
        effect = "The factory uses the credentials for this step, then the item resumes."
    elif boundary == "structural_change":
        effect = "The reviewed changeset is applied, pushed and queued through the PR lane."
    elif gate_type == "failure_triage":
        effect = (
            f"The factory retries {_failed_step(details)} with the same payload, "
            "then the item resumes."
        )
    elif exception_detail(details):
        effect = (
            f"The factory retries {_failed_step(details)} with the same payload, "
            "then the item resumes."
        )
    else:
        effect = ""
    stored = str(details.get("on_approval") or "").strip()
    if stored and stored != DEFAULT_ON_APPROVAL and not _repeats(stored, effect):
        effect = f"{effect} {stored}".strip() if effect else stored
    parts = [effect] if effect else []
    commands = _decision_commands(details)
    command = " · ".join(commands[:2])
    if len(commands) > 2:
        command += f" (+{len(commands) - 2} more)"
    command = _short(command, 600)
    if command and (
        _carries_build(details)
        or " ".join(command.split()).rstrip(".") != " ".join(what.split()).rstrip(".")
    ):
        parts.append(f"It runs: {command}")
    cost = _cost_text(details.get("cost_usd"), details.get("duration_h"))
    if cost:
        if parts and parts[-1][-1] not in ".!?…":
            parts[-1] += "."
        parts.append(f"Cost: {cost[0].lower() + cost[1:]}.")
    return " ".join(parts)


def _decision_risk(gate_type: str, details: dict[str, Any]) -> str:
    boundary = _decision_boundary(details)
    recommendation = _recommendation(details)
    if gate_type == "ship_or_retire":
        if recommendation == "retire":
            return "Retiring closes this work for good; nothing from it reaches the registry."
        if recommendation == "retest":
            return "A retest spends fleet time on another measurement; it publishes nothing."
        return "Shipping publishes the change to the registry, for everyone who pulls it."
    if boundary == "security":
        return "Declining leaves the pin unbooted and its security fix unverified."
    if gate_type == "license_unlock" or boundary in {"licence", "license"}:
        return "Accepting the license is recorded against this item; its usage terms then apply to you."
    if _carries_build(details):
        return "A failed build still costs the fleet time above; approving publishes nothing."
    if boundary == "external_access":
        return "The outside system sees a request made by the factory on your behalf."
    if boundary == "credentials":
        return "The credentials are used by this step and appear in its run log."
    if boundary == "spend":
        return "The spend is committed when the step runs, even if it then fails."
    if gate_type == "post_fit":
        return "A wrong fit check wastes the build that follows it."
    if boundary == "structural_change":
        return (
            "The merge lane still runs the repo gate; a wrong diagnosis leaves the "
            "anomaly in place and is recorded."
        )
    if gate_type == "failure_triage":
        return "The retry can fail the same way again."
    return "Approving lets the factory take this step; a failure costs the fleet time recorded above."


def _decision_decline(
    gate_type: str, details: dict[str, Any], reject_retires: Any
) -> str:
    if gate_type == "ship_or_retire":
        recommendation = _recommendation(details)
        if recommendation == "retest":
            text = "Declining skips the retest; nothing ships or retires."
            if reject_retires is True:
                text += " This gate is the item's last blocker, so rejecting retires the item for good."
            elif reject_retires is False:
                text += " Rejecting closes this gate only; another gate or blocker still holds the item."
            return text
        return {
            "ship": "Declining means retiring instead — the work closes for good.",
            "retire": "Declining means shipping instead — the change publishes to the registry.",
        }.get(
            recommendation,
            "Declining leaves the work where it is; nothing ships or retires.",
        )
    if _decision_boundary(details) == "security":
        text = "Declining leaves the pin unbooted; nothing ships or retires."
        if reject_retires is True:
            text += " This gate is the item's last blocker, so rejecting retires the item for good."
        return text
    stored = str(details.get("on_decline") or "").strip()
    text = stored or DEFAULT_ON_DECLINE
    if reject_retires is True:
        text += " This gate is the item's last blocker, so rejecting retires the item for good."
    elif reject_retires is False:
        text += " Rejecting closes this gate only; another gate or blocker still holds the item."
    return text


def decision_rows(gate: dict[str, Any]) -> list[dict[str, str]]:
    """The first-screen rows for a pending owner decision, in fixed order.

    Only a gate the operator can answer right now gets these rows; handled and
    technical gates keep their own cards. Pure data: both the web card and the
    TUI draw the same strings, so they cannot drift apart.
    """
    if not isinstance(gate, dict) or not actionable_owner_gate(gate):
        return []
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    gate_type = str(gate.get("gate_type") or details.get("gate_type") or "")
    item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
    item_id = str(_first(gate.get("item_id"), item.get("id"), ""))
    ask = _gate_ask(
        gate_type,
        details,
        card_class="owner",
        delegated=False,
    )
    skip = str(gate.get("auto_resolve_skipped") or "")
    age = _age_text(gate.get("age_s")) or _age_since(gate.get("requested_at"))
    what = _decision_what(gate_type, details, ask)
    values = {
        "what": what,
        "why": _decision_why(gate_type, details, skip),
        "approve": _decision_approve(gate_type, details, what),
        "risk": _decision_risk(gate_type, details),
        "decline": _decision_decline(
            gate_type, details, gate.get("reject_retires_item")
        ),
        "expiry": (
            f"No deadline — the gate waits until you decide ({age} open)."
            if age
            else "No deadline — the gate waits until you decide."
        ),
        "link": "Open this item",
    }
    rows = []
    for key, label in DECISION_LABELS:
        text = " ".join(str(values.get(key) or "").split())
        if not text:
            continue
        row = {"key": key, "label": label, "text": text}
        if key == "link" and item_id:
            row["href"] = f"/board/items/{item_id}/detail/"
        rows.append(row)
    return rows


SUPPORT_BUCKETS = (
    "running",
    "queued",
    "waiting-on-agent",
    "blocked",
    "technical-escalations",
    "awaiting-owner",
)
SUPPORT_BUCKET_LABELS = {
    "running": "Running now",
    "queued": "Queued for the next turn",
    "waiting-on-agent": "Waiting on the agent",
    "blocked": "Blocked",
    "technical-escalations": "Technical escalations",
    "awaiting-owner": "Waiting on you",
}


def is_tier3_escalation(gate: dict[str, Any] | None) -> bool:
    """A tier-3 technical gate carrying structured escalation evidence.

    Without the evidence payload the card stays an owner ask (an operator
    request escalation asks a question; it has no diagnosis to render).
    """
    if not gate:
        return False
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    if not isinstance(details.get("escalation"), dict):
        return False
    try:
        from autofactory.gates import is_tier3_technical

        return bool(is_tier3_technical(gate))
    except Exception:  # an incomplete payload still renders a fallback card
        return False


def support_bucket(
    item: dict[str, Any],
    gate: dict[str, Any] | None = None,
    gates: Iterable[dict[str, Any]] | None = None,
) -> str:
    status = str(item.get("status") or "")
    stage = str(item.get("stage") or "")
    candidates = list(gates) if gates is not None else ([gate] if gate else [])
    if status in {"done", "retired"} or stage in {"done", "retired"}:
        return "retired"
    if any(is_tier3_escalation(candidate) for candidate in candidates):
        return "technical-escalations"
    if any(actionable_owner_gate(candidate) for candidate in candidates):
        return "awaiting-owner"
    if status == "running":
        # A working claim needs a live run; a stale running row waits like any other.
        return "running" if item.get("active_run") else "waiting-on-agent"
    if status in {"blocked", "parked"}:
        return "blocked"
    gate_state = str(_first((gate or {}).get("state"), _handling(gate or {}).get("state"), ""))
    if gate_state in {"active", "waiting"}:
        return "waiting-on-agent"
    if status == "awaiting_approval":
        # Nothing explains the approval wait: no owner decision, no delegated
        # gate.  The card shows a system alert instead of an owner ask.
        return "blocked"
    return "queued"


def _support_item_purpose(
    item: dict[str, Any], source: dict[str, Any], gate: dict[str, Any], needs: str
) -> str:
    facts: list[str] = []
    origin = str(source.get("title") or "")
    repo = str(source.get("model_repo") or item.get("model_repo") or "")
    recipe = str(item.get("recipe_path") or "")
    if origin:
        facts.append(f"The originating task is “{origin}”" + (f" for {repo}" if repo else "") + ".")
    elif repo or recipe:
        facts.append(f"This task works on {repo or recipe}.")
    why = str(gate.get("summary") or item.get("last_error_sig") or "")
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    escalation = details.get("escalation") if isinstance(details.get("escalation"), dict) else {}
    if escalation.get("not_correctable_because"):
        why = str(escalation["not_correctable_because"])
    if not why:
        delegation = (item.get("spec") or {}).get("delegation") if isinstance(item.get("spec"), dict) else None
        if isinstance(delegation, dict):
            why = str(delegation.get("reason") or "")
    if why:
        facts.append(f"It needs work now because: {_short(str(why).replace('=', ': '))}.")
    if not facts:
        return ""
    facts.append(f"Needs: {needs}")
    return " ".join(facts)


def _support_item_actions(
    item: dict[str, Any], gate: dict[str, Any], escalated: bool
) -> list[dict[str, str]]:
    status = str(item.get("status") or "")
    if status in {"done", "retired"}:
        return []
    item_id = str(item.get("id") or "")
    gate_id = str(gate.get("id") or "")
    gate_status = str(gate.get("status") or "")
    unresolved = gate_status in {"pending", "deferred"}
    if gate_id and str(gate.get("class") or "") == "technical" and unresolved and not escalated:
        return _support_actions("technical", gate, str(gate.get("state") or "waiting"), False)
    actions: list[dict[str, str]] = []
    if status != "running" and not escalated:
        actions.append(
            {
                "id": "retry",
                "label": "Retry now",
                "hint": "Ask the agent to take another turn.",
                "endpoint": f"/board/support/items/{item_id}/retry/",
            }
        )
    if gate_id and unresolved and not escalated:
        actions.append(
            {
                "id": "clarify",
                "label": "Add clarification",
                "hint": "Free text the agent reads on its next turn.",
                "endpoint": f"/board/support/{gate_id}/clarify/",
            }
        )
    cancel = {
        "id": "cancel",
        "label": "Cancel support",
        "hint": "Stops this support task and marks it finished.",
        "endpoint": f"/board/support/items/{item_id}/cancel/",
    }
    actions.append(cancel)
    return actions


def _age_since(value: Any) -> str:
    try:
        started = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    return _age_text((datetime.now(timezone.utc) - started).total_seconds())


def transition_block(
    blocked: dict[str, Any],
    *,
    gate: dict[str, Any] | None = None,
    support: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Plain-language refusal for a transition held by an unresolved gate.

    ``blocked`` is the ``blocked`` payload from ``GateViolationError``; ``gate``
    and ``support`` are the full rows the web layer looks up for names, tier and
    age (the payload alone carries only ids and seconds).
    """
    blocked = blocked if isinstance(blocked, dict) else {}
    gate = gate if isinstance(gate, dict) else {}
    support = support if isinstance(support, dict) else {}
    held = blocked.get("support_item") if isinstance(blocked.get("support_item"), dict) else {}
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    handling = details.get("agent_handling") if isinstance(details.get("agent_handling"), dict) else {}
    gate_id = str(blocked.get("gate_id") or gate.get("id") or "")
    kind = human_gate_type(blocked.get("gate_type") or gate.get("gate_type")) or "failure"
    state = str(handling.get("state") or blocked.get("gate_status") or "").strip()
    tier = handling.get("tier") or support.get("priority_tier") or 1
    support_id = str(held.get("id") or support.get("id") or "")
    delegated = bool(support_id)
    support_title = str(support.get("title") or "")
    age = _age_since(support.get("created_at")) or _age_text(held.get("waiting_s"))
    holder = None
    if delegated:
        stage = human_stage(held.get("stage") or support.get("stage"))
        status = human_status(held.get("status") or support.get("status"))
        holder = {
            "support_item_id": support_id,
            "title": support_title,
            "tier": f"tier {tier}",
            "age": age or "just now",
            "state": " · ".join(
                part for part in (STATE_WORDS.get(state, state), stage, status) if part
            ),
            "retry_count": held.get("retry_count"),
        }
    if delegated:
        message = (
            "This item can't move yet. A delegated support task is handling "
            f"the {kind} that blocks it."
        )
    else:
        message = f"This item can't move yet. An unresolved {kind} is blocking it."
    href = (
        f"/board/support/#gate-{gate_id}"
        if delegated
        else f"/board/gates/#gate-{gate_id}"
    )
    handles = [
        {
            "id": "wait",
            "label": "Keep waiting",
            "hint": "Nothing changes; the task keeps working." if delegated else "Nothing changes; the gate stays open.",
        },
        {"id": "open", "label": "Open the card", "href": href},
    ]
    cancel = None
    if delegated:
        cancel = {
            "endpoint": f"/board/support/{gate_id}/cancel/",
            "label": "Cancel the gate",
            "requires_reason": True,
            "reason_label": "Why cancel this gate?",
            "effect": (
                "Cancelling rejects the gate and retires the delegated support task. "
                "The item can move again, but nothing the gate recorded gets fixed."
            ),
        }
    return {
        "heading": "Can't move this item yet",
        "message": message,
        "gate_id": gate_id,
        "kind": kind,
        "state": STATE_WORDS.get(state, state) or "deferred",
        "age": _age_text(blocked.get("gate_age_s")) or "just now",
        "holder": holder,
        "href": href,
        "handles": handles,
        "cancel": cancel,
        "raw": blocked,
        "raw_json": _json_text(blocked),
    }


def support_item_card(
    item: dict[str, Any],
    *,
    gate: dict[str, Any] | None = None,
    gates: Iterable[dict[str, Any]] | None = None,
    resolver: Iterable[dict[str, str]] = (),
) -> dict[str, Any]:
    """One support-track item, whether or not a gate is attached.

    ``gates`` is every gate on the item; the sentence comes from them, never
    from the raw status alone (a stale awaiting-approval row with only resolved
    gates is a repair alert, not an owner decision).
    """
    gate = gate or {}
    item_gates = list(gates) if gates is not None else ([gate] if gate else [])
    item_spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    source = gate.get("item") if isinstance(gate.get("item"), dict) else {}
    stage_word = human_stage(item.get("stage"))
    status_word = human_status(item.get("status"))
    bucket = support_bucket(item, gate, item_gates)
    gate_state = str(gate.get("state") or "")
    escalated = gate_state == "escalated"
    question = _gate_question(gate)
    wait_reason = _gate_wait_reason(gate)
    # A delegated item's badge follows its execution gate's handling state, not
    # the raw item status (a waiting holder can read "blocked" there).
    execution = next(
        (c for c in item_gates if str(_handling(c).get("state") or "") == "waiting"),
        None,
    )
    if execution is None:
        execution = next((c for c in item_gates if _handling(c)), gate)
    execution_handling = _handling(execution) if execution else {}
    execution_support = (
        execution.get("support_item")
        if execution and isinstance(execution.get("support_item"), dict)
        else {}
    )
    execution_details = (
        execution.get("details")
        if execution and isinstance(execution.get("details"), dict)
        else {}
    )
    execution_update = _first(
        execution.get("last_agent_update") if execution else None,
        execution_details.get("last_agent_update"),
    )
    if (
        not execution_update
        and isinstance(execution_details.get("agent_updates"), list)
        and execution_details["agent_updates"]
    ):
        execution_update = execution_details["agent_updates"][-1]
    execution_wait = str(
        _first(
            execution_handling.get("waiting_reason"),
            execution_details.get("waiting_reason"),
            "",
        )
        or ""
    )
    delegation = (
        item_spec.get("delegation")
        if isinstance(item_spec.get("delegation"), dict)
        else {}
    )
    delegated_item = bool(delegation) and (
        str(delegation.get("gate_type") or "") in OWNER_GATE_TYPES
        or str(delegation.get("origin") or "") == "owner_other"
    )
    if not delegated_item:
        # An owner decision carried out by this support item (not the routine
        # technical gate every support item holds).
        delegated_item = any(
            _classification(candidate, None) == "owner"
            and str(
                _first(
                    _handling(candidate).get("support_item_id"),
                    candidate.get("support_item_id"),
                    "",
                )
            )
            == str(item.get("id") or "")
            for candidate in item_gates
        )
    if is_tier3_escalation(gate):
        details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
        escalation = details.get("escalation")
        if not isinstance(escalation, dict):
            escalation = _fallback_escalation(details, question, wait_reason)
        card = technical_escalation_card(
            gate,
            display_support_title(str(item.get("title") or item.get("id") or "support task")),
            escalation,
            question=question,
            waiting_reason=wait_reason,
            tier_history=_first(gate.get("tier_history"), details.get("tier_history")),
        )
        card["raw"] = {"item": item, "gate": gate}
        return card
    owner_now = any(actionable_owner_gate(candidate) for candidate in item_gates)
    holder_badge = None
    holder_sentence = ""
    if delegated_item and not owner_now and execution is not None:
        holder_badge = delegated_badge(
            execution,
            execution_handling,
            execution_support,
            waiting_reason=execution_wait,
            last_update=execution_update,
            gates=item_gates,
        )
        if holder_badge:
            holder_sentence = delegated_sentence(
                execution,
                execution_handling,
                execution_support,
                waiting_reason=execution_wait,
                last_update=execution_update,
                gates=item_gates,
            )
    pending_gates = [
        candidate
        for candidate in item_gates
        if str(candidate.get("status") or "") in {"pending", "deferred"}
    ]
    support_view = {
        "status": str(item.get("status") or ""),
        "stage": str(item.get("stage") or ""),
        "last_error_sig": str(item.get("last_error_sig") or ""),
        "retry_count": item.get("retry_count"),
        "active_run": bool(item.get("active_run")),
        "pending_gates": bool(pending_gates),
    }
    stalled_wait = (
        str(item.get("status") or "") == "awaiting_approval"
        and not owner_now
        and not pending_gates
    )
    if owner_now:
        needs = f"your decision — {_short(question)}." if question else "your decision."
    elif stalled_wait:
        needs = "nothing; the factory must repair this item before it can run."
    elif str(item.get("status") or "") == "awaiting_approval" and pending_gates:
        # The approval wait belongs to the factory, never the operator.
        needs = "nothing; the factory is handling this."
    else:
        needs = _needs_text(
            "technical",
            gate_state,
            escalated,
            str(gate.get("status") or ""),
            support_view,
            question,
            wait_reason,
            bool(gate.get("support_item_id")) and gate_state in {"active", "waiting"},
        )
    purpose = _support_item_purpose(item, source, gate, needs)
    last_attempt = _last_attempt_text(execution if delegated_item else gate, support_view)

    if bucket == "retired":
        state_sentence = "Finished; nothing is waiting on it."
    elif owner_now:
        state_sentence = (
            f"Needs your decision: “{_short(question)}”."
            if question
            else "Needs your decision; the decision card has no question recorded."
        )
    elif stalled_wait:
        state_sentence = INCONSISTENT_SENTENCE
    elif bucket == "running":
        if execution_support.get("active_run") or support_view.get("active_run"):
            state_sentence = (
                f"The agent is working{f' on the {stage_word} step' if stage_word else ''} now."
            )
        else:
            state_sentence = "The holder is marked running, but no run is active."
    elif gate and bucket == "blocked" and support_view["last_error_sig"]:
        state_sentence = f"Blocked: {_short(support_view['last_error_sig'])}."
    elif gate and pending_gates:
        # An unresolved gate is the factory's own work; a resolved gate is not
        # evidence of a wait and falls through to the blocked sentence.
        where = f" on the {stage_word} step" if stage_word else ""
        holder_word = _holder_word(
            execution_support or support_view,
            str(execution_handling.get("state") or ""),
        )
        reason = _reason_phrase(
            wait_reason or str(gate.get("summary") or "") or support_view["last_error_sig"]
        )
        state_sentence = f"The factory is handling this support task{where}; {holder_word}"
        state_sentence += f"; reason: {reason}" if reason else "."
    elif bucket == "blocked":
        detail = _short(support_view["last_error_sig"] or wait_reason)
        state_sentence = f"Blocked: {detail}." if detail else "Blocked: the support task needs attention."
    elif str(item.get("status") or "") == "troubleshooting":
        state_sentence = "The factory is diagnosing a failed attempt."
    else:
        state_sentence = "Waiting for the agent's next turn."
    if holder_badge:
        state_sentence = holder_sentence

    fields = [
        field("Source task", source.get("title") or ""),
        field("Model repo", item.get("model_repo") or source.get("model_repo") or ""),
        field("Recipe", item.get("recipe_path") or ""),
        field("Lane", item.get("target_lane") or ""),
        field("Support step", stage_word),
        field("Attempts", item.get("retry_count") if item.get("retry_count") else ""),
        field("Age", _age_since(item.get("created_at"))),
        field("Last activity", human_time(item.get("updated_at"))),
    ]
    if holder_badge:
        # The raw row stays visible as detail; it is never the badge.
        fields.append(field("Status", status_word))
    gate_id = str(gate.get("id") or "")
    if gate_id:
        owner_class = _classification(gate, None) == "owner"
        href = (
            f"/board/gates/#gate-{gate_id}"
            if owner_class or owner_now
            else f"/board/support/#gate-{gate_id}"
        )
        fields.append(
            field(
                "Gate",
                f"{(human_gate_type(gate.get('gate_type')) or 'decision').capitalize()} — "
                f"{_plain_gate_status(gate.get('status'), 'owner' if owner_class else 'technical')}",
                href=href,
            )
        )
        if owner_now:
            decision_href = f"/board/gates/#gate-{gate_id}"
            if question:
                fields.append(field("Question", f"“{_short(question)}”", href=decision_href))
            technical = not owner_class
            fields.append(
                field(
                    "Decision",
                    "retry with an instruction / park / retire — open the escalation card"
                    if technical
                    else "approve / reject / defer / other — open the decision card",
                    href=decision_href,
                )
            )
    fields = [row for row in fields if row["value"] not in ("", None)]
    status_indicator = (
        "Finished · done" if bucket == "retired"
        else "Waiting on you · needs your decision" if owner_now
        else f"{SUPPORT_BUCKET_LABELS.get(bucket, SUPPORT_BUCKET_LABELS['blocked'])} · {status_word}"
    )
    status_class = "ok" if bucket == "running" else ("err" if bucket in {"blocked", "awaiting-owner"} else "warn")
    if holder_badge:
        status_indicator, status_class = holder_badge
    tone = {
        "retired": "done",
        "running": "running",
        "queued": "queued",
        "waiting-on-agent": "queued",
        "blocked": "blocked",
        "technical-escalations": "awaiting",
        "awaiting-owner": "awaiting",
    }.get(bucket, "queued")
    if owner_now:
        ask = f"Your decision: {_short(question, 220)}" if question else "Your decision is needed to continue."
    elif bucket == "retired":
        ask = "Nothing — this task is finished."
    elif bucket == "technical-escalations":
        ask = "Your decision: retry with an instruction, park, or retire."
    elif bucket in {"running"}:
        ask = "Nothing from you — the agent is working on this now."
    elif bucket == "blocked":
        ask = "Nothing from you yet — the factory has to clear this block first."
    else:
        ask = "Nothing from you — this task is waiting for the agent's next turn."
    return _card(
        title=_human_title(item.get("title"), fallback="Support task"),
        card_class="support",
        status_indicator=status_indicator,
        status_class=status_class,
        fields=fields,
        purpose=purpose,
        state_sentence=state_sentence,
        alert=INCONSISTENT_SENTENCE if stalled_wait else "",
        last_attempt=last_attempt,
        actions=[] if owner_now else _support_item_actions(item, gate, escalated),
        notes=[],
        estimates=_estimates(),
        evidence_note="Open the item for logs and receipts." if not gate_id else "",
        kicker=SUPPORT_BUCKET_LABELS.get(bucket, "Support work"),
        ask=ask,
        resolver=resolver,
        tone=tone,
        progress=stage_progress(item.get("stage"), item.get("status"), "support"),
        effort=effort_progress(item.get("estimate_h"), item.get("recorded_h")),
        budget=money_progress(item.get("budget_usd"), item.get("recorded_usd")),
        budget_editor_data=budget_editor(
            item.get("id"),
            item.get("allowed_h"),
            item.get("budget_usd"),
            stage=item.get("stage"),
            status=item.get("status"),
        ),
        raw={"item": item, "gate": gate or None},
    )


def completed_support_card(item: dict[str, Any]) -> dict[str, Any]:
    """A finished support item, listed on the Shipped page with its evidence link."""
    card = support_item_card(item)
    card["fields"].append(
        field(
            "Evidence",
            "item detail, logs and receipts",
            href=f"/board/items/{item.get('id') or ''}/detail/",
        )
    )
    card["evidence_note"] = ""
    return card


VALID_ESCALATION_CAUSES = {
    "daemon_restart": "the process was killed from outside",
    "wall_clock": "the turn ran out of wall clock",
    "schema_limit": "the payload was rejected for length",
    "validation": "the payload failed the stage's own checks",
    "empty_response": "the turn returned no answer",
}


def _attempts_text(attempts: Iterable[dict[str, Any]]) -> str:
    parts: list[str] = []
    rows = [row for row in attempts if isinstance(row, dict)]
    for index, row in enumerate(rows):
        count = row.get("n")
        size = len(count) if isinstance(count, list) and count else 1
        text = f"{size} × {row.get('class') or 'failure'}"
        if row.get("exit_code") is not None:
            text += f" (exit {row['exit_code']})"
        key_line = str(row.get("key_line") or "")
        if key_line:
            text += f" — {_short(key_line, 160)}"
        parts.append(("last: " if len(rows) > 1 and index == len(rows) - 1 else "") + text)
    return "; ".join(parts)


CAUSE_WORDS = {
    "daemon_shutdown": "a daemon restart",
    "host_oom": "a host OOM kill",
    "storage_outage": "a storage outage",
    "environment_preflight": "an environment conflict",
}


def _interruptions_text(rows: list[dict[str, Any]]) -> str:
    """Force-majeure terminations, displayed apart from real attempts."""
    if not rows:
        return ""
    causes = []
    for row in rows:
        word = CAUSE_WORDS.get(str(row.get("cause") or ""), "an external interruption")
        if word not in causes:
            causes.append(word)
    count = len(rows)
    times = "once" if count == 1 else f"{count} times"
    return f"Interrupted {times} by {' and '.join(causes)} — retried free"


def resolve_ids(text: Any, refs: dict[str, dict[str, str]] | None) -> str:
    """Replace raw item and gate ids in prose with their short human names."""
    out = str(text or "")
    for group in ("items", "gates"):
        names = (refs or {}).get(group) or {}
        # Longest first: a shorter id must never eat part of a longer one.
        for ident in sorted(names, key=len, reverse=True):
            if ident and names[ident]:
                out = out.replace(ident, names[ident])
    return out


def resolver_case_sentence(
    case: dict[str, Any], refs: dict[str, dict[str, str]] | None = None
) -> str:
    """One sentence naming the anomaly's subject, with the raw id only as fallback."""
    items = (refs or {}).get("items") or {}
    affected = [str(ident) for ident in case.get("affected") or [] if str(ident)]
    key = str(case.get("key") or "")
    kind = str(case.get("kind") or "")
    parts = key.split(":")
    if parts and parts[0] == "tier3":
        kind = kind or "tier3"
        if len(parts) > 1 and parts[1] not in affected:
            affected.insert(0, parts[1])
    subject = items.get(affected[0]) if affected else ""
    subject = (subject or (affected[0] if affected else "") or "this item")
    subject = _short(subject.split(" — ")[0].strip(), 140)
    stage = str(case.get("family") or "").split(":")[0]
    failure = f"{stage} failure" if stage else "failure"
    if kind == "tier3":
        return f"Resolver case for {subject}'s {failure} (tier-3 escalation)"
    if kind == "stuck":
        return f"Resolver case for {subject}, stuck at {stage or 'its stage'}"
    if kind == "repeat":
        return f"Resolver case for {subject}: repeated {stage + ' ' if stage else ''}failures"
    if kind == "systemic":
        return f"Resolver case for {subject}: the same {failure} on several items"
    return f"Resolver case for {subject}"


def resolver_case_rows(
    case: dict[str, Any], refs: dict[str, dict[str, str]] | None = None
) -> list[dict[str, str]]:
    """The resolver's argument as first-screen rows; prose ids become short names."""
    if not isinstance(case, dict) or not case:
        return []
    rows: list[dict[str, str]] = [
        {
            "key": "case",
            "label": "Resolver case",
            "text": resolver_case_sentence(case, refs),
        }
    ]
    root = resolve_ids(_first(case.get("root_cause"), case.get("symptom"), ""), refs)
    phrase = _reason_phrase(root, 600)
    if phrase:
        rows.append({"key": "root-cause", "label": "Root cause", "text": phrase})
    review = case.get("review") if isinstance(case.get("review"), dict) else {}
    if not review:
        latest = (case.get("iterations") or [{}])[-1]
        review = (
            latest.get("review")
            if isinstance(latest, dict) and isinstance(latest.get("review"), dict)
            else {}
        )
    if review:
        verdict = str(review.get("verdict") or "")
        model = str(case.get("review_model") or review.get("model") or "")
        reason = _reason_phrase(resolve_ids(review.get("reason") or "", refs), 300)
        text = " · ".join(part for part in (verdict, model, reason) if part)
        disagreements = [
            _short(resolve_ids(entry, refs), 220)
            for entry in review.get("disagreements") or []
            if str(entry).strip()
        ][:3]
        if disagreements:
            text = f"{text} — {'; '.join(disagreements)}" if text else "; ".join(disagreements)
        if text:
            rows.append({"key": "review", "label": "Reviewer verdict", "text": text})
    # The same window the resolver's own next turn reads: the last three.
    chunks: list[str] = []
    for entry in case.get("iterations") or []:
        if not isinstance(entry, dict):
            continue
        words = str(entry.get("resolver_outcome") or "").replace("_", " ")
        verdict = str(entry.get("verdict") or "")
        if verdict and verdict not in words:
            words = f"{words} {verdict}".strip()
        number = entry.get("n")
        chunk = " ".join(
            part
            for part in (
                f"#{number}" if number is not None else "",
                str(entry.get("at") or "")[:10],
                words,
            )
            if part
        )
        if chunk:
            chunks.append(chunk)
    if chunks:
        rows.append(
            {
                "key": "iterations",
                "label": "Recent iterations",
                "text": "; ".join(reversed(chunks[-3:])),
            }
        )
    changeset = case.get("changeset") if isinstance(case.get("changeset"), dict) else {}
    files = [str(path) for path in changeset.get("files") or [] if str(path)]
    if files:
        text = ", ".join(files[:6])
        if len(files) > 6:
            text += f" (+{len(files) - 6} more)"
        rows.append({"key": "files", "label": "Changed files", "text": text})
    return rows


def technical_escalation_card(
    gate: dict[str, Any],
    item_name: str,
    escalation: dict[str, Any],
    *,
    question: str = "",
    waiting_reason: str = "",
    tier_history: Any = None,
) -> dict[str, Any]:
    """A tier-3 technical card: the real failure and the next step, nothing else."""
    failure = escalation.get("failure") if isinstance(escalation.get("failure"), dict) else {}
    need = escalation.get("need") if isinstance(escalation.get("need"), dict) else {}
    evidence = escalation.get("evidence") if isinstance(escalation.get("evidence"), dict) else {}
    cause = str(failure.get("cause") or "")
    error_class = str(failure.get("class") or "failure")
    exit_code = failure.get("exit_code")
    lines = [str(line) for line in failure.get("last_error_lines") or [] if str(line).strip()]
    error_line = lines[-1] if lines else ""
    failed_text = error_class + (f" (exit {exit_code})" if exit_code is not None else "")
    if error_line:
        failed_text += f": {_short(error_line, 220)}"
    cause_word = VALID_ESCALATION_CAUSES.get(cause)
    if cause_word and cause != error_class:
        failed_text = f"{failed_text} — {cause_word}."
    elif not failed_text.endswith("."):
        failed_text += "."
    command = str(failure.get("last_command") or "")
    if command:
        failed_text += f" Last command: `{_short(command, 200)}`."
    diagnosis = str(escalation.get("not_correctable_because") or question or waiting_reason)
    if diagnosis:
        failed_text += f" {_short(diagnosis, 400)}"

    summary: list[dict[str, Any]] = [
        {"label": "What failed", "text": failed_text},
    ]
    attempts = escalation.get("attempts") if isinstance(escalation.get("attempts"), list) else []
    interruptions = (
        escalation.get("interruptions")
        if isinstance(escalation.get("interruptions"), list)
        else []
    )
    attempts_text = _attempts_text(attempts)
    interrupted_text = _interruptions_text([row for row in interruptions if isinstance(row, dict)])
    if interruptions and attempts_text:
        real_count = sum(
            len(row["n"]) if isinstance(row.get("n"), list) else 1
            for row in attempts
            if isinstance(row, dict)
        )
        attempts_text = (
            f"{interrupted_text}; {real_count} real attempt(s): {attempts_text}"
        )
    elif interruptions:
        attempts_text = f"{interrupted_text}; no real attempts failed"
    if attempts_text:
        summary.append({"label": "Attempts", "text": attempts_text})
    elif not attempts:
        tried = _tier_history_text(tier_history)
        summary.append(
            {"label": "Attempts", "text": tried or "No agent attempts recorded."}
        )
    bullets = [str(b) for b in escalation.get("tried") or [] if str(b).strip()][:3]
    if bullets:
        summary.append({"label": "What was tried", "bullets": bullets})
    need_text = str(need.get("sentence") or "").strip()
    if not need_text:
        need_text = "The factory needs an instruction that changes the next turn; the evidence above did not yield one."
    summary.append({"label": "What it needs", "text": _short(need_text, 600)})

    evidence_rows: list[dict[str, str]] = []
    run_id = str(evidence.get("run_id") or "")
    log_path = str(evidence.get("log_path") or "")
    if run_id:
        evidence_rows.append(
            field("Run log", run_id, href=f"/api/runs/{run_id}/log")
        )
    elif log_path:
        evidence_rows.append(field("Run log", log_path))
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    rc = details.get("resolver_case") if isinstance(details.get("resolver_case"), dict) else {}
    resolver_rows = gate.get("resolver") if isinstance(gate.get("resolver"), list) else []
    if not resolver_rows and rc:
        resolver_rows = resolver_case_rows(rc)
    if rc:
        budget = rc.get("turn_budget") if isinstance(rc.get("turn_budget"), dict) else {}
        if budget:
            summary.append(
                {
                    "label": "Exhausted turn ceiling",
                    "text": (
                        f"{budget.get('which') or 'ceiling'} at "
                        f"${float(budget.get('cost_usd') or 0):.2f} and "
                        f"{float(budget.get('time_s') or 0) / 3600:.4g}h per turn"
                    ),
                }
            )
    return _card(
        title=f"Technical escalation: {escalation_problem(escalation)}",
        why=(
            "The factory stopped retrying this turn on its own; this card is a "
            "technical diagnosis, not a decision about whether the work is worth doing."
        ),
        card_class="technical",
        status_indicator="Tier 3 · needs a technical instruction",
        status_class="err",
        fields=(),
        summary=summary,
        evidence=evidence_rows,
        evidence_note="" if evidence_rows else "No run log was recorded for this failure.",
        estimates=_estimates(),
        notes=(),
        purpose="",
        state_sentence="Blocked: the factory will not re-run this turn without a new instruction.",
        last_attempt="",
        actions=_technical_actions(str(gate.get("id") or "")),
        ask="Choose how to continue: retry with an instruction, park, or retire.",
        resolver=resolver_rows,
        tone="awaiting",
        progress=_gate_progress(gate),
        effort=_gate_effort(gate),
        budget=money_progress(gate.get("budget_usd"), gate.get("recorded_usd")),
        raw=gate,
    )


def _gate_progress(gate: dict[str, Any]) -> dict[str, Any] | None:
    item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
    details = gate.get("details") if isinstance(gate.get("details"), dict) else {}
    return stage_progress(
        item.get("stage") or details.get("stage"),
        item.get("status") or "",
        item.get("track") or "production",
    )


def _gate_effort(gate: dict[str, Any]) -> dict[str, Any] | None:
    item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
    return effort_progress(
        _first(gate.get("estimate_h"), item.get("estimate_h")),
        _first(gate.get("recorded_h"), item.get("recorded_h")),
    )


def _technical_actions(gate_id: str) -> list[dict[str, str]]:
    from autofactory.gates import technical_actions

    return technical_actions(gate_id)


def escalation_problem(escalation: dict[str, Any]) -> str:
    from autofactory import escalation as evidence

    return evidence.problem(escalation)


def _fallback_escalation(
    details: dict[str, Any], question: str, waiting_reason: str
) -> dict[str, Any]:
    """A legacy tier-3 gate without the structured payload still gets the same shell."""
    return {
        "failure": {
            "class": str(details.get("error_class") or "unstructured"),
            "cause": str(details.get("decision_kind") or ""),
            "exit_code": None,
            "last_command": "",
            "last_error_lines": [],
            "signature": "",
        },
        "attempts": [],
        "tried": [],
        "not_correctable_because": _short(question or waiting_reason, 400),
        "need": {
            "kind": "choice",
            "sentence": _short(
                question or waiting_reason or "The card carries no structured failure evidence.",
                600,
            ),
            "options": ["retry_instruction", "park", "retire"],
        },
        "evidence": {"run_id": "", "log_path": str(details.get("log_path") or "")},
    }


def _prerequisite(
    handling: dict[str, Any], waiting_reason: str, last_update: Any
) -> str:
    reason = waiting_reason or str(handling.get("waiting_reason") or "")
    if not reason and isinstance(last_update, dict):
        text = str(last_update.get("text") or "")
        reason = text.split("|", 1)[1] if "|" in text else text
    reason = reason.strip().rstrip(".")
    prefix = "waiting for "
    if reason.lower().startswith(prefix):
        reason = reason[len(prefix) :]
    return _short(reason, 120)


def _clock_time(value: Any) -> str:
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return moment.strftime("%H:%M")


def holder_state(
    gate: dict[str, Any],
    handling: dict[str, Any],
    support: dict[str, Any],
    *,
    waiting_reason: str = "",
    last_update: Any = None,
) -> tuple[str, str]:
    """(kind, detail) for the holder's real state; waiting beats a raw stop."""
    support_status = str(support.get("status") or "")
    support_stage = str(support.get("stage") or "")
    if support_status in {"done", "retired"} or support_stage in {"done", "retired"}:
        return "terminal", (
            "retired" if "retired" in {support_status, support_stage} else "done"
        )
    if str(handling.get("state") or "") == "waiting":
        return "waiting", _prerequisite(handling, waiting_reason, last_update)
    if support_status in {"blocked", "parked"}:
        return "blocked", _short(
            str(support.get("last_error_sig") or waiting_reason or gate.get("summary") or ""),
            120,
        )
    if support_status == "running":
        return "running", _clock_time(support.get("updated_at"))
    if support_status == "queued":
        return "queued", ""
    return "", ""


def _queue_binding_text(
    support: dict[str, Any], gates: Iterable[dict[str, Any]] = ()
) -> str:
    """Human queue binding: never an internal reason key or gate id."""
    raw = str(support.get("queue_binding") or "")
    if not raw or raw == "support cap":
        return "the support cap"
    if raw.startswith("unresolved_gate:"):
        meta = (
            support.get("queue_gate")
            if isinstance(support.get("queue_gate"), dict)
            else None
        )
        if meta is None:
            gate_id = raw.split(":", 1)[1]
            gate = next(
                (item for item in gates if str(item.get("id") or "") == gate_id), None
            )
            if gate is not None:
                gate_item = gate.get("item") if isinstance(gate.get("item"), dict) else {}
                meta = {
                    "support_class": _classification(gate, None),
                    "stage": gate_item.get("stage"),
                }
        if meta is None:
            return "an open gate"
        kind = (
            "owner decision"
            if str(meta.get("support_class") or "") == "owner"
            else "technical escalation"
        )
        stage = human_stage(meta.get("stage"))
        return f"an open {kind}" + (f" on the {stage} step" if stage else "")
    if raw.startswith("blocked_by:"):
        return "an unresolved dependency"
    if raw.startswith("retry_backoff:"):
        return "a retry backoff"
    if raw == "scheduler_paused":
        return "the scheduler being paused"
    if raw == "deploy_pending":
        return "the deployed code being behind main (update pending)"
    return "an open gate" if ":" in raw else raw.replace("_", " ")


def _queue_detail(
    support: dict[str, Any], gates: Iterable[dict[str, Any]] = ()
) -> tuple[str, str]:
    position = support.get("queue_position")
    return (
        str(position) if position else "",
        _queue_binding_text(support, gates),
    )


def _holder_word(support: dict[str, Any], handling_state: str) -> str:
    """Say "running" only when a run is actually active."""
    status = str(support.get("status") or "")
    if status == "running":
        return (
            "the holder is running"
            if support.get("active_run")
            else "the holder is marked running, with no active run"
        )
    if status in {"done", "retired"}:
        return "the holder is finished"
    if status in {"blocked", "parked"}:
        return "the holder is blocked"
    if status == "queued":
        return "the holder is queued"
    if handling_state == "waiting":
        return "the holder is waiting"
    return "the holder is idle"


def delegated_status(
    gate: dict[str, Any],
    handling: dict[str, Any],
    support: dict[str, Any],
    *,
    waiting_reason: str = "",
    last_update: Any = None,
    gates: Iterable[dict[str, Any]] = (),
) -> tuple[str, str]:
    """The holder's real state: never "in flight" unless it is running."""
    kind, detail = holder_state(
        gate, handling, support, waiting_reason=waiting_reason, last_update=last_update
    )
    if kind == "terminal":
        return f"Delegated · {detail}", "ok"
    if kind == "waiting":
        return (
            f"Delegated · waiting for {detail}"
            if detail
            else "Delegated · waiting for a prerequisite",
            "warn",
        )
    if kind == "blocked":
        return (f"Delegated · blocked: {detail}" if detail else "Delegated · blocked"), "err"
    if kind == "running":
        return (f"Delegated · running since {detail}" if detail else "Delegated · running"), "ok"
    if kind == "queued":
        position, binding = _queue_detail(support, gates)
        return (
            f"Delegated · queued (position {position}, held by {binding})"
            if position
            else f"Delegated · queued (held by {binding})",
            "warn",
        )
    if str(support.get("status") or ""):
        return f"Delegated · {human_status(str(support.get('status'))).lower()}", "warn"
    return "Delegated · handling", "warn"


def delegated_badge(
    gate: dict[str, Any],
    handling: dict[str, Any],
    support: dict[str, Any],
    *,
    waiting_reason: str = "",
    last_update: Any = None,
    gates: Iterable[dict[str, Any]] = (),
) -> tuple[str, str] | None:
    """The support-item badge for a delegated item, from the same state."""
    kind, detail = holder_state(
        gate, handling, support, waiting_reason=waiting_reason, last_update=last_update
    )
    if kind == "terminal":
        return detail.capitalize(), "ok"
    if kind == "waiting":
        return (f"Waiting · {detail}" if detail else "Waiting · prerequisite pending"), "warn"
    if kind == "blocked":
        return (f"Blocked · {detail}" if detail else "Blocked"), "err"
    if kind == "running":
        return (f"Running · since {detail}" if detail else "Running"), "ok"
    if kind == "queued":
        position, binding = _queue_detail(support, gates)
        return (
            f"Queued · position {position}" if position else f"Queued · held by {binding}",
            "warn",
        )
    return None


def delegated_sentence(
    gate: dict[str, Any],
    handling: dict[str, Any],
    support: dict[str, Any],
    *,
    waiting_reason: str = "",
    last_update: Any = None,
    gates: Iterable[dict[str, Any]] = (),
) -> str:
    """The card status line for a delegated item, from the same state."""
    kind, detail = holder_state(
        gate, handling, support, waiting_reason=waiting_reason, last_update=last_update
    )
    if kind == "terminal":
        return f"{detail.capitalize()}; nothing is waiting on it."
    if kind == "waiting":
        return f"Waiting for {detail}." if detail else "Waiting for a prerequisite."
    if kind == "blocked":
        return f"Blocked: {detail}." if detail else "Blocked: the holder needs attention."
    if kind == "running":
        return f"Running since {detail}." if detail else "Running now."
    if kind == "queued":
        position, binding = _queue_detail(support, gates)
        return (
            f"Queued at position {position}, held by {binding}."
            if position
            else f"Queued, held by {binding}."
        )
    return "Waiting for the agent's next turn."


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
    item_name = display_support_title(
        str(_first(item.get("title"), details.get("model_title"), gate.get("item_title"), gate.get("item_id"), "item"))
    )
    question = str(_first(details.get("question"), gate.get("question"), "") or "")
    reason = str(_first(details.get("agent_reason"), gate.get("agent_reason"), "") or "")
    tier_history = _first(gate.get("tier_history"), details.get("tier_history"))
    waiting_reason = str(_first(handling.get("waiting_reason"), details.get("waiting_reason"), "") or "")
    if tier3:
        escalation = details.get("escalation")
        if not isinstance(escalation, dict):
            escalation = _fallback_escalation(details, question, waiting_reason)
        return technical_escalation_card(
            gate, item_name, escalation, question=question, waiting_reason=waiting_reason,
            tier_history=tier_history,
        )
    last_update = _first(gate.get("last_agent_update"), details.get("last_agent_update"))
    if not last_update and isinstance(details.get("agent_updates"), list) and details["agent_updates"]:
        last_update = details["agent_updates"][-1]
    age = _age_text(gate.get("age_s"))
    delegated = bool(
        (handling.get("support_item_id") or gate.get("support_item_id"))
        and state in {"active", "waiting"}
        and str(gate.get("status") or "") in {"pending", "deferred"}
    )

    base = GATE_TITLES.get(gate_type, "Decision")
    if card_class == "technical" and gate_type == "failure_triage":
        base = "Technical support"
    plain_type = GATE_KICKERS.get(gate_type) or human_gate_type(gate_type) or "decision"
    title = (
        f"Technical decision — {item_name}"
        if tier3
        else _human_title(
            _first(
                item.get("title"),
                details.get("model_title"),
                gate.get("item_title"),
                gate.get("item_id"),
            ),
            fallback=f"{plain_type.capitalize()} decision",
        )
    )

    support = gate.get("support_item") if isinstance(gate.get("support_item"), dict) else {}

    if card_class == "owner":
        if delegated:
            why = (
                "A factory agent is carrying this out on your behalf; it comes back "
                "to you only if it needs your authority or escalates."
            )
            status, status_class = delegated_status(
                gate,
                handling,
                support,
                waiting_reason=waiting_reason,
                last_update=last_update,
                gates=[gate],
            )
            tone = "blocked" if str(status).startswith("Delegated · blocked") else "running"
            kicker = f"Handed to an agent · {plain_type}"
        else:
            why = OWNER_WHY
            if str(gate.get("status") or "") == "deferred" or state == "active":
                status = "Agent handling · waiting for the outcome"
                status_class = "ok"
                tone = "running"
            else:
                status = "Owner approval needed"
                status_class = "warn"
                tone = "awaiting"
            kicker = f"Needs your decision · {plain_type}"
    elif tier3:
        why = TIER3_WHY
        status = "Tier 3 · escalated · owner decision"
        status_class = "err"
        tone = "awaiting"
        kicker = "Tier 3 escalation · needs your instruction"
    else:
        why = TECHNICAL_WHY
        word = STATE_WORDS.get(state, state)
        status = f"Tier {tier or 1} · {word}"
        status_class = "warn" if word in {"waiting", "handling"} else "err"
        kicker = f"Technical support · tier {tier or 1}"
        tone = {
            "active": "running",
            "waiting": "queued",
            "escalated": "awaiting",
            "resolved": "done",
            "blocked": "blocked",
        }.get(state, "queued")

    state_sentence = _support_state_sentence(
        card_class, tier3, state, waiting_reason, support, gate
    )
    last_attempt = _last_attempt_text(gate, support)
    ask = _gate_ask(gate_type, details, card_class=card_class, delegated=delegated)
    if card_class == "technical" and state == "blocked":
        ask = "Nothing from you yet — the factory has to clear this block first."
    action_text = _action_text(details)

    curated = []
    if item_name and item_name != title:
        curated.append(field("Item", item_name))
    if card_class == "technical":
        curated.append(field("Handled by", "Technical support"))
    curated.extend(
        [
            field("Gate state", _plain_gate_status(gate.get("status"), card_class)),
            field("Requested", human_time(gate.get("requested_at"))),
        ]
    )
    if action_text:
        curated.append(field("What it covers", _short(action_text, 280)))
    origin = _origin_words(details.get("origin"))
    if origin:
        curated.append(field("Requested by", origin))
    cost = _cost_text(details.get("cost_usd"), details.get("duration_h"))
    if cost:
        curated.append(field("Cost", cost))
    story = " ".join(str(details.get("story") or "").split())
    gate_why = _reason_phrase(str(details.get("why") or gate.get("summary") or "").replace("=", ": "))
    if story:
        curated.append(field("Why", _short(story, 900)))
    elif gate_why and not _repeats(gate_why, action_text):
        curated.append(field("Why", gate_why))
    approval = str(details.get("on_approval") or "")
    if approval:
        curated.append(field("If you approve", approval))
    decline = str(details.get("on_decline") or "")
    if decline:
        curated.append(field("If you decline", decline))
    for key, label in (
        ("signature", "Download authorization"),
        ("signature_detail", "Download error"),
        ("recommendation", "Recommendation"),
        ("license_name", "License"),
    ):
        value = str(details.get(key) or "")
        if value:
            curated.append(field(label, value))
    license_status = str(details.get("license_status") or "")
    if license_status and license_status != "unknown":
        curated.append(field("License status", human_status(license_status)))
    if age:
        curated.append(field("Age", age))
    elif delegated:
        delegated_age = _age_since(handling.get("updated_at"))
        if delegated_age:
            curated.append(field("Age", delegated_age))
    if delegated:
        support_id = str(_first(support.get("id"), handling.get("support_item_id"), ""))
        if support_id:
            curated.append(
                field(
                    "Support item",
                    str(support.get("title") or support_id),
                    href=f"/board/items/{support_id}/detail/",
                )
            )
    if card_class == "technical":
        curated.append(field("Tier", tier or 1))
        curated.append(field("Agent state", STATE_WORDS.get(state, state)))
        support_stage = human_stage(support.get("stage"))
        support_status = human_status(support.get("status"))
        if support_stage or support_status:
            step = " · ".join(part for part in (support_stage, support_status) if part)
            curated.append(field("Support step", step))
        if last_update:
            curated.append(field("Last agent update", _last_update_text(last_update)))
    fields = [row for row in curated if row["value"] not in ("", None)]

    summary: list[dict[str, str]] = []
    if tier3:
        summary.append({"label": "Agent question", "text": question or "The agent escalated without a question."})
        tried = _tier_history_text(tier_history)
        if not tried:
            attempts = _first(details.get("attempt_count"), details.get("attempts"))
            tried = f"{attempts} earlier attempt(s); the technical tab carries the history." if attempts else ""
        if tried:
            summary.append({"label": "What the agent tried", "text": tried})
    else:
        # The detail rows already carry the action; only a genuinely new
        # sentence from the agent survives as prose on the card.
        context = str(gate.get("summary") or "")
        if is_traceback_text(context):
            context = ""
        if question and not _repeats(question, action_text, ask, context):
            summary.append({"label": "The factory asks", "text": _short(question, 600)})
        if context and not _repeats(context, action_text, ask, question):
            summary.append({"label": "", "text": _short(context, 600)})

    evidence = _model_evidence(details, item)
    crash = exception_detail(details)
    if crash:
        evidence.insert(0, field("Exception detail", _short(crash, 2000)))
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

    estimate_h = _first(gate.get("estimate_h"), item.get("estimate_h"))
    recorded_h = _first(gate.get("recorded_h"), item.get("recorded_h"))
    estimates = _estimates(
        estimate_h=estimate_h,
        recorded_h=recorded_h,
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
        state_sentence=state_sentence,
        last_attempt=last_attempt,
        actions=_support_actions(card_class, gate, state, tier3),
        kicker=kicker,
        ask=ask,
        decision=decision_rows(gate) if card_class == "owner" else [],
        resolver=gate.get("resolver") or (),
        retest=card_class == "owner"
        and gate_type == "ship_or_retire"
        and _recommendation(details) == "retest",
        tone=tone,
        progress=stage_progress(
            item.get("stage") or details.get("stage"),
            item.get("status") or gate.get("status"),
            item.get("track") or "production",
        ),
        effort=effort_progress(estimate_h, recorded_h),
        budget=money_progress(
            _first(gate.get("budget_usd"), item.get("budget_usd")),
            _first(gate.get("recorded_usd"), item.get("recorded_usd")),
        ),
        budget_editor_data=budget_editor(
            _first(gate.get("item_id"), item.get("id")),
            _first(gate.get("allowed_h"), item.get("allowed_h")),
            _first(gate.get("budget_usd"), item.get("budget_usd")),
            stage=item.get("stage"),
            status=item.get("status"),
        ),
        raw=gate,
    )


def item_card(
    item: dict[str, Any],
    *,
    receipts: Iterable[dict[str, Any]] = (),
    blockers: Iterable[dict[str, Any]] = (),
    gates: Iterable[dict[str, Any]] = (),
    totals: dict[str, Any] | None = None,
    refs: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Work-item card for the drawer; totals come from the estimates module."""
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    refs = refs or {}
    fit = item.get("fit") if isinstance(item.get("fit"), dict) else {}
    hf = fit.get("hf_checkpoint") if isinstance(fit.get("hf_checkpoint"), dict) else {}
    totals = totals or {}
    title = _human_title(
        _first(item.get("title"), item.get("id")),
        fallback=f"{human_kind(item.get('kind')).capitalize()} task",
    )
    stage = str(item.get("stage") or "")
    status = str(item.get("status") or "")
    stage_word = human_stage(stage)
    status_word = human_status(status)
    fields = [
        field("Kind", human_kind(item.get("kind"))),
        field("Track", human_track(item.get("track"))),
        field("Stage", stage_word),
        field("Status", status_word),
        field("Lane", item.get("target_lane") or "no lane"),
        field("Tier", item.get("priority_tier") if item.get("priority_tier") is not None else ""),
        field("Nodes requested", item.get("node_cost") if item.get("node_cost") is not None else ""),
        field("Source", human_kind(item.get("source"))),
        field("Model repo", item.get("model_repo") or ""),
        field("Revision", item.get("model_revision") or ""),
        field("License", _first(hf.get("license_name"), spec.get("license"), item.get("license_name"), "")),
        field("License status", human_status(item.get("license_status"))),
        field("Estimate", scalar_value("estimate_h", "estimate_h", item["estimate_h"]) if item.get("estimate_h") is not None else ""),
    ]
    blockers = [b for b in blockers if isinstance(b, dict)]
    blocker_rows = [
        f"{b.get('title') or b.get('id') or 'another item'} ({human_stage(b.get('stage')) or 'in progress'})"
        for b in blockers
    ]
    if blocker_rows:
        fields.append(field("Blocked by", ", ".join(blocker_rows)))
    gates = [g for g in gates if isinstance(g, dict)]
    if gates:
        first = gates[0]
        href = ""
        gate_id = str(first.get("id") or "")
        if gate_id:
            cls = "technical" if str(first.get("class") or first.get("support_class") or "") == "technical" else "owner"
            href = "/board/support/" if cls == "technical" else "/board/gates/"
            href += f"#gate-{gate_id}"
        fields.append(
            field(
                "Waiting gate",
                (human_gate_type(first.get("gate_type")) or "decision").capitalize()
                + f" — {_plain_gate_status(_first(first.get('status'), first.get('state')), 'owner')}",
                href=href,
            )
        )
    case = spec.get("resolver_case") if isinstance(spec.get("resolver_case"), dict) else {}
    if case:
        iterations = case.get("iterations") if isinstance(case.get("iterations"), list) else []
        changeset = case.get("changeset") if isinstance(case.get("changeset"), dict) else {}
        fields = [
            field("Anomaly", resolver_case_sentence(case, refs)),
            field("State", str(case.get("state") or "").replace("_", " ")),
            field("Iteration", len(iterations)),
            field("Outcome", case.get("outcome") or ""),
            field("Patch sha", str(changeset.get("sha256") or "")[:12]),
            field("Review model", case.get("review_model") or ""),
            field("Merge commit", str(case.get("merge_commit") or "")[:12]),
        ] + fields
    fields = [row for row in fields if row["value"] not in ("", None)]
    summary = []
    if item.get("last_error_sig"):
        summary.append({"label": "Last error", "text": str(item["last_error_sig"])})
    if case:
        for label, key in (
            ("Symptom", "symptom"),
            ("Root cause", "root_cause"),
            ("Why earlier paths failed", "existing_paths_failed"),
            ("Blast radius", "blast_radius"),
            ("Not fixed", "not_fixed"),
        ):
            value = case.get(key)
            if isinstance(value, list):
                value = "; ".join(str(entry) for entry in value)
            if str(value or "").strip():
                summary.append(
                    {"label": label, "text": _short(resolve_ids(value, refs), 600)}
                )
        review = case.get("review") if isinstance(case.get("review"), dict) else {}
        if not review:
            latest = (case.get("iterations") or [{}])[-1]
            review = latest.get("review") if isinstance(latest, dict) and isinstance(latest.get("review"), dict) else {}
        if review:
            summary.append(
                {
                    "label": "Reviewer verdict",
                    "text": (
                        f"{review.get('verdict') or 'none'} by "
                        f"{case.get('review_model') or review.get('model') or 'n/a'}: "
                        f"{_short(resolve_ids(review.get('reason') or '', refs), 400)}"
                    ),
                }
            )
    purpose = f"A {human_kind(item.get('kind')) or 'work'} task on the {human_track(item.get('track')) or 'production'} track."
    pending_gates = [
        gate for gate in gates if str(gate.get("status") or "") in {"pending", "deferred"}
    ]
    state_sentence = _item_state_sentence(
        status, blockers, gates, str(item.get("last_error_sig") or "")
    )
    alert = (
        INCONSISTENT_SENTENCE
        if status == "awaiting_approval"
        and not pending_gates
        else ""
    )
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
    if case and case.get("pr_url"):
        evidence.append(field("Resolver PR", case["pr_url"], href=str(case["pr_url"])))
    if case and (case.get("changeset") or {}).get("path"):
        evidence.append(field("Reviewed patch", str(case["changeset"]["path"])))
    evidence_note = "" if evidence else "No receipts or links recorded for this item yet."
    notes = []
    if case:
        for entry in case.get("iterations") or []:
            if not isinstance(entry, dict):
                continue
            notes.append(
                f"#{entry.get('n')}: resolver {entry.get('resolver_outcome') or 'n/a'}, "
                f"reviewer {entry.get('verdict') or 'none'}, "
                f"${float(entry.get('cost_usd') or 0):.2f}, "
                f"{float(entry.get('duration_s') or 0):.0f}s"
            )
        if case.get("nudge"):
            notes.append(f"Next nudge: {resolve_ids(case['nudge'], refs)}")
    estimates = _estimates(
        estimate_h=_first(totals.get("estimate_h"), item.get("estimate_h")),
        recorded_h=_first(totals.get("recorded_h"), item.get("recorded_h")),
        recorded_usd=_first(totals.get("recorded_usd"), item.get("recorded_usd")),
        remaining_usd=_first(totals.get("remaining_budget_usd"), item.get("remaining_budget_usd")),
    )
    owner_now = [gate for gate in pending_gates if actionable_owner_gate(gate)]
    if owner_now:
        question = _gate_question(owner_now[0])
        ask = f"Your decision: {_short(question, 220)}" if question else "Your decision is needed to continue."
        tone = "awaiting"
    elif blockers:
        ask = "Nothing from you — another task has to finish first."
        tone = "blocked"
    else:
        ask = {
            "running": "Nothing from you — this task is running now.",
            "queued": "Nothing from you — this task is queued for the next free slot.",
            "blocked": "Nothing from you — the factory must clear the last failure first.",
            "parked": "Nothing from you — this task is paused.",
            "troubleshooting": "Nothing from you — the factory is diagnosing a failed attempt.",
            "awaiting_approval": "The factory must repair this item's state before it can run.",
            "done": "Nothing — this task is finished.",
            "retired": "Nothing — this task is retired.",
        }.get(status, "Nothing from you right now.")
        tone = status_tone(status) or "queued"
    return _card(
        title=title,
        card_class="item",
        status_indicator=f"{stage_word} · {status_word}" if stage_word or status_word else "",
        fields=fields,
        summary=summary,
        evidence=evidence,
        evidence_note=evidence_note,
        estimates=estimates,
        notes=notes,
        purpose=purpose,
        state_sentence=state_sentence,
        alert=alert,
        kicker=f"{human_track(item.get('track')) or 'production'} · {human_kind(item.get('kind')) or 'work'}",
        ask=ask,
        tone=tone,
        progress=stage_progress(stage, status, item.get("track") or "production"),
        effort=effort_progress(
            _first(totals.get("estimate_h"), item.get("estimate_h")),
            _first(totals.get("recorded_h"), item.get("recorded_h")),
        ),
        budget=money_progress(
            _first(totals.get("budget_usd"), item.get("budget_usd")),
            _first(totals.get("recorded_usd"), item.get("recorded_usd")),
        ),
        budget_editor_data=budget_editor(
            item.get("id"),
            _first(totals.get("allowed_h"), item.get("allowed_h")),
            _first(totals.get("budget_usd"), item.get("budget_usd")),
            stage=stage,
            status=status,
        ),
        raw=item,
    )


def _item_state_sentence(
    status: str, blockers: list[dict[str, Any]], gates: list[dict[str, Any]], last_error: str
) -> str:
    pending = [gate for gate in gates if str(gate.get("status") or "") in {"pending", "deferred"}]
    owner_now = [gate for gate in pending if actionable_owner_gate(gate)]
    if owner_now:
        question = _gate_question(owner_now[0])
        return (
            f"Needs your decision: “{_short(question)}”."
            if question
            else "Needs your decision."
        )
    if blockers:
        names = ", ".join(f"“{b.get('title') or b.get('id')}”" for b in blockers[:2])
        more = " and more" if len(blockers) > 2 else ""
        return f"Waiting for {names}{more} to finish."
    if status == "awaiting_approval" and not pending:
        return INCONSISTENT_SENTENCE
    if pending:
        first = pending[0]
        kind = human_gate_type(first.get("gate_type")) or "decision"
        state = str(_first(first.get("state"), _handling(first).get("state"), ""))
        word = STATE_WORDS.get(state, state) or human_status(first.get("status"))
        detail = _short(_gate_wait_reason(first) or str(first.get("summary") or ""))
        return f"The factory is handling a {kind} gate ({word})" + (
            f"; it is waiting for {detail}." if detail else "; it will report back here."
        )
    if status == "blocked":
        return f"Blocked: {last_error}." if last_error else "Blocked: the last run failed."
    if status == "parked":
        return "Paused."
    if status == "running":
        return "Running now."
    if status == "troubleshooting":
        return "Diagnosing a failed attempt."
    if status == "done":
        return "Done."
    if status in {"retired"}:
        return "Retired."
    return "Queued for the next free slot."


def receipt_display_state(receipt: dict[str, Any]) -> tuple[str, str]:
    if bool(receipt.get("measured")):
        return "measured", "ok"
    verdicts = f"{receipt.get('boot_verdict', '')} {receipt.get('oom_verdict', '')}".lower()
    if "fail" in verdicts:
        return "failed", "err"
    return "unmeasured", "warn"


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
    throughput = receipt.get("throughput") if isinstance(receipt.get("throughput"), dict) else {}
    if throughput and (
        throughput.get("timed_out")
        or throughput.get("terminal")
        or throughput.get("remote_cleanup_state")
        or throughput.get("transport_error")
    ):
        timeout_parts = [
            "Benchmark timed out"
            if throughput.get("timed_out")
            else "Benchmark terminal failure"
        ]
        if throughput.get("transport_error"):
            timeout_parts.append(str(throughput["transport_error"]))
        if throughput.get("remote_cleanup_state"):
            timeout_parts.append(f"remote cleanup {throughput['remote_cleanup_state']}")
        if throughput.get("remote_cleanup_detail"):
            timeout_parts.append(str(throughput["remote_cleanup_detail"]))
        if throughput.get("detail"):
            timeout_parts.append(str(throughput["detail"]))
        timeout_text = "; ".join(timeout_parts)
        fields.append(field("Timeout", timeout_text))
        summary.append({"label": "Timeout", "text": timeout_text})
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


def shipped_card(item: dict[str, Any], *, totals: dict[str, Any] | None = None) -> dict[str, Any]:
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}
    totals = totals or {}
    merged = str(spec.get("pr_merged_at") or "")
    shipped_at = str(item.get("shipped_at") or "")
    effective = merged or shipped_at
    source = "PR merge" if merged else "inclusion"
    title = _human_title(
        _first(item.get("title"), item.get("id")), fallback="Shipped task"
    )
    fields = [
        field("Shipped", human_time(effective)),
        field("Basis", "PR merge" if merged else "inclusion review"),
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
        kicker="Shipped · nothing waits on you",
        ask=(
            f"Nothing — this work shipped on {human_time(effective)}."
            if human_time(effective)
            else "Nothing — this work is shipped."
        ),
        tone="done",
        progress=stage_progress(item.get("stage") or "done", "done", item.get("track") or "production"),
        effort=effort_progress(
            _first(totals.get("estimate_h"), item.get("estimate_h")),
            _first(totals.get("recorded_h"), item.get("recorded_h")),
        ),
        budget=money_progress(
            _first(totals.get("budget_usd"), item.get("budget_usd")),
            _first(totals.get("recorded_usd"), item.get("recorded_usd")),
        ),
        budget_editor_data=budget_editor(
            item.get("id"),
            _first(totals.get("allowed_h"), item.get("allowed_h")),
            _first(totals.get("budget_usd"), item.get("budget_usd")),
            stage=item.get("stage"),
            status=item.get("status"),
        ),
        raw=item,
    )


def graph_node_card(node: dict[str, Any]) -> dict[str, Any]:
    critical = node.get("critical_path") if isinstance(node.get("critical_path"), dict) else {}
    critical_ids = critical.get("ids") if isinstance(critical.get("ids"), list) else []
    readiness = str(node.get("readiness") or "")
    readiness_word = {"blocked": "blocked", "shippable": "ready to ship", "ready": "ready"}.get(
        readiness, readiness.replace("_", " ")
    )
    stage_word = human_stage(node.get("stage"))
    status_word = human_status(node.get("status"))
    blockers = node.get("blocked_by") if isinstance(node.get("blocked_by"), list) else []
    waiting_gate = node.get("waiting_gate") if isinstance(node.get("waiting_gate"), dict) else {}
    fields = [
        field("Track", human_track(node.get("track"))),
        field("Lane", node.get("target_lane") or "no lane"),
        field("Tier", node.get("priority_tier") if node.get("priority_tier") is not None else ""),
        field("Weight", node.get("weight") if node.get("weight") is not None else ""),
        field(
            "Nodes requested",
            f"{node.get('node_cost')} {'node' if node.get('node_cost') == 1 else 'nodes'}"
            if node.get("node_cost") is not None
            else "",
        ),
        field(
            "Blocking chain",
            f"{len(critical_ids)} item(s) before it" if critical_ids else "clear",
        ),
        field(
            "Estimate",
            scalar_value("estimate_h", "estimate_h", node["estimate_h"]) if node.get("estimate_h") is not None else "",
        ),
    ]
    if critical.get("hours") is not None:
        fields.append(field("Critical hours", scalar_value("hours", "hours", critical["hours"])))
    if blockers:
        titles = [
            f"{row.get('title') or row.get('id')} ({human_stage(row.get('stage')) or 'in progress'})"
            for row in blockers
            if isinstance(row, dict)
        ]
        fields.append(field("Blocked by", ", ".join(titles)))
    if waiting_gate.get("href"):
        fields.append(
            field(
                "Waiting gate",
                f"{(human_gate_type(waiting_gate.get('gate_type')) or 'decision').capitalize()} — "
                f"{human_status(waiting_gate.get('status')) or 'open'}",
                href=str(waiting_gate["href"]),
            )
        )
    fields = [row for row in fields if row["value"] not in ("", None)]
    notes = []
    wait_reason = str(node.get("wait_reason") or "")
    if wait_reason:
        notes.append(wait_reason)
    lease = node.get("active_lease") if isinstance(node.get("active_lease"), dict) else {}
    if lease:
        hosts = lease.get("node_ids") if isinstance(lease.get("node_ids"), list) else []
        notes.append(f"Active lease · {lease.get('holder') or 'unknown holder'} · {', '.join(hosts) or 'unknown nodes'}")
    gates = node.get("pending_gates") if isinstance(node.get("pending_gates"), list) else []
    if gates:
        kinds = ", ".join(
            human_gate_type(gate.get("gate_type")) or "decision"
            for gate in gates
            if isinstance(gate, dict)
        )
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
        title=_human_title(
            _first(node.get("title"), node.get("id")),
            fallback=f"{human_track(node.get('track')).capitalize() or 'Production'} task",
        ),
        card_class="graph",
        status_indicator=(
            f"{readiness_word} · {stage_word} · {status_word}"
            if readiness_word
            else f"{stage_word} · {status_word}"
        ),
        status_class={"blocked": "warn", "shippable": "ok"}.get(readiness, ""),
        fields=fields,
        purpose=f"A task on the {human_track(node.get('track')) or 'production'} track, at the {stage_word or 'start'} stage.",
        state_sentence=wait_reason,
        evidence_note="Open the item for logs and receipts.",
        estimates=estimates,
        notes=notes,
        kicker=f"{human_track(node.get('track')) or 'production'} task",
        ask=(
            "Your decision is needed on this task."
            if waiting_gate.get("gate_type")
            and str(waiting_gate.get("status") or "") == "pending"
            else "Nothing from you — this task is waiting on the factory."
        ),
        tone=status_tone(node.get("status")) or "queued",
        progress=stage_progress(
            node.get("stage"), node.get("status"), node.get("track") or "production"
        ),
        effort=effort_progress(node.get("estimate_h"), node.get("recorded_h")),
        budget_editor_data=budget_editor(
            node.get("id"),
            node.get("allowed_h"),
            node.get("budget_usd"),
            stage=node.get("stage"),
            status=node.get("status"),
        ),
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
