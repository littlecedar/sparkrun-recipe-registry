#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""OpenAI-compatible reference serve for black-forest-labs/flung-8b.

Why this exists
---------------
FLUNG 8B is a language-flow model: it samples text NON-AUTOREGRESSIVELY in
128-token blocks with the flow-matching sampler in the checkpoint's own
`modeling_flung.py`, reached through `auto_map` under `trust_remote_code`. That
is not a paged-attention autoregressive graph, so no pinned engine loads it:
vLLM and SGLang resolve `architectures: [FlungModel]` against their own
registries and fail, and upstream llama.cpp has no `flung` architecture (the
only named alternative is a third-party patch, and this repo ships no GGUF).
The one loader that builds it is transformers' `trust_remote_code` path, so
this arm is a REFERENCE probe: one request at a time, greedy, no batching and
no paged KV. Every number it produces is a correctness probe.

The generation contract is the checkpoint's `FlungModel.generate_chat()`, not
`transformers.generate`: the flow sampler owns the block loop, and this server
forwards `max_new_tokens` / block size only when that method's signature
accepts them.

Endpoints: GET /health, GET /v1/models, POST /v1/chat/completions
(non-streaming and SSE). Streaming exists because the measurement harness
(llama-benchy) streams and times decode from content-chunk arrivals: each
complete 128-token sampler block is emitted as content deltas the moment it
lands, carrying `token_ids`, so a client sees real decode cadence instead of
one final chunk. TTFT is still the first block's latency, not a first token.
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import threading
import time
from typing import Any

import torch
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from transformers import AutoModel, AutoTokenizer

TAG = "[flung-8b-ref]"
_LOCK = threading.Lock()
_STATE: dict[str, Any] = {}


def _pick(result: Any) -> tuple[str, str | None, dict[str, Any]]:
    """Normalize a `generate_chat` return into (text, reasoning, metadata)."""
    if isinstance(result, str):
        return result, None, {}
    if isinstance(result, tuple) and result:
        text, reasoning, meta = _pick(result[0])
        for extra in result[1:]:
            if isinstance(extra, dict):
                meta = {**meta, **extra}
        return text, reasoning, meta
    if isinstance(result, dict):
        text = result.get("content") or result.get("text") or result.get("response") or ""
        reasoning = result.get("reasoning_content") or result.get("reasoning")
        meta = {k: result[k] for k in ("usage", "finish_reason") if k in result}
        return str(text), (str(reasoning) if reasoning else None), meta
    return str(result), None, {}


def _render_prompt(tokenizer: Any, messages: list[dict[str, Any]]) -> str:
    try:
        return tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
    except Exception:
        # A template is not guaranteed to ship; count the text itself rather than
        # refusing the probe over a formatting detail.
        return "\n".join(str(m.get("content", "")) for m in messages)


def _fit_context(
    tokenizer: Any, messages: list[dict[str, Any]], room: int
) -> tuple[list[dict[str, Any]], int]:
    """Drop oldest turns until the rendered prompt fits `room` tokens."""
    msgs = list(messages)
    while True:
        ids = tokenizer(_render_prompt(tokenizer, msgs), add_special_tokens=False)[
            "input_ids"
        ]
        if len(ids) <= room:
            return msgs, len(ids)
        if len(msgs) <= 1:
            raise HTTPException(
                status_code=400,
                detail=f"prompt is {len(ids)} tokens, above this serve's {room}-token cap",
            )
        msgs.pop(1 if msgs[0].get("role") == "system" else 0)


