#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Watch a run's persisted log in the terminal: live, with no live session required.

Why this exists. sparkrun's monitor TUI renders a `LogPane` fed by its own log reader
(`cli/_monitor_tui.py`, `api/_logs.py`), and it has no arbitrary-file option: the pane is
mounted from a `(host, container)` pair resolved out of sparkrun's job cache, so a run's
`run.log` -- written after the fact by `tools/run-log-tail.py` or the factory's log
channel -- cannot be opened in it without patching the installed package. This is the
repo-side equivalent: the same view (one scrolling pane, coloured per source, live
follow) over a file, plus an index of runs so the operator picks a run by name instead
of by path.

Usage:
    tools/run-log-view.py --list                  # index of runs under the default roots
    tools/run-log-view.py --run kai-0.6b          # open the one matching run, following
    tools/run-log-view.py --receipt DIR           # open one receipt directly
    tools/run-log-view.py --run kai --dump 120x30 # render one frame and exit (headless)

Keys: q quit · f follow on/off · g top · G bottom · space page down · b page up · r reload index.

Exit: 0 ok, 2 bad arguments or no such run, 3 no TTY for the interactive view (use --dump).
Stdlib only; sparkrun is not imported.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import select
import shutil
import sys
import termios
import time
import tty
from pathlib import Path

DEFAULT_ROOTS = ("~/.local/share/autofactory/receipts", "~/benchmarks")
PALETTE = ("36", "33", "32", "35", "34", "96", "93", "92", "95", "94")
DIM = "2"
BOLD = "1"


