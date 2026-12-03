#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""The pre-push gate: the checks that made six pushes land on an already-red gate.

Why this exists.  On 2026-11-08 `gate` runs #1205-#1210 were six consecutive red
pushes to `main`: five carried a stale stated suite total, one an RFC1918 literal
in tracked prose.  Every one of them had already been rejected by `gate.yml`, and
each red run is an email to the owner.  The two checks that catch them cost about
three seconds and need no network, so they run here before the push instead.

It reads the **committed** tree (`git archive HEAD`), not the worktree: that is
what CI checks out, and on this syncthing-shared clone the worktree `AGENTS.md`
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
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

#: How old the newest census evidence may be before its container read stops speaking for the
#: fleet. Matches `task-queue.py`'s own `JOB_GRACE_MIN` (10 min) doubled: the tool skips beyond it.
LIVE_EVIDENCE_MIN = 20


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



def register_ids(text: str) -> list[str]:
    """The register's row ids, in file order; `[]` for text that is not a register."""
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    return [str(task.get("id")) for task in data.get("tasks", []) if isinstance(task, dict)]


def dropped_rows(tree: Path, base: str | None) -> list[str]:
    """Ids present on the upstream register but absent from the committed one.

    The tool's compare-and-swap cannot see a stale clone's *base*: a commit built on an old
    snapshot silently drops every row a peer added since, and `check` stays green because what is
    left is still a valid register. Measured 2026-11-22 — `4d22dbb3` deleted three ask rows that
    way. Rows are never deleted and ids are never reused, so a missing id is a defect, full stop.
    """
    if not base:
        return []
    upstream_show = git("show", f"{base}:mad-science/queue.json")
    local = tree / "mad-science" / "queue.json"
    if upstream_show.returncode != 0 or not local.is_file():
        return []
    upstream = register_ids(upstream_show.stdout.decode())
    present = set(register_ids(local.read_text(encoding="utf-8")))
    return [row for row in upstream if row not in present]


def register_states(text: str) -> dict[str, str]:
    """id -> state for every row, or `{}` for text that is not a register."""
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(task.get("id")): str(task.get("state"))
            for task in data.get("tasks", []) if isinstance(task, dict)}


def un_done_rows(tree: Path, base: str | None) -> list[str]:
    """Ids that are `done` on the upstream register but not in the committed one.

    `done` is terminal: a retired arm keeps its row, ids are never reused, and no legal transition
    leaves it. So a done row that is not done here was reverted by a writer whose replica had not
    seen the close. Measured 2026-11-23: a stale replica reverted every close and claim of the
    repin drain (done -> queued, running -> queued); every row was still present, so the
    dropped-row check above could not see it.
    """
    if not base:
        return []
    upstream_show = git("show", f"{base}:mad-science/queue.json")
    local = tree / "mad-science" / "queue.json"
    if upstream_show.returncode != 0 or not local.is_file():
        return []
    upstream = register_states(upstream_show.stdout.decode())
    here = register_states(local.read_text(encoding="utf-8"))
    return [row for row, state in upstream.items() if state == "done" and here.get(row) != "done"]


def newest_evidence() -> Path | None:
    """The newest census evidence in the worktree, or None when none exists."""
    directory = REPO / ".local" / "board-evidence"
    names = sorted(entry.name for entry in directory.glob("*.json")) if directory.is_dir() else []
    return directory / names[-1] if names else None


def evidence_age_minutes(path: Path) -> float | None:
    """Minutes since the evidence's own `at` stamp; None when it carries no usable one."""
    try:
        at = datetime.strptime(str(json.loads(path.read_text(encoding="utf-8")).get("at")),
                               "%Y-%m-%dT%H:%M:%SZ")
    except (OSError, ValueError):
        return None
    return (datetime.now(timezone.utc) - at.replace(tzinfo=timezone.utc)).total_seconds() / 60