def _generate(
    model: Any,
    tokenizer: Any,
    messages: list[dict[str, Any]],
    max_new_tokens: int,
    block_size: int,
) -> Any:
    if not hasattr(model, "generate_chat"):
        raise HTTPException(
            status_code=503,
            detail=(
                "the checkpoint's auto_map exposes no generate_chat(); FLUNG's flow "
                "sampler has no transformers.generate path (see the mod README)"
            ),
        )
    # Only forward the one knob this serve owns. The sampler's own
    # generation_defaults (steps 64, temperature 0.3, top_p 0.9, seed 1973,
    # stable_stop 4) and block_size are fixed in the checkpoint: generate()
    # raises ValueError for any key outside OVERRIDABLE, and block_size is not
    # one of them (measured on run-03eca8dbf3e4).
    candidates = {
        "max_new_tokens": max_new_tokens,
    }
    params = inspect.signature(model.generate_chat).parameters
    var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs = {k: v for k, v in candidates.items() if var_kw or k in params}
    # The checkpoint's signature is generate_chat(self, messages, tokenizer, **overrides).
    return model.generate_chat(messages, tokenizer, **kwargs)


def _stream_tokens(
    model: Any,
    tokenizer: Any,
    messages: list[dict[str, Any]],
    max_new_tokens: int,
    block_size: int,
) -> Any:
    """Yield (text_piece, [token_id]) as the sampler finishes each token.

    The checkpoint decodes a reply in 128-token blocks and `generate()` returns
    only when the whole reply is done. Recording the module-level `sample_block`
    lets this serve emit a block's tokens the moment that block lands, so a
    streaming client times decode from content-chunk arrivals instead of seeing
    one final chunk. Tokens of one block share an arrival time because they
    really do become available together: the decode window a client derives is
    block-to-block. If the checkpoint stops exposing that hook the finished
    answer is still streamed token by token, but decode timing stays at zero.
    """
    module = sys.modules.get(str(getattr(type(model), "__module__", "")))
    original = getattr(module, "sample_block", None) if module is not None else None
    if not callable(original):
        text, _reasoning, _meta = _pick(
            _generate(model, tokenizer, messages, max_new_tokens, block_size)
        )
        ids = tokenizer(text, add_special_tokens=False)["input_ids"]
        yield from _token_deltas(tokenizer, ids, [])
        return

    blocks: list[list[int]] = []
    state: dict[str, Any] = {"done": False, "error": None}

    def recording(*args: Any, **kwargs: Any) -> Any:
        ids, forwards = original(*args, **kwargs)
        blocks.append(ids[0].tolist())
        return ids, forwards

    def work() -> None:
        try:
            with torch.inference_mode():
                _generate(model, tokenizer, messages, max_new_tokens, block_size)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the stream
            state["error"] = exc
        finally:
            module.sample_block = original
            state["done"] = True

    module.sample_block = recording
    threading.Thread(target=work, daemon=True).start()
    seen: list[int] = []
    while True:
        while blocks:
            yield from _token_deltas(tokenizer, blocks.pop(0), seen)
        if state["done"]:
            if state["error"] is not None:
                # Already streaming: a failed generation truncates the answer,
                # it cannot become a 500 (the client sees a short reply).
                raise state["error"]
            return
        time.sleep(0.02)


def _token_deltas(tokenizer: Any, ids: list[int], seen: list[int]) -> Any:
    """Decoded id run -> one (text_piece, [token_id]) delta per token.

    Decoding the cumulative prefix and emitting the difference keeps the
    concatenated text identical to a single whole-answer decode, including
    tokens that only form a character once the next one completes a multi-byte
    sequence.
    """
    text = tokenizer.decode(seen, skip_special_tokens=True)
    for token_id in ids:
        seen.append(token_id)
        grown = tokenizer.decode(seen, skip_special_tokens=True)
        yield grown[len(text):], [token_id]
        text = grown


def load(
    model_path: str,
    served_name: str | None,
    context_length: int,
    trust_remote_code: bool,
    revision: str | None = None,
) -> None:
    print(
        f"{TAG} loading {model_path} (trust_remote_code={trust_remote_code}, bf16, reference route)",
        flush=True,
    )
    # The pin is load-bearing: sparkrun downloads by commit SHA (no refs/ entry)
    # and the container is offline, so a bare repo id resolves to nothing.
    tokenizer = AutoTokenizer.from_pretrained(
        model_path, revision=revision, trust_remote_code=trust_remote_code
    )
    model = AutoModel.from_pretrained(
        model_path,
        revision=revision,
        trust_remote_code=trust_remote_code,
        dtype=torch.bfloat16,
        device_map={"": "cuda"},
    ).eval()
    _STATE.update(
        tokenizer=tokenizer,
        model=model,
        name=served_name or "black-forest-labs/flung-8b",
        context_length=context_length,
    )
    print(f"{TAG} ready: {_STATE['name']} (context cap {context_length})", flush=True)


