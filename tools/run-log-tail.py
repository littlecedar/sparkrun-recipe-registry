#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tail one arm's live logs into a receipt: `run.log`, heartbeat, resume offsets.

Why this exists. `tools/run-arm.sh`'s `launch.log` stops at sparkrun's ready banner
(`sparkrun run` detaches after readiness), and the engine's real output is
`/tmp/sparkrun_serve.log` inside the container, not `docker logs` (PID 1 is
`sleep infinity` and the serve is exec'd detached). The arm therefore has no record
of what the serve printed after it was ready, and no way to tell a legitimately
silent serve from a dead instrument.

What this writes, beside `task-id.txt`:

    run.log                 `2026-12-09T12:00:00.123Z [serve:198.51.100.31] text` lines
    run.heartbeat.jsonl     one JSON frame per `--interval`, and a terminal frame
    run.offsets.json        per-source byte offsets, so a reconnect resumes
    run.log.owner           one tailer per receipt; a live claim refuses the second

The heartbeat's `node`/`node_ev` come from the fleet's own probe
(`sparkrun cluster status --json`, the `ClusterStatus.errors` map the TUI paints),
never from this tailer's ssh failing: a node the fleet cannot reach is `down`, an
unreadable probe is `unknown`, and a node the fleet can reach while our stream
erroring is still `up`.

Usage:
    tools/run-log-tail.py --receipt DIR --task-id TID --hosts 198.51.100.31[,198.51.100.32]

Stdlib only. Exit: 0 ended, 1 claim refused, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SERVE_LOG = "/tmp/sparkrun_serve.log"
CONTAINER_RE = "name=^sparkrun_{task}_"
TERMINAL = {"ended", "killed", "refused"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def pid_starttime(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[-1].split()[19]
    except (OSError, IndexError):
        return ""


def claim(path: Path) -> tuple[bool, str]:
    """Take one owner per receipt; a live claim by another process refuses the caller."""
    payload = {
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "pgid": os.getpgid(0),
        "boot_id": boot_id(),
        "starttime": pid_starttime(os.getpid()),
        "at": utc_now(),
    }
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        try:
            held = json.loads(path.read_text() or "{}")
        except (OSError, ValueError):
            held = {}
        pid = int(held.get("pid") or 0)
        if (
            pid > 0
            and held.get("boot_id") == boot_id()
            and pid_starttime(pid) == str(held.get("starttime") or "")
        ):
            return False, f"held by pid {pid} on {held.get('host', '?')}"
        sys.stderr.write(f"run.log claim at {path} is stale ({held}); taking it over\n")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return True, ""


def release(path: Path) -> None:
    try:
        held = json.loads(path.read_text() or "{}")
    except (OSError, ValueError):
        return
    if held.get("pid") == os.getpid() and held.get("starttime") == pid_starttime(os.getpid()):
        try:
            path.unlink()
        except OSError:
            pass


class Tail:
    """The receipt's live artifact: one writer, one heartbeat, per-source offsets."""

    def __init__(self, receipt: Path, task: str, hosts: list[str], args: argparse.Namespace) -> None:
        self.receipt = receipt
        self.task = task
        self.hosts = hosts
        self.args = args
        self.log_path = receipt / "run.log"
        self.heartbeat_path = receipt / "run.heartbeat.jsonl"
        self.offsets_path = receipt / "run.offsets.json"
        self.claim_path = receipt / "run.log.owner"
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.offsets = self._load_offsets()
        self.sources: dict[str, dict[str, object]] = {}
        self.open: set[str] = set()
        self.errors: dict[str, str] = {}
        self.last_src = ""
        self.rotations = 0
        self.persist_bytes = 0
        self.tail_state = ""
        self.terminal = ""
        self.probes: dict[str, dict[str, object]] = {}
        self.containers: dict[str, str] = {}
        self.serves: dict[str, str] = {}
        self.proc = subprocess
        self.streams: list[subprocess.Popen[str]] = []

    # -- files -------------------------------------------------------------
    def _load_offsets(self) -> dict[str, int]:
        try:
            loaded = json.loads(self.offsets_path.read_text() or "{}")
        except (OSError, ValueError):
            return {}
        return {str(k): int(v) for k, v in loaded.items() if isinstance(v, (int, float))}

    def flush_offsets(self) -> None:
        with self.lock:
            tmp = self.offsets_path.with_name(self.offsets_path.name + ".tmp")
            try:
                tmp.write_text(json.dumps(self.offsets))
                os.replace(tmp, self.offsets_path)
            except OSError as exc:
                sys.stderr.write(f"offset persist failed: {exc}\n")

    def emit(self, src: str, text: str, nbytes: int | None = None) -> None:
        text = text.replace("\x00", "").rstrip("\n")
        consumed = nbytes if nbytes is not None else len(text.encode("utf-8")) + 1
        raw = f"{utc_now()} [{src}] {text}\n".encode("utf-8", errors="replace")
        with self.lock:
            if self.terminal:
                return
            try:
                if self.persist_bytes + len(raw) > self.args.max_bytes:
                    self._rotate()
                with self.log_path.open("ab") as handle:
                    handle.write(raw)
                self.persist_bytes += len(raw)
            except OSError as exc:
                sys.stderr.write(f"run.log write failed: {exc}\n")
            state = self.sources.setdefault(src, {"bytes": 0, "lines": 0, "at": 0.0, "at_t": ""})
            state["bytes"] = int(state["bytes"]) + consumed
            state["lines"] = int(state["lines"]) + 1
            state["at"] = time.monotonic()
            state["at_t"] = utc_now()
            self.offsets[src] = self.offsets.get(src, 0) + consumed
            self.last_src = src

    def _rotate(self) -> None:
        try:
            if self.log_path.exists():
                os.replace(self.log_path, self.log_path.with_name(self.log_path.name + ".1"))
            self.persist_bytes = 0
            self.rotations += 1
        except OSError:
            pass

    # -- sources -----------------------------------------------------------
    def _local_launch(self) -> None:
        path = self.receipt / "launch.log"
        while not self.stop.is_set():
            try:
                with path.open("rb") as handle:
                    handle.seek(self.offsets.get("launch", 0))
                    for line in handle:
                        if self.stop.is_set():
                            return
                        self.emit("launch", line.decode("utf-8", errors="replace"), nbytes=len(line))
                        self.flush_offsets()
            except FileNotFoundError:
                pass
            except OSError as exc:
                with self.lock:
                    self.errors["launch"] = f"{type(exc).__name__}"
            self.stop.wait(0.2)

    def _remote_shell(self, host: str, command: str) -> list[str]:
        return [
            self.args.ssh,
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            f"{self.args.ssh_user}@{host}",
            command,
        ]

    def _serve_loop(self, host: str) -> None:
        src = f"serve:{host}"
        backoff = 0.5
        while not self.stop.is_set():
            offset = self.offsets.get(src, 0)
            command = (
                f"n=$(docker ps --filter {shlex.quote(CONTAINER_RE.format(task=self.task))}"
                " --format '{{.Names}}' | head -1); "
                '[ -n "$n" ] || { echo "no container for this task" >&2; exit 3; }; '
                f"docker exec \"$n\" tail -q -c +{offset + 1} -F -- {shlex.quote(SERVE_LOG)}"
            )
            # tail -F follows rotation; -c +N resumes at the persisted byte.
            proc: subprocess.Popen[str] | None = None
            try:
                proc = self.proc.Popen(
                    self._remote_shell(host, command),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                with self.lock:
                    self.streams.append(proc)
                    self.open.add(src)
                    self.errors.pop(src, None)
                assert proc.stdout is not None
                for line in proc.stdout:
                    if self.stop.is_set():
                        break
                    self.emit(src, line, nbytes=len(line.encode("utf-8")))
                    self.flush_offsets()
                with self.lock:
                    self.open.discard(src)
                if self.stop.is_set():
                    return
                err = (proc.stderr.read() if proc.stderr else "").strip().splitlines()
                kind = "remote_error" if proc.returncode not in (0, None) else "eof"
                with self.lock:
                    self.errors[src] = kind
                if err:
                    sys.stderr.write(f"{src}: {err[-1][:200]}\n")
            except OSError as exc:
                with self.lock:
                    self.errors[src] = "spawn_error"
                    self.open.discard(src)
                sys.stderr.write(f"{src}: {exc}\n")
            finally:
                if proc is not None:
                    with self.lock:
                        self.open.discard(src)
                        if proc in self.streams:
                            self.streams.remove(proc)
                    if proc.poll() is None:
                        proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                self.flush_offsets()
            self.stop.wait(backoff)
            backoff = min(15.0, backoff * 2.0)

    # -- probes ------------------------------------------------------------
    def _run(self, argv: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 255, "", f"{type(exc).__name__}: {exc}"
        return done.returncode, done.stdout, done.stderr

    def probe_nodes(self) -> None:
        command = [self.args.sparkrun, "cluster", "status", "--hosts", ",".join(self.hosts), "--json"]
        rc, out, err = self._run(command, timeout=40.0)
        detail = (err or "").strip()[:300]
        if rc != 0:
            self.probes = {
                host: {
                    "node": "unknown",
                    "node_ev": {
                        "src": "cluster_status",
                        "ts": utc_now(),
                        "reachable": None,
                        "detail": f"probe failed: {detail or f'rc={rc}'}",
                    },
                }
                for host in self.hosts
            }
            return
        try:
            data = json.loads(out[out.index("{"):])
        except (ValueError, json.JSONDecodeError):
            self.probes = {
                host: {
                    "node": "unknown",
                    "node_ev": {
                        "src": "cluster_status",
                        "ts": utc_now(),
                        "reachable": None,
                        "detail": "probe output is not JSON",
                    },
                }
                for host in self.hosts
            }
            return
        errors = data.get("errors") or {}
        reachable: set[str] = set(data.get("idle_hosts") or [])
        reachable.update(data.get("preparing_hosts") or [])
        for group in (data.get("groups") or {}).values():
            for member in group.get("containers") or []:
                reachable.add(str(member.get("host") or ""))
        for entry in data.get("solo_entries") or []:
            reachable.add(str(entry.get("host") or ""))
        probes: dict[str, dict[str, object]] = {}
        for host in self.hosts:
            if host in errors:
                node, why = "down", str(errors[host])[:300]
            elif host in reachable:
                node, why = "up", ""
            else:
                node, why = "unknown", "host absent from the status report"
            probes[host] = {
                "node": node,
                "node_ev": {
                    "src": "cluster_status",
                    "ts": utc_now(),
                    "reachable": node == "up",
                    "detail": why,
                },
            }
        self.probes = probes

    def probe_host(self, host: str) -> tuple[str, str]:
        """(container, serve) for one host, from the task's own container only."""
        command = (
            f"n=$(docker ps --filter {shlex.quote(CONTAINER_RE.format(task=self.task))}"
            " --format '{{.Names}}' | head -1); "
            '[ -n "$n" ] || { echo "ctr=absent"; exit 0; }; '
            "state=$(docker inspect -f '{{.State.Status}}' \"$n\" 2>/dev/null || echo unknown); "
            "echo \"ctr=$state\"; "
            "docker exec \"$n\" sh -c "
            "'p=$(cat /tmp/sparkrun_serve.pid 2>/dev/null) && kill -0 \"$p\" 2>/dev/null "
            "&& echo serve=alive || echo serve=gone' 2>/dev/null || echo serve=unprobed"
        )
        rc, out, _err = self._run(self._remote_shell(host, command), timeout=25.0)
        ctr, serve = "unprobeable", "unprobed"
        if rc == 0:
            for line in out.splitlines():
                if line.startswith("ctr="):
                    ctr = line[4:].strip() or "absent"
                elif line.startswith("serve="):
                    serve = line[6:].strip() or "unprobed"
            ctr = "up" if ctr == "running" else ("absent" if ctr == "absent" else ctr)
        return ctr, serve

    # -- heartbeat ---------------------------------------------------------
    def frame(self) -> dict[str, object]:
        now = time.monotonic()
        with self.lock:
            sources = [
                {
                    "src": src,
                    "bytes": int(state["bytes"]),
                    "lines": int(state["lines"]),
                    "off": self.offsets.get(src, 0),
                    "age_s": round(now - float(state["at"]), 1) if state["at"] else None,
                    "at_t": state["at_t"] or None,
                }
                for src, state in sorted(self.sources.items())
            ]
            if self.terminal:
                tail = self.terminal
            elif self.open:
                tail = "attached"
            elif self.errors:
                tail = "retrying"
            else:
                tail = "attaching"
            primary = self.probes.get(self.hosts[0], {})
            nodes = {
                host: {
                    **(self.probes.get(host, {}) or {}),
                    "ctr": self.containers.get(host, "unprobeable"),
                    "serve": self.serves.get(host, "unprobed"),
                }
                for host in self.hosts
            }
        return {
            "v": 1,
            "t": utc_now(),
            "mono": round(now, 3),
            "run": self.receipt.name,
            "task": self.task,
            "tail": tail,
            "src": self.last_src,
            "sources": sources,
            "node": primary.get("node", "unknown"),
            "node_ev": primary.get("node_ev")
            or {"src": "cluster_status", "ts": None, "reachable": None, "detail": "not probed yet"},
            "nodes": nodes,
            "ctr": self.containers.get(self.hosts[0], "unprobeable"),
            "serve": self.serves.get(self.hosts[0], "unprobed"),
            "probe": None,
            "exit": self._launch_rc(),
            "rotated": self.rotations,
        }

    def _launch_rc(self) -> int | None:
        try:
            return int((self.receipt / "launch.rc").read_text().strip())
        except (OSError, ValueError):
            return None

    def write_heartbeat(self, terminal: str = "") -> None:
        with self.lock:
            if terminal:
                self.terminal = terminal.split(":", 1)[0]
        frame = self.frame()
        frame["state"] = "ended" if self.terminal else "running"
        if terminal:
            frame["reason"] = terminal
        with self.lock:
            try:
                with self.heartbeat_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(frame, sort_keys=True) + "\n")
            except OSError as exc:
                sys.stderr.write(f"heartbeat write failed: {exc}\n")
        self.flush_offsets()

    def _heartbeat_loop(self) -> None:
        while not self.stop.wait(self.args.interval):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - a probe must not kill the heartbeat
                sys.stderr.write(f"heartbeat tick failed: {type(exc).__name__}: {exc}\n")

    def tick(self) -> None:
        """Probe every host and write one heartbeat: the timer's cadence is `--interval`."""
        self.probe_nodes()
        self.serves: dict[str, str] = {}
        for host in self.hosts:
            node = self.probes.get(host, {}).get("node")
            if node == "down":
                self.containers[host] = "unprobeable"
                self.serves[host] = "unprobed"
                continue
            ctr, serve = self.probe_host(host)
            self.containers[host] = ctr
            self.serves[host] = serve if ctr == "up" else "unprobed"
        if not self.terminal:
            self.write_heartbeat()

    # -- lifetime ----------------------------------------------------------
    def _graceful(self, reason: str) -> None:
        """Terminal frame: a deploy kill with every container gone ends the run honestly."""
        with self.lock:
            if self.terminal:
                return
        containers_absent = False
        if reason == "killed":
            try:
                self.probe_nodes()
                containers_absent = all(
                    self.probe_host(host)[0] == "absent" for host in self.hosts
                )
            except Exception:  # noqa: BLE001 - a terminal frame must not depend on a probe
                containers_absent = False
        self.write_heartbeat(terminal="ended: containers absent" if containers_absent else reason)

    def run(self) -> int:
        ok, detail = claim(self.claim_path)
        if not ok:
            sys.stderr.write(f"run.log claim refused: {detail}\n")
            self.terminal = "refused"
            self.write_heartbeat(terminal=f"refused: {detail}")
            return 1
        self.receipt.mkdir(parents=True, exist_ok=True)
        try:
            self.persist_bytes = self.log_path.stat().st_size if self.log_path.exists() else 0
        except OSError:
            self.persist_bytes = 0
        self.serves: dict[str, str] = {}
        threads = [threading.Thread(target=self._local_launch, daemon=True)]
        for host in self.hosts:
            threads.append(threading.Thread(target=self._serve_loop, args=(host,), daemon=True))
        for thread in threads:
            thread.start()
        hb = threading.Thread(target=self._heartbeat_loop, daemon=True)
        hb.start()
        absent_polls = 0
        reason = "ended"
        try:
            while not self.stop.is_set():
                if not any(value == "up" for value in self.containers.values()):
                    absent = bool(self.containers) and all(
                        value == "absent" for value in self.containers.values()
                    )
                    absent_polls = absent_polls + 1 if absent else 0
                    if absent_polls >= 2:
                        reason = "ended: all containers absent"
                        break
                self.stop.wait(self.args.poll)
        finally:
            self.stop.set()
            self._graceful("killed" if reason == "killed" else reason)
            for proc in list(self.streams):
                if proc.poll() is None:
                    proc.terminate()
            release(self.claim_path)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--hosts", required=True, help="comma-separated SSH hosts, rank order")
    parser.add_argument("--interval", type=float, default=60.0, help="heartbeat seconds")
    parser.add_argument("--poll", type=float, default=10.0, help="container-absence poll seconds")
    parser.add_argument("--max-bytes", type=int, default=16 * 1024 * 1024)
    parser.add_argument("--ssh", default="ssh")
    parser.add_argument("--ssh-user", default="red")
    parser.add_argument("--sparkrun", default="sparkrun")
    args = parser.parse_args(argv)
    hosts = [host.strip() for host in args.hosts.split(",") if host.strip()]
    if not hosts or not args.task_id:
        parser.error("--hosts and --task-id are required")
    if not args.receipt.is_dir():
        parser.error(f"--receipt {args.receipt} is not a directory")
    tail = Tail(args.receipt.resolve(), args.task_id, hosts, args)

    def _term(_signum: int, _frame: object) -> None:
        tail.stop.set()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    return tail.run()


if __name__ == "__main__":
    sys.exit(main())
