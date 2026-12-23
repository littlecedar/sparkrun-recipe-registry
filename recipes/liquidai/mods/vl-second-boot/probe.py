#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Self-contained LFM3 VL second-boot acceptance and cost probe.

The factory stages this file with the lane-local mod, so it deliberately uses
only the Python standard library and carries its own synthetic PNG generator.
It records measurements and a baseline comparison; it does not decide promotion
or retirement on its own.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from pathlib import Path
from typing import Any

BASELINE = {
    "image_tokens": 258,
    "image_prefill_t_s": 1546.67,
    "text_prefill_t_s": 767.39,
    "image_decode_t_s": 144.35,
    "text_decode_t_s": 143.48,
    "footprint_gib": 0.87,
}
_LOG_PATTERNS = {
    "model_size_mib": re.compile(r"print_info: model size\s*=\s*([\d.]+) MiB"),
    "kv_self_mib": re.compile(r"print_info: KV self size\s*=\s*([\d.]+) MiB"),
    "model_buffer_mib": re.compile(r"model buffer size\s*=\s*([\d.]+) MiB"),
    "load_seconds": re.compile(r"load time\s*=\s*([\d.]+) ms"),
}


def _chunk(tag: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + tag + data + struct.pack(
        ">I", zlib.crc32(tag + data) & 0xFFFFFFFF
    )


def solid_png_b64(width: int = 512, height: int = 512, rgb: tuple[int, int, int] = (32, 96, 160)) -> str:
    """Return the same flat RGB fixture shape used by the original VL probe."""
    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    png = b"\x89PNG\r\n\x1a\n"
    png += _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    png += _chunk(b"IDAT", zlib.compress(raw, 9))
    png += _chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")


def _request(url: str, body: dict[str, Any] | None = None, timeout: float = 600.0) -> tuple[int, Any, float]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.load(response), time.monotonic() - started
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace"), time.monotonic() - started
    except (urllib.error.URLError, OSError) as exc:
        return 0, f"{type(exc).__name__}: {exc}", time.monotonic() - started


def _cell(status: int, payload: Any, wall: float) -> dict[str, Any]:
    cell: dict[str, Any] = {"status": status, "wall_s": round(wall, 3)}
    if status != 200 or not isinstance(payload, dict):
        cell["problem"] = str(payload)
        return cell
    message: dict[str, Any] = {}
    choices = payload.get("choices") or []
    finish = None
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        finish = choices[0].get("finish_reason")
    reply = (message.get("content") or "").strip()
    reasoning = (message.get("reasoning_content") or message.get("reasoning") or "").strip()
    cell.update({"reply": reply, "reply_chars": len(reply), "finish_reason": finish})
    if reasoning:
        cell["reasoning_chars"] = len(reasoning)
    usage = payload.get("usage") or {}
    timings = payload.get("timings") or {}
    for source, target in (("prompt_tokens", "prompt_tokens"), ("completion_tokens", "completion_tokens")):
        if isinstance(usage.get(source), int):
            cell[target] = usage[source]
    for source, target in (
        ("prompt_per_second", "pp_t_s"),
        ("predicted_per_second", "tg_t_s"),
        ("prompt_n", "prompt_n"),
        ("predicted_n", "predicted_n"),
    ):
        if isinstance(timings.get(source), (int, float)):
            cell[target] = round(float(timings[source]), 2)
    if not reply and reasoning:
        cell["warning"] = "content empty; reasoning consumed the answer budget"
    elif not reply:
        cell["problem"] = "empty reply and no reasoning"
    return cell


def _footprint(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"status": "not_provided"}
    text = path.read_text(errors="replace")
    out: dict[str, Any] = {"status": "parsed", "source": str(path)}
    for name, pattern in _LOG_PATTERNS.items():
        found = pattern.findall(text)
        if found:
            value = float(found[-1])
            out[name] = round(value / 1000.0, 3) if name == "load_seconds" else value
    if "model_size_mib" in out:
        out["model_size_gib"] = round(out["model_size_mib"] / 1024.0, 3)
    if len(out) == 2:
        out["status"] = "no_memory_lines"
    return out


def _body(model: str, prompt: str, image_b64: str | None) -> dict[str, Any]:
    content: list[dict[str, Any]] = []
    if image_b64 is not None:
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + image_b64}})
    content.append({"type": "text", "text": prompt})
    return {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        "max_tokens": 512,
        "cache_prompt": False,
    }


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None


