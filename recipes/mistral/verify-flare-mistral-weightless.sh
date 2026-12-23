#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Live post-launch verification for NemoChonk-Nano-95B-A7B-Preview Flare + GLP v3
# served behind `flare-glp-proxy`. Pure stdlib Python 3 (zero extra deps).
#
# Checks:
#   1. GET  /v1/models          — both unsteered and steered model IDs present,
#                                 and `flare.core_parameters` declares
#                                 `steering_scale` covering [0.0, 1.0].
#   2. GET  /v1/models/{model}  — slash-containing IDs resolve for both names.
#   3. POST /tokenize           — both names tokenize cleanly.
#   4. POST /v1/chat/completions (non-stream + SSE stream) — exact model echo
#                                 and non-empty completions for both names.
#   5. POST /v1/responses       — non-stream turn for both names + explicit
#                                 caller `core_parameters.steering_scale` override.
#   6. WS   /v1/responses       — RFC 6455 upgrade + `response.create` turn on
#                                 both names (skip with --skip-ws).
set -euo pipefail

BASE_URL="http://127.0.0.1:8000"
PRIMARY_MODEL="mistralai/NemoChonk-Nano-95B-A7B-Preview"
STEERED_MODEL="mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless"
PARAM_NAME="steering_scale"
EXPECTED_ALPHA="1.0"
OVERRIDE_ALPHA="0.5"
MAX_TOKENS="24"
TIMEOUT="120"
API_KEY="${FLARE_API_KEY:-}"
API_KEY_FILE=""
SKIP_WS=0

usage() {
  cat <<'EOF'
Usage: verify-flare-mistral-weightless.sh [OPTIONS]

Verify a live NemoChonk-Nano-95B-A7B-Preview Flare + flare-glp-proxy endpoint across
model discovery, tokenization, HTTP chat/completions, SSE streaming,
/v1/responses, and stateful WebSocket /v1/responses.

Options:
  --base-url URL           Base HTTP URL (default: http://127.0.0.1:8000)
  --primary-model NAME     Unsteered model name
                           (default: mistralai/NemoChonk-Nano-95B-A7B-Preview)
  --steered-model NAME     Steered alias model name
                           (default: mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless)
  --param-name NAME        Helios core parameter name (default: steering_scale)
  --expected-alpha FLOAT   Expected steered alpha within range (default: 1.0)
  --override-alpha FLOAT   Explicit caller override value to probe (default: 0.5)
  --max-tokens N           Max output tokens per probe request (default: 24)
  --timeout SEC            Per-request timeout in seconds (default: 120)
  --api-key KEY            Bearer API key (or set FLARE_API_KEY)
  --api-key-file PATH      Read bearer API key from file
  --skip-ws                Skip RFC 6455 WebSocket /v1/responses check
  -h, --help               Show this help text
EOF
}

die() { printf '[flare-mistral-verify] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --base-url) BASE_URL="${2:?--base-url requires a URL}"; shift 2 ;;
    --primary-model) PRIMARY_MODEL="${2:?--primary-model requires a value}"; shift 2 ;;
    --steered-model) STEERED_MODEL="${2:?--steered-model requires a value}"; shift 2 ;;
    --param-name) PARAM_NAME="${2:?--param-name requires a value}"; shift 2 ;;
    --expected-alpha) EXPECTED_ALPHA="${2:?--expected-alpha requires a float}"; shift 2 ;;
    --override-alpha) OVERRIDE_ALPHA="${2:?--override-alpha requires a float}"; shift 2 ;;
    --max-tokens) MAX_TOKENS="${2:?--max-tokens requires an int}"; shift 2 ;;
    --timeout) TIMEOUT="${2:?--timeout requires seconds}"; shift 2 ;;
    --api-key) API_KEY="${2:?--api-key requires a value}"; shift 2 ;;
    --api-key-file) API_KEY_FILE="${2:?--api-key-file requires a path}"; shift 2 ;;
    --skip-ws) SKIP_WS=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

if [[ -n "${API_KEY_FILE}" ]]; then
  [[ -r "${API_KEY_FILE}" ]] || die "cannot read --api-key-file: ${API_KEY_FILE}"
  API_KEY="$(tr -d '\r\n' < "${API_KEY_FILE}")"
fi

