#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Refuse a registry change that adds a recipe without a ranked retirement.

Why.  The registry has a size budget: a new arm lands only when an arm leaves,
and an arm may leave only when the ranked list proposed it.  The one-PR delivery
(plan §4) moves an arm with `git mv recipes/<lane>/<arm>.yaml attic/<lane>/`, so
the rule is a fact about the diff: every added recipe needs a retired arm, every
retired arm must be on the ranked list at the base, and a recipe deleted without
an `attic/` copy is a loss, not a retirement.

Diff-based on purpose: a stored count drifts.  The ranked list is the frozen
`.scratch/storage/retire-<base>.json` when present (untracked, so CI never has
it), otherwise `tools/retire-select.py --json` re-runs at the base's commit time,
so CI needs no untracked file.  Both carry one contract: `arms[].path` is the
only arm identity, and a document without `arms` is a refusal to run.

`--base` is resolved to the merge base with HEAD: a stale upstream must not turn
the upstream's own additions into deletions here.

Usage:
    tools/recipe-conservation.py --base <sha|ref> [--list <frozen.json>]

Exit: 0 green, 1 the change violates conservation, 2 the gate could not run.

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# A caller's GIT_DIR/GIT_INDEX_FILE would answer for another repository.
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
RECIPE_SUFFIX = (".yaml", ".yml")
SHA = re.compile(r"^[0-9a-f]{7,40}$")


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True,
                          text=True, env=ENV)


def cannot(message: str) -> None:
    print(f"recipe-conservation: CANNOT RUN -- {message}", file=sys.stderr)
    sys.exit(2)


def red(message: str) -> None:
    print(f"recipe-conservation: FAILED -- {message}", file=sys.stderr)
    sys.exit(1)


def is_recipe(path: str) -> bool:
    """An arm is a recipe YAML; a mod's deploy payload (`.../mods/...`) is not one."""
    parts = path.split("/")
    return (path.endswith(RECIPE_SUFFIX) and len(parts) >= 3 and parts[0] == "recipes"
            and "mods" not in parts[1:-1])


def in_attic(path: str) -> bool:
    return path.startswith("attic/") and path.endswith(RECIPE_SUFFIX)


def resolve_base(ref: str) -> str:
    out = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if out.returncode != 0:
        cannot(f"base {ref!r} is not a commit in this repository")
    sha = out.stdout.strip()
    merged = git("merge-base", sha, "HEAD")
    if merged.returncode != 0:
        # CI checks out the pull request's merge commit depth=1 and fetches the base
        # depth=1: the two roots have no recorded ancestry, so the given base is the
        # only usable one.  A full clone with no merge base still cannot run.
        shallow = git("rev-parse", "--is-shallow-repository")
        if shallow.returncode == 0 and shallow.stdout.strip() == "true":
            print(f"recipe-conservation: no merge base in a shallow clone; "
                  f"using base {sha[:12]} as the diff base", flush=True)
            return sha
        cannot(f"no merge base between {ref} and HEAD")
    base = merged.stdout.strip()
    if base != sha:
        print(f"recipe-conservation: {ref} is not an ancestor of HEAD; "
              f"using merge base {base[:12]}", flush=True)
    return base


def diff_records(base: str) -> list[tuple[str, list[str]]]:
    """`git diff --name-status -M -z` over the two trees that hold arms."""
    out = git("diff", "--name-status", "-M", "-z", base, "HEAD", "--", "recipes", "attic")
    if out.returncode != 0:
        cannot(f"git diff {base[:12]}..HEAD failed: {out.stderr.strip()}")
    tokens = out.stdout.split("\0")
    records: list[tuple[str, list[str]]] = []
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if not status:
            continue
        count = 2 if status[0] in "RC" else 1
        paths = tokens[i:i + count]
        if len(paths) != count:
            cannot("could not parse `git diff --name-status -z` output")
        records.append((status, paths))
        i += count
    return records