def build(block_size: int) -> FastAPI:
    app = FastAPI()
    _STATE["block_size"] = block_size

    @app.get("/health")
    def health():
        return {"status": "ok" if _STATE.get("model") is not None else "loading"}

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": _STATE.get("name", ""), "object": "model"}]}

    def _prepare(body: dict[str, Any]) -> tuple[Any, Any, list[dict[str, Any]], int, int]:
        messages = body.get("messages") or []
        if not messages:
            raise HTTPException(status_code=400, detail="messages is required")
        tok, model = _STATE["tokenizer"], _STATE["model"]
        max_new = int(body.get("max_tokens") or body.get("max_completion_tokens") or 2048)
        room = max(1, int(_STATE["context_length"]) - max_new)
        trimmed, prompt_tokens = _fit_context(tok, messages, room)
        return model, tok, trimmed, prompt_tokens, max_new

    def _complete(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
        model, tok, trimmed, prompt_tokens, max_new = _prepare(body)
        with _LOCK, torch.inference_mode():
            result = _generate(
                model, tok, trimmed, max_new, int(body.get("block_size") or _STATE["block_size"])
            )
        text, reasoning, meta = _pick(result)
        message: dict[str, Any] = {"role": "assistant", "content": text}
        if reasoning:
            message["reasoning_content"] = reasoning
        usage = meta.get("usage")
        if not isinstance(usage, dict):
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": len(
                    tok(text, add_special_tokens=False)["input_ids"]
                ),
            }
        return message, usage, str(meta.get("finish_reason") or "stop")

    def _sse(payload: dict[str, Any]) -> str:
        return "data: " + json.dumps(payload) + "\n\n"

    @app.post("/v1/chat/completions")
    def chat(body: dict[str, Any]):
        base = {"id": "chatcmpl-ref", "object": "chat.completion.chunk",
                "created": 0, "model": _STATE["name"]}
        if not body.get("stream"):
            message, usage, finish = _complete(body)
            return {
                "id": "chatcmpl-ref",
                "object": "chat.completion",
                "created": 0,
                "model": _STATE["name"],
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": usage,
            }

        # Resolve on the caller's thread so bad input is still a 400.
        model, tok, trimmed, prompt_tokens, max_new = _prepare(body)
        wants_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        block_size = int(body.get("block_size") or _STATE["block_size"])

        def events():
            with _LOCK:
                yield _sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
                produced = 0
                for piece, ids in _stream_tokens(model, tok, trimmed, max_new, block_size):
                    produced += len(ids)
                    choice: dict[str, Any] = {"index": 0, "delta": {"content": piece}, "token_ids": ids, "finish_reason": None}
                    yield _sse({**base, "choices": [choice]})
                yield _sse({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                if wants_usage:
                    yield _sse({**base, "choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": produced}})
                yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--model", required=True, help="repo id or local path (sparkrun renders {model})")
    ap.add_argument("--revision", default=None,
                    help="checkpoint revision; required for offline cache resolution of a repo id")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--context-length", type=int, default=16384,
                    help="prompt cap for this reference serve (KV is ~0.46 MiB/token)")
    ap.add_argument("--block-size", type=int, default=128,
                    help="flow sampler block size; FLUNG decodes 128 tokens per block")
    ap.add_argument("--served-model-name", default=None,
                    help="name reported by /v1/models")
    ap.add_argument("--trust-remote-code", action="store_true",
                    help="required: FlungModel/FlungConfig live in the checkpoint's auto_map")
    args = ap.parse_args()
    load(args.model, args.served_model_name, args.context_length, args.trust_remote_code, args.revision)
    uvicorn.run(build(args.block_size), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
