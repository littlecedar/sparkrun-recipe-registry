#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Say whether a serve is stalled while its container still reads `Up`.

The container's PID 1 is a keeper, so a dead serve's container stays up and
`RestartCount` stays 0; GPU utilisation is no verdict either — a 3.5-minute
prefill at 96 % util was observed as normal progress. Two samples of the rank
log's size decide growth, and the endpoint is asked in the same line:

    stallprobe: rank=0 log=/cache/runtime/aneda/logs/rank.0.log size=1B
      growth=+0B port=down state=stalled oea=4,12,9

`state=stalled` means no growth AND no answer from the endpoint when no fatal
line is present (a fatal line is evidence enough on its own). `oea` records
`ANEDA_OEA` — `unset`, `""`, or its value — because the documented falsifier for
a steady-state stall is a boot with `ANEDA_OEA=""`.
"""

from __future__ import annotations

import argparse
import datetime
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

#: The stall probe's own verdict is a failure signal, not a crash.
STALLED = 3

#: A dump's gdb leg is the only one that can take long; everything else is bounded.
GDB_TIMEOUT_S = 90.0
DUMP_TIMEOUT_S = 20.0
DUMP_OUTPUT_CAP = 2 << 20


def _size(path: Path) -> int | None:
    try:
        return path.stat().st_size
    except OSError:
        return None


def probe_port(port: int | None, *, timeout: float = 5.0) -> str:
    """``up`` when anything answers HTTP, ``down`` when nothing does."""
    if port is None:
        return "unknown"
    url = f"http://127.0.0.1:{port}/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return "up" if response.status < 500 else f"http-{response.status}"
    except urllib.error.HTTPError as exc:
        # Any HTTP answer proves the front is alive (401 when auth is on).
        return "up" if exc.code < 500 else f"http-{exc.code}"
    except (urllib.error.URLError, OSError):
        return "down"


def verdict(growth: int | None, port: str) -> str:
    """One word for the pair; growth first, because a quiet log can be a prefill."""
    if growth is None:
        return "no-log"
    if growth:
        return "progress"
    if port == "up":
        return "quiet"
    if port == "down":
        return "stalled"
    return "silent"


def oea_state(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    if "ANEDA_OEA" not in env:
        return "unset"
    return env["ANEDA_OEA"] or '""'


def report(
    rank: int,
    log: Path,
    before: int | None,
    after: int | None,
    port: str,
    oea: str,
) -> tuple[str, str]:
    """The one evidence line plus its verdict, so the caller can exit on it."""
    growth = None if before is None or after is None else after - before
    state = verdict(growth, port)
    sign = "+" if growth is not None and growth >= 0 else ""
    return (
        f"stallprobe: rank={rank} log={log} size={after if after is not None else 0}B"
        f" growth={sign}{growth if growth is not None else 0}B port={port}"
        f" state={state} oea={oea}",
        state,
    )


def _run(argv: list[str], timeout: float) -> tuple[int, str]:
    """Run one bounded diagnostic command; a failure is text, never a raise."""
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False
        )
        return done.returncode, ((done.stdout or "") + (done.stderr or ""))[:DUMP_OUTPUT_CAP]
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, f"{type(exc).__name__}: {exc}"


def _aneda_container() -> str:
    """The node's aneda container name (docker ps, newest first); ``""`` if none."""
    rc, out = _run(
        ["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}|{{.Label \"sparkrun.recipe\"}}"],
        DUMP_TIMEOUT_S,
    )
    if rc != 0:
        return ""
    for line in out.splitlines():
        if "aneda" in line.lower():
            return line.split("|", 1)[0]
    return ""


def _engine_pid(container: str) -> tuple[int, str]:
    """The engine's pid *inside* the container, by exact command name."""
    rc, out = _run(
        ["docker", "exec", container, "sh", "-c", "pidof dsgb10_rank || pgrep -x dsgb10_rank"],
        DUMP_TIMEOUT_S,
    )
    for word in out.split():
        if word.isdigit():
            return int(word), ""
    return 0, f"no dsgb10_rank pid (rc {rc}): {out.strip()[:200]}"


