#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Publish the head's register commits to origin, from the workstation.

The head has no GitHub credential (owner decision: no broad token on the shared
machine, and the repo disables deploy keys). The campaign commits its register
writes locally and waits for origin to show the sha; this timer is what puts it
there: fetch the head's `main` into a scratch ref, fast-forward origin's `main`
to it when possible, and journal one line per push or no-op. It never touches
the head's worktree -- `git fetch` reads the remote's refs only.

Usage:  tools/register-publish.py            # one pass
Exit:   0 pushed or already current, 1 fetch/push refused (journaled).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: The head's SSH URL, untracked: a tracked file may not carry a cluster address (the hygiene
#: gate). `~/.config/sparkrun-publish.env` sets it; without it the publisher refuses.
HEAD = os.environ.get("SPARKRUN_HEAD", "")
SCRATCH = "refs/sparkrun-head/main"


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args],
                          capture_output=True, text=True)


def detail(proc: subprocess.CompletedProcess) -> str:
    return " ".join((proc.stderr or proc.stdout).strip().split())[:300]


def main() -> int:
    fetch = git("fetch", "--quiet", HEAD, f"+main:{SCRATCH}")
    if fetch.returncode != 0:
        print(f"publish: head fetch failed: {detail(fetch)}", file=sys.stderr)
        return 1
    sha = git("rev-parse", SCRATCH).stdout.strip()
    if not sha:
        print("publish: head fetch produced no ref", file=sys.stderr)
        return 1
    git("fetch", "--quiet", "origin", "main")
    origin = git("rev-parse", "origin/main").stdout.strip()
    if git("merge-base", "--is-ancestor", sha, "origin/main").returncode == 0:
        print(f"publish: no-op {sha[:8]} already on origin/main")
        return 0
    if git("merge-base", "--is-ancestor", "origin/main", sha).returncode != 0:
        print(f"publish: refused {sha[:8]}: not a fast-forward of origin/main "
              f"{origin[:8]}; the head must rebase", file=sys.stderr)
        return 1
    push = git("push", "--quiet", "origin", f"{SCRATCH}:main")
    if push.returncode != 0:
        git("fetch", "--quiet", "origin", "main")
        print(f"publish: push refused {sha[:8]}: {detail(push)}", file=sys.stderr)
        return 1
    print(f"publish: pushed {sha[:8]} to origin/main")
    return 0


if __name__ == "__main__":
    sys.exit(main())
