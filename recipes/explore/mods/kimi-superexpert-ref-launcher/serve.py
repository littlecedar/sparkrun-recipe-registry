#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reference serve for shashanth-27xA9/Kimi-K3.1-Pro-SuperExpert-12GB.

Why this exists
---------------
No serving engine loads this checkpoint (see README.md): its `architectures` entry
`KimiK31SuperExpertForCausalLM` exists only in the repo's own `auto_map`, vLLM/SGLang must have the
architecture in their registries, and the shipped GGUF carries zero tensors. The only loader that can
construct it is transformers' `AutoModelForCausalLM(..., trust_remote_code=True)`, so this arm is a
REFERENCE probe: a small OpenAI-compatible surface over that loader, one request at a time.

What it does NOT pretend to be: the weights are U8 nibble-packed and dequantized inside
`forward()`, so decode speed is Python-bound and every number this serve produces is a
correctness probe, never a serving benchmark.

Loading fixes
-------------
The checkpoint stores nibble-packed weights as `*.weight` with per-tensor F16 scales as
`*.weight.scale`, while the remote modeling code declares `*.scale` parameters. Transformers' fast
loader would leave those mismatched keys UNEXPECTED/MISSING (random scale init), and the remote
model's own `_load_from_state_dict` expects raw `*.weight` + `*.weight.scale` keys, so handing it
pre-remapped `*.scale` keys leaves every scale parameter missing. `load` therefore builds the model
from `_fixed_config`'s config and passes the raw checkpoint state dict (including the paired
`*.weight.scale` keys) to `model.load_state_dict(..., strict=False)` while failing closed on any
missing/unexpected non-scale key, then `bind_packed_scales` copies every raw checkpoint
`*.weight.scale` tensor into the model's `*.scale` parameter (reshaping if needed) and refuses to
serve if any stays unbound. The
remote modeling code also reshapes q_proj with `hidden_size // num_attention_heads` (7168 // 96 =
74, losing 64 hidden dims); `_fixed_config` derives a dividing head count (56 heads at head_dim 128)
before model construction so attention shapes match the 7168-wide checkpoint.

Endpoints
---------
GET /health, GET /v1/models, POST /v1/completions (raw prompt), and POST /v1/chat/completions.
The repo's tokenizer_config ships no chat template. /v1/chat/completions is an explicit plain-text
instrument shim: it renders role-prefixed messages (and serialized tool schemas when supplied) into
a deterministic prompt through the same locked tokenizer/model.generate path, and parses a JSON
function call into OpenAI `tool_calls` only when tools were requested. It is not the repo's missing
template and must not be read as one.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import threading
import time
import uuid

import torch
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import uvicorn
from transformers import AutoTokenizer

TAG = "[kimi-superexpert-ref]"
_LOCK = threading.Lock()
_STATE: dict[str, object] = {}


class Completion(BaseModel):
    model: str | None = None
    prompt: str
    max_tokens: int = 256
    temperature: float = 0.0
    top_p: float = 0.9


class ChatCompletion(BaseModel):
    model: str | None = None
    messages: list[dict]
    tools: list[dict] | None = None
    tool_choice: object | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    temperature: float = 0.0
    top_p: float = 0.9
    stream: bool = False


def _snapshot_dir(model_path: str) -> str:
    if os.path.isdir(model_path):
        return model_path
    from huggingface_hub import snapshot_download

    return snapshot_download(model_path, local_files_only=True)


def _remapped_key(key: str) -> str:
    if key.endswith(".weight.scale"):
        return key[: -len(".weight.scale")] + ".scale"
    return key


def _is_scale_key(key: str) -> bool:
    return key == "scale" or key.endswith(".scale")


def _load_checkpoint_state_dict(snapshot: str) -> dict[str, torch.Tensor]:
    state: dict[str, torch.Tensor] = {}
    files = sorted(glob.glob(os.path.join(snapshot, "*.safetensors")))
    if files:
        from safetensors import safe_open

        for path in files:
            with safe_open(path, framework="pt", device="cpu") as handle:
                for key in handle.keys():
                    state[key] = handle.get_tensor(key)
        return state
    for path in sorted(glob.glob(os.path.join(snapshot, "*.bin"))):
        shard = torch.load(path, map_location="cpu", weights_only=True)
        for key, tensor in shard.items():
            state[key] = tensor
    return state