def _task_states(container: str, pid: int) -> str:
    script = (
        f'pid={pid}; [ -d /proc/$pid/task ] || {{ echo "no /proc/$pid/task"; exit 0; }}\n'
        'for t in /proc/$pid/task/*; do '
        'read -r _ comm state _ _ _ _ _ _ _ _ _ _ _ wchan < "$t/stat" 2>/dev/null || continue; '
        'printf "%s pid=%s comm=%s state=%s wchan=%s\\n" "$(basename "$t")" "$pid" "$comm" "$state" "$wchan"; '
        "done\n"
    )
    rc, out = _run(["docker", "exec", container, "sh", "-c", script], DUMP_TIMEOUT_S)
    return out if out else f"task states unreadable (rc {rc})"


def dump(root: Path, *, container: str = "", records: int = 200) -> Path:
    """One wedged serve's stack, task states and last records into ``<root>/stalls/<ts>/``.

    Everything this writes is under the mounted host ext4 (``root``), never the
    HF cache. gdb runs inside the container on the engine's own pid: the host
    user owns no ptrace rights over the container's root process.
    """
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = Path(root) / "stalls" / ts
    out.mkdir(parents=True, exist_ok=True)
    container = container or _aneda_container()
    lines = [f"ts={ts} root={root} container={container or '<none>'}"]
    (out / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if not container:
        (out / "engine.txt").write_text("no aneda container on this node\n", encoding="utf-8")
        print(f"dump: dir={out} files=2 bytes=0 container=none")
        return out
    rc, inspect = _run(["docker", "inspect", container], DUMP_TIMEOUT_S)
    (out / "inspect.json").write_text(inspect or f"docker inspect rc={rc}\n", encoding="utf-8")
    pid, why = _engine_pid(container)
    (out / "engine.txt").write_text(f"container_pid={pid} {why}\n", encoding="utf-8")
    if pid:
        rc, bt = _run(
            ["docker", "exec", container, "gdb", "-batch", "-p", str(pid),
             "-ex", "thread apply all bt"],
            GDB_TIMEOUT_S,
        )
        (out / "gdb.txt").write_text(
            bt or f"gdb unavailable in the container (rc {rc})\n", encoding="utf-8"
        )
        (out / "tasks.txt").write_text(_task_states(container, pid), encoding="utf-8")
    rc, smi = _run(["nvidia-smi"], DUMP_TIMEOUT_S)
    (out / "nvidia-smi.txt").write_text(smi or f"nvidia-smi rc={rc}\n", encoding="utf-8")
    log = Path(root) / "logs" / "rank.0.log"
    if not log.exists():
        candidates = sorted((Path(root) / "logs").glob("rank.*.log"))
        log = candidates[0] if candidates else log
    if log.exists():
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-records:]
        (out / "log-tail.txt").write_text("\n".join(tail) + "\n", encoding="utf-8")
    total = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    print(f"dump: dir={out} files={sum(1 for p in out.iterdir() if p.is_file())} bytes={total}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(os.environ.get("ANEDA_ROOT") or "/cache/runtime/aneda"),
    )
    parser.add_argument(
        "--rank", type=int, default=int(os.environ.get("ANEDA_NODE_RANK") or 0)
    )
    parser.add_argument("--log", type=Path, help="default: <root>/logs/rank.<rank>.log")
    parser.add_argument("--port", type=int, default=None,
                        help="dsfront's port; without it the endpoint is not asked")
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--dump", action="store_true",
                        help="capture the wedged engine's stack, task states and last records")
    parser.add_argument("--container", default="",
                        help="container to dump (default: the newest aneda-labeled one)")
    parser.add_argument("--records", type=int, default=200)
    args = parser.parse_args(argv)
    if args.dump:
        dump(args.root, container=args.container, records=max(args.records, 1))
        return 0
    log = args.log or args.root / "logs" / f"rank.{args.rank}.log"
    before = _size(log)
    time.sleep(max(args.interval, 0.0))
    after = _size(log)
    line, state = report(
        args.rank, log, before, after, probe_port(args.port), oea_state()
    )
    print(line)
    return STALLED if state == "stalled" else 0


if __name__ == "__main__":
    sys.exit(main())
