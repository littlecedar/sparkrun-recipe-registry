# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render one ``omp --mode=json`` stream line for the repo-side log viewer.

Extracted from the legacy ``autofactory.omp_runner`` so ``tools/run-log-view.py``
does not import the retiring autofactory package.
"""

from __future__ import annotations

import json
from typing import Any

# One rendered stream line is capped here; the marker names the bytes it lost.  Kept
# under the TUI's own 2000-char clip so the marker survives to the pane.
PROGRESS_LINE_CHARS = 1200

# Events whose payload the next event repeats (stream deltas, the whole message list
# at run end, the final answer already carried by its message_end).  Rendering them
# would duplicate the transcript; every other kind is rendered, unknown ones included.
_STRUCTURAL_EVENTS = frozenset(
    {
        "session",
        "agent_start",
        "agent_end",
        "agent_pause",
        "turn_start",
        "message_start",
        "message_update",
        "tool_execution_update",
        "tool_stream_update",
        "result",
        "final",
    }
)


def _cap_line(text: str) -> str:
    """One control-free line, capped with an explicit byte-count marker."""
    clean = "".join(ch if ch.isprintable() or ch.isspace() else " " for ch in str(text))
    flat = " ".join(clean.split())
    if len(flat) <= PROGRESS_LINE_CHARS:
        return flat
    dropped = len(flat[PROGRESS_LINE_CHARS:].encode("utf-8"))
    return f"{flat[:PROGRESS_LINE_CHARS]} [truncated {dropped} bytes]"


def _content_text(content: Any) -> str:
    """Assistant text carried by a string or a list of ``text``/``output_text`` blocks."""
    if isinstance(content, str):
        return content if content.strip() else ""
    if isinstance(content, list):
        joined = "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") in {"text", "output_text"}
        )
        return joined if joined.strip() else ""
    return ""


def _event_text(ev: dict[str, Any]) -> str:
    """Extract assistant text (string or content blocks) from one ``omp`` JSON event."""
    if isinstance(ev.get("text"), str) and ev["text"].strip():
        return ev["text"]
    text = _content_text(ev.get("content"))
    if text:
        return text
    msg = ev.get("message")
    if isinstance(msg, dict):
        if isinstance(msg.get("text"), str) and msg["text"].strip():
            return msg["text"]
        return _content_text(msg.get("content"))
    return ""


def _event_blocks(ev: dict[str, Any]) -> list[tuple[str, str]]:
    """(kind, text) for each assistant ``text``/``thinking`` block of one event."""
    msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
    content = msg.get("content")
    if isinstance(content, str):
        return [("assistant", content)] if content.strip() else []
    if not isinstance(content, list):
        return []
    blocks: list[tuple[str, str]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        block_type = str(part.get("type") or "")
        if block_type in {"text", "output_text"}:
            text = str(part.get("text") or "")
            kind = "assistant"
        elif block_type in {"thinking", "reasoning"}:
            text = str(part.get("thinking") or part.get("text") or "")
            kind = "thinking"
        else:
            continue  # tool calls are rendered by their own tool_execution_* events
        if text.strip():
            blocks.append((kind, text))
    return blocks


def _tool_result_text(result: Any) -> str:
    """The text a tool returned: its content blocks, else its details, else its JSON."""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        text = _content_text(result.get("content"))
        if text:
            return text
        details = result.get("details")
        if isinstance(details, str):
            return details
        if details is not None:
            return json.dumps(details, sort_keys=True, default=str)
        return json.dumps(result, sort_keys=True, default=str)
    return "" if result is None else str(result)


def _usage_totals(usage: dict[str, Any]) -> tuple[int, int, float]:
    """(input, output, cost_usd) from one omp usage block, flat or nested."""
    cost = usage.get("cost") if isinstance(usage.get("cost"), dict) else {}
    tokens_in = usage.get("input_tokens", usage.get("input"))
    tokens_out = usage.get("output_tokens", usage.get("output"))
    total = cost.get("total", usage.get("cost_usd"))
    return (
        tokens_in if isinstance(tokens_in, int) else 0,
        tokens_out if isinstance(tokens_out, int) else 0,
        float(total) if isinstance(total, (int, float)) else 0.0,
    )


def render_omp_event(raw_line: str) -> list[tuple[str, str]] | None:
    """``(kind, rendered line)`` for one ``omp --mode=json`` stream line.

    ``None`` only for the structural events whose payload the next event repeats.
    Everything else is rendered with its kind: assistant text, thinking (marked),
    tool calls, tool results and errors, per-turn usage, session notices, runner
    boundaries, and the child's stderr (merged into this stream) and any unknown
    event type with its raw payload.
    """
    stripped = raw_line.strip()
    if not stripped:
        return None
    if stripped.startswith("#"):
        return [("runner", f"runner: {_cap_line(stripped.lstrip('# ').strip())}")]
    try:
        ev = json.loads(stripped)
    except ValueError:
        ev = None
    if not isinstance(ev, dict):
        return [("stderr", f"stderr: {_cap_line(stripped)}")]
    ev_type = str(ev.get("type") or "").strip()
    lowered = ev_type.lower()
    if not ev_type:
        return [("event", f"event: {_cap_line(stripped)}")]
    if lowered in _STRUCTURAL_EVENTS:
        return None

    if lowered in {"message_end", "assistant_message", "message"}:
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
        role = str(msg.get("role") or ev.get("role") or "")
        # User messages in this stream are the stage prompt; tool results have
        # their own tool_execution_end event.
        if role not in ("", "assistant"):
            return None
        blocks = _event_blocks(msg)
        if not blocks:
            flat = _event_text(ev)
            blocks = [("assistant", flat)] if flat.strip() else []
        return [(kind, f"{kind}: {_cap_line(text)}") for kind, text in blocks] or None

    if lowered == "tool_execution_start":
        tool = str(ev.get("toolName") or ev.get("tool_name") or "tool")
        args = ev.get("args") if isinstance(ev.get("args"), dict) else {}
        detail = str(ev.get("intent") or args.get("command") or args.get("path") or "")
        return [("tool", f"tool: {_cap_line(f'{tool} {detail}'.rstrip())}")]

    if lowered == "tool_execution_end":
        tool = str(ev.get("toolName") or ev.get("tool_name") or "tool")
        text = _tool_result_text(ev.get("result"))
        if not text.strip():
            return None
        kind = "error" if ev.get("isError") else "result"
        suffix = " failed:" if ev.get("isError") else ""
        return [(kind, f"{kind}: {tool}{suffix} {_cap_line(text)}")]

    if lowered == "notice":
        level = str(ev.get("level") or "info")
        return [("notice", f"notice: {level}: {_cap_line(ev.get('message') or '')}")]

    if lowered == "turn_end":
        usage = ev.get("usage")
        message = ev.get("message")
        if not isinstance(usage, dict) and isinstance(message, dict):
            usage = message.get("usage")
        if not isinstance(usage, dict):
            return None
        tokens_in, tokens_out, cost_usd = _usage_totals(usage)
        return [
            (
                "usage",
                f"usage: tokens in={tokens_in} out={tokens_out} cost=${cost_usd:.6f}",
            )
        ]

    if "error" in lowered or isinstance(ev.get("error"), str):
        detail = ev.get("error") or ev.get("message") or ev_type
        return [("error", f"error: {_cap_line(detail)}")]

    payload = json.dumps(ev, sort_keys=True, default=str)
    return [(f"event:{ev_type}", f"event:{ev_type}: {_cap_line(payload)}")]
