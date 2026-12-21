"""Log evidence for the watch pass: signatures from the factory's own logs.

Why this exists.  The board watch reads the database and the run ladder; a fatal
line that never reached ``stage_runs.error_class``, and one signature recurring
across runs and stages, are invisible to both.  This module is the only place the
watch pass touches the filesystem or a subprocess: it turns bounded log tails
into one plain snapshot dict, and ``watch/detectors.py`` stays a pure function of
that dict.

Parsing is not re-implemented.  The "is this line fatal" test is
``watchdog.SERVE_FATAL_RE``, the same regex the log daemon and the in-container
probe use; tails come from ``logs.read_tail``; and a signature whose text carries
download context is annotated with ``models.classify_download_failure`` so the
resolver pair can tell a gated repo from a code defect.

Every failure here is "no evidence this pass": a missing directory, an
unreadable file, a missing or failing ``journalctl`` all land in ``sources`` as
``ok: False`` and never become a finding.  The pass also has a byte budget, so a
slow scan degrades to fewer files instead of failing the scheduled row.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from typing import Any

from autofactory.benchmarks import stalls as stall_evidence
from autofactory.logs import read_tail, read_tail_bytes
from autofactory.models import classify_download_failure
from autofactory.watchdog import SERVE_FATAL_RE, fatal_line_match

LOGGER = logging.getLogger(__name__)

# Twenty-four hours of artifacts is the scan window; six hours is the recurrence
# window the detectors group over (the board's own loop window).
SCAN_WINDOW_S = 24 * 3600.0
WINDOW_S = 6 * 3600.0
# A tail is the last 256 KiB of an engine artifact and 64 KiB of a benchmark
# console; the pass reads at most 12 MiB, engine artifacts first.
FILE_BYTES = 256 * 1024
CONSOLE_BYTES = 64 * 1024
PASS_BYTES = 12 * 1024 * 1024
MAX_LINES = 4000
MAX_RAW_LINES = 5
RAW_LINE_CHARS = 300
# The verbatim line a failure text carries is longer than the dedupe key.
LINE_CHARS = 2000
ARTIFACT_DEPTH = 2
JOURNAL_LINES = 5000
JOURNAL_TIMEOUT_S = 20.0
DEFAULT_UNIT = "autofactory.service"
UNIT_ENV = "AUTOFACTORY_UNIT"

_TS_BRACKET = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\s+[A-Z]{2}\d+)*\]\s*"
)
_TS_DAEMON = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3}\s+")
_TS_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)\s*")
# The recipe's own `runtime:` key decides which vocabulary may name its lines.
_RUNTIME_RE = re.compile(r"^runtime:\s*[\"']?([A-Za-z0-9_.-]+)", re.MULTILINE)
_DAEMON_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3} (ERROR|WARNING) (\S+) \[[^\]]*\] (.*)$"
)
_KILL = re.compile(r"\b\d+ Killed\s+(\S+)")
_STRONG = re.compile(
    r"traceback \(most recent call last\)|cuda error|out of memory|"
    r"received sigquit|segmentation fault|core dumped|notimplementederror",
    re.IGNORECASE,
)
_ENGINE = re.compile(r"^(?:Error in request|ValueError in request)\s*:\s*(.*)$")
_EXCEPTION = re.compile(
    r"^\s*(?:[A-Za-z_]\w*\.)*"
    r"([A-Z]\w*(?:Error|Exception|Timeout|Exit|Interrupt|Failure))\s*:\s*(.*)$"
)
_VOLATILE = (
    (re.compile(r"\b(?:TP|EP)\d+\b"), "<rank>"),
    (re.compile(r"\b(?:node|rank)[ _-]?\d+\b"), "<node>"),
    (re.compile(r"\d{1,3}(?:\.\d{1,3}){3}:\d+"), "<addr>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "<ip>"),
    (re.compile(r"\b[0-9a-fA-F]{8,}\b"), "<hex>"),
    (re.compile(r"\b\d{3,}\b"), "<n>"),
)


def epoch(value: Any) -> float:
    """ISO timestamp to epoch; anything unparseable is 0.0."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _mask(text: Any) -> str:
    """One line with volatile tokens masked; the caller decides the length."""
    cleaned = " ".join(str(text or "").split())
    for pattern, replacement in _VOLATILE:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def normalize(text: Any) -> str:
    """One line, volatile tokens masked, so the same failure hashes the same."""
    return _mask(text)[:120]


def digest(exception: str, message: str) -> str:
    return hashlib.sha1(f"{exception}|{message}".encode("utf-8")).hexdigest()[:8]


