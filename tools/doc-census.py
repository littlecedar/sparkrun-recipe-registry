#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Count the documentation corpus, and keep the entry points free of stated counts.

Why this exists.  A global count restated in prose is a claim that rots the
moment the tree changes, and two such statements in the same file turn every PR
that adds a test or a recipe into a conflict on the same literal.  The registry
tried checking the statements against a derivation; the durable fix is not to
state them at all.  This tool derives the counts from the tracked tree and the
suite from discovery, and `tests/test_doc_hygiene.py` fails when a literal count
reappears next to those nouns.

Usage:
    python3 tools/doc-census.py            # corpus census + derived facts
    python3 tools/doc-census.py --check    # exit 1 if a roster doc states a count
    python3 tools/doc-census.py --fix      # normalise legacy numeric wording to a pointer
    python3 tools/doc-census.py --json     # machine-readable

Scope.  The roster (`ROSTER`) is the entry points.  Lane docs state lane-scoped
counts ("15/15 pass"), and archive docs state frozen archive counts ("5 retired
EXL3 vLLM recipes"); both are a different claim and are left alone.  One thing a
check cannot derive is the strict-validate roster, so it stays a *dated snapshot*
paragraph in `AGENTS.md`, and the scan skips exactly that paragraph (only while
it still carries its marker sentence).

`--fix` never inserts a number: it rewrites a legacy numeric phrase to the
pointer form and leaves the current census in the tool's facts output.

Stdlib only, no network, no git requirement (falls back to a filesystem walk,
which can see untracked drafts -- so the counts are only authoritative inside a
git checkout).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROSTER = ("AGENTS.md", "README.md")

# fact key -> (glob, exclude-substring, human phrase).  `count` is the number of
# tracked paths matching `glob` that do not contain `exclude`.
FACTS = {
    "recipes": ("recipes/*/*.yaml", None, "tracked recipe files"),
    "test_modules": ("tests/test_*.py", "sync-conflict", "test modules"),
    "profiles": ("benchmarking/*.yaml", None, "benchmark profiles"),
}

ZONES = (
    ("live", ("recipes/", "mods/", "tools/", "benchmarking/", "tuning/", "plugins/")),
    ("frozen", ("attic/",)),
    ("ledger", ("mad-science/",)),
)

#: The dated strict-validate snapshot is the one paragraph allowed to carry counts;
#: the marker sentence is what makes it a snapshot instead of a claim.
SNAPSHOT_MARKER = "The snapshot is one run over the tracked tree"

#: (label, regex) for a stated count whose subject is a set this tool derives.
#: A scoped archive count ("5 retired EXL3 vLLM recipes") keeps an adjective
#: between the digit and the noun, so it does not match.
STATED = (
    ("suite total", re.compile(r"(?:(?<=suite )|(?<=\*\*))\d+(?= tests)")),
    ("recipe count", re.compile(r"(?<![\w.-])\d+(?=\s+tracked\s+recipe)")),
    ("recipe count", re.compile(r"(?<![\w.-])\d+(?=\s+recipes?\b(?!\s+files?))")),
    ("strict fraction", re.compile(r"\b\d+/\d+\s+(?:fail\s+strict|strict\b)")),
    ("test-module count", re.compile(r"(?<![\w.-])\d+(?=\s+test\s+modules?\b)")),
    ("profile count", re.compile(r"(?<![\w.-])\d+(?=\s+profiles?\b)")),
)

POINTER_COUNT = "the count is derived by `tools/doc-census.py`"
POINTER_SUITE = ("the suite total is derived by discovery "
                 "(`uv run python -B -m unittest discover -s tests -v`)")

#: Legacy numeric wording -> pointer wording.  The replacements carry no digits,
#: so `--fix` can never re-state a count, and a second run is a no-op.
REWRITES = (
    (re.compile(r"(?<![\w.-])\d+\s+tracked\s+recipes?\b(?:\s+files?\b)?"),
     f"tracked recipes ({POINTER_COUNT})"),
    (re.compile(r"(?<![\w.-])\d+\s+recipes?\b"), f"recipes ({POINTER_COUNT})"),
    (re.compile(r"(?<![\w.-])\d+\s+test\s+modules?\b"), f"test modules ({POINTER_COUNT})"),
    (re.compile(r"(?<![\w.-])\d+\s+profiles?\b"), f"profiles ({POINTER_COUNT})"),
    (re.compile(r"(?<=suite )\d+(?= tests)"), POINTER_SUITE),
    (re.compile(r"(?<=\*\*)\d+(?= tests)"), POINTER_SUITE),
    (re.compile(r"\b\d+/\d+\s+(?:fail\s+strict|strict\b)"),
     "the strict roster (a dated snapshot)"),
)


def tracked(root: Path, glob: str, glob_magic: bool = False) -> list[str]:
    """Tracked paths matching `glob`, or a filesystem walk where git is absent.

    `glob_magic` passes the pattern as `:(glob)`, so `*` does not cross `/` — the
    same semantics as `Path.glob`. Without it git's own pathspec makes
    `recipes/*/*.yaml` match `recipes/explore/mods/<mod>/deploy/*.yaml` too, and
    a git checkout counts one recipe more than `git archive` (which has no
    `.git`, so it walks). Facts use the magic; the all-file listing does not.
    """
    if (root / ".git").exists():
        spec = f":(glob){glob}" if glob_magic else glob
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", spec],
            capture_output=True, text=True, check=False,
        )
        if out.returncode == 0:
            return [p for p in out.stdout.splitlines() if p]
    return [str(p.relative_to(root)) for p in root.glob(glob)]


def derive(root: Path) -> dict[str, int]:
    facts = {}
    for key, (glob, exclude, _) in FACTS.items():
        paths = tracked(root, glob, glob_magic=True)
        if exclude:
            paths = [p for p in paths if exclude not in p]
        facts[key] = len(paths)
    return facts


