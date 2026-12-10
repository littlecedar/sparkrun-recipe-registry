"""Greenfield media-lane task-rate and smoke-artifact verifier."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
import struct
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
from xml.etree import ElementTree
import zlib

from autofactory.benchmarks.eval_runner import fetch_served_models


MAGIC_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpeg": (b"\xff\xd8\xff",),
    "wav": (b"RIFF",),
    "mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3"),
    "mp4": (b"ftyp",),
    "json": (b"{", b"["),
}


@dataclass(frozen=True)
class MediaTaskSample:
    task_index: int
    ok: bool
    wall_s: float
    bytes_written: int
    sha256: str = ""
    artifact_path: str = ""
    format_valid: bool = False
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_index": self.task_index,
            "ok": self.ok,
            "wall_s": round(self.wall_s, 4),
            "bytes_written": self.bytes_written,
            "sha256": self.sha256,
            "artifact_path": self.artifact_path,
            "format_valid": self.format_valid,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class MediaResult:
    ok: bool
    media_kind: str
    tasks_requested: int
    tasks_succeeded: int
    total_wall_s: float
    tasks_per_sec: float
    samples: tuple[MediaTaskSample, ...] = field(default_factory=tuple)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "media_kind": self.media_kind,
            "tasks_requested": self.tasks_requested,
            "tasks_succeeded": self.tasks_succeeded,
            "total_wall_s": round(self.total_wall_s, 4),
            "tasks_per_sec": round(self.tasks_per_sec, 4),
            "samples": [s.to_dict() for s in self.samples],
            "detail": self.detail,
        }


def _verify_svg(data: bytes) -> bool:
    """True when ``data`` is non-empty UTF-8 XML with a local-name ``svg`` root."""
    if not data:
        return False
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, UnicodeDecodeError):
        return False
    return isinstance(root.tag, str) and root.tag.rsplit("}", 1)[-1].lower() == "svg"


def verify_artifact_bytes(data: bytes, expected_format: str) -> bool:
    """Validate non-empty artifact payload against expected format header."""
    if not data:
        return False
    fmt = expected_format.strip().lower()
    if not fmt or fmt == "any":
        return len(data) > 0
    if fmt == "svg":
        return _verify_svg(data)
    if fmt == "mp4":
        return len(data) >= 12 and b"ftyp" in data[:16]
    sigs = MAGIC_SIGNATURES.get(fmt)
    if sigs is None:
        return len(data) > 0
    stripped = data.lstrip() if fmt == "json" else data
    return any(stripped.startswith(sig) for sig in sigs)


def run_media_smoke(
    *,
    media_kind: str,
    task_runner: Callable[[int, Path], bytes],
    output_dir: Path,
    num_tasks: int = 3,
    expected_format: str = "any",
) -> MediaResult:
    """Run ``num_tasks`` media generation tasks, verifying artifact bytes and computing task rate."""
    if num_tasks < 1:
        raise ValueError("num_tasks must be >= 1")
    output_dir.mkdir(parents=True, exist_ok=True)
    samples: list[MediaTaskSample] = []
    t_all = time.monotonic()

    for idx in range(num_tasks):
        t0 = time.monotonic()
        ext = expected_format if expected_format and expected_format != "any" else "bin"
        dest = output_dir / f"media-{media_kind}-{idx}.{ext}"
        try:
            payload = task_runner(idx, dest)
            if not payload and dest.is_file():
                payload = dest.read_bytes()
            elif payload and not dest.is_file():
                dest.write_bytes(payload)
            wall = max(time.monotonic() - t0, 1e-6)
            valid = verify_artifact_bytes(payload, expected_format)
            digest = hashlib.sha256(payload).hexdigest() if payload else ""
            samples.append(
                MediaTaskSample(
                    task_index=idx,
                    ok=valid,
                    wall_s=wall,
                    bytes_written=len(payload),
                    sha256=digest,
                    artifact_path=str(dest),
                    format_valid=valid,
                    detail="" if valid else f"artifact failed {expected_format} validation ({len(payload)} bytes)",
                )
            )
        except Exception as exc:
            wall = max(time.monotonic() - t0, 1e-6)
            samples.append(
                MediaTaskSample(
                    task_index=idx,
                    ok=False,
                    wall_s=wall,
                    bytes_written=0,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            )

    total_wall = max(time.monotonic() - t_all, 1e-6)
    succeeded = sum(1 for s in samples if s.ok)
    ok = succeeded == num_tasks and total_wall > 0.0
    first_err = next((s.detail for s in samples if not s.ok and s.detail), "")
    return MediaResult(
        ok=ok,
        media_kind=media_kind,
        tasks_requested=num_tasks,
        tasks_succeeded=succeeded,
        total_wall_s=total_wall,
        tasks_per_sec=succeeded / total_wall,
        samples=tuple(samples),
        detail=first_err,
    )


def http_media_task(
    endpoint: str,
    path: str,
    payload_bytes: bytes,
    *,
    content_type: str = "application/json",
    api_key: str = "",
    timeout: float = 120.0,
) -> Callable[[int, Path], bytes]:
    """Build a ``task_runner`` that POSTs to an HTTP media endpoint and returns raw bytes."""
    url = f"{endpoint.rstrip('/')}/{path.lstrip('/')}"

    def _run(_idx: int, dest: Path) -> bytes:
        headers = {"Content-Type": content_type}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        dest.write_bytes(data)
        return data

    return _run


# ---------------------------------------------------------------------------
# Real media task runners.
#
# A media cell is only measurable when a real request produced a real artifact.
# The surfaces below are the lane's shipped contracts, in probe order per
# runtime; the first one that answers with a valid artifact is the task that
# ran (recorded as ``task_surface``). A runtime with no entry here fails closed
# with ``MediaTaskUnavailable`` instead of passing an empty artifact.
# ---------------------------------------------------------------------------

MEDIA_TASK_TIMEOUT_S = 600.0

MEDIA_SCRIPT_PROMPT = "a solid red square centered on a white background"
MEDIA_SPEECH_TEXT = "The quick brown fox jumps over the lazy dog."
MEDIA_VISION_PROMPT = "Reply with the single word OK."
MEDIA_SVG_PROMPT = (
    "Write a minimal SVG: a red circle on a white background. "
    "Reply with the SVG only, inside a ```svg fenced block."
)
MEDIA_OCR_PROMPT = "Extract all text from this image. Reply with only the extracted text."
MEDIA_OCR_TEXT = "SPARKRUN"
# The image-to-SVG checkpoint's own prompt form (README: prompt="<image> SVG:").
MEDIA_SVG_IMAGE_PROMPT = "<image> SVG:"
# The card is a single 2048 x 2048 global view; the probe redraws this
# deterministic white field with a black border and diagonals.
MEDIA_SVG_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "svg-probe-2048.png"

# 5x7 glyphs for the OCR fixture (only the letters MEDIA_OCR_TEXT needs).
_GLYPHS_5X7: dict[str, tuple[str, ...]] = {
    "S": ("01111", "10000", "10000", "01110", "00001", "00001", "11110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "U": ("10001", "10001", "10001", "10001", "10001", "10001", "01110"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
}

# Artifact names a custom launcher's /generate response may carry (suffix match).
MEDIA_ARTIFACT_SUFFIXES = (
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".mp4",
    ".ply",
    ".wav",
    ".flac",
    ".glb",
    ".svg",
)

# Keyed by the recipe's ``runtime:``. Every vLLM-family media arm (stock vLLM,
# vllm-omni, and the diffusers/ComfyUI script lanes launched under the vllm
# distribution contract) is probed in this order; an unknown runtime has no
# known media task.
MEDIA_RUNTIME_SURFACES: dict[str, tuple[str, ...]] = {
    "vllm": ("script_generate", "openai_speech", "openai_images", "openai_chat_vision"),
}

# Served-model classes whose chat surface has its own shape. A model whose id
# carries one of these markers never sees the generic image-probe task: the
# image-to-SVG class needs the README's image prompt form, and an OCR model
# needs an image that actually contains text. Order is priority.
MEDIA_MODEL_SURFACES: tuple[tuple[str, str], ...] = (
    ("svg", "svg_image"),
    ("paddleocr", "ocr_chat"),
)


def classify_media_model(model_id: str) -> str:
    """Return the task-shape surface for a served model id, or ``""`` when unclassified."""
    name = model_id.strip().lower()
    for marker, surface in MEDIA_MODEL_SURFACES:
        if marker in name:
            return surface
    return ""


class MediaTaskUnavailable(RuntimeError):
    """No known media task for this runtime, or none of its surfaces answered."""


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def _png_from_raw(width: int, height: int, raw: bytes) -> bytes:
    """Assemble an 8-bit RGB PNG from already-filtered rows."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", zlib.compress(raw, 9))
        + _png_chunk(b"IEND", b"")
    )