export FLARE_VERIFY_API_KEY="${API_KEY}"
exec python3 - "${BASE_URL}" "${PRIMARY_MODEL}" "${STEERED_MODEL}" "${PARAM_NAME}" \
  "${EXPECTED_ALPHA}" "${OVERRIDE_ALPHA}" "${MAX_TOKENS}" "${TIMEOUT}" "${SKIP_WS}" <<'PY'
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request

(
    base_url,
    primary_model,
    steered_model,
    param_name,
    expected_alpha_s,
    override_alpha_s,
    max_tokens_s,
    timeout_s,
    skip_ws_s,
) = sys.argv[1:10]

base_url = base_url.rstrip("/")
expected_alpha = float(expected_alpha_s)
override_alpha = float(override_alpha_s)
max_tokens = int(max_tokens_s)
timeout = float(timeout_s)
skip_ws = skip_ws_s == "1"
api_key = os.environ.get("FLARE_VERIFY_API_KEY", "")


def headers(extra=None):
    h = {"Accept": "application/json"}
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    if extra:
        h.update(extra)
    return h


def http_json(method, path, payload=None):
    url = base_url + path
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req_headers = headers({"Content-Type": "application/json"} if data is not None else None)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise AssertionError(f"{method} {path} returned HTTP {e.code}: {body[:400]}") from e


def http_sse(path, payload):
    url = base_url + path
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers({"Content-Type": "application/json", "Accept": "text/event-stream"}),
        method="POST",
    )
    events = []
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        assert resp.status == 200, f"SSE {path} status {resp.status}"
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            body = line[5:].strip()
            if body == "[DONE]":
                break
            if body:
                events.append(json.loads(body))
    return events


def ws_recv_exact(sock, buf, n):
    while len(buf) < n:
        chunk = sock.recv(max(4096, n - len(buf)))
        if not chunk:
            raise EOFError("unexpected EOF reading WebSocket frame")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


def ws_send_text(sock, text):
    payload = text.encode("utf-8")
    mask = os.urandom(4)
    header = bytearray([0x81])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < (1 << 16):
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def ws_recv_frame(sock, buf):
    b1, b2 = ws_recv_exact(sock, buf, 2)
    opcode = b1 & 0x0F
    masked = (b2 & 0x80) != 0
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", ws_recv_exact(sock, buf, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", ws_recv_exact(sock, buf, 8))[0]
    mask = ws_recv_exact(sock, buf, 4) if masked else None
    payload = ws_recv_exact(sock, buf, length)
    if mask is not None:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def probe_ws_responses(model_name):
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.hostname or "127.0.0.1"
    use_tls = parsed.scheme == "https"
    port = parsed.port or (443 if use_tls else 80)
    raw_sock = socket.create_connection((host, port), timeout=timeout)
    sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host) if use_tls else raw_sock
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req_lines = [
            "GET /v1/responses HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
        ]
        if api_key:
            req_lines.append(f"Authorization: Bearer {api_key}")
        sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii"))

        resp_buf = bytearray()
        while b"\r\n\r\n" not in resp_buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise AssertionError("WebSocket handshake closed before headers")
            resp_buf.extend(chunk)
        head_bytes, rest = resp_buf.split(b"\r\n\r\n", 1)
        ws_buf = bytearray(rest)
        head = head_bytes.decode("iso-8859-1")
        status_line = head.splitlines()[0]
        assert " 101 " in status_line, f"WS upgrade failed: {status_line}"
        expected_accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        assert expected_accept in head, "missing valid Sec-WebSocket-Accept"

        ws_send_text(
            sock,
            json.dumps(
                {
                    "type": "response.create",
                    "model": model_name,
                    "input": "Reply with one word: ok.",
                    "max_output_tokens": max_tokens,
                    "temperature": 0.0,
                }
            ),
        )
        seen_models = []
        completed = False
        while True:
            opcode, payload = ws_recv_frame(sock, ws_buf)
            if opcode == 0x8:  # Close
                break
            if opcode == 0x9:  # Ping -> Pong
                sock.sendall(b"\x8A\x80" + os.urandom(4))
                continue
            if opcode != 0x1:
                continue
            evt = json.loads(payload.decode("utf-8"))
            etype = evt.get("type", "")
            resp_obj = evt.get("response")
            if isinstance(resp_obj, dict) and "model" in resp_obj:
                seen_models.append(resp_obj["model"])
            if etype in ("response.completed", "response.done", "response.incomplete"):
                completed = True
                break
            if etype in ("error", "response.failed"):
                raise AssertionError(f"WS /v1/responses error for {model_name}: {evt}")
        assert completed, f"WS /v1/responses ended without completion for {model_name}"
        assert seen_models and all(m == model_name for m in seen_models), (
            f"WS model echo mismatch for {model_name}: {seen_models}"
        )
    finally:
        sock.close()


