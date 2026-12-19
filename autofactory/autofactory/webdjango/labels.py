"""Human labels for factory payloads.

Every card shows named blocks instead of raw JSON; raw detail stays behind the
``json`` disclosure. ``human_block`` flattens nested details into labelled
fields with units, bounded depth and bounded text.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

MAX_CHARS = 2000
MAX_DEPTH = 4
MAX_LIST = 20

LABELS: dict[str, str] = {
    "agent_handling": "Agent handling",
    "agent_options": "Agent options",
    "agent_outcome": "Agent outcome",
    "agent_reason": "Agent reason",
    "agent_updates": "Agent updates",
    "attempt_count": "Attempts",
    "attempts": "Attempts",
    "boot_verdict": "Boot verdict",
    "boundary": "Owner boundary",
    "blast_radius": "Blast radius",
    "case": "Case",
    "case_state": "Case state",
    "changeset_sha": "Patch sha",
    "existing_paths_failed": "Why earlier paths failed",
    "iteration": "Iteration",
    "merge_commit": "Merge commit",
    "not_fixed": "Not fixed",
    "outcome": "Outcome",
    "patch_sha": "Patch sha",
    "resolver_case": "Resolver case",
    "review_model": "Review model",
    "root_cause": "Root cause",
    "symptom": "Symptom",
    "cost_usd": "Cost",
    "created_at": "Created",
    "decision_kind": "Decision kind",
    "decision_note": "Decision note",
    "error_class": "Error class",
    "estimate_h": "Estimate",
    "exception": "Exception",
    "external_access": "External access",
    "finished_at": "Finished",
    "footnote_md": "Footnotes",
    "gate_type": "Gate type",
    "hf_checkpoint": "HF checkpoint",
    "hosts": "Hosts",
    "image_digest": "Image digest",
    "item_id": "Item",
    "last_agent_update": "Last agent update",
    "last_error_sig": "Last error",
    "latest_receipt": "Latest receipt",
    "license_name": "License",
    "license_status": "License status",
    "log_path": "Log path",
    "measured": "Measured",
    "metrics_status": "Metrics status",
    "model_card_url": "Model card",
    "model_repo": "Model repo",
    "model_revision": "Revision",
    "model_title": "Model",
    "node_cost": "Nodes requested",
    "oom_verdict": "OOM verdict",
    "operator_instruction": "Operator instruction",
    "origin": "Origin",
    "priority_tier": "Tier",
    "pr_branch": "Branch",
    "pr_closed_at": "Closed",
    "pr_merged_at": "Merged",
    "pr_state": "PR state",
    "pr_title": "PR title",
    "pr_url": "PR",
    "quality": "Quality",
    "readme_row_md": "README row",
    "question": "Question",
    "rationale": "Rationale",
    "receipt_dir": "Receipt directory",
    "receipt_id": "Receipt",
    "recipe_path": "Recipe",
    "recommendation": "Recommendation",
    "recorded_h": "Recorded time",
    "recorded_usd": "Recorded cost",
    "remaining_budget_usd": "Remaining budget",
    "requires_owner_authority": "Requires owner authority",
    "resolved_at": "Resolved",
    "resolved_by": "Resolved by",
    "run_id": "Run",
    "signature": "Download authorization",
    "signature_detail": "Authorization detail",
    "source_urls": "Sources",
    "sparkrun_task_id": "Task",
    "stage": "Stage",
    "stage_run_id": "Stage run",
    "started_at": "Started",
    "state": "State",
    "status": "Status",
    "summary": "Summary",
    "support_class": "Class",
    "support_item_id": "Support item",
    "target_lane": "Lane",
    "throughput": "Throughput",
    "tier": "Tier",
    "tier_history": "Tier history",
    "tokens": "Tokens",
    "tokens_in": "Tokens in",
    "tokens_out": "Tokens out",
    "traceback": "Traceback",
    "track": "Track",
    "ttr_s": "Time to readiness",
    "waiting_reason": "Waiting reason",
    "weight": "Weight",
}

# key -> (prefix, suffix, decimals); decimals None keeps integers clean.
UNITS: dict[str, tuple[str, str, int | None]] = {
    "cost_usd": ("$", "", 2),
    "estimate_h": ("", "h", 2),
    "hours": ("", "h", 2),
    "max_cost_usd": ("$", "", 2),
    "recorded_h": ("", "h", 2),
    "recorded_usd": ("$", "", 2),
    "remaining_budget_usd": ("$", "", 2),
    "tokens": ("", " tokens", 0),
    "tokens_in": ("", " tokens", 0),
    "tokens_out": ("", " tokens", 0),
    "ttr_s": ("", "s", 2),
}

_TIME_KEYS = {
    "created_at",
    "finished_at",
    "last_agent_update",
    "pr_closed_at",
    "pr_merged_at",
    "requested_at",
    "resolved_at",
    "shipped_at",
    "started_at",
    "ts",
    "updated_at",
}


STAGE_WORDS = {
    "scout": "scout",
    "intake_new": "new candidate",
    "intake_repin": "pin refresh",
    "discovery": "discovery",
    "fit_assessment": "fit check",
    "pre_production": "pre-production",
    "performance_assessment": "performance test",
    "inclusion_assessment": "inclusion review",
    "asset_acquisition": "asset acquisition",
    "backlog": "backlog planning",
    "researching": "research",
    "authoring": "authoring",
    "verifying": "verification",
    "done": "done",
    "retired": "retired",
}
TRACK_WORDS = {
    "production": "production",
    "support": "technical support",
    "discovery": "discovery",
}
STATUS_WORDS = {
    "queued": "queued",
    "running": "running",
    "troubleshooting": "troubleshooting",
    "awaiting_approval": "waiting for approval",
    "blocked": "blocked",
    "parked": "paused",
    "done": "done",
    "retired": "retired",
}
KIND_WORDS = {
    "model": "model",
    "runtime": "runtime",
    "combo": "model plus runtime",
    "repin": "pin-refresh",
    "maintenance": "maintenance",
    "merge_pr": "PR merge",
    "asset": "asset acquisition",
}
GATE_WORDS = {
    "post_fit": "fit decision",
    "asset_acquisition": "asset acquisition",
    "license_unlock": "license approval",
    "failure_triage": "technical failure",
    "ship_or_retire": "ship-or-retire decision",
    "unknown_exception": "unexpected exception",
}


def _human_token(words: dict[str, str], value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    return words.get(text, text.replace("_", " "))


def human_stage(value: Any) -> str:
    return _human_token(STAGE_WORDS, value)


def human_track(value: Any) -> str:
    return _human_token(TRACK_WORDS, value)


def human_status(value: Any) -> str:
    return _human_token(STATUS_WORDS, value)


def human_kind(value: Any) -> str:
    return _human_token(KIND_WORDS, value)


def human_gate_type(value: Any) -> str:
    return _human_token(GATE_WORDS, value)


def label_for(key: str) -> str:
    """Human label for a payload key; unknown keys become a readable label."""
    known = LABELS.get(key)
    if known:
        return known
    text = str(key).replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else "Value"


def _number(value: Any, decimals: int | None) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if decimals == 0:
        return f"{int(round(number)):,}"
    return f"{number:,.{decimals}f}"


def scalar_value(label: str, key: str, value: Any) -> str:
    """Format a scalar with its unit; ISO times shrink to minutes."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        unit = UNITS.get(key)
        if unit is None:
            return f"{value:,}" if isinstance(value, int) else f"{value:g}"
        prefix, suffix, decimals = unit
        text = _number(value, decimals)
        if prefix != "$" and suffix in {"h", "s"} and "." in text:
            text = text.rstrip("0").rstrip(".")
        return f"{prefix}{text}{suffix}"
    text = str(value)
    if key in _TIME_KEYS or key.endswith("_at"):
        text = human_time(text)
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 1] + "…"
    return text