def _fixed_config(model_path: str):
    from transformers import AutoConfig

    config = AutoConfig.from_pretrained(model_path, trust_remote_code=True)
    hidden = getattr(config, "hidden_size", None)
    heads = getattr(config, "num_attention_heads", getattr(config, "num_heads", None))
    if isinstance(hidden, int) and isinstance(heads, int) and heads > 0 and hidden % heads != 0:
        head_dim = 128 if hidden % 128 == 0 else next(d for d in range(256, 0, -1) if hidden % d == 0)
        new_heads = hidden // head_dim
        config.num_attention_heads = new_heads
        kv_heads = getattr(config, "num_key_value_heads", None)
        if kv_heads is None or kv_heads == heads:
            config.num_key_value_heads = new_heads
        if hasattr(config, "num_heads") and getattr(config, "num_heads") == heads:
            config.num_heads = new_heads
        setattr(config, "head_dim", head_dim)
        print(
            f"{TAG} config head fix: hidden {hidden} not divisible by {heads} heads; "
            f"using {new_heads} heads at head_dim {head_dim}",
            flush=True,
        )
    return config


def _iter_checkpoint_scales(snapshot: str):
    files = sorted(glob.glob(os.path.join(snapshot, "*.safetensors")))
    if files:
        from safetensors import safe_open

        for path in files:
            with safe_open(path, framework="pt", device="cpu") as handle:
                for key in handle.keys():
                    if key.endswith(".weight.scale"):
                        yield key, handle.get_tensor(key)
        return
    for path in sorted(glob.glob(os.path.join(snapshot, "*.bin"))):
        state = torch.load(path, map_location="cpu", weights_only=True)
        for key, tensor in state.items():
            if key.endswith(".weight.scale"):
                yield key, tensor


def bind_packed_scales(model_path: str, model: torch.nn.Module) -> int:
    """Copy checkpoint `*.weight.scale` tensors into the model's `*.scale` parameters."""
    snapshot = _snapshot_dir(model_path)
    targets = {k: v for k, v in model.named_parameters() if k.endswith(".scale") or k == "scale"}
    targets.update({k: v for k, v in model.named_buffers() if k.endswith(".scale") or k == "scale"})
    bound: set[str] = set()
    with torch.no_grad():
        for key, tensor in _iter_checkpoint_scales(snapshot):
            target_name = _remapped_key(key)
            target = targets.get(target_name)
            if target is None:
                continue
            if tuple(target.shape) != tuple(tensor.shape):
                if target.numel() != tensor.numel():
                    raise RuntimeError(
                        f"scale shape mismatch for {target_name}: checkpoint {tuple(tensor.shape)} "
                        f"vs model {tuple(target.shape)}"
                    )
                tensor = tensor.reshape(target.shape)
            target.copy_(tensor.to(device=target.device, dtype=target.dtype))
            bound.add(target_name)
    missing = sorted(k for k in targets if k not in bound)
    if missing:
        sample = ", ".join(missing[:8])
        raise RuntimeError(f"unbound scale parameters ({len(missing)}): {sample}")
    print(f"{TAG} bound {len(bound)} checkpoint *.weight.scale tensors to model *.scale", flush=True)
    return len(bound)


def load(model_path: str, served_name: str | None = None) -> None:
    from transformers import AutoModelForCausalLM

    print(f"{TAG} loading {model_path} (trust_remote_code, fp16, reference route only)", flush=True)
    tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
    config = _fixed_config(model_path)
    snapshot = _snapshot_dir(model_path)
    state_dict = _load_checkpoint_state_dict(snapshot)
    try:
        model = AutoModelForCausalLM.from_config(
            config,
            trust_remote_code=True,
            dtype=torch.float16,
        )
        incompatible = model.load_state_dict(state_dict, strict=False)
        missing = sorted(k for k in incompatible.missing_keys if not _is_scale_key(k))
        if missing:
            sample = ", ".join(missing[:8])
            raise RuntimeError(f"missing non-scale parameters ({len(missing)}): {sample}")
        unexpected = sorted(k for k in incompatible.unexpected_keys if not _is_scale_key(k))
        if unexpected:
            sample = ", ".join(unexpected[:8])
            raise RuntimeError(f"unexpected parameters ({len(unexpected)}): {sample}")
        model = model.to("cuda").eval()
    finally:
        del state_dict
    bind_packed_scales(model_path, model)
    _STATE.update(tokenizer=tokenizer, model=model)
    name = served_name or os.environ.get("SERVED_MODEL_NAME") or "Kimi-K3.1-Pro-SuperExpert-12GB"
    _STATE["name"] = name
    print(
        f"{TAG} ready: served name {name!r}, plain-text chat adapter enabled "
        "(instrument shim, not a tokenizer chat template)",
        flush=True,
    )