# 1. GET /v1/models
status, models = http_json("GET", "/v1/models")
assert status == 200 and isinstance(models.get("data"), list), models
by_id = {card["id"]: card for card in models["data"] if isinstance(card, dict) and "id" in card}
assert primary_model in by_id, f"missing primary model {primary_model!r} in {list(by_id)}"
assert steered_model in by_id, f"missing steered model {steered_model!r} in {list(by_id)}"

params = by_id[primary_model].get("flare", {}).get("core_parameters", [])
by_name = {p["name"]: p for p in params if isinstance(p, dict) and "name" in p}
assert param_name in by_name, f"missing core parameter {param_name!r} in {params}"
prange = by_name[param_name].get("range") or {}
pmin = float(prange.get("min", prange.get("minimum", 0.0)))
pmax = float(prange.get("max", prange.get("maximum", 0.0)))
assert pmin <= 0.0 and expected_alpha <= pmax, f"{param_name} range [{pmin}, {pmax}] does not cover [0.0, {expected_alpha}]"
print(f"PASS [1/6] GET /v1/models: primary + steered present, {param_name} range=[{pmin}, {pmax}]")

# 2. GET /v1/models/{model}
for mid in (primary_model, steered_model):
    st, card = http_json("GET", f"/v1/models/{mid}")
    assert st == 200 and card.get("id") == mid, (mid, st, card)
print("PASS [2/6] GET /v1/models/{model}: both slash-ID cards resolved")

# 3. POST /tokenize
tok_counts = {}
for mid in (primary_model, steered_model):
    st, tok = http_json("POST", "/tokenize", {"model": mid, "prompt": "Hello from DGX Spark."})
    assert st == 200 and tok.get("tokens"), (mid, st, tok)
    tok_counts[mid] = len(tok["tokens"])
assert tok_counts[primary_model] == tok_counts[steered_model], tok_counts
print(f"PASS [3/6] POST /tokenize: both names matched ({tok_counts[primary_model]} tokens)")

# 4. POST /v1/chat/completions (non-streaming + SSE streaming)
for mid in (primary_model, steered_model):
    st, out = http_json(
        "POST",
        "/v1/chat/completions",
        {
            "model": mid,
            "messages": [{"role": "user", "content": "Reply with one word: ready."}],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "stream": False,
        },
    )
    assert st == 200 and out.get("model") == mid, (mid, out.get("model"))
    assert out.get("choices"), out

    events = http_sse(
        "/v1/chat/completions",
        {
            "model": mid,
            "messages": [{"role": "user", "content": "Reply with one word: ready."}],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "stream": True,
        },
    )
    assert events, f"empty SSE stream for {mid}"
    assert all(e.get("model") == mid for e in events if "model" in e), (mid, [e.get("model") for e in events[:3]])
print("PASS [4/6] POST /v1/chat/completions: non-stream + SSE model echo verified on both names")

# 5. POST /v1/responses + explicit caller core_parameters override
for mid in (primary_model, steered_model):
    st, out = http_json(
        "POST",
        "/v1/responses",
        {
            "model": mid,
            "input": "Reply with one word: ok.",
            "max_output_tokens": max_tokens,
            "temperature": 0.0,
        },
    )
    assert st == 200 and out.get("model") == mid, (mid, out.get("model"))

if override_alpha <= pmax:
    st, out = http_json(
        "POST",
        "/v1/responses",
        {
            "model": steered_model,
            "input": "Reply with one word: ok.",
            "max_output_tokens": max_tokens,
            "temperature": 0.0,
            "core_parameters": {param_name: override_alpha},
        },
    )
    assert st == 200 and out.get("model") == steered_model, out
print(f"PASS [5/6] POST /v1/responses: both names + explicit {param_name}={override_alpha} override verified")

# 6. WebSocket GET /v1/responses
if skip_ws:
    print("SKIP [6/6] WS /v1/responses (--skip-ws)")
else:
    for mid in (primary_model, steered_model):
        probe_ws_responses(mid)
    print("PASS [6/6] WS /v1/responses: RFC 6455 handshake + turn echo verified on both names")
PY
