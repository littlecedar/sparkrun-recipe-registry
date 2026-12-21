"""Loopback logging daemon: channels, boot/job tailing, WebSocket fan-out.

The daemon owns every long-lived SSH stream. HTTP request handlers only create or
answer channels; the ``sparkrun`` CLI is invoked read-only exactly as installed
(no sparkrun changes), with a capability probe so a missing flag degrades to a
warning instead of a failure.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import queue
import re
import secrets
import select
import shlex
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import logwire
from .config import FactoryConfig, LogsConfig
from .fleet import pinned_sparkrun_env_prefix
from .ssh import SSHStream, SSHStreamError, SSHTransport, validate_remote_stage_path
from .watchdog import SERVE_FATAL_RE, is_config_echo, parse_io

logger = logging.getLogger(__name__)

_JOB_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_RUN_RE = re.compile(r"^run-[a-z0-9]+(?:-[a-z0-9]+)*$")
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_SERVE_LOG = "/tmp/sparkrun_serve.log"
_STREAM_OVERLAP = 200
_NODE_PROBE_TIMEOUT = 40.0


def _pid_starttime(pid: int) -> str:
    """Field 20 of ``/proc/<pid>/stat`` — a pid is only ours if this matches."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return ""
    return text.rsplit(")", 1)[-1].split()[19]


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def claim_run_log(path: Path) -> tuple[bool, str]:
    """Take ``run.log.owner``; a live claim by another process refuses the caller.

    The claim is (host, pid, boot_id, stat starttime) so a recycled pid is not
    mistaken for the owner. A stale claim is taken over, never silently reused.
    """
    payload = {
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "pgid": os.getpgid(0),
        "boot_id": _boot_id(),
        "starttime": _pid_starttime(os.getpid()),
        "at": _utc_now(),
    }
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        try:
            held = json.loads(path.read_text() or "{}")
        except (OSError, ValueError):
            held = {}
        pid = int(held.get("pid") or 0)
        live = (
            pid > 0
            and held.get("boot_id") == _boot_id()
            and _pid_starttime(pid) == str(held.get("starttime") or "")
        )
        if live:
            return False, f"held by pid {pid} on {held.get('host', '?')}"
        logger.warning("run.log claim at %s is stale (%s); taking it over", path, held)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return True, ""



class ChannelError(Exception):
    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass(eq=False)
