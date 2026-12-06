#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""One status-board tick: lock, census, render, publish, commit, push.

Why this exists.  The hourly tick used to be a model session composing `mad-science/STATUS.md` by
hand: 22 sessions on 2026-11-21 read 4.61 M context tokens to write one census row, and three
concurrent ticks at 03:00 choked the model because the `/tmp` pid-lock could not tell several
timers apart.  Every cell of the board is now derived (`board-census.py` + `board-render.py`), so a
tick is this script; a model is invoked only when a register row has no fresh summary.

Single-flight is one `flock(LOCK_EX|LOCK_NB)` on `.local/board-tick.lock`, held across collect ->
render -> publish -> commit -> push.  No stale-lock policy exists and none is needed: the
kernel drops a flock when the holder exits, so the pid and start time inside the file are
informational only.  A wedged holder is found with `fuser -v .local/board-tick.lock`; `--wait S`
retries for a bounded time instead of killing it.

The tick reads the live register from the worktree (`mad-science/queue.json` on disk), not from
`origin/main`.  The worktree has the uncommitted claims and running tasks that are the correct
state to render.  Only `mad-science/STATUS.md` is committed; the register is never touched.

Usage:
    tools/board-tick.py                 # full tick: publish, commit, push
    tools/board-tick.py --no-push       # stop after the commit
    tools/board-tick.py --dry-run       # render only, print the would-be board path (bypasses the gate)
    tools/board-tick.py --needs-summary # print the count of stale row summaries; no lock, no tick
    tools/board-tick.py --force         # run even when the gate says the register is unchanged

The gate (owner direction 2026-11-22) is what makes a short timer affordable: the tick runs only
when a Mad Science session is running (a declared window, or a live lease in autofactoryd) or
the worktree register's sha256 changed since the last evidence file.  Otherwise it writes
`skipped:idle` to the ledger and exits 0 without a census, a render, a publish or a commit.

A session mark alone is not a publish (owner direction 2026-12-02): a held window makes the tick
census and render, but the commit and push wait for the register's sha256 to change since the last
board commit, or for that commit to be an hour old — one `published:heartbeat` — so a draining
queue keeps a fresh board at most hourly instead of committing on every timer fire.  `--force`
publishes regardless.

Every invocation except `--needs-summary` appends one JSON line to `.local/board-tick.jsonl`:
`{at, pid, outcome, model_calls, summaries_written, rows_changed, census_stamp, register_sha,
reason, board_sha}`.  `model_calls` is 0 by construction (this script calls no model) and
`rows_changed` is the stale summary count, so the caller knows whether a model is needed at all.

Stdlib only.  The sibling tools are run as subprocesses, never imported.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
try:
    _ET = ZoneInfo("America/New_York")
except Exception:  # no tzdata: a fixed EST stamp is still the clock the board title states
    from datetime import timedelta
    _ET = timezone(timedelta(hours=-5))
TOOLS = REPO / "tools"
LOCK = REPO / ".local" / "board-tick.lock"
LEDGER = REPO / ".local" / "board-tick.jsonl"
EVIDENCE = REPO / ".local" / "board-evidence"
BOARD = REPO / "mad-science" / "STATUS.md"
REGISTER = "mad-science/queue.json"

#: A Mad Science session's own marks, both read by the fleet: a declared window, or a live lease
#: in autofactoryd. No new marker is invented here.
WINDOW_LOCKS = (REPO / ".local" / "fleet-window.lock", REPO / ".scratch" / "fleet-window.lock")
#: The scheduler's status: a lease or a gate changing there must reach a local reader at once.
#: Unset or unreachable is the same absent input as a missing file, never a dead tick.
FACTORY_URL = (os.environ.get("AUTOFACTORY_BOARD_API_URL")
               or os.environ.get("AUTOFACTORY_URL") or "").strip().rstrip("/")
FACTORY_TIMEOUT = 5.0
#: This tick's input ledger and when the board last pushed.
INPUT_STATE = REPO / ".local" / "board-inputs.json"