def measure(args: argparse.Namespace) -> dict[str, Any]:
    base = args.base_url.rstrip("/")
    model = args.model
    if model == "auto":
        status, payload, _ = _request(base + "/v1/models")
        if status == 200 and isinstance(payload, dict):
            try:
                model = payload["data"][0]["id"]
            except (KeyError, IndexError, TypeError):
                model = ""
        else:
            model = ""
    if not model:
        raise RuntimeError("/v1/models did not provide a served model id")

    _, props_payload, _ = _request(base + "/props")
    props = props_payload if isinstance(props_payload, dict) else {}
    image_b64 = solid_png_b64()
    cells: dict[str, Any] = {}
    for name, image in (("image", True), ("text", False)):
        status, payload, wall = _request(base + "/v1/chat/completions", _body(model, args.prompt, image_b64 if image else None))
        cells[name] = _cell(status, payload, wall)

    image_cell, text_cell = cells["image"], cells["text"]
    image_tokens = None
    if isinstance(image_cell.get("prompt_tokens"), int) and isinstance(text_cell.get("prompt_tokens"), int):
        image_tokens = image_cell["prompt_tokens"] - text_cell["prompt_tokens"]
    n_ctx = props.get("n_ctx")
    if not isinstance(n_ctx, int):
        generation = props.get("default_generation_settings") or {}
        n_ctx = generation.get("n_ctx") if isinstance(generation, dict) else None
    image_context_share = round(image_tokens / n_ctx, 4) if image_tokens is not None and isinstance(n_ctx, int) and n_ctx > 0 else None
    images_that_fit = max(n_ctx // image_tokens, 0) if image_tokens and isinstance(n_ctx, int) and n_ctx > 0 else None
    prefill_cost = None
    if _number(image_cell.get("pp_t_s")) and _number(text_cell.get("pp_t_s")):
        prefill_cost = round(text_cell["pp_t_s"] / image_cell["pp_t_s"], 3)
    decode_delta = None
    if _number(image_cell.get("tg_t_s")) is not None and _number(text_cell.get("tg_t_s")) is not None:
        decode_delta = round(image_cell["tg_t_s"] - text_cell["tg_t_s"], 3)

    footprint = _footprint(Path(args.serve_log) if args.serve_log else None)
    current = {
        "image_tokens": image_tokens,
        "image_prefill_t_s": image_cell.get("pp_t_s"),
        "text_prefill_t_s": text_cell.get("pp_t_s"),
        "image_decode_t_s": image_cell.get("tg_t_s"),
        "text_decode_t_s": text_cell.get("tg_t_s"),
        "footprint_gib": footprint.get("model_size_gib"),
    }
    deltas: dict[str, float] = {}
    for key, baseline_value in BASELINE.items():
        value = _number(current.get(key))
        if value is not None:
            deltas[key] = round(value - float(baseline_value), 3)
    text_reply = str(text_cell.get("reply") or "")
    no_image_control = {
        "image_attached": False,
        "reply": text_reply,
        "non_blank": bool(text_reply),
        "reports_no_image": bool(re.search(r"no image|don'?t see an image|without an image|no picture", text_reply, re.I)),
    }
    failures: list[str] = []
    warnings: list[str] = []
    for name, cell in cells.items():
        if cell.get("status") != 200 or cell.get("problem") == "empty reply and no reasoning":
            failures.append(f"{name}: {cell.get('problem') or 'request failed'}")
        if cell.get("warning"):
            warnings.append(f"{name}: {cell['warning']}")
    if image_tokens is None or image_tokens <= 0:
        failures.append("image token cost was not measured")
    acceptance = {
        "image_reply_non_blank": bool(image_cell.get("reply")),
        "text_reply_non_blank": bool(text_reply),
        "image_tokenised": image_tokens is not None and image_tokens > 0,
        "no_image_control": no_image_control,
    }
    return {
        "model": model,
        "fixture": "synthetic 512x512 RGB (32, 96, 160)",
        "props": props,
        "cells": cells,
        "image_tokens": image_tokens,
        "image_context_share": image_context_share,
        "images_that_fit": images_that_fit,
        "prefill_cost": prefill_cost,
        "decode_delta": decode_delta,
        "footprint": footprint,
        "no_image_control": no_image_control,
        "acceptance": acceptance,
        "baseline_comparison": {
            "baseline_date": "2026-11-07",
            "baseline": BASELINE,
            "current": current,
            "delta": deltas,
            "image_tokens_match": image_tokens == BASELINE["image_tokens"] if image_tokens is not None else None,
            "note": "Deltas are measurements, not a pass/fail judgment; footprint_gib is the serve-log model-size cell.",
        },
        "failures": failures,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", default="auto")
    parser.add_argument("--prompt", default="Describe this image in one sentence.")
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--serve-log")
    parser.add_argument("--json", required=True)
    parser.add_argument("--recipe-path", default="")
    parser.add_argument("--model-revision", default="")
    parser.add_argument("--container-name", default="")
    parser.add_argument("--task-id", default="")
    parser.add_argument("--image-ref", default="")
    args = parser.parse_args(argv)
    # The request body uses the probe's fixed budget; retain the CLI spelling for
    # parity with tools/vl-arm-probe.py while rejecting a different instrument.
    if args.max_tokens != 512:
        parser.error("this second-boot probe requires --max-tokens 512")

    result: dict[str, Any] = {
        "kind": "vl-second-boot",
        "recipe_path": args.recipe_path,
        "model_revision": args.model_revision,
        "container_name": args.container_name,
        "task_id": args.task_id,
        "image_ref": args.image_ref,
        "prompt": args.prompt,
        "max_tokens": args.max_tokens,
        "decision": "pending",
    }
    try:
        result.update(measure(args))
    except Exception as exc:  # preserve a useful failed receipt for verification
        result["failures"] = [f"{type(exc).__name__}: {exc}"]
        result.setdefault("cells", {})
        result.setdefault("acceptance", {})
        result.setdefault("baseline_comparison", {"baseline": BASELINE, "current": {}, "delta": {}})
    result["verdict"] = "ok" if not result.get("failures") else "failed"
    # Failed probes and successful probes both need review; neither is an
    # automatic promotion or retirement decision.
    result["next_action"] = "promotion_assessment" if result["verdict"] == "ok" and result.get("acceptance", {}).get("image_reply_non_blank") and result.get("acceptance", {}).get("no_image_control", {}).get("reports_no_image") else "repair_and_repeat_probe"
    destination = Path(args.json)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({
        "verdict": result["verdict"],
        "image_tokens": result.get("image_tokens"),
        "image_reply": result.get("cells", {}).get("image", {}).get("reply", ""),
        "text_reply": result.get("cells", {}).get("text", {}).get("reply", ""),
        "failures": result.get("failures", []),
        "next_action": result["next_action"],
    }, indent=1))
    return 0 if result["verdict"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
