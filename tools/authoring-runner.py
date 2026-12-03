#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Author the recipe a register row is waiting for, validate it, and queue it -- no session needed.

Why this exists.  The register's preparation phase (`researching`/`authoring`) was drained by a
model session that happened to notice the row; when no session ran, ideas never became bootable
`queued` rows and the fleet idled with nothing to schedule.  This is the missing machine: it reads
`mad-science/queue.json`, runs one bounded `omp` print-mode turn per row against the row's own
fields and the repo's recipe conventions, and makes the **validator** the gate -- no row reaches
`queued` without `sparkrun recipe validate` exiting 0 on the recipe it names.

Selection.  A row is this runner's work when it is `researching`/`authoring`, carries a `node_cost`
a scheduler can boot (`single`/`pair`/`quartet`), and is claimed by nobody or by the supply line
(`supply-watch`/`authoring-runner`).  A row a session claimed is that session's: it is skipped.

The artifact.  When the row already names `recipe`, that path is the target.  A `backlogged` row
cannot carry one (`task-queue.py validate` refuses recipe/tp on the idea bucket), so a row promoted
by `supply-watch.py` names none: then the recipe path is the last `DONE <path>` line the turn
printed, else -- with one authoring turn at a time -- the single new `recipes/**.yaml` file in the
checkout.  The runner never guesses between candidates.

The gate.  `sparkrun recipe validate <path>` in the checkout (exit 0 passes; warnings and
suggestions do not fail, matching the CLI).  A passing recipe is `git add`ed -- a `queued` row may
only name a *tracked* recipe (`tools/task-queue.py` resolves it with `git ls-files`) -- and the row
moves to `queued` with `artifact` and the receipt under `.local/authoring/<row>/`.  A failing or
absent recipe is retried on the same backoff ladder as the campaign (1 m, 5 m, 15 m), tracked per
row under `.local/authoring/<row>/retry.json` so a restart does not reset it; the row stays
`authoring` and the timer picks it up when the window expires. Three identical failures park the
row: `parking` with the error and the decision a human must make in its notes. A machine never
creates an `ask` row (owner directive 2026-12-03): an ask is an owner decision and only a director
session opens its thread. A different error resets the streak.

Concurrency.  One `flock` on `.local/authoring-runner.lock` makes a second invocation exit 0
"busy" (the timer fires every ten minutes; a run may take longer).  The `omp` turns run in a small
thread pool (`--jobs`, default 2); the register is written only from the main thread, one
transition per finished row, through `tools/task-queue.py`.  Every register write re-reads the file
in a fresh process; its compare-and-swap refusal (a peer wrote the register between that read and
the replace) is retried a few times with a short backoff and then given up with the refusal text --
never overwritten.

Usage:
    tools/authoring-runner.py --dry-run          # what would be authored now
    tools/authoring-runner.py --supply           # promote backlogged work first, then author
    tools/authoring-runner.py --jobs 2 --row-timeout 900

Exit: 0 nothing to do / all rows applied, 1 a register transition was refused, 2 unusable
      register, checkout or lock.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
#: `node_cost` -> nodes, the mapping `tools/task-queue.py` validates `tp` against.
COST_NODES = {"single": 1, "pair": 2, "quartet": 4}
PREP_STATES = ("researching", "authoring")
#: A claim this runner may work under: none, or the supply line's own (`repair` parks rows the
#: closed schema returned to preparation).
SUPPLY_OWNERS = ("", "supply-watch", "authoring-runner", "repair")
#: The compare-and-swap refusal `task-queue.py` writes when a peer moved the register between its
#: read and its replace.  Retried, never worked around.
STALE_WRITE = "changed on disk since this command read it"
VALIDATE_TIMEOUT = 180
#: The campaign's retry ladder, applied to a failed authoring turn: 1 m, 5 m, then park on the
#: third identical failure. The 15 m rung is the last documented window for a future widening.
RETRY_LADDER = (60.0, 300.0, 900.0)
RETRY_PARK = 3


def now_epoch() -> float:
    """The clock, overridable for tests (`AUTHORING_NOW`), so a backoff can be proven."""
    raw = os.environ.get("AUTHORING_NOW")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return time.time()