def png_bytes(width: int = 32, height: int = 32, rgb: tuple[int, int, int] = (220, 30, 30)) -> bytes:
    """Encode a solid-color RGB PNG with the stdlib (fixture for vision/readiness probes)."""
    raw = (b"\x00" + bytes(rgb) * width) * height
    return _png_from_raw(width, height, raw)


def text_png(text: str, *, scale: int = 16, margin: int = 16, spacing: int = 8) -> bytes:
    """Render 5x7 uppercase glyphs into a black-on-white PNG (an image that actually has text)."""
    glyphs: list[tuple[str, ...]] = []
    for char in text.upper():
        if char == " ":
            glyphs.append(("00000",) * 7)
            continue
        glyph = _GLYPHS_5X7.get(char)
        if glyph is None:
            raise ValueError(f"no 5x7 glyph for {char!r} in the OCR fixture")
        glyphs.append(glyph)
    glyph_w, glyph_h = 5 * scale, 7 * scale
    width = 2 * margin + len(glyphs) * glyph_w + max(len(glyphs) - 1, 0) * spacing
    height = 2 * margin + glyph_h
    background = bytes((255, 255, 255))
    rows = [bytearray(background * width) for _ in range(height)]
    for index, glyph in enumerate(glyphs):
        x0 = margin + index * (glyph_w + spacing)
        for row_index, bits in enumerate(glyph):
            for col_index, bit in enumerate(bits):
                if bit != "1":
                    continue
                for dy in range(scale):
                    row = rows[margin + row_index * scale + dy]
                    start = (x0 + col_index * scale) * 3
                    row[start : start + 3 * scale] = bytes((0, 0, 0)) * scale
    raw = b"".join(b"\x00" + bytes(row) for row in rows)
    return _png_from_raw(width, height, raw)


