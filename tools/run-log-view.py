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

An omp stage transcript (JSONL) is rendered event by event with its kind --
`assistant:`, `thinking:`, `tool:`, `result:`, `error:`, `stderr:`, `usage:`,
`runner:`, `event:<type>:` -- and filtered with `--kind`, `--no-thinking`,
`--results`. A plain `run.log` keeps its `stamp [src] text` view.

Exit: 0 ok, 2 bad arguments or no such run, 3 no TTY for the interactive view (use --dump).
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

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "autofactory"))
from autofactory.omp_runner import render_omp_event  # noqa: E402  (repo-local sibling project)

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
    """One log, read from a byte offset, keeping the last *limit* lines.

    An omp JSONL stream renders one line per event kind (see ``render_omp_event``);
    a plain ``run.log`` keeps each line as written. ``kinds`` whitelists kinds and
    ``skip`` always drops them; both apply to omp events only.
    """

    def __init__(
        self,
        path: Path,
        limit: int = 4000,
        kinds: set[str] | None = None,
        skip: set[str] | None = None,
    ) -> None:
        self.path = path
        self.limit = limit
        self.kinds = kinds
        self.skip = skip or set()
        self.lines: list[str] = []
        self.offset = 0
        self.scroll = 0
        self.follow = True
        self.omp: bool | None = None
        self.elided_bytes = 0
        self.dropped_lines = 0
        self._prime()

    def _convert(self, raw_lines: list[str]) -> list[str]:
        out: list[str] = []
        for raw in raw_lines:
            if self.omp is None:
                self.omp = raw.lstrip().startswith("{")
            if not self.omp:
                out.append(raw)
                continue
            rendered = render_omp_event(raw)
            if not rendered:
                continue
            out.extend(line for kind, line in rendered if self._wanted(kind))
        return out

    def _wanted(self, kind: str) -> bool:
        if kind in self.skip:
            return False
        if self.kinds is None:
            return True
        return any(kind == k or kind.startswith(k + ":") for k in self.kinds)

    def note(self) -> str:
        """What the view left out, in numbers, with the full artifact."""
        parts: list[str] = []
        if self.elided_bytes:
            parts.append(f"first {self.elided_bytes} bytes elided")
        if self.dropped_lines:
            parts.append(f"{self.dropped_lines} earlier lines elided")
        if not parts:
            return ""
        return f"[viewer] {', '.join(parts)}; full artifact: {self.path}"

    def _prime(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        start = 0
        if size > 4 * 1024 * 1024:
            start = size - 4 * 1024 * 1024
            self.elided_bytes = start
        with self.path.open("rb") as handle:
            handle.seek(start)
            blob = handle.read()
        if start:
            blob = blob.split(b"\n", 1)[-1]
        self.offset = size
        self.lines = self._convert(
            [line for line in blob.decode("utf-8", "replace").splitlines() if line]
        )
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
        new = self._convert(
            [line for line in blob.decode("utf-8", "replace").splitlines() if line]
        )
        if not new:
            return False
        self.lines.extend(new)
        self._trim()
        return True

    def _trim(self) -> None:
        if len(self.lines) > self.limit:
            self.dropped_lines += len(self.lines) - self.limit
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
    note = getattr(reader, "note", lambda: "")()
    if note:
        visible = [note] + visible
    if reader.follow:
        start = max(0, len(visible) - rows)
    else:
        start = max(0, min(reader.scroll, len(visible) - rows))
    body = visible[start : start + rows]
    out: list[str] = []
    verdict = state.get("verdict", "?")
    title = f" run-log  {state['receipt'].name}  verdict={verdict}  follow={'on' if reader.follow else 'off'} "
    out.append(f"\x1b[{BOLD};36m{title[:width]:<{width}}\x1b[0m")
    cap = (
        f" cap={reader.elided_bytes}B/dropped={reader.dropped_lines}L"
        if note
        else ""
    )
    meta = (
        f" tail={state.get('tail', '?')} node={state.get('node', '?')} "
        f"serve={state.get('serve', '?')} lines={len(visible)} off={reader.offset}{cap}"
    )
    out.append(f"\x1b[{DIM}m{meta[:width]:<{width}}\x1b[0m")
    for line in body:
        stamp, src, text = split_line(line)
        if getattr(reader, "omp", None) and not stamp:
            head, sep, rest = line.partition(": ")
            if sep:
                src, text = head, rest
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


def selection(
    kinds_arg: list[str], no_thinking: bool, results: bool
) -> tuple[set[str] | None, set[str]]:
    """(kind whitelist or None for every kind, kinds always skipped) from the flags."""
    wanted: set[str] | None = None
    if results:
        wanted = {"tool", "result", "error"}
    if kinds_arg:
        wanted = {k.strip() for part in kinds_arg for k in part.split(",") if k.strip()}
    return wanted, ({"thinking"} if no_thinking else set())


def _reader(
    receipt: Path,
    log_path: Path | None,
    kinds: set[str] | None,
    skip: set[str],
) -> Reader:
    return Reader(log_path or receipt / "run.log", kinds=kinds, skip=skip)


def _state(receipt: Path, reader: Reader, colours: dict[str, str]) -> dict:
    entry = index_entry(receipt)
    return {
        "receipt": receipt,
        "reader": reader,
        "colours": colours,
        "verdict": entry["verdict"],
        "tail": entry["tail"],
        "node": entry["node"],
        "serve": entry["serve"],
        "header_age": f"heartbeat {entry['heartbeat'] or 'none'}",
    }


def dump(
    receipt: Path,
    size: str,
    *,
    log_path: Path | None = None,
    kinds: set[str] | None = None,
    skip: set[str] | None = None,
) -> int:
    width, height = (int(part) for part in size.lower().split("x", 1))
    reader = _reader(receipt, log_path, kinds, skip or set())
    print("\n".join(render(_state(receipt, reader, {}), width, height)))
    return 0


def interactive(
    receipt: Path,
    *,
    log_path: Path | None = None,
    kinds: set[str] | None = None,
    skip: set[str] | None = None,
) -> int:
    if not sys.stdout.isatty():
        sys.stderr.write("no TTY: use --dump WxH for a headless frame\n")
        return 3
    reader = _reader(receipt, log_path, kinds, skip or set())
    colours: dict[str, str] = {}
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)
    sys.stdout.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            size = shutil.get_terminal_size((120, 30))
            frame = render(
                _state(receipt, reader, colours),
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
    parser.add_argument(
        "--log", type=Path, help="open this log or omp transcript instead of run.log"
    )
    parser.add_argument(
        "--kind",
        action="append",
        default=[],
        metavar="KINDS",
        help="show only these event kinds (comma separated, repeatable)",
    )
    parser.add_argument("--no-thinking", action="store_true", help="hide thinking events")
    parser.add_argument(
        "--results", action="store_true", help="show only tool calls, results and errors"
    )
    parser.add_argument("--dump", help="render one WxH frame and exit (headless)")
    args = parser.parse_args(argv)

    kinds, skip = selection(args.kind, args.no_thinking, args.results)
    log_path = args.log.expanduser().resolve() if args.log is not None else None
    if log_path is not None and not log_path.is_file():
        parser.error(f"{log_path} is not a file")

    def show(receipt: Path) -> int:
        if args.dump:
            return dump(receipt, args.dump, log_path=log_path, kinds=kinds, skip=skip)
        return interactive(receipt, log_path=log_path, kinds=kinds, skip=skip)

    if args.receipt is not None:
        receipt = args.receipt.expanduser().resolve()
        if not receipt.is_dir():
            parser.error(f"{receipt} is not a directory")
        return show(receipt)

    if log_path is not None:
        return show(log_path.parent)

    entries = build_index(roots(args.root) if args.root else roots([]))
    if args.list or not args.run:
        print_index(entries, as_json=args.json)
        return 0 if entries else 2
    entry = pick(entries, args.run)
    if entry is None:
        return 2
    return show(Path(entry["receipt"]))


if __name__ == "__main__":
    sys.exit(main())
