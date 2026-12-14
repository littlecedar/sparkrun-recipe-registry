#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Record and compare one rank's staged artifact sizes.

A first boot killed mid-convert leaves a short weight file or a missing Engram
shard beside a marker; the next boot trusts the marker and serves the partial
artifact. ``write`` stores the sizes a completed stage left behind, ``check``
compares the next boot against them, prints the measured size and exits 3 when
an artifact is short, so the launcher drops the markers and re-stages loudly.

Sizes only: a truncation is what a killed convert leaves, and the marker text
keeps the identity (the resolved snapshot path) on its own.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import os
import sys

PARTIAL = 3


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _marker(path: Path) -> str:
    """The marker's text: the resolved snapshot path, so a re-pin is not a truncation."""
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def record_path(root: Path, rank: int) -> Path:
    return root / f"staging.rank{rank}.json"


def measure(root: Path, rank: int) -> dict[str, object]:
    """This rank's artifact sizes and marker mtimes, absent files as zero."""
    weights = root / "weights" / f"rank{rank}.dsw"
    engram = root / "engram"
    shards = sorted(engram.glob(f"engram-*-r{rank}of4.bin"))
    return {
        "rank": rank,
        "weights_bytes": _size(weights),
        "engram_bytes": sum(_size(shard) for shard in shards),
        "weights_marker": _marker(Path(f"{weights}.ok")),
        "engram_marker": _marker(engram / f"rank{rank}.ok"),
        "weights_marker_mtime": _mtime(Path(f"{weights}.ok")),
        "engram_marker_mtime": _mtime(engram / f"rank{rank}.ok"),
    }


def _load(path: Path) -> dict[str, object] | None:
    try:
        loaded = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def check(root: Path, rank: int) -> tuple[int, str]:
    """Compare against the last completed stage; ``(0, line)`` or ``(3, line)``."""
    current = measure(root, rank)
    recorded = _load(record_path(root, rank))
    measured = (
        f"weights={current['weights_bytes']} B engram={current['engram_bytes']} B"
    )
    if recorded is None:
        return 0, f"staging: rank {rank} no previous record; {measured}"
    repinned = any(
        recorded.get(field) != current[field]
        for field in ("weights_marker", "engram_marker")
    )
    if repinned:
        # A different snapshot re-stages on the marker's own say-so; its sizes are
        # not this record's, so a smaller artifact is not called a truncation.
        return 0, f"staging: rank {rank} markers name another artifact; {measured}"
    short: list[str] = []
    for field, name in (("weights_bytes", "weights"), ("engram_bytes", "engram")):
        was = int(recorded.get(field) or 0)
        now = int(current[field])  # type: ignore[arg-type]
        if was and now < was:
            short.append(f"{name} {now} B < recorded {was} B")
    if short:
        return PARTIAL, f"staging: rank {rank} PARTIAL artifact: " + "; ".join(short)
    restaged = any(
        recorded.get(field) is not None and recorded.get(field) != current[field]
        for field in ("weights_marker_mtime", "engram_marker_mtime")
    )
    return 0, (
        f"staging: rank {rank} sizes hold: {measured}"
        f" (recorded weights={recorded.get('weights_bytes')} B"
        f" engram={recorded.get('engram_bytes')} B"
        f"{'; markers rewritten since' if restaged else ''})"
    )


def write(root: Path, rank: int) -> str:
    """Record this boot's sizes atomically, so a killed write is never read."""
    current = measure(root, rank)
    target = record_path(root, rank)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(current, sort_keys=True) + "\n")
    os.replace(tmp, target)
    return (
        f"staging: rank {rank} recorded weights={current['weights_bytes']} B"
        f" engram={current['engram_bytes']} B"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("check", "write"))
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--rank", required=True, type=int)
    args = parser.parse_args(argv)
    if args.mode == "write":
        print(write(args.root, args.rank))
        return 0
    code, line = check(args.root, args.rank)
    print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
