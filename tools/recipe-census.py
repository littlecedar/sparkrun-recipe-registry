#!/usr/bin/env python3
"""Generate or verify ``tools/recipe-census.json``.

The census is the checked-in snapshot Discovery reads instead of a hand-kept
inventory. ``--write`` regenerates it; ``--check`` fails when the tracked file
no longer matches the tree's recipes (``source_commit`` is informational and
does not drift the check). Stdlib only, no network.

Usage:
    python3 tools/recipe-census.py --write
    python3 tools/recipe-census.py --check
    python3 tools/recipe-census.py --json | jq .counts
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "autofactory"))
from autofactory.recipe_census import (  # noqa: E402  (repo-local sibling project)
    CENSUS_PATH,
    build_census,
    census_text,
)


def repo_head(repo: Path) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--json", action="store_true", help="Print the census to stdout")
    parser.add_argument("--write", action="store_true", help="Rewrite the tracked snapshot")
    parser.add_argument("--check", action="store_true", help="Fail unless the snapshot matches")
    args = parser.parse_args(argv)
    repo = Path(args.repo).expanduser().resolve()
    path = repo / CENSUS_PATH
    document = build_census(repo, source_commit=repo_head(repo))

    if args.json:
        sys.stdout.write(census_text(document))
    if args.write:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(census_text(document), encoding="utf-8")
        print(f"wrote {path} ({document['counts']['recipes']} recipe(s))")
    if args.check:
        try:
            tracked = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"recipe census: {path} is missing or unreadable ({exc})", file=sys.stderr)
            return 1
        expected = dict(document)
        expected["source_commit"] = str(tracked.get("source_commit") or "")
        if tracked != expected:
            print(
                f"recipe census: {path} is stale; run python3 tools/recipe-census.py --write",
                file=sys.stderr,
            )
            return 1
        print(f"recipe census: {path} matches the tree")
    if not (args.json or args.write or args.check):
        counts = document["counts"]
        print(f"{counts['recipes']} recipe(s), {counts['families']} family row(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