def _stamp(line: str) -> tuple[str, float | None]:
    """(line without its timestamp prefix, epoch or None)."""
    for pattern in (_TS_BRACKET, _TS_DAEMON, _TS_ISO):
        match = pattern.match(line)
        if match:
            return line[match.end():], epoch(match.group(1))
    return line, None


def classify(line: str, *, runtime: str | None = None) -> tuple[str, str] | None:
    """(exception class, normalized message) for one fatal line, else None.

    ``runtime`` is the run's recipe runtime where the caller can read it; an
    ``aneda``-scoped line never matches another runtime's serve.

    The order matters: an explicit exception terminal wins over the engine's
    request wrapper, and the bare traceback header is skipped so its terminal
    (which comes last) is what gets named.
    """
    text, _ = _stamp(line.strip())
    match = _KILL.search(text)
    if match:
        return "OOMKill", normalize(match.group(1))
    match = _ENGINE.match(text)
    if match:
        return "EngineError", normalize(match.group(1))
    match = _EXCEPTION.match(text)
    if match:
        return match.group(1), normalize(match.group(2))
    if text.startswith("Traceback (most recent call last)"):
        return None
    # The Aneda vocabulary names its own classes before the loose legacy words:
    # a watchdog abort is a dead serve, an `aneda-launcher:` refusal an exited
    # one, and `rc N` the launcher's own propagation of either.
    entry = fatal_line_match(text, runtime=runtime)
    if entry is not None:
        return entry.cls, normalize(text)
    # SERVE_FATAL_RE is the gate (the probe and the log daemon use the same one),
    # but it was written to *trigger* a probe, not to name a signature: a progress
    # frame quoting the word "killed" is not a failure. Only its strong shapes
    # become a signature, and each of those is a real terminal the tail may have
    # cut the exception line for.
    if SERVE_FATAL_RE.search(text) and _STRONG.search(text):
        return "Fatal", normalize(text)
    return None


def _hits(rows: list[tuple[int, str]], *, runtime: str | None = None) -> list[dict[str, Any]]:
    """Signature records for (byte offset, line) pairs, carrying the line's clock."""
    out: list[dict[str, Any]] = []
    clock: float | None = None
    for offset, raw in rows:
        _, stamp = _stamp(raw)
        if stamp is not None:
            clock = stamp
        hit = classify(raw, runtime=runtime)
        if hit is None:
            continue
        exception, message = hit
        out.append(
            {
                "exception": exception,
                "message": message,
                "digest": digest(exception, message),
                "raw": " ".join(raw.split())[:RAW_LINE_CHARS],
                "line": raw[:LINE_CHARS],
                "offset": offset,
                "ts": clock,
            }
        )
    return out


def scan_text(text: str, *, runtime: str | None = None) -> list[dict[str, Any]]:
    """Every fatal line in *text*, with its class, digest, raw line and clock."""
    rows: list[tuple[int, str]] = []
    offset = 0
    for raw in text.splitlines():
        rows.append((offset, raw))
        offset += len(raw.encode("utf-8")) + 1
    return _hits(rows, runtime=runtime)


def _file_rows(path: Path, max_bytes: int) -> list[tuple[int, str]]:
    try:
        size = path.stat().st_size
    except OSError:
        return []
    raw = read_tail_bytes(path, max_bytes)
    rows: list[tuple[int, str]] = []
    offset = max(0, size - len(raw))
    for chunk in raw.splitlines(keepends=True):
        rows.append((offset, chunk.decode("utf-8", errors="replace").rstrip("\r\n")))
        offset += len(chunk)
    return rows


def scan_file(
    path: Path, *, max_bytes: int, runtime: str | None = None
) -> list[dict[str, Any]]:
    """Every fatal line in the file's last *max_bytes*, each with its byte offset.

    The offset is the line's start in the file, so a failure text can point a
    reader at the bytes rather than at a tail-relative index.
    """
    rows = _file_rows(path, max_bytes)
    return _hits(rows[-MAX_LINES:], runtime=runtime)


