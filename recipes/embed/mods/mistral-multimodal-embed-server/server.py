#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""OpenAI-compatible /v1/embeddings for Mistral-Multimodal-Embed-1B.

No serving engine ships this checkpoint: `mistral_contrastive` is custom
Transformers code, and vLLM, SGLang and TEI carry no architecture for it. So
this script is the server, in the embed lane's pooling shape.

Card loading shape (README "Using Transformers"):

    model = AutoModel.from_pretrained(repo, trust_remote_code=True,
                                      dtype=torch.bfloat16).eval().to("cuda")
    tok = tokenizer(texts, padding=True, return_tensors="pt")
    model.get_text_features(tok.input_ids, tok.attention_mask)
    # (B, 1024), L2-normalized float32

Surface:

    GET  /health         -> {"status": "ok"}      liveness for sparkrun
    GET  /v1/models      -> the loaded repo id
    POST /v1/embeddings  -> OpenAI embedding list

Text inputs only: the vision and video towers are not wired, so an image part
is rejected with 400 rather than embedded as text. Both lane client forms are
served — a list of strings (embed-v1-raw) and one message list (embed-v1-chat,
the messages' contents joined in order).
"""
from __future__ import annotations

import argparse
import json
import os
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import torch
from transformers import AutoModel, AutoTokenizer

STATE: dict = {
    "model": None,
    "tokenizer": None,
    "model_id": "",
    "revision": "",
    "device": "",
    "requests": 0,
    "failed": 0,
}

MAX_LENGTH = 32768


def log(msg: str) -> None:
    print("[mistral-embed] %s" % msg, flush=True)


def load(args: argparse.Namespace) -> None:
    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.bfloat16 if device == "cuda" else torch.float32
    kwargs: dict = {"trust_remote_code": True}
    if not os.path.isdir(args.model):
        kwargs["revision"] = args.revision
    STATE["tokenizer"] = AutoTokenizer.from_pretrained(args.model, **kwargs)
    STATE["model"] = (
        AutoModel.from_pretrained(args.model, dtype=dtype, **kwargs).eval().to(device)
    )
    STATE.update(
        {
            "model_id": args.served_model_name,
            "revision": args.revision,
            "device": device,
        }
    )


def texts_of(value: object) -> list[str]:
    """Flatten the two lane request shapes into texts; reject image parts."""
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list) or not value:
        raise ValueError("input must be a string or a non-empty list")
    # embed-v1-chat: one conversation = a list of role/content messages.
    if all(isinstance(item, dict) and "role" in item for item in value):
        contents: list[str] = []
        for item in value:
            content = item.get("content", "")
            if isinstance(content, list):
                # OpenAI chat part list: text parts are the message text, and a
                # Python repr must never be embedded in its place.
                texts: list[str] = []
                for part in content:
                    if not isinstance(part, dict) or not isinstance(part.get("text"), str):
                        raise ValueError(
                            "image/video parts are not wired in this arm"
                        )
                    texts.append(part["text"])
                content = "".join(texts)
            if not isinstance(content, str):
                raise ValueError(
                    "message content must be a string or a list of text parts; "
                    "image/video parts are not wired in this arm"
                )
            contents.append(content)
        return ["\n".join(contents)]
    texts: list[str] = []
    for item in value:
        if isinstance(item, str):
            texts.append(item)
        elif isinstance(item, dict) and isinstance(item.get("content"), str):
            texts.append(item["content"])
        else:
            raise ValueError(
                "input items must be strings or one message list; "
                "image/video parts are not wired in this arm"
            )
    return texts


def encode(texts: list[str]) -> tuple[list[list[float]], int]:
    batch = STATE["tokenizer"](
        texts,
        padding=True,
        truncation=True,
        max_length=MAX_LENGTH,
        return_tensors="pt",
    )
    device = STATE["device"]
    ids = batch["input_ids"].to(device)
    mask = batch["attention_mask"].to(device)
    with torch.inference_mode():
        features = STATE["model"].get_text_features(ids, mask)
    # The card says the model returns L2-normalized features; normalize anyway
    # because a normalized reply is the lane's contract.
    features = torch.nn.functional.normalize(features.float().cpu(), dim=-1)
    return features.tolist(), int(mask.numel())


class Handler(BaseHTTPRequestHandler):
    server_version = "mistral-embed/1.0"

    def _send(self, code: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path == "/health":
            self._send(200, {"status": "ok"})
        elif self.path == "/v1/models":
            self._send(
                200,
                {
                    "object": "list",
                    "data": [{"id": STATE["model_id"], "object": "model"}],
                },
            )
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if self.path != "/v1/embeddings":
            self._send(404, {"error": "not found"})
            return
        STATE["requests"] += 1
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            texts = texts_of(body.get("input"))
            vectors, tokens = encode(texts)
        except Exception as exc:  # a bad request must not kill the server
            STATE["failed"] += 1
            log("embeddings request failed: %s" % exc)
            self._send(400, {"error": str(exc)})
            return
        self._send(
            200,
            {
                "object": "list",
                "data": [
                    {"object": "embedding", "index": i, "embedding": vector}
                    for i, vector in enumerate(vectors)
                ],
                "model": STATE["model_id"],
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            },
        )

    def log_message(self, *_args: object) -> None:
        return


def main() -> None:
    global MAX_LENGTH
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--revision", default="")
    parser.add_argument("--served-model-name", required=True)
    parser.add_argument("--max-length", type=int, default=32768)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    MAX_LENGTH = args.max_length

    started = time.time()
    try:
        load(args)
    except Exception:
        traceback.print_exc()
        raise SystemExit(1)
    log(
        "loaded %s at %s on %s in %.1f s"
        % (args.model, args.revision or "main", STATE["device"], time.time() - started)
    )

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    log("listening on %s:%d" % (args.host, args.port))
    server.serve_forever()


if __name__ == "__main__":
    main()
