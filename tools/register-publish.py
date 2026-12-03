#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Publish the head's register commits to origin, from the workstation.

The head commits its campaign writes locally; this timer puts them on origin.
When origin has advanced (the authoring runner also commits), the head's branch
is diverged: the publisher replays the head's register transitions **through the
tool** onto origin's file in a throwaway worktree -- never a text merge -- and
pushes the result fast-forward. A row whose transition no longer applies is
journaled `publish-skip: <row>: <reason>`. It never touches the head's worktree.

Usage:  tools/register-publish.py
Exit:   0 pushed or already current, 1 fetch/push refused (journaled).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HEAD = os.environ.get("SPARKRUN_HEAD", "")
SCRATCH = "refs/sparkrun-head/main"
FIELDS = ("claimed_by", "job_id", "notes", "evidence", "artifact")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)


def detail(proc: subprocess.CompletedProcess) -> str:
    return " ".join((proc.stderr or proc.stdout).strip().split())[:300]


def apply_head_transitions(root: Path, origin_sha: str, head_sha: str) -> int:
    """Replay each head commit's register rows onto `root`'s file via the tool."""
    tool = root / "tools" / "task-queue.py"
    register = root / "mad-science" / "queue.json"
    commits = git("rev-list", "--reverse", f"{origin_sha}..{head_sha}").stdout.split()
    skipped = 0
    for sha in commits:
        before_raw = git("show", f"{sha}^:mad-science/queue.json").stdout
        after_raw = git("show", f"{sha}:mad-science/queue.json").stdout
        try:
            before = {t["id"]: t for t in json.loads(before_raw)["tasks"]}
            after = json.loads(after_raw)["tasks"]
        except (KeyError, ValueError):
            continue
        for row in after:
            old = before.get(row.get("id"))
            if old == row:
                continue
            argv = [sys.executable, "-B", str(tool), "--file", str(register),
                    "update", "--id", str(row.get("id")), "--state", str(row.get("state"))]
            for field in FIELDS:
                if row.get(field) and row.get(field) != (old or {}).get(field):
                    argv += [f"--{field.replace('_', '-')}", str(row[field])]
            proc = subprocess.run(argv, cwd=str(root), capture_output=True, text=True)
            if proc.returncode != 0:
                reason = (proc.stderr or proc.stdout).strip().splitlines()
                print(f"publish-skip: {row.get('id')}: {reason[-1] if reason else proc.returncode}",
                      file=sys.stderr)
                skipped += 1
    return skipped


def main() -> int:
    if not HEAD:
        print("publish: SPARKRUN_HEAD is not set", file=sys.stderr)
        return 1
    fetch = git("fetch", "--quiet", HEAD, f"+main:{SCRATCH}")
    if fetch.returncode != 0:
        print(f"publish: head fetch failed: {detail(fetch)}", file=sys.stderr)
        return 1
    sha = git("rev-parse", SCRATCH).stdout.strip()
    git("fetch", "--quiet", "origin", "main")
    origin = git("rev-parse", "origin/main").stdout.strip()
    if git("merge-base", "--is-ancestor", sha, "origin/main").returncode == 0:
        print(f"publish: no-op {sha[:8]} already on origin/main")
        return 0
    if git("merge-base", "--is-ancestor", "origin/main", sha).returncode == 0:
        push = git("push", "--quiet", "origin", f"{SCRATCH}:main")
        if push.returncode == 0:
            print(f"publish: pushed {sha[:8]} to origin/main")
            return 0
        print(f"publish: push refused {sha[:8]}: {detail(push)}", file=sys.stderr)
        return 1
    # Diverged: replay the head's transitions onto origin through the tool.
    tmp = Path(tempfile.mkdtemp(prefix="publish-"))
    worktree = git("worktree", "add", "--detach", "--quiet", str(tmp), "origin/main")
    if worktree.returncode != 0:
        print(f"publish: worktree failed: {detail(worktree)}", file=sys.stderr)
        return 1
    try:
        skipped = apply_head_transitions(tmp, origin, sha)
        changed = subprocess.run(["git", "-C", str(tmp), "diff", "--quiet", "HEAD",
                                  "--", "mad-science/queue.json"])
        if changed.returncode == 0:
            print(f"publish: no replayable transitions from {sha[:8]} ({skipped} skipped)")
            return 0
        add = subprocess.run(["git", "-C", str(tmp), "add", "--", "mad-science/queue.json"])
        commit = subprocess.run(
            ["git", "-C", str(tmp), "commit", "-m",
             f"Campaign: replay head transitions onto origin ({skipped} skipped)",
             "--", "mad-science/queue.json"], capture_output=True, text=True)
        if add.returncode != 0 or commit.returncode != 0:
            print(f"publish: replay commit failed: {detail(commit)}", file=sys.stderr)
            return 1
        push = subprocess.run(["git", "-C", str(tmp), "push", "--quiet", "origin", "HEAD:main"],
                              capture_output=True, text=True,
                              env={**os.environ, "HOME": str(Path.home())})
        if push.returncode != 0:
            print(f"publish: replay push refused: {detail(push)}", file=sys.stderr)
            return 1
        print(f"publish: replayed {sha[:8]} onto origin ({skipped} skipped)")
        return 0
    finally:
        git("worktree", "remove", "--force", str(tmp))


if __name__ == "__main__":
    sys.exit(main())
