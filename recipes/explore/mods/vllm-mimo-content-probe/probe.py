#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""vllm-mimo-content-probe -- does the live serve return real text?

Three support boots reported ``boot_verdict: healthy`` while every prompt
decoded the constant token ``lock`` to the token limit: the watchdog's readiness
request is ``max_tokens: 1`` and its body is never parsed, so a port that
answers 200 with one arbitrary token is indistinguishable from a healthy
serve.  This probe records what the serve actually generates:

  * ``/v1/completions``, ``The capital of France is``, temperature 0,
    max_tokens 64, run twice: the text must contain ``Paris`` with
    ``finish_reason: stop`` and both runs must be byte-identical;
  * ``/v1/chat/completions`` with ``chat_template_kwargs.enable_thinking``
    false and true, temperature 0: ``content``, ``reasoning_content``,
    ``completion_tokens`` and ``finish_reason`` are captured for each.

A reply is a repetition collapse when it is empty or one short unit repeated
four or more times (``locklocklock...``), which is the observed defect; normal
prose does not match.  The receipt is written even on a failure and stdout is
appended to ``/tmp/sparkrun_serve.log`` for the support boot harvest.

``--selftest`` exercises the collapse detector and the verdict mapping with no
network and no serve.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
FRANCE_PROMPT = "The capital of France is"
FRANCE_QUESTION = "What is the capital of France? Answer with one word."
COLLAPSE_RE = re.compile(r"^(.{1,16}?)\1{3,}$", re.S)


def collapsed(text: str) -> bool:
    """True when a reply is empty or a short unit repeated 4+ times."""
    stripped = (text or "").strip()
    return not stripped or bool(COLLAPSE_RE.match(stripped))


def _post(url: str, body: dict, timeout: float) -> dict:
    data = json.dumps(body).encode()
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def wait_for_models(base_url: str, timeout: float) -> tuple[str, list[str]]:
    """Block until /v1/models lists a model; return its id and every id."""
    deadline = time.monotonic() + timeout
    last_error = "no attempt"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(base_url + "/v1/models", timeout=15) as resp:
                payload = json.loads(resp.read().decode())
            ids = [str(m.get("id")) for m in payload.get("data", []) if m.get("id")]
            if ids:
                return ids[0], ids
        except Exception as exc:  # noqa: BLE001 - readiness probe records, never raises
            last_error = f"{type(exc).__name__}: {exc}"
        time.sleep(10)
    raise SystemExit(f"probe: {base_url} not ready within {timeout:.0f}s ({last_error})")