def png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read width/height from a PNG IHDR; ``None`` when the header is unusable."""
    if len(data) < 24 or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", data[16:24])
    return (width, height) if width > 0 and height > 0 else None


def _http_bytes(
    url: str, payload: dict[str, Any] | None, *, timeout_s: float
) -> tuple[int, bytes, str]:
    """One HTTP request with a socket timeout; returns (status, body, error)."""
    headers = {"Accept": "*/*"}
    data: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.status, resp.read(), ""
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(4000)
        except Exception:  # noqa: BLE001 - the error body is best effort
            body = b""
        return exc.code, body, f"HTTP {exc.code}"
    except Exception as exc:  # noqa: BLE001 - transport/timeout surfaces as an error
        return 0, b"", f"{type(exc).__name__}: {exc}"


def _error_text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")[:300].strip()


def _json_payload(raw: bytes, surface: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ValueError(f"{surface} returned invalid JSON ({len(raw)} bytes): {exc}")
    if not isinstance(payload, dict):
        raise ValueError(f"{surface} returned {type(payload).__name__}, expected a JSON object")
    return payload


def _first_named_artifact(payload: Any) -> str:
    """Find the first string value naming a media artifact (recursive, bounded by payload size)."""
    if isinstance(payload, dict):
        for value in payload.values():
            found = _first_named_artifact(value)
            if found:
                return found
    elif isinstance(payload, list):
        for value in payload:
            found = _first_named_artifact(value)
            if found:
                return found
    elif isinstance(payload, str):
        if payload.split("?", 1)[0].lower().endswith(MEDIA_ARTIFACT_SUFFIXES):
            return payload
    return ""


def _validate_image(data: bytes, surface: str) -> bytes:
    if data.startswith(b"\xff\xd8\xff"):
        return data
    dims = png_dimensions(data)
    if dims is None:
        raise ValueError(f"{surface} returned {len(data)} bytes without a PNG/JPEG image header")
    return data


def _require_model(model_id: str, surface: str) -> str:
    if not model_id:
        raise ValueError(f"{surface} needs a served model id; /v1/models returned none")
    return model_id


def _script_generate(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """The lane's custom-launcher contract: one ``POST /generate`` with only required fields."""
    status, raw, err = _http_bytes(
        f"{endpoint.rstrip('/')}/generate",
        {"prompt": MEDIA_SCRIPT_PROMPT, "seed": 42},
        timeout_s=timeout_s,
    )
    if status != 200:
        raise ValueError(f"/generate failed: {err or f'HTTP {status}'} {_error_text(raw)}".strip())
    payload = _json_payload(raw, "/generate")
    artifact = _first_named_artifact(payload)
    if not artifact:
        raise ValueError(
            "/generate returned no artifact path (keys: "
            + ", ".join(sorted(payload))[:200]
            + "); nothing was rendered"
        )
    return raw