class RunnerError(RuntimeError):
    """The run cannot start or cannot continue; never degrade to a partial write."""


def iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Context:
    def __init__(self, root: Path, register: Path):
        self.root = root
        self.register = register
        self.queue_tool = root / "tools" / "task-queue.py"
        self.supply_tool = root / "tools" / "supply-watch.py"
        self.out = root / ".local" / "authoring"
        self.lock = root / ".local" / "authoring-runner.lock"
        self.journal = root / ".local" / "authoring.jsonl"


def journal(ctx: Context, entry: dict) -> None:
    ctx.journal.parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": iso(), **entry}
    with open(ctx.journal, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_register(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RunnerError(f"register not found: {path}") from None
    except (OSError, ValueError) as exc:
        raise RunnerError(f"register cannot be read: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise RunnerError(f"{path}: top level must be an object with a 'tasks' list")
    return data


def retry_file(ctx: Context, rid: str) -> Path:
    return ctx.out / rid / "retry.json"


def load_retry(ctx: Context, rid: str) -> dict:
    try:
        data = json.loads(retry_file(ctx, rid).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_retry(ctx: Context, rid: str, state: dict) -> None:
    path = retry_file(ctx, rid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")


def clear_retry(ctx: Context, rid: str) -> None:
    retry_file(ctx, rid).unlink(missing_ok=True)


def retry_wait(ctx: Context, rid: str, now: float | None = None) -> float:
    """Seconds until this row's retry window opens; 0 when it may run now."""
    try:
        next_at = float(load_retry(ctx, rid).get("next_at") or 0)
    except (TypeError, ValueError):
        return 0.0
    stamp = now_epoch() if now is None else now
    return max(0.0, next_at - stamp)


def record_failure(ctx: Context, rid: str, error: str,
                   now: float | None = None) -> tuple[int, float, bool]:
    """(streak, wait seconds, park) for one failed turn.

    The signature is the normalized error: the same failure advances the streak, a different one
    starts it over. The third identical failure returns `park=True`; the row then leaves the
    mechanical loop for the parking lot.
    """
    signature = " ".join(str(error).split())[:300]
    state = load_retry(ctx, rid)
    streak = int(state.get("streak") or 0) + 1 if state.get("signature") == signature else 1
    if streak >= RETRY_PARK:
        return streak, 0.0, True
    wait = RETRY_LADDER[min(streak, len(RETRY_LADDER)) - 1]
    stamp = now_epoch() if now is None else now
    save_retry(ctx, rid, {"signature": signature, "streak": streak,
                          "next_at": stamp + wait, "last_error": signature, "at": iso()})
    return streak, wait, False


def select(data: dict, ctx: Context | None = None,
           now: float | None = None) -> tuple[list[dict], list[tuple[str, str]]]:
    """(rows to author, rows skipped because a session claimed them or a retry window is closed)."""
    rows, skipped = [], []
    for task in data.get("tasks") or []:
        if not isinstance(task, dict) or task.get("state") not in PREP_STATES:
            continue
        if task.get("node_cost") not in COST_NODES:
            # Docs or analysis work: no scheduler can boot it, so it is not this line's supply.
            continue
        rid = str(task.get("id"))
        if ctx is not None:
            wait = retry_wait(ctx, rid, now)
            if wait > 0:
                skipped.append((rid, f"retry:{int(wait)}"))
                continue
        owner = str(task.get("claimed_by") or "")
        if owner not in SUPPLY_OWNERS:
            skipped.append((rid, owner))
            continue
        rows.append(task)
    return rows, skipped


def brief(task: dict, target: str, root: Path) -> str:
    tp = COST_NODES.get(str(task.get("node_cost")), "")
    where = target or "choose `recipes/<lane>/<arm>.yaml` following the lane's existing arms"
    return "\n".join([
        f"You are authoring exactly one sparkrun recipe for the registry at {root}.",
        "",
        f"Row {task.get('id')}: {task.get('title')}",
        f"Provenance: {task.get('provenance') or '-'}",
        f"Notes: {task.get('notes') or '-'}",
        f"Shape: node_cost={task.get('node_cost')} (tp={tp}), model={task.get('model') or '-'}",
        f"Write the recipe at: {where}",
        "",
        "Read AGENTS.md sections 'Recipes' and 'Recipe comments', then copy the closest existing",
        "arm in the same lane, keeping its engine/pin conventions.",
        "When the file is written, run: sparkrun recipe validate <the recipe path>",
        "An error exits 1: fix it and rerun until it exits 0. Warnings do not fail.",
        "Do not commit or push. Do not edit mad-science/queue.json. Do not boot anything.",
        "Finish by printing exactly one line: DONE <the recipe path>",
    ]) + "\n"


def recipe_status(ctx: Context) -> set[str]:
    """Paths under `recipes/` that are new in the checkout (`??` or staged add)."""
    proc = subprocess.run(["git", "-C", str(ctx.root), "status", "--porcelain", "-z",
                           "--untracked-files=all", "--no-renames", "--", "recipes"],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return set()
    found = set()
    for chunk in proc.stdout.split("\0"):
        if len(chunk) > 3 and chunk[:2] in ("??", "A ", "AM") and chunk[3:].endswith(".yaml"):
            found.add(chunk[3:])
    return found


def done_path(output: str) -> str:
    """The last `DONE <path>` line the turn printed, or ""."""
    for line in reversed(output.splitlines()):
        line = line.strip()
        if line.startswith("DONE ") and line[5:].strip().startswith("recipes/"):
            return line[5:].strip()
    return ""


def first_error(text: str) -> str:
    """The validator's first error, as `<code>: <detail>`, else its last non-empty line."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("ERROR"):
            code = line[len("ERROR"):].strip()
            detail = next((l.strip() for l in lines[i + 1:] if l.strip()), "")
            return f"{code}: {detail}" if detail else code
    return next((l.strip() for l in reversed(lines) if l.strip()), "validate failed (no output)")


def author_one(ctx: Context, task: dict, before: set[str], args) -> dict:
    """One bounded `omp` turn. Thread-safe: reads the checkout, writes only its own out dir."""
    rid = str(task["id"])
    outdir = ctx.out / rid
    outdir.mkdir(parents=True, exist_ok=True)
    target = str(task.get("recipe") or "")
    text = brief(task, target, ctx.root)
    (outdir / "brief.md").write_text(text, encoding="utf-8")
    argv = ["omp", "-p", "--cwd", str(ctx.root), "--model", args.model,
            "--auto-approve", "--no-session", "--no-lsp", "--no-title",
            "--max-time", str(int(args.row_timeout)), text]
    started = iso()
    try:
        proc = subprocess.run(argv, cwd=str(ctx.root), capture_output=True, text=True,
                              timeout=args.row_timeout + 60)
        rc, output = proc.returncode, proc.stdout + proc.stderr
    except subprocess.TimeoutExpired as exc:
        rc = 124
        output = (exc.stdout if isinstance(exc.stdout, str) else "") + \
            f"\nTIMEOUT after {args.row_timeout}s\n"
    except OSError as exc:
        rc, output = 127, f"omp could not be started: {exc}\n"
    (outdir / "omp.log").write_text(output, encoding="utf-8")
    recipe = target or done_path(output)
    return {"task": task, "recipe": recipe, "outdir": outdir, "argv": argv,
            "omp_rc": rc, "output": output, "started": started, "finished": iso()}


def mutate(ctx: Context, argv: list[str], attempts: int = 4) -> tuple[int, str]:
    """Run one register transition; retry a lost compare-and-swap, never overwrite it."""
    delay = 0.5
    for attempt in range(1, attempts + 1):
        proc = subprocess.run([sys.executable, "-B", str(ctx.queue_tool),
                               "--file", str(ctx.register), *argv],
                              cwd=str(ctx.root), capture_output=True, text=True)
        text = (proc.stdout + proc.stderr).strip()
        if proc.returncode == 0:
            return 0, text
        if STALE_WRITE not in text or attempt == attempts:
            return proc.returncode, text
        journal(ctx, {"row": argv[argv.index("--id") + 1] if "--id" in argv else "",
                      "retry": attempt, "refusal": text.splitlines()[0]})
        time.sleep(delay)
        delay *= 2
    raise RunnerError("unreachable: the retry loop always returns")


#: A token must be at least this long to count in the artifact check: short words collide.
ARTIFACT_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,}")


def artifact_matches(task: dict, recipe: str, root: Path) -> tuple[bool, str]:
    """Whether the recipe can plausibly answer the row: a shared model/title token.

    A recipe that validates is not a recipe that answers the row (measured 2026-12-03: the CVE
    row queued a 1.7B smoke arm). The check is cheap on purpose: the row's `model`/`title` tokens
    against the recipe's own text and filename; no usable row tokens means the check cannot
    judge, and the artifact is accepted only because the row itself names nothing to match.
    """
    row_text = " ".join(str(task.get(key) or "") for key in ("model", "title"))
    row_tokens = {token.lower() for token in ARTIFACT_TOKEN.findall(row_text)}
    if not row_tokens:
        return True, ""
    try:
        text = (root / recipe).read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"cannot read {recipe}: {exc}"
    recipe_tokens = {token.lower() for token in ARTIFACT_TOKEN.findall(text + " " + recipe)}
    if row_tokens & recipe_tokens:
        return True, ""
    return False, (f"{recipe} shares no model/title token with the row "
                   f"({', '.join(sorted(row_tokens)[:5])})")


def validate(ctx: Context, recipe: str) -> tuple[int, str, str]:
    """(rc, first error, full output) from `sparkrun recipe validate`."""
    try:
        proc = subprocess.run(["sparkrun", "recipe", "validate", recipe], cwd=str(ctx.root),
                              capture_output=True, text=True, timeout=VALIDATE_TIMEOUT)
        output = proc.stdout + proc.stderr
        return proc.returncode, ("" if proc.returncode == 0 else first_error(output)), output
    except FileNotFoundError:
        return 127, "sparkrun not on PATH: cannot validate", "sparkrun not found\n"
    except subprocess.TimeoutExpired:
        return 124, f"validate timed out after {VALIDATE_TIMEOUT}s", "TIMEOUT\n"


def git(ctx: Context, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ctx.root), *args], capture_output=True, text=True,
                          env=env)


def promote(ctx: Context, task: dict, recipe: str, receipt_rel: str) -> tuple[bool, str]:
    """Stage, write `queued`, then land recipe + register in one pushed commit.

    Staging alone never promotes: `_bootable` accepts a staged path, so a row could be queued
    while no clone has the file -- the shared-index swept-hunk hazard.  The order is stage (the
    tool must see the recipe as tracked) -> the register CAS -> one pathspec commit carrying both
    -> push.  Only the pushed commit is the promotion; a failed commit or push unstages the
    recipe, reverts the row to `authoring` with the failure in its notes, and moves no branch.
    """
    rid = str(task["id"])
    nodes = COST_NODES[str(task.get("node_cost"))]
    git(ctx, "fetch", "origin", "main")
    rebased = git(ctx, "rebase", "origin/main")
    if rebased.returncode != 0:
        git(ctx, "rebase", "--abort")
        print(f"authoring: {rid}: rebase refused; the transition re-runs on the fresh register",
              file=sys.stderr)
    staged = git(ctx, "add", "--", recipe)
    if staged.returncode != 0:
        return _unpromote(ctx, task, recipe, f"git add failed: {staged.stderr.strip()}")
    rc, text = mutate(ctx, ["update", "--id", rid, "--state", "queued",
                            "--artifact", recipe, "--evidence", receipt_rel,
                            "--recipe", recipe, "--tp", str(nodes)])
    if rc != 0:
        git(ctx, "reset", "-q", "HEAD", "--", recipe)
        return False, text
    parent = git(ctx, "rev-parse", "HEAD").stdout.strip()
    message = f"Queue {rid}: {recipe} validated by the authoring runner"
    proc = git(ctx, "commit", "-m", message, "--", recipe, "mad-science/queue.json")
    if proc.returncode != 0:
        git(ctx, "reset", "-q", "HEAD", "--", recipe)
        return _unpromote(ctx, task, recipe, f"git commit failed: {proc.stderr.strip()}")
    commit = git(ctx, "rev-parse", "HEAD").stdout.strip()
    env = {**os.environ, "HOME": str(Path.home())}
    proc = git(ctx, "push", "origin", "HEAD:main", env=env)
    if proc.returncode != 0:
        # Undo only our own unpushed commit: a peer commit on top is left alone.
        now = git(ctx, "rev-parse", "HEAD").stdout.strip()
        if now == commit:
            git(ctx, "reset", "--soft", parent)
        # The recipe must stop being tracked before the row may be `authoring` again.
        git(ctx, "reset", "-q", "HEAD", "--", recipe)
        return _unpromote(ctx, task, recipe,
                          f"git push failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    print(f"authoring: {rid}: {recipe} validates -> queued and pushed ({commit[:8]})")
    journal(ctx, {"row": rid, "outcome": "queued", "recipe": recipe, "tp": nodes,
                  "receipt": receipt_rel, "commit": commit})
    return True, ""


def _unpromote(ctx: Context, task: dict, recipe: str, failure: str) -> tuple[bool, str]:
    """Return the row to `authoring` after a failed commit/push; the recipe stays for inspection."""
    rid = str(task["id"])
    notes = f"{str(task.get('notes') or '')} | promotion failed: {failure}"[:4000]
    rc, text = mutate(ctx, ["update", "--id", rid, "--state", "authoring", "--claimed-by", "repair",
                            "--notes", notes])
    if rc != 0:
        failure = f"{failure}; could not return the row to authoring: {text.splitlines()[0]}"
    print(f"authoring: {rid}: promotion failed ({failure[:160]})", file=sys.stderr)
    journal(ctx, {"row": rid, "outcome": "promotion-failed", "recipe": recipe,
                  "error": failure})
    return False, failure


def park_row(ctx: Context, rid: str, detail: str, notes: str, receipt: str,
             streak: int = RETRY_PARK) -> int:
    """Park a row after exhausted retries: a human decision, never a machine-made `ask`.

    Only a director session may open an ask thread (owner directive 2026-12-03), so the machine
    names the failure and the decision in the row's notes and leaves it in the parking lot.
    """
    question = (f"DECISION FOR THE OWNER: {rid} failed authoring {streak} times with the same "
                f"error: {detail}. The mechanical retry ladder is exhausted. Decide the path: "
                f"provide or vendor what the recipe needs, reshape the row, or close it. "
                f"No retry is pending." if streak else
                f"DECISION FOR THE OWNER: {rid} produced an artifact that does not answer the "
                f"row: {detail}. Decide the path: provide the right recipe, reshape the row, or "
                f"close it. No retry is pending.")
    appended = f"{notes} | {question}"[:4000]
    rc, text = mutate(ctx, ["update", "--id", rid, "--state", "parking",
                            "--notes", appended,
                            "--provenance",
                            f"authoring runner: {streak} identical failures; parked {iso()}",
                            "--evidence", receipt])
    print(f"authoring: {rid}: parked after {streak} identical failures ({detail[:160]})")
    journal(ctx, {"row": rid, "outcome": "parked", "error": detail, "streak": streak,
                  "transition": text})
    return rc


def apply(ctx: Context, result: dict, args) -> int:
    task = result["task"]
    rid = str(task["id"])
    outdir: Path = result["outdir"]
    notes = str(task.get("notes") or "")
    recipe = result["recipe"]
    target = recipe and str(ctx.root / recipe)
    rc, error, output = (0, "", "")
    if recipe and Path(target).is_file():
        matched, why = artifact_matches(task, recipe, ctx.root)
        if not matched:
            (outdir / "validate.txt").write_text(why + "\n", encoding="utf-8")
            receipt_rel = str((outdir / "receipt.json").relative_to(ctx.root))
            park_row(ctx, rid, f"artifact mismatch: {why}", notes, receipt_rel, 0)
            return 1
        rc, error, output = validate(ctx, recipe)
        (outdir / "validate.txt").write_text(output, encoding="utf-8")
    elif recipe:
        rc, error = 1, f"the reported recipe does not exist: {recipe}"
    else:
        rc, error = 1, (f"omp exited {result['omp_rc']} and produced no recipe" if result["omp_rc"]
                        else "no recipe was produced (the row names none and none is new)")
    receipt_rel = str((outdir / "receipt.json").relative_to(ctx.root))
    passed = rc == 0
    receipt = {"row": rid, "recipe": recipe, "model": args.model,
               "argv": result["argv"][:-1] + ["<brief>"], "started": result["started"],
               "finished": result["finished"], "omp_rc": result["omp_rc"],
               "validate_rc": rc, "validate_error": error,
               "artifact_sha256": (hashlib.sha256((ctx.root / recipe).read_bytes()).hexdigest()
                                   if recipe and (ctx.root / recipe).is_file() else ""),
               "staged": False, "host": __import__("socket").gethostname()}
    (outdir / "receipt.json").write_text(json.dumps(receipt, indent=1) + "\n", encoding="utf-8")
    if not passed:
        streak, wait, park = record_failure(ctx, rid, error)
        if not park:
            journal(ctx, {"row": rid, "outcome": "retry", "error": error,
                          "streak": streak, "wait_s": int(wait)})
            print(f"authoring: {rid}: retry {streak}/{RETRY_PARK} in {int(wait)}s "
                  f"({error[:120]})")
            return 1
        park_row(ctx, rid, error, notes, receipt_rel, streak)
        return 1
    ok, failure = promote(ctx, task, recipe, receipt_rel)
    if ok:
        clear_retry(ctx, rid)
    return 0 if ok else 1


def try_lock(handle) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def run(ctx: Context, args) -> int:
    if args.supply:
        proc = subprocess.run([sys.executable, "-B", str(ctx.supply_tool),
                               "--repo", str(ctx.root), "--file", str(ctx.register)]
                              + (["--dry-run"] if args.dry_run else []),
                              cwd=str(ctx.root), capture_output=True, text=True)
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        journal(ctx, {"supply_rc": proc.returncode})
    data = load_register(ctx.register)
    rows, skipped = select(data, ctx)
    for rid, owner in skipped:
        if owner.startswith("retry:"):
            print(f"authoring: {rid}: retry window {owner[6:]}s; skipped")
        else:
            print(f"authoring: {rid}: claimed by {owner}; left to its owner")
    if args.dry_run:
        for task in rows:
            print(f"authoring: would author {task['id']} "
                  f"({task.get('node_cost')}, target {task.get('recipe') or 'discovered'})")
        print(f"authoring: {len(rows)} row(s) ready, {len(skipped)} claimed elsewhere; dry run")
        return 0
    if not rows:
        print(f"authoring: nothing to author ({len(skipped)} claimed elsewhere)")
        return 0
    before = recipe_status(ctx)
    failures = 0
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [pool.submit(author_one, ctx, task, before, args) for task in rows]
        for future in as_completed(futures):
            result = future.result()
            failures += 1 if apply(ctx, result, args) else 0
    journal(ctx, {"run": True, "rows": [t["id"] for t in rows], "failures": failures})
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Author + validate the recipe a register row names.")
    parser.add_argument("--repo", default=str(REPO), help=f"registry checkout (default {REPO})")
    parser.add_argument("--file", default=None, help="register (default <repo>/mad-science/queue.json)")
    parser.add_argument("--jobs", type=int, default=2, help="concurrent omp turns (default 2)")
    parser.add_argument("--row-timeout", type=float, default=900.0,
                        help="seconds one omp turn may take (default 900)")
    parser.add_argument("--model", default="@task", help="omp model role (default @task)")
    parser.add_argument("--supply", action="store_true",
                        help="run tools/supply-watch.py first, so backlogged work is promoted")
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be authored; take no lock, run no model")
    args = parser.parse_args(argv)
    root = Path(args.repo).expanduser()
    ctx = Context(root, Path(args.file).expanduser() if args.file
                  else root / "mad-science" / "queue.json")
    try:
        if not ctx.queue_tool.is_file():
            raise RunnerError(f"{ctx.queue_tool} is missing: not a registry checkout")
        if args.dry_run:
            return run(ctx, args)
        ctx.lock.parent.mkdir(parents=True, exist_ok=True)
        with open(ctx.lock, "a+", encoding="utf-8") as handle:
            if not try_lock(handle):
                print("authoring: another runner holds the lock; skipped")
                return 0
            return run(ctx, args)
    except RunnerError as exc:
        print(f"authoring: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