def completions_probe(base_url: str, model: str, max_tokens: int, timeout: float) -> dict:
    body = {
        "model": model,
        "prompt": FRANCE_PROMPT,
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    started = time.monotonic()
    response = _post(base_url + "/v1/completions", body, timeout)
    elapsed = round(time.monotonic() - started, 3)
    choice = (response.get("choices") or [{}])[0]
    usage = response.get("usage") or {}
    text = choice.get("text") or ""
    finish_reason = choice.get("finish_reason")
    return {
        "surface": "completions",
        "prompt": FRANCE_PROMPT,
        "text": text,
        "finish_reason": finish_reason,
        "completion_tokens": usage.get("completion_tokens"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "elapsed_s": elapsed,
        "ok": "paris" in text.lower()
        and finish_reason == "stop"
        and not collapsed(text),
    }


def chat_probe(
    base_url: str,
    model: str,
    thinking: bool,
    max_tokens: int,
    timeout: float,
) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": FRANCE_QUESTION}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": thinking},
    }
    started = time.monotonic()
    response = _post(base_url + "/v1/chat/completions", body, timeout)
    elapsed = round(time.monotonic() - started, 3)
    choice = (response.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = response.get("usage") or {}
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
    finish_reason = choice.get("finish_reason")
    surface = "chat_thinking_on" if thinking else "chat_thinking_off"
    # Thinking off is the decisive surface: it must answer in `content`.
    # Thinking on may still be inside `reasoning_content` when the budget ends,
    # so a non-empty, non-collapsed reasoning field is a pass there.
    if thinking:
        ok = not collapsed(reasoning) or (
            bool(content.strip()) and not collapsed(content)
        )
    else:
        ok = bool(content.strip()) and "paris" in content.lower() and not collapsed(
            content
        )
    return {
        "surface": surface,
        "enable_thinking": thinking,
        "prompt": FRANCE_QUESTION,
        "content": content,
        "reasoning_content": reasoning,
        "finish_reason": finish_reason,
        "completion_tokens": usage.get("completion_tokens"),
        "prompt_tokens": usage.get("prompt_tokens"),
        "elapsed_s": elapsed,
        "ok": ok,
    }


def probe_error(surface: str, exc: Exception) -> dict:
    return {
        "surface": surface,
        "ok": False,
        "error": f"{type(exc).__name__}: {exc}",
    }


def compute_verdict(probes: list[dict]) -> dict:
    raw = [p for p in probes if p.get("surface") == "completions"]
    deterministic = (
        len(raw) == 2
        and "text" in raw[0]
        and "text" in raw[1]
        and raw[0]["text"] == raw[1]["text"]
    )
    acceptance = {
        "completions_paris_stop": all(p.get("ok") for p in raw) and len(raw) == 2,
        "completions_deterministic": deterministic,
        "chat_thinking_off_content": all(
            p.get("ok") for p in probes if p.get("surface") == "chat_thinking_off"
        ),
        "chat_thinking_on_non_collapsed": all(
            p.get("ok") for p in probes if p.get("surface") == "chat_thinking_on"
        ),
    }
    return {
        "acceptance": acceptance,
        "verdict": "pass" if all(acceptance.values()) else "fail",
    }


def write_receipt(outdir: str, receipt: dict) -> str:
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, "receipt.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(receipt, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return path


def selftest() -> int:
    cases = {
        "": True,
        "   ": True,
        "lock" * 16: True,
        "," * 64: True,
        "\n\n": True,
        "Paris": False,
        " Paris.": False,
        "The capital of France is Paris.": False,
        "The capital of France is Paris.\nIt is the largest city.": False,
    }
    for text, expected in cases.items():
        got = collapsed(text)
        if got != expected:
            print(f"selftest: collapsed({text!r}) = {got}, expected {expected}")
            return 1

    good = [
        {"surface": "completions", "text": " Paris.", "ok": True},
        {"surface": "completions", "text": " Paris.", "ok": True},
        {"surface": "chat_thinking_off", "content": "Paris", "ok": True},
        {"surface": "chat_thinking_on", "reasoning_content": "France.", "ok": True},
    ]
    if compute_verdict(good)["verdict"] != "pass":
        print("selftest: healthy synthetic probes did not pass")
        return 1

    looping = [
        {"surface": "completions", "text": "lock" * 16, "ok": False},
        {"surface": "completions", "text": "lock" * 16, "ok": False},
        {"surface": "chat_thinking_off", "content": "lock" * 16, "ok": False},
        {"surface": "chat_thinking_on", "reasoning_content": "lock" * 16, "ok": False},
    ]
    if compute_verdict(looping)["verdict"] != "fail":
        print("selftest: collapse synthetic probes did not fail")
        return 1

    drifting = [
        {"surface": "completions", "text": " Paris.", "ok": True},
        {"surface": "completions", "text": " Lyon.", "ok": True},
        {"surface": "chat_thinking_off", "content": "Paris", "ok": True},
        {"surface": "chat_thinking_on", "reasoning_content": "France.", "ok": True},
    ]
    if compute_verdict(drifting)["acceptance"]["completions_deterministic"]:
        print("selftest: differing completions reported deterministic")
        return 1

    print("selftest: ok")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--outdir", default="/tmp/vllm-mimo-content-probe")
    parser.add_argument("--wait-for-ready", type=float, default=3600.0)
    parser.add_argument("--request-timeout", type=float, default=600.0)
    parser.add_argument("--completions-max-tokens", type=int, default=64)
    parser.add_argument("--chat-max-tokens", type=int, default=64)
    parser.add_argument("--thinking-max-tokens", type=int, default=512)
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()

    if args.selftest:
        return selftest()

    base_url = args.base_url.rstrip("/")
    model, model_ids = wait_for_models(base_url, args.wait_for_ready)
    print(f"vllm-mimo-content-probe: serving {model!r} (models={model_ids})", flush=True)

    probes: list[dict] = []
    steps = (
        ("completions#1", lambda: completions_probe(
            base_url, model, args.completions_max_tokens, args.request_timeout)),
        ("completions#2", lambda: completions_probe(
            base_url, model, args.completions_max_tokens, args.request_timeout)),
        ("chat_thinking_off", lambda: chat_probe(
            base_url, model, False, args.chat_max_tokens, args.request_timeout)),
        ("chat_thinking_on", lambda: chat_probe(
            base_url, model, True, args.thinking_max_tokens, args.request_timeout)),
    )
    for label, run in steps:
        try:
            probe = run()
        except Exception as exc:  # noqa: BLE001 - a failed probe is evidence
            probe = probe_error(label, exc)
        probes.append(probe)
        print(
            f"vllm-mimo-content-probe: {label} ok={probe.get('ok')} "
            f"finish_reason={probe.get('finish_reason')!r} "
            f"completion_tokens={probe.get('completion_tokens')!r}",
            flush=True,
        )
        print(f"  {json.dumps(probe, sort_keys=True)}", flush=True)
        # The support boot harvest holds the workload only briefly after
        # readiness, so leave a partial receipt after every probe.
        write_receipt(
            args.outdir,
            {
                "schema": 1,
                "base_url": base_url,
                "model": model,
                "model_ids": model_ids,
                "probes": probes,
                "verdict": "incomplete",
            },
        )

    verdict = compute_verdict(probes)
    receipt = {
        "schema": 1,
        "base_url": base_url,
        "model": model,
        "model_ids": model_ids,
        "probes": probes,
        **verdict,
    }
    path = write_receipt(args.outdir, receipt)
    print(f"vllm-mimo-content-probe: receipt {path}", flush=True)
    print(f"vllm-mimo-content-probe: VERDICT {verdict['verdict'].upper()}", flush=True)
    print(json.dumps(receipt, indent=2, sort_keys=True), flush=True)
    return 0 if verdict["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