def _openai_speech(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """One small OpenAI-compatible speech render; the artifact is raw WAV."""
    model = _require_model(model_id, "/v1/audio/speech")
    status, raw, err = _http_bytes(
        f"{endpoint.rstrip('/')}/v1/audio/speech",
        {"model": model, "input": MEDIA_SPEECH_TEXT, "seed": 0, "response_format": "wav"},
        timeout_s=timeout_s,
    )
    if status != 200:
        raise ValueError(f"/v1/audio/speech failed: {err or f'HTTP {status}'} {_error_text(raw)}".strip())
    if not (raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"):
        raise ValueError(f"/v1/audio/speech returned {len(raw)} bytes without a RIFF/WAVE header")
    return raw


def _openai_images(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """One small OpenAI-compatible image render; the artifact is decoded PNG/JPEG bytes."""
    model = _require_model(model_id, "/v1/images/generations")
    status, raw, err = _http_bytes(
        f"{endpoint.rstrip('/')}/v1/images/generations",
        {
            "model": model,
            "prompt": MEDIA_SCRIPT_PROMPT,
            "n": 1,
            "size": "512x512",
            "seed": 42,
            "response_format": "b64_json",
        },
        timeout_s=timeout_s,
    )
    if status != 200:
        raise ValueError(f"/v1/images/generations failed: {err or f'HTTP {status}'} {_error_text(raw)}".strip())
    if raw.startswith(b"\x89PNG") or raw.startswith(b"\xff\xd8\xff"):
        return _validate_image(raw, "/v1/images/generations")
    payload = _json_payload(raw, "/v1/images/generations")
    entries = payload.get("data")
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        raise ValueError("/v1/images/generations returned no data[0]")
    entry = entries[0]
    b64 = entry.get("b64_json")
    if isinstance(b64, str) and b64:
        try:
            return _validate_image(base64.b64decode(b64), "/v1/images/generations")
        except ValueError as exc:
            raise ValueError(f"/v1/images/generations b64_json is not an image: {exc}")
    url = entry.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        status2, raw2, err2 = _http_bytes(url, None, timeout_s=timeout_s)
        if status2 != 200:
            raise ValueError(f"image url fetch failed: {err2 or f'HTTP {status2}'}")
        return _validate_image(raw2, "/v1/images/generations")
    raise ValueError("/v1/images/generations returned neither b64_json nor a fetchable url")


def _chat_completion(
    endpoint: str, body: dict[str, Any], *, timeout_s: float, surface: str
) -> tuple[bytes, str, str]:
    """POST one chat completion; return (raw JSON, assistant content, reasoning content)."""
    status, raw, err = _http_bytes(
        f"{endpoint.rstrip('/')}/v1/chat/completions", body, timeout_s=timeout_s
    )
    if status != 200:
        raise ValueError(f"{surface} failed: {err or f'HTTP {status}'} {_error_text(raw)}".strip())
    payload = _json_payload(raw, surface)
    choices = payload.get("choices")
    message = choices[0].get("message") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    message = message if isinstance(message, dict) else {}
    content = message.get("content") if isinstance(message.get("content"), str) else ""
    reasoning = message.get("reasoning_content") if isinstance(message.get("reasoning_content"), str) else ""
    return raw, content, reasoning


def _require_reply_content(content: str, reasoning: str, surface: str) -> str:
    """Return non-empty assistant content; distinguish an empty message from a reasoning-only reply."""
    if content.strip():
        return content
    if reasoning.strip():
        raise ValueError(
            f"{surface} returned reasoning_content but no content "
            f"({len(reasoning)} chars): reasoning-only reply"
        )
    raise ValueError(f"{surface} returned an empty assistant message")


def _openai_chat_vision(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """One image-in chat request; the artifact is a non-empty assistant reply."""
    model = _require_model(model_id, "/v1/chat/completions")
    image_url = "data:image/png;base64," + base64.b64encode(png_bytes()).decode("ascii")
    raw, content, reasoning = _chat_completion(
        endpoint,
        {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": MEDIA_VISION_PROMPT},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ],
                }
            ],
            "max_tokens": 256,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
        timeout_s=timeout_s,
        surface="/v1/chat/completions",
    )
    if not (content.strip() or reasoning.strip()):
        raise ValueError("/v1/chat/completions returned an empty assistant message")
    return raw


_SVG_DOCUMENT_RE = re.compile(r"<svg\b.*?</svg\s*>", re.IGNORECASE | re.DOTALL)
_SVG_ELEMENT_RE = re.compile(
    r"<\s*(?:svg|g|defs|path|rect|circle|ellipse|line|polyline|polygon|text|tspan|use|symbol|"
    r"style|mask|marker|pattern|clipPath|linearGradient|radialGradient|stop|filter|"
    r"foreignObject|image|title|desc|metadata)\b",
    re.IGNORECASE,
)
_SVG_OPENER = '<svg xmlns="http://www.w3.org/2000/svg">'


def _parse_svg(document: str, surface: str) -> None:
    """Raise unless ``document`` parses as XML with an ``svg`` root."""
    try:
        root = ElementTree.fromstring(document)
    except ElementTree.ParseError as exc:
        raise ValueError(
            f"{surface} reply is not well-formed SVG ({exc}): {document.strip()[:120]!r}"
        ) from None
    if not str(root.tag).lower().endswith("svg"):
        raise ValueError(f"{surface} reply parsed as XML but the root is {root.tag!r}, not <svg>")


def _svg_document(text: str, surface: str) -> str:
    """Validate a reply as SVG and return the document.

    A complete document is returned as-is; a continuation of a prefilled
    opener (Unlimited-SVG's own prompt form) is rebuilt with the opener before
    parsing. Either way the caller gets bytes that parse as a root ``svg``.
    """
    match = _SVG_DOCUMENT_RE.search(text)
    if match:
        document = match.group()
        _parse_svg(document, surface)
        return document
    if not _SVG_ELEMENT_RE.search(text):
        raise ValueError(
            f"{surface} reply is not SVG (no SVG element found, {len(text)} chars): "
            f"{text.strip()[:120]!r}"
        )
    body = text.strip()
    suffix = "" if body.lower().endswith("</svg>") else "</svg>"
    document = _SVG_OPENER + body + suffix
    _parse_svg(document, surface)
    return document


def _svg_chat(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """Text-to-SVG: a text-only prompt; the reply must be a well-formed SVG document."""
    model = _require_model(model_id, "svg_chat")
    raw, content, reasoning = _chat_completion(
        endpoint,
        {
            "model": model,
            "messages": [{"role": "user", "content": MEDIA_SVG_PROMPT}],
            "max_tokens": 1024,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
        timeout_s=timeout_s,
        surface="svg_chat",
    )
    return _svg_document(_require_reply_content(content, reasoning, "svg_chat"), "svg_chat").encode()


def _svg_image_chat(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """Image-to-SVG: the README's image form and ``SVG:`` prompt; reply must be well-formed SVG."""
    model = _require_model(model_id, "svg_image")
    image_url = "data:image/png;base64," + base64.b64encode(MEDIA_SVG_FIXTURE.read_bytes()).decode("ascii")
    raw, content, reasoning = _chat_completion(
        endpoint,
        {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image_url}},
                        {"type": "text", "text": MEDIA_SVG_IMAGE_PROMPT},
                    ],
                }
            ],
            "max_tokens": 30000,
            "temperature": 0.0,
            "top_p": 1.0,
            "top_k": 0,
            "repetition_penalty": 1.0,
        },
        timeout_s=timeout_s,
        surface="svg_image",
    )
    return _svg_document(
        _require_reply_content(content, reasoning, "svg_image"), "svg_image"
    ).encode()


def _ocr_chat(endpoint: str, model_id: str, timeout_s: float) -> bytes:
    """OCR class: an image with rendered text; the reply must transcribe the known string."""
    model = _require_model(model_id, "ocr_chat")
    image_url = "data:image/png;base64," + base64.b64encode(text_png(MEDIA_OCR_TEXT)).decode("ascii")
    raw, content, reasoning = _chat_completion(
        endpoint,
        {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image_url}},
                        {"type": "text", "text": MEDIA_OCR_PROMPT},
                    ],
                }
            ],
            "max_tokens": 512,
            "temperature": 0.0,
            "chat_template_kwargs": {"enable_thinking": False},
        },
        timeout_s=timeout_s,
        surface="ocr_chat",
    )
    text = _require_reply_content(content, reasoning, "ocr_chat")
    normalized = "".join(text.split()).upper()
    if MEDIA_OCR_TEXT not in normalized:
        raise ValueError(
            f"ocr_chat reply did not contain the rendered text {MEDIA_OCR_TEXT!r} "
            f"({len(text)} chars): {text.strip()[:120]!r}"
        )
    return raw