def state_module():
    """Load `tools/run-log-state.py` as a module (a sibling file, not an installed one)."""
    path = Path(__file__).resolve().parent / "run-log-state.py"
    spec = importlib.util.spec_from_file_location("run_log_state", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


STATE = state_module()


def roots(extra: list[str]) -> list[Path]:
    """`--root` replaces the defaults; with none, both default roots are searched."""
    seen: list[Path] = []
    for raw in extra or DEFAULT_ROOTS:
        path = Path(raw).expanduser()
        if path.is_dir() and path not in seen:
            seen.append(path)
    return seen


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
        if "run.heartbeat.jsonl" in files or "run.log" in files:
            found.append(here)
    return found


def last_frame(receipt: Path) -> dict:
    frames = STATE.read_frames(receipt / "run.heartbeat.jsonl")
    return frames[-1] if frames else {}


def index_entry(receipt: Path) -> dict:
    frame = last_frame(receipt)
    log = receipt / "run.log"
    try:
        size = log.stat().st_size
        mtime = log.stat().st_mtime
    except OSError:
        size, mtime = 0, 0.0
    return {
        "receipt": str(receipt),
        "run": receipt.name,
        "task": frame.get("task") or "",
        "tail": frame.get("tail") or "",
        "node": frame.get("node") or "",
        "ctr": frame.get("ctr") or "",
        "serve": frame.get("serve") or "",
        "heartbeat": frame.get("t") or "",
        "verdict": STATE.verdict(receipt)["verdict"],
        "bytes": size,
        "age_s": round(time.time() - mtime, 1) if mtime else None,
    }


def build_index(search_roots: list[Path]) -> list[dict]:
    entries = [index_entry(path) for root in search_roots for path in find_receipts(root)]
    entries.sort(key=lambda e: e["heartbeat"] or "", reverse=True)
    return entries


def print_index(entries: list[dict], as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(entries, indent=2))
        return
    if not entries:
        print("no run.log or run.heartbeat.jsonl found under the default roots")
        return
    print(f"{'run':<24} {'task':<16} {'verdict':<13} {'tail':<10} {'serve':<6} {'age_s':>7}  receipt")
    for entry in entries:
        age = "-" if entry["age_s"] is None else f"{entry['age_s']:.0f}"
        print(
            f"{entry['run'][:24]:<24} {entry['task'][:16]:<16} {entry['verdict']:<13} "
            f"{entry['tail'][:10]:<10} {entry['serve'][:6]:<6} {age:>7}  {entry['receipt']}"
        )


def pick(entries: list[dict], needle: str) -> dict | None:
    hits = [
        entry
        for entry in entries
        if needle in entry["receipt"] or needle == entry["run"] or needle == entry["task"]
    ]
    if len(hits) == 1:
        return hits[0]
    if hits:
        print_index(hits)
        sys.stderr.write(f"{len(hits)} runs match {needle!r}; name one exactly (`--receipt PATH`)\n")
        return None
    sys.stderr.write(f"no run matches {needle!r}\n")
    print_index(entries)
    return None


class Reader:
    """One `run.log`, read from a byte offset, keeping the last *limit* lines."""

    def __init__(self, path: Path, limit: int = 4000) -> None:
        self.path = path
        self.limit = limit
        self.lines: list[str] = []
        self.offset = 0
        self.scroll = 0
        self.follow = True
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

    def poll(self) -> bool:
        """Read appended bytes; returns True when the view changed."""
        try:
            size = self.path.stat().st_size
        except OSError:
            return False
        if size < self.offset:  # rotated by rename: the new file starts at 0
            self.offset = 0
        if size == self.offset:
            return False
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            blob = handle.read()
        self.offset += len(blob)
        new = [line for line in blob.decode("utf-8", "replace").splitlines() if line]
        if not new:
            return False
        self.lines.extend(new)
        self._trim()
        return True

    def _trim(self) -> None:
        if len(self.lines) > self.limit:
            self.lines = self.lines[-self.limit :]

    # -- navigation --------------------------------------------------------
    def page(self, rows: int, delta: int) -> None:
        self.follow = False
        self.scroll = max(0, min(self.scroll + delta, max(0, len(self.lines) - 1)))

    def top(self, rows: int) -> None:
        self.follow = False
        self.scroll = 0

    def bottom(self, rows: int) -> None:
        self.follow = True
        self.scroll = max(0, len(self.lines) - 1)


def split_line(line: str) -> tuple[str, str, str]:
    """`2026-…Z [src] text` → (stamp, src, text); anything else is kept whole."""
    if line.startswith("2") and "] " in line and " [" in line:
        stamp, rest = line.split(" [", 1)
        if "]" in rest:
            src, text = rest.split("]", 1)
            return stamp, src, text.lstrip()
    return "", "", line


def render(state: dict, width: int, height: int) -> list[str]:
    """One frame: a header block, the pane, a footer. Pure enough to test headless."""
    reader: Reader = state["reader"]
    header_age = state.get("header_age") or ""
    colour: dict[str, str] = state["colours"]
    width = max(20, width)
    rows = max(3, height - 4)
    visible = reader.lines
    if reader.follow:
        start = max(0, len(visible) - rows)
    else:
        start = max(0, min(reader.scroll, len(visible) - rows))
    body = visible[start : start + rows]
    out: list[str] = []
    verdict = state.get("verdict", "?")
    title = f" run-log  {state['receipt'].name}  verdict={verdict}  follow={'on' if reader.follow else 'off'} "
    out.append(f"\x1b[{BOLD};36m{title[:width]:<{width}}\x1b[0m")
    meta = (
        f" tail={state.get('tail', '?')} node={state.get('node', '?')} "
        f"serve={state.get('serve', '?')} lines={len(visible)} off={reader.offset}"
    )
    out.append(f"\x1b[{DIM}m{meta[:width]:<{width}}\x1b[0m")
    for line in body:
        stamp, src, text = split_line(line)
        code = colour.setdefault(src or "-", PALETTE[len(colour) % len(PALETTE)])
        shown = f"\x1b[{DIM}m{stamp} \x1b[0m\x1b[{code}m[{src or '-'}]\x1b[0m {text}"
        out.append(_clip(shown, width))
    for _ in range(rows - len(body)):
        out.append("")
    out.append("─" * width)
    out.append(
        _clip(
            f"\x1b[{DIM}m q quit · f follow · g/G top/bottom · space/b page · r reload · {header_age}\x1b[0m",
            width,
        )
    )
    return out


def _strip_ansi(text: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(text):
        if text[index] == "\x1b":
            end = text.find("m", index)
            index = end + 1 if end >= 0 else len(text)
            continue
        out.append(text[index])
        index += 1
    return "".join(out)


def _clip(shown: str, width: int) -> str:
    """Clip a styled line to *width* visible cells, closing any open SGR."""
    visible = 0
    index = 0
    while index < len(shown) and visible < width:
        char = shown[index]
        if char == "\x1b":
            end = shown.find("m", index)
            if end < 0:
                break
            index = end + 1
            continue
        visible += 1
        index += 1
    return shown[:index] + ("\x1b[0m" if "\x1b[" in shown else "")


def dump(receipt: Path, size: str) -> int:
    width, height = (int(part) for part in size.lower().split("x", 1))
    reader = Reader(receipt / "run.log")
    entry = index_entry(receipt)
    lines = render(
        {
            "receipt": receipt,
            "reader": reader,
            "colours": {},
            "verdict": entry["verdict"],
            "tail": entry["tail"],
            "node": entry["node"],
            "serve": entry["serve"],
            "header_age": f"heartbeat {entry['heartbeat'] or 'none'}",
        },
        width,
        height,
    )
    print("\n".join(lines))
    return 0


def interactive(receipt: Path) -> int:
    if not sys.stdout.isatty():
        sys.stderr.write("no TTY: use --dump WxH for a headless frame\n")
        return 3
    reader = Reader(receipt / "run.log")
    colours: dict[str, str] = {}
    entry = index_entry(receipt)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            size = shutil.get_terminal_size((120, 30))
            entry = index_entry(receipt)
            frame = render(
                {
                    "receipt": receipt,
                    "reader": reader,
                    "colours": colours,
                    "verdict": entry["verdict"],
                    "tail": entry["tail"],
                    "node": entry["node"],
                    "serve": entry["serve"],
                    "header_age": f"heartbeat {entry['heartbeat'] or 'none'}",
                },
                size.columns,
                size.lines,
            )
            sys.stdout.write("\x1b[H" + "\n".join(frame))
            sys.stdout.flush()
            ready, _, _ = select.select([fd], [], [], 1.0)
            if not ready:
                if reader.follow and reader.poll():
                    continue
                continue
            key = os.read(fd, 32).decode("utf-8", "replace")
            if key.startswith("\x03") or (key and key[0] in "qQ"):
                return 0
            if key.startswith("\x1b[B") or key[:1] == " ":
                reader.page(size.lines, size.lines - 4)
            elif key.startswith("\x1b[A") or key[:1] in {"b", "B"}:
                reader.page(size.lines, -(size.lines - 4))
            elif key[:1] in {"f", "F"}:
                reader.follow = not reader.follow
                if reader.follow:
                    reader.bottom(size.lines)
            elif key[:1] == "g":
                reader.top(size.lines)
            elif key[:1] == "G":
                reader.bottom(size.lines)
            elif key[:1] in {"r", "R"}:
                reader.poll()
            if reader.follow:
                reader.poll()
    finally:
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", action="append", default=[], help="extra receipts root")
    parser.add_argument("--list", action="store_true", help="print the run index")
    parser.add_argument("--json", action="store_true", help="index as JSON")
    parser.add_argument("--run", help="open the one run matching this substring")
    parser.add_argument("--receipt", type=Path, help="open this receipt directory")
    parser.add_argument("--dump", help="render one WxH frame and exit (headless)")
    args = parser.parse_args(argv)

    if args.receipt is not None:
        receipt = args.receipt.expanduser().resolve()
        if not receipt.is_dir():
            parser.error(f"{receipt} is not a directory")
        return dump(receipt, args.dump) if args.dump else interactive(receipt)

    entries = build_index(roots(args.root) if args.root else roots([]))
    if args.list or not args.run:
        print_index(entries, as_json=args.json)
        return 0 if entries else 2
    entry = pick(entries, args.run)
    if entry is None:
        return 2
    receipt = Path(entry["receipt"])
    return dump(receipt, args.dump) if args.dump else interactive(receipt)


if __name__ == "__main__":
    sys.exit(main())
