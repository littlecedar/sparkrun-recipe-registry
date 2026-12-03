#!/usr/bin/env python3
"""Drain the head's register outbox: apply each op, commit, push, then mark it applied.

The head runs no git (operator-stated 2026-12-03): it writes one JSON op per transition to
`.local/register-outbox/`. This publisher reads them over ssh, applies each through
`tools/task-queue.py` (an illegal or already-applied op is journaled `publish-skip` and moved
aside), commits the register, pushes, and only after a successful push moves the consumed files
to `applied/`. A push failure leaves every consumed file in place for the next fire.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "task-queue.py"
REGISTER = REPO / "mad-science" / "queue.json"
HEAD = os.environ.get("SPARKRUN_HEAD", "")
HEAD_ROOT = os.environ.get("SPARKRUN_HEAD_ROOT", "/home/red/src/sparkrun-recipe-registry")
OUTBOX = f"{HEAD_ROOT}/.local/register-outbox"


def remote(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", HEAD, *argv],
        capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"ssh {' '.join(argv)}: {result.stderr.strip()[:300]}")
    return result


def list_ops() -> list[str]:
    result = remote("ls", "-1", f"{OUTBOX}/*.json", check=False)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def read_op(path: str) -> dict:
    return json.loads(remote("sed", "-n", "1,4000p", path).stdout)


def move_applied(paths: list[str]) -> None:
    if paths:
        remote("mkdir", "-p", f"{OUTBOX}/applied")
        remote("mv", *paths, f"{OUTBOX}/applied/")


def register_row(task_id: str) -> dict:
    result = subprocess.run([sys.executable, "-B", str(TOOL), "--file", str(REGISTER),
                             "queue", "--json"], capture_output=True, text=True)
    if result.returncode != 0:
        return {}
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return {}
    rows = payload.get("tasks") if isinstance(payload, dict) else payload
    return next((row for row in rows or [] if row.get("id") == task_id), {})


def apply_op(op: dict) -> tuple[bool, str]:
    """Apply one op through the tool; (applied, skip reason)."""
    fields = op.get("fields") or {}
    row = register_row(str(op.get("id", "")))
    if fields.get("state") and row.get("state") == fields["state"]:
        return False, "already applied"
    argv = [sys.executable, "-B", str(TOOL), "--file", str(REGISTER),
            str(op.get("op", "update")), "--id", str(op.get("id", ""))]
    for key, value in fields.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()[:300]
    return True, ""


def git(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *argv], capture_output=True, text=True)


def commit_and_push(applied: int) -> bool:
    if git("diff", "--quiet", "HEAD", "--", "mad-science/queue.json").returncode != 0:
        git("add", "--", "mad-science/queue.json")
        message = f"Register: apply {applied} outbox op" + ("s" if applied != 1 else "")
        commit = git("commit", "-m", message, "--", "mad-science/queue.json")
        if commit.returncode != 0:
            print(f"publish: commit failed: {(commit.stderr or commit.stdout).strip()[:300]}",
                  file=sys.stderr)
            return False
    ahead = git("rev-list", "--count", "origin/main..HEAD")
    if ahead.returncode == 0 and ahead.stdout.strip() in ("", "0"):
        return True
    for attempt in (1, 2):
        push = git("push", "origin", "HEAD:main")
        if push.returncode == 0:
            return True
        if attempt == 2:
            break
        git("fetch", "origin", "main")
        rebase = git("rebase", "origin/main")
        if rebase.returncode != 0:
            git("rebase", "--abort")
            break
    print("publish: push refused; the outbox files stay for the next fire", file=sys.stderr)
    return False


def main() -> int:
    if not HEAD:
        print("publish: SPARKRUN_HEAD is not set", file=sys.stderr)
        return 2
    paths = list_ops()
    if not paths:
        return 0
    applied = 0
    consumed: list[str] = []
    for path in paths:
        try:
            op = read_op(path)
        except (RuntimeError, ValueError) as exc:
            print(f"publish-skip: {path}: unreadable ({exc})")
            consumed.append(path)
            continue
        ok, reason = apply_op(op)
        if ok:
            applied += 1
        else:
            print(f"publish-skip: {op.get('id', path)}: {reason}")
        consumed.append(path)
    if applied and not commit_and_push(applied):
        return 1
    move_applied(consumed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
