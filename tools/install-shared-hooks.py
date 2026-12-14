#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Install git hooks that refuse a commit or push in the operator's shared clone.

Why.  `tools/shared-clone-guard.py` reports an off-`main` or dirty clone, but only
when somebody runs it -- a `repo_sync` heals the branch later, after a worker's
switch has already published a commit or stranded peer edits, and nothing stops
the commit itself.  These hooks run the policy at the write.

What they refuse, in this clone's main worktree only:
  * off `main`/`master`: a commit or a push (`reason: off-branch:<name>`);
  * tracked edits left in the worktree: a push, and a commit that would leave
    them behind (`reason: dirty:<n> tracked paths`).  `pre-commit` counts edits
    outside the index -- the staged index is the commit being written -- while
    `pre-push` asks the guard, so it also refuses staged-but-uncommitted work.

A linked worktree (`tools/agent-worktree.py new <slug>`) is where branch work
belongs, so the hooks exit 0 there.  Install is opt-in per clone; nothing here
runs itself.

Usage:
    tools/install-shared-hooks.py [<repo>]            # install (default: this script's repo)
    tools/install-shared-hooks.py [<repo>] --check    # 0 both installed, 1 missing/foreign
    tools/install-shared-hooks.py [<repo>] --remove   # remove only installer-written hooks

A hook that exists without the installer's marker line is foreign: it is never
overwritten or removed, and installation refuses before writing either hook.
Writes are a temp file + rename, and an existing hook keeps its mode.  Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
from pathlib import Path

MARKER = "# install-shared-hooks: installed by tools/install-shared-hooks.py"
HOOKS = ("pre-commit", "pre-push")
DEFAULT_REPO = Path(__file__).resolve().parent.parent
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

TEMPLATE = """#!/bin/sh
{MARKER}
#
# Refuse a {action} in the operator's shared clone unless the clone is on
# main/master and free of tracked edits.  Installed per clone by
# tools/install-shared-hooks.py; rerun that instead of editing this file.
#
# A linked worktree (tools/agent-worktree.py new <slug>) is where branch work
# belongs, so this hook does nothing there.
set -u

root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
gitdir=$(git rev-parse --git-dir 2>/dev/null) || exit 0
commondir=$(git rev-parse --git-common-dir 2>/dev/null) || exit 0
here=$(cd "$gitdir" 2>/dev/null && pwd -P) || exit 0
shared=$(cd "$commondir" 2>/dev/null && pwd -P) || exit 0
[ "$here" = "$shared" ] || exit 0

refuse() {{
    printf 'shared-clone-hooks: refusing to {action} in %s\\n  branch: %s\\n  reason: %s\\n' \\
        "$root" "$branch" "$1" >&2
    printf '  remedy: git switch main, or move the work to tools/agent-worktree.py new <slug>\\n' >&2
    printf '  override: git {action} --no-verify\\n' >&2
    exit 1
}}

{decision}
"""

PRECOMMIT = """branch=$(git -C "$root" rev-parse --abbrev-ref HEAD 2>/dev/null) || branch=unknown
case $branch in
    main|master) ;;
    *) refuse "off-branch:$branch" ;;
esac
# The staged index is this commit, so only tracked edits outside it are counted.
dirty=$(git -C "$root" diff --name-only --ignore-submodules -- 2>/dev/null | wc -l | tr -d ' ')
[ "$dirty" = 0 ] || refuse "dirty:$dirty tracked paths"
exit 0
"""

# The guard is the policy for a push: same branch set, same tracked-dirt rule, one
# implementation.  pre-commit cannot use it because it counts the staged index.
PREPUSH = """guard="$root/tools/shared-clone-guard.py"
[ -f "$guard" ] || exit 0
python3 "$guard" "$root" >/dev/null 2>&1
[ "$?" = 0 ] && exit 0
branch=$(git -C "$root" rev-parse --abbrev-ref HEAD 2>/dev/null) || branch=unknown
case $branch in
    main|master) ;;
    *) refuse "off-branch:$branch" ;;
esac
dirty=$(git -C "$root" status --porcelain --untracked-files=no 2>/dev/null | wc -l | tr -d ' ')
[ "$dirty" = 0 ] || refuse "dirty:$dirty tracked paths"
refuse "unreadable"
"""

DECISIONS = {"pre-commit": PRECOMMIT, "pre-push": PREPUSH}
INDEFINITE = ("commit", "push")


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, env=ENV)


def hooks_dir(repo: Path) -> Path:
    out = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    if out.returncode == 0 and out.stdout.strip():
        return Path(out.stdout.strip())
    out = git(repo, "rev-parse", "--git-path", "hooks")
    if out.returncode == 0 and out.stdout.strip():
        path = Path(out.stdout.strip())
        return path if path.is_absolute() else repo / path
    raise RuntimeError(f"not a git repository: {repo}")


def hook_text(name: str) -> str:
    action = INDEFINITE[HOOKS.index(name)]
    return TEMPLATE.format(MARKER=MARKER, action=action, decision=DECISIONS[name])


def state(path: Path) -> str:
    """missing | installed | foreign -- a symlink is foreign, never followed."""
    if path.is_symlink():
        return "foreign"
    if not path.exists():
        return "missing"
    try:
        return "installed" if MARKER in path.read_text(encoding="utf-8", errors="replace") \
            else "foreign"
    except OSError:
        return "foreign"


def write_atomic(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def install(hooks: Path) -> int:
    foreign = [hooks / name for name in HOOKS if state(hooks / name) == "foreign"]
    if foreign:
        for path in foreign:
            print(f"refusing: {path} exists and was not written by this installer",
                  file=sys.stderr)
        print("move or delete it yourself; nothing was installed", file=sys.stderr)
        return 1
    for name in HOOKS:
        path = hooks / name
        previous = path.read_text(encoding="utf-8") if state(path) == "installed" else None
        mode = stat.S_IMODE(path.stat().st_mode) if previous is not None else 0o755
        text = hook_text(name)
        if previous == text:
            print(f"unchanged {path}")
            continue
        write_atomic(path, text, mode)
        print(f"{'updated' if previous is not None else 'installed'} {path}")
    return 0


def check(hooks: Path) -> int:
    states = {name: state(hooks / name) for name in HOOKS}
    for name, found in states.items():
        print(f"{name}: {found} {hooks / name}")
    return 0 if all(found == "installed" for found in states.values()) else 1


def remove(hooks: Path) -> int:
    for name in HOOKS:
        path = hooks / name
        found = state(path)
        if found == "installed":
            path.unlink()
            print(f"removed {path}")
        elif found == "foreign":
            print(f"left foreign hook in place: {path}", file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo", nargs="?", default=None,
                        help="clone to install into (default: the repo holding this script)")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="report state; exit 1 unless both hooks are installed")
    group.add_argument("--remove", action="store_true", help="remove installer-written hooks only")
    args = parser.parse_args(argv[1:])

    repo = Path(args.repo).expanduser() if args.repo else DEFAULT_REPO
    try:
        hooks = hooks_dir(repo)
    except (RuntimeError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.check:
        return check(hooks)
    if args.remove:
        return remove(hooks)
    return install(hooks)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
