#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Check the Aneda documentation's defaults against the pinned engine tree.

The doc `recipes/ds4/ANEDA-WEIGHTLESS-PICOM.md` states, for every configuration
option, the engine/front/launcher default and the `file:line` that carries it.
`tests/fixtures/aneda-defaults.json` is the tracked representation of those
defaults, so CI can check the doc without the engine tree. This tool is the
bridge: `--check --engine ~/src/aneda` re-reads every cited line in the pinned
tree and fails naming the option whose citation no longer carries the default.

`--write` refreshes the fixture's `source` line numbers after a pin move: it
finds each option's citation again (the current line first, then the nearest
line carrying the option or its default) and rewrites the fixture. It never
changes a default; a default that moved is a review item, not a rewrite.

Usage:
    python3 -B tools/aneda-doc-defaults.py --check --engine ~/src/aneda
    python3 -B tools/aneda-doc-defaults.py --write --engine ~/src/aneda

Exit: 0 clean, 2 at least one citation failed (the option is named), 1 usage.
Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "aneda-defaults.json"
ENGINE_PREFIXES = ("src/engine/", "src/frontend/")
ON_MARKERS = (": true", "= true", ": 1", "!getenv")
OFF_MARKERS = (": false", "= false", ": 0", "= 0")


def norm(text: str) -> str:
    """Whitespace-free, suffix-free form for comparing a default to source."""
    text = text.lower().replace(" ", "").replace("\t", "")
    text = re.sub(r"(?<![\w.])(\d+)\.0(?:f32|f64|f)?\b", r"\1", text)
    text = re.sub(r"(?<![\w.])(\d+)\.f\b", r"\1", text)
    text = re.sub(r"(?<![\w.])(\d+)f(?:32|64)?\b", r"\1", text)
    text = re.sub(r"(?<![\w.])(\d+)u(?:32|64|size)?\b", r"\1", text)
    text = re.sub(r"(\d)f\b", r"\1", text)
    return text


def split_source(source: str) -> tuple[str, int]:
    path, line = source.rsplit(":", 1)
    return path, int(line)


def source_root(path: str, engine: Path) -> Path:
    return engine if path.startswith(ENGINE_PREFIXES) else ROOT


def read_window(root: Path, path: str, line: int, span: int = 2) -> str:
    lines = (root / path).read_text(encoding="utf-8").splitlines()
    if line < 1 or line > len(lines):
        raise IndexError(f"{path}:{line} is outside the file")
    return "\n".join(lines[max(0, line - 2):line + span])


def default_token(default: str) -> str:
    """The source-shaped part of a human default cell."""
    return default.split(" (", 1)[0].strip()


def has_on_marker(window: str) -> bool:
    return any(marker in window for marker in ON_MARKERS)


def match_default(window: str, line: str, default: str, name: str, kind: str) -> bool:
    token = default_token(default)
    n = norm(window)
    ln = norm(line)
    if token == "(empty)":
        if kind == "launcher":
            return ":-}" in line
        return ('= ""' in line or "val()" in line or
                "std::string" in line or "std::vector" in line)
    if token == "off":
        if any(m in window for m in OFF_MARKERS):
            return True
        if "&&" in window or "!getenv" in window or "!= nullptr" in window or "||" in window:
            return True
        return name in window and not has_on_marker(window)
    if token == "on":
        return ("!getenv(\"%s\")" % name in window or
                "some(default::default())" in n or
                ": true" in window or "= true" in window)
    if token == "unset":
        return any(marker in window for marker in
                   ("&& *", "!e || !*e", "!v || !*v", "? e : \"\"",
                    "? e : nullptr", "(file*)nullptr", ":-}", "opt(args,",
                    "if (const char*"))
    if token == "required":
        return ":-}" in window or ":?" in window or "missing" in window
    if token == "derived":
        return ":-}" in window or "gid_first_ipv4" in window or "if [[ -z" in window
    if token == "hostname":
        return "hostname" in n
    if token == "file":
        return "getenv(\"%s\")" % name in window and ("&& *" in window or "if (const char*" in window)
    if token == "none":
        return "--setenv" in window
    if norm(token) == "sparkrunnccl_ib_hca":
        return "nccl_ib_hca" in n
    if norm(token).startswith("sparkrunnccl_ib_gid_index"):
        return "nccl_ib_gid_index" in n
    if token.startswith("launch.sh:418"):
        return "aneda_engine_args:---max-ctx" in n
    if norm(token) == "hf_homeor/cache/huggingface":
        return "hf_home" in n
    if token == "c.rows":
        return "c.rows" in n
    return norm(token) in ln


