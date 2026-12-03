#!/usr/bin/env python3
"""Drain the head's register outbox onto origin's register, never the worktree copy.

The head runs no git (operator-stated 2026-12-03): it writes one JSON op per transition to
`.local/register-outbox/`. This publisher reads them over ssh, applies each to **origin's**
committed register in a scratch file through `tools/task-queue.py`, builds a commit whose only
tree change is that file, pushes it, and only after a successful push moves the consumed files to
`applied/`. The worktree's `mad-science/queue.json` is never the base, never written and never
committed: a local edit there belongs to its owner.
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "task-queue.py"
REGISTER = "mad-science/queue.json"
SCRATCH = REPO / ".local" / "register-origin.json"
HEAD = os.environ.get("SPARKRUN_HEAD", "")
STATE_ROOT = os.environ.get("SPARKRUN_HEAD_STATE", "/home/red/.campaign-state")
OUTBOX = f"{STATE_ROOT}/outbox"
HEALTH = f"{STATE_ROOT}/health.json"
LOCAL_STATE = Path(os.environ.get("CAMPAIGN_STATE_ROOT", str(Path.home() / ".campaign-state")))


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
        remote("mkdir", "-p", f"{STATE_ROOT}/applied")
        remote("mv", *paths, f"{STATE_ROOT}/applied/")


def git(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *argv], capture_output=True, text=True)


def origin_content() -> str | None:
    shown = git("show", f"origin/main:{REGISTER}")
    return shown.stdout if shown.returncode == 0 else None


def scratch_row(task_id: str) -> dict:
    result = subprocess.run([sys.executable, "-B", str(TOOL), "--file", str(SCRATCH),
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
    """Apply one op to the scratch (origin's register); (applied, skip reason)."""
    fields = op.get("fields") or {}
    row = scratch_row(str(op.get("id", "")))
    if fields.get("state") and row.get("state") == fields["state"]:
        return False, "already applied"
    argv = [sys.executable, "-B", str(TOOL), "--file", str(SCRATCH),
            str(op.get("op", "update")), "--id", str(op.get("id", ""))]
    for key, value in fields.items():
        argv += [f"--{key.replace('_', '-')}", str(value)]
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()[:300]
    return True, ""


def commit_and_push(applied: int) -> bool:
    """Commit only the register blob (origin's tree + the scratch content) and push it."""
    index = Path(tempfile.mkdtemp(prefix="register-index-")) / "index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}

    def staged(*argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(REPO), *argv], env=env,
                              capture_output=True, text=True)

    if staged("read-tree", "origin/main").returncode != 0:
        print("publish: cannot read origin/main's tree", file=sys.stderr)
        return False
    blob = git("hash-object", "-w", str(SCRATCH))
    if blob.returncode != 0:
        print(f"publish: hash-object failed: {blob.stderr.strip()[:300]}", file=sys.stderr)
        return False
    update = staged("update-index", "--add", "--cacheinfo",
                    f"100644,{blob.stdout.strip()},{REGISTER}")
    tree = staged("write-tree")
    if update.returncode != 0 or tree.returncode != 0:
        print("publish: cannot stage the register blob", file=sys.stderr)
        return False
    message = f"Register: apply {applied} outbox op" + ("s" if applied != 1 else "")
    commit = subprocess.run(["git", "-C", str(REPO), "commit-tree", tree.stdout.strip(),
                             "-p", "origin/main", "-m", message],
                            capture_output=True, text=True)
    if commit.returncode != 0:
        print(f"publish: commit-tree failed: {commit.stderr.strip()[:300]}", file=sys.stderr)
        return False
    push = git("push", "origin", f"{commit.stdout.strip()}:main")
    if push.returncode != 0:
        print(f"publish: push refused: {(push.stderr or push.stdout).strip()[:300]}",
              file=sys.stderr)
        return False
    return True


def sync_health() -> None:
    """Mirror the head's health record locally when its content differs.

    The path unit runs on the workstation and the campaign on the head; without this copy the
    watch is decorative. The atomic replace is the path unit's trigger, so write only on a sha
    difference — a spurious rewrite would fire the board on every publisher tick.
    """
    shown = remote("sed", "-n", "1,4000p", HEALTH, check=False)
    if shown.returncode != 0:
        return
    data = shown.stdout
    local = LOCAL_STATE / "health.json"
    if local.is_file() and hashlib.sha256(local.read_bytes()).hexdigest() == \
            hashlib.sha256(data.encode()).hexdigest():
        return
    LOCAL_STATE.mkdir(parents=True, exist_ok=True)
    tmp = local.with_name(local.name + ".tmp")
    tmp.write_text(data)
    os.replace(tmp, local)


def main() -> int:
    if not HEAD:
        print("publish: SPARKRUN_HEAD is not set", file=sys.stderr)
        return 2
    sync_health()
    paths = list_ops()
    if not paths:
        return 0
    ops: list[tuple[str, dict]] = []
    for path in paths:
        try:
            ops.append((path, read_op(path)))
        except (RuntimeError, ValueError) as exc:
            print(f"publish-skip: {path}: unreadable ({exc})")
    if not ops:
        move_applied(paths)
        return 0
    for attempt in (1, 2):
        fetch = git("fetch", "origin", "main")
        if fetch.returncode != 0:
            print(f"publish: fetch failed; the outbox files stay: "
                  f"{(fetch.stderr or fetch.stdout).strip()[:300]}", file=sys.stderr)
            return 1
        base = origin_content()
        if base is None:
            print("publish: cannot read origin's register; the outbox files stay",
                  file=sys.stderr)
            return 1
        SCRATCH.parent.mkdir(parents=True, exist_ok=True)
        SCRATCH.write_text(base)
        applied = 0
        for _, op in ops:
            ok, reason = apply_op(op)
            if ok:
                applied += 1
            else:
                print(f"publish-skip: {op.get('id', '')}: {reason}")
        if applied == 0:
            move_applied(paths)
            return 0
        if commit_and_push(applied):
            move_applied(paths)
            return 0
    print("publish: push refused; the outbox files stay for the next fire", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