def classify(records: list[tuple[str, list[str]]]) -> tuple[list[str], list[tuple[str, str]], list[str]]:
    """(added recipes, (source, attic copy) retirements, lost recipes)."""
    added: list[str] = []
    retired: list[tuple[str, str]] = []
    lost: list[str] = []
    deleted: list[str] = []
    attic_added: list[str] = []
    for status, paths in records:
        kind = status[0]
        if kind in "RC":
            src, dst = paths
            if is_recipe(src) and in_attic(dst):
                retired.append((src, dst))
            elif is_recipe(src) and not is_recipe(dst):
                lost.append(src)
            elif is_recipe(dst) and not is_recipe(src):
                added.append(dst)  # resurrected from attic/ or elsewhere
            # both under recipes/: a lane move, neither an addition nor a loss
        elif kind == "A":
            path = paths[0]
            if is_recipe(path):
                added.append(path)
            elif in_attic(path):
                attic_added.append(path)
        elif kind == "D" and is_recipe(paths[0]):
            deleted.append(paths[0])
    # A move git could not see as a rename (the file changed too much): pair by arm name.
    for src in deleted:
        copy = next((dst for dst in attic_added if Path(dst).name == Path(src).name), None)
        if copy is None:
            lost.append(src)
        else:
            retired.append((src, copy))
            attic_added.remove(copy)
    return added, retired, lost


def ranked_keys(doc: object, source: str) -> set[str]:
    """The pinned list contract: `arms[].path` is the sole arm identity.

    A document without `arms` is a refusal to run, not an empty list: an empty
    list would pass a retirement the ranking never proposed.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get("arms"), list):
        cannot(f"{source} has no `arms` array: it is not the ranked list")
    keys: set[str] = set()
    for arm in doc["arms"]:
        path = arm.get("path") if isinstance(arm, dict) else None
        if not isinstance(path, str) or not path:
            cannot(f"{source} has an arm without a `path`")
        keys.add(path.removeprefix("./"))
    return keys


def load_list(path: Path, source: str) -> set[str]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        cannot(f"{source} is not readable JSON: {error}")
    return ranked_keys(doc, source)


def ranked_list(base: str, explicit: str | None) -> tuple[set[str], str]:
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            cannot(f"--list {explicit} is not a file")
        return load_list(path, explicit), explicit
    candidates = {base, git("rev-parse", "--short=12", base).stdout.strip()}
    for name in sorted(candidates):
        path = REPO / ".scratch" / "storage" / f"retire-{name}.json"
        if path.is_file():
            return load_list(path, str(path.relative_to(REPO))), str(path.relative_to(REPO))
    tool = REPO / "tools" / "retire-select.py"
    if not tool.is_file():
        cannot("tools/retire-select.py is missing and no .scratch/storage/retire-<base>.json "
               "is frozen: the ranked list at the base is required")
    now = git("show", "-s", "--format=%cI", base).stdout.strip()
    if not now:
        cannot(f"cannot read the commit time of {base[:12]}")
    out = subprocess.run([sys.executable, "-B", str(tool), "--json", "--now", now,
                          "--base", base], cwd=str(REPO), capture_output=True,
                         text=True, env=ENV)
    source = f"retire-select --json at {base[:12]}"
    if out.returncode != 0:
        cannot(f"{source} failed ({out.returncode}): {(out.stderr or out.stdout).strip()}")
    if not out.stdout.strip():
        cannot(f"{source} printed nothing")
    try:
        doc = json.loads(out.stdout)
    except json.JSONDecodeError as error:
        cannot(f"{source} did not print JSON: {error}: {out.stdout.strip()[:200]}")
    return ranked_keys(doc, source), source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="new recipes need a ranked retirement")
    parser.add_argument("--base", required=True, help="the commit the push/PR forks from")
    parser.add_argument("--list", help="frozen ranked list (default: .scratch/storage/retire-<base>.json)")
    args = parser.parse_args(argv)

    base = resolve_base(args.base)
    added, retired, lost = classify(diff_records(base))

    if lost:
        red("recipe(s) deleted from recipes/ with no attic/ copy -- that is a loss, "
            "not a retirement: " + ", ".join(sorted(lost)))
    if len(added) > len(retired):
        red(f"added {len(added)} recipe(s) but retired {len(retired)}: "
            + ", ".join(sorted(added))
            + " -- move an arm to attic/ for each new one")
    if not added and not retired:
        print(f"recipe-conservation: ok -- no recipe added or retired since {base[:12]}")
        return 0

    keys, source = ranked_list(base, args.list)
    unranked = [src for src, _ in retired if src not in keys]
    if unranked:
        red("retired arm(s) not on the ranked list at " + base[:12] + ": "
            + ", ".join(sorted(unranked)) + f" (list: {source})")

    print(f"recipe-conservation: ok -- added {len(added)}, retired {len(retired)} "
          f"({source})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
