#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""picom-image-prefix-probe -- does the shipped picom pin reuse an image prefix?

One boot, one probe session, three turns against an OpenAI-compatible serve:

  1. image A + fixed text prompt, first use (cold);
  2. the byte-identical image A + the byte-identical text (repeat);
  3. image A with exactly one pixel changed + the byte-identical text.

Every turn uses ``temperature: 0``, the same fixed ``max_tokens`` budget and a
single persistent HTTP connection (one session at the transport level).  For
each turn the probe records the request hash, status, TTFT (first content
delta), wall time, and the whole ``usage`` object -- in particular
``prompt_tokens_details.cached_tokens``, the front-end's prefix-hit figure.

Each SSE response is drained through its chunk terminator after ``[DONE]`` so
the next turn can reuse the connection.  Every turn is contained: a failed or
cancelled turn is recorded instead of raised, the JSON receipt is rewritten
after every turn, and a fresh connection carries the next turn.  A turn that
fails is retried once on a fresh connection before it is recorded as failed,
so even a partial run leaves the transcript, request hashes and a verdict.

The engine-side counterpart is rank 0's per-request ``reused <n> (live)`` /
``reused 0 (cold)`` line (plus the interval ``kv_hit`` figure if the build
prints one) and dsfront's ``it shares ... ids in common`` match plan; both
come from the boot's harvested serve log, not from this client.  Read them
for the same three turns and record them beside this probe's JSON.

Verdict (the acceptance rule, with the one-pixel turn as the control):

  * cached 0 on the identical repeat  -> the pin does not reuse image
    prefixes; the #52 build+boot comparison is justified;
  * repeated cached tokens > 0 and the one-pixel turn caches less (the
    drop is the image bytes)        -> the pin already reuses image
    prefixes; the #52 build is not needed;
  * repeated cached tokens > 0 but the one-pixel turn caches the same count
    -> the hit is explained by the shared text alone (picom matches the
    longest shared *text* prefix), so the image bytes are not in the reused
    prefix and the #52 gap is not refuted;
  * usage/cached figure absent        -> inconclusive, do not infer.

Usage (on the head node, against the live serve):

    recipes/ds4/mods/picom-image-prefix-probe/probe.py \
        --base-url http://127.0.0.1:8000 \
        --outdir ~/benchmarks/picom-image-prefix-20261206

``--selftest`` exercises the deterministic image pair and the verdict mapping
with no network and no serve.
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import hashlib
import http.client
import json
import os
import struct
import sys
import time
import zlib

VERSION = "1.2"
SIZE = 512
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
WHITE = (250, 250, 250)
RED = (200, 30, 30)
BLUE = (20, 60, 200)
GRID = (210, 210, 210)
# Exactly this pixel differs between image A and image A': (x, y), from, to.
CHANGED_PIXEL = (300, 340, BLUE, (255, 0, 0))
PROMPT = "Describe the shapes and their colors in this image in one short sentence."


def pixel_at(x: int, y: int) -> tuple[int, int, int]:
    """Deterministic scene: white ground, a red band, a blue disc, a gray grid."""
    cx, cy, radius = 256, 320, 96
    if 64 <= x < 448 and 64 <= y < 128:
        return RED
    if (x - cx) ** 2 + (y - cy) ** 2 <= radius ** 2:
        return BLUE
    if x % 64 == 0 or y % 64 == 0:
        return GRID
    return WHITE


def raw_rgb(one_pixel_changed: bool) -> bytes:
    """512x512 RGB scanlines, one filter byte (0) per row, no PNG framing."""
    out = bytearray()
    px, py, before, after = CHANGED_PIXEL
    for y in range(SIZE):
        out.append(0)
        for x in range(SIZE):
            color = pixel_at(x, y)
            if one_pixel_changed and x == px and y == py:
                if color != before:  # the fixture must be what this file claims
                    raise AssertionError("changed-pixel fixture drifted: %r != %r" % (color, before))
                color = after
            out += bytes(color)
    return bytes(out)


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def png_bytes(one_pixel_changed: bool) -> bytes:
    header = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 2, 0, 0, 0)  # 8-bit truecolor
    return (
        PNG_MAGIC
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(raw_rgb(one_pixel_changed), 9))
        + _chunk(b"IEND", b"")
    )