def zone_of(path: str) -> str:
    for name, prefixes in ZONES:
        if path.startswith(prefixes):
            return name
    return "live"  # root files, and anything a future zone has not claimed yet


def census(root: Path) -> dict:
    # A path the index still lists but the worktree already deleted (a pending deletion in the
    # shared clone) has no content to count, and is not this tool's business to judge.
    files = sorted(f for f in tracked(root, "*") if f.endswith(".md") and (root / f).is_file())
    by_zone: dict[str, dict[str, int]] = {}
    for f in files:
        z = by_zone.setdefault(zone_of(f), {"files": 0, "lines": 0})
        z["files"] += 1
        z["lines"] += len((root / f).read_text(errors="replace").splitlines())
    largest = sorted(files, key=lambda f: -(root / f).stat().st_size)[:8]
    return {
        "zones": by_zone,
        "largest": [[f, len((root / f).read_text(errors="replace").splitlines())] for f in largest],
        "facts": derive(root),
    }


def paragraphs(lines: list[str]) -> list[tuple[int, int]]:
    """Half-open line ranges, one per blank-line-separated paragraph."""
    blocks, start = [], None
    for i, line in enumerate(lines):
        if line.strip():
            start = i if start is None else start
        elif start is not None:
            blocks.append((start, i))
            start = None
    if start is not None:
        blocks.append((start, len(lines)))
    return blocks


def snapshot_lines(lines: list[str]) -> set[int]:
    """Line indexes of the sanctioned dated-snapshot paragraph, if present."""
    marker = re.sub(r"\s+", " ", SNAPSHOT_MARKER)
    return {i for a, b in paragraphs(lines)
            if marker in re.sub(r"\s+", " ", "\n".join(lines[a:b])) for i in range(a, b)}


def violations(root: Path) -> list[tuple[str, int, str, str]]:
    """(file, lineno, label, line) for every stated count outside the snapshot.

    Paragraphs are scanned with runs of whitespace collapsed, so a count wrapped
    across two lines ("... 148" / "tracked recipes") is caught too; the reported
    line is the one the match starts on.
    """
    found = []
    for name in ROSTER:
        path = root / name
        if not path.exists():
            continue
        lines = path.read_text(errors="replace").splitlines()
        exempt = snapshot_lines(lines)
        for a, b in paragraphs(lines):
            if a in exempt:
                continue
            spans, parts, pos = [], [], 0
            for i in range(a, b):
                piece = re.sub(r"\s+", " ", lines[i].strip())
                if not piece:
                    continue
                if parts:
                    pos += 1
                spans.append((pos, pos + len(piece), i + 1))
                parts.append(piece)
                pos += len(piece)
            text = " ".join(parts)
            for label, pattern in STATED:
                for match in pattern.finditer(text):
                    lineno = next((ln for s, e, ln in spans if s <= match.start() < e),
                                   spans[0][2])
                    found.append((name, lineno, label, lines[lineno - 1].strip()))
    return found


def normalise(root: Path) -> list[str]:
    """Rewrite legacy numeric phrases to pointers; returns one evidence line per change."""
    rewritten = []
    for name in ROSTER:
        path = root / name
        if not path.exists():
            continue
        lines = path.read_text().splitlines(keepends=True)
        exempt = snapshot_lines(lines)
        changed = False
        for i, line in enumerate(lines):
            if i in exempt:
                continue
            new = line
            for pattern, replacement in REWRITES:
                new = pattern.sub(replacement, new)
            if new != line:
                lines[i] = new
                changed = True
                rewritten.append(f"{name}:{i + 1}: {line.strip()[:110]}"
                                 f"\n  -> {new.strip()[:110]}")
        if changed:
            path.write_text("".join(lines))
    return rewritten


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--check", action="store_true",
                    help="exit 1 if a roster doc states a count")
    ap.add_argument("--fix", action="store_true",
                    help="rewrite legacy numeric wording to a pointer (never inserts a number)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not args.root.is_dir():
        print(f"doc-census: no such directory: {args.root}", file=sys.stderr)
        return 2
    report = census(args.root)
    report["facts"] = derive(args.root)

    if args.fix:
        print(f"doc-census: root {args.root.resolve()}")   # an archive, or the worktree: say which
        for evidence in normalise(args.root):
            print(f"doc-census: rewrote {evidence}")
        stated = violations(args.root)
        if stated:
            for name, lineno, label, line in stated:
                print(f"doc-census: still stated ({label}) at {name}:{lineno}: {line}"
                      " — point at `tools/doc-census.py` (suite: discovery)", file=sys.stderr)
            return 1
        print("doc-census: no stated counts in the entry points")

    stated = violations(args.root)
    report["stated"] = [{"file": f, "line": n, "label": label, "text": line}
                        for f, n, label, line in stated]

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        zones = report["zones"]
        total = sum(z["files"] for z in zones.values())
        line_total = sum(z["lines"] for z in zones.values())
        print(f"{'zone':9} {'files':>6} {'lines':>8}")
        for name in ("live", "frozen", "ledger"):
            z = zones.get(name, {"files": 0, "lines": 0})
            print(f"{name:9} {z['files']:6d} {z['lines']:8d}")
        print(f"{'total':9} {total:6d} {line_total:8d}")
        print("\nfacts (derived, not remembered):")
        for key, value in report["facts"].items():
            print(f"  {value:5d}  {FACTS[key][2]}")
        for name, lineno, label, line in stated:
            print(f"{name}:{lineno}: stated {label}: {line}"
                  " — point at `tools/doc-census.py` (suite: discovery)", file=sys.stderr)

    if stated and not args.fix:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
