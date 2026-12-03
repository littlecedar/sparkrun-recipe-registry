#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pull origin/main into the head's checkout: ff-only, never checkout/reset.

The publisher pushes the head's commits to origin, and the workstation advances
origin too; without a head-side fetch the head's worktree drifts and its recipes
read untracked. The merge is ff-only and refuses loudly on local changes; the
fix is the publisher catching up, never a checkout or a reset (2026-12-03).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)


def main() -> int:
    fetch = git("fetch", "origin", "main")
    if fetch.returncode != 0:
        print(f"pull: fetch failed: {fetch.stderr.strip()[:300]}", file=sys.stderr)
        return 1
    before = git("rev-parse", "HEAD").stdout.strip()
    merge = git("merge", "--ff-only", "FETCH_HEAD")
    if merge.returncode != 0:
        print(f"pull: refused; HEAD stays {before[:8]}: "
              f"{(merge.stderr or merge.stdout).strip()[:300]}", file=sys.stderr)
        return 1
    after = git("rev-parse", "HEAD").stdout.strip()
    print(f"pull: {'updated ' + before[:8] + '..' + after[:8] if before != after else 'current ' + after[:8]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