#: Minutes a held window may go without a board publish. Ticks fire every 12 minutes, so the
#: gate must sit below 60 to keep "at least once an hour": worst case 48 + 12 = 60.
HEARTBEAT_MINUTES = 48
HEARTBEAT = HEARTBEAT_MINUTES * 60.0

#: Outcomes whose tick left the board reflecting the register sha it recorded.
SHIPPED = ("published", "published:heartbeat", "committed", "unchanged",
           "published:audit-error")


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def board_bytes() -> bytes:
    try:
        return BOARD.read_bytes()
    except FileNotFoundError:
        return b""


def tool(name: str, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-B", str(TOOLS / name), *args],
                          input=stdin, capture_output=True, cwd=REPO)


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True)


def ledger(outcome: str, *, rows: int, census_stamp: str | None,
           register_sha: str | None = None, reason: str | None = None) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    record = {"at": iso_now(), "pid": os.getpid(), "outcome": outcome, "model_calls": 0,
              "summaries_written": 0, "rows_changed": rows, "census_stamp": census_stamp,
              "register_sha": register_sha, "reason": reason,
              "board_sha": sha256(board_bytes()) if BOARD.exists() else None}
    with open(LEDGER, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def stale_ids(register: Path) -> list[str]:
    proc = tool("task-queue.py", "--file", str(register), "render", "--board", "--stale")
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode(errors="replace").strip() or "render --stale failed")
    return [line for line in proc.stdout.decode(errors="replace").splitlines() if line.strip()]


def previous_evidence() -> Path | None:
    names = sorted(p.name for p in EVIDENCE.glob("*.json")) if EVIDENCE.is_dir() else []
    return EVIDENCE / names[-1] if names else None


def factory(path: str) -> dict | None:
    """One autofactoryd JSON document, or None when the daemon is unset or unreachable."""
    if not FACTORY_URL:
        return None
    try:
        with urllib.request.urlopen(FACTORY_URL + path, timeout=FACTORY_TIMEOUT) as response:
            payload = json.loads(response.read())
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def live_lease(now: float | None = None) -> str:
    """The holder of the first live non-fence lease in autofactoryd, or "" (read-only)."""
    data = factory("/api/fleet") or {}
    stamp = time.time() if now is None else now
    for lease in data.get("leases") or []:
        if not isinstance(lease, dict) or lease.get("purpose") == "fence":
            continue
        try:
            live = bool(lease.get("permanent")) or float(lease.get("expires_at") or 0) > stamp
        except (TypeError, ValueError):
            continue
        if live:
            return str(lease.get("holder") or lease.get("id") or "an unnamed holder")
    return ""


def session_mark() -> str:
    """Why a Mad Science session counts as running, or "" — a declared window or a live lease.

    Both are the fleet's own mechanisms: a window lock is a session's hands-off declaration and
    a live lease is a boot autofactoryd is holding. Nothing new is invented.
    """
    for path in WINDOW_LOCKS:
        if path.is_file():
            return f"declared window {path.relative_to(REPO)}"
    holder = live_lease()
    return f"live lease held by {holder}" if holder else ""


def status_inputs() -> dict[str, str | None]:
    """sha256 of every input whose change must reach a local reader at once (owner 2026-12-03).

    The scheduler's fingerprint is its stable fields only: `generated_at` moves on every request
    and would make every tick look like a change.
    """
    out: dict[str, str | None] = {}
    try:
        out["register"] = sha256((REPO / REGISTER).read_bytes())
    except OSError:
        out["register"] = None
    status = factory("/api/status")
    if status is None:
        out["factory"] = None
    else:
        stable = {key: status.get(key) for key in
                  ("scheduler_paused", "pipeline_ready", "pending_gates", "active_leases",
                   "active_fences", "total_items", "by_status", "by_stage")}
        out["factory"] = sha256(json.dumps(stable, sort_keys=True).encode())
    return out


