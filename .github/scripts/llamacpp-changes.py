#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Decide which llama.cpp image legs one pushed range must rebuild.

Why this exists.  The three arm64 legs cost 14-21 minutes each on a hosted runner,
so a PR whose diff only brushes a rebased tree must not buy them: the checks are
mandatory for the inputs they consume and skipped for everything else.  The filter
lives here rather than in three `if:` expressions because matching needs path
globs and the Dockerfiles' tag prefixes, which GitHub expressions cannot do.

Filters (set by `.github/workflows/llamacpp-engine.yml`):

  SHARED_PATHS   a hit rebuilds all three legs (the workflows and this script)
  <LEG>_PATHS    a Dockerfile or vendored source that one leg compiles
  <LEG>_TAG      the GHCR tag prefix that recipes consuming that leg pin; a
                 changed recipe whose text names the prefix is an input too

There are no vendored source trees in this repository: each Dockerfile clones
its fork at an ARG-pinned commit, so the Dockerfile and its consumers are the
whole in-tree input set.

Usage:
    git diff --name-only "$base" "$head" | python3 tools/llamacpp-changes.py

Writes one `<leg>=true|false` line per leg to stdout (the `$GITHUB_OUTPUT` shape).
An empty diff writes all false: nothing was touched, so nothing is built.
"""

from __future__ import annotations

import fnmatch
import os
import sys
from pathlib import Path

LEGS = ("upstream", "kolibri1", "decision2")
RECIPE_SUFFIXES = (".yaml", ".yml")


def patterns(name: str) -> list[str]:
    return [line.strip() for line in (os.environ.get(name) or "").splitlines() if line.strip()]


def matches(paths: list[str], globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, glob) for path in paths for glob in globs)


def recipe_names_tag(path: str, tag: str) -> bool:
    """A changed recipe is an input when its text pins the image for that leg."""
    if not tag:
        return False
    try:
        return tag in Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False        # deleted or unreadable: no current consumer to rebuild


def main() -> int:
    changed = [line.strip() for line in sys.stdin if line.strip()]
    shared = matches(changed, patterns("SHARED_PATHS"))
    recipes = [path for path in changed if path.endswith(RECIPE_SUFFIXES)]
    for leg in LEGS:
        hit = shared or matches(changed, patterns(f"{leg.upper()}_PATHS"))
        if not hit:
            tag = (os.environ.get(f"{leg.upper()}_TAG") or "").strip()
            hit = any(recipe_names_tag(path, tag) for path in recipes)
        print(f"{leg}={'true' if hit else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