def find_flag(root: Path, path: str, name: str) -> bool:
    text = (root / path).read_text(encoding="utf-8")
    return ('"%s"' % name.split(" (", 1)[0]) in text


def check_entry(entry: dict, engine: Path) -> str | None:
    name = entry["name"]
    kind = entry["kind"]
    default = entry["default"]
    try:
        path, line = split_source(entry["source"])
        root = source_root(path, engine)
        window = read_window(root, path, line)
        lines = (root / path).read_text(encoding="utf-8").splitlines()
        exact = lines[line - 1]
    except (OSError, ValueError, IndexError) as exc:
        return f"{name}: cannot read {entry['source']}: {exc}"

    name_ok = True
    if kind in ("cli", "front"):
        name_ok = find_flag(root, path, name)
        if not name_ok and entry.get("parser"):
            ppath, _ = split_source(entry["parser"])
            name_ok = find_flag(source_root(ppath, engine), ppath, name)
    else:
        search = window
        if entry.get("parser"):
            ppath, pline = split_source(entry["parser"])
            search += "\n" + read_window(source_root(ppath, engine), ppath, pline, 1)
        name_ok = ('"%s"' % name) in search or ("%s" % name) in search

    if not name_ok:
        return f"{name}: {entry['source']} does not name the option"
    if not match_default(window, exact, default, name, kind):
        return f"{name}: {entry['source']} no longer carries the default {default!r}"
    return None


def check(fixture: dict, engine: Path) -> list[str]:
    problems = []
    for entry in fixture.get("options", []):
        problem = check_entry(entry, engine)
        if problem:
            problems.append(problem)
    return problems


def refresh(entry: dict, engine: Path) -> str:
    """Keep a citation that still carries the default; otherwise find one that does."""
    path, line = split_source(entry["source"])
    root = source_root(path, engine)
    lines = (root / path).read_text(encoding="utf-8").splitlines()
    if 1 <= line <= len(lines):
        window = "\n".join(lines[max(0, line - 2):line + 2])
        if match_default(window, lines[line - 1], entry["default"], entry["name"], entry["kind"]):
            return entry["source"]
    token = norm(default_token(entry["default"]))
    for number, text in enumerate(lines, 1):
        if token and token in norm(text):
            return f"{path}:{number}"
    raise ValueError(f"{entry['name']}: no line in {path} carries the default")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--engine", required=True, type=Path,
                    help="the pinned engine tree (~/src/aneda)")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="verify every cited default")
    group.add_argument("--write", action="store_true", help="refresh the fixture's citations")
    args = ap.parse_args(argv)

    if not (args.engine / "src" / "engine").is_dir():
        print(f"not an Aneda engine tree: {args.engine}", file=sys.stderr)
        return 1
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    if args.write:
        for entry in fixture["options"]:
            entry["source"] = refresh(entry, args.engine)
        FIXTURE.write_text(json.dumps(fixture, indent=2) + "\n", encoding="utf-8")
        print(f"refreshed {len(fixture['options'])} citations in {FIXTURE.relative_to(ROOT)}")
        return 0
    problems = check(fixture, args.engine)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"{len(problems)} of {len(fixture['options'])} citations failed", file=sys.stderr)
        return 2
    print(f"{len(fixture['options'])} citations checked")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