_MEDIA_SURFACE_RUNNERS: dict[str, Callable[[str, str, float], bytes]] = {
    "script_generate": _script_generate,
    "openai_speech": _openai_speech,
    "openai_images": _openai_images,
    "openai_chat_vision": _openai_chat_vision,
    "svg_chat": _svg_chat,
    "svg_image": _svg_image_chat,
    "ocr_chat": _ocr_chat,
}


def _with_deadline(fn: Callable[[], bytes], timeout_s: float) -> bytes:
    """Run ``fn`` with a hard wall-clock cap (the request's own socket timeout bounds the thread)."""
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller
            box["error"] = exc

    worker = threading.Thread(target=_target, name="media-task", daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise TimeoutError(f"media task exceeded hard timeout {timeout_s:.0f}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


class MediaTaskPlan:
    """A ``run_media_smoke`` task runner that resolves and repeats one real media task."""

    def __init__(
        self,
        *,
        runtime: str,
        endpoint: str,
        model_id: str,
        surfaces: tuple[str, ...],
        timeout_s: float,
        expected_format: str = "any",
    ) -> None:
        self.runtime = runtime
        self.endpoint = endpoint
        self.model_id = model_id
        self.surfaces = surfaces
        self.timeout_s = timeout_s
        self.expected_format = expected_format
        # Filled in by the first successful task / the failed probe, for receipts.
        self.surface = ""
        self.attempt_errors: list[str] = []

    def __call__(self, _idx: int, _dest: Path) -> bytes:
        return _with_deadline(self._task, self.timeout_s)

    def _task(self) -> bytes:
        deadline = time.monotonic() + self.timeout_s
        if self.surface:
            remaining = max(deadline - time.monotonic(), 0.1)
            return _MEDIA_SURFACE_RUNNERS[self.surface](self.endpoint, self.model_id, remaining)
        errors: list[str] = []
        for surface in self.surfaces:
            remaining = max(deadline - time.monotonic(), 0.1)
            try:
                data = _MEDIA_SURFACE_RUNNERS[surface](self.endpoint, self.model_id, remaining)
            except Exception as exc:  # noqa: BLE001 - a dead surface falls through to the next
                errors.append(f"{surface}: {exc}")
                continue
            self.surface = surface
            self.attempt_errors = errors
            return data
        self.attempt_errors = errors
        raise MediaTaskUnavailable(
            f"no media surface answered on {self.endpoint} (runtime {self.runtime!r}): "
            + "; ".join(errors)
        )


def has_media_runner(runtime: str) -> bool:
    """True when this runtime has a declared media task surface (``plan_media_task`` will not raise)."""
    return runtime.strip().lower() in MEDIA_RUNTIME_SURFACES


def plan_media_task(
    *,
    runtime: str,
    endpoint: str,
    model_id: str = "",
    timeout_s: float = MEDIA_TASK_TIMEOUT_S,
) -> MediaTaskPlan:
    """Resolve the media task runner for ``runtime``; fail closed when there is none."""
    normalized = runtime.strip().lower()
    surfaces = MEDIA_RUNTIME_SURFACES.get(normalized)
    if not surfaces:
        raise MediaTaskUnavailable(
            f"no media task runner for runtime {runtime!r}"
            f" (known: {', '.join(sorted(MEDIA_RUNTIME_SURFACES))})"
        )
    resolved = model_id.strip()
    ok, models, _err = fetch_served_models(endpoint, timeout=min(timeout_s, 30.0))
    if ok and models:
        resolved = models[0]
    shape = classify_media_model(resolved)
    if shape:
        # A known chat-shape class takes its own task, never the generic image probe.
        surfaces = (shape,)
    return MediaTaskPlan(
        runtime=normalized,
        endpoint=endpoint.rstrip("/"),
        model_id=resolved,
        surfaces=surfaces,
        timeout_s=timeout_s,
        expected_format="svg" if shape in ("svg_image", "svg_chat") else "any",
    )