def input_state() -> dict:
    """This clone's record of the last tick's inputs and the last push, or {}."""
    try:
        data = json.loads(INPUT_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_input_state(inputs: dict, *, pushed_at: float | None = None) -> None:
    state = input_state()
    state["inputs"] = inputs
    state["at"] = iso_now()
    if pushed_at is not None:
        state["pushed_at"] = pushed_at
    INPUT_STATE.parent.mkdir(parents=True, exist_ok=True)
    INPUT_STATE.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")


def changed_inputs() -> list[str]:
    """The status inputs that moved since the last tick; [] when there is no record yet."""
    previous = input_state().get("inputs")
    current = status_inputs()
    if not isinstance(previous, dict):
        # First run after the input ledger was introduced: run once so a baseline exists, but
        # only for an input that is actually present (an absent file is not a change).
        return [key for key, value in current.items() if value is not None]
    return [key for key in current if current[key] != previous.get(key)]


def push_due(now: float | None = None) -> bool:
    """Whether the hourly push heartbeat is due (owner directive 2026-12-03)."""
    pushed = input_state().get("pushed_at")
    if not isinstance(pushed, (int, float)):
        return True
    stamp = time.time() if now is None else now
    return stamp - pushed >= HEARTBEAT


def register_snapshot() -> dict | None:
    """sha256 and state counts of the worktree register, or None if unreadable."""
    path = REPO / REGISTER
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return {"sha256": sha256(raw), "error": "invalid JSON"}
    tasks = [t for t in data.get("tasks") or [] if isinstance(t, dict)]
    counts = Counter(t.get("state") for t in tasks)
    return {"sha256": sha256(raw), "tasks": len(tasks),
            "done": counts.get("done", 0), "queued": counts.get("queued", 0),
            "blocked": counts.get("blocked", 0), "running": counts.get("running", 0),
            "scheduled": counts.get("scheduled", 0), "ask": counts.get("ask", 0),
            "backlogged": counts.get("backlogged", 0),
            "researching": counts.get("researching", 0),
            "authoring": counts.get("authoring", 0)}


def gate() -> str:
    """Why this tick should run, or "" when it should not (pure decision, no side effects).

    Owner direction 2026-11-22: the board updates and ships a commit only when a Mad Science
    session is running **or** the worktree register changed since the last evidence file.
    `--force` overrides it.
    """
    mark = session_mark()
    if mark:
        return f"session: {mark}"
    previous = previous_evidence()
    if previous is None:
        return "no previous evidence"
    try:
        prev = json.loads(previous.read_text(encoding="utf-8"))
        prev_reg = prev.get("register") or {}
    except (OSError, ValueError):
        return "previous evidence unreadable"
    current = register_snapshot()
    if current is None:
        return "register unreadable"
    if current.get("sha256") != prev_reg.get("sha256"):
        return "register changed since the last evidence"
    changed = changed_inputs()
    if changed:
        return f"status input changed: {', '.join(changed)}"
    return ""


def last_ship() -> tuple[str | None, float | None]:
    """(register sha256, epoch) of the last tick that shipped the board, or (None, None).

    Read from this clone's ledger, not from git: a tick that rendered but did not publish left no
    commit, and the ledger is what tells the two apart.
    """
    try:
        lines = LEDGER.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, None
    for line in reversed(lines):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if record.get("outcome") not in SHIPPED:
            continue
        try:
            at = datetime.strptime(str(record.get("at")), "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
        return record.get("register_sha"), at.replace(tzinfo=timezone.utc).timestamp()
    return None, None


def publish_reason(snapshot: dict | None, now: float | None = None) -> str:
    """Why this tick should write, commit and push the board, or "" when it should not.

    Pure decision: a session mark alone buys the census and the render, never a commit — that
    needs the register's sha256 to differ from the last board commit's, or `HEARTBEAT` to have
    passed since it. `--force` is applied by the caller.
    """
    if snapshot is None:
        return "register unreadable"
    previous, shipped_at = last_ship()
    if previous is None:
        return "no board commit recorded yet"
    if snapshot.get("sha256") != previous:
        return "register changed since the last board commit"
    stamp = time.time() if now is None else now
    if shipped_at is None or stamp - shipped_at >= HEARTBEAT:
        return "heartbeat"
    return ""


def try_lock(handle, wait: float) -> bool:
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)


def holder(handle) -> str:
    handle.seek(0)
    raw = handle.read()
    try:
        data = json.loads(raw)
        return f"pid {data.get('pid', '?')}, started {data.get('at', '?')}"
    except (ValueError, AttributeError):
        return "holder unknown (unreadable lock file)"


def fail(step: str, proc: subprocess.CompletedProcess, rows: int,
         census_stamp: str | None, register_sha: str | None = None) -> int:
    ledger(f"failed:{step}", rows=rows, census_stamp=census_stamp, register_sha=register_sha)
    sys.stderr.write(proc.stderr.decode(errors="replace"))
    return 1


def repair_and_regate(red: subprocess.CompletedProcess) -> subprocess.CompletedProcess:
    """Offer a red gate the sanctioned repair once, then re-gate.

    The stated suite total is derived and moves whenever a concurrent worker adds a test, so a
    stale count is a repair, not a refusal. `doc-census.py --fix` rewrites it in the worktree, but
    the gate reads `git archive HEAD`, so the rewritten roster files are committed before the
    re-run. Any other red survives the re-gate and still refuses the push.
    """
    print("board-tick: push gate red; running doc-census.py --fix and re-gating")
    fix = tool("doc-census.py", "--fix")
    if fix.returncode != 0:
        sys.stderr.write(fix.stderr.decode(errors="replace"))
        return red
    for line in fix.stdout.decode(errors="replace").splitlines():
        if "suite total" in line or "rewrote" in line:
            print(f"board-tick: {line}")
    # `doc-census.py`'s ROSTER: the only files a stated-count repair owns.
    status = git("status", "--porcelain", "--", "AGENTS.md", "README.md")
    paths = [line[3:] for line in status.stdout.decode().splitlines() if line[3:]]
    if paths:
        commit = git("commit", "-m", "Refresh the stated suite total so the board can push",
                     "--", *paths)
        if commit.returncode != 0:
            sys.stderr.write(commit.stderr.decode(errors="replace"))
            return red
        print(f"board-tick: committed the stated-count refresh ({', '.join(paths)})")
    return tool("push-gate.py")


def audit_error_board(violations: list[str]) -> bytes:
    """A board that says the register is invalid instead of pretending to derive cells from it.

    The operator directive is explicit: a wrong state must reach the board loudly, naming the
    rows, and the push gate must fail on the committed register — never a plausible board over a
    row nobody can trust.
    """
    now = datetime.now(timezone.utc).astimezone(_ET)
    lines = [
        "# Board",
        f"_Generated {now.strftime('%Y-%m-%d %H:%M')} ET_",
        "",
        "## Register audit FAILED — no derived board was published",
        "",
        "`tools/task-queue.py audit` refused `mad-science/queue.json`; every cell this tick could",
        "derive would describe a register no tool may act on. The violations, one per line:",
        "",
        "```",
        *[line for line in violations if line.strip()],
        "```",
        "",
        "Repair is the only sanctioned fix — plan first, then write once:",
        "",
        "```",
        "uv run python -B tools/task-queue.py repair          # per-row table, writes nothing",
        "uv run python -B tools/task-queue.py repair --apply  # one validated write",
        "```",
        "",
        f"`tools/task-queue.py audit` found {len(violations)} violation(s) at this tick.",
        "",
    ]
    return ("\n".join(lines)).encode()


def audit_tick(args, audit: subprocess.CompletedProcess, publish: str,
               register_sha: str | None) -> int:
    """Publish (or say) the audit failure instead of a derived board."""
    text = (audit.stdout + audit.stderr).decode(errors="replace")
    violations = [line for line in text.splitlines() if line.strip()]
    for line in violations:
        print(f"board-tick: audit: {line}")
    if args.dry_run:
        ledger("dry-run:audit-error", rows=0, census_stamp=None, register_sha=register_sha)
        print("board-tick: dry run, would publish the audit-error board")
        return 1
    if not publish:
        ledger("skipped:audit-error", rows=0, census_stamp=None, register_sha=register_sha)
        print("board-tick: register audit failed; the error board is already as current as the "
              "register (no publish)")
        return 0
    BOARD.write_bytes(audit_error_board(violations))
    if git("diff", "--quiet", "HEAD", "--", "mad-science/STATUS.md").returncode == 0:
        ledger("unchanged", rows=0, census_stamp=None, register_sha=register_sha)
        print("board-tick: audit-error board unchanged")
        return 0
    proc = git("commit", "-m", f"Publish the register audit failure ({len(violations)} violation(s))",
               "--", "mad-science/STATUS.md")
    if proc.returncode != 0:
        return fail("commit", proc, 0, None, register_sha)
    if args.no_push:
        ledger("committed", rows=0, census_stamp=None, register_sha=register_sha)
        print("board-tick: committed the audit-error board (--no-push)")
        return 0
    proc = tool("push-gate.py")
    if proc.returncode != 0:
        proc = repair_and_regate(proc)
    if proc.returncode != 0:
        return fail("gate", proc, 0, None, register_sha)
    proc = git("push", "origin", "HEAD:main")
    if proc.returncode != 0:
        return fail("push", proc, 0, None, register_sha)
    ledger("published:audit-error", rows=0, census_stamp=None, register_sha=register_sha,
           reason="audit-error")
    print(f"board-tick: published the audit-error board ({len(violations)} violation(s))")
    return 0


def tick(args) -> int:
    why = "forced" if (args.force or args.dry_run) else gate()
    if not why:
        ledger("skipped:idle", rows=0, census_stamp=None)
        print("board-tick: skipped — no session mark and no register change since the last "
              "evidence")
        return 0
    snapshot = register_snapshot()
    register_sha = (snapshot or {}).get("sha256")
    changed = changed_inputs()
    publish = ("forced" if args.force else
               (publish_reason(snapshot)
                or (f"status input changed: {', '.join(changed)}" if changed else "")))
    print(f"board-tick: running ({why})")

    register = REPO / REGISTER   # the live worktree register
    audit = tool("task-queue.py", "--file", str(register), "audit")
    if audit.returncode != 0:
        return audit_tick(args, audit, publish, register_sha)
    asks = tool("task-queue.py", "--file", str(register), "threads")
    if asks.returncode != 0:
        return audit_tick(args, asks, publish, register_sha)
    rows = len(stale_ids(register))
    census_stamp: str | None = None
    previous = previous_evidence()   # before the census writes this tick's file

    proc = tool("board-census.py", "--out", str(EVIDENCE), "--register", str(register))
    if proc.returncode != 0:
        return fail("census", proc, rows, census_stamp, register_sha)
    lines = proc.stdout.decode(errors="replace").split()
    evidence = Path(lines[-1]) if lines else None
    if evidence is None or not evidence.is_file():
        sys.stderr.write("board-tick: census wrote no evidence file\n")
        ledger("failed:census", rows=rows, census_stamp=None, register_sha=register_sha)
        return 1
    census_stamp = evidence.stem

    workdir = Path(tempfile.mkdtemp(prefix="board-tick-", dir=str(REPO / ".local")))
    try:
        rendered = workdir / "board.md"
        render_args = ["--evidence", str(evidence), "--register", str(register),
                       "--repo", str(REPO), "--out", str(rendered)]
        if previous is not None:
            render_args[2:2] = ["--prev", str(previous)]
        proc = tool("board-render.py", *render_args)
        if proc.returncode != 0:
            return fail("render", proc, rows, census_stamp, register_sha)

        if args.dry_run:
            ledger("dry-run", rows=rows, census_stamp=census_stamp, register_sha=register_sha)
            print(f"board-tick: dry run, would publish {rendered}")
            return 0

        if not publish:
            ledger("rendered-not-published", rows=rows, census_stamp=census_stamp,
                   register_sha=register_sha, reason=why)
            print(f"board-tick: rendered {census_stamp}; not published — {why}, and the "
                  "register is unchanged since the last board commit")
            return 0

        # Write the board directly (flock guarantees single-writer safety).
        BOARD.write_bytes(rendered.read_bytes())
        inputs = status_inputs()
        changed_board = git("diff", "--quiet", "HEAD", "--",
                            "mad-science/STATUS.md").returncode != 0
        if changed_board:
            proc = git("commit", "-m", f"Refresh the status board: a {census_stamp} census",
                       "--", "mad-science/STATUS.md")
            if proc.returncode != 0:
                return fail("commit", proc, rows, census_stamp, register_sha)
        write_input_state(inputs)
        outcome = "committed" if changed_board else "unchanged"

        if args.no_push:
            ledger(outcome, rows=rows, census_stamp=census_stamp,
                   register_sha=register_sha, reason=publish)
            print(f"board-tick: {'committed' if changed_board else 'published'} {census_stamp} "
                  "(--no-push)")
            return 0

        if not (args.force or push_due()):
            # Local-first (owner directive 2026-12-03): a status change rewrites STATUS.md at
            # once for a local reader; origin waits for the hourly heartbeat.
            ledger(outcome, rows=rows, census_stamp=census_stamp, register_sha=register_sha,
                   reason=f"{publish}; local-only, push on the heartbeat")
            print(f"board-tick: {'committed' if changed_board else 'published'} {census_stamp} "
                  "locally; push waits for the heartbeat")
            return 0

        proc = tool("push-gate.py")
        if proc.returncode != 0:
            proc = repair_and_regate(proc)
        if proc.returncode != 0:
            return fail("gate", proc, rows, census_stamp, register_sha)

        proc = git("push", "origin", "HEAD:main")
        if proc.returncode != 0:
            stderr = proc.stderr.decode(errors="replace")
            if "non-fast-forward" in stderr or "fetch first" in stderr:
                ledger("failed:push", rows=rows, census_stamp=census_stamp,
                       register_sha=register_sha)
                print(f"board-tick: failed:push — {stderr.strip().splitlines()[-1][:200]}")
                return 0
            return fail("push", proc, rows, census_stamp, register_sha)

        ledger("published:heartbeat" if publish == "heartbeat" else "published",
               rows=rows, census_stamp=census_stamp, register_sha=register_sha, reason=publish)
        write_input_state(inputs, pushed_at=time.time())
        print(f"board-tick: published {census_stamp} (rows changed: {rows}"
              + (", heartbeat" if publish == "heartbeat" else "") + ")")
        return 0
    finally:
        if not args.dry_run:
            shutil.rmtree(workdir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One status-board tick: render, publish, push.")
    parser.add_argument("--wait", type=float, default=0.0,
                        help="seconds to wait for the tick lock before skipping (default 0)")
    parser.add_argument("--no-push", action="store_true", help="stop after the commit")
    parser.add_argument("--dry-run", action="store_true",
                        help="render only and print the would-be board path")
    parser.add_argument("--needs-summary", action="store_true",
                        help="print the count of stale row summaries; take no lock, do nothing else")
    parser.add_argument("--force", action="store_true",
                        help="run even when no session mark exists and the register is unchanged")
    args = parser.parse_args(argv)

    if args.needs_summary:
        try:
            # Summary duty asks about the register this session can *write* (the worktree copy):
            # the model fills it with `task-queue.py summarize`, and counting origin's copy would
            # re-report the same rows every hour until someone pushed them. The render still
            # describes origin, so a locally-written summary reaches the board when it is pushed.
            print(len(stale_ids(REPO / REGISTER)))
        except RuntimeError as exc:
            print(f"board-tick: {exc}", file=sys.stderr)
            return 1
        return 0

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a+", encoding="utf-8") as handle:
        if not try_lock(handle, args.wait):
            print(f"board-tick: another tick holds {LOCK.relative_to(REPO)} "
                  f"({holder(handle)}); skipped")
            ledger("skipped:busy", rows=0, census_stamp=None)
            return 0
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps({"pid": os.getpid(), "at": iso_now()}) + "\n")
        handle.flush()
        return tick(args)


if __name__ == "__main__":
    sys.exit(main())