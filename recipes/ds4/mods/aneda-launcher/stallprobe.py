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
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

#: The stall probe's own verdict is a failure signal, not a crash.
STALLED = 3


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
    args = parser.parse_args(argv)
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
