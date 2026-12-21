"""Engine stall diagnostics and benchmark-silence evidence.

vLLM's ``EngineLoopWatchdog`` (``vllm/v1/engine/stall_diagnostics.py``) logs

    Engine core has spent 61 s in one engine step without finishing;
    the engine is blocked, not idle. Loop thread stack:
    ...

once per ``VLLM_REQUEST_STALL_WARNING_S`` (default 60 s) while one engine-core
loop step is still running, and then ``Engine core <stage> finished after N s``
when the step returns.  Those warnings are not fatal: the boot is ``healthy``
and the benchmark can complete, so a ladder with tens of minutes of hidden
engine blocking otherwise passes through as a measured receipt.  This module
turns the warning vocabulary and llama-benchy's progress JSONL into one
deterministic diagnosis and writes the troubleshooting snapshot receipts and
triage read.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

# A llama-benchy progress log can legitimately be quiet while a slow prefill
# runs (a 2048-token prefill at 10 t/s is ~205 s); five minutes of complete
# silence is well past any healthy observed gap and is a stall to triage.
PROGRESS_STALL_GAP_S = 300.0
MAX_FRAMES = 6
MAX_SAMPLES = 5
MAX_STACK_LINES = 8
MAX_GAPS = 8
MAX_LINE_CHARS = 500

_WARNING_RE = re.compile(
    r"Engine core has spent\s+(\d+(?:\.\d+)?)\s*s\s+in one\s+(.+?)\s+without "
    r"finishing;\s*the engine is blocked, not idle\.",
    re.IGNORECASE,
)
_FINISHED_RE = re.compile(
    r"Engine core\s+(.+?)\s+finished after\s+(\d+(?:\.\d+)?)\s*s\b",
    re.IGNORECASE,
)
_STALLED_CORE_RE = re.compile(r"\bstalled[- ]core\b", re.IGNORECASE)
_FRAME_RE = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')
_TS_ENGINE_RE = re.compile(r"\b(\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?)\b")
_TS_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)\b")
_LOGGER_PAYLOAD_RE = re.compile(r"\[stall_diagnostics\.py:[^\]]*\]\s?(.*)$")
_ENGINE_NOISE_RE = re.compile(r"\b(?:INFO|DEBUG):?\s|GET /metrics|POST /v1/")
_VOLATILE_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso(ts: float | None) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(float(ts), timezone.utc).isoformat().replace("+00:00", "Z")


def _stamp(line: str) -> str:
    """The line's own clock, engine ``MM-DD HH:MM:SS`` or ISO, else ``""``."""
    match = _TS_ENGINE_RE.search(line)
    if match:
        return match.group(1)
    match = _TS_ISO_RE.search(line)
    return match.group(1) if match else ""


def _payload(line: str) -> str:
    """The stall logger's payload without the process/timestamp/logger prefix."""
    match = _LOGGER_PAYLOAD_RE.search(line)
    text = match.group(1) if match else line
    return text.rstrip()


def _frame_text(file_name: str, line_no: int, function: str) -> str:
    base = os.path.basename(file_name)
    return f"{base}:{line_no} {function}"


def _empty_engine() -> dict[str, Any]:
    return {
        "present": False,
        "count": 0,
        "finished_count": 0,
        "unfinished_count": 0,
        "max_spent_s": 0.0,
        "total_spent_s": 0.0,
        "first_at": "",
        "last_at": "",
        "stages": [],
        "leaf_frames": [],
        "leaf_signature": "",
        "samples": [],
        "files": [],
    }


def _empty_progress(threshold_s: float | None = None) -> dict[str, Any]:
    threshold = PROGRESS_STALL_GAP_S if threshold_s is None else float(threshold_s)
    return {
        "present": False,
        "stalled": False,
        "threshold_s": threshold,
        "max_gap_s": 0.0,
        "event_count": 0,
        "gaps": [],
        "files": [],
    }


