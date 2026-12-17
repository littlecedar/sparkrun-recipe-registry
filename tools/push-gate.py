#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pre-push gate: the checks that made six pushes land on an already-red gate.

Why this exists.  On 2026-11-08 `gate` runs #1205-#1210 were six consecutive red
pushes to `main`: five carried a stale stated suite total, one an RFC1918 literal
in tracked prose.  Every one of them had already been rejected by `gate.yml`, and
each red run is an email to the owner.  The two checks that catch them cost about
three seconds and need no network, so they run here before the push instead.

A third check is here because it cannot depend on a local install: the subject and
body rule in `.githooks/commit-msg`.  Parallel sessions do not install hooks, so the
commits being pushed are run through that same script -- one implementation shared
with a human's clone and with autofactory's `commit_and_push`.

A fourth owns the registry's size budget: a new recipe needs a ranked retirement
(`tools/recipe-conservation.py`).  It needs the repository's history, so it runs
against the checkout rather than the extracted tree.

It reads the **committed** tree (`git archive HEAD`), not the worktree: that is
what CI checks out, and on this shared clone the worktree `AGENTS.md`
also carries a peer's uncommitted count edit (`test_doc_hygiene` reads it).

Usage:
    uv run python -B tools/push-gate.py    # non-zero = do not push

Interpreter.  A bare `python3` discovers 1368 tests where the repo venv discovers
1411 (the missing modules import `jinja2`), which is exactly how a false red gets
filed against a correct number.  So when `REPO/.venv/bin/python` exists this
script re-executes itself under it rather than trusting how it was invoked.

Exit: 0 clean, 1 the committed tree is red, 2 the gate could not run.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def clean_env() -> dict[str, str]:
    """The environment for git and for the suite.

    A `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` in the caller's shell answers for
    somebody else's repository: the extracted tree has no `.git` of its own, so a
    leak there makes the suite's git calls read the wrong tree (measured: discovery
    then counts 1343 instead of 1411).  `PYTHONPATH` would likewise import this
    clone's modules instead of the archive's.
    """
    return {k: v for k, v in os.environ.items()
            if not k.startswith("GIT_") and k != "PYTHONPATH"}


ENV = clean_env()


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, env=ENV)


def git_dir() -> str:
    out = git("rev-parse", "--absolute-git-dir")
    if out.returncode != 0:
        sys.exit(f"push-gate: not a git checkout: {out.stderr.decode().strip()}")
    return out.stdout.decode().strip()


