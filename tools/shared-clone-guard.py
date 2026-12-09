#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Exit non-zero when the operator's shared clone has been hijacked or dirtied.

Why.  This clone is shared by concurrent sessions.  A worker once switched it to a
feature branch and left 42 other sessions' uncommitted paths sitting on it for a
day.  Prompts did not prevent it, so the session-start check is a command: this
exits 1 with one line when the clone is off `main`/`master` or its worktree is
dirty, and 0 when it is safe to work in.  `tools/agent-worktree.py new <slug>` is
where a session that needs a branch works instead.

Usage:
    tools/shared-clone-guard.py [<repo>]
    exit 0 clean, 1 dirty/off-branch, 2 unreadable

`git status` runs with `GIT_OPTIONAL_LOCKS=0` so a read-only check never rewrites
the shared index.  Stdlib only.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

DEFAULT = Path.home() / "src" / "sparkrun-recipe-registry"
ALLOWED = ("main", "master")
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
       "GIT_OPTIONAL_LOCKS": "0"}


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=ENV)


def main(argv: list[str]) -> int:
    repo = Path(argv[1]).expanduser() if len(argv) > 1 else DEFAULT
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if branch.returncode:
        print(f"shared clone unreadable at {repo}", file=sys.stderr)
        return 2
    name = branch.stdout.strip()
    if name not in ALLOWED:
        print(f"shared clone is on {name!r}, not main/master", file=sys.stderr)
        return 1
    status = git(repo, "status", "--porcelain")
    if status.returncode:
        print(f"shared clone status failed at {repo}", file=sys.stderr)
        return 2
    dirty = len(status.stdout.splitlines())
    if dirty:
        print(f"shared clone is dirty: {dirty} uncommitted path(s); "
              f"use tools/agent-worktree.py new <slug>", file=sys.stderr)
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