def scan_stall_lines(lines: Iterable[str], *, source: str = "") -> dict[str, Any]:
    """Parse EngineLoopWatchdog stall diagnostics from an iterable of lines.

    Returns the summary for this source (``present`` when at least one warning
    or explicit stalled-core line was seen).  A healthy slow boot/load has no
    matching line: the engine's own watchdog only emits after a loop step has
    actually crossed its stall threshold.
    """
    summary = _empty_engine()
    warnings: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    expect_code = False

    def _finish_current() -> None:
        nonlocal current, expect_code
        if current is not None:
            warnings.append(current)
        current = None
        expect_code = False

    for raw in lines:
        line = str(raw).rstrip("\r\n")
        warn = _WARNING_RE.search(line)
        if warn:
            _finish_current()
            spent = float(warn.group(1))
            stage = " ".join(warn.group(2).split())
            current = {
                "at": _stamp(line),
                "spent_s": spent,
                "stage": stage,
                "line": _VOLATILE_ADDR_RE.sub("<addr>", " ".join(line.split()))[:MAX_LINE_CHARS],
                "frames": [],
                "stack": [],
            }
            continue
        finished = _FINISHED_RE.search(line)
        if finished:
            summary["finished_count"] += 1
            _finish_current()
            continue
        if _STALLED_CORE_RE.search(line):
            _finish_current()
            # The engine's warning vocabulary is the primary shape, but an
            # explicit stalled-core throw/line is still an unhealthy stall.
            warnings.append(
                {
                    "at": _stamp(line),
                    "spent_s": 0.0,
                    "stage": "stalled core",
                    "line": " ".join(line.split())[:MAX_LINE_CHARS],
                    "frames": [],
                    "stack": [],
                }
            )
            continue
        if current is None:
            continue
        payload = _payload(line)
        if _ENGINE_NOISE_RE.search(payload):
            expect_code = False
            continue
        frame = _FRAME_RE.search(payload)
        if frame:
            file_name, line_no, function = frame.group(1), int(frame.group(2)), frame.group(3)
            current["frames"].append(
                {"file": file_name, "line": line_no, "function": function, "code": ""}
            )
            current["stack"].append(f"{file_name}, line {line_no}, in {function}")
            if len(current["stack"]) > MAX_STACK_LINES:
                current["stack"] = current["stack"][-MAX_STACK_LINES:]
            expect_code = True
            continue
        if expect_code:
            expect_code = False
            code = payload.strip()
            if code and not code.startswith(("File \"", "Traceback", "The above")):
                if current["frames"]:
                    current["frames"][-1]["code"] = code[:240]
                current["stack"].append(code[:240])
                if len(current["stack"]) > MAX_STACK_LINES:
                    current["stack"] = current["stack"][-MAX_STACK_LINES:]
        elif payload.strip():
            current["stack"].append(payload.strip()[:240])
            if len(current["stack"]) > MAX_STACK_LINES:
                current["stack"] = current["stack"][-MAX_STACK_LINES:]
    _finish_current()

    if not warnings:
        return summary

    stages: set[str] = set()
    leaf_frames: list[str] = []
    samples: list[dict[str, Any]] = []
    total = 0.0
    max_spent = 0.0
    times: list[str] = []
    for record in warnings:
        spent = float(record.get("spent_s") or 0.0)
        total += spent
        max_spent = max(max_spent, spent)
        stage = str(record.get("stage") or "")
        if stage:
            stages.add(stage)
        at = str(record.get("at") or "")
        if at:
            times.append(at)
        frames = list(record.get("frames") or [])[-MAX_FRAMES:]
        if frames:
            leaf = frames[-1]
            text = _frame_text(str(leaf["file"]), int(leaf["line"]), str(leaf["function"]))
            if leaf.get("code"):
                text = f"{text} [{leaf['code'][:120]}]"
            if text not in leaf_frames:
                leaf_frames.append(text)
        if len(samples) < MAX_SAMPLES:
            samples.append(
                {
                    "at": at,
                    "spent_s": spent,
                    "stage": stage,
                    "line": record.get("line", ""),
                    "stack": list(record.get("stack") or [])[-MAX_STACK_LINES:],
                    "leaf": (
                        _frame_text(
                            str(frames[-1]["file"]),
                            int(frames[-1]["line"]),
                            str(frames[-1]["function"]),
                        )
                        if frames
                        else ""
                    ),
                }
            )
    summary.update(
        {
            "present": True,
            "count": len(warnings),
            "unfinished_count": len(warnings),
            "max_spent_s": max_spent,
            "total_spent_s": round(total, 3),
            "first_at": min(times) if times else "",
            "last_at": max(times) if times else "",
            "stages": sorted(stages),
            "leaf_frames": leaf_frames[:MAX_FRAMES],
            "leaf_signature": leaf_frames[0] if leaf_frames else "",
            "samples": samples,
        }
    )
    if source:
        summary["files"] = [
            {
                "path": source,
                "count": len(warnings),
                "finished_count": summary["finished_count"],
                "max_spent_s": max_spent,
                "total_spent_s": round(total, 3),
            }
        ]
    return summary


