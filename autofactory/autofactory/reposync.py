"""Heal the operator's long-lived working clone: the ``repo_sync`` task.

Agent sessions sometimes leave the shared clone checked out on their own branch,
so the task's first job is returning it: a clone on any other branch that has no
tracked modifications is switched back with ``git switch`` (untracked peer
scratch never blocks it), and one that is also dirty is left exactly where it is
— a session may be mid-work, and stealing HEAD under it is worse than the drift.

Then it only ever moves the clone forward: fetch the configured branch into a
private ref, and ``git merge --ff-only`` it when — and only when — HEAD is on that
branch, no tracked path is modified, and HEAD is an ancestor of the fetched tip.
Everything else is refused with a stable reason and no write: dirty clones
(``dirty:<n> paths``), an off-branch dirty clone (``off-branch:<name> dirty:…``),
a refused switch (``switch-refused:…``), a clone that is not strictly behind
(``diverged``) and an unreachable remote (``fetch-failed:<rc>``). There is no
forced checkout, reset, stash, clean or delete anywhere in this task.

The fetched ref is ``refs/autofactory/repo-sync/<branch>`` rather than
``FETCH_HEAD`` or the remote-tracking ref: a peer's fetch in the same clone
cannot swap the tip between our fetch and our merge.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from autofactory.config import RepoSyncConfig
from autofactory.scheduled import HandlerResult

GIT_TIMEOUT_S = 120
# The ref a run fetches into, outside every ref a person or a peer writes.
SYNC_REF = "refs/autofactory/repo-sync/{branch}"


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        return subprocess.run(
            ["git", "-C", str(path), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(args, 127, "", f"{type(exc).__name__}: {exc}")


def _reason(proc: subprocess.CompletedProcess[str], fallback: str = "") -> str:
    line = next(
        (ln.strip() for ln in (proc.stderr or "").splitlines() if ln.strip()), fallback
    )
    return line[:120]


def _dirty(paths: list[str]) -> str:
    return f"{len(paths)} paths ({', '.join(paths[:5])})"


def run_repo_sync(ctx: Any) -> HandlerResult:
    """One pass: return to the branch when that is safe, then fast-forward."""
    cfg = getattr(ctx, "repo_sync", None) or RepoSyncConfig()
    if cfg.path is None:
        return HandlerResult("refused", "no-path: [repo_sync] path is not set", retry=False)
    path = Path(cfg.path)
    remote, branch = cfg.remote, cfg.branch
    sync_ref = SYNC_REF.format(branch=branch)

    name_proc = _git(path, "symbolic-ref", "--short", "-q", "HEAD")
    name = name_proc.stdout.strip() if name_proc.returncode == 0 else "(detached)"

    status = _git(path, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0:
        return HandlerResult("refused", f"status-failed:{status.returncode}")
    dirty = [line[3:] for line in status.stdout.splitlines() if line.strip()]

    restored = ""
    if name != branch:
        if dirty:
            # A session may be mid-work on that branch; leave HEAD alone.
            return HandlerResult("refused", f"off-branch:{name} dirty:{_dirty(dirty)}")
        switch = _git(path, "switch", branch)
        if switch.returncode != 0:
            return HandlerResult(
                "refused",
                f"switch-refused:{_reason(switch, f'rc={switch.returncode}')}",
                retry=False,
            )
        restored = name
    elif dirty:
        return HandlerResult("refused", f"dirty:{_dirty(dirty)}")

    def detail(text: str) -> str:
        return f"restored-from:{restored}; {text}" if restored else text

    fetch = _git(path, "fetch", remote, f"+refs/heads/{branch}:{sync_ref}")
    if fetch.returncode != 0:
        return HandlerResult(
            "refused",
            detail(f"fetch-failed:{fetch.returncode} ({_reason(fetch, 'no stderr')})"),
            retry=False,
        )

    head_proc = _git(path, "rev-parse", "--verify", "HEAD")
    tip_proc = _git(path, "rev-parse", "--verify", sync_ref)
    if head_proc.returncode != 0 or tip_proc.returncode != 0:
        return HandlerResult("refused", detail("head-failed: cannot resolve HEAD or the tip"))
    head, tip = head_proc.stdout.strip(), tip_proc.stdout.strip()

    if head == tip:
        if restored:
            return HandlerResult("ok", detail(f"at {tip[:12]}"))
        return HandlerResult("in_sync", f"at {tip[:12]}")

    ancestor = _git(path, "merge-base", "--is-ancestor", head, tip)
    if ancestor.returncode != 0:
        # A local commit on the branch, or a rewritten remote; never rewind.
        return HandlerResult("refused", detail(f"diverged ({head[:12]} not behind {tip[:12]})"))

    merge = _git(path, "merge", "--ff-only", tip)
    if merge.returncode != 0:
        # HEAD moved under us or the index is locked; nothing was applied.
        return HandlerResult(
            "refused",
            detail(f"merge-failed:{merge.returncode} ({_reason(merge, 'no stderr')})"),
            retry=False,
        )
    return HandlerResult("ok", detail(f"fast-forwarded {head[:12]}..{tip[:12]}"))


HANDLERS = {"repo_sync": run_repo_sync}