def extract_head(tree: Path) -> str:
    """The tree CI will check out, extracted from the commit, not the worktree."""
    sha = git("rev-parse", "HEAD").stdout.decode().strip()
    archive = git("archive", "HEAD")
    if archive.returncode != 0:
        sys.exit(f"push-gate: git archive HEAD failed: {archive.stderr.decode().strip()}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        # `filter=` is 3.12+; older interpreters keep the pre-3.12 default.
        tar.extractall(tree, **({"filter": "data"} if sys.version_info >= (3, 12) else {}))
    return sha


def changed(base: str | None, *paths: str) -> list[str]:
    """Paths changed between the upstream and HEAD; empty when there is no upstream."""
    if not base:
        return []
    out = git("diff", "--name-only", f"{base}...HEAD", "--", *paths)
    return out.stdout.decode().split() if out.returncode == 0 else []


def upstream() -> str | None:
    for ref in ("origin/main", "@{u}"):
        out = git("rev-parse", "--verify", "--quiet", ref)
        if out.returncode == 0:
            return out.stdout.decode().strip()
    return None


def run(name: str, argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    print(f"push-gate: {name}", flush=True)
    out = subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True)
    if out.returncode != 0:
        sys.stderr.write(f"\npush-gate: FAILED -- {name}\n{out.stdout}{out.stderr}")
    return out



def commit_subjects(tree: Path, base: str | None) -> bool:
    """Run the repo's own `.githooks/commit-msg` over every commit being pushed.

    The hook is the single implementation of the subject rule (a human's clone, this
    gate, and autofactory all call it), so this cannot drift from what a committer was
    told.  `base` is the upstream; a checkout with none checks its whole history.
    """
    hook = tree / ".githooks" / "commit-msg"
    if not hook.is_file():
        sys.stderr.write("push-gate: SKIPPED commit subjects -- "
                         ".githooks/commit-msg not in HEAD\n")
        return True
    rng = f"{base}..HEAD" if base else "HEAD"
    listed = git("rev-list", "--reverse", rng)
    if listed.returncode != 0:
        sys.stderr.write(f"push-gate: cannot list commits in {rng}: "
                         f"{listed.stderr.decode().strip()}\n")
        return False
    shas = listed.stdout.decode().split()
    print(f"push-gate: commit subjects ({len(shas)} in {rng})", flush=True)
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        for sha in shas:
            message = git("show", "-s", "--format=%B", sha).stdout.decode()
            subject = message.splitlines()[0] if message.splitlines() else sha
            path = Path(tmp) / f"{sha}.msg"
            path.write_text(message, encoding="utf-8")
            out = subprocess.run(["sh", str(hook), str(path)], cwd=str(tree),
                                 capture_output=True, text=True, env=ENV)
            if out.returncode != 0:
                ok = False
                sys.stderr.write(f"\npush-gate: FAILED -- commit {sha[:12]} ({subject})\n"
                                 f"{out.stderr or out.stdout}")
    if not ok:
        sys.stderr.write("push-gate: repair: rewrite the subject/body per `.gitmessage` "
                         "(20-100 chars, imperative, no `type:` prefix, 72-col body); the "
                         "commit is already made, so amend or rebase it locally\n")
    return ok


def checks(tree: Path, gitdir: str, base: str | None) -> bool:
    # Cheapest first: the subject rule the hook already owns, run on the commits going out.
    ok = commit_subjects(tree, base)
    lint = run("POSIX shells (bash-ism lint)",
               [sys.executable, "-B", str(tree / "tools" / "bash-ism-lint.py"),
                "--root", str(tree)], tree, ENV)
    if lint.returncode != 0:
        sys.stderr.write("push-gate: repair: make the flagged stub POSIX, or give it "
                         "`#!/usr/bin/env bash` when it needs bash (CI's /bin/sh is dash)\n")

    # No stated count in the entry points: the census tool is the only source.
    doc = run("no stated counts (test_doc_hygiene)",
              [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
               "-p", "test_doc_hygiene.py"], tree, ENV)
    ok &= lint.returncode == 0 and doc.returncode == 0
    if doc.returncode != 0:
        sys.stderr.write("push-gate: repair: point the entry point at `tools/doc-census.py`;"
                         " `uv run python -B tools/doc-census.py --fix` rewrites legacy"
                         " numeric wording (it never inserts a number)\n")

    # The walk is `git ls-files`; point git at the archive and at an index read from
    # HEAD so the file list is the commit's, while the bytes read are the archive's.
    address = dict(ENV, GIT_DIR=gitdir, GIT_WORK_TREE=str(tree),
                   GIT_INDEX_FILE=str(tree.parent / "index"))
    read_tree = subprocess.run(["git", "--git-dir", gitdir, "read-tree", "HEAD"],
                               capture_output=True, env=address)
    if read_tree.returncode != 0:
        sys.stderr.write(f"push-gate: read-tree HEAD failed: {read_tree.stderr.decode()}")
        return False
    ok &= run("tracked addresses (test_tracked_address_hygiene)",
              [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
               "-p", "test_tracked_address_hygiene.py"], tree, address).returncode == 0
    # The archive tree has no `.git`, so this test reads HEAD through the same GIT_DIR the address
    # check uses -- the committed mode, which is what the factory executor actually receives.
    # Guarded: a tree whose HEAD predates the guard has no such module, and discovery then exits 5
    # ("no tests ran"), which would report a clean tree red -- the fixtures in tests/test_push_gate.py
    # are exactly that tree.
    if (tree / "tests" / "test_executable_modes.py").is_file():
        ok &= run("tracked executable modes (test_executable_modes)",
                  [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                   "-p", "test_executable_modes.py"], tree, address).returncode == 0
    else:
        sys.stderr.write("push-gate: SKIPPED tracked executable modes -- "
                         "tests/test_executable_modes.py not in HEAD\n")

    # Repo-scope skills are local operator state (`.omp/` is ignored), so this reads the
    # checkout, not the archive, and skips cleanly where CI has no skills. Managed
    # `$HOME` skills must never gate a push; they are checked on demand.
    skill_tool = tree / "tools" / "skill-cites.py"
    if skill_tool.is_file():
        skills = run("repo skill citations (skill-cites)",
                     [sys.executable, "-B", str(skill_tool), "--repo", str(REPO)],
                     REPO, ENV)
        ok &= skills.returncode == 0
        if skills.returncode != 0:
            sys.stderr.write(
                "push-gate: repair: `tools/skill-cites.py --repo . --fix` rewrites only an "
                "unambiguous shifted line; fix the anchor, verb or frontmatter it names\n")
    else:
        sys.stderr.write("push-gate: SKIPPED repo skill citations -- "
                         "tools/skill-cites.py not in HEAD\n")

    shells = [s for s in changed(base, "*.sh") if (tree / s).is_file()]
    if not shutil.which("bash"):
        sys.stderr.write("push-gate: SKIPPED bash -n -- bash not on PATH\n")
    for rel in shells:
        ok &= run(f"bash -n {rel}", ["bash", "-n", str(tree / rel)], tree, ENV).returncode == 0

    # The registry's size budget.  Against the checkout, not `tree`: the check is a diff and
    # needs history, which the archive has no `.git` for.  Exit 2 is a refusal too -- a gate
    # that cannot run must not pass.
    if not (tree / "tools" / "recipe-conservation.py").is_file():
        sys.stderr.write("push-gate: SKIPPED recipe conservation -- "
                         "tools/recipe-conservation.py not in HEAD\n")
    elif not base:
        sys.stderr.write("push-gate: SKIPPED recipe conservation -- no upstream to diff against\n")
    else:
        conservation = run("recipe conservation (new arms need a ranked retirement)",
                           [sys.executable, "-B",
                            str(REPO / "tools" / "recipe-conservation.py"), "--base", base],
                           REPO, ENV)
        ok &= conservation.returncode == 0
        if conservation.returncode == 1:
            sys.stderr.write("push-gate: repair: a new recipe needs an arm moved to attic/ "
                             "that the ranked list proposed; the tool names the path\n")
        elif conservation.returncode != 0:
            sys.stderr.write("push-gate: repair: the conservation gate could not run; it must "
                             "pass, not be skipped -- freeze `.scratch/storage/retire-<base>.json`"
                             " or land `tools/retire-select.py`\n")

    # The register's preparation rules and job liveness are retired with the legacy queue; the
    # frozen register is not validated and autofactory's own state machine is the live record.
    sys.stderr.write("push-gate: SKIPPED register lint and job liveness -- the legacy queue/board "
                     "system is retired (autofactory is the live record)\n")
    return ok


def scratch_dir() -> str | None:
    """Parent for the extraction: honor TMPDIR, else avoid a full shared /tmp tmpfs.

    The archive extracts to ~54 MB, but /tmp is a half-RAM tmpfs shared with every
    concurrent run; when its free space is low, extract on the repo's filesystem.
    """
    if os.environ.get("TMPDIR"):
        return None
    need = 512 * 1024 * 1024
    try:
        if shutil.disk_usage(tempfile.gettempdir()).free >= need:
            return None
        if shutil.disk_usage(REPO).free >= need:
            return str(REPO)
    except OSError:
        pass
    return None


def main() -> int:
    venv_python = REPO / ".venv" / "bin" / "python"
    if venv_python.is_file() and Path(sys.executable).resolve() != venv_python.resolve():
        os.execv(str(venv_python), [str(venv_python), "-B", str(Path(__file__).resolve()),
                                    *sys.argv[1:]])

    gitdir = git_dir()
    base = upstream()
    with tempfile.TemporaryDirectory(prefix="push-gate-", dir=scratch_dir()) as tmp:
        tree = Path(tmp) / "tree"
        tree.mkdir()
        sha = extract_head(tree)
        ok = checks(tree, gitdir, base)

    if not ok:
        sys.stderr.write(
            "\npush-gate: red -- do not push. Fix the committed tree, not the worktree: "
            "the message above names the file and line CI would fail on.\n")
        return 1
    print(f"push-gate: ok -- HEAD {sha[:8]} is what CI will see")
    return 0


if __name__ == "__main__":
    sys.exit(main())
