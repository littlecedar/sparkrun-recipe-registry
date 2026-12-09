#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One verdict for a run's receipt: `quiet | dead | node_down | unresolvable`.

Why this exists. A serve that prints nothing is healthy; a serve whose process died is
not; a node the fleet lost is neither. Only the receipt's own evidence can tell them
apart, and that evidence is `run.heartbeat.jsonl` (written by the factory's log channel
or by `tools/run-log-tail.py`) plus the artifacts beside it. This reads the frames and
prints exactly one word, so a watch or a receipt field cannot silently pick a different
meaning.

Rules, in this order:

    node_down      the fleet's own probe reports the node unreachable
                   (`node == "down"`; never inferred from our stream erroring)
    dead           the serve child was observed gone in two consecutive frames, or the
                   container is absent with an exit code / die-capture recorded, or the
                   log carries a fatal line after the last heartbeat
    unresolvable   the instrument failed: no heartbeat at all, a heartbeat gap over
                   three intervals, a `refused`/`killed` terminal frame, or a tailer
                   that cannot attach while the fleet says the node is up
    quiet          none of the above: silence with a live serve, not a dead one

Terminal `ended` frames are the run finishing, not a death: the evidence frame is the
last frame before the instrument ended, so a teardown cannot manufacture `dead`.

Usage:
    tools/run-log-state.py RECEIPT [--json] [--out PATH]

Exit: 0 quiet, 1 dead, 2 node_down, 3 unresolvable. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

EXIT = {"quiet": 0, "dead": 1, "node_down": 2, "unresolvable": 3}
# A traceback or an engine-fatal line, not a warning: the same shapes the watchdog trusts.
FATAL_RE = re.compile(
    r"Traceback \(most recent call last\)|CUDA error|out of memory|"
    r"RuntimeError:|FATAL|Segmentation fault|core dumped"
)


def read_frames(path: Path) -> list[dict]:
    frames: list[dict] = []
    try:
        for line in path.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            if isinstance(frame, dict) and frame.get("v") == 1:
                frames.append(frame)
    except OSError:
        return []
    return frames


def frame_age(frame: dict) -> float | None:
    """Seconds between the frame's wall clock and now, from `t` (never from `mono`)."""
    raw = str(frame.get("t") or "")
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def fatal_line(receipt: Path, since: str) -> str:
    """A fatal line the tailer wrote at or after *since* (the evidence frame's clock)."""
    try:
        text = (receipt / "run.log").read_text(errors="replace")
    except OSError:
        return ""
    for line in reversed(text.splitlines()[-400:]):
        if since and line[: len(since)] < since:
            continue
        if FATAL_RE.search(line):
            return line[:300]
    return ""


def die_capture_exit(receipt: Path) -> int | None:
    for path in sorted(receipt.glob("docker-*.log")) + sorted(receipt.glob("cap-*.log")):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        for match in re.finditer(r"# capture: die exit=(\d+)", text):
            return int(match.group(1))
    return None


def verdict(receipt: Path) -> dict:
    receipt = receipt.resolve()
    frames = read_frames(receipt / "run.heartbeat.jsonl")
    if not frames:
        return {
            "verdict": "unresolvable",
            "reason": "no heartbeat frames: the tailer never ran or never wrote",
            "evidence": {"heartbeat": str(receipt / "run.heartbeat.jsonl")},
        }
    # Interval: the median gap between frames; the plan's three-interval silence rule.
    gaps = sorted(
        b["mono"] - a["mono"]
        for a, b in zip(frames, frames[1:])
        if isinstance(a.get("mono"), (int, float)) and isinstance(b.get("mono"), (int, float))
    )
    interval = gaps[len(gaps) // 2] if gaps else 0.0
    last = frames[-1]
    terminal = str(last.get("tail") or "") in {"ended", "killed", "refused"}
    alive_frames = [f for f in frames if str(f.get("tail")) not in {"ended", "killed", "refused"}]
    evidence = alive_frames[-1] if alive_frames else last

    if str(evidence.get("node")) == "down":
        return {
            "verdict": "node_down",
            "reason": "the fleet's own probe reports the node unreachable",
            "evidence": {
                "node_ev": evidence.get("node_ev"),
                "frame_t": evidence.get("t"),
                "frames": len(frames),
            },
        }

    gone_run = 0
    for frame in reversed(frames):
        if str(frame.get("tail")) in {"ended", "refused"}:
            continue
        if str(frame.get("serve")) == "gone":
            gone_run += 1
        else:
            break
    reasons: list[str] = []
    if gone_run >= 2:
        reasons.append(f"serve child gone in {gone_run} consecutive frames")
    captured = die_capture_exit(receipt)
    exit_code = evidence.get("exit")
    if str(evidence.get("ctr")) == "absent" and (captured is not None or exit_code is not None):
        reasons.append(f"container absent with exit evidence (capture={captured}, launch_rc={exit_code})")
    fatal = fatal_line(receipt, str(evidence.get("t") or ""))
    if fatal:
        reasons.append(f"fatal line: {fatal}")
    if reasons:
        return {
            "verdict": "dead",
            "reason": "; ".join(reasons),
            "evidence": {"frame_t": evidence.get("t"), "serve": evidence.get("serve"), "ctr": evidence.get("ctr")},
        }

    if str(last.get("tail")) in {"killed", "refused"}:
        return {
            "verdict": "unresolvable",
            "reason": f"the tailer ended as {last.get('tail')} while the run was still open",
            "evidence": {"reason": last.get("reason"), "frame_t": last.get("t")},
        }
    if interval and not terminal:
        gap = frame_age(last)
        if gap is not None and gap > 3 * interval:
            return {
                "verdict": "unresolvable",
                "reason": f"heartbeat gap {gap:.0f}s is over three intervals ({interval:.0f}s)",
                "evidence": {"gap_s": round(gap, 1), "interval_s": round(interval, 1)},
            }
    # The serve is the thing whose silence is being judged: without a byte from a serve
    # source and without a single frame observing it alive, nothing here speaks for it.
    serve_bytes = any(
        str(source.get("src", "")).startswith("serve:") and int(source.get("bytes") or 0) > 0
        for frame in frames
        for source in frame.get("sources") or []
    )
    serve_seen_alive = any(str(frame.get("serve")) == "alive" for frame in alive_frames or frames)
    if not serve_bytes and not serve_seen_alive:
        return {
            "verdict": "unresolvable",
            "reason": "no serve source was ever read and no frame observed the serve alive",
            "evidence": {"tail": evidence.get("tail"), "node": evidence.get("node"),
                         "ctr": evidence.get("ctr"), "serve": evidence.get("serve")},
        }

    return {
        "verdict": "quiet",
        "reason": "no death evidence; silence is the serve's, not the instrument's",
        "evidence": {
            "frames": len(frames),
            "tail": evidence.get("tail"),
            "node": evidence.get("node"),
            "ctr": evidence.get("ctr"),
            "serve": evidence.get("serve"),
            "age_s": max(
                (source.get("age_s") or 0) for frame in frames for source in frame.get("sources") or []
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--json", action="store_true", help="print the verdict with its evidence")
    parser.add_argument("--out", type=Path, help="also write the JSON verdict here")
    args = parser.parse_args(argv)
    if not args.receipt.is_dir():
        parser.error(f"{args.receipt} is not a receipt directory")
    result = verdict(args.receipt)
    if args.out is not None:
        args.out.write_text(json.dumps(result, sort_keys=True) + "\n")
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(result["verdict"])
    return EXIT[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