def scan_stall_text(text: str, *, source: str = "") -> dict[str, Any]:
    return scan_stall_lines(str(text).splitlines(), source=source)


def scan_stall_file(path: Path) -> dict[str, Any]:
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            return scan_stall_lines(handle, source=str(path))
    except OSError:
        return _empty_engine()


def combine_engine_summaries(summaries: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Fold per-file stall summaries into one leg/run summary."""
    out = _empty_engine()
    times: list[str] = []
    stages: set[str] = set()
    leaf_frames: list[str] = []
    samples: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for item in summaries:
        if not isinstance(item, Mapping) or not item.get("present"):
            continue
        out["present"] = True
        out["count"] += int(item.get("count") or 0)
        out["finished_count"] += int(item.get("finished_count") or 0)
        out["unfinished_count"] += int(item.get("unfinished_count") or 0)
        out["max_spent_s"] = max(out["max_spent_s"], float(item.get("max_spent_s") or 0.0))
        out["total_spent_s"] = round(
            out["total_spent_s"] + float(item.get("total_spent_s") or 0.0), 3
        )
        if item.get("first_at"):
            times.append(str(item["first_at"]))
        if item.get("last_at"):
            times.append(str(item["last_at"]))
        for stage in item.get("stages") or []:
            stages.add(str(stage))
        for frame in item.get("leaf_frames") or []:
            if str(frame) not in leaf_frames:
                leaf_frames.append(str(frame))
        for sample in item.get("samples") or []:
            if len(samples) < MAX_SAMPLES and isinstance(sample, Mapping):
                samples.append(dict(sample))
        for entry in item.get("files") or []:
            if isinstance(entry, Mapping):
                files.append(dict(entry))
    if not out["present"]:
        return out
    out["first_at"] = min(times) if times else ""
    out["last_at"] = max(times) if times else ""
    out["stages"] = sorted(stages)
    out["leaf_frames"] = leaf_frames[:MAX_FRAMES]
    out["leaf_signature"] = leaf_frames[0] if leaf_frames else ""
    out["samples"] = samples
    out["files"] = files
    return out


def scan_progress_lines(
    lines: Iterable[str], *, source: str = "", max_gap_s: float = PROGRESS_STALL_GAP_S
) -> dict[str, Any]:
    """Find silent gaps in llama-benchy progress JSONL (``emit_progress=-``)."""
    events: list[dict[str, Any]] = []
    for line in lines:
        stripped = str(line).strip()
        if not stripped.startswith("{") or "llama-benchy-progress.v1" not in stripped:
            continue
        try:
            record = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(record.get("ts"), (int, float)):
            events.append(record)
    events.sort(key=lambda record: float(record.get("ts") or 0.0))
    threshold = float(max_gap_s)
    gaps: list[dict[str, Any]] = []
    max_gap = 0.0
    for before, after in zip(events, events[1:]):
        start = float(before.get("ts") or 0.0)
        end = float(after.get("ts") or 0.0)
        gap = end - start
        if gap <= 0:
            continue
        if gap > max_gap:
            max_gap = gap
        if gap > threshold:
            gaps.append(
                {
                    "from_ts": start,
                    "to_ts": end,
                    "from_at": _iso(start),
                    "to_at": _iso(end),
                    "gap_s": round(gap, 3),
                    "from_type": str(before.get("type") or ""),
                    "to_type": str(after.get("type") or ""),
                    "from_request": before.get("request_id"),
                    "to_request": after.get("request_id"),
                }
            )
    gaps.sort(key=lambda item: float(item["gap_s"]), reverse=True)
    out = _empty_progress(threshold)
    out.update(
        {
            "present": bool(events),
            "stalled": bool(gaps),
            "max_gap_s": round(max_gap, 3),
            "event_count": len(events),
            "first_at": _iso(float(events[0]["ts"])) if events else "",
            "last_at": _iso(float(events[-1]["ts"])) if events else "",
            "gaps": gaps[:MAX_GAPS],
        }
    )
    if source:
        out["files"] = [
            {
                "path": source,
                "event_count": len(events),
                "max_gap_s": round(max_gap, 3),
                "stalled": bool(gaps),
            }
        ]
    return out


def scan_progress_file(path: Path, *, max_gap_s: float = PROGRESS_STALL_GAP_S) -> dict[str, Any]:
    try:
        with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
            return scan_progress_lines(handle, source=str(path), max_gap_s=max_gap_s)
    except OSError:
        return _empty_progress(max_gap_s)


def combine_progress_summaries(
    summaries: Iterable[Mapping[str, Any]], *, threshold_s: float = PROGRESS_STALL_GAP_S
) -> dict[str, Any]:
    out = _empty_progress(threshold_s)
    gaps: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    for item in summaries:
        if not isinstance(item, Mapping):
            continue
        out["present"] = out["present"] or bool(item.get("present"))
        out["stalled"] = out["stalled"] or bool(item.get("stalled"))
        out["event_count"] += int(item.get("event_count") or 0)
        out["max_gap_s"] = max(out["max_gap_s"], float(item.get("max_gap_s") or 0.0))
        for gap in item.get("gaps") or []:
            if isinstance(gap, Mapping):
                gaps.append(dict(gap))
        for entry in item.get("files") or []:
            if isinstance(entry, Mapping):
                files.append(dict(entry))
    gaps.sort(key=lambda item: float(item.get("gap_s") or 0.0), reverse=True)
    out["max_gap_s"] = round(out["max_gap_s"], 3)
    out["gaps"] = gaps[:MAX_GAPS]
    out["files"] = files
    return out


def _service_log_paths(receipt_dir: Path) -> list[Path]:
    found: list[Path] = []
    skip = {"throughput-logs", "throughput", "recipes", "mods", "exit-capture"}
    for current, dirs, files in os.walk(receipt_dir):
        dirs[:] = sorted(name for name in dirs if name not in skip)
        here = Path(current)
        for name in sorted(files):
            if not name.endswith(".log"):
                continue
            if (
                name.startswith("serve-live-")
                or name.startswith("serve-reaped-")
                or name == "run.log"
                or name == "launch.log"
            ):
                found.append(here / name)
    return found


def _progress_log_paths(receipt_dir: Path) -> list[Path]:
    runs = receipt_dir / "throughput-logs"
    try:
        return sorted(runs.glob("**/runs/*.log"))
    except OSError:
        return []


def collect_stall_evidence(
    receipt_dir: Path, *, progress_gap_s: float = PROGRESS_STALL_GAP_S
) -> dict[str, Any]:
    """Scan one leg directory's serve logs and benchmark progress logs."""
    root = Path(receipt_dir)
    engine = _empty_engine()
    progress = _empty_progress(progress_gap_s)
    if root.is_dir():
        engine = combine_engine_summaries(
            scan_stall_file(path) for path in _service_log_paths(root)
        )
        progress = combine_progress_summaries(
            (scan_progress_file(path, max_gap_s=progress_gap_s) for path in _progress_log_paths(root)),
            threshold_s=progress_gap_s,
        )
    failure_class = (
        "engine_stall" if engine.get("present") else ("progress_stall" if progress.get("stalled") else "")
    )
    return {
        "present": bool(engine.get("present") or progress.get("stalled")),
        "failure_class": failure_class,
        "engine": engine,
        "progress": progress,
        "thresholds": {
            "engine_stall_warning_s": 60.0,
            "progress_gap_s": progress_gap_s,
        },
    }


def combine_stall_evidence(
    entries: Iterable[Mapping[str, Any]], *, progress_gap_s: float = PROGRESS_STALL_GAP_S
) -> dict[str, Any]:
    """Fold per-leg evidence into the run-level evidence a receipt carries.

    Each entry may carry ``leg``/``run_id`` metadata beside the fields
    :func:`collect_stall_evidence` returns; those labels survive in ``legs``.
    """
    engine_parts: list[Mapping[str, Any]] = []
    progress_parts: list[Mapping[str, Any]] = []
    legs: list[dict[str, Any]] = []
    threshold = progress_gap_s
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        engine = entry.get("engine") if isinstance(entry.get("engine"), Mapping) else {}
        progress = entry.get("progress") if isinstance(entry.get("progress"), Mapping) else {}
        threshold = float(
            (entry.get("thresholds") or {}).get("progress_gap_s", threshold)
            if isinstance(entry.get("thresholds"), Mapping)
            else threshold
        )
        engine_parts.append(engine)
        progress_parts.append(progress)
        legs.append(
            {
                "leg": str(entry.get("leg") or ""),
                "run_id": str(entry.get("run_id") or ""),
                "engine_count": int(engine.get("count") or 0),
                "engine_max_spent_s": float(engine.get("max_spent_s") or 0.0),
                "progress_max_gap_s": float(progress.get("max_gap_s") or 0.0),
                "progress_stalled": bool(progress.get("stalled")),
            }
        )
    engine = combine_engine_summaries(engine_parts)
    progress = combine_progress_summaries(progress_parts, threshold_s=threshold)
    failure_class = (
        "engine_stall" if engine.get("present") else ("progress_stall" if progress.get("stalled") else "")
    )
    return {
        "present": bool(engine.get("present") or progress.get("stalled")),
        "failure_class": failure_class,
        "engine": engine,
        "progress": progress,
        "legs": legs,
        "thresholds": {
            "engine_stall_warning_s": 60.0,
            "progress_gap_s": threshold,
        },
    }


def write_stall_snapshot(
    receipt_dir: Path,
    evidence: Mapping[str, Any],
    *,
    item_id: str = "",
    recipe_path: str = "",
    run_id: str = "",
    legs: Iterable[Mapping[str, Any]] = (),
) -> Path:
    """Write ``stall-diagnostics.json`` beside the receipt, atomically."""
    root = Path(receipt_dir)
    root.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": "autofactory.stall-diagnostics.v1",
        "written_at": _utc_now(),
        "item_id": item_id,
        "recipe_path": recipe_path,
        "run_id": run_id,
        "legs": [dict(leg) for leg in legs if isinstance(leg, Mapping)],
        "evidence": dict(evidence),
    }
    target = root / "stall-diagnostics.json"
    tmp = root / f".stall-diagnostics.json.tmp.{os.getpid()}"
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