def checks(tree: Path, gitdir: str, base: str | None) -> bool:
    # Cheapest first, and the one no other check can see: a row that existed upstream and not in
    # this commit was dropped by a stale base, which every other check reads as a valid register.
    gone = dropped_rows(tree, base)
    if gone:
        sys.stderr.write(f"\npush-gate: FAILED -- register rows dropped\n"
                         f"  {len(gone)} id(s) on {base} are absent from HEAD's "
                         f"mad-science/queue.json: {', '.join(gone)}\n"
                         "  Rows are never deleted and ids are never reused, so this commit was "
                         "built on a stale register.\n"
                         "  repair: re-read the register, re-apply the missing rows through "
                         "tools/task-queue.py, and re-commit\n")
        ok_rows = False
    else:
        print("push-gate: register rows (none dropped from upstream)", flush=True)
        ok_rows = True
    reverted = un_done_rows(tree, base)
    if reverted:
        sys.stderr.write(f"\npush-gate: FAILED -- done rows reverted\n"
                         f"  {len(reverted)} id(s) are `done` on {base} but not in HEAD's "
                         f"mad-science/queue.json: {', '.join(reverted)}\n"
                         "  `done` is terminal — no legal transition leaves it, so this commit was "
                         "built on a replica that had not seen the close.\n"
                         "  repair: re-read origin, restore those rows to done, and re-commit\n")
        ok_rows = False
    else:
        print("push-gate: done rows (none reverted from upstream)", flush=True)
    # Cheapest first: a text scan for bash-isms behind a `#!/bin/sh` shebang. This host's
    # /bin/sh is bash, so no local run can find them; on 2026-11-08 one such stub reddened
    # seven consecutive CI runs (CI's /bin/sh is dash).
    lint = run("POSIX shells (bash-ism lint)",
               [sys.executable, "-B", str(tree / "tools" / "bash-ism-lint.py"),
                "--root", str(tree)], tree, ENV)
    if lint.returncode != 0:
        sys.stderr.write("push-gate: repair: make the flagged stub POSIX, or give it "
                         "`#!/usr/bin/env bash` when it needs bash (CI's /bin/sh is dash)\n")

    # Both stated totals (snapshot and Testing & QA) plus the entry-point census, which
    # lives in the same module and fails the same way on a stale committed count.
    doc = run("stated counts and suite total (test_doc_hygiene)",
              [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
               "-p", "test_doc_hygiene.py"], tree, ENV)
    ok = ok_rows and lint.returncode == 0 and doc.returncode == 0
    if "discovery finds" in doc.stdout + doc.stderr:
        sys.stderr.write("push-gate: repair: uv run python -B tools/doc-census.py --fix"
                         " (derives the count and rewrites both statements)\n")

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
    # check uses -- the committed mode, which is what the campaign executor actually receives.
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

    shells = [s for s in changed(base, "*.sh") if (tree / s).is_file()]
    if not shutil.which("bash"):
        sys.stderr.write("push-gate: SKIPPED bash -n -- bash not on PATH\n")
    for rel in shells:
        ok &= run(f"bash -n {rel}", ["bash", "-n", str(tree / rel)], tree, ENV).returncode == 0

    if changed(base, "campaign/"):
        ok &= run("campaign driver suite",
                  [sys.executable, "-B", "-m", "unittest", "discover",
                   "-s", "campaign/tests", "-t", "campaign"], tree, ENV).returncode == 0

    # The board body is derived by `board-render.py` and pinned byte-for-byte by its golden
    # fixture, so a commit touching either must prove the body still renders. Measured 2026-11-22:
    # the 17:00 tick shipped a red board commit because this gate ran no renderer test, and the
    # subset it does run (doc counts, addresses, modes) cannot see a heading or a golden mismatch.
    if changed(base, "tools/board-*.py", "tests/test_board_*.py",
               "tests/fixtures/board/", "mad-science/STATUS.md"):
        ok &= run("board renderer, census and tick (test_board_*.py)",
                  [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests",
                   "-p", "test_board_*.py"], tree, ENV).returncode == 0

    # The register's own preparation rules, then job liveness against the newest census (plan
    # 2026-12-02 step 8). The register half is the committed tree's: a row that reached the queue
    # without its authoring receipt, or a preparation claim that has gone stale, must not ship.
    # The jobs half compares HEAD's running rows with the live containers, and only a census young
    # enough to speak for the fleet is allowed to answer; anything else is a stated skip.
    register_tool = tree / "tools" / "task-queue.py"
    register_file = tree / "mad-science" / "queue.json"
    if register_tool.is_file() and register_file.is_file():
        # The closed schema (`mad-science/REGISTER-DESIGN.md`): `audit` lists every wrong row, so a
        # state the tool can reject cannot be pushed even if the rest of the register is valid.
        # The archive has no `.git`, so the run gets the same GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE
        # the address check uses; `recipe` resolution then reads the committed tree.
        ok &= run("register audit (closed schema)",
                  [sys.executable, "-B", str(register_tool), "--file", str(register_file),
                   "audit"], tree, address).returncode == 0
        ok &= run("register threads (every open ask names its board thread)",
                  [sys.executable, "-B", str(register_tool), "--file", str(register_file),
                   "threads"], tree, address).returncode == 0
        ok &= run("register lint (prep-stale, unprepared boots)",
                  [sys.executable, "-B", str(register_tool), "--file", str(register_file), "lint"],
                  tree, ENV).returncode == 0
        evidence = newest_evidence()
        age = evidence_age_minutes(evidence) if evidence else None
        if evidence is None:
            sys.stderr.write("push-gate: SKIPPED job liveness -- no census evidence in "
                             ".local/board-evidence\n")
        elif age is None:
            sys.stderr.write(f"push-gate: SKIPPED job liveness -- {evidence.name} carries no usable "
                             "`at` stamp\n")
        elif age > LIVE_EVIDENCE_MIN:
            sys.stderr.write(f"push-gate: SKIPPED job liveness -- newest evidence {evidence.name} "
                             f"is {age:.0f} min old (more than {LIVE_EVIDENCE_MIN})\n")
        else:
            ok &= run("job liveness (running rows vs live containers)",
                      [sys.executable, "-B", str(register_tool), "--file", str(register_file),
                       "lint", "--jobs", str(evidence)], tree, ENV).returncode == 0
    else:
        sys.stderr.write("push-gate: SKIPPED register lint and job liveness -- HEAD has no "
                         "tools/task-queue.py or mad-science/queue.json\n")
    return ok


def main() -> int:
    venv_python = REPO / ".venv" / "bin" / "python"
    if venv_python.is_file() and Path(sys.executable).resolve() != venv_python.resolve():
        os.execv(str(venv_python), [str(venv_python), "-B", str(Path(__file__).resolve()),
                                    *sys.argv[1:]])

    gitdir = git_dir()
    base = upstream()
    with tempfile.TemporaryDirectory() as tmp:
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
