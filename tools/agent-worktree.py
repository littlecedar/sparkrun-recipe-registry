#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Give every session its own checkout, so no worker branches this shared clone.

Why.  Prompt text telling workers to clone did not stop one from switching the
operator's shared clone to a feature branch, where 42 uncommitted paths from other
sessions then sat for a day.  `git worktree add` from that clone is forbidden -- it
writes `core.worktree` into the shared `.git/config` and every session's git dies
-- so a session's scratch checkout has to be cut from a repository of its own.
This script keeps one bare mirror under the cache dir, refreshes the base refs from
the shared clone's own origin (falling back to the shared path when the network
fetch fails) and creates `agent/<slug>` worktrees from it.  It only ever *reads*
the shared clone: its `.git/config` and index are never opened for write.

Usage:
    tools/agent-worktree.py new <slug> [--from <ref>] [--shared <path>]
    tools/agent-worktree.py list
    tools/agent-worktree.py path <slug>
    tools/agent-worktree.py rm <slug> [--force]

Slugs match `[a-z0-9][a-z0-9-]{1,39}`.  Worktrees live under
`${XDG_CACHE_HOME:-~/.cache}/omp/worktrees/<slug>`; the mirror is
`.../omp/worktrees/sparkrun-recipe-registry.git`.  A worker lands work by pushing
`agent/<slug>` from its own worktree, never by committing in the shared clone.

Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

DEFAULT_SHARED = Path.home() / "src" / "sparkrun-recipe-registry"
CACHE = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
ROOT = CACHE / "omp" / "worktrees"
MIRROR = ROOT / "sparkrun-recipe-registry.git"
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")

# A caller's GIT_DIR/GIT_INDEX_FILE would answer for another repository.
GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
# `--prune` must not delete an `agent/*` branch a live worktree has checked out.
REFSPECS = ["+refs/heads/*:refs/heads/*", "^refs/heads/agent/*"]


def die(message: str) -> None:
    print(message, file=sys.stderr)
    sys.exit(1)


def git(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, env=GIT_ENV)


def check_slug(slug: str) -> None:
    if not SLUG.match(slug):
        die(f"invalid slug {slug!r}: want [a-z0-9][a-z0-9-]{{1,39}}")


def upstream_url(shared: Path) -> str | None:
    """The URL this reused-clone world fetches from, or None when it has no origin."""
    r = git(["-C", str(shared), "config", "--get", "remote.origin.url"])
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def ensure_mirror(shared: Path) -> None:
    if MIRROR.exists():
        return
    ROOT.mkdir(parents=True, exist_ok=True)
    r = git(["clone", "--bare", "--no-hardlinks", str(shared), str(MIRROR)])
    if r.returncode:
        die(f"cannot clone {shared} -> {MIRROR}: {r.stderr.strip()}")


def refresh(shared: Path) -> None:
    """Bring the mirror's base refs up to date, preferring the shared clone's origin."""
    ensure_mirror(shared)
    upstream = upstream_url(shared)
    sources = ([upstream] if upstream else []) + [str(shared)]
    errors = []
    for source in sources:
        r = git(["--git-dir", str(MIRROR), "fetch", "--prune", source, *REFSPECS])
        if r.returncode == 0:
            if upstream and source == upstream:
                git(["--git-dir", str(MIRROR), "remote", "set-url", "origin", upstream])
            return
        errors.append(f"{source}: {r.stderr.strip() or r.returncode}")
    die("cannot refresh mirror: " + "; ".join(errors))


def resolve_base(base: str | None) -> str:
    if base:
        return base
    for candidate in ("main", "master"):
        if git(["--git-dir", str(MIRROR), "rev-parse", "--verify", "--quiet",
                f"refs/heads/{candidate}"]).returncode == 0:
            return candidate
    die("mirror has no main/master branch to base the worktree on")


def branch_exists(slug: str) -> bool:
    return git(["--git-dir", str(MIRROR), "rev-parse", "--verify", "--quiet",
                f"refs/heads/agent/{slug}"]).returncode == 0


def registered_paths() -> dict[str, str]:
    """slug -> path for the worktrees this script owns (under ROOT)."""
    r = git(["--git-dir", str(MIRROR), "worktree", "list", "--porcelain"])
    found: dict[str, str] = {}
    for block in filter(None, r.stdout.split("\n\n")):
        path = branch = None
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = line[len("worktree "):]
            elif line.startswith("branch "):
                branch = line[len("branch "):]
        if path and branch and Path(path).parent == ROOT:
            found[Path(path).name] = branch
    return found


def cmd_new(shared: Path, slug: str, base: str | None) -> None:
    check_slug(slug)
    path = ROOT / slug
    if path.exists():
        die(f"worktree {path} already exists")
    refresh(shared)
    resume = branch_exists(slug)
    wanted = f"agent/{slug}" if resume else resolve_base(base)
    ROOT.mkdir(parents=True, exist_ok=True)
    args = ["--git-dir", str(MIRROR), "worktree", "add"]
    if not resume:
        args += ["-b", f"agent/{slug}"]
    args += [str(path), wanted]
    r = git(args)
    if r.returncode:
        die(f"cannot create worktree {path}: {r.stderr.strip()}")
    print(path)
    print(f"cd {shlex.quote(str(path))}")


def cmd_list() -> None:
    worktrees = registered_paths() if MIRROR.exists() else {}
    if not worktrees:
        print("no worktrees")
        return
    for slug in sorted(worktrees):
        print(f"{slug}\t{worktrees[slug]}\t{ROOT / slug}")


def cmd_path(slug: str) -> None:
    check_slug(slug)
    path = ROOT / slug
    if not path.exists():
        die(f"no such worktree: {path}")
    print(path)


def cmd_rm(slug: str, force: bool) -> None:
    check_slug(slug)
    path = ROOT / slug
    if not path.exists():
        die(f"no such worktree: {path}")
    status = git(["-C", str(path), "status", "--porcelain"])
    if status.returncode:
        die(f"cannot read {path}: {status.stderr.strip()}")
    if status.stdout.strip() and not force:
        die(f"worktree {path} has uncommitted changes; commit or stash, or pass --force")
    git(["--git-dir", str(MIRROR), "worktree", "remove", "--force", str(path)])
    git(["--git-dir", str(MIRROR), "worktree", "prune"])
    if path.exists():  # a stale directory with no registration left behind
        import shutil
        shutil.rmtree(path)
    print(path)


def main(argv: list[str]) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--shared", default=argparse.SUPPRESS,
                        help="the operator's shared clone (default: ~/src/sparkrun-recipe-registry)")
    parser = argparse.ArgumentParser(parents=[common], description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new", parents=[common], help="create agent/<slug> in a fresh worktree")
    new.add_argument("slug")
    new.add_argument("--from", dest="base", default=None, help="base ref (default: main)")
    sub.add_parser("list", parents=[common], help="show this script's worktrees")
    path = sub.add_parser("path", parents=[common], help="print a worktree path")
    path.add_argument("slug")
    rm = sub.add_parser("rm", parents=[common], help="remove a worktree")
    rm.add_argument("slug")
    rm.add_argument("--force", action="store_true", help="discard uncommitted changes")
    args = parser.parse_args(argv)

    shared = Path(getattr(args, "shared", None) or os.environ.get("AGENT_WORKTREE_SHARED")
                  or DEFAULT_SHARED).expanduser()
    if args.command == "new":
        cmd_new(shared, args.slug, args.base)
    elif args.command == "list":
        cmd_list()
    elif args.command == "path":
        cmd_path(args.slug)
    elif args.command == "rm":
        cmd_rm(args.slug, args.force)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
