#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Post-readiness serving smoke for the Kimi-SuperExpert reference arm.

The recipe runs this hook inside the head container after readiness. It fail-closes the
boot unless the repaired launcher serves /v1/models, raw /v1/completions, and both basic
and tool-bearing /v1/chat/completions. One JSON line is appended to the harvested serve
log so the boot receipt records the exact status codes and token counts.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request


def _request_json(method: str, url: str, payload: dict | None, timeout: float):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        body = exc.read()
    except Exception as exc:  # transport failure is a smoke failure, not a traceback
        return 0, None, f"{type(exc).__name__}: {exc}"
    try:
        return status, json.loads(body.decode("utf-8", errors="replace")), ""
    except ValueError as exc:
        return status, None, f"invalid JSON: {exc}; body={body[:240]!r}"


def _chat_ok(status: int, parsed: dict | None, error: str) -> bool:
    if status != 200 or error or not isinstance(parsed, dict):
        return False
    choices = parsed.get("choices")
    return (
        parsed.get("object") == "chat.completion"
        and isinstance(choices, list)
        and bool(choices)
        and isinstance(choices[0], dict)
        and isinstance(choices[0].get("message"), dict)
    )


def run(base_url: str, timeout: float) -> dict:
    base = base_url.rstrip("/")
    checks: dict[str, dict] = {}
    ok = True

    status, parsed, error = _request_json("GET", base + "/v1/models", None, timeout)
    model_id = ""
    if status == 200 and not error and isinstance(parsed, dict):
        data = parsed.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            candidate = data[0].get("id")
            if isinstance(candidate, str):
                model_id = candidate
    models_ok = status == 200 and bool(model_id) and not error
    checks["models"] = {
        "ok": models_ok,
        "status": status,
        "served_id": model_id,
        "error": error,
    }
    ok = ok and models_ok

    completion_status = 0
    completion_tokens = 0
    completion_text = ""
    completion_error = ""
    if model_id:
        completion_status, parsed, completion_error = _request_json(
            "POST",
            base + "/v1/completions",
            {
                "model": model_id,
                "prompt": "ping",
                "max_tokens": 1,
                "temperature": 0,
            },
            timeout,
        )
        if completion_status == 200 and not completion_error and isinstance(parsed, dict):
            choices = parsed.get("choices")
            usage = parsed.get("usage")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                text = choices[0].get("text")
                if isinstance(text, str):
                    completion_text = text
            if isinstance(usage, dict):
                tokens = usage.get("completion_tokens")
                if isinstance(tokens, int):
                    completion_tokens = tokens
    completions_ok = (
        completion_status == 200
        and completion_tokens >= 1
        and not completion_error
    )
    checks["completions"] = {
        "ok": completions_ok,
        "status": completion_status,
        "completion_tokens": completion_tokens,
        "decoded_text_len": len(completion_text),
        "decoded_text_preview": completion_text[:80],
        "error": completion_error,
    }
    ok = ok and completions_ok

    basic_status, basic_parsed, basic_error = _request_json(
        "POST",
        base + "/v1/chat/completions",
        {
            "model": model_id or "kimi-superexpert",
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
            "temperature": 0,
        },
        timeout,
    )
    basic_ok = _chat_ok(basic_status, basic_parsed, basic_error)
    checks["chat_basic"] = {
        "ok": basic_ok,
        "status": basic_status,
        "error": basic_error,
    }
    ok = ok and basic_ok

    tool_status, tool_parsed, tool_error = _request_json(
        "POST",
        base + "/v1/chat/completions",
        {
            "model": model_id or "kimi-superexpert",
            "messages": [{"role": "user", "content": "Call ping_tool."}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "ping_tool",
                        "description": "Reply with a ping.",
                        "parameters": {
                            "type": "object",
                            "properties": {},
                        },
                    },
                }
            ],
            "tool_choice": "auto",
            "max_tokens": 1,
            "temperature": 0,
        },
        timeout,
    )
    tool_ok = _chat_ok(tool_status, tool_parsed, tool_error)
    checks["chat_tools"] = {
        "ok": tool_ok,
        "status": tool_status,
        "error": tool_error,
    }
    ok = ok and tool_ok

    return {"event": "serving_smoke", "ok": ok, "base_url": base, "checks": checks}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--log", default="/tmp/sparkrun_serve.log")
    parser.add_argument("--timeout", type=float, default=300.0)
    args = parser.parse_args()

    receipt = run(args.base_url, args.timeout)
    line = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
    print("[kimi-superexpert-ref] " + line, flush=True)
    try:
        with open(args.log, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        print(f"[kimi-superexpert-ref] could not append {args.log}: {exc}", file=sys.stderr)
        return 1
    return 0 if receipt["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
