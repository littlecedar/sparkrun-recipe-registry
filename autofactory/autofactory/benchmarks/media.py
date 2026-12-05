"""Greenfield media-lane task-rate and smoke-artifact verifier."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import time
from typing import Any, Callable
import urllib.error
import urllib.request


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


def verify_artifact_bytes(data: bytes, expected_format: str) -> bool:
    """Validate non-empty artifact payload against expected format header."""
    if not data:
        return False
    fmt = expected_format.strip().lower()
    if not fmt or fmt == "any":
        return len(data) > 0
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