def stall_reason_text(evidence: Mapping[str, Any]) -> list[str]:
    """Human-readable reasons a stall blocks a measured receipt."""
    reasons: list[str] = []
    engine = evidence.get("engine") if isinstance(evidence.get("engine"), Mapping) else {}
    progress = evidence.get("progress") if isinstance(evidence.get("progress"), Mapping) else {}
    if engine.get("present"):
        count = int(engine.get("count") or 0)
        max_spent = float(engine.get("max_spent_s") or 0.0)
        leaf = str(engine.get("leaf_signature") or "").strip()
        parts = [
            f"engine stall diagnostics: {count} warning(s)",
            f"max {max_spent:.0f}s blocked in one engine step",
        ]
        if leaf:
            parts.append(leaf)
        if engine.get("first_at") or engine.get("last_at"):
            parts.append(f"{engine.get('first_at', '')}..{engine.get('last_at', '')}")
        reasons.append("; ".join(parts))
    if progress.get("stalled"):
        max_gap = float(progress.get("max_gap_s") or 0.0)
        threshold = float(progress.get("threshold_s") or PROGRESS_STALL_GAP_S)
        reasons.append(
            f"benchmark progress silence: max gap {max_gap:.0f}s exceeds {threshold:.0f}s threshold"
        )
    return reasons