def scan_file_evidence(
    path: Path, *, max_bytes: int, runtime: str | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fatal signatures and EngineLoopWatchdog stall evidence from one read."""
    rows = _file_rows(path, max_bytes)
    hits = _hits(rows[-MAX_LINES:], runtime=runtime)
    stalls = stall_evidence.scan_stall_lines(
        (line for _offset, line in rows), source=str(path)
    )
    return hits, stalls


def _merge(
    target: dict[tuple[str, str], dict[str, Any]],
    hits: list[dict[str, Any]],
    path: Path | None = None,
) -> None:
    """Fold this file's hits into one signature record per (class, digest)."""
    for hit in hits:
        key = (hit["exception"], hit["digest"])
        held = target.get(key)
        if held is None:
            target[key] = {
                "exception": hit["exception"],
                "message": hit["message"],
                "digest": hit["digest"],
                "count": 1,
                "first_at": hit["ts"],
                "last_at": hit["ts"],
                "raw_lines": [hit["raw"]],
                "line": hit["line"],
                "offset": hit["offset"],
                "artifact": str(path) if path is not None else "",
            }
            continue
        held["count"] += 1
        if hit["ts"] is not None:
            held["first_at"] = hit["ts"] if held["first_at"] is None else min(held["first_at"], hit["ts"])
            held["last_at"] = hit["ts"] if held["last_at"] is None else max(held["last_at"], hit["ts"])
        if len(held["raw_lines"]) < MAX_RAW_LINES:
            held["raw_lines"].append(hit["raw"])


def _run_dirs(receipts: Path, depth: int = 3) -> list[Path]:
    """Every ``receipts/**/run-*`` directory, bounded by depth.

    Discovery is by directory name and artifacts, not by the ``run.log`` /
    ``run.heartbeat.jsonl`` pair ``receiptlog.find_receipts`` keys on: a
    succeeded run can keep only its serve and watchdog logs, and those are
    exactly the artifacts that carry a fatal line the factory never recorded.
    """
    out: list[Path] = []
    base = len(receipts.parts)
    for current, dirs, _files in os.walk(receipts):
        here = Path(current)
        if len(here.parts) - base > depth:
            dirs[:] = []
            continue
        if here is not receipts and here.name.startswith("run-"):
            out.append(here)
    return out


def _is_console(path: Path) -> bool:
    return "/throughput-logs/" in path.as_posix() or path.name.endswith("console.log")


def _cap(path: Path) -> int:
    return CONSOLE_BYTES if _is_console(path) else FILE_BYTES


def _order(path: Path) -> tuple[int, float]:
    """Engine artifacts before benchmark consoles, newest first within each."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (1 if _is_console(path) else 0, -mtime)


def _artifacts(root: Path, depth: int = ARTIFACT_DEPTH) -> list[Path]:
    """``*.log`` under a receipt's run directory, bounded by depth."""
    out: list[Path] = []
    base = len(root.parts)
    for current, dirs, files in os.walk(root):
        here = Path(current)
        if len(here.parts) - base > depth:
            dirs[:] = []
            continue
        out.extend(here / name for name in files if name.endswith(".log"))
    return out


def _utc(value: float | None) -> str:
    if not value:
        return ""
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def _sig_list(target: dict[tuple[str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {**item, "first_at": _utc(item["first_at"]), "last_at": _utc(item["last_at"])}
        for item in sorted(target.values(), key=lambda row: (-row["count"], row["digest"]))
    ]


def _annotate(signatures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach a download verdict where the text carries one; never changes a rule."""
    for signature in signatures:
        verdict = classify_download_failure(
            signature["exception"], None, "\n".join(signature.get("raw_lines") or [])
        )
        if verdict.kind == "license":
            signature["license_signature"] = verdict.signature
    return signatures


def _absorb(into: dict[tuple[str, str], dict[str, Any]], hits: dict[tuple[str, str], dict[str, Any]]) -> None:
    """Fold one source's signature records into the pass-wide daemon map."""
    for key, row in hits.items():
        held = into.get(key)
        if held is None:
            into[key] = dict(row)
            continue
        held["count"] += row["count"]
        held["raw_lines"] = (held["raw_lines"] + row["raw_lines"])[:MAX_RAW_LINES]
        if row["first_at"]:
            held["first_at"] = min(held["first_at"] or row["first_at"], row["first_at"])
        if row["last_at"]:
            held["last_at"] = max(held["last_at"] or row["last_at"], row["last_at"])


def _daemon_hits(lines: list[str], *, since: float) -> dict[tuple[str, str], dict[str, Any]]:
    """ERROR/WARNING signatures from the daemon's own log format."""
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for raw in lines:
        match = _DAEMON_LINE.match(raw)
        if match is None:
            continue
        at = epoch(match.group(1))
        if since and at < since:
            continue
        logger = match.group(3).rsplit(".", 1)[-1]
        message = normalize(match.group(4))
        key = (f"{logger}.{match.group(2)}", digest(f"{logger}.{match.group(2)}", message))
        held = found.get(key)
        if held is None:
            found[key] = {
                "exception": key[0],
                "message": message,
                "digest": key[1],
                "count": 1,
                "first_at": at,
                "last_at": at,
                "raw_lines": [raw[:RAW_LINE_CHARS]],
            }
            continue
        held["count"] += 1
        held["first_at"] = min(held["first_at"] or at, at)
        held["last_at"] = max(held["last_at"] or at, at)
        if len(held["raw_lines"]) < MAX_RAW_LINES:
            held["raw_lines"].append(raw[:RAW_LINE_CHARS])
    return found


def _journal_lines(unit: str, window_s: float) -> tuple[list[str], dict[str, Any]]:
    """The unit's journal, bounded; any failure is a source note, never a finding."""
    exe = shutil.which("journalctl")
    if exe is None:
        return [], {"ok": False, "error": "journalctl not found"}
    command = [
        exe, "--user", "-u", unit, "--since", f"-{int(window_s)}s",
        "-o", "cat", "-n", str(JOURNAL_LINES),
    ]
    try:
        proc = subprocess.run(
            command, capture_output=True, text=True, timeout=JOURNAL_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
    if proc.returncode != 0:
        return [], {"ok": False, "error": (proc.stderr or "journalctl failed").strip()[:200]}
    lines = proc.stdout.splitlines()
    return lines, {"ok": True, "lines": len(lines)}


def collect(ctx: Any, *, now: float | None = None) -> dict[str, Any]:
    """One plain snapshot of every log surface the detectors group over.

    ``runs`` is keyed by run id; a receipt directory whose run row is missing is
    still listed (``item_id`` empty) so evidence is never dropped for a bookkeeping
    gap, but it can never be called open.
    """
    clock = getattr(ctx, "clock", time.time)
    ts = float(now if now is not None else (clock() if callable(clock) else time.time()))
    app = getattr(getattr(ctx, "cfg", None), "app", None)
    paths = getattr(app, "paths", None)
    state_dir = Path(getattr(ctx, "state_dir", "") or ".")
    receipts = Path(getattr(paths, "receipts_dir", state_dir / "receipts"))
    logs_dir = Path(getattr(paths, "logs_dir", state_dir / "logs"))
    repo_dir = Path(getattr(paths, "repo_dir", "") or ".")
    db = getattr(ctx, "db", None)
    runtimes: dict[str, str] = {}

    def runtime_for(run: Any) -> str:
        """The run item's recipe runtime; '' when it cannot be read.

        Only an ``aneda``-scoped fatal line needs this; a run whose item or recipe
        is not visible falls back to the runtime-independent shapes.
        """
        item_id = str(getattr(run, "item_id", "") or "")
        getter = getattr(db, "get_item", None)
        if not item_id or not callable(getter):
            return ""
        try:
            item = getter(item_id)
        except Exception:  # noqa: BLE001 - a bad row is a source note, not a finding
            return ""
        recipe = str(getattr(item, "recipe_path", "") or "")
        if not recipe:
            return ""
        if recipe not in runtimes:
            try:
                text = (repo_dir / recipe).read_text(encoding="utf-8")
            except OSError:
                text = ""
            match = _RUNTIME_RE.search(text)
            runtimes[recipe] = match.group(1) if match else ""
        return runtimes[recipe]

    snapshot: dict[str, Any] = {
        "now": ts,
        "window_s": WINDOW_S,
        "scan_window_s": SCAN_WINDOW_S,
        "sources": [],
        "runs": {},
        "daemon": {"signatures": [], "sources": []},
        "stale": [],
        "budget": {"bytes": PASS_BYTES, "used": 0, "files": 0, "skipped": 0},
        "coverage": {"run_dirs": 0, "scanned": 0, "run_rows": 0},
    }

    # ---- receipts: one entry per run directory, newest first ----
    try:
        directories = _run_dirs(receipts) if receipts.is_dir() else []
    except OSError as exc:
        LOGGER.warning("watch: receipt walk failed at %s: %s", receipts, exc)
        directories = []
    snapshot["coverage"]["run_dirs"] = len(directories)
    snapshot["sources"].append(
        {"kind": "receipts", "path": str(receipts), "ok": receipts.is_dir(),
         "count": len(directories)}
    )
    if not receipts.is_dir():
        LOGGER.warning("watch: no receipt directory at %s; no log evidence this pass", receipts)

    aged: list[tuple[float, Path, list[Path]]] = []
    for directory in directories:
        files = _artifacts(directory)
        mtime = 0.0
        for path in files:
            try:
                mtime = max(mtime, path.stat().st_mtime)
            except OSError:
                continue
        if not files or (mtime and ts - mtime > SCAN_WINDOW_S):
            continue
        aged.append((mtime, directory, files))
    aged.sort(key=lambda row: row[0], reverse=True)

    for mtime, directory, files in aged:
        run = None
        if db is not None:
            try:
                run = db.get_stage_run(directory.name)
            except Exception as exc:  # noqa: BLE001 - a bad row is a source note
                LOGGER.warning("watch: run row %s unreadable: %s", directory.name, exc)
        if run is not None:
            snapshot["coverage"]["run_rows"] += 1
        runtime = runtime_for(run) if run is not None else ""
        entry: dict[str, Any] = {
            "run_id": directory.name,
            "item_id": str(getattr(run, "item_id", "") or ""),
            "stage": getattr(getattr(run, "stage", None), "value", "") or "",
            "status": str(getattr(run, "status", "") or ""),
            "runtime": runtime,
            "open": bool(run is not None and not str(getattr(run, "finished_at", "") or "")),
            "error_class": str(getattr(run, "error_class", "") or ""),
            "error_detail": str(getattr(run, "error_detail", "") or ""),
            "path": str(directory),
            "artifacts": [],
            "signatures": [],
        }
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        stall_parts: list[dict[str, Any]] = []
        for path in sorted(files, key=_order):
            if snapshot["budget"]["bytes"] <= 0:
                snapshot["budget"]["skipped"] += 1
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            consumed = min(size, _cap(path), snapshot["budget"]["bytes"])
            snapshot["budget"]["used"] += consumed
            snapshot["budget"]["bytes"] -= consumed
            snapshot["budget"]["files"] += 1
            hits, stall_part = scan_file_evidence(
                path, max_bytes=_cap(path), runtime=runtime
            )
            if stall_part.get("present"):
                stall_parts.append(stall_part)
            try:
                written = path.stat().st_mtime
            except OSError:
                written = None
            # A traceback frame carries no clock; the file's write time is the
            # honest fallback for first/last occurrence, never the window rule.
            for hit in hits:
                if hit["ts"] is None:
                    hit["ts"] = written
            _merge(merged, hits, path)
            entry["artifacts"].append(str(path))
        entry["signatures"] = _annotate(_sig_list(merged))
        stalls = stall_evidence.combine_engine_summaries(stall_parts)
        if stalls.get("present"):
            entry["stalls"] = stalls
        recorded = _mask(f"{entry['error_class']}\n{entry['error_detail']}").lower()
        for signature in entry["signatures"]:
            # The recorded failure names the line only when a raw line survives
            # in it verbatim: the class alone ("sglang") appears all over a tail.
            signature["accounted"] = any(
                _mask(raw).lower() in recorded
                for raw in signature.get("raw_lines") or []
                if raw
            ) if recorded else False
        if entry["signatures"] or entry["open"] or entry.get("stalls"):
            snapshot["runs"][directory.name] = entry
        snapshot["coverage"]["scanned"] += 1

    # ---- daemon: file, then journald; both failures are source notes ----
    daemon_file = logs_dir / "autofactoryd.log"
    file_age: float | None = None
    file_ok = daemon_file.is_file()
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    if file_ok:
        try:
            file_age = max(0.0, ts - daemon_file.stat().st_mtime)
        except OSError:
            file_age = None
        _absorb(merged, _daemon_hits(read_tail(daemon_file, MAX_LINES), since=ts - WINDOW_S))
    snapshot["daemon"]["sources"].append(
        {"kind": "daemon-file", "path": str(daemon_file), "ok": file_ok,
         "age_s": None if file_age is None else int(file_age)}
    )

    unit = os.environ.get(UNIT_ENV, DEFAULT_UNIT)
    journal, journal_note = _journal_lines(unit, WINDOW_S)
    snapshot["daemon"]["sources"].append(
        {"kind": "daemon-journal", "unit": unit, "ok": journal_note.get("ok", False),
         "count": journal_note.get("lines", 0), "error": journal_note.get("error", "")}
    )
    if journal:
        _absorb(merged, _daemon_hits(journal, since=ts - WINDOW_S))
    snapshot["daemon"]["signatures"] = _sig_list(merged)
    if file_ok:
        snapshot["stale"].append(
            {"kind": "daemon", "path": str(daemon_file), "age_s": file_age,
             "journal_lines": journal_note.get("lines", 0) if journal_note.get("ok") else 0,
             "journal_ok": bool(journal_note.get("ok"))}
        )
    if not journal_note.get("ok"):
        LOGGER.warning(
            "watch: journal for %s unavailable (%s); daemon evidence is the file only",
            unit, journal_note.get("error", ""),
        )
    return snapshot