def human_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    candidate = text.replace("Z", "+00:00")
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M")


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _compact(value: Any, max_chars: int) -> str:
    try:
        text = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return text[: max_chars - 1] + "…" if len(text) > max_chars else text


def field(label: str, value: Any, *, href: str = "") -> dict[str, str]:
    """One card table row; href is only set for real links."""
    row = {"label": str(label), "value": str(value), "href": href}
    return row


def link_for(value: Any) -> str:
    text = str(value or "").strip()
    return text if text.startswith(("http://", "https://")) else ""


def _flatten(value: Any, path: list[str], depth: int, max_chars: int, skip: Iterable[str]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if not isinstance(value, dict):
        if not _empty(value):
            rows.append(field(" · ".join(path) or "Value", scalar_value(path[-1] if path else "", "", value)))
        return rows
    for key, item in value.items():
        if key in skip or _empty(item):
            continue
        label = label_for(str(key))
        full_label = " · ".join([*path, label]) if path else label
        if isinstance(item, dict):
            if depth <= 1:
                rows.append(field(full_label, _compact(item, max_chars)))
            else:
                rows.extend(_flatten(item, [*path, label], depth - 1, max_chars, skip))
            continue
        if isinstance(item, (list, tuple)):
            if all(not isinstance(entry, (dict, list, tuple)) for entry in item):
                text = ", ".join(scalar_value(label, str(key), entry) for entry in item[:MAX_LIST])
                if len(item) > MAX_LIST:
                    text += f" (+{len(item) - MAX_LIST} more)"
                rows.append(field(full_label, text))
                continue
            for index, entry in enumerate(item[:MAX_LIST], start=1):
                entry_label = f"{full_label} {index}"
                if isinstance(entry, dict):
                    if depth <= 1:
                        rows.append(field(entry_label, _compact(entry, max_chars)))
                    else:
                        rows.extend(_flatten(entry, [entry_label], depth - 1, max_chars, skip))
                else:
                    rows.append(field(entry_label, _compact(entry, max_chars)))
            if len(item) > MAX_LIST:
                rows.append(field(full_label, f"{len(item)} entries (first {MAX_LIST} shown)"))
            continue
        rows.append(field(full_label, scalar_value(full_label, str(key), item), href=link_for(item)))
    return rows


def human_block(
    payload: Any,
    *,
    depth: int = MAX_DEPTH,
    max_chars: int = MAX_CHARS,
    skip: Iterable[str] = (),
) -> list[dict[str, str]]:
    """Flatten a details payload into label/value rows, bounded depth and size."""
    return _flatten(payload, [], max(1, min(depth, MAX_DEPTH)), max_chars, set(skip))