def _generate(prompt: str, max_tokens: int, temperature: float, top_p: float):
    tok = _STATE["tokenizer"]
    model = _STATE["model"]
    with _LOCK:
        inputs = tok(prompt, return_tensors="pt").to("cuda")
        with torch.no_grad():
            out = model.generate(
                **inputs,
                max_new_tokens=max_tokens,
                do_sample=temperature > 0,
                temperature=max(temperature, 1e-5),
                top_p=top_p,
                pad_token_id=tok.pad_token_id,
            )
        prompt_len = int(inputs["input_ids"].shape[-1])
        generated = out[0][prompt_len:]
        text = tok.decode(generated, skip_special_tokens=True)
        completion_tokens = int(generated.shape[-1])
    return text, prompt_len, completion_tokens


def _content_text(content: object) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, dict):
                if "text" in part:
                    chunks.append(str(part["text"]))
                else:
                    chunks.append(json.dumps(part, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
            else:
                chunks.append(str(part))
        return "\n".join(chunks)
    return json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _render_chat(messages: list[dict], tools: list[dict] | None = None, tool_choice: object | None = None) -> str:
    parts: list[str] = []
    if tools:
        parts.append("[available_tools]\n" + json.dumps(tools, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
    if tool_choice is not None:
        parts.append(
            "[tool_choice]\n"
            + json.dumps(tool_choice, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        )
    for message in messages:
        role = str(message.get("role", "user"))
        if message.get("name"):
            role = f"{role}:{message['name']}"
        content = _content_text(message.get("content"))
        if message.get("tool_calls"):
            extra = json.dumps(
                message["tool_calls"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            content = f"{content}\n{extra}".strip()
        parts.append(f"[{role}]\n{content}")
    parts.append("[assistant]\n")
    return "\n".join(parts)


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _tool_names(tools: list[dict] | None) -> set[str]:
    names: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        name = fn.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return names


def _as_arguments(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _parse_tool_calls(text: str, tools: list[dict] | None):
    allowed = _tool_names(tools)
    if not allowed:
        return None
    candidate = _strip_code_fence(text)
    if not candidate or candidate[0] not in "[{":
        return None
    try:
        parsed = json.loads(candidate)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, dict):
        if isinstance(parsed.get("tool_calls"), list):
            entries = parsed["tool_calls"]
        else:
            entries = [parsed]
    elif isinstance(parsed, list):
        entries = parsed
    else:
        return None
    if not entries:
        return None
    calls = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            return None
        fn = entry.get("function") if isinstance(entry.get("function"), dict) else entry
        name = fn.get("name")
        if not isinstance(name, str) or name not in allowed:
            return None
        args = fn.get("arguments", fn.get("parameters", {}))
        calls.append(
            {
                "id": f"call_{index}",
                "type": "function",
                "function": {"name": name, "arguments": _as_arguments(args)},
            }
        )
    return calls or None


def build() -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"status": "ok" if _STATE.get("model") is not None else "loading"}

    @app.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": _STATE.get("name", ""), "object": "model"}]}

    @app.post("/v1/chat/completions")
    def chat_completions(body: ChatCompletion):
        if body.stream:
            raise HTTPException(
                status_code=400,
                detail="streaming is not supported by this reference launcher; set stream=false",
            )
        if not body.messages:
            raise HTTPException(status_code=400, detail="messages must be a non-empty list")
        max_tokens = body.max_tokens
        if max_tokens is None:
            max_tokens = body.max_completion_tokens
        if max_tokens is None:
            max_tokens = 256
        prompt = _render_chat(body.messages, body.tools, body.tool_choice)
        text, prompt_tokens, completion_tokens = _generate(
            prompt, max(1, max_tokens), body.temperature, body.top_p
        )
        tool_calls = _parse_tool_calls(text, body.tools)
        message: dict[str, object] = {
            "role": "assistant",
            "content": None if tool_calls else text,
        }
        if tool_calls:
            message["tool_calls"] = tool_calls
        return JSONResponse(
            {
                "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": _STATE.get("name", ""),
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if tool_calls else "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
        )

    @app.post("/v1/completions")
    def completions(body: Completion):
        text, prompt_tokens, completion_tokens = _generate(
            body.prompt, body.max_tokens, body.temperature, body.top_p
        )
        return JSONResponse(
            {
                "object": "text_completion",
                "model": _STATE.get("name", ""),
                "choices": [{"index": 0, "text": text, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
        )

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--model", required=True, help="prepared snapshot path (sparkrun renders {model})")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--context-length", type=int, default=8192,
                    help="reference serve cap; the checkpoint's config claims 1M but attention is dense")
    ap.add_argument("--served-model-name", default=None,
                    help="name reported by /v1/models; sparkrun's vllm runtime appends it")
    args = ap.parse_args()
    print(f"{TAG} context cap {args.context_length} (dense SDPA attention, reference route)", flush=True)
    load(args.model, args.served_model_name)
    uvicorn.run(build(), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
