"""A receipt's persisted log pair (``run.log`` + ``run.heartbeat.jsonl``) for the TUI.

Why this exists. The queue viewer shows a stage run's log through the daemon's log
channel, which only exists while that run is live. A receipt's artifacts outlive it,
and the verdict over them is a rule this project does not own: ``tools/run-log-state.py``
prints exactly one word from those two files, so the viewer loads that tool as a module
and reads the frames through it rather than re-deriving the rule here. Only the
byte-offset tail lives in this module, because the view needs it to append instead of
re-rendering.

``tools/`` is a sibling of this uv project, so a standalone checkout has no tool: the
verdict then reads ``?`` and the index still lists the receipts it can find.
"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_MISSING = object()
_state_tool: Any = _MISSING


def _tool_candidates() -> list[Path]:
    env = os.environ.get("AUTOFACTORY_RUN_LOG_STATE", "").strip()
    out = [Path(env).expanduser()] if env else []
    # autofactory/autofactory/receiptlog.py -> the registry clone this project lives in
    out.append(Path(__file__).resolve().parents[2] / "tools" / "run-log-state.py")
    out.append(Path.cwd() / "tools" / "run-log-state.py")
    return out


def state_tool() -> Any:
    """``tools/run-log-state.py`` as a module, or None when this checkout lacks it."""
    global _state_tool
    if _state_tool is not _MISSING:
        return _state_tool
    _state_tool = None
    for candidate in _tool_candidates():
        if not candidate.is_file():
            continue
        spec = importlib.util.spec_from_file_location("autofactory_run_log_state", candidate)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _state_tool = module
        break
    return _state_tool


def read_frames(receipt: Path) -> list[dict[str, Any]]:
    """Heartbeat frames, through the tool's own reader so a display cannot disagree."""
    tool = state_tool()
    if tool is None:
        return []
    return list(tool.read_frames(receipt / "run.heartbeat.jsonl"))


def find_receipts(root: Path, depth: int = 4) -> list[Path]:
    """Receipt directories under *root*: the ones that hold a run artifact."""
    found: list[Path] = []
    base_depth = len(root.parts)
    for current, dirs, files in os.walk(root):
        here = Path(current)
        if len(here.parts) - base_depth > depth:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        if "run.log" in files or "run.heartbeat.jsonl" in files:
            found.append(here)
    return found


def index_entry(receipt: Path) -> dict[str, Any]:
    """One row: the run, the verdict over its evidence, and the heartbeat's state."""
    frames = read_frames(receipt)
    frame = frames[-1] if frames else {}
    tool = state_tool()
    result: dict[str, Any] = (
        tool.verdict(receipt)
        if tool is not None
        else {"verdict": "?", "reason": "tools/run-log-state.py not found", "evidence": {}}
    )
    evidence = result.get("evidence") or {}
    node_ev = frame.get("node_ev") or {}
    return {
        "receipt": str(receipt),
        "run": receipt.name,
        "task": str(frame.get("task") or ""),
        "verdict": str(result.get("verdict") or "?"),
        "reason": str(result.get("reason") or ""),
        "tail": str(frame.get("tail") or ""),
        "ctr": str(frame.get("ctr") or ""),
        "serve": str(frame.get("serve") or ""),
        "node": str(frame.get("node") or ""),
        "node_detail": str(node_ev.get("detail") or ""),
        "probe_s": evidence.get("age_s"),
        "heartbeat": str(frame.get("t") or ""),
    }


def build_index(roots: Sequence[Path], depth: int = 4) -> list[dict[str, Any]]:
    """Every receipt under *roots*, newest heartbeat first, one row per directory."""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in roots:
        for receipt in find_receipts(Path(root), depth=depth):
            key = str(receipt.resolve())
            if key in seen:
                continue
            seen.add(key)
            entries.append(index_entry(receipt))
    entries.sort(key=lambda entry: (entry["heartbeat"], entry["receipt"]), reverse=True)
    return entries


class Reader:
    """One ``run.log``, read from a byte offset, keeping the last *limit* lines."""

    def __init__(self, path: Path, limit: int = 4000) -> None:
        self.path = path
        self.limit = limit
        self.lines: list[str] = []
        self.offset = 0
        self._prime()

    def _prime(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        start = 0
        if size > 4 * 1024 * 1024:
            start = size - 4 * 1024 * 1024
        with self.path.open("rb") as handle:
            handle.seek(start)
            blob = handle.read()
        if start:
            blob = blob.split(b"\n", 1)[-1]
        self.offset = size
        self.lines = [line for line in blob.decode("utf-8", "replace").splitlines() if line]
        self._trim()

    def poll(self) -> list[str]:
        """Read appended bytes; returns the new lines (empty when nothing changed)."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:  # rotated by rename: the new file starts at 0
            self.offset = 0
        if size == self.offset:
            return []
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            blob = handle.read()
        self.offset += len(blob)
        new = [line for line in blob.decode("utf-8", "replace").splitlines() if line]
        if not new:
            return []
        self.lines.extend(new)
        self._trim()
        return new

    def _trim(self) -> None:
        if len(self.lines) > self.limit:
            self.lines = self.lines[-self.limit :]