class Subscriber:
    queue: "queue.Queue[dict[str, Any] | None]" = field(default_factory=lambda: queue.Queue(maxsize=1000))
    overflowed: bool = False

    def push(self, frame: dict[str, Any]) -> None:
        try:
            self.queue.put_nowait(frame)
        except queue.Full:
            self.overflowed = True
            # Make room for the close sentinel so the WS loop can send 1013.
            try:
                self.queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class LogChannel:
    """One job/run channel: source tailers, backlog, subscribers, persistence."""

    def __init__(
        self,
        daemon: "LogDaemon",
        *,
        run_id: str,
        job_id: str,
        key_hashes: set[str],
        remote_stage_dir: str,
        node_ids: tuple[str, ...],
        persist_path: Path | None,
    ) -> None:
        self.daemon = daemon
        self.cfg = daemon.logs
        self.id = secrets.token_urlsafe(16)
        self.run_id = run_id
        self.job_id = job_id
        self.key_hashes = key_hashes
        self.remote_stage_dir = remote_stage_dir
        self.node_ids = node_ids
        self.persist_path = persist_path
        self.created_at = time.monotonic()
        self.last_seen = time.monotonic()
        self.ended_at: float | None = None
        self.state = "running"
        self.source = "boot" if not job_id else "job"
        self._boot_mode = not job_id
        self.fatal_line = ""
        self.fatal_src = ""
        self.seq = 0
        self.backlog: list[dict[str, Any]] = []
        self._backlog_bytes = 0
        self.subscribers: set[Subscriber] = set()
        self.lock = threading.RLock()
        self._attach = threading.Event()
        self._stop = threading.Event()
        self._boot_stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._boot_threads: list[threading.Thread] = []
        self._boot_streams: set[Any] = set()
        self._boot_lock = threading.Lock()
        self._persist_size = 0
        self._persist_lock = threading.Lock()
        self._job_tail: list[tuple[str, str]] = []
        self._fatal_sent = False
        self._boot_used = False
        stem = persist_path.parent if persist_path is not None else None
        base = persist_path.name.removesuffix(".log") if persist_path is not None else ""
        self.heartbeat_path = stem / f"{base}.heartbeat.jsonl" if stem is not None else None
        self._offsets_path = stem / f"{base}.offsets.json" if stem is not None else None
        self._claim_path = stem / f"{base}.owner" if stem is not None else None
        self._state_lock = threading.RLock()
        self._heartbeat_lock = threading.Lock()
        self._offsets: dict[str, int] = {}
        self._source_state: dict[str, dict[str, Any]] = {}
        self._last_src = ""
        self._rotations = 0
        self._offsets_dirty = False
        self._offsets_flushed = 0.0
        self._offsets_lock = threading.Lock()
        self._open_sources: set[str] = set()
        self._source_errors: dict[str, str] = {}
        self._last_probe: dict[str, Any] = {}
        self._probe_t = ""
        self._tail_override = ""
        self._terminal_written = False
        self._hb_stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._load_offsets()
        if self.persist_path is not None:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)


    # -- keys ---------------------------------------------------------------
    def check_key(self, candidate: str) -> bool:
        digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        return any(hmac.compare_digest(digest, known) for known in self.key_hashes)

    def add_key(self, candidate: str) -> None:
        self.key_hashes.add(hashlib.sha256(candidate.encode("utf-8")).hexdigest())

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._supervise, name=f"log-channel-{self.id[:8]}", daemon=True
        )
        self._thread.start()
        if self.heartbeat_path is not None:
            self._hb_thread = threading.Thread(
                target=self._heartbeat_loop,
                name=f"log-heartbeat-{self.id[:8]}",
                daemon=True,
            )
            self._hb_thread.start()

    def attach(self, job_id: str) -> None:
        with self.lock:
            self.job_id = job_id
            self.source = "job"
        self._attach.set()

    def stop(self, reason: str = "stopped") -> None:
        # Broadcast the end frame *before* the stop flag: a websocket handler that
        # sees `_stop` exits its loop, and if the frame is not queued yet the
        # subscriber waits for its own timeout (measured 2026-12-10: a client
        # attached when the daemon stopped a channel got hello + lines, then idle).
        with self.lock:
            if self.state not in {"ended", "failed"}:
                self.state = "ended"
        # Write the terminal heartbeat before publishing ended_at, so a reader
        # that waits for ended_at always observes the terminal frame.
        self._write_heartbeat(terminal=f"killed: {reason}" if reason not in {"ended"} else "ended")
        with self.lock:
            self._end_locked(reason)
        self._stop.set()
        self._boot_stop.set()
        self._attach.set()
        self._hb_stop.set()
        self._release_claim()
        # Joining the short-lived tailer/heartbeat threads keeps a stopped
        # channel from writing run.offsets.json or a late heartbeat after its
        # owner has already torn the receipt directory down (a flaky tempdir
        # cleanup in tests, and a real race against teardown rotation).
        current = threading.current_thread()
        self._stop_boot_sources()
        for thread in (self._hb_thread, self._thread):
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=2.0)

    def _release_claim(self) -> None:
        """Drop the claim we hold, so a resumed tailer in this process is not refused."""
        if self._claim_path is None:
            return
        try:
            held = json.loads(self._claim_path.read_text() or "{}")
        except (OSError, ValueError):
            return
        if held.get("pid") == os.getpid() and held.get("starttime") == _pid_starttime(os.getpid()):
            try:
                self._claim_path.unlink()
            except OSError:
                pass


    def subscribe(self, since: int) -> tuple[Subscriber, list[dict[str, Any]]]:
        subscriber = Subscriber()
        with self.lock:
            self.last_seen = time.monotonic()
            if since > 0:
                initial = [
                    {"type": "line", **item}
                    for item in self.backlog
                    if item["seq"] > since
                ]
            else:
                initial = [{"type": "line", **item} for item in self.backlog]
            if self.ended_at is not None:
                initial.append(self._end_frame_locked())
            self.subscribers.add(subscriber)
        return subscriber, initial

    def unsubscribe(self, subscriber: Subscriber) -> None:
        with self.lock:
            self.subscribers.discard(subscriber)
            self.last_seen = time.monotonic()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "channel": self.id,
                "run_id": self.run_id,
                "job_id": self.job_id,
                "state": self.state,
                "source": self.source,
                "seq": self.seq,
                "fatal_line": self.fatal_line,
                "persist_path": str(self.persist_path) if self.persist_path else "",
            }

    # -- frames/backlog -----------------------------------------------------
    def _end_frame_locked(self) -> dict[str, Any]:
        return {
            "type": "end",
            "state": self.state,
            "seq": self.seq,
            "reason": self.fatal_line or self.state,
        }

    def _broadcast_locked(self, frame: dict[str, Any]) -> None:
        for subscriber in list(self.subscribers):
            subscriber.push(frame)

    def emit(self, src: str, line: str, *, nbytes: int | None = None) -> None:
        text = line.replace("\x00", "")
        if len(text) > self.cfg.max_line_bytes:
            text = text[: self.cfg.max_line_bytes] + " …[truncated]"
        consumed = int(nbytes if nbytes is not None else len(text) + 1)
        with self.lock:
            self.seq += 1
            record = {"seq": self.seq, "ts": _utc_now(), "src": src, "line": text}
            self.backlog.append(record)
            self._backlog_bytes += len(text) + 64
            while self.backlog and (
                len(self.backlog) > self.cfg.backlog_lines
                or self._backlog_bytes > self.cfg.backlog_bytes
            ):
                dropped = self.backlog.pop(0)
                self._backlog_bytes -= len(dropped["line"]) + 64
            self._broadcast_locked({"type": "line", **record})
            self._job_tail.append((src, text))
            if len(self._job_tail) > 500:
                self._job_tail = self._job_tail[-500:]
        if (
            not self._fatal_sent
            and src != "launch"
            and not is_config_echo(text)
            and SERVE_FATAL_RE.search(text)
        ):
            self._fatal_sent = True
            with self.lock:
                self.fatal_line = text[:1000]
                self.fatal_src = src
                self._broadcast_locked(
                    {"type": "state", "state": "fatal", "line": text[:1000], "src": src}
                )
        self._persist(src, text)
        with self._state_lock:
            state = self._source_state.setdefault(
                src, {"bytes": 0, "lines": 0, "at": 0.0, "at_t": ""}
            )
            state["bytes"] += consumed
            state["lines"] += 1
            state["at"] = time.monotonic()
            state["at_t"] = _utc_now()
            self._offsets[src] = self._offsets.get(src, 0) + consumed
            self._last_src = src
            self._offsets_dirty = True
        self._flush_offsets()


    def warn(self, code: str, detail: str) -> None:
        logger.warning("channel %s: %s %s", self.id, code, detail)
        with self.lock:
            self._broadcast_locked({"type": "warn", "code": code, "detail": detail[:500]})

    def _persist(self, src: str, text: str) -> None:
        if self.persist_path is None:
            return
        raw = f"{_utc_now()} [{src}] {text}\n".encode("utf-8", errors="replace")
        with self._persist_lock:
            try:
                if self._persist_size + len(raw) > self.cfg.persist_bytes:
                    self._rotate_persist()
                with self.persist_path.open("ab") as handle:
                    handle.write(raw)
                self._persist_size += len(raw)
            except OSError as exc:
                logger.warning("channel %s persist failed: %s", self.id, exc)

    def _rotate_persist(self) -> None:
        """Rotate on the byte budget; the detector learns this from the heartbeat.

        A rotation renames rather than truncates, so a reader holding an offset
        sees a moved file instead of bytes silently disappearing in place.
        """
        if self.persist_path is None:
            return
        try:
            if self.persist_path.exists():
                os.replace(self.persist_path, self.persist_path.with_name(f"{self.persist_path.name}.1"))
            self._persist_size = 0
            self._rotations += 1
        except OSError:
            pass

    def _set_state(self, state: str, reason: str = "") -> None:
        with self.lock:
            if self.state in {"ended", "failed"}:
                return
            self.state = state
            self._broadcast_locked(
                {"type": "state", "state": state, "line": reason[:1000]}
            )

    def _end_locked(self, reason: str) -> None:
        if self.ended_at is not None:
            return
        self.ended_at = time.monotonic()
        self._broadcast_locked(self._end_frame_locked())

    # -- heartbeat / offsets ------------------------------------------------
    def _load_offsets(self) -> None:
        if self._offsets_path is None:
            return
        try:
            loaded = json.loads(self._offsets_path.read_text() or "{}")
        except (OSError, ValueError):
            return
        if isinstance(loaded, dict):
            self._offsets = {
                str(k): int(v) for k, v in loaded.items() if isinstance(v, (int, float))
            }

    def _flush_offsets(self, *, force: bool = False) -> None:
        """Persist per-source byte offsets; a reconnect resumes at these."""
        if self._offsets_path is None:
            return
        now = time.monotonic()
        with self._state_lock:
            if not self._offsets_dirty:
                return
            if not force and now - self._offsets_flushed < 1.0:
                return
            payload = dict(self._offsets)
            self._offsets_dirty = False
            self._offsets_flushed = now
        tmp = self._offsets_path.with_name(self._offsets_path.name + f".{os.getpid()}.tmp")
        with self._offsets_lock:
            try:
                tmp.write_text(json.dumps(payload))
                os.replace(tmp, self._offsets_path)
            except OSError as exc:
                logger.warning("channel %s offset persist failed: %s", self.id, exc)

    def _tail(self) -> str:
        """``tail`` state for the heartbeat: what the tailer itself is doing."""
        if self._tail_override:
            return self._tail_override
        with self.lock:
            if self.ended_at is not None:
                return "ended"
        with self._state_lock:
            if self._open_sources:
                return "attached"
        return "retrying" if self._source_errors else "attaching"

    def _probe_nodes(self) -> dict[str, dict[str, Any]]:
        """Node reachability from the fleet's own probe, never from a tailer error.

        ``sparkrun cluster status --json`` is the same ``ClusterStatus`` map the
        TUI paints: ``errors`` names every host the fleet could not reach, and a
        host in the report body is reachable. A probe that itself fails is
        ``unknown`` — absence of evidence is not a down node.
        """
        nodes: list[Any] = []
        for node_id in self.node_ids:
            try:
                nodes.append(self.daemon.transport.fleet_config.node_by_id(node_id))
            except Exception:  # noqa: BLE001 - an unknown node is already reported upstream
                continue
        if not nodes:
            return {}
        hosts = [node.host for node in nodes]
        env = pinned_sparkrun_env_prefix(self.daemon.transport.fleet_config)
        binary = shlex.quote(self.daemon.sparkrun_binary)
        command = f"{env}; {binary} cluster status --hosts {shlex.quote(','.join(hosts))} --json"
        try:
            res = self.daemon.transport.run_head(command, timeout=_NODE_PROBE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - report the probe failure, do not guess
            res = None
            detail = f"{type(exc).__name__}: {exc}"
        else:
            detail = (res.stderr or res.transport_error or "").strip()[:300]
        if res is None or not res.ok:
            reason = f"probe failed: {detail or 'non-zero exit'}"
            return {
                host: {"node": "unknown", "detail": reason, "src": "cluster_status"}
                for host in hosts
            }
        stdout = res.stdout
        try:
            data = json.loads(stdout[stdout.index("{") :])
        except (ValueError, json.JSONDecodeError):
            return {
                host: {"node": "unknown", "detail": "probe output is not JSON", "src": "cluster_status"}
                for host in hosts
            }
        errors = data.get("errors") or {}
        report = data.get("report") or data
        reachable: set[str] = set(report.get("idle_hosts") or [])
        reachable.update(report.get("preparing_hosts") or [])
        for group in (report.get("groups") or {}).values():
            for member in group.get("containers") or []:
                reachable.add(str(member.get("host") or ""))
        for entry in report.get("solo_entries") or []:
            reachable.add(str(entry.get("host") or ""))
        out: dict[str, dict[str, Any]] = {}
        for host in hosts:
            if host in errors:
                out[host] = {
                    "node": "down",
                    "detail": str(errors[host])[:300],
                    "src": "cluster_status",
                    "containers": [],
                }
            elif host in reachable:
                out[host] = {
                    "node": "up",
                    "detail": "",
                    "src": "cluster_status",
                    "containers": self._containers_for_task(report, host),
                }
            else:
                out[host] = {
                    "node": "unknown",
                    "detail": "host absent from the status report",
                    "src": "cluster_status",
                    "containers": [],
                }
        return out

    def _containers_for_task(self, report: dict[str, Any], host: str) -> list[str]:
        # sparkrun reports a solo container's workload_id with the container
        # prefix (`sparkrun_<task_id>`); the channel's job_id is the bare
        # sparkrun task id.  The old exact comparison never matched on real
        # reports, so every heartbeat said `ctr: absent` / `serve: unprobed`
        # and the watch stall rule could not see a live engine.
        wanted = {str(self.job_id or ""), f"sparkrun_{self.job_id}"} if self.job_id else set()
        names: list[str] = []
        for cid, group in (report.get("groups") or {}).items():
            if str(cid) not in wanted:
                continue
            for member in group.get("containers") or []:
                if member.get("host") == host:
                    names.append(str(member.get("status") or "up"))
        for entry in report.get("solo_entries") or []:
            if str(entry.get("host") or "") == host and str(entry.get("workload_id") or "") in wanted:
                names.append(str(entry.get("status") or "up"))
        return names

    def _probe_serve(self, node: Any) -> tuple[str, tuple[int, int] | None]:
        """The serve child's liveness and its ``/proc/<pid>/io`` counters, inside the container.

        One exec answers both: without the counters a frozen child that keeps
        writing nothing looks exactly like a healthy idle one, and the watchdog
        already reads them the same way.
        """
        if not self.job_id:
            return "unprobed", None
        inner = (
            "p=$(cat /tmp/sparkrun_serve.pid 2>/dev/null); "
            '[ -n "$p" ] && kill -0 "$p" 2>/dev/null && echo alive || echo gone; '
            '[ -n "$p" ] && cat /proc/$p/io 2>/dev/null'
        )
        command = (
            f"n=$(docker ps --filter {shlex.quote('name=^sparkrun_' + self.job_id + '_')}"
            " --format '{{.Names}}' | head -1); "
            '[ -n "$n" ] || { echo absent; exit 0; }; '
            f"docker exec \"$n\" sh -c {shlex.quote(inner)}"
        )
        try:
            res = self.daemon.transport.run(node, command, timeout=20.0)
        except Exception:  # noqa: BLE001 - an unprobed serve is honest, a guess is not
            return "unprobed", None
        if not res.ok:
            return "unprobed", None
        lines = res.stdout.strip().splitlines()
        if not lines:
            return "unprobed", None
        return lines[0].strip() or "unprobed", parse_io("\n".join(lines[1:]))

    def _launch_rc(self) -> int | None:
        if self.persist_path is None:
            return None
        try:
            return int((self.persist_path.parent / "launch.rc").read_text().strip())
        except (OSError, ValueError):
            return None

    def _refresh_probes(self) -> None:
        nodes = self._probe_nodes()
        cache: dict[str, Any] = {}
        for node_id in self.node_ids:
            try:
                node = self.daemon.transport.fleet_config.node_by_id(node_id)
            except Exception:  # noqa: BLE001
                continue
            state = nodes.get(node.host) or {
                "node": "unknown",
                "detail": "node not probed",
                "src": "cluster_status",
                "containers": [],
            }
            if state.get("node") == "down":
                ctr = "unprobeable"
            elif state.get("node") == "up":
                ctr = "up" if state.get("containers") else "absent"
            else:
                ctr = "unprobeable"
            serve, io = (
                self._probe_serve(node) if ctr == "up" else ("unprobed", None)
            )
            cache[node_id] = {
                "node": state.get("node"),
                "node_ev": {
                    "src": state.get("src", "cluster_status"),
                    "ts": _utc_now(),
                    "reachable": state.get("node") == "up",
                    "detail": state.get("detail", ""),
                },
                "ctr": ctr,
                "serve": serve,
                # Cumulative /proc/<pid>/io totals; two frames apart are the
                # io-flat evidence the watch ladder's stall rule reads.
                "io": list(io) if io is not None else None,
            }
        if cache:
            with self._state_lock:
                self._last_probe = cache
                self._probe_t = _utc_now()

    def _heartbeat_frame(self, tail: str) -> dict[str, Any]:
        now = time.monotonic()
        with self._state_lock:
            sources = [
                {
                    "src": src,
                    "bytes": state["bytes"],
                    "lines": state["lines"],
                    "off": self._offsets.get(src, 0),
                    "age_s": round(now - state["at"], 1) if state["at"] else None,
                    "at_t": state["at_t"] or None,
                }
                for src, state in sorted(self._source_state.items())
            ]
            probe = dict(self._last_probe)
            probe_t = self._probe_t
            last_src = self._last_src
        primary = probe.get(self.node_ids[0], {}) if self.node_ids else {}
        return {
            "v": 1,
            "t": _utc_now(),
            "probe_t": probe_t,
            "mono": round(now, 3),
            "run": self.run_id,
            "task": self.job_id,
            "tail": tail,
            "src": last_src,
            "sources": sources,
            "node": primary.get("node", "unknown"),
            "node_ev": primary.get("node_ev")
            or {"src": "cluster_status", "ts": None, "reachable": None, "detail": "not probed yet"},
            "nodes": {node_id: probe.get(node_id) for node_id in self.node_ids if node_id in probe},
            "ctr": primary.get("ctr", "unprobeable"),
            "serve": primary.get("serve", "unprobed"),
            "probe": None,
            "exit": self._launch_rc(),
            "rotated": self._rotations,
        }

    def _write_heartbeat(self, *, terminal: str = "") -> None:
        if self.heartbeat_path is None:
            return
        with self._heartbeat_lock:
            with self._state_lock:
                if self._terminal_written:
                    return
                if terminal:
                    self._terminal_written = True
                    self._tail_override = terminal.split(":", 1)[0]
            tail = self._tail_override if terminal else self._tail()
            frame = self._heartbeat_frame(tail)
            # state/tail describe this log channel, never the boot's liveness.
            frame["state"] = self.state
            if terminal:
                frame["reason"] = terminal
            self._flush_offsets(force=True)
            line = json.dumps(frame, sort_keys=True) + "\n"
            try:
                with self.heartbeat_path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
            except OSError as exc:
                logger.warning("channel %s heartbeat failed: %s", self.id, exc)

    def _heartbeat_loop(self) -> None:
        interval = max(0.2, float(getattr(self.cfg, "heartbeat_s", 60.0)))
        while not self._hb_stop.wait(interval):
            try:
                self._refresh_probes()
            except Exception as exc:  # noqa: BLE001 - a probe must not kill the heartbeat
                logger.warning("channel %s node probe failed: %s", self.id, exc)
            try:
                self._write_heartbeat()
            except Exception:  # noqa: BLE001
                logger.exception("channel %s heartbeat failed", self.id)

    # -- supervision --------------------------------------------------------
    def _supervise(self) -> None:
        try:
            if self._claim_path is not None:
                ok, detail = claim_run_log(self._claim_path)
                if not ok:
                    self._tail_override = "refused"
                    self._set_state("refused", f"run.log claim {detail}")
                    self._write_heartbeat(terminal=f"refused: {detail}")
                    return
            if self._boot_mode and not self._attach.is_set():
                self._boot_used = True
                self._start_boot_sources()
                while not self._stop.is_set() and not self._attach.wait(0.5):
                    if time.monotonic() - self.created_at > self.cfg.max_channel_s:
                        self._set_state("failed", "max channel lifetime exceeded")
                        self.stop("max lifetime")
                        return
            if self._stop.is_set():
                return
            self._run_job_loop()
        except Exception as exc:  # noqa: BLE001 - a channel must never crash the daemon
            logger.exception("channel %s supervision failed", self.id)
            self._set_state("failed", f"{type(exc).__name__}: {exc}")
        finally:
            self._stop_boot_sources()
            with self.lock:
                if self.state not in {"ended", "failed"}:
                    self.state = "ended"
                reason = self.state
            # Write the terminal heartbeat before publishing ended_at, so a
            # reader that waits for ended_at always sees the terminal frame.
            self._write_heartbeat(terminal="ended" if reason != "refused" else "refused")
            with self.lock:
                self._end_locked(self.fatal_line or self.state)
            self._release_claim()

    def _start_boot_sources(self) -> None:
        head = self.daemon.transport.fleet_config.head_node
        launch_path = self.remote_stage_dir + "/launch.log"
        env = pinned_sparkrun_env_prefix(self.daemon.transport.fleet_config)
        sources: list[tuple[str, Any, str]] = [
            ("launch", head, f"{env}; tail -q -c +1 -F -- {shlex.quote(launch_path)}")
        ]
        # The serve log lives INSIDE the rank container (`/tmp/sparkrun_serve.log`;
        # the watchdog probes it with `docker exec`), not at that path on the
        # node.  Tailing the node path produced a permanent 0-byte source, so a
        # perf ladder's engine warnings and stalls were invisible live.  Resolve
        # this run's container by its unique staged-recipe label, then tail
        # inside the container once it appears.
        for node_id in self.node_ids:
            try:
                node = self.daemon.transport.fleet_config.node_by_id(node_id)
            except Exception:  # noqa: BLE001
                continue
            sources.append(
                (
                    f"serve:{node_id}",
                    node,
                    self._container_serve_command(env),
                )
            )
        for src, node, command in sources:
            offset = self._source_offset(src)
            # Resume from the persisted offset, not byte 1.
            command = command.replace("-c +1 -F", f"-c +{offset + 1} -F", 1)
            with self._state_lock:
                self._source_state.setdefault(src, {"bytes": 0, "lines": 0, "at": 0.0, "at_t": ""})
            thread = threading.Thread(
                target=self._tail_forever,
                args=(src, node, command, self._boot_stop, False),
                name=f"log-boot-{self.id[:6]}-{src.replace(':', '-')}",
                daemon=True,
            )
            thread.start()
            self._boot_threads.append(thread)

    def _container_serve_command(self, env: str) -> str:
        """Wait for this run's container on the node, then tail its serve log."""
        stage_dir = shlex.quote(self.remote_stage_dir.rstrip("/"))
        return (
            f"{env}; d={stage_dir}; c=''; "
            "while [ -z \"$c\" ]; do "
            "c=$(docker ps --format '{{.Names}} {{.Label \"sparkrun.recipe\"}}' 2>/dev/null "
            "| grep -F -- \"$d/\" | head -n 1 | cut -d' ' -f1); "
            "[ -n \"$c\" ] || sleep 1; done; "
            "exec docker exec \"$c\" tail -q -c +1 -F -- /tmp/sparkrun_serve.log"
        )

    def _source_offset(self, src: str) -> int:
        with self._state_lock:
            return int(self._offsets.get(src, 0))

    def _stop_boot_sources(self) -> None:
        self._boot_stop.set()
        with self._boot_lock:
            streams = list(self._boot_streams)
        for stream in streams:
            try:
                stream.close()
            except Exception:  # noqa: BLE001 - teardown is best effort
                pass
        for thread in self._boot_threads:
            thread.join(timeout=1.0)

    def _tail_forever(
        self, src: str, node: Any, command: str, stop: threading.Event, job: bool
    ) -> None:
        backoff = 0.5
        first = True
        while not stop.is_set() and not self._stop.is_set():
            stream: SSHStream | None = None
            try:
                stream = self.daemon.stream_lines(
                    node, command, idle_timeout_s=max(300.0, float(self.cfg.idle_ttl_s))
                )
                with self._boot_lock:
                    self._boot_streams.add(stream)
                with self._state_lock:
                    self._open_sources.add(src)
                    self._source_errors.pop(src, None)
                try:
                    for item in stream:
                        if stop.is_set() or self._stop.is_set():
                            return
                        self.emit(src, item.text, nbytes=item.nbytes)
                finally:
                    with self._boot_lock:
                        self._boot_streams.discard(stream)
                    with self._state_lock:
                        self._open_sources.discard(src)
                # Clean EOF: a boot source ending is not fatal; a job end is handled by caller.
                if job:
                    return
            except SSHStreamError as exc:
                if stop.is_set() or self._stop.is_set():
                    return
                with self._state_lock:
                    self._source_errors[src] = exc.kind
                    self._open_sources.discard(src)
                self.warn(f"source_{exc.kind}", f"{src}: {exc.detail or exc.kind}")
            except Exception as exc:  # noqa: BLE001
                if stop.is_set() or self._stop.is_set():
                    return
                with self._state_lock:
                    self._source_errors[src] = f"{type(exc).__name__}"
                    self._open_sources.discard(src)
                self.warn("source_error", f"{src}: {type(exc).__name__}: {exc}")
            finally:
                if stream is not None:
                    stream.close()
                self._flush_offsets(force=True)
            if stop.is_set() or self._stop.is_set():
                return
            if stop.wait(backoff) or self._stop.wait(0):
                return
            # Reconnect at the persisted offset, never from the top of the file.
            offset = self._source_offset(src)
            command = self._resume_command(src, command, offset)
            backoff = min(self.cfg.reconnect_max_s, backoff * 2.0)

    @staticmethod
    def _resume_command(src: str, command: str, offset: int) -> str:
        """Rewrite a ``tail -c +N -F -- path`` command to resume at *offset*."""
        if src == "job" or "-c +" not in command:
            return command
        head, _, tail = command.partition("-c +")
        _, _, rest = tail.partition(" -F")
        return f"{head}-c +{offset + 1} -F{rest}"


    def _job_command(self, *, first: bool, caps: dict[str, bool]) -> str:
        env = pinned_sparkrun_env_prefix(self.daemon.transport.fleet_config)
        binary = self.daemon.sparkrun_binary
        parts = [env + ";", shlex.quote(binary), "logs", shlex.quote(self.job_id)]
        if caps.get("follow"):
            parts.append("-f")
        if caps.get("all_sources"):
            parts.append("-a")
        tail_flag = caps.get("tail_flag") or ""
        if tail_flag:
            parts.extend([tail_flag, "0" if first else str(_STREAM_OVERLAP)])
        if caps.get("cluster"):
            parts.extend(["--cluster", shlex.quote(self.daemon.transport.fleet_config.cluster.name)])
        return " ".join(parts)

    def _run_job_loop(self) -> None:
        caps = self.daemon.sparkrun_caps()
        for flag, key in (("follow", "follow"), ("tail", "tail_flag"), ("all_sources", "all_sources"), ("cluster", "cluster")):
            if not caps.get(key):
                self.warn("sparkrun_flag_unsupported", flag)
        if not caps.get("follow"):
            # Cannot stream the job source: keep the channel alive on boot sources only.
            self.warn("sparkrun_follow_unsupported", "job stream disabled; boot sources retained")
            while not self._stop.wait(1.0):
                pass
            return
        backoff = 0.5
        first = True
        repeated_errors = 0
        last_error = ""
        while not self._stop.is_set():
            stream: SSHStream | None = None
            buffered: list[str] = []
            try:
                command = self._job_command(first=first, caps=caps)
                stream = self.daemon.stream_lines(
                    self.daemon.transport.fleet_config.head_node,
                    command,
                    idle_timeout_s=max(600.0, float(self.cfg.idle_ttl_s)),
                )
                with self._state_lock:
                    self._source_state.setdefault("job", {"bytes": 0, "lines": 0, "at": 0.0, "at_t": ""})
                    self._open_sources.add("job")
                    self._source_errors.pop("job", None)
                if self.state != "running":
                    self._set_state("running")
                backoff = 0.5
                if first and self._boot_used:
                    self._source_frame("job")
                for item in stream:
                    if self._stop.is_set():
                        return
                    if first:
                        self.emit("job", item.text, nbytes=item.nbytes)
                        if self._boot_used:
                            self._stop_boot_sources()
                    else:
                        buffered.append(item.text)
                        if len(buffered) >= _STREAM_OVERLAP:
                            self._flush_overlap(buffered)
                            buffered = []
                if buffered:
                    self._flush_overlap(buffered)
                if self._boot_used:
                    self._stop_boot_sources()
                self._set_state("ended")
                return
            except SSHStreamError as exc:
                if self._stop.is_set():
                    return
                detail = (exc.detail or "").strip()
                if detail != last_error:
                    self.warn(f"job_{exc.kind}", detail or exc.kind)
                    self._set_state("unreachable", detail[:500] or exc.kind)
                repeated_errors = repeated_errors + 1 if detail == last_error else 1
                last_error = detail
                if repeated_errors == 3 and exc.kind == "remote_error":
                    self.warn(
                        "job_unreachable",
                        f"sparkrun logs still failing after {repeated_errors} attempts: "
                        f"{detail[:300] or exc.kind}",
                    )
                if exc.kind == "remote_error" and any(
                    token in detail.lower()
                    for token in ("no such option", "unexpected extra argument", "invalid option")
                ):
                    self.warn("sparkrun_flag_unsupported", "runtime:dropping unsupported flags")
                    caps = {key: False for key in caps}
                    caps["follow"] = True
                    first = True
            except Exception as exc:  # noqa: BLE001
                if self._stop.is_set():
                    return
                self.warn("job_error", f"{type(exc).__name__}: {exc}")
                self._set_state("unreachable", f"{type(exc).__name__}: {exc}"[:500])
            finally:
                if stream is not None:
                    stream.close()
                with self._state_lock:
                    self._open_sources.discard("job")
                self._flush_offsets(force=True)
                if buffered and not self._stop.is_set() and not first:
                    self._flush_overlap(buffered)
            if time.monotonic() - self.created_at > self.cfg.max_channel_s:
                self._set_state("failed", "max channel lifetime exceeded")
                self.stop("max lifetime")
                return
            first = False
            if self._stop.wait(backoff):
                return
            backoff = min(self.cfg.reconnect_max_s, backoff * 2.0)

    def _flush_overlap(self, lines: list[str]) -> None:
        with self.lock:
            tail = [text for src, text in self._job_tail if src == "job"][-len(lines) :]
        overlap = 0
        for size in range(min(len(tail), len(lines)), 0, -1):
            if tail[-size:] == lines[:size]:
                overlap = size
                break
        if overlap == 0 and tail:
            with self.lock:
                self._broadcast_locked(
                    {"type": "gap", "from": self.seq, "to": self.seq + len(lines)}
                )
        for line in lines[overlap:]:
            self.emit("job", line)

    def _source_frame(self, target: str) -> None:
        with self.lock:
            self._broadcast_locked(
                {
                    "type": "source",
                    "from": ["launch", *[f"serve:{n}" for n in self.node_ids]],
                    "to": target,
                    "seq": self.seq,
                }
            )


class LogDaemon:
    """Loopback HTTP + WebSocket daemon owning all log channels."""

    def __init__(
        self,
        cfg: FactoryConfig,
        transport: SSHTransport,
        *,
        sparkrun_binary: str | None = None,
        stream_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self.transport = transport
        self.logs = cfg.app.logs
        self.sparkrun_binary = sparkrun_binary or cfg.app.sparkrun.binary
        self._stream_factory = stream_factory
        self.channels: dict[str, LogChannel] = {}
        self._lock = threading.RLock()
        self._caps: dict[str, bool] | None = None
        self._caps_version = ""
        self._head_home_value: str | None = None
        self._server: ThreadingHTTPServer | None = None
        self._port = self.logs.port
        self._gc = threading.Event()
        self.started_at = time.monotonic()

    # -- channels -----------------------------------------------------------
    def create_channel(self, body: dict[str, Any]) -> dict[str, Any]:
        job_id = str(body.get("job_id") or "").strip()
        run_id = str(body.get("run_id") or "").strip()
        if job_id and not _JOB_RE.match(job_id):
            raise ChannelError(400, "bad_request", "invalid job_id")
        if run_id and not _RUN_RE.match(run_id):
            raise ChannelError(400, "bad_request", "invalid run_id")
        if not job_id and not run_id:
            raise ChannelError(400, "bad_request", "job_id or run_id is required")
        with self._lock:
            existing = self._find_locked(job_id=job_id, run_id=run_id)
            if existing is not None:
                if job_id and not existing.job_id:
                    existing.attach(job_id)
                key = secrets.token_urlsafe(32)
                existing.add_key(key)
                response = self._channel_response(existing)
                response["key"] = key
                return response
            if len(self.channels) >= self.logs.max_channels:
                raise ChannelError(429, "too_many_channels", "channel limit reached")
            key = secrets.token_urlsafe(32)
            persist_path = self._validate_persist(body.get("persist_path"), run_id)
            remote_stage_dir = ""
            node_ids: tuple[str, ...] = ()
            if not job_id:
                remote_stage_dir = self._validate_stage_dir(body.get("remote_stage_dir"))
                nodes = body.get("node_ids") or []
                if not isinstance(nodes, list) or not all(isinstance(n, str) for n in nodes):
                    raise ChannelError(400, "bad_request", "node_ids must be a list of strings")
                known = {node.node_id for node in self.cfg.fleet.nodes}
                unknown = [n for n in nodes if n not in known]
                if unknown:
                    raise ChannelError(400, "bad_unknown_node", f"unknown node(s): {unknown}")
                node_ids = tuple(nodes)
            channel = LogChannel(
                self,
                run_id=run_id,
                job_id=job_id,
                key_hashes={hashlib.sha256(key.encode("utf-8")).hexdigest()},
                remote_stage_dir=remote_stage_dir,
                node_ids=node_ids,
                persist_path=persist_path,
            )
            if not job_id:
                channel.source = "boot"
            self.channels[channel.id] = channel
            channel.start()
            response = self._channel_response(channel)
            response["key"] = key
            return response

    def _find_locked(self, *, job_id: str, run_id: str) -> LogChannel | None:
        for channel in self.channels.values():
            if run_id and channel.run_id == run_id:
                return channel
            if job_id and channel.job_id == job_id:
                return channel
        return None

    def _validate_persist(self, raw: Any, run_id: str) -> Path | None:
        if not raw:
            if not run_id:
                return None
            raw = str(self.cfg.app.paths.logs_dir / "channels" / f"{run_id}.log")
        path = Path(str(raw)).expanduser().resolve(strict=False)
        state = self.cfg.app.paths.state_dir.resolve()
        try:
            path.relative_to(state)
        except ValueError as exc:
            raise ChannelError(400, "bad_persist_path", "persist_path must be under state_dir") from exc
        return path

    def _head_home(self) -> str:
        """Resolve the head user's home exactly as the executor's staging base does."""
        if self._head_home_value is not None:
            return self._head_home_value
        cluster = self.cfg.fleet.cluster
        if cluster.sparkrun_home:
            home = cluster.sparkrun_home.rstrip("/")
        else:
            res = self.transport.run_head('printf "%s\\n" "$HOME"', timeout=15.0)
            lines = res.stdout.strip().splitlines()
            if not res.ok or not lines or not lines[0].startswith("/"):
                raise ChannelError(
                    400,
                    "head_home_unavailable",
                    "cannot resolve head $HOME for the stage base",
                )
            home = lines[0].strip().rstrip("/")
        self._head_home_value = home
        return home

    def _validate_stage_dir(self, raw: Any) -> str:
        text = str(raw or "").strip()
        if not text:
            raise ChannelError(400, "bad_request", "remote_stage_dir is required for a boot channel")
        cleaned = validate_remote_stage_path(text)
        configured = validate_remote_stage_path(self.cfg.fleet.cluster.remote_stage_dir)
        bases = [configured]
        if configured.startswith("~/"):
            suffix = configured[2:].lstrip("/")
            bases.append(validate_remote_stage_path(f"{self._head_home()}/{suffix}"))
        if not any(
            cleaned == base or cleaned.startswith(base.rstrip("/") + "/")
            for base in bases
        ):
            raise ChannelError(
                400,
                "bad_remote_stage_dir",
                "remote_stage_dir is outside the resolved stage base",
            )
        return cleaned

    def _channel_response(self, channel: LogChannel) -> dict[str, Any]:
        host = "127.0.0.1" if self.logs.host in {"127.0.0.1", "localhost"} else "[::1]"
        return {
            **channel.snapshot(),
            "ws_url": f"ws://{host}:{self._port}/ws/{channel.id}",
            "expires_at": (
                datetime.now(timezone.utc)
                + timedelta(seconds=max(0.0, self.logs.max_channel_s - (time.monotonic() - channel.created_at)))
            ).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }

    def get_channel(self, channel_id: str, key: str) -> LogChannel:
        channel = self.channels.get(channel_id)
        if channel is None:
            raise ChannelError(404, "unknown_channel", "unknown channel")
        if not channel.check_key(key):
            raise ChannelError(401, "bad_channel_key", "invalid channel key")
        if (
            channel.ended_at is not None
            and time.monotonic() - channel.ended_at > self.logs.grace_s
        ):
            raise ChannelError(410, "channel_gone", "channel ended beyond its grace window")
        return channel

    def delete_channel(self, channel_id: str, key: str) -> None:
        channel = self.get_channel(channel_id, key)
        channel.stop("revoked")
        with self._lock:
            self.channels.pop(channel.id, None)

    def health(self) -> dict[str, Any]:
        with self._lock:
            states: dict[str, int] = {}
            for channel in self.channels.values():
                states[channel.state] = states.get(channel.state, 0) + 1
        return {"ok": True, "channels": len(self.channels), "states": states}

    def stream_lines(self, node: Any, command: str, *, idle_timeout_s: float) -> Any:
        if self._stream_factory is not None:
            return self._stream_factory(node, command, idle_timeout_s=idle_timeout_s)
        return self.transport.stream_lines(node, command, idle_timeout_s=idle_timeout_s)

    # -- capability probe ---------------------------------------------------
    def sparkrun_caps(self) -> dict[str, bool]:
        if self._caps is not None:
            return self._caps
        env = pinned_sparkrun_env_prefix(self.transport.fleet_config)
        binary = shlex.quote(self.sparkrun_binary)
        version = self.transport.run_head(f"{env}; {binary} --version", timeout=20.0)
        help_res = self.transport.run_head(f"{env}; {binary} logs --help", timeout=20.0)
        text = help_res.stdout if help_res.ok else ""
        self._caps_version = version.stdout.strip() if version.ok else ""
        if not help_res.ok:
            logger.warning("sparkrun_probe_unavailable: %s", help_res.transport_error or help_res.stderr[:200])
            self._caps = {
                "follow": True,
                "tail_flag": "--tail",
                "all_sources": True,
                "cluster": True,
            }
            return self._caps
        tail_flag = "--tail" if "--tail" in text else ("--lines" if "--lines" in text else "")
        self._caps = {
            "follow": "--follow" in text or "-f," in text or "-f " in text,
            "tail_flag": tail_flag,
            "all_sources": "--all-sources" in text,
            "cluster": "--cluster" in text,
        }
        return self._caps

    # -- server -------------------------------------------------------------
    def build_server(self) -> ThreadingHTTPServer:
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
                logger.debug("http %s", fmt % args)

            def _guard(self) -> None:
                host_header = self.headers.get("Host", "")
                host = host_header.split(":")[0].strip("[]")
                if host not in _LOOPBACK_HOSTS:
                    raise ChannelError(403, "bad_host", "loopback only")
                origin = self.headers.get("Origin", "")
                if origin:
                    parsed = urlsplit(origin)
                    if parsed.hostname not in _LOOPBACK_HOSTS:
                        raise ChannelError(403, "bad_origin", "loopback origin only")

            def _json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.close_connection = True

            def _error(self, error: ChannelError) -> None:
                self._json(error.status, {"error": error.code, "detail": error.detail})

            def _body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 65536:
                    raise ChannelError(413, "too_large", "request body too large")
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                except ValueError as exc:
                    raise ChannelError(400, "bad_json", str(exc)) from exc
                if not isinstance(parsed, dict):
                    raise ChannelError(400, "bad_json", "object required")
                return parsed

            def _bearer(self) -> str:
                value = self.headers.get("Authorization", "")
                return value[7:].strip() if value.startswith("Bearer ") else ""

            def do_GET(self) -> None:  # noqa: N802
                try:
                    self._guard()
                    parsed = urlsplit(self.path)
                    parts = [p for p in parsed.path.split("/") if p]
                    if parsed.path == "/healthz":
                        self._json(200, daemon.health())
                        return
                    if len(parts) == 2 and parts[0] == "channels":
                        key = self._bearer()
                        channel = daemon.get_channel(parts[1], key)
                        self._json(200, channel.snapshot())
                        return
                    if len(parts) == 2 and parts[0] == "ws":
                        self._serve_ws(parsed, parts[1])
                        return
                    self._json(404, {"error": "not_found"})
                except ChannelError as exc:
                    self._error(exc)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("logd GET failed")
                    self._error(ChannelError(500, "internal", f"{type(exc).__name__}: {exc}"))

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._guard()
                    parsed = urlsplit(self.path)
                    parts = [p for p in parsed.path.split("/") if p]
                    if parsed.path == "/channels":
                        self._json(200, daemon.create_channel(self._body()))
                        return
                    self._json(404, {"error": "not_found"})
                except ChannelError as exc:
                    self._error(exc)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("logd POST failed")
                    self._error(ChannelError(500, "internal", f"{type(exc).__name__}: {exc}"))

            def do_DELETE(self) -> None:  # noqa: N802
                try:
                    self._guard()
                    parsed = urlsplit(self.path)
                    parts = [p for p in parsed.path.split("/") if p]
                    if len(parts) == 2 and parts[0] == "channels":
                        daemon.delete_channel(parts[1], self._bearer())
                        self._json(200, {"revoked": True})
                        return
                    self._json(404, {"error": "not_found"})
                except ChannelError as exc:
                    self._error(exc)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("logd DELETE failed")
                    self._error(ChannelError(500, "internal", f"{type(exc).__name__}: {exc}"))

            def _serve_ws(self, parsed: Any, channel_id: str) -> None:
                offered = self.headers.get("Sec-WebSocket-Protocol", "")
                key = logwire.key_from_protocol_header(offered) or self._bearer()
                if not key:
                    raise ChannelError(401, "bad_channel_key", "channel key required")
                channel = daemon.get_channel(channel_id, key)
                client_key = self.headers.get("Sec-WebSocket-Key", "")
                if self.headers.get("Upgrade", "").lower() != "websocket" or not client_key:
                    raise ChannelError(400, "bad_upgrade", "websocket upgrade required")
                query = parse_qs(parsed.query)
                try:
                    since = int((query.get("since") or ["0"])[0])
                except ValueError:
                    raise ChannelError(400, "bad_since", "since must be an integer") from None
                self.send_response(101)
                self.send_header("Upgrade", "websocket")
                self.send_header("Connection", "Upgrade")
                self.send_header("Sec-WebSocket-Accept", logwire.accept_key(client_key))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.flush()
                self.close_connection = True
                conn = logwire.WSConnection(self.connection, self.rfile, self.wfile)
                subscriber, initial = channel.subscribe(since)
                try:
                    conn.send_json(
                        {
                            "type": "hello",
                            "channel": channel.id,
                            "state": channel.state,
                            "seq": channel.seq,
                            "source": channel.source,
                        }
                    )
                    for frame in initial:
                        conn.send_json(frame)
                    end_sent = any(frame.get("type") == "end" for frame in initial)
                    last_ping = time.monotonic()
                    while True:
                        drained = False
                        while True:
                            try:
                                frame = subscriber.queue.get_nowait()
                            except queue.Empty:
                                break
                            if frame is None:
                                conn.send_close(1013, "subscriber too slow")
                                return
                            conn.send_json(frame)
                            if isinstance(frame, dict) and frame.get("type") == "end":
                                end_sent = True
                            drained = True
                        if not drained:
                            time.sleep(0.05)
                        with channel.lock:
                            ended = channel.ended_at is not None
                            end_frame = channel._end_frame_locked() if ended else None
                        if ended and not end_sent:
                            # Drain frames queued between the check and the drain
                            # above, then terminate: no line may be dropped at end.
                            while True:
                                try:
                                    tail_frame = subscriber.queue.get_nowait()
                                except queue.Empty:
                                    break
                                if tail_frame is None:
                                    break
                                conn.send_json(tail_frame)
                                if isinstance(tail_frame, dict) and tail_frame.get("type") == "end":
                                    end_sent = True
                            conn.send_json(end_frame)
                            end_sent = True
                            conn.send_close(1000, "channel ended")
                            return
                        if channel._stop.is_set():
                            # stop() has queued the end frame; drain what is left and
                            # terminate here rather than leaving the loop above, which
                            # would drop the frame (the client then idles to timeout).
                            while True:
                                try:
                                    tail_frame = subscriber.queue.get_nowait()
                                except queue.Empty:
                                    break
                                if tail_frame is None:
                                    break
                                conn.send_json(tail_frame)
                                if isinstance(tail_frame, dict) and tail_frame.get("type") == "end":
                                    end_sent = True
                            if not end_sent:
                                with channel.lock:
                                    stop_frame = channel._end_frame_locked()
                                conn.send_json(stop_frame)
                            conn.send_close(1000, "channel ended")
                            return
                        if select.select([self.connection], [], [], 0.2)[0]:
                            conn.read_control(0.2)
                        if conn.closed:
                            return
                        if time.monotonic() - last_ping > 30.0:
                            conn.send_ping(b"af")
                            last_ping = time.monotonic()
                except (logwire.WSProtocolError, OSError):
                    conn.send_close(logwire.CLOSE_PROTOCOL, "protocol error")
                finally:
                    channel.unsubscribe(subscriber)

        server = ThreadingHTTPServer((self.logs.host, self.logs.port), Handler)
        server.daemon_threads = True
        self._server = server
        self._port = int(server.server_address[1])
        return server

    def serve_forever(self) -> None:
        server = self._server or self.build_server()
        gc = threading.Thread(target=self._gc_loop, name="logd-gc", daemon=True)
        gc.start()
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            self.shutdown()

    def _gc_loop(self) -> None:
        while not self._gc.wait(5.0):
            now = time.monotonic()
            with self._lock:
                stale = []
                for channel in self.channels.values():
                    idle = now - channel.last_seen
                    ended = channel.ended_at is not None and now - channel.ended_at > self.logs.grace_s
                    if ended or (not channel.subscribers and idle > self.logs.idle_ttl_s):
                        stale.append(channel)
                for channel in stale:
                    channel.stop("gc")
                    self.channels.pop(channel.id, None)

    def shutdown(self) -> None:
        self._gc.set()
        with self._lock:
            channels = list(self.channels.values())
        for channel in channels:
            channel.stop("shutdown")
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