def changed_pixel_count(a: bytes, b: bytes) -> int:
    """Count differing RGB pixels between two raw_rgb buffers of equal shape."""
    if len(a) != len(b):
        raise ValueError("raw buffers have different lengths")
    stride = SIZE * 3 + 1
    changed = 0
    for y in range(SIZE):
        row = y * stride + 1
        for x in range(SIZE):
            off = row + x * 3
            if a[off : off + 3] != b[off : off + 3]:
                changed += 1
    return changed


def image_messages(image_png: bytes) -> list[dict]:
    b64 = base64.b64encode(image_png).decode("ascii")
    return [
        {
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                {"type": "text", "text": PROMPT},
            ],
        }
    ]


def request_body(model: str, image_png: bytes, max_tokens: int) -> dict:
    return {
        "model": model,
        "messages": image_messages(image_png),
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def canonical_sha256(obj: dict) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


def cached_tokens(usage: dict | None) -> int | None:
    if not isinstance(usage, dict):
        return None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        return int(details["cached_tokens"])
    if usage.get("cached_tokens") is not None:
        return int(usage["cached_tokens"])
    return None


def verdict(cached: list[int | None], errors: list[str]) -> dict:
    """Map the three turns' cached-token counts to the acceptance verdict.

    The identical repeat alone cannot separate image bytes from the shared
    text: picom's session table matches the longest shared text prefix, and
    the lane's own cheap-cells receipt shows cached tokens on repeated text
    alone.  The one-pixel turn is the control: only a drop from the repeat to
    the one-pixel image shows the image bytes are part of the matched prefix.
    """
    repeated = cached[1] if len(cached) > 1 else None
    changed = cached[2] if len(cached) > 2 else None
    delta = (
        repeated - changed
        if repeated is not None and changed is not None
        else None
    )
    common = {
        "repeated_image_cached_tokens": repeated,
        "one_pixel_cached_tokens": changed,
        "cached_repeat_minus_one_pixel": delta,
    }
    if errors:
        return {
            "code": "incomplete",
            "statement": "the three-turn probe did not complete; no verdict is possible",
            "image_bytes_in_prefix": None,
            **common,
        }
    if repeated is None:
        return {
            "code": "inconclusive",
            "statement": (
                "the serve reported no cached-token figure on the identical repeat; "
                "read the engine's per-request reused count before deciding"
            ),
            "image_bytes_in_prefix": None,
            **common,
        }
    if repeated == 0:
        return {
            "code": "pin_does_not_reuse_image_prefix",
            "statement": (
                "cached 0 on the byte-identical repeat confirms the #52 gap; the "
                "follow-up build+boot comparison is justified"
            ),
            "image_bytes_in_prefix": False,
            **common,
        }
    if delta is None:
        return {
            "code": "repeated_hit_unseparated",
            "statement": (
                "the repeat cached %d tokens but the one-pixel turn reported no "
                "usable cached figure; the hit cannot be attributed to the image bytes"
                % repeated
            ),
            "image_bytes_in_prefix": None,
            **common,
        }
    if delta > 0:
        return {
            "code": "pin_reuses_image_prefix",
            "statement": (
                "the identical repeat cached %d tokens and the one-pixel turn cached "
                "%d, a drop of %d: the image bytes are part of the matched prefix, so "
                "the pin already reuses image prefixes and the #52 build is not needed"
                % (repeated, changed, delta)
            ),
            "image_bytes_in_prefix": True,
            **common,
        }
    if delta == 0:
        return {
            "code": "text_prefix_only",
            "statement": (
                "the identical repeat and the one-pixel turn both cached %d tokens, so the "
                "hit is explained by the shared text alone (picom matches the longest "
                "shared text prefix): the image bytes are not in the reused prefix and the "
                "#52 gap is not refuted" % repeated
            ),
            "image_bytes_in_prefix": False,
            **common,
        }
    return {
        "code": "control_inconsistent",
        "statement": (
            "the one-pixel turn cached more tokens (%d) than the identical repeat (%d); "
            "the control cell is not stable, so rerun before drawing a verdict"
            % (changed, repeated)
        ),
        "image_bytes_in_prefix": None,
        **common,
    }


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _open_connection(base_url: str, timeout: float) -> tuple[http.client.HTTPConnection, str]:
    url = base_url.rstrip("/")
    if url.startswith("https://"):
        rest, cls = url[len("https://") :], http.client.HTTPSConnection
    elif url.startswith("http://"):
        rest, cls = url[len("http://") :], http.client.HTTPConnection
    else:
        raise ValueError("--base-url must start with http:// or https://")
    host, _, port = rest.partition("/")
    if ":" in host:
        host, _, port_s = host.partition(":")
        conn = cls(host, int(port_s), timeout=timeout)
    else:
        conn = cls(host, 80 if cls is http.client.HTTPConnection else 443, timeout=timeout)
    return conn, url


def _headers(api_key: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    return headers


def served_id(conn: http.client.HTTPConnection, api_key: str | None, timeout: float) -> str:
    conn.request("GET", "/v1/models", headers=_headers(api_key))
    resp = conn.getresponse()
    body = resp.read()
    if resp.status != 200:
        raise RuntimeError("GET /v1/models -> HTTP %d: %s" % (resp.status, body[:300].decode("utf-8", "replace")))
    data = json.loads(body)
    return str(data["data"][0]["id"])


def wait_for_ready(base_url: str, api_key: str | None, timeout_s: float,
                   model: str | None) -> str:
    """Poll /v1/models until the front answers, for a pre_exec background launch.

    The support boot tears the workload down as soon as readiness is seen, and
    sparkrun's post hooks run after readiness, so the later recipe wiring may
    have to start this probe from pre_exec and let it wait for the socket.
    Uses a fresh short-lived connection per poll; the probe session itself
    still uses one persistent connection.
    """
    deadline = time.monotonic() + timeout_s
    last = ""
    while True:
        try:
            conn, _ = _open_connection(base_url, min(10.0, max(1.0, timeout_s)))
            try:
                served = served_id(conn, api_key, 10.0)
            finally:
                conn.close()
            return model or served
        except Exception as exc:  # noqa: BLE001 - not ready yet is the normal path
            last = "%s: %s" % (type(exc).__name__, exc)
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "serve did not answer /v1/models within %.1fs (%s)" % (timeout_s, last)
            )
        time.sleep(0.2)


DRAIN_TIMEOUT_S = 10.0


def _drain_response(resp: http.client.HTTPResponse,
                    conn: http.client.HTTPConnection) -> bool:
    """Consume the rest of an SSE response so the connection can be reused.

    ``one_turn`` stops at ``data: [DONE]``; the chunked terminator (and any
    trailing event) is still unread at that point.  Reusing the connection
    without consuming it raises ``ResponseNotReady`` and leaves the serve with
    a cancelled request.  The read is bounded so a serve that ends ``[DONE]``
    without closing the body cannot stall the probe.
    """
    sock = getattr(conn, "sock", None)
    old_timeout = sock.gettimeout() if sock is not None else None
    try:
        if sock is not None:
            sock.settimeout(DRAIN_TIMEOUT_S)
        resp.read()
        return True
    except Exception:  # noqa: BLE001 - an undrainable response is just not reusable
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        if sock is not None and old_timeout is not None:
            try:
                sock.settimeout(old_timeout)
            except Exception:  # noqa: BLE001
                pass


def failed_turn(turn: int, label: str, body: dict, error: str) -> dict:
    """A turn that never produced a response, in the same shape as one_turn."""
    return {
        "turn": turn,
        "label": label,
        "status": None,
        "error": error,
        "request_sha256": canonical_sha256(body),
        "first_event_s": None,
        "ttft_s": None,
        "wall_s": None,
        "prompt_tokens": None,
        "cached_tokens": None,
        "completion_tokens": None,
        "finish_reason": "",
        "response_id": "",
        "usage": None,
        "content": "",
        "stream_complete": False,
        "connection_reusable": False,
        "sse_file": None,
        "request_file": None,
    }


def one_turn(
    conn: http.client.HTTPConnection,
    body: dict,
    api_key: str | None,
    outdir: str,
    turn: int,
    stem: str | None = None,
) -> dict:
    stem = stem or "turn%d" % turn
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    started = time.monotonic()
    conn.request("POST", "/v1/chat/completions", body=payload, headers=_headers(api_key))
    resp = conn.getresponse()

    first_event = None
    ttft = None
    usage = None
    response_id = ""
    finish_reason = ""
    parts: list[str] = []
    sse_lines: list[str] = []
    saw_done = False
    reusable = False

    try:
        while True:
            raw = resp.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            sse_lines.append(line)
            if not line.startswith("data:"):
                continue
            data = line[len("data:") :].strip()
            if data == "[DONE]":
                saw_done = True
                break
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if first_event is None:
                first_event = time.monotonic() - started
            response_id = str(obj.get("id") or response_id)
            if isinstance(obj.get("usage"), dict):
                usage = obj["usage"]
            for choice in obj.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content") or delta.get("reasoning_content") or ""
                if text:
                    if ttft is None:
                        ttft = time.monotonic() - started
                    parts.append(text)
                if choice.get("finish_reason"):
                    finish_reason = str(choice["finish_reason"])
    finally:
        wall = time.monotonic() - started
        reusable = _drain_response(resp, conn)

    with open(os.path.join(outdir, stem + ".sse.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(sse_lines) + "\n")
    meta = dict(body)
    meta["messages"] = json.loads(json.dumps(meta["messages"]))
    for part in meta["messages"][0]["content"]:
        if part.get("type") == "image_url":
            part["image_url"]["url"] = "<image:%d bytes>" % len(base64.b64decode(
                part["image_url"]["url"].split(",", 1)[1]
            ))
    with open(os.path.join(outdir, stem + ".request.json"), "w", encoding="utf-8") as fh:
        json.dump({"request_sha256": canonical_sha256(body), "body": meta}, fh, indent=2, sort_keys=True)
        fh.write("\n")

    error = ""
    if resp.status != 200:
        error = "HTTP %d: %s" % (resp.status, " ".join(parts)[:300])
    elif not saw_done:
        error = "stream ended before [DONE] after %d content chars" % len("".join(parts))
    return {
        "turn": turn,
        "status": resp.status,
        "error": error,
        "request_sha256": canonical_sha256(body),
        "first_event_s": round(first_event, 6) if first_event is not None else None,
        "ttft_s": round(ttft, 6) if ttft is not None else None,
        "wall_s": round(wall, 6),
        "prompt_tokens": int(usage["prompt_tokens"]) if isinstance(usage, dict) and usage.get("prompt_tokens") is not None else None,
        "cached_tokens": cached_tokens(usage),
        "completion_tokens": int(usage["completion_tokens"]) if isinstance(usage, dict) and usage.get("completion_tokens") is not None else None,
        "finish_reason": finish_reason,
        "response_id": response_id,
        "usage": usage,
        "content": "".join(parts).strip(),
        "stream_complete": saw_done,
        "connection_reusable": reusable,
        "sse_file": stem + ".sse.txt",
        "request_file": stem + ".request.json",
    }


def _result(*, started_at: str, base_url: str, model: str | None, max_tokens: int,
            image_a: bytes | None, image_a_prime: bytes | None, turns: list[dict],
            fatal_error: str = "") -> dict:
    errors = [t["error"] for t in turns if t["error"]]
    if fatal_error:
        errors.append(fatal_error)
    result = {
        "probe": "picom-image-prefix-probe",
        "version": VERSION,
        "started_at": started_at,
        "updated_at": _now(),
        "base_url": base_url,
        "model": model,
        "prompt": PROMPT,
        "temperature": 0,
        "max_tokens": max_tokens,
        "image_size": [SIZE, SIZE],
        "image_a_sha256": hashlib.sha256(image_a).hexdigest() if image_a is not None else None,
        "image_a_prime_sha256": hashlib.sha256(image_a_prime).hexdigest() if image_a_prime is not None else None,
        "changed_pixel": {
            "count": 1,
            "at": [CHANGED_PIXEL[0], CHANGED_PIXEL[1]],
            "from": list(CHANGED_PIXEL[2]),
            "to": list(CHANGED_PIXEL[3]),
        },
        "turns": turns,
        "verdict": verdict([t["cached_tokens"] for t in turns], errors),
        "server_side_cross_checks": [
            "rank-0 engine per-request line: 'reused <n> (live)' on the repeat and 'reused 0 (cold)' on first use; record the one-pixel turn's reused count too",
            "dsfront match plan: 'it shares <n> of <n> bytes, <n> ids in common' on the repeat, and the plan on the one-pixel turn",
            "if the pin's interval 'stats:' line carries kv_hit, record it for the interval containing each turn",
        ],
    }
    if fatal_error:
        result["fatal_error"] = fatal_error
    return result


def _write_json(outdir: str, payload: dict) -> str:
    """Atomically rewrite the receipt so a reader never sees a partial turn."""
    os.makedirs(outdir, exist_ok=True)
    path = os.path.join(outdir, "image-prefix-probe.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def run_probe(base_url: str, model: str | None, api_key: str | None, outdir: str,
              max_tokens: int, timeout: float, wait_for_ready_s: float = 0.0) -> dict:
    os.makedirs(outdir, exist_ok=True)
    started_at = _now()
    if wait_for_ready_s and wait_for_ready_s > 0:
        model = wait_for_ready(base_url, api_key, wait_for_ready_s, model)
        print("serve ready: %s" % model, flush=True)
    image_a = png_bytes(False)
    image_a_prime = png_bytes(True)
    for name, blob in (("image_a.png", image_a), ("image_a_prime.png", image_a_prime)):
        with open(os.path.join(outdir, name), "wb") as fh:
            fh.write(blob)

    conn, _ = _open_connection(base_url, timeout)
    try:
        if not model:
            model = served_id(conn, api_key, timeout)
    except Exception:
        conn.close()
        raise
    bodies = [
        request_body(model, image_a, max_tokens),
        request_body(model, image_a, max_tokens),
        request_body(model, image_a_prime, max_tokens),
    ]
    if canonical_sha256(bodies[0]) != canonical_sha256(bodies[1]):
        raise AssertionError("turn 1 and turn 2 requests are not byte-identical")
    if canonical_sha256(bodies[1]) == canonical_sha256(bodies[2]):
        raise AssertionError("the one-pixel image did not change the request bytes")

    labels = ["image_a_first", "image_a_repeat", "image_a_one_pixel_changed"]
    turns: list[dict] = []

    def snapshot() -> dict:
        return _result(started_at=started_at, base_url=base_url, model=model,
                       max_tokens=max_tokens, image_a=image_a,
                       image_a_prime=image_a_prime, turns=turns)

    try:
        for idx, (label, body) in enumerate(zip(labels, bodies), start=1):
            print("turn %d/%d: %s ..." % (idx, len(labels), label), flush=True)
            info = None
            for attempt in (1, 2):
                if attempt > 1:
                    # The failed attempt may have left the connection unusable.
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                    conn, _ = _open_connection(base_url, timeout)
                stem = "turn%d" % idx if attempt == 1 else "turn%d-retry" % idx
                try:
                    info = one_turn(conn, body, api_key, outdir, idx, stem)
                except Exception as exc:  # noqa: BLE001 - one turn must not end the run
                    info = failed_turn(idx, label, body,
                                       "%s: %s" % (type(exc).__name__, exc))
                info["attempt"] = attempt
                if not info["error"]:
                    break
                print("  attempt %d/2 failed: %s" % (attempt, info["error"]), flush=True)
            info["label"] = label
            turns.append(info)
            print(
                "  status=%s ttft=%ss cached=%s prompt=%s completion=%s"
                % (info["status"], info["ttft_s"], info["cached_tokens"],
                   info["prompt_tokens"], info["completion_tokens"]),
                flush=True,
            )
            snap = snapshot()
            _write_json(outdir, snap)
            print("  verdict-so-far: %s" % snap["verdict"]["code"], flush=True)
            if not info.get("connection_reusable", False):
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn, _ = _open_connection(base_url, timeout)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        # A partial run still leaves the transcript, request hashes and a
        # verdict in the receipt; never exit with no JSON.
        _write_json(outdir, snapshot())
    return snapshot()


def selftest() -> int:
    raw_a = raw_rgb(False)
    raw_b = raw_rgb(True)
    assert changed_pixel_count(raw_a, raw_b) == 1, "one-pixel fixture is not one pixel"
    a, b = png_bytes(False), png_bytes(True)
    assert a == png_bytes(False) and b == png_bytes(True), "PNG generation is not deterministic"
    assert a.startswith(PNG_MAGIC) and a[12:16] == b"IHDR"
    width, height = struct.unpack(">II", a[16:24])
    assert (width, height) == (SIZE, SIZE), "PNG dimensions drifted"
    assert a != b, "image A and A' are byte-identical"
    body_a = request_body("m", a, 32)
    body_b = request_body("m", b, 32)
    assert canonical_sha256(body_a) == canonical_sha256(request_body("m", a, 32))
    assert canonical_sha256(body_a) != canonical_sha256(body_b)
    assert verdict([0, 0, 0], [] )["code"] == "pin_does_not_reuse_image_prefix"
    assert verdict([0, 512, 0], [])["code"] == "pin_reuses_image_prefix"
    assert verdict([0, 512, 512], [])["code"] == "text_prefix_only"
    assert verdict([0, 512, 500], [])["cached_repeat_minus_one_pixel"] == 12
    assert verdict([0, 512, 600], [])["code"] == "control_inconsistent"
    assert verdict([0, None, 0], [])["code"] == "inconclusive"
    assert verdict([0, 512, None], [])["code"] == "repeated_hit_unseparated"
    assert verdict([0, 0, 0], ["HTTP 500"])["code"] == "incomplete"
    assert cached_tokens({"prompt_tokens_details": {"cached_tokens": 4752}}) == 4752
    assert cached_tokens({"prompt_tokens": 10}) is None
    failed = failed_turn(2, "image_a_repeat", body_a, "ResponseNotReady: Request-sent")
    assert failed["cached_tokens"] is None and failed["stream_complete"] is False
    assert failed["request_sha256"] == canonical_sha256(body_a)
    assert verdict([0, failed["cached_tokens"], 0], [failed["error"]])["code"] == "incomplete"
    print("selftest: PASS (deterministic PNG pair, exactly one changed pixel, "
          "identical request bytes, verdict mapping with the one-pixel control, "
          "cached-token extraction, failed-turn containment)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--base-url", help="serve root, e.g. http://127.0.0.1:8000")
    ap.add_argument("--model", default=None, help="served id; default reads /v1/models")
    ap.add_argument("--api-key", default=None, help="bearer token; never printed")
    ap.add_argument("--api-key-env", default=None,
                    help="read the bearer token from this variable (keeps it off argv)")
    ap.add_argument("--outdir", help="receipt directory for images, SSE transcripts and the JSON")
    ap.add_argument("--max-tokens", type=int, default=32, help="fixed decode budget per turn")
    ap.add_argument("--timeout", type=float, default=300.0)
    ap.add_argument("--wait-for-ready", type=float, default=0.0, metavar="SECONDS",
                    help="poll /v1/models up to this long before turn 1 (pre_exec background launch)")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--version", action="version", version="picom-image-prefix-probe " + VERSION)
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    if not args.base_url or not args.outdir:
        print("--base-url and --outdir are required", file=sys.stderr)
        return 2
    key = args.api_key or (os.environ.get(args.api_key_env) if args.api_key_env else None)
    try:
        res = run_probe(args.base_url, args.model, key, args.outdir,
                        args.max_tokens, args.timeout, args.wait_for_ready)
    except Exception as exc:  # noqa: BLE001 - an unreachable endpoint is an exit code
        error = "%s: %s" % (type(exc).__name__, exc)
        print("probe failed: %s" % error, file=sys.stderr)
        try:
            _write_json(args.outdir, _result(
                started_at=_now(), base_url=args.base_url, model=args.model,
                max_tokens=args.max_tokens, image_a=None, image_a_prime=None,
                turns=[], fatal_error=error))
            print("receipt: %s/image-prefix-probe.json" % args.outdir, file=sys.stderr)
        except Exception as write_exc:  # noqa: BLE001
            print("could not write the failure receipt: %s" % write_exc, file=sys.stderr)
        return 1
    print()
    print("%-28s %6s %8s %8s %6s %4s" % ("turn", "status", "ttft_s", "cached", "prompt", "compl"))
    for t in res["turns"]:
        print("%-28s %6s %8s %8s %6s %4s" % (
            t["label"], t["status"],
            "-" if t["ttft_s"] is None else t["ttft_s"],
            "-" if t["cached_tokens"] is None else t["cached_tokens"],
            "-" if t["prompt_tokens"] is None else t["prompt_tokens"],
            "-" if t["completion_tokens"] is None else t["completion_tokens"],
        ))
    print()
    print("verdict: %s" % res["verdict"]["code"])
    print("  %s" % res["verdict"]["statement"])
    print("  cross-check the boot's harvested serve log for rank 0's 'reused N (live|cold)'")
    print("  per-request lines and dsfront's 'it shares ... ids in common' plan for these turns.")
    print("receipt: %s/image-prefix-probe.json" % args.outdir)
    return 0 if not any(t["error"] for t in res["turns"]) else 1


if __name__ == "__main__":
    sys.exit(main())
