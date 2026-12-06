#!/usr/bin/env python3
"""The registry's task queue: weigh tasks, compute what they block, order the queue.

Why this exists.  Owner policy (2026-10-26, verbatim; answered in `mad-science/GUIDANCE.md` §2/§4,
file since trimmed — the dated decisions live in `mad-science/TODO.md` §"Retry queue — window 4"):

    The amount of time something takes should only determine its position in the queue --
    heavier tasks (more time) sink lower in the queue.  Lighter tasks (less time) float to
    the top.  A task's weight is reduced by a value equal to the weight of tasks it blocks.
    This means that if a queue is 48 hours deep, a task that takes 24 hours at the bottom of
    the queue would be pushed to the top of the queue if it is blocking 24 hours worth of
    other tasks.

and, the standing override:

    DeepSeek-V4.1-Flash-1017 is our primary model at this time, with GLM-5.3 and GLM-5.3-Flash
    as our secondary models of interest.  Always prioritize unblocking and running items
    related to those models until told to do otherwise.

The protocol (schema, weight arithmetic, session protocol, the TODO.md relationship) is
`mad-science/QUEUE.md`; the queue data is `mad-science/queue.json` (tracked, JSON, human-diffable).

Weight.  ``weight = estimate_h - sum(estimate_h of every task this task transitively blocks)``.
Transitive on purpose: unblocking a task unblocks the whole chain behind it, so the credit is
the chain's total time, not just the direct dependents' (worked example in QUEUE.md).  Sort
ascending — lighter floats to the top — with tiering applied first: a task's `model` tag is
matched against `priority_models` (case-insensitive; a tier entry may be a string or a list of
equivalent tags, so `dsv4.1-1017` and `deepseek-v4.1-flash-1017` share tier 0); unmatched or
empty models fall to a trailing tier.  Within a tier, weight ascending, id ascending as the
deterministic tie-break.  `done` tasks drop out of the ordering entirely.

Everything fails closed: a cycle in `blocks`, a dangling id, a missing or non-numeric estimate,
a bad state, or an out-of-sync `blocked_by` mirror exits non-zero with the offending id — no
silent defaults anywhere.  The state flow is
`backlogged -> researching -> authoring -> queued -> scheduled -> running -> done`, with `blocked`
and `ask` as side states: each transition's required fields are checked by `update`, each state's
invariants by `validate`, so a row cannot claim work without a claim, a window, or a job id.  A
*bootable* row (the optional `recipe`/`tp`/`env` fields a scheduler reads) is held to the same
rule: the recipe must be a tracked `recipes/<lane>/<arm>.yaml` in the register's checkout, `tp`
must be 1/2/4 and agree with `node_cost`, and `env` must be an object of strings.  A row without
those fields is authoring, docs or analysis work and no scheduler may boot it.

Stdlib only.  Usage:

    uv run python -B tools/task-queue.py queue                 # the ordered queue
    uv run python -B tools/task-queue.py queue --json          # same ordering, for a scheduler
    uv run python -B tools/task-queue.py add --id X --title "..." --estimate-h 2 \
        --blocks A,B --model dsv4.1-1017 --node-cost quartet --provenance "TODO.md §ds4"
    uv run python -B tools/task-queue.py add --id IDEA --title "..." --state backlogged
    uv run python -B tools/task-queue.py add --id Y --title "..." --estimate-h 3 \
        --node-cost pair --recipe recipes/3d/zz-arm.yaml --tp 2 --env ARM_OPTS=--tag=d4
    uv run python -B tools/task-queue.py update --id X --state running \
        --claimed-by <session> --job-id <sparkrun task id>       # claim: stamps claimed_at
    uv run python -B tools/task-queue.py done --id X --evidence <dir|sha|file:line>
    uv run python -B tools/task-queue.py done --id X --evidence "retired: <why>"
    uv run python -B tools/task-queue.py block --id X          # manual external block (state flip)
    uv run python -B tools/task-queue.py unblock --id X        # back to queued
    uv run python -B tools/task-queue.py weight --id X         # one task's arithmetic
    uv run python -B tools/task-queue.py render                # markdown table for TODO/STATUS
    uv run python -B tools/task-queue.py render --board        # the STATUS.md `## Work queue` table
    uv run python -B tools/task-queue.py render --board --stale # ids whose summary is missing/stale
    uv run python -B tools/task-queue.py summarize --id X --summary "one sentence"  # or --summary -
    uv run python -B tools/task-queue.py graph                 # fenced mermaid: the connected rows
    #   only rows taking part in an edge; `--all` draws every open row
    uv run python -B tools/task-queue.py orphans               # TODO items with no live queue row
    uv run python -B tools/task-queue.py lint [FILE ...]       # markdown that will not render (default: the board)
    uv run python -B tools/task-queue.py lint --jobs <census>  # running rows vs live containers
    uv run python -B tools/task-queue.py publish < new-board   # write the board unless the one on disk is newer
    # `--expect-sha <hex>`: refuse when the disk board moved since the composition read it
    # (an in-place peer edit keeps the title, so the stamp comparison cannot see it)

Since 2026-11-03 the queue is the register and `mad-science/TODO.md` is a frozen archive
(`mad-science/QUEUE.md` §"Relationship to TODO.md").  `render --board` is what a board tick
copies, so the work queue is derived rather than re-typed, and `orphans` is the archive's fail-closed
half: it reads the `<!-- archive-frozen: <sha> -->` marker and reports only open items *added since*
that commit, so an item cannot quietly live in the archive instead of the register (a count bound was
rejected — removing one grandfathered item while adding another would net out).  `questions` prints
the open owner questions: the register's `ask` rows, with what each one blocks.

Exit codes: 0 ok, 1 data/validation error (message on stderr), 2 usage error (argparse).
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_QUEUE = Path("mad-science/queue.json")
DEFAULT_BOARD = Path("mad-science/STATUS.md")
STATES = ("backlogged", "researching", "authoring", "queued", "scheduled", "running",
          "blocked", "ask", "parking", "done")
#: The preparation phase is visible: `backlogged` is the idea bucket (unowned, may be sparse),
#: `researching` is an owner gathering the evidence to scope the row, `authoring` is an owner
#: writing the artifact and its receipt. `queued` is prepared and unowned; `scheduled` is a
#: dispatcher's assignment; `running` is a worker's claim on a literal job. `ask` is a question,
#: not work: a root row (no blockers) naming an owner input, with the waiting rows `blocked` on it.
#: `blocked` is the only state that carries *live* blockers (owner directive 2026-11-22).
ADD_STATES = ("backlogged", "queued", "ask")
#: The states where someone is doing the work: a claim (`claimed_by`/`claimed_at`) is legal there
#: and nowhere else, so a stale one cannot make a scheduler skip its own row.
CLAIM_STATES = ("researching", "authoring", "running")
#: The states a scheduler can launch: only here must a `recipe` resolve to a tracked file. On a
#: terminal row the `recipe` is history, so a retired lane's path must not fail the whole register.
BOOTABLE_STATES = ("queued", "scheduled", "running")
#: The next action each open state is waiting for; the board's status column carries it.
NEXT_ACTION = {"backlogged": "own", "researching": "evidence", "authoring": "artifact",
               "queued": "rank", "scheduled": "start", "running": "receipt",
               "blocked": "blocker", "ask": "answer", "parking": "human"}
#: Legal state transitions. `blocked` is reachable from every pre-running state (a hold is not a
#: phase), and `done` from every pre-running state by retirement (`retired:` evidence). A
#: same-state update is not a transition; `done` is terminal and the push gate enforces it.
TRANSITIONS = {
    "backlogged": ("researching", "authoring", "queued", "blocked", "parking", "done"),
    "researching": ("backlogged", "authoring", "queued", "blocked", "parking", "done"),
    "authoring": ("researching", "queued", "blocked", "parking", "done"),
    # `queued -> authoring`: a row that turns out not to be bootable returns to preparation. The
    # arrow is one-way on purpose: `scheduled`/`running` are assignments on real hosts, and only
    # `repair` may reopen those (a scheduler must never silently drop a live claim).
    "queued": ("scheduled", "running", "authoring", "blocked", "parking", "done"),
    "scheduled": ("queued", "running", "blocked", "parking", "done"),
    "running": ("done", "queued", "blocked", "researching", "authoring", "parking"),
    "blocked": ("queued", "researching", "authoring", "parking"),
    "ask": ("done", "parking"),
    # Parking is owner-only (owner directive 2026-12-03): a machine asks the owner first, and
    # `update --state parking` requires `--owner-approved <ref>` to record that permission.
    "parking": ("backlogged", "blocked"),
    "done": (),
}
#: A researching/authoring claim older than this is preparation that is not happening (`lint`).
PREP_STALE_H = 24
#: A census read younger than this cannot fail a launch: a fresh claim's job id may still be
#: upgrading from the scheduler's pre-boot run id to the launcher's literal task id.
JOB_GRACE_MIN = 10
#: The launcher's container name -> task id, mirrored from `autofactory/autofactory/fleet.py`:
#: `sparkrun_<task>_solo` for TP=1, `sparkrun_<task>_node_<n>` for a multi-rank launch.
TASK_ID_RE = re.compile(r"^sparkrun_(?P<task>[A-Za-z0-9][A-Za-z0-9_.-]*)_(?:solo|node_\d+)$")
NODE_COSTS = ("", "single", "pair", "quartet")
REQUIRED_STR = ("id", "title", "model", "node_cost", "notes", "provenance")
#: Every field a row must keep. `update --unset` refuses these by name: a repair may clear an
#: optional key (a retired `recipe`, a stale `evidence`), never hollow out the row.
REQUIRED_FIELDS = ("id", "title", "estimate_h", "state", "node_cost", "model", "notes",
                   "provenance", "blocks", "blocked_by")
#: The optional machine-runnable fields: a row that names a recipe and its node count can be
#: launched by a scheduler (autofactory reads `queue --json`); a row without them is authoring,
#: docs or analysis work that no scheduler may boot. Present means all of `recipe`/`tp`
#: (`env` defaults to empty), and `tp` must agree with `node_cost`.
COST_NODES = {"single": 1, "pair": 2, "quartet": 4}
TP_VALUES = (1, 2, 4)
#: A row summary is the board cell, so it is one short sentence, not prose.
SUMMARY_MAX = 240
#: Unit separator: cannot occur in JSON string data, so the three fields cannot run together.
SUMMARY_SEP = "\x1f"
#: `load` stamps the bytes it read here; `_save` compares it with the file before replacing it.
SNAPSHOT = "_loaded_sha256"
#: Named in a stale-write refusal: with a syncthing-shared tree, "which host read this" is the clue.
HOST = socket.gethostname()


class QueueError(Exception):
    """A fail-closed queue-data defect; the message names the offending task."""

    exit_code = 1


class PeerWriteInFlight(QueueError):
    """A peer wrote the board between this publisher's read and its write: merge, don't regenerate."""

    exit_code = 3


# ---------------------------------------------------------------- loading / validation

def load(path: Path) -> dict:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise QueueError(f"queue file not found: {path}") from None
    except OSError as exc:
        raise QueueError(f"queue file cannot be read: {path}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise QueueError(f"queue file is not valid JSON: {path}: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise QueueError(f"{path}: top level must be an object with a 'tasks' list")
    if not isinstance(data.get("priority_models"), list):
        raise QueueError(f"{path}: 'priority_models' must be a list of tiers")
    # The bytes this command read, so `_save` can refuse to replace a register a peer rewrote since.
    data[SNAPSHOT] = hashlib.sha256(raw).hexdigest()
    return data


def _tiers(priority_models: list) -> list[frozenset[str]]:
    tiers = []
    for i, entry in enumerate(priority_models):
        tags = entry if isinstance(entry, list) else [entry]
        if not tags or not all(isinstance(t, str) and t.strip() for t in tags):
            raise QueueError(f"priority_models[{i}] must be a tag string or a non-empty list of them")
        tiers.append(frozenset(t.strip().lower() for t in tags))
    return tiers


def tier_index(model: str, tiers: list[frozenset[str]]) -> int:
    tag = model.strip().lower()
    for i, tier in enumerate(tiers):
        if tag in tier:
            return i
    return len(tiers)


def derived_blocked_by(tasks: list[dict]) -> dict[str, set[str]]:
    """Structural mirror: id -> every task whose `blocks` names it, regardless of state."""
    mirror: dict[str, set[str]] = {}
    for task in tasks:
        for target in task["blocks"]:
            mirror.setdefault(target, set()).add(task["id"])
    return mirror


def parse_env(pairs: list[str]) -> dict[str, str]:
    """`["KEY=VALUE", ...]` -> object. A pair without `=` is a usage defect, never a silent drop."""
    out: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise QueueError(f"--env expects KEY=VALUE, got {pair!r}")
        out[key.strip()] = value
    return out


def parse_hosts(value: str) -> list[str]:
    """`"node-a,node-b"` -> host list. Empty entries are a usage defect, never a silent drop.

    The entries must be spelled exactly as the director's `--hosts`, so this tool never normalises
    them: an exclusion that does not match is a silent no-op, which is worse than a refusal.
    """
    hosts = [host.strip() for host in value.split(",")]
    if not hosts or any(not host for host in hosts):
        raise QueueError(f"--exclude-hosts expects comma-separated hosts, got {value!r}")
    return hosts


def tracked_recipes(root: Path) -> set[str]:
    """Every tracked path under `recipes/` in the checkout at `root`."""
    proc = subprocess.run(["git", "-C", str(root), "ls-files", "--", "recipes"],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise QueueError(f"{root}: not a git checkout — a 'recipe' field must resolve to a tracked file")
    return set(proc.stdout.splitlines())


#: The closed schema (`mad-science/REGISTER-DESIGN.md` §2): every key a row may carry. A key
#: outside these sets is a validation error — no silent tolerance, no legacy shape.
BASE_KEYS = ("id", "title", "estimate_h", "state", "node_cost", "model", "notes", "provenance",
             "blocks", "blocked_by")
UNIVERSAL_OPTIONAL = ("memory_risky", "exclude_hosts", "summary", "summary_src", "summary_at",
                      "evidence", "artifact", "recipe", "tp", "env",
                      "claimed_by", "claimed_at", "scheduled_by", "scheduled_at", "window",
                      "job_id", "thread")
#: Fields each state permits beyond the base set and the checkpoint fields (memory_risky,
#: exclude_hosts, summary*). Claim, window and job fields are listed so the table is the single
#: source of truth; their presence is additionally bound to the states that own them.
STATE_PERMITS = {
    "backlogged": set(),
    "researching": {"recipe", "tp", "env", "evidence", "artifact"},
    "authoring": {"recipe", "tp", "env", "evidence", "artifact"},
    "queued": {"recipe", "tp", "env", "evidence", "artifact"},
    "scheduled": {"recipe", "tp", "env", "evidence", "artifact",
                  "scheduled_by", "scheduled_at", "window"},
    "running": {"recipe", "tp", "env", "evidence", "artifact",
                "claimed_by", "claimed_at", "job_id"},
    "blocked": {"recipe", "tp", "env", "evidence", "artifact"},
    "ask": {"evidence", "thread"},
    "parking": {"evidence"},
    "done": {"recipe", "tp", "env", "evidence", "artifact", "job_id", "thread"},
}
#: `tp` -> `node_cost`, the reverse of COST_NODES, for repair.
TP_COST = {nodes: cost for cost, nodes in COST_NODES.items() if cost}
#: The fields that may carry a non-empty value in a state, for the forbidden-field sweep.
CHECKPOINT_KEYS = ("memory_risky", "exclude_hosts", "summary", "summary_src", "summary_at")


def present(task: dict, field: str) -> bool:
    """A field is present when it carries information: "" / {} / None are the writer's absent."""
    value = task.get(field)
    if field == "env":
        return value is not None and value != {}
    if field in ("tp", "memory_risky"):
        return value is not None
    return isinstance(value, str) and bool(value.strip())


def _claim(task: dict) -> bool:
    return present(task, "claimed_by") and present(task, "claimed_at")


def _window(task: dict) -> bool:
    return (present(task, "scheduled_by") and present(task, "scheduled_at")
            and present(task, "window"))


def _tracked(ctx: dict, path: Path | None) -> set[str] | None:
    """Tracked recipes in the register's checkout, or None when it is not a worktree."""
    if "tracked" not in ctx:
        try:
            ctx["root"] = repo_root(path if path is not None else Path(__file__).resolve())
            ctx["tracked"] = tracked_recipes(ctx["root"])
        except QueueError:
            ctx["root"] = ctx["tracked"] = None
    return ctx["tracked"]


def _resolves(task: dict, ctx: dict, path: Path | None) -> bool | None:
    """True when the row's recipe is a tracked, present `recipes/**.yaml`; None when unknowable."""
    recipe = task.get("recipe")
    if not isinstance(recipe, str) or not recipe.startswith("recipes/") \
            or not recipe.endswith(".yaml") or task.get("tp") not in TP_VALUES:
        return False
    tracked = _tracked(ctx, path)
    if tracked is None:
        return None
    return recipe in tracked and (ctx["root"] / recipe).is_file()


def _bootable_defects(task: dict, label: str, ctx: dict, path: Path | None) -> list[str]:
    """The machine-runnable field rules, per state (`REGISTER-DESIGN.md` §3 rule 4/5/6)."""
    out: list[str] = []
    state = task.get("state")
    if state == "done":
        return out   # the archive of record: never held to a live state's requirements
    recipe = task.get("recipe") if present(task, "recipe") else None
    tp, env = task.get("tp"), task.get("env") if present(task, "env") else None
    has_any = recipe is not None or tp is not None or env is not None
    if not has_any:
        if state in BOOTABLE_STATES:
            out.append(f"{label}: {state} requires a bootable recipe; move it to authoring")
        return out
    if recipe is None:
        return [f"{label}: 'tp'/'env' without 'recipe' — a bootable row names the recipe it launches"]
    if tp is None:
        return [f"{label}: 'recipe' without 'tp' — the scheduler will not guess a node count"]
    if not isinstance(recipe, str) or not recipe.startswith("recipes/") or not recipe.endswith(".yaml"):
        return [f"{label}: 'recipe' must be a `recipes/<lane>/<arm>.yaml` path relative to the "
                f"repo root, got {recipe!r}"]
    if isinstance(tp, bool) or tp not in TP_VALUES:
        return [f"{label}: 'tp' must be one of {TP_VALUES}, got {tp!r}"]
    nodes = COST_NODES.get(task.get("node_cost"))
    if nodes != tp:
        out.append(f"{label}: tp={tp} disagrees with node_cost={task.get('node_cost')!r} "
                   f"({nodes or 'no'} node(s))")
    if env is not None and (not isinstance(env, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in env.items())):
        out.append(f"{label}: 'env' must be an object of string values, got {env!r}")
    if out:
        return out
    resolvable = _resolves(task, ctx, path)
    if state in BOOTABLE_STATES:
        if resolvable is None:
            where = path if path is not None else Path(__file__).resolve()
            out.append(f"{label}: cannot resolve recipes in {where} — the register is not a "
                       f"git worktree")
        elif not resolvable:
            tracked = _tracked(ctx, path) or set()
            if recipe in tracked:
                out.append(f"{label}: recipe {recipe} is tracked but not in the worktree")
            else:
                out.append(f"{label}: recipe {recipe} is not a tracked file under {ctx['root']}")
    return out


def _forbidden_message(label: str, field: str, state: str) -> str:
    """The specific refusal for a field the state does not permit (kept stable for callers)."""
    if field in ("claimed_by", "claimed_at"):
        return (f"{label}: a claim exists only on a {'/'.join(CLAIM_STATES)} row; "
                f"state={state!r} still carries claimed_by/claimed_at — rerun update")
    if field in ("scheduled_by", "scheduled_at"):
        return (f"{label}: scheduled_by/scheduled_at exist only on a scheduled row; "
                f"state={state!r} still carries them — rerun update")
    if field == "window":
        return f"{label}: 'window' exists only on a scheduled row; state={state!r} still carries it — rerun update"
    if field == "job_id":
        return (f"{label}: 'job_id' exists only on a running (or historical done) row; "
                f"state={state!r} still carries it — rerun update")
    if field == "thread":
        return (f"{label}: 'thread' exists only on an `ask` row (and its `done` history); "
                f"state={state!r} still carries it — rerun update")
    if field in ("recipe", "tp", "env") and state == "backlogged":
        return (f"{label}: a backlogged row is unowned and unscoped — it cannot carry "
                f"recipe/tp/env; scope it and move it to `queued`")
    if field in ("recipe", "tp", "env") and state == "ask":
        return f"{label}: an `ask` row is a question, not work — it cannot carry recipe/tp/env"
    return (f"{label}: '{field}' is not allowed on a {state} row — the register schema declares "
            f"one field set per state (mad-science/REGISTER-DESIGN.md §2)")


def _row_defects(task, where: str, seen: set[str], ctx: dict,
                 path: Path | None) -> list[tuple[str, str]]:
    """Every defect of one row, as `(label, reason)`; never raises on row data."""
    out: list[tuple[str, str]] = []
    if not isinstance(task, dict):
        return [(where, "not an object")]
    tid = task.get("id")
    label = tid if isinstance(tid, str) and tid.strip() else where
    if not isinstance(tid, str) or not tid.strip():
        out.append((label, "'id' must be a non-empty string"))
    elif tid in seen:
        out.append((label, "duplicate id"))
    if isinstance(tid, str):
        seen.add(tid)
    for field in ("title", "model", "node_cost", "notes", "provenance"):
        if not isinstance(task.get(field), str):
            out.append((label, f"'{field}' must be a string"))
        elif field == "title" and not task[field].strip():
            out.append((label, "'title' must be a non-empty string"))
    est = task.get("estimate_h")
    if est is None:
        out.append((label, "'estimate_h' is missing — every task states its cost"))
    elif isinstance(est, bool) or not isinstance(est, (int, float)):
        out.append((label, f"'estimate_h' must be a number, got {est!r}"))
    elif est < 0:
        out.append((label, f"'estimate_h' must be >= 0, got {est}"))
    state = task.get("state")
    if state not in STATES:
        out.append((label, f"'state' must be one of {STATES}, got {state!r}"))
        return out
    if isinstance(est, (int, float)) and not isinstance(est, bool):
        if est == 0 and state not in ("backlogged", "done", "parking"):
            out.append((label, "'estimate_h' must be > 0 outside `backlogged` — a row being "
                               "prepared, run or retired states its cost"))
    if task.get("node_cost") not in NODE_COSTS:
        out.append((label, f"'node_cost' must be one of {NODE_COSTS}, got {task.get('node_cost')!r}"))
    risky = task.get("memory_risky")
    if risky is not None and not isinstance(risky, bool):
        out.append((label, f"'memory_risky' must be true or false when present, got {risky!r}"))
    excluded = task.get("exclude_hosts")
    if excluded is not None and (not isinstance(excluded, list) or not all(
            isinstance(host, str) and host.strip() for host in excluded)):
        out.append((label, f"'exclude_hosts' must be a list of host strings when present, "
                           f"got {excluded!r}"))
    evidence = task.get("evidence")
    if evidence is not None and not isinstance(evidence, str):
        out.append((label, "'evidence' must be a receipt path (string) when present"))
    for field in ("artifact", "window", "job_id"):
        value = task.get(field)
        if value is not None and not isinstance(value, str):
            out.append((label, f"'{field}' must be a non-empty string when present"))
    summary = task.get("summary")
    if summary is not None:
        if not isinstance(summary, str) or not summary.strip():
            out.append((label, "'summary' must be a non-empty string when present"))
        elif len(summary) > SUMMARY_MAX:
            out.append((label, f"'summary' must be at most {SUMMARY_MAX} chars, got {len(summary)}"))
    src, at = task.get("summary_src"), task.get("summary_at")
    if (src is None) != (at is None):
        out.append((label, "'summary_src' and 'summary_at' are written together"))
    if src is not None and (not isinstance(src, str) or not re.fullmatch(r"[0-9a-f]{64}", src)):
        out.append((label, f"'summary_src' must be a sha256 hex digest, got {src!r}"))
    if at is not None and (not isinstance(at, str) or not at.strip()):
        out.append((label, "'summary_at' must be an ISO-8601 UTC timestamp"))
    if summary is not None and src is None:
        out.append((label, f"a 'summary' without 'summary_src' never invalidates — "
                           f"write it with `summarize --id {label} --summary …`"))
    for field in ("blocks", "blocked_by"):
        value = task.get(field)
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            out.append((label, f"'{field}' must be a list of task ids"))
    # Closed schema: an unknown key, or a key this state does not permit, is a defect.
    for field in task:
        if field not in BASE_KEYS and field not in UNIVERSAL_OPTIONAL:
            out.append((label, f"unknown field {field!r} — the register schema has no such key; "
                               f"remove it (mad-science/REGISTER-DESIGN.md §2)"))
    for field in ("recipe", "tp", "env", "evidence", "artifact", "thread"):
        if present(task, field) and field not in STATE_PERMITS[state]:
            out.append((label, _forbidden_message(label, field, state)))
    if (present(task, "claimed_by") or present(task, "claimed_at")) and state not in CLAIM_STATES:
        out.append((label, _forbidden_message(label, "claimed_by", state)))
    if state in CLAIM_STATES and not _claim(task):
        out.append((label, f"a {state} row records its owner — set it with "
                           f"`update --state {state} --claimed-by <session>`"))
    if state in ("researching", "authoring") and not str(task.get("notes") or "").strip():
        out.append((label, f"a {state} row states what is being worked — set 'notes'"))
    if state == "scheduled":
        if not (present(task, "scheduled_by") and present(task, "scheduled_at")):
            out.append((label, "a scheduled row records its dispatcher — set it with "
                               "`update --state scheduled --scheduled-by <dispatcher>`"))
        if not present(task, "window"):
            out.append((label, "a scheduled row names its window — set it with "
                               "`update --state scheduled --scheduled-by <dispatcher> "
                               "--window <name>`"))
    elif present(task, "scheduled_by") or present(task, "scheduled_at"):
        out.append((label, _forbidden_message(label, "scheduled_by", state)))
    if state != "scheduled" and present(task, "window"):
        out.append((label, _forbidden_message(label, "window", state)))
    job_id = task.get("job_id")
    if state not in ("running", "done") and job_id is not None:
        out.append((label, _forbidden_message(label, "job_id", state)))
    if state == "running" and not present(task, "job_id"):
        out.append((label, "a running row names the literal job — set it with "
                           "`update --state running --claimed-by <session> --job-id <task id>`"))
    if state == "done" and job_id is not None and not str(evidence or "").strip():
        out.append((label, "a done row that carries a job_id carries its evidence too"))
    if state == "queued" and not str(task.get("provenance") or "").strip():
        out.append((label, "a queued row names where it came from — set 'provenance'"))
    if state == "blocked" and not task.get("blocked_by"):
        out.append((label, "a blocked row must name what blocks it — link the task that is "
                           "the work, or create an `ask` row for the owner input and link it"))
    if state == "ask" and task.get("blocked_by"):
        out.append((label, f"an `ask` row is a root — it names an owner question, never "
                           f"a blocker (blocked_by={task['blocked_by']})"))
    if state == "parking":
        if not str(task.get("notes") or "").strip():
            out.append((label, "a parking row names the human action needed — set 'notes'"))
        if not str(task.get("provenance") or "").strip():
            out.append((label, "a parking row says who parked it and why — set 'provenance'"))
    thread = task.get("thread")
    if thread is not None and (not isinstance(thread, str) or not re.fullmatch(r"t[0-9]+", thread)):
        out.append((label, f"'thread' must be a board thread id like 't150', got {thread!r}"))
    boot = _bootable_defects(task, label, ctx, path)
    if state in ("queued", "scheduled") and not str(task.get("evidence") or "").strip():
        boot.append(f"{label}: a {state} row carries the validation receipt — set 'evidence' "
                    f"(the authoring gate's `sparkrun recipe validate` output)")
    out.extend((label, msg[len(label) + 2:] if msg.startswith(f"{label}: ") else msg)
               for msg in boot)
    return [(lbl, msg[len(lbl) + 2:] if msg.startswith(f"{lbl}: ") else msg)
            for lbl, msg in out]


def defects(data: dict, path: Path | None = None) -> list[tuple[str, str]]:
    """Every schema violation in the register, as `(row label, reason)` (`audit` prints these)."""
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        return [("-", "top level must be an object with a 'tasks' list")]
    if not isinstance(data.get("priority_models"), list):
        return [("-", "'priority_models' must be a list of tiers")]
    ctx: dict = {}
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for i, task in enumerate(tasks):
        out.extend(_row_defects(task, f"tasks[{i}]", seen, ctx, path))
    rows = [t for t in tasks if isinstance(t, dict)]
    known = {t.get("id") for t in rows}
    for task in rows:
        for field in ("blocks", "blocked_by"):
            value = task.get(field)
            if not isinstance(value, list):
                continue
            for ref in value:
                if ref not in known:
                    out.append((str(task.get("id")), f"'{field}' references unknown id {ref!r} "
                                                     f"(dangling ref)"))
    by_id = {t.get("id"): t for t in rows if isinstance(t.get("id"), str)}
    mirror = derived_blocked_by([t for t in rows
                                 if isinstance(t.get("blocks"), list)
                                 and all(isinstance(x, str) for x in t["blocks"])])
    for task in rows:
        stored = task.get("blocked_by")
        if not isinstance(stored, list):
            continue
        if set(stored) != mirror.get(task.get("id"), set()):
            out.append((str(task.get("id")),
                        f"stored 'blocked_by' {sorted(stored)} does not match the derived "
                        f"mirror {sorted(mirror.get(task.get('id'), set()))} — rerun update"))
    # Cycle detection over the `blocks` edges: a cycle has no well-defined weight ordering.
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {tid: WHITE for tid in by_id}
    edges = {tid: [ref for ref in by_id[tid].get("blocks") or [] if ref in by_id]
             for tid in by_id}

    def visit(node: str, stack: list[str]) -> list[str] | None:
        color[node] = GRAY
        stack.append(node)
        for ref in edges[node]:
            if color[ref] == GRAY:
                return stack[stack.index(ref):] + [ref]
            if color[ref] == WHITE:
                found = visit(ref, stack)
                if found:
                    return found
        stack.pop()
        color[node] = BLACK
        return None

    for tid in list(by_id):
        if color.get(tid) == WHITE:
            cycle = visit(tid, [])
            if cycle:
                out.append((str(cycle[0]), f"cycle in 'blocks': {' -> '.join(cycle)}"))
                break
    if "questions" in data:
        out.append(("-", "'questions' was retired 2026-11-22: an owner question is an `ask` row "
                         "now (`add --state ask`, the waiting rows `blocked` on it). Remove the "
                         "key and create the rows; `task-queue.py questions` reads them"))
    return out


def validate(data: dict, path: Path | None = None) -> list[dict]:
    """Fail closed with the first defect, naming the task; `defects` lists them all."""
    found = defects(data, path)
    if found:
        label, reason = found[0]
        raise QueueError(f"{label}: {reason}")
    return data["tasks"]


# ---------------------------------------------------------------- weight / ordering

def blocked_set(task_id: str, edges: dict[str, list[str]], done: set[str]) -> set[str]:
    """Every still-open task reachable from task_id through `blocks` edges (task_id excluded).

    A `done` task no longer blocks, so traversal stops there: its dependents are unblocked and
    neither the done task's estimate nor anything behind it counts as blocking credit.
    """
    seen: set[str] = set()
    frontier = list(edges[task_id])
    while frontier:
        node = frontier.pop()
        if node in seen or node in done:
            continue
        seen.add(node)
        frontier.extend(edges[node])
    return seen


def compute_weight(task: dict, tasks: list[dict]) -> tuple[float, dict[str, float]]:
    edges = {t["id"]: t["blocks"] for t in tasks}
    estimates = {t["id"]: t["estimate_h"] for t in tasks}
    done = {t["id"] for t in tasks if t["state"] == "done"}
    blocked = blocked_set(task["id"], edges, done)
    total = sum(estimates[b] for b in blocked)
    return task["estimate_h"] - total, {b: estimates[b] for b in sorted(blocked)}


def ordering(data: dict, path: Path | None = None) -> list[dict]:
    tasks = validate(data, path)
    tiers = _tiers(data["priority_models"])
    rows = []
    for task in tasks:
        # `done` is history, `backlogged` has no scoped cost yet, and `parking` is a human
        # queue: none takes a weight slot, and a scheduler never sees the last one.
        if task["state"] in ("done", "backlogged", "parking"):
            continue
        weight, _ = compute_weight(task, tasks)
        rows.append((tier_index(task["model"], tiers), weight, task["id"], task))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    return [r[3] for r in rows]


def tolerant_ordering(data: dict, path: Path | None = None) -> tuple[list[dict], list[dict]]:
    """(ordered runnable rows, skipped rows with reasons) for the scheduler's read.

    `audit` is the strict whole-register check; this is the scheduler's read: one defective row is
    named in `skipped` and the rest is ordered, so a single bad recipe can never wedge the fleet
    (owner directive 2026-12-03). A good row whose `blocks` names a skipped row keeps the edge out
    of the weight walk but keeps `blocked_by`, so the scheduler still sees the hold.
    """
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        raise QueueError(f"{path or DEFAULT_QUEUE}: top level must be an object with a 'tasks' list")
    ctx: dict = {}
    good: list[dict] = []
    skipped: list[dict] = []
    for index, task in enumerate(tasks):
        if not isinstance(task, dict) or not isinstance(task.get("id"), str) \
                or not task["id"].strip():
            skipped.append({"id": f"tasks[{index}]",
                            "reason": "not an object with a non-empty id"})
            continue
        reasons = [reason for _label, reason in
                   _row_defects(task, str(task["id"]), set(), ctx, path)]
        if reasons:
            skipped.append({"id": str(task["id"]), "reason": "; ".join(reasons)})
            continue
        good.append(task)
    known = {str(task.get("id")) for task in good}
    clean: list[dict] = []
    for task in good:
        row = dict(task)
        row["blocks"] = [ref for ref in row.get("blocks") or [] if ref in known]
        clean.append(row)
    tiers = _tiers(data["priority_models"])
    ordered = []
    for task in clean:
        # `done` is history, `backlogged` has no scoped cost yet, and `parking` is a human
        # queue: none takes a weight slot, and a scheduler never sees the last one.
        if task["state"] in ("done", "backlogged", "parking"):
            continue
        weight, _ = compute_weight(task, clean)
        ordered.append((tier_index(task["model"], tiers), weight, task["id"], task))
    ordered.sort(key=lambda row: (row[0], row[1], row[2]))
    return [row[3] for row in ordered], skipped


# ---------------------------------------------------------------- commands

def _save(path: Path, data: dict, tasks: list[dict], *, row: str = "") -> None:
    """Write the register atomically: compare-and-swap, then tmp file, then `os.replace`.

    This file is syncthing-shared with a live second writer, and a torn write here does NOT read as
    corruption -- JSON stays syntactically valid while task rows silently vanish, which is the one
    failure mode nobody notices. `write_text` truncates first, so a sync in that window publishes a
    half file; rename is atomic on the same filesystem, so a reader (or syncthing) sees either the old
    register or the new one.

    Atomic replace is not enough with a second writer: a command that read the register and then spent
    time on a ladder of `update` calls would replace the whole file from its stale snapshot, taking a
    peer's new row or claim with it (measured 2026-11-11: three machine-runnable fields reverted this
    way). So the bytes `load` read are compared with the file immediately before the replace; any
    difference is a peer write and this writer loses loudly, with nothing written.
    """
    snapshot = data.pop(SNAPSHOT, None)
    if snapshot is None:
        # Only a caller that never loaded the file: refuse rather than write without a comparison, so
        # the CAS cannot be skipped by accident (an internal misuse, not a queue-data defect).
        raise QueueError(f"{row or path}: refusing to save without the snapshot load() took")
    try:
        current = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise QueueError(f"{row or path}: cannot re-read {path} to check for a peer write: {exc}") from exc
    if current != snapshot:
        raise QueueError(
            f"{row}: {path} changed on disk since this command read it on {HOST} -- a peer wrote "
            "the register; nothing written. Re-read it and rerun; the peer's rows and claims are "
            "intact."
        )
    data["tasks"] = tasks
    body = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(body, encoding="utf-8")
        try:
            os.chmod(tmp, path.stat().st_mode & 0o777)  # keep the register's mode
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _find(tasks: list[dict], task_id: str) -> dict:
    for t in tasks:
        if t["id"] == task_id:
            return t
    raise QueueError(f"{task_id}: no such task")


# ---------------------------------------------------------------- row summaries

def summary_source(task: dict) -> str:
    """sha256 over the fields a summary narrates: `notes`, `evidence`, in that order.

    These are the row's substantive changes (a new finding, a receipt). State is deliberately not
    hashed: the board renders it in its own status column, so a transition must not invalidate the
    prose cell. Title, node_cost and blocked_by render into their own columns, and
    estimate_h/model/provenance never appear in the cell, so editing them must not invalidate the
    summary either. UTF-8, `\\x1f`-joined.
    """
    body = SUMMARY_SEP.join(str(task.get(key) or "") for key in ("notes", "evidence"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def summary_fresh(task: dict) -> bool:
    """True when the row's summary still describes its current state/notes/evidence."""
    return (isinstance(task.get("summary"), str) and bool(task["summary"])
            and task.get("summary_src") == summary_source(task))


def _set_summary(task: dict, text: str) -> None:
    """Store one line of summary plus the source hash that invalidates it; never trust the caller."""
    text = " ".join(text.split())
    if not text:
        raise QueueError(f"{task['id']}: a summary must not be empty")
    if len(text) > SUMMARY_MAX:
        raise QueueError(f"{task['id']}: a summary must be at most {SUMMARY_MAX} chars, "
                         f"got {len(text)}")
    task["summary"] = text
    task["summary_src"] = summary_source(task)
    task["summary_at"] = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_add(args, path: Path) -> None:
    data = load(path)
    tasks = validate(data, path)
    if any(t["id"] == args.id for t in tasks):
        raise QueueError(f"{args.id}: id already exists")
    state = getattr(args, "state", "queued")
    estimate = args.estimate_h
    if estimate is None:
        if state != "backlogged":
            raise QueueError(f"{args.id}: '--estimate-h' is required unless --state backlogged")
        estimate = 0.0
    task = {
        "id": args.id, "title": args.title, "estimate_h": estimate,
        "blocks": args.blocks.split(",") if args.blocks else [],
        "blocked_by": [], "state": state, "model": args.model or "",
        "node_cost": args.node_cost or "", "notes": args.notes or "",
        "provenance": args.provenance or "",
        "evidence": getattr(args, "evidence", "") or "",
        "claimed_by": "", "claimed_at": "",
    }
    if getattr(args, "artifact", None):
        task["artifact"] = args.artifact
    if getattr(args, "thread", None):
        task["thread"] = args.thread
    for field, legal in (("window", ("scheduled",)), ("job_id", ("running",))):
        value = getattr(args, field, None)
        if value is None:
            continue
        if state not in legal:
            raise QueueError(f"{args.id}: '--{field.replace('_', '-')}' needs "
                             f"'--state {legal[0]}'")
        task[field] = value
    if getattr(args, "recipe", None):
        task["recipe"] = args.recipe
    if getattr(args, "tp", None) is not None:
        task["tp"] = args.tp
    if getattr(args, "env", None):
        task["env"] = parse_env(args.env)
    if getattr(args, "memory_risky", None) is not None:
        task["memory_risky"] = bool(args.memory_risky)
    if getattr(args, "exclude_hosts", None) is not None:
        task["exclude_hosts"] = parse_hosts(args.exclude_hosts)
    for b in (args.blocked_by.split(",") if args.blocked_by else []):
        _find(tasks, b)["blocks"].append(args.id)
    if getattr(args, "summary", None) is not None:
        _set_summary(task, args.summary)
    tasks.append(task)
    _relink(tasks)
    validate({"tasks": tasks, "priority_models": data["priority_models"]}, path)
    _save(path, data, tasks, row=args.id)
    print(f"added {args.id} (weight recomputed on next `queue`)")


def cmd_summarize(args, path: Path) -> None:
    """Write a row's board summary and the source hash that will invalidate it."""
    data = load(path)
    tasks = validate(data, path)
    task = _find(tasks, args.id)
    _set_summary(task, sys.stdin.read() if args.summary == "-" else args.summary)
    validate(data, path)
    _save(path, data, tasks, row=args.id)
    print(f"summarized {args.id}: summary_src={task['summary_src'][:12]}")


def cmd_migrate_summary(args, path: Path) -> None:
    """Recompute the derived `summary_src` after `summary_source`'s field set changed.

    One-off (2026-12-02): dropping `state` from the hash left every stored digest describing the
    old field set, so every summary read stale and the board fell back to note prefixes. Only the
    derived digest moves; the prose and the stamp that dates it do not.
    """
    data = load(path)
    tasks = validate(data, path)
    stale = sum(1 for t in tasks if isinstance(t.get("summary"), str) and not summary_fresh(t))
    for task in tasks:
        if isinstance(task.get("summary"), str):
            task["summary_src"] = summary_source(task)
    validate(data, path)
    _save(path, data, tasks, row="migrate-summary")
    after = sum(1 for t in tasks if isinstance(t.get("summary"), str) and not summary_fresh(t))
    print(f"summary sources: {stale} stale -> {after} stale; prose untouched")


def _relink(tasks: list[dict]) -> None:
    mirror = derived_blocked_by(tasks)
    for t in tasks:
        t["blocked_by"] = sorted(mirror.get(t["id"], set()))


def _field_list(values: list[str] | None) -> list[str]:
    """`["recipe,tp", "env"]` -> `["recipe", "tp", "env"]`: repeats and comma lists both work."""
    return [field for value in (values or [])
            for field in (part.strip() for part in value.split(",")) if field]


def _unset(tasks: list[dict], task_id: str, fields: list[str]) -> list[str]:
    """Delete optional keys from one row BEFORE validation, so a red register is repairable.

    The third instance of the repair-before-validate defect: `check` refuses a `recipe` whose arm
    was retired to `attic/`, and `update` validated on the line before it could clear the field, so
    every write to a red register died on the row that needed the repair. An absent optional field
    is a no-op, and a required one is refused by name rather than silently dropped.
    """
    task = next((t for t in tasks if isinstance(t, dict) and t.get("id") == task_id), None)
    if task is None:
        raise QueueError(f"{task_id}: no such task")
    dropped = []
    for field in fields:
        if field in REQUIRED_FIELDS:
            raise QueueError(f"{task_id}: '{field}' is a required field and cannot be unset")
        if field in task:
            del task[field]
            dropped.append(field)
    return dropped


def _release_stale_claim(tasks: list[dict], task_id: str) -> None:
    """Clear the fields a non-owning *target* row still carries, so `update` can repair it.

    The second instance of the relink defect: validation refuses a claim outside the claim states,
    so a row a peer's pre-fix `update` left claimed failed on the line before its repair and the
    advertised repair (`rerun update`) was unreachable. Only the row `update` was asked about is
    excused; every other row stays fail-closed, and `check`/`queue` still refuse the file. The
    same applies to `window` and `job_id`, which are legal on one state each.
    """
    for task in tasks:
        if not isinstance(task, dict) or task.get("id") != task_id:
            continue
        state = task.get("state")
        if state not in CLAIM_STATES:
            task["claimed_by"] = task["claimed_at"] = ""
        if state != "scheduled":
            task.pop("window", None)
        if state not in ("running", "done"):
            task.pop("job_id", None)


def _check_transition(task: dict, before: str, args) -> None:
    """Refuse an illegal transition, or one missing a field the table requires.

    `task` is the row *after* the flips and the state cleanups, so the checks read exactly what
    would be written. A same-state update is not a transition; `done` is terminal.
    """
    after = task["state"]
    if after == before:
        return
    allowed = TRANSITIONS.get(before, ())
    if after not in allowed:
        raise QueueError(
            f"{task['id']}: {before} -> {after} is not a legal transition"
            + (f" (from `{before}`: {', '.join(allowed)})" if allowed
               else " (`done` is terminal — rows are never reopened)"))
    if after == "parking":
        ref = str(getattr(args, "owner_approved", "") or "").strip()
        if not ref:
            raise QueueError(f"{task['id']}: parking is the owner's call — ask the owner, then "
                             f"pass --owner-approved <where the owner approved it>")
        task["provenance"] = f"parked by owner approval ({ref})"
    if after == "done":
        evidence = str(task.get("evidence") or "")
        if before == "ask":
            if not (evidence.strip() or getattr(args, "notes", None)):
                raise QueueError(f"{task['id']}: an ask closes with its answer — pass "
                                 f"--evidence <where the answer lives> or --notes <the answer>")
        elif before == "running":
            if not evidence.strip():
                raise QueueError(f"{task['id']}: running -> done needs a receipt — pass --evidence "
                                 f"<measurement dir, commit sha, or file:line>")
        elif not evidence.startswith("retired:"):
            raise QueueError(f"{task['id']}: {before} -> done is a retirement only — pass "
                             f"--evidence 'retired: <why>' (a measurement is recorded from `running`)")
        return
    if after in ("researching", "authoring"):
        if not (str(task.get("claimed_by") or "").strip()
                and str(task.get("claimed_at") or "").strip()):
            raise QueueError(f"{task['id']}: {before} -> {after} keeps an owner — pass "
                             f"--claimed-by <session>")
        if task["estimate_h"] <= 0:
            raise QueueError(f"{task['id']}: {before} -> {after} states its cost — pass --estimate-h")
        if not str(task.get("notes") or "").strip():
            raise QueueError(f"{task['id']}: {before} -> {after} states what is being worked — "
                             f"pass --notes <what you are doing>")
    if after == "queued":
        if task["estimate_h"] <= 0:
            raise QueueError(f"{task['id']}: {before} -> queued states its cost — pass --estimate-h")
        if not str(task.get("provenance") or "").strip():
            raise QueueError(f"{task['id']}: {before} -> queued names where it came from — "
                             f"pass --provenance")
        if before == "authoring" and not str(task.get("artifact") or "").strip():
            raise QueueError(f"{task['id']}: authoring -> queued names the artifact it produced — "
                             f"pass --artifact <path>")
        if before == "authoring" and not str(task.get("evidence") or "").strip():
            raise QueueError(f"{task['id']}: authoring -> queued carries its validation receipt — "
                             f"pass --evidence <path>")
    if after == "scheduled":
        if not str(task.get("scheduled_by") or "").strip():
            raise QueueError(f"{task['id']}: {before} -> scheduled needs its dispatcher — pass "
                             f"--scheduled-by <name>")
        if not str(task.get("window") or "").strip():
            raise QueueError(f"{task['id']}: {before} -> scheduled names its window — pass "
                             f"--window <name>")
    if after == "running":
        if not str(task.get("claimed_by") or "").strip():
            raise QueueError(f"{task['id']}: {before} -> running needs its claim — pass --claimed-by")
        if not str(task.get("job_id") or "").strip():
            raise QueueError(f"{task['id']}: {before} -> running names the literal job — pass --job-id")
    if after == "blocked" and not task.get("blocked_by"):
        raise QueueError(f"{task['id']}: {before} -> blocked names what blocks it — create the row "
                         f"that is the work (or an `ask` row for the owner) and link it")


def cmd_update(args, path: Path) -> None:
    data = load(path)
    ids = _field_list([args.id])
    if not ids:
        raise QueueError("--id must name at least one task")
    unset = _field_list(getattr(args, "unset", None))
    if len(ids) > 1:
        # A batch is the repair form a red register needs: validation is whole-file, so repairing a
        # retired-recipe row one at a time can never save -- the next red row refuses the write.
        # Only `--unset` means the same thing for every named row, so anything else is refused
        # rather than applied to an arbitrary one.
        single = [name for name, value in (
            ("--title", args.title), ("--model", args.model),
            ("--node-cost", args.node_cost), ("--notes", args.notes),
            ("--provenance", args.provenance), ("--evidence", getattr(args, "evidence", None)),
            ("--recipe", getattr(args, "recipe", None)), ("--tp", getattr(args, "tp", None)),
            ("--estimate-h", args.estimate_h), ("--blocks", args.blocks),
            ("--scheduled-by", getattr(args, "scheduled_by", None)),
            ("--env", getattr(args, "env", None)),
            ("--artifact", getattr(args, "artifact", None)),
            ("--window", getattr(args, "window", None)),
            ("--job-id", getattr(args, "job_id", None)),
            ("--memory-risky", getattr(args, "memory_risky", None)),
            ("--exclude-hosts", getattr(args, "exclude_hosts", None)),
            ("--thread", getattr(args, "thread", None)),
        ) if value is not None]
        if single or not (unset or args.state):
            raise QueueError(f"--id {args.id}: several ids support only --unset and --state "
                             f"({', '.join(single) or 'neither given'})")
    # Relink BEFORE validating: `blocked_by` is derived from `blocks`, so a register whose mirror
    # drifted (the state `check` reports as "rerun update") failed validation on the very line
    # before the repair, and every rerun died identically. Measured 2026-10-30: three attempts.
    tasks = data.get("tasks")
    if isinstance(tasks, list):
        _relink(tasks)
        for task_id in ids:
            _release_stale_claim(tasks, task_id)
            # Same reason as the relink above, for the optional keys: a row whose `recipe` was
            # retired to `attic/` fails validation, so the delete has to run before it or the
            # repair is unreachable (measured 2026-11-22: `check` red, every write refused).
            _unset(tasks, task_id, unset)
        if len(ids) > 1 and args.state:
            for task_id in ids:
                # The state flip is part of the repair, not only of the mutation: a register whose
                # blocked rows name no blocker (or whose holds are all answered) is red, and the
                # flip is what makes it valid again, so it has to land before the validation that
                # gates the write -- the third instance of this ordering, measured 2026-11-22.
                target = next(t for t in tasks if isinstance(t, dict) and t.get("id") == task_id)
                before = target["state"]
                target["state"] = args.state
                if args.state in CLAIM_STATES and getattr(args, "claimed_by", None):
                    # One owner for the batch: the sanctioned repair form for rows that must
                    # return to preparation together (whole-file validation gates each write).
                    target["claimed_by"] = args.claimed_by
                    target["claimed_at"] = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                if args.state not in CLAIM_STATES:
                    target["claimed_by"] = target["claimed_at"] = ""
                if args.state != "scheduled":
                    target.pop("scheduled_by", None)
                    target.pop("scheduled_at", None)
                    target.pop("window", None)
                if args.state not in ("running", "done"):
                    target.pop("job_id", None)
                if args.state == "parking":
                    for field in ("recipe", "tp", "env", "artifact", "thread"):
                        target.pop(field, None)
                _check_transition(target, before, args)
        elif len(ids) == 1:
            # The same repair ordering for a required field: a running row missing its job id (or
            # a scheduled row missing its window) is red, and the update that supplies it is the
            # advertised repair, so the flips have to land before the validation that gates the
            # write. A refusal below writes nothing.
            task = _find(tasks, args.id)
            before = task["state"]
            flips = {"state": args.state, "title": args.title, "model": args.model,
                     "node_cost": args.node_cost, "notes": args.notes,
                     "provenance": args.provenance, "evidence": getattr(args, "evidence", None),
                     "recipe": getattr(args, "recipe", None),
                     "artifact": getattr(args, "artifact", None), "tp": getattr(args, "tp", None),
                     "thread": getattr(args, "thread", None)}
            for field, value in flips.items():
                if value is not None:
                    task[field] = value
            if getattr(args, "env", None):
                task["env"] = {**task.get("env", {}), **parse_env(args.env)}
            # None means "leave it": the flags are tri-state (`--memory-risky` / `--no-memory-risky`),
            # and an exclusion list is replaced wholesale because merging host lists has no order.
            if getattr(args, "memory_risky", None) is not None:
                task["memory_risky"] = bool(args.memory_risky)
            if getattr(args, "exclude_hosts", None) is not None:
                task["exclude_hosts"] = parse_hosts(args.exclude_hosts)
            if args.estimate_h is not None:
                task["estimate_h"] = args.estimate_h
            if args.blocks is not None:
                task["blocks"] = args.blocks.split(",") if args.blocks else []
            if args.claimed_by is not None:
                if task["state"] not in CLAIM_STATES:
                    raise QueueError(f"{args.id}: '--claimed-by' needs a claim state "
                                     f"({', '.join(CLAIM_STATES)}) — a claim is the owner's "
                                     f"record, and nothing else's")
                task["claimed_by"] = args.claimed_by
                task["claimed_at"] = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            if getattr(args, "scheduled_by", None) is not None:
                if task["state"] != "scheduled":
                    raise QueueError(f"{args.id}: '--scheduled-by' needs '--state scheduled' — an "
                                     f"assignment is a dispatcher's record, and a worker's is "
                                     f"'--claimed-by'")
                task["scheduled_by"] = args.scheduled_by
                task["scheduled_at"] = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            if getattr(args, "window", None) is not None:
                if task["state"] != "scheduled":
                    raise QueueError(f"{args.id}: '--window' needs '--state scheduled' — a window "
                                     f"is the dispatcher's assignment slot")
                task["window"] = args.window
            if getattr(args, "job_id", None) is not None:
                if task["state"] != "running":
                    raise QueueError(f"{args.id}: '--job-id' needs '--state running' — the job id "
                                     f"names the literal job a running row holds")
                task["job_id"] = args.job_id
            if task["state"] != "scheduled":
                # Every exit from `scheduled` releases the assignment, the same way leaving
                # `running` releases the claim: a queued row that still looked assigned would
                # never be picked up.
                task.pop("scheduled_by", None)
                task.pop("scheduled_at", None)
                task.pop("window", None)
            if task["state"] not in CLAIM_STATES:
                # Every exit from a claim state releases the claim, except rework into
                # `researching` or `authoring`, which keeps its owner. A stale claim on a
                # queued/blocked/done row is exactly the drift that makes a scheduler skip its
                # own work.
                task["claimed_by"] = task["claimed_at"] = ""
            if task["state"] not in ("running", "done"):
                # `done` keeps the job id as history (the receipt proves it); every exit drops it.
                task.pop("job_id", None)
            if task["state"] == "parking":
                # A parking row is a human queue, not work: machine fields are not carried in
                # this state (owner directive 2026-12-03).
                for field in ("recipe", "tp", "env", "artifact", "thread"):
                    task.pop(field, None)
            _check_transition(task, before, args)
        _relink(tasks)
    tasks = validate(data, path)
    if len(ids) > 1:
        _save(path, data, tasks, row=args.id)
        print(f"updated {args.id}: state={args.state or '-'} unset {','.join(unset) or '-'}")
        return
    task = _find(tasks, args.id)
    _save(path, data, tasks, row=args.id)
    print(f"updated {args.id}: state={task['state']} estimate_h={task['estimate_h']}")





def cmd_queue(args, path: Path) -> None:
    data = load(path)
    if getattr(args, "json", False):
        # The scheduler-shaped read: the same ordering, machine-readable, so a plan source
        # (the autofactory scheduler) never re-derives the weight arithmetic in a second place.
        # One defective row is listed in `skipped` with its reason and never stops the rest.
        ordered, skipped = tolerant_ordering(data, path)
        # Legacy shape when every row is usable: a reader that loaded the old list must keep
        # reading this register until it restarts (the object shape appears only with a skipped
        # row, which is the new contract).
        payload = {"tasks": ordered, "skipped": skipped} if skipped else ordered
        print(json.dumps(payload, indent=1, ensure_ascii=False))
        return
    ordered = ordering(data, path)
    tasks = {t["id"]: t for t in data["tasks"]}
    tiers = _tiers(data["priority_models"])
    print(f"{'tier':<4} {'weight':>8} {'est_h':>6} {'blk_h':>7}  {'state':<8} {'model':<22} "
          f"{'node':<8} id — title")
    for tier, task in enumerate_tasks_with_tier(ordered, tiers):
        weight, blocked = compute_weight(task, list(tasks.values()))
        print(f"{tier:<4} {weight:>8.2f} {task['estimate_h']:>6.2f} {sum(blocked.values()):>7.2f}  "
              f"{task['state']:<11} {task['model'] or '-':<22} {task['node_cost'] or '-':<8} "
              f"{task['id']} — {task['title']}")
    # `queue --json` is the scheduler's plan source and never carries backlogged rows; the human
    # table still says how many ideas sit behind it.
    print(f"{sum(1 for t in data['tasks'] if t.get('state') == 'backlogged')} backlogged")


def enumerate_tasks_with_tier(ordered, tiers):
    for task in ordered:
        yield tier_index(task["model"], tiers), task


#: An ask row carries no date field: the date it was raised lives in its provenance, by the
#: convention every ask row follows — an explicit `asked YYYY-MM-DD` when the question predates the
#: row (a migration), else the first ISO date there (the directive that created it). `-` when the
#: provenance names neither.
ASKED_EXPLICIT = re.compile(r"\basked\s+(20\d\d-\d\d-\d\d)\b", re.I)
ASKED = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")


def asked_date(task: dict) -> str:
    """The date an `ask` row was raised, from its provenance, or "" when it names none."""
    text = str(task.get("provenance") or "")
    match = ASKED_EXPLICIT.search(text) or ASKED.search(text)
    return match.group(1) if match else ""


def cmd_questions(args, path: Path) -> None:
    """The open owner questions: the register's `ask` rows (owner directive 2026-11-22).

    An owner question is a row — `add --state ask`, with the waiting rows `blocked` on it — so this
    reads the register and nothing else. It used to print the `questions` array; that array was
    empty while four `ask` rows carried the live set, which is the drift the directive removed.
    """
    data = load(path)
    tasks = validate(data, path)
    asks = [t for t in tasks if t.get("state") == "ask"]
    print("| id | question | asked | blocks |")
    print("|---|---|---|---|")
    for ask in asks:
        print(f"| {ask['id']} | {_cell(ask.get('title') or '')} | {asked_date(ask) or '-'} | "
              f"{', '.join(ask.get('blocks') or []) or '-'} |")
    print(f"{len(asks)} open owner question(s); answering one is `done --id <ask> --evidence "
          f"<where the answer lives>`, then return each dependent to the phase it left (`lint` "
          f"names the ones still `blocked`)")


def cmd_weight(args, path: Path) -> None:
    data = load(path)
    tasks = validate(data, path)
    task = _find(tasks, args.id)
    weight, blocked = compute_weight(task, tasks)
    tiers = _tiers(data["priority_models"])
    ordered = ordering(data, path)
    position = next(i for i, t in enumerate(ordered, 1) if t["id"] == args.id)
    print(f"{args.id}: weight = estimate_h - sum(estimate_h of transitively blocked)")
    print(f"  estimate_h          = {task['estimate_h']:.2f}")
    if blocked:
        print(f"  transitively blocks ({len(blocked)} task(s)):")
        for bid, est in blocked.items():
            print(f"    {bid:<38} {est:>6.2f}")
        print(f"  blocked total       = {sum(blocked.values()):.2f}")
    else:
        print("  transitively blocks: nothing")
    print(f"  weight              = {weight:.2f}")
    print(f"  tier                = {tier_index(task['model'], tiers)} "
          f"(model {task['model'] or 'none'!r}; 0 = {list(tiers[0]) if tiers else 'n/a'})")
    print(f"  position in queue   = {position} of {len(ordered)} (ascending weight)")


def cmd_check(args, path: Path) -> None:
    data = load(path)
    tasks = validate(data, path)
    print(f"ok: {len(tasks)} task(s), priority_models={data['priority_models']}")


def cmd_threads(args, path: Path) -> None:
    """Resolve every register `thread` against the board's live and closed ids.

    The register tool cannot see the board's runtime state, so the caller passes the ids
    `viboard list` returned (`--live`) and the ones it knows were closed (`--closed`). A closed
    thread is an answered one, not a missing one; an id that never existed still fails. Fail
    closed: a named thread that is neither names the row, and a missing id list refuses rather
    than pretending the threads resolve (owner directive 2026-12-03).
    """
    data = load(path)
    tasks = validate(data, path)
    live = {value.strip() for value in (args.live or "").split(",") if value.strip()}
    closed = {value.strip() for value in (getattr(args, "closed", "") or "").split(",")
              if value.strip()}
    if not live and not closed:
        # No id list: the scan the board and the push gate call. Every open ask must name its
        # thread; resolution is the explicit-id form's job.
        open_asks = [task for task in tasks if task.get("state") == "ask"]
        unthreaded = [task for task in open_asks if not present(task, "thread")]
        for task in unthreaded:
            print(f"thread: {task['id']} is an open ask that names no board thread",
                  file=sys.stderr)
        if unthreaded:
            raise QueueError(f"{len(unthreaded)} open ask(s) name no board thread: "
                             f"{', '.join(str(task['id']) for task in unthreaded)}")
        print(f"ok: {len(open_asks)} open ask(s), every one names a board thread")
        return
    known = live | closed
    missing = [task for task in tasks if present(task, "thread") and task["thread"] not in known]
    for task in missing:
        print(f"thread: {task['id']} names {task['thread']}, which is not on the board",
              file=sys.stderr)
    unthreaded = [task for task in tasks
                  if task.get("state") == "ask" and not present(task, "thread")]
    for task in unthreaded:
        print(f"thread: {task['id']} is an open ask that names no board thread", file=sys.stderr)
    bad = missing + unthreaded
    if bad:
        raise QueueError(f"{len(bad)} register thread defect(s): "
                         f"{', '.join(str(task['id']) for task in bad)}")
    print(f"ok: {sum(1 for task in tasks if present(task, 'thread'))} thread(s) resolve")


_TABLE_DELIM = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
#: A tick that captures `graph` through a shell captures the harness's own stderr too: the
#: `--- stderr ---` banner and uv's `VIRTUAL_ENV` warning then sit between two blocks as prose.
#: Measured 2026-11-09 12:10-12:12 ET: publish exited 0 and lint said `ok` on both, and the
#: banner reached the clone's board, so neither door looked at a line that is not markdown.
HARNESS_ECHO = re.compile(r"^--- stderr ---\s*$|^warning:.*\bVIRTUAL_ENV\b")


def _table_cells(row: str) -> list[str]:
    """Split a table row the way GFM does: every unescaped `|` ends a cell.

    Deliberately blind to code spans — that is the trap, not an oversight: GFM
    splits the row before it parses inline markup, so a `|` written inside a
    code span still becomes a column break and the row renders ragged.
    """
    out: list[str] = []
    cur: list[str] = []
    i = 0
    while i < len(row):
        if row[i] == "\\" and i + 1 < len(row):
            cur.append(row[i:i + 2])
            i += 2
            continue
        if row[i] == "|":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(row[i])
        i += 1
    out.append("".join(cur))
    if out and not out[0].strip():
        out.pop(0)
    if out and not out[-1].strip():
        out.pop()
    return out


def lint_markdown(text: str) -> list[tuple[int, str, str]]:
    """`(line, rule, detail)` for markdown that will not render as written.

    Fenced code is skipped. The rules are the defects a table actually dies of:
    a header with no delimiter row (GFM then renders every row as one paragraph
    of pipes — measured on `mad-science/STATUS.md`'s landed table, 2026-11-03),
    a row whose cell count disagrees with its header, a `|` inside a cell's code
    span, an odd backtick count in a cell, and a fence left open at EOF.  A harness
    transcript line outside a fence is the same class: it renders as prose between blocks.
    """
    problems: list[tuple[int, str, str]] = []
    lines = text.split("\n")
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            i += 1
            continue
        if not in_fence and HARNESS_ECHO.match(line.lstrip()):
            problems.append((i + 1, "harness-transcript",
                             "the eval harness's own stderr was echoed into the document; it "
                             "renders as prose between blocks — capture stdout alone"))
            i += 1
            continue
        if in_fence or not line.lstrip().startswith("|"):
            i += 1
            continue
        j = i
        while j < len(lines) and lines[j].lstrip().startswith("|"):
            j += 1
        block = lines[i:j]
        header = _table_cells(block[0])
        if len(block) < 2 or not _TABLE_DELIM.match(block[1]) or len(_table_cells(block[1])) != len(header):
            problems.append((i + 1, "table-missing-delimiter",
                             f"{len(block)} row(s) begin here but line {i + 2} is not a "
                             f"{len(header)}-column delimiter row (|---|---|); GFM renders the "
                             "whole block as one paragraph"))
        else:
            for k, row in enumerate(block[2:], start=i + 3):
                n = len(_table_cells(row))
                if n != len(header):
                    problems.append((k, "table-ragged", f"{n} cells, header has {len(header)}"))
        for k, row in enumerate(block, start=i + 1):
            bare = row.replace(r"\|", "\0")
            if any("|" in span for span in re.findall(r"`([^`]*)`", bare)):
                problems.append((k, "pipe-in-code-span",
                                 "a `|` inside a code span still splits the cell; escape it as \\|"))
            if any(cell.count("`") % 2 for cell in _table_cells(row)):
                problems.append((k, "unbalanced-backticks",
                                 "an odd number of ` in a cell renders literally"))
        i = j
    if in_fence:
        problems.append((len(lines), "unclosed-fence", "a ``` fence is never closed"))
    return problems


def address_problems(text: str) -> list[tuple[int, str]]:
    """`(line, hit)` for cluster addresses or the head hostname in board prose.

    Same per-branch octet counts as `tests/test_tracked_address_hygiene.py`: masked forms
    (`.30`, `192.168.0.x`) are the convention and stay legal. Checked at publish so a tick
    cannot push a literal that reds CI for every session after it.
    """
    out: list[tuple[int, str]] = []
    for n, line in enumerate(text.split("\n"), 1):
        for m in _ADDRESS_LITERAL.finditer(line):
            out.append((n, m.group(0)))
        for m in _HEAD_HOST.finditer(line):
            out.append((n, m.group(0)))
    return out


_ADDRESS_LITERAL = re.compile(r"\b(10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b")
_HEAD_HOST = re.compile(r"\bspark-(?:head|0[0-9])\b")


def lint_addresses(text: str) -> list[tuple[int, str, str]]:
    """`(line, rule, detail)` for a raw cluster address or head/fleet hostname in prose.

    The board ships to third parties, so the leak is a review and a CI problem, not a
    rendering one: `tests/test_tracked_address_hygiene.py` reds the pushed tip for it.
    The patterns are mirrored from that file (this tool is stdlib-only and may not import
    the test suite); `tests/test_task_queue_tool.py` pins one sample set tripping both.
    `.30`-`.35` is the allowed shorthand in this tree: a prose host reference is rewritten
    to it, never exempted.
    """
    return [(line, "cluster-address", f"{hit!r} is a raw cluster address or hostname; write the "
             "`.NN` shorthand instead")
            for line, hit in address_problems(text)]


_INFLIGHT_REQUIRED = ("census", "pool", "queue", "window", "factory", "publication")


def inflight_rows(text: str) -> dict[str, str]:
    """where-key -> the row's own line, for the board's `## In flight` table.

    One parser for both rules: `inflight_keys` is its key set, and `weaker_inflight`
    needs the cell text as well.
    """
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.strip() == "## In flight"), None)
    if start is None:
        return {}
    rows: dict[str, str] = {}
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        if not line.lstrip().startswith("|"):
            continue
        cells = _table_cells(line)
        if cells and cells[0].strip():
            rows[cells[0].strip().strip("`").split()[0].lower()] = line
    return rows


def inflight_keys(text: str) -> set[str]:
    """First-cell keys of the board's `## In flight` table; empty when the section is absent.

    Nodes and the quartet row are keys too (`.30`, `quartet`), but only `_INFLIGHT_REQUIRED` is
    checked: that set is the format's, while which nodes carry a rank belongs to the census.
    """
    return set(inflight_rows(text))


#: An In-flight cell's captures are ISO-Z reads; the newest one is that row's own freshness.
_CAPTURE = re.compile(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\b")
_TEARDOWN = re.compile(r"(?i)\bteardown|torn down|tore down\b")
_NOTHING_LIVE = re.compile(r"(?i)nothing live")
_CLAIMS_LIVE = re.compile(r"(?i)\b(?:live containers|container live|live/loading)\b")


def weaker_inflight(disk_text: str, incoming: str) -> list[str]:
    """Rows that carry fewer facts than the board on disk with no newer capture (by name).

    Measured 2026-11-11 20:18 ET: a composition replaced a peer's In-flight set — four captures
    ending `01:16:49Z`, node rows reading 'nothing live', a teardown timeline — with three captures
    ending `01:06:58Z` and rows reading 'live, loading', and `publish` accepted it, because every
    existing guard compares bytes against a base that was itself the peer's copy. Retirement is
    legitimate, so the escape is a **newer capture**: a row whose newest ISO read moves forward may
    lose detail; one that cannot show that may not.
    """
    disk, have = inflight_rows(disk_text), inflight_rows(incoming)
    out: list[str] = []
    for key, before in disk.items():
        after = have.get(key)
        if after is None:
            continue  # a removed row is `inflight_problems`' business, not this rule's
        was, now = _CAPTURE.findall(before), _CAPTURE.findall(after)
        if was and now and max(now) > max(was):
            continue
        lost = []
        if len(now) < len(was):
            lost.append(f"{len(was)} capture(s) -> {len(now)}")
        if _NOTHING_LIVE.search(before) and _CLAIMS_LIVE.search(after):
            lost.append("claims live where the disk said nothing live")
        if _TEARDOWN.search(before) and not _TEARDOWN.search(after):
            lost.append("teardown clause gone")
        if lost:
            out.append(f"`{key}`: " + ", ".join(lost))
    return out


def inflight_problems(text: str) -> list[tuple[int, str, str]]:
    """`(line, rule, detail)` for a board whose `## In flight` table is missing a state row.

    Measured 2026-11-11 03:14-03:25 ET: the 03:14 board carried a `| queue |` row, the 03:17 board
    did not, and the next tick — which keeps its base's body verbatim — published without it through
    `publish` rc=0, `lint` ok and a green push gate. Every other guard compares bytes against a base
    that was itself missing the row, so a fixed key set is the only way to notice an absence. A
    board with no `## In flight` section returns nothing: this rule reports a loss, not a shape.
    """
    keys = inflight_keys(text)
    if not keys:
        return []
    missing = [key for key in _INFLIGHT_REQUIRED if key not in keys]
    if not missing:
        return []
    return [(1, "inflight-row-missing",
             "In flight lacks " + ", ".join(f"`{key}`" for key in missing) +
             ": the table is state, and a row absent from the base is inherited by any tick that "
             "keeps that body verbatim")]


def _emit(lines: list[str], what: str) -> None:
    """Print generated markdown, refusing it if it will not render."""
    problems = lint_markdown("\n".join(lines))
    if problems:
        for line, rule, detail in problems:
            print(f"task-queue: {what}:{line}: {rule}: {detail}", file=sys.stderr)
        raise QueueError(f"refusing to emit {what}: {len(problems)} markdown problem(s) above")
    print("\n".join(lines))


#: The board's own generation stamp. Two spellings carry it: the one-line title the renderer used
#: to emit (`# Board — generated 2026-11-06 13:56 ET`) and the italic subtitle it emits under a
#: plain `# Board` heading. `lint` gates the In-flight row-set rule on this being non-None and the
#: freshness check compares it against the committed board, so a cosmetic title change must not
#: silently switch either guard off.
BOARD_TITLE = re.compile(
    r"^(?:#\s+Board\s+—\s+generated|_Generated)\s+(\d{4}-\d\d-\d\d \d\d:\d\d) ET", re.M)


def board_title(text: str) -> str | None:
    """The board's own generation stamp as `YYYY-MM-DD HH:MM` (sorts chronologically)."""
    m = BOARD_TITLE.search(text)
    return m.group(1) if m else None


def ref_text(path: Path, ref: str) -> str | None:
    """The file as `ref` has it, or `None` when untracked, outside a repository, or absent there."""
    top = subprocess.run(
        ["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True)
    if top.returncode:
        return None
    repo = Path(top.stdout.strip())
    try:
        rel = path.resolve().relative_to(repo)
    except ValueError:
        return None
    show = subprocess.run(["git", "-C", str(repo), "show", f"{ref}:{rel}"],
                          capture_output=True, text=True)
    return show.stdout if show.returncode == 0 else None


def committed_text(path: Path) -> str | None:
    """The file as HEAD has it, or `None` when it is untracked or outside a repository."""
    return ref_text(path, "HEAD")


#: Retired 2026-11-22: a `blocked` row used to name its gate in prose and this marker let it pass.
#: The owner directive replaced that with rows: an owner input is an `ask` row and the waiting row is
#: `blocked` on it, so the marker has nothing left to excuse. Kept only as the note of what was
#: removed — `lint_blocked` below reads edges, never prose.


def lint_blocked(data: dict) -> list[tuple[str, str]]:
    """`(id, detail)` for every row whose state disagrees with its blockers (pure).

    `blocked` is the only state that carries *live* blockers (owner directive 2026-11-22), so the
    two drifts are a hold nothing can clear (`blocked`, every blocker done) and a live blocker
    hidden behind a runnable state. These are `lint`, not `check`: answering an ask is `done --id
    <ask>` first and the dependents second, and the intermediate state is exactly what the
    reminder names.
    """
    by_id = {t.get("id"): t for t in data.get("tasks", [])}
    out: list[tuple[str, str]] = []
    for task in data.get("tasks", []):
        state = task.get("state")
        if state in ("done", "ask"):
            continue
        live = sorted(b for b in task.get("blocked_by", [])
                      if by_id.get(b, {}).get("state") != "done")
        if state == "blocked" and not live:
            out.append((str(task.get("id", "?")),
                        "blocked with every blocker done — the hold is cleared; return it to the "
                        "phase it left (`queued`, `researching` or `authoring`)"))
        elif state != "blocked" and live:
            out.append((str(task.get("id", "?")),
                        f"{state} with live blocker(s) {', '.join(live)} — `blocked` is the only "
                        f"state that carries live blockers"))
    # The graph's either/or rule, enforced here too so a board tick sees it: a row with neither a
    # live blocker nor a runner cannot be drawn honestly (owner directive 2026-11-22).
    named = {tid for tid, _detail in out}
    for tid in undrained_rows(data):
        if tid not in named:
            out.append((tid, "no live blocker and no runner — every row must show what blocks it "
                             "or what drains it"))
    return out


def parse_stamp(value) -> dt.datetime | None:
    """A `%Y-%m-%dT%H:%M:%SZ` stamp as an aware UTC datetime, or None when it is not one."""
    try:
        return dt.datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.UTC)
    except (TypeError, ValueError):
        return None


def lint_prep_stale(data: dict, now: dt.datetime | None = None) -> list[tuple[str, str]]:
    """`(id, detail)` for a research/authoring claim older than PREP_STALE_H (pure).

    A row can sit in `researching` and do nothing; the claim's age is the only evidence that
    preparation is happening, so an old one is reported rather than trusted.
    """
    now = now or dt.datetime.now(dt.UTC)
    out: list[tuple[str, str]] = []
    for task in data.get("tasks") or []:
        if not isinstance(task, dict) or task.get("state") not in ("researching", "authoring"):
            continue
        at = parse_stamp(task.get("claimed_at"))
        if at is None:
            continue  # validate refuses a claim state without claimed_at
        age = now - at
        if age > dt.timedelta(hours=PREP_STALE_H):
            out.append((str(task.get("id", "?")),
                        f"{task.get('state')} claimed by {task.get('claimed_by') or '?'} at "
                        f"{task.get('claimed_at')} ({age.total_seconds() / 3600:.0f} h) — older "
                        f"than {PREP_STALE_H} h; release the claim or record the finding"))
    return out


def job_gaps(register: dict, evidence: dict,
             now: dt.datetime | None = None) -> list[tuple[str, str]]:
    """`(severity, detail)` where the register's running rows and live containers disagree.

    `severity` is "skip" (the read cannot answer), "warn" (younger than JOB_GRACE_MIN: a launch is
    still in flight, so a fresh claim's synthetic job id may not have been upgraded yet) or "fail".

    Live jobs are the census's per-node `containers` lists; a name that is not the launcher's shape
    is some other container and not a job. A node the census could not read makes the comparison
    incomplete, so it is a skip, never a row's fault. Pure when `now` is passed.
    """
    at = parse_stamp(evidence.get("at"))
    if at is None:
        return [("skip", "evidence carries no 'at' stamp; job liveness not checked")]
    nodes = evidence.get("nodes") or {}
    if not isinstance(nodes, dict) or not nodes:
        return [("skip", "evidence carries no node reads; job liveness not checked")]
    failed = sorted(str(label) for label, node in nodes.items()
                    if isinstance(node, dict) and "error" in node)
    if failed:
        return [("skip", f"node read(s) failed ({', '.join(failed)}); job liveness not checked")]
    if not any(isinstance(node, dict) and "containers" in node for node in nodes.values()):
        return [("skip", "evidence carries no container list; job liveness not checked")]
    live: dict[str, list[str]] = {}
    for label, node in nodes.items():
        for name in (node or {}).get("containers") or []:
            found = TASK_ID_RE.match(str(name))
            if found:
                live.setdefault(found.group("task"), []).append(f"{label}:{name}")
    now = (now or dt.datetime.now(dt.UTC)).replace(microsecond=0)
    age = now - at
    if age > dt.timedelta(minutes=2 * JOB_GRACE_MIN):
        return [("skip", f"evidence is {age.total_seconds() / 60:.0f} min old (more than "
                         f"{2 * JOB_GRACE_MIN}); job liveness not checked")]
    severity = "warn" if age < dt.timedelta(minutes=JOB_GRACE_MIN) else "fail"
    tasks = [t for t in register.get("tasks") or [] if isinstance(t, dict)]
    named = {str(t.get("job_id")) for t in tasks
             if t.get("state") == "running" and t.get("job_id")}
    gaps: list[tuple[str, str]] = []
    for task in tasks:
        if task.get("state") != "running" or not task.get("job_id"):
            continue
        if str(task["job_id"]) not in live:
            gaps.append((severity, f"{task.get('id')}: running row names job {task['job_id']}, "
                                   f"no live container carries it"))
    for task_id, where in sorted(live.items()):
        if task_id not in named:
            gaps.append((severity, f"{task_id}: live container(s) {', '.join(where)} belong to no "
                                   f"running row — an unrepresented job"))
    return gaps


def cmd_lint(args, path: Path) -> None:
    """Lint markdown files; the board is the default because it is hand-written."""
    paths = [Path(p) for p in (args.paths or [DEFAULT_BOARD])]
    total = 0
    for target in paths:
        try:
            text = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise QueueError(f"no such markdown file: {target}")
        problems = lint_markdown(text)
        for line, rule, detail in problems:
            print(f"{target}:{line}: {rule}: {detail}")
        total += len(problems)
        # A concurrent tick fixes its census before taking the board lock, so it can publish a
        # whole-file rewrite whose title is older than the one already committed.  Three such
        # regressions landed on 2026-11-06 (15:00 -> 13:56, 15:49 -> 15:28); refusing them here
        # is the only check that runs before the commit, since lint is the tick's own last step.
        prior = board_title(committed_text(target) or "")
        mine = board_title(text)
        if mine and prior and mine < prior:
            print(f"{target}:1: title-regression: title says {mine}, HEAD says {prior} — a stale "
                  "full-file write replaced a fresher board; re-read it and regenerate")
            total += 1
        # The mirror defect, and the reason the rule above needs it: a stamp *ahead* of the clock
        # wedges every tick, because title-regression then refuses any honest title until wall time
        # passes the bogus one. Measured 2026-11-07: a board committed 17:10 carried `generated
        # 17:20 ET`, and the next tick lost nine minutes waiting rather than lying about the time.
        # Resolution is the minute, so a legitimately stamped title is never ahead of the clock.
        clock = dt.datetime.now()
        if mine and _stamp(mine) > clock.replace(second=0, microsecond=0):
            print(f"{target}:1: future-stamp: title says {mine}, clock says "
                  f"{clock:%Y-%m-%d %H:%M} — a stamp ahead of the clock wedges every tick's "
                  "title-regression check until wall time passes it; stamp the real time")
            total += 1
        # A raw address or hostname in the board reds the pushed tip (test_tracked_address_hygiene),
        # so lint refuses it the same way publish does — this is the check that runs before commit.
        addresses = lint_addresses(text)
        for line, rule, detail in addresses:
            print(f"{target}:{line}: {rule}: {detail}")
        total += len(addresses)
        # A board's In flight table is state: a missing row is a lost fact, and publish cannot see it
        # when the base it composed from was already missing it (measured 2026-11-11 03:17).
        if board_title(text):
            rows = inflight_problems(text)
            for line, rule, detail in rows:
                print(f"{target}:{line}: {rule}: {detail}")
            total += len(rows)
    if total:
        raise QueueError(f"{total} markdown problem(s) in {len(paths)} file(s)")
    # The register's own rules (owner correction 2026-11-22). `lint` takes markdown paths, so the
    # rules apply only when this invocation's file is not one of them — i.e. when `main` passed the
    # register (`--file`, or the default). A markdown target is never parsed as the register.
    if path not in paths:
        register = load(path)
        held = [("blocked", tid, detail) for tid, detail in lint_blocked(register)]
        held += [("prep_stale", tid, detail) for tid, detail in lint_prep_stale(register)]
        for rule, task_id, detail in held:
            print(f"{path}: {rule}: {task_id}: {detail}")
        if held:
            raise QueueError(f"{len(held)} register row(s) need attention")
    if getattr(args, "jobs", None):
        evidence_path = Path(args.jobs)
        try:
            evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise QueueError(f"cannot read --jobs {evidence_path}: {exc}") from None
        gaps = job_gaps(load(path), evidence)
        for severity, detail in gaps:
            print(f"{evidence_path}: job: {severity}: {detail}")
        failed = [detail for severity, detail in gaps if severity == "fail"]
        if failed:
            raise QueueError(f"{len(failed)} job gap(s) in {evidence_path}")
    print(f"ok: {len(paths)} markdown file(s) render")


_STAMP = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?) ET")
_ISO_STAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")


def _stamp(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M")


def board_stamp(text: str) -> tuple[dt.datetime, str]:
    """The board's own measurement time: newest `| census |` row stamp, the title as fallback.

    Census first, deliberately: the title is when the tick wrote and the census is what it measured, so
    a board can carry a fresh title over a stale read (measured 2026-11-06, three ticks inside 50 minutes).

    Two census conventions exist, and the ISO one wins when a row carries both. Boards have written the
    census read as `2026-11-17T06:01:57Z` since 2026-11-16, but their cells also cite the base board by
    title (`… on the '2026-11-17 00:31 ET' base`), so an ET-first search compared *base titles one tick
    behind* and never the read it means — measured 2026-11-17 01:07, `publish` reporting the title of the
    board it replaced instead of the census of the one it wrote.

    shortcut: a Z stamp and an ET stamp compare as naive datetimes, so a board composed ET against a disk
    board carrying Z reads 5 h stale; the two conventions stop mixing one tick after the change.
    """
    lines = text.splitlines()
    iso = [dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%SZ")
           for line in lines if line.startswith("| census |") for m in _ISO_STAMP.finditer(line)]
    if iso:
        return max(iso), "Z"
    stamps = [_stamp(m.group(1)) for line in lines if line.startswith("| census |")
              for m in _STAMP.finditer(line)]
    if not stamps:
        title = board_title(text)
        if not title:
            raise QueueError("no census or title timestamp: cannot tell which board is newer")
        stamps.append(_stamp(title))
    return max(stamps), "ET"


def dropped_peer_lines(disk_text: str, base_text: str, incoming: str) -> list[str]:
    """Non-blank lines a peer added on disk after the publisher's read that the incoming body drops.

    Measured against the base the publisher composed from, not the whole disk: retirement is
    legitimate (a tick clears the landed table and closes work-queue rows), so only lines that
    appeared on disk *after* that read are peer additions that must survive into the new body.
    `--expect-sha` catches the same window from the other side (any move at all, exit 1); this one
    says which lines would be lost and asks for a merge (exit 3).
    """
    base = {line for line in base_text.splitlines() if line.strip()}
    have = {line for line in incoming.splitlines() if line.strip()}
    return [line for line in disk_text.splitlines()
            if line.strip() and line not in base and line not in have]


def _lock(handle, seconds: float) -> None:
    """Bounded exclusive flock: a wedged holder is reported, never waited on.

    Measured 2026-11-06: an eval kernel inherited the lock fd and held `.local/status-board.lock` for
    more than an hour, every later writer timed out, and one tick that gave up instead committed a
    stale board.  A blocked publish says so and exits; the operator inspects `fuser -v`.
    """
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise QueueError(
                    f"{handle.name} still locked after {seconds:g}s — a holder is wedged; inspect "
                    f"with `fuser -v {handle.name}` and do not publish on a stale read")
            time.sleep(0.5)


def cmd_publish(args, path: Path) -> None:
    """Write a regenerated board from stdin, refusing one older than the board already on disk.

    A peer tick that takes its census early and writes late has twice replaced a newer board with an
    older one (2026-11-06: a 13:56 ET census landed over a 15:15 ET title).  `flock` serializes writers
    but cannot stop a slow one, so the freshness comparison has to happen inside the lock.

    The stamp comparison cannot see an in-place peer edit that keeps the title: measured 2026-11-08
    11:13, a tick composed from the 11:08 board and published five minutes later over a peer's edit
    carrying that same 11:08 title, which the equal stamp passed in both directions and the whole
    file replaced — bytes that no commit and no `/tmp` copy held.  `--expect-sha` is that gate: the
    caller passes the sha256 it composed from and the write is refused when the disk file moved.
    Both checks are local, so neither can see a peer who *pushed* while the composition ran: a commit
    built on the fresh remote tip then replaces their rows with every local check green (measured
    2026-11-08 23:13).  `--expect-remote-sha` is the same gate against `--remote-ref`.
    """
    text = sys.stdin.read()
    problems = lint_markdown(text)
    for line, rule, detail in problems:
        print(f"stdin:{line}: {rule}: {detail}", file=sys.stderr)
    if problems:
        raise QueueError(f"refusing publish: {len(problems)} markdown problem(s) above")
    leaks = address_problems(text)
    for line, hit in leaks[:5]:
        print(f"stdin:{line}: cluster-address: {hit}", file=sys.stderr)
    if leaks:
        # Board ships to third parties; the gate reds CI after the push, so refuse here instead.
        raise QueueError(
            f"refusing publish: {len(leaks)} cluster address(es) in board text — mask to "
            "`.30`–`.33`-style shorthand")
    rows = inflight_problems(text)
    for line, rule, detail in rows:
        print(f"stdin:{line}: {rule}: {detail}", file=sys.stderr)
    if rows:
        raise QueueError(f"refusing publish: {len(rows)} In flight problem(s) above")
    use_base = bool(getattr(args, "base", ""))
    if not use_base and not args.expect_sha:
        # Fail closed: with neither the sha nor the bytes it read, no check can catch a peer write.
        raise QueueError(
            "refusing publish: pass --expect-sha <sha256 you read> (exit 1 on a move) or "
            "--base <file you read> (exit 3 on a dropped peer line), so the write is not unchecked")
    base_text = Path(args.base).read_text(encoding="utf-8") if use_base else ""
    incoming, incoming_zone = board_stamp(text)
    board = Path(args.board)
    lock = Path(args.lock)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as handle:
        _lock(handle, args.lock_wait)
        disk_text = board.read_text(encoding="utf-8") if board.exists() else ""
        disk, disk_zone = board_stamp(disk_text) if disk_text else (None, "ET")
        if disk is not None and disk > incoming:
            raise QueueError(
                f"refusing publish: {board} on disk carries {disk} {disk_zone}, newer than this "
                f"read's {incoming} {incoming_zone} — re-read the census, do not overwrite it")
        if args.expect_sha:
            # Fail closed when the board is gone too: an absent file cannot be proved unmoved.
            moved = (hashlib.sha256(board.read_bytes()).hexdigest()
                     if board.exists() else "(absent)")
            if moved != args.expect_sha:
                raise QueueError(
                    f"refusing publish: {board} on disk is sha256 {moved[:12]}, not the "
                    f"{args.expect_sha[:12]} this board was composed from — a peer wrote it in "
                    "between; re-read and re-compose, do not replace their rows")
        if args.expect_remote_sha:
            # The disk checks above are local, so they cannot see a peer who pushed while this
            # composition ran: a commit built on the fresh remote tip then replaces their rows
            # while every local check passed (measured 2026-11-08 23:13).
            remote = ref_text(board, args.remote_ref)
            moved = hashlib.sha256(remote.encode()).hexdigest() if remote is not None else "(absent)"
            if moved != args.expect_remote_sha:
                raise QueueError(
                    f"refusing publish: {args.remote_ref} carries board sha256 {moved[:12]}, not the "
                    f"{args.expect_remote_sha[:12]} this board was composed from — a peer published "
                    "in between; re-derive over theirs, do not push on their tip")
        if use_base:
            peer = dropped_peer_lines(disk_text, base_text, text)
            if peer:
                raise PeerWriteInFlight(
                    f"refusing publish: {len(peer)} line(s) a peer wrote after your read are "
                    "absent from this body — merge them in, do not regenerate; first missing: "
                    + " | ".join(peer[:5])[:400])
        weak = weaker_inflight(disk_text, text)
        if weak:
            raise QueueError(
                f"refusing publish: {len(weak)} In flight row(s) carry fewer facts than the board "
                "on disk and show no newer capture — " + "; ".join(weak[:3])[:400]
                + " — compose over the disk rows, or carry a newer read for the row you shrink")
        tmp = board.with_name(board.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, board)
    print(f"published {board}: {incoming} {incoming_zone}"
          + (f" (disk was {disk} {disk_zone})" if disk else ""))


def cmd_render(args, path: Path) -> None:
    data = load(path)
    if getattr(args, "board", False):
        if getattr(args, "stale", False):
            # The tick's model-call gate: one id per line, exit 0 either way. Only rows the board
            # renders (`ordering` drops `done`, and backlogged rows follow it), because a done
            # row's summary is never shown.
            for task in board_order(data, path):
                if not summary_fresh(task):
                    print(task["id"])
            return
        _emit(board_rows(data, path), "board table")
        return
    ordered = ordering(data, path)
    tasks = {t["id"]: t for t in data["tasks"]}
    tiers = _tiers(data["priority_models"])
    lines = ["| Tier | Weight | Est (h) | Blocked (h) | State | Model | Node | Task |",
             "|---|---|---|---|---|---|---|---|"]
    for tier, task in enumerate_tasks_with_tier(ordered, tiers):
        weight, blocked = compute_weight(task, list(tasks.values()))
        lines.append(
            f"| {tier} | {weight:.2f} | {task['estimate_h']:.2f} | {sum(blocked.values()):.2f} | "
            f"{task['state']} | {task['model'] or '—'} | {task['node_cost'] or '—'} | "
            f"**{task['id']}** — {_cell(task['title'])} |")
    _emit(lines, "weighted table")


#: The state cell quotes this much of a row's note.  Whole notes prose measured 75 821 B across
#: the 23 open rows — an 82 136 B board — and every hourly tick read it before writing one census
#: row (2026-11-08).  The register keeps the full text, so the cell points at it instead of
#: copying it; `graph`'s `GRAPH_LABEL` truncates its own label the same way.
NOTE_BUDGET = 240


def status_cell(task: dict) -> str:
    """The board's status cell: the state and the next action it waits for, in one cell."""
    state = str(task.get("state") or "")
    action = NEXT_ACTION.get(state)
    return f"`{state}` · {action}" if action else state


def board_order(data: dict, path: Path | None = None) -> list[dict]:
    """The board's rows: the weighted ordering, then `backlogged` and `parking` rows by id.

    Neither has a weight slot; a parking row is rendered as a human queue, never schedulable.
    """
    return ordering(data, path) + sorted(
        (t for t in data["tasks"] if t.get("state") in ("backlogged", "parking")),
        key=lambda t: t["id"])


def board_rows(data: dict, path: Path | None = None) -> list[str]:
    """The STATUS.md `## Work queue` table, derived from the register.

    Columns are the board's own: job, node cost, blockers, holds, status, summary.  `blockers` is
    the task's `blocked_by` (what must clear first) and `holds` its `blocks` (what waits on it);
    `status` is `` `state` · next `` — the state and the action it waits for — and `backlogged`
    rows follow the weighted table by id, because the idea bucket takes no weight slot. The
    summary cell carries the row's stored `summary` when fresh, else the note's opening —
    `NOTE_BUDGET` characters, then a pointer to `queue.json` — because the note lives in exactly
    one place and a second whole copy is what made the board 82 KB.
    """
    tiers = _tiers(data["priority_models"])
    lines = ["| job | node cost | blockers | holds | status | summary |",
             "|---|---|---|---|---|---|"]
    for _tier, task in enumerate_tasks_with_tier(board_order(data, path), tiers):
        if summary_fresh(task):
            summary = task["summary"]
        else:
            summary = ""
            if task.get("notes"):
                note = task["notes"]
                if len(note) > NOTE_BUDGET:
                    note = note[:NOTE_BUDGET]
                    if note.count("`") % 2:  # cut inside a code span: drop the stub, not the pair count
                        note = note[:note.rindex("`")]
                    note += "… (full note: queue.json)"
                summary = f"— {note}"
            if task.get("evidence"):
                summary = f"{summary} — evidence: `{task['evidence']}`"
        lines.append(f"| `{task['id']}` — {_cell(task['title'])} | {task['node_cost'] or '—'} "
                     f"| {_cell(', '.join(task['blocked_by']) or '—')} "
                     f"| {_cell(', '.join(task['blocks']) or '—')} "
                     f"| {_cell(status_cell(task))} | {_cell(summary) or '—'} |")
    return lines


def _cell(text: str) -> str:
    """One line, no cell breakers: notes are prose and carry newlines and pipes."""
    return " ".join(str(text).split()).replace("|", r"\|")


# ---------------------------------------------------------------- dependency graph

#: The runner taxonomy (owner directive 2026-11-22): every open row shows EITHER the row that
#: blocks it or the runner that will drain it. A drainer is derived from the row, never stored.
FLEET_RUNNER = "fleet autofactory (queue mode)"
SESSION_RUNNER = "session director"
OWNER_RUNNER = "owner"

#: Node budget for `graph`: a 100-box diagram is unreadable, and it lands in an ~80 KB board.
GRAPH_BUDGET = 30
#: Hyphenated ids are long; with the connected view at ~9 nodes there is room for most of one.
GRAPH_LABEL = 60

#: One style-only rule, and not a colour: the renderer's theme owns fill and text, so the block
#: reads on light and dark alike. State is in the label text; the dashed stroke is a non-colour
#: channel (it also works for colour-blind readers) marking the owner-gated rows.
GRAPH_STYLE = ("no-recorded-edge", "stroke-dasharray: 4 3")


def _graph_label(text: str) -> str:
    text = " ".join(str(text).split()).replace('"', "'")
    return text if len(text) <= GRAPH_LABEL else text[:GRAPH_LABEL] + "…"


def runner_of(task: dict) -> str:
    """The runner that will drain this row, or "" when it waits on a blocker or is history.

    A `running` row is drained by whoever claimed it, and so is a `researching` or `authoring` row
    (the owner doing the preparation); a `scheduled` one by whoever it was assigned to, an `ask`
    by the owner. A queued row splits on whether a scheduler can boot it: a fleet row (`recipe` +
    `tp`) is autofactory's, everything else is session work. `blocked` has no runner — its edge
    is the blocker — and `backlogged` is exempt from the either/or rule until it is scoped.
    """
    state = task.get("state")
    if state in ("ask", "parking"):
        return OWNER_RUNNER
    if state in ("researching", "authoring"):
        return str(task.get("claimed_by") or "")
    if state == "running":
        return str(task.get("claimed_by") or "")
    if state == "scheduled":
        return str(task.get("scheduled_by") or "")
    if state == "queued":
        return FLEET_RUNNER if (task.get("recipe") is not None or task.get("tp") is not None) \
            else SESSION_RUNNER
    return ""


def undrained_rows(data: dict) -> list[str]:
    """Open rows with no live blocker and no runner — the graph's either/or defect (pure).

    A row that names neither cannot be drawn honestly: nothing says what holds it and nothing says
    who would run it. It is a lint-class defect, so `graph` names it and exits non-zero rather than
    drawing a box that asserts nothing. `backlogged` is exempt: it is the idea bucket, unowned by
    design, and its next action is `own`.
    """
    tasks = [t for t in data.get("tasks") or []
             if isinstance(t, dict) and t.get("state") not in ("done", "backlogged")]
    open_ids = {str(t.get("id")) for t in tasks}
    incoming = {str(child) for t in tasks for child in (t.get("blocks") or [])
                if str(child) in open_ids}
    return [str(t.get("id")) for t in tasks
            if str(t.get("id")) not in incoming and not runner_of(t)]


def graph_body(data: dict, max_nodes: int = GRAPH_BUDGET,
               all_rows: bool = False) -> tuple[list[str], list[str]]:
    """(the mermaid lines above the closing fence, warnings) for the open rows in `data`.

    A runner node's `· drains N` counts the open rows that runner would pick up — unblocked and
    unclaimed — not the rows a session holds; a blocked row is never counted there.

    One edge tier: `blocks` pairs between open rows. It used to have a second — `q<n> --> row`
    for a row whose prose cited an open question number — because on 2026-11-08 every blocked row
    stored `blocked_by: []` while its gate was a citation of `QUESTIONS.md`. Owner directive
    2026-11-22 replaced that: an owner question is an `ask` row, the waiting row is `blocked` on
    it, and `check` refuses a blocked row with no blocker — so the citation tier had nothing left
    to draw and was removed with the `questions` array it keyed on. A blocked row with no incoming
    edge is still drawn dashed (`no-recorded-edge`) by `--all`, which now means exactly what it
    says: the graph could not find the row's blocker.

    The default view draws the connected set only: rows taking part in an edge, in either
    direction, plus the questions they reach. On the 2026-11-08 register that is 9 nodes and
    6 edges instead of 27 boxes with 18 isolated -- a box wall reads as "nothing depends on
    anything", which is the failure this drawing exists to prevent. `--all` draws every open
    row, and the counts comment names how many the default left out, so an omission is visible
    in the raw markdown.

    Edges come from the blocking row's `blocks` only: `blocked_by` is a mirror `_relink`
    rewrites from it, and `validate` refuses one that disagrees -- so a mismatch is a register
    mid-edit, and it is warned about rather than drawn. A tick that records real edges moves
    `edges` in the counts line, which is how a sparse graph and a wrong one are told apart.
    """
    max_nodes = max(1, max_nodes)
    tasks = sorted((t for t in data.get("tasks") or []
                    if isinstance(t, dict) and t.get("state") != "done"),
                   key=lambda t: str(t.get("id")))
    open_ids = {str(t.get("id")) for t in tasks}
    backlog_ids = {str(t.get("id")) for t in tasks if t.get("state") == "backlogged"}
    warnings: list[str] = []

    row_edges: set[tuple[str, str]] = set()
    mirror: dict[str, set[str]] = {}
    for t in tasks:
        for child in t.get("blocks") or []:
            mirror.setdefault(child, set()).add(str(t.get("id")))
    for t in tasks:
        tid = str(t.get("id"))
        for child in t.get("blocks") or []:
            if child in open_ids:
                row_edges.add((tid, child))
    for t in tasks:
        tid = str(t.get("id"))
        stored = set(t.get("blocked_by") or []) & open_ids
        derived = mirror.get(tid, set()) & open_ids
        for parent in sorted(stored - derived):
            warnings.append(f"{parent} -> {tid}: in blocked_by, but {parent}.blocks does not name it")
        for parent in sorted(derived - stored):
            warnings.append(f"{parent} -> {tid}: in {parent}.blocks, but blocked_by does not name it")

    incoming = {target for _source, target in row_edges}
    blocked_ids = [str(t.get("id")) for t in tasks if t.get("state") == "blocked"]
    researching = sum(1 for t in tasks if t.get("state") == "researching")
    authoring = sum(1 for t in tasks if t.get("state") == "authoring")

    # Owner directive 2026-11-22: every open row shows either its blocker or its runner. A row in
    # `incoming` waits on another row; everything else is drained by a runner, and a row with
    # neither is a defect the caller must report rather than draw. `backlogged` is exempt: it is
    # the idea bucket, unowned by design.
    drainers: dict[str, list[str]] = {}
    undrained: list[str] = []
    for t in tasks:
        tid = str(t.get("id"))
        if tid in incoming or tid in backlog_ids:
            continue
        who = runner_of(t)
        if who:
            drainers.setdefault(who, []).append(tid)
        else:
            undrained.append(tid)
    drain_edges = {(who, tid) for who, rows in drainers.items() for tid in rows}

    participants = ({tid for edge in row_edges for tid in edge}
                    | {tid for _who, tid in drain_edges}
                    | set(undrained)) - backlog_ids
    drawn = tasks if all_rows else [t for t in tasks if str(t.get("id")) in participants]
    omitted = len(tasks) - len(drawn)

    counts = (f"{len(blocked_ids)} blocked, {len(backlog_ids)} backlogged, "
              f"{researching} researching, {authoring} authoring, "
              f"{len(row_edges)} blocker edge(s), {len(drain_edges)} drained")
    if drainers:
        counts += " by " + ", ".join(f"{who} ({len(rows)})" for who, rows in sorted(drainers.items()))
    if undrained:
        counts += f", {len(undrained)} with no blocker and no runner"
    if omitted:
        counts += f", {omitted} rows not drawn (--all)"

    classdef = f"  classDef {GRAPH_STYLE[0]} {GRAPH_STYLE[1]}"
    if not tasks:
        # A fence with only a classDef says nothing; the reader gets a node that says it.
        return (["flowchart LR", "  %% " + counts,
                 '  empty["no open rows in the register"]', classdef], warnings)
    if not drawn:
        return (["flowchart LR", "  %% " + counts,
                 '  empty["no edge recorded among the open rows; --all draws every row"]',
                 classdef], warnings)

    runner_names = sorted(drainers)
    task_budget = max(1, max_nodes - len(runner_names))
    nodes = [str(t.get("id")) for t in drawn]
    truncated = len(nodes) > task_budget
    shown = nodes[: task_budget - 1] if truncated else nodes
    hidden = nodes[len(shown):]
    payload = {str(t.get("id")): t for t in tasks}

    lines = ["flowchart LR", "  %% " + counts]
    if truncated:
        lines.append(f"  %% truncated: {len(shown)} task node(s) shown of {len(nodes)}")
    rname = {who: f"r{i}" for i, who in enumerate(runner_names, 1)}
    for who, key in rname.items():
        lines.append(f'  {key}["{_graph_label(who)} · drains {len(drainers[who])}"]')
    tname: dict[str, str] = {}
    for i, tid in enumerate(shown, 1):
        tname[tid] = f"t{i}"
        # `--all` draws the idea bucket dashed: it is open work with no blocker and no runner by
        # design, the same non-colour channel the defect rows use.
        gated = tid in undrained or tid in backlog_ids
        suffix = ":::" + GRAPH_STYLE[0] if gated else ""
        owner = " · no blocker, no runner" if tid in undrained else ""
        lines.append(f'  {tname[tid]}["{_graph_label(tid)} · {payload[tid].get("state")}{owner}"]{suffix}')
    if truncated:
        lines.append(f'  tn["… {len(hidden)} more open rows (see the table)"]')
    for source, target in sorted(row_edges):
        if source in tname and target in tname:
            lines.append(f"  {tname[source]} --> {tname[target]}")
    for who, tid in sorted(drain_edges):
        if tid in tname:
            lines.append(f"  {rname[who]} -.-> {tname[tid]}")
    lines.append(classdef)
    return lines, warnings


def cmd_graph(args, path: Path) -> None:
    """Print one fenced mermaid block, derived from the register (never from the board)."""
    data = load(path)
    body, warnings = graph_body(data, args.max_nodes, getattr(args, "all", False))
    for warning in warnings:
        print(f"task-queue: graph: blocked_by/blocks disagree — {warning}", file=sys.stderr)
    print("```mermaid")
    for line in body:
        print(line)
    print("```")
    missing = undrained_rows(data)
    if missing:
        raise QueueError(f"graph: {len(missing)} open row(s) with no live blocker and no runner: "
                         f"{', '.join(missing)} — every row must show what blocks it or what "
                         f"drains it")



TODO_ITEM_RE = re.compile(r"^\s*- \[ \] \*\*(.+?)\*\*")
QUEUE_MARK_RE = re.compile(r"<!--\s*queue:\s*([A-Za-z0-9._-]+)\s*-->")
ARCHIVE_FROZEN_RE = re.compile(r"<!--\s*archive-frozen:\s*([0-9a-f]{7,40})\s*-->")


def todo_added_since(root: Path, todo: Path, rev: str) -> list[str]:
    """Text of every line added to `todo` since `rev`, as a synthetic document.

    The bound exists because the frozen archive keeps its pre-freeze items with no markers:
    scanning the whole file reports a wall of grandfathered orphans forever, which cannot
    gate anything.  `git diff --unified=0` answers the only question that matters — did a
    new open item land in the archive instead of the register?
    """
    proc = subprocess.run(["git", "-C", str(root), "diff", "--unified=0", rev, "--",
                           str(todo.relative_to(root))],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise QueueError(f"git diff {rev} -- {todo}: {proc.stderr.strip()[:200]}")
    return [line[1:] for line in proc.stdout.splitlines()
            if line.startswith("+") and not line.startswith("+++")]


def todo_orphans(text: str, tasks: list[dict], offset: int = 0) -> tuple[list[tuple[int, str]], list[tuple[int, str, str]]]:
    """`(line, title)` for open TODO items with no live marker; `(line, title, id)` for dead ones.

    Fail-closed in the direction that matters: an item counts as covered only by an explicit
    `<!-- queue: <id> -->` marker, on the item's line or the line after it, naming a task that
    exists.  A marker naming a dead id is reported separately — a renamed task must not
    silently orphan the text it used to cover.
    """
    known = {t["id"] for t in tasks}
    orphans: list[tuple[int, str]] = []
    dead: list[tuple[int, str, str]] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        match = TODO_ITEM_RE.match(line)
        if not match:
            continue
        marker = QUEUE_MARK_RE.search(line)
        if marker is None and i + 1 < len(lines):
            marker = QUEUE_MARK_RE.search(lines[i + 1])
        if marker is None:
            orphans.append((i + 1, match.group(1)))
        elif marker.group(1) not in known:
            dead.append((i + 1, match.group(1), marker.group(1)))
    return orphans, dead




# ---------------------------------------------------------------- schema

def required_for(state: str) -> list[str]:
    """The fields a state requires beyond the base set (`REGISTER-DESIGN.md` §2)."""
    extra = {
        "researching": ["claimed_by", "claimed_at", "notes"],
        "authoring": ["claimed_by", "claimed_at", "notes"],
        "queued": ["recipe", "tp", "provenance", "evidence"],
        "scheduled": ["recipe", "tp", "provenance", "evidence", "scheduled_by", "scheduled_at",
                      "window"],
        "running": ["claimed_by", "claimed_at", "job_id", "recipe", "tp"],
        "blocked": ["blocked_by"],
        "ask": ["title"],
        "parking": ["notes", "provenance"],
        "backlogged": [],
        "done": [],
    }[state]
    return list(BASE_KEYS) + extra


def allowed_for(state: str) -> list[str]:
    allowed = set(BASE_KEYS) | set(CHECKPOINT_KEYS) | set(STATE_PERMITS[state])
    if state in CLAIM_STATES:
        allowed |= {"claimed_by", "claimed_at"}
    return sorted(allowed)


def schema_document() -> dict:
    """The one machine-readable contract, projected from the constants above."""
    every = set(BASE_KEYS) | set(UNIVERSAL_OPTIONAL)
    return {
        "states": list(STATES),
        "base_required": list(BASE_KEYS),
        "universal_optional": list(UNIVERSAL_OPTIONAL),
        "state_schema": {
            state: {
                "requires": sorted(required_for(state)),
                "permits": sorted(allowed_for(state)),
                "forbids": sorted(every - set(allowed_for(state))),
            } for state in STATES
        },
        "transitions": {state: list(targets) for state, targets in TRANSITIONS.items()},
        "terminal": ["done"],
        "predicates": {
            "estimate_h": "> 0 outside backlogged and done; >= 0 in backlogged",
            "recipe_resolution": "queued/scheduled/running recipes are tracked and present; "
                                 "researching/authoring recipes must not resolve",
            "claim": "claimed_by+claimed_at exactly on researching/authoring/running",
            "window": "scheduled_by+scheduled_at+window exactly on scheduled",
            "job_id": "only on running/done",
            "blocked_by": "derived from blocks; non-empty on blocked; empty on ask",
            "thread": "an open ask names its board thread (tN); only ask and done carry it; "
                      "every named thread resolves with `threads --live`",
            "parking": "owner-only: `update --state parking` requires --owner-approved <ref>, "
                       "recorded in provenance; parking leaves to backlogged or blocked, and the "
                       "scheduler never sees it",
            "summary": "summary carries summary_src and summary_at",
            "done_immutable": "repair never changes a done row's state, evidence or job_id",
        },
    }


def cmd_schema(args, path: Path) -> None:
    """Emit the machine-readable schema, write it, or check the committed copy."""
    body = json.dumps(schema_document(), indent=2, sort_keys=True) + "\n"
    target = Path(args.out) if getattr(args, "out", None) else path.parent / "queue.schema.json"
    if getattr(args, "check", False):
        try:
            current = target.read_text(encoding="utf-8")
        except OSError as exc:
            raise QueueError(f"schema: cannot read {target}: {exc}") from None
        if current != body:
            raise QueueError(f"schema: {target} does not match the tool's declared schema — "
                             f"run `task-queue.py schema --write` and review the diff")
        print(f"schema: {target} matches the tool's declared schema")
        return
    if getattr(args, "write", False):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        print(f"schema: wrote {target}")
        return
    print(body, end="")


# ---------------------------------------------------------------- audit / repair

def _now_stamp(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now(dt.UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value, default: str = "") -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _local_defects(task: dict, ctx: dict, path: Path | None) -> list[str]:
    """The row-local defects only (no mirror/dangling/cycle pass), for the repair fast path."""
    return [msg for _label, msg in _row_defects(task, str(task.get("id") or "?"), set(), ctx, path)]


def _repair_row(task: dict, ids: set[str], ctx: dict, path: Path | None,
                now: str) -> str:
    """Normalize one row toward its provable state, in place; return the reason ("" = untouched).

    Total by construction: every field is coerced to its declared type or dropped, the state is
    chosen from evidence (never guessed into a live state), and an unprovable row becomes
    `blocked` behind a `repair-<id>` ask row that names what is missing.
    """
    before_state = task.get("state")
    reasons: list[str] = []

    def note(text: str) -> None:
        reasons.append(text)

    # --- base fields -----------------------------------------------------
    title = task.get("title")
    if not isinstance(title, str) or not title.strip():
        task["title"] = _text(title) or str(task["id"])
        note("title defaulted from the id" if not _text(title) else "title coerced to a string")
    for field in ("model", "notes", "provenance"):
        if not isinstance(task.get(field), str):
            task[field] = _text(task.get(field))
            note(f"{field} coerced")
    est = task.get("estimate_h")
    if isinstance(est, bool) or not isinstance(est, (int, float)) or est < 0:
        task["estimate_h"] = 0.0 if before_state == "backlogged" else 0.5
        note("estimate_h defaulted")
    if task.get("node_cost") not in NODE_COSTS:
        task["node_cost"] = ""
        note("node_cost cleared")
    blocks = task.get("blocks")
    if not isinstance(blocks, list) or not all(isinstance(x, str) for x in blocks):
        task["blocks"] = [x for x in blocks if isinstance(x, str)] if isinstance(blocks, list) else []
        note("blocks normalized")
    task["blocked_by"] = [x for x in (task.get("blocked_by") or []) if isinstance(x, str)] \
        if isinstance(task.get("blocked_by"), list) else []

    # --- optional fields -------------------------------------------------
    for field in list(task):
        if field not in BASE_KEYS and field not in UNIVERSAL_OPTIONAL:
            task.pop(field)
            note(f"unknown field {field!r} dropped")

    def drop(*fields: str) -> None:
        for field in fields:
            task.pop(field, None)

    def keep_text(field: str) -> None:
        if field in task and not isinstance(task.get(field), str):
            if task[field] is None:
                task.pop(field, None)
            else:
                task[field] = str(task[field])
                note(f"{field} coerced")
    for field in ("evidence", "artifact", "claimed_by", "claimed_at", "scheduled_by",
                  "scheduled_at", "window", "job_id", "recipe"):
        keep_text(field)
    if "env" in task:
        env = task["env"]
        if not isinstance(env, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            task["env"] = {k: str(v) for k, v in env.items() if isinstance(k, str)} \
                if isinstance(env, dict) else {}
            note("env coerced")
        if not task["env"]:
            drop("env")
    if "tp" in task and (isinstance(task["tp"], bool) or task["tp"] not in TP_VALUES):
        drop("tp", "recipe", "env")
        note("tp/recipe dropped (tp is not 1/2/4)")
    if "recipe" in task and not (task["recipe"].startswith("recipes/")
                                 and task["recipe"].endswith(".yaml")):
        drop("recipe", "tp", "env")
        note("recipe dropped (not a recipes/**.yaml path)")
    if "recipe" in task and "tp" not in task:
        drop("recipe", "env")
        note("recipe dropped (no tp)")
    if "recipe" not in task and ("tp" in task or "env" in task):
        drop("tp", "env")
        note("tp/env dropped (no recipe)")
    if "env" in task and "recipe" not in task:
        drop("env")
    if "tp" in task and COST_NODES.get(task.get("node_cost")) != task["tp"]:
        task["node_cost"] = TP_COST[task["tp"]]
        note("node_cost derived from tp")
    if "memory_risky" in task and not isinstance(task["memory_risky"], bool):
        drop("memory_risky")
        note("memory_risky dropped (not a bool)")
    if "exclude_hosts" in task and (not isinstance(task["exclude_hosts"], list) or not all(
            isinstance(h, str) and h.strip() for h in task["exclude_hosts"])):
        drop("exclude_hosts")
        note("exclude_hosts dropped")
    if "summary" in task:
        if not isinstance(task["summary"], str) or not task["summary"].strip():
            drop("summary", "summary_src", "summary_at")
            note("summary dropped")
        else:
            if len(task["summary"]) > SUMMARY_MAX:
                task["summary"] = task["summary"][:SUMMARY_MAX]
                note("summary truncated")
            task["summary_src"] = summary_source(task)
            task["summary_at"] = now
    else:
        drop("summary_src", "summary_at")

    # --- choose the provable state --------------------------------------
    cur = before_state if before_state in STATES else None
    claim = _claim(task)
    window = _window(task)
    resolves = _resolves(task, ctx, path)
    if cur == "done":
        target = "done"
    elif cur == "running" and claim and present(task, "job_id") and resolves:
        target = "running"
    elif cur == "scheduled" and window and resolves and present(task, "evidence"):
        target = "scheduled"
    elif cur == "queued" and resolves and present(task, "evidence"):
        target = "queued"
    elif cur == "ask":
        target = "ask"          # the question is the row; work fields are stripped, not guessed
    elif cur == "parking":
        target = "parking"      # the operator parked it; repair never releases a parking lot
    elif cur == "blocked" and task.get("blocked_by"):
        target = "blocked"
    elif resolves and present(task, "evidence"):
        target = "queued"
    elif cur in ("researching", "authoring") and task["estimate_h"] > 0:
        target = cur
    elif task["estimate_h"] > 0:
        target = "authoring"
    elif cur == "backlogged":
        target = "backlogged"
    else:
        target = "blocked"

    if cur != target:
        if cur == "queued" and target == "authoring":
            note("queued without a bootable recipe — returned to authoring")
        elif cur is None:
            note(f"unknown state -> {target}")
        else:
            note(f"{before_state!r} -> {target}: the row does not satisfy {before_state!r}")
    task["state"] = target

    # --- strip what the target forbids, fill what it needs --------------
    for field in UNIVERSAL_OPTIONAL:
        if field in CHECKPOINT_KEYS or field not in task:
            continue
        if field not in STATE_PERMITS[target]:
            if present(task, field):
                note(f"{field} dropped (not permitted on {target})")
            task.pop(field)
    if target in CLAIM_STATES:
        if not claim:
            task["claimed_by"], task["claimed_at"] = "repair", now
            note("claim supplied")
    else:
        drop("claimed_by", "claimed_at")
    if target != "scheduled":
        drop("scheduled_by", "scheduled_at", "window")
    if target not in ("running", "done"):
        drop("job_id")
    if target in ("researching", "authoring") and "recipe" in task:
        drop("recipe", "tp", "env")
        note("recipe dropped (a resolving recipe belongs in queued)")
    if target in ("researching", "authoring"):
        if not str(task.get("notes") or "").strip():
            task["notes"] = "repair: prepared from an invalid row"
            note("notes supplied")
        if not str(task.get("provenance") or "").strip():
            task["provenance"] = f"repair: {now[:10]}"
            note("provenance supplied")
    if target == "queued":
        if not str(task.get("provenance") or "").strip():
            task["provenance"] = f"repair: {now[:10]}"
            note("provenance supplied")
        if not str(task.get("artifact") or "").strip():
            task["artifact"] = str(task.get("recipe"))
            note("artifact set from the recipe")
    if target == "blocked":
        if not task.get("blocked_by"):
            ask_id = f"repair-{task['id']}"
            while ask_id in ids:
                ask_id += "-x"
            ids.add(ask_id)
            ctx["new_asks"].append({
                "id": ask_id, "title": f"Repair: {task['id']} needs a decision",
                "estimate_h": 0.5, "blocks": [task["id"]], "blocked_by": [],
                "state": "ask", "model": "", "node_cost": "",
                "notes": f"repair: {task['id']} proves no live state",
                "provenance": f"repair: {now[:10]}",
            })
            note(f"blocked on {ask_id}: the row proves no live state")
    # The reason belongs on the row it repairs.
    reason = "; ".join(reasons) or "fields normalized"
    if reasons and target != "done":
        task["notes"] = f"{_text(task.get('notes'))} | repair: {reason}"[:4000]
    return reason if (cur != target or reasons) else ""


def repair_plan(data: dict, path: Path | None = None,
                now: dt.datetime | None = None) -> tuple[list[dict], list[tuple[str, str, str, str]]]:
    """(repaired tasks, moves) — one in-memory plan; nothing is written here.

    `moves` is `(row, current state, correct state, reason)`.  A valid row is carried through
    untouched (the fast path), so a second run is a no-op; `done` state/evidence/job id are never
    changed.  Two passes: the first corrects rows, the relink can invalidate a stale `blocked`
    row, and the second corrects what the relink exposed.
    """
    tasks = data.get("tasks")
    if not isinstance(tasks, list):
        raise QueueError("repair: the register has no 'tasks' list — nothing to repair")
    for i, task in enumerate(tasks):
        if not isinstance(task, dict) or not isinstance(task.get("id"), str) \
                or not task["id"].strip():
            raise QueueError(f"repair: tasks[{i}] has no id — repair cannot invent a row identity")
    ids = [t["id"] for t in tasks]
    if len(set(ids)) != len(ids):
        raise QueueError("repair: the register has duplicate ids — repair cannot invent a row "
                         "identity")
    before = copy.deepcopy(tasks)
    now_s = _now_stamp(now)
    ctx: dict = {"new_asks": []}
    reasons: dict[str, str] = {}
    for _pass in range(2):
        for task in tasks:
            if not _local_defects(task, ctx, path):
                continue
            reason = _repair_row(task, {t["id"] for t in tasks}, ctx, path, now_s)
            if reason:
                reasons[task["id"]] = reason
        added = ctx["new_asks"][:]
        ctx["new_asks"].clear()
        for ask in added:
            reasons[ask["id"]] = "repair hold created"
        tasks.extend(added)
        known = {t["id"] for t in tasks}
        asks = {t["id"] for t in tasks if t.get("state") == "ask"}
        for task in tasks:
            blocks = [ref for ref in (task.get("blocks") or []) if ref in known
                      and not (ref in asks and task["id"] not in asks)]
            if blocks != task.get("blocks"):
                reasons[task["id"]] = "; ".join(
                    part for part in (reasons.get(task["id"]), "edge dropped") if part)
                task["blocks"] = blocks
        _relink(tasks)
    moves: list[tuple[str, str, str, str]] = []
    for old, new in zip(before, tasks):
        if old != new:
            moves.append((new["id"], str(old.get("state")), str(new.get("state")),
                          reasons.get(new["id"], "state/fields corrected")))
    for new in tasks[len(before):]:
        moves.append((new["id"], "-", str(new.get("state")),
                      reasons.get(new["id"], "repair hold created")))
    return tasks, moves


def _dedupe(values: list) -> list:
    seen: list = []
    for value in values:
        if value not in seen:
            seen.append(value)
    return seen


def cmd_audit(args, path: Path) -> None:
    """Report every schema violation; exit 1 when the register is invalid (`repair` fixes it)."""
    data = load(path)
    found = defects(data, path)
    rows = len(data.get("tasks") or [])
    for label, reason in found:
        print(f"{label}: {reason}")
    print(f"audit: {len(found)} defect(s) in {rows} row(s)")
    if found:
        raise QueueError(f"register invalid: run `repair --apply` (dry-run first) to correct "
                         f"{len(found)} defect(s)")


def cmd_repair(args, path: Path) -> None:
    """Plan (default) or apply the total repair: one read, one plan, one validated write."""
    data = load(path)
    tasks, moves = repair_plan(data, path)
    payload = {"priority_models": data["priority_models"], "tasks": tasks}
    found = defects(payload, path)
    if found:
        raise QueueError(f"repair could not make the register valid: {found[0][0]}: "
                         f"{found[0][1]} (a repair bug, not a row defect)")
    print(f"{'row':<44} {'current':<12} {'correct':<12} reason")
    for row, current, correct, reason in moves:
        print(f"{row:<44} {current:<12} {correct:<12} {reason}")
    if not args.apply:
        print(f"repair: {len(moves)} move(s) planned; nothing written (pass --apply)")
        return
    if not moves:
        print("repair: nothing to fix")
        return
    data["tasks"] = tasks
    _save(path, data, tasks, row="repair")
    print(f"repair: wrote {len(moves)} move(s) in one validated write")


def repo_root(path: Path) -> Path:
    proc = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
                          capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise QueueError(f"not a git worktree: {path}")
    return Path(proc.stdout.strip())


def cmd_orphans(args, path: Path) -> None:
    data = load(path)
    tasks = validate(data, path)
    todo = Path(args.todo)
    try:
        text = todo.read_text(encoding="utf-8")
    except OSError as exc:
        raise QueueError(f"cannot read --todo {todo}: {exc}") from None
    since = getattr(args, "since", None)
    if since is None:
        marker = ARCHIVE_FROZEN_RE.search(text)
        since = marker.group(1) if marker else None
    if since:
        absolute = todo.resolve()
        text = "\n".join(todo_added_since(repo_root(absolute), absolute, since))
        allow = 0
    else:
        allow = max(0, getattr(args, "allow", 0))
    orphans, dead = todo_orphans(text, tasks)
    for line, title in orphans:
        print(f"{todo}:{line}: open item has no queue row — {title}")
    for line, title, ref in dead:
        print(f"{todo}:{line}: marker names unknown task {ref!r} — {title}")
    print(f"{todo}: {len(orphans)} orphan(s) (allowed {allow}), {len(dead)} dead marker(s), "
          f"{len(tasks)} task(s)")
    # The bound is the cutover: the archive carries its pre-freeze items with no marker, so the
    # gate is *growth*, not presence.  A dead marker always fails — a renamed task must not
    # silently orphan the text its old marker covered.
    if len(orphans) > allow or dead:
        raise QueueError(f"{todo}: {len(orphans)} orphan(s) exceeds the allowed {allow}" if dead == []
                         else f"{todo}: {len(dead)} marker(s) name an unknown task")


# ---------------------------------------------------------------- entry point

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="task-queue.py", description=__doc__.splitlines()[0])
    parser.add_argument("--file", default=str(DEFAULT_QUEUE), help=f"queue JSON (default {DEFAULT_QUEUE})")
    sub = parser.add_subparsers(dest="command", required=True)

    p_add = sub.add_parser("add", help="add a task")
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--state", choices=ADD_STATES, default="queued",
                       help="backlogged (an unscoped idea, estimate defaults to 0), queued "
                            "(default) or ask (an owner question as its own root row)")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--estimate-h", type=float,
                       help="the task's cost; required unless --state backlogged")
    p_add.add_argument("--blocks", default="", help="comma-separated ids this task blocks")
    p_add.add_argument("--model", default="")
    p_add.add_argument("--node-cost", default="")
    p_add.add_argument("--notes", default="")
    p_add.add_argument("--provenance", default="")
    p_add.add_argument("--evidence", default="", help="receipt path that proves the task landed")
    p_add.add_argument("--artifact", help="the file the authoring phase produced")
    p_add.add_argument("--window", help="dispatcher assignment slot; requires --state scheduled")
    p_add.add_argument("--job-id", help="the literal sparkrun task id; requires --state running")
    p_add.add_argument("--blocked-by", default="", help="comma-separated ids that block this task")
    p_add.add_argument("--recipe", help="bootable row: tracked `recipes/<lane>/<arm>.yaml` path")
    p_add.add_argument("--tp", type=int, help="bootable row: nodes the arm takes (1/2/4), must match --node-cost")
    p_add.add_argument("--memory-risky", dest="memory_risky", action="store_true", default=None,
                       help="placement: this shape is memory-risky (default: derived from --node-cost)")
    p_add.add_argument("--no-memory-risky", dest="memory_risky", action="store_false",
                       help="placement: this shape is safe even on a risky node")
    p_add.add_argument("--exclude-hosts", metavar="HOST[,HOST]",
                       help="placement: nodes a lease must not use")
    p_add.add_argument("--env", action="append", metavar="KEY=VALUE",
                       help="bootable row: environment override for the launch (repeatable)")
    p_add.add_argument("--summary", help="the board cell for this row (fresh until state/notes/evidence change)")
    p_add.add_argument("--thread", help="board thread id the ask was announced under (requires --state ask)")
    p_add.set_defaults(fn=cmd_add)
    p_upd = sub.add_parser("update", help="update fields / claim (--claimed-by stamps claimed_at)")
    p_upd.add_argument("--id", required=True)
    p_upd.add_argument("--title")
    p_upd.add_argument("--estimate-h", type=float)
    p_upd.add_argument("--blocks", default=None, help="comma-separated ids this task blocks")
    p_upd.add_argument("--model")
    p_upd.add_argument("--node-cost")
    p_upd.add_argument("--notes")
    p_upd.add_argument("--provenance")
    p_upd.add_argument("--evidence", help="receipt path that proves the task landed")
    p_upd.add_argument("--artifact", help="the file the authoring phase produced")
    p_upd.add_argument("--window",
                       help="dispatcher assignment slot: requires --state scheduled; cleared on any exit")
    p_upd.add_argument("--job-id",
                       help="the literal sparkrun task id: requires --state running; kept on done")
    p_upd.add_argument("--claimed-by")
    p_upd.add_argument("--scheduled-by",
                       help="dispatcher identity: requires --state scheduled; cleared on any exit")
    p_upd.add_argument("--recipe")
    p_upd.add_argument("--tp", type=int)
    p_upd.add_argument("--env", action="append", metavar="KEY=VALUE",
                       help="bootable row: merge KEY=VALUE pairs into `env` (repeatable)")
    p_upd.add_argument("--memory-risky", dest="memory_risky", action="store_true", default=None,
                       help="placement: mark the shape memory-risky (tri-state; unset leaves it)")
    p_upd.add_argument("--no-memory-risky", dest="memory_risky", action="store_false",
                       help="placement: mark the shape safe on a risky node")
    p_upd.add_argument("--exclude-hosts", metavar="HOST[,HOST]",
                       help="placement: replace the row's excluded-host list")
    p_upd.add_argument("--thread",
                       help="board thread id: an `ask` requires one, and a `done` ask keeps it")
    p_upd.add_argument("--state", choices=STATES)
    p_upd.add_argument("--owner-approved", metavar="REF",
                       help="parking is owner-only: where the owner approved it (required "
                            "with --state parking)")
    p_upd.add_argument("--unset", action="append", metavar="FIELD[,FIELD]",
                       help="delete optional keys from the row before validation, so a red register "
                            "can be repaired (repeatable; required fields are refused)")
    p_upd.set_defaults(fn=cmd_update)
    for name, state in (("done", "done"), ("block", "blocked"), ("unblock", "queued")):
        p = sub.add_parser(name, help={"done": "mark done (drops out of the ordering)",
                                       "block": "flip state to blocked (external gate)",
                                       "unblock": "flip state back to queued"}[name])
        p.add_argument("--id", required=True)
        p.add_argument("--estimate-h", type=float)
        p.add_argument("--title")
        p.add_argument("--model")
        p.add_argument("--node-cost")
        p.add_argument("--notes")
        p.add_argument("--provenance")
        p.add_argument("--evidence", help="receipt: required to close a running row, `retired:` "
                                          "to retire a pre-running one")
        p.add_argument("--claimed-by")
        p.add_argument("--blocks", default=None, help="comma-separated ids this task blocks")
        p.set_defaults(fn=None, _fixed_state=state)
    sub.add_parser("render", help="markdown table for TODO/STATUS").set_defaults(fn=cmd_render)
    p_board = sub.choices["render"]
    p_board.add_argument("--board", action="store_true",
                         help="emit the STATUS.md `## Work queue` table instead of the weighted one")
    p_board.add_argument("--stale", action="store_true",
                         help="with --board: print one id per line for rows whose summary is missing "
                              "or no longer matches their state/notes/evidence (exit 0 either way)")
    p_sum = sub.add_parser("summarize", help="write a row's board summary and its source hash")
    p_sum.add_argument("--id", required=True)
    p_sum.add_argument("--summary", required=True, help="the cell text; `-` reads stdin")
    p_sum.set_defaults(fn=cmd_summarize)
    sub.add_parser("migrate-summary",
                   help="recompute every derived summary source hash (prose untouched)"
                   ).set_defaults(fn=cmd_migrate_summary)
    p_graph = sub.add_parser("graph", help="fenced mermaid diagram of the open work, from the register")
    # SUPPRESS, not None: the subparser parses into the same namespace, so a plain default
    # here overwrites the value the parent already parsed from `--file X graph` -- measured
    # 2026-11-08: that order silently read the default register and drew a plausible diagram
    # from the wrong file.
    p_graph.add_argument("--file", default=argparse.SUPPRESS,
                         help=f"queue JSON (default {DEFAULT_QUEUE}); the global --file works too")
    p_graph.add_argument("--all", action="store_true",
                         help="draw every open row, not only the rows taking part in an edge")
    p_graph.add_argument("--max-nodes", type=int, default=GRAPH_BUDGET,
                         help=f"node budget; the remainder collapses into one node "
                              f"(default {GRAPH_BUDGET})")
    p_graph.set_defaults(fn=cmd_graph)
    p_orph = sub.add_parser("orphans", help="open TODO items with no live queue row")
    p_orph.add_argument("--todo", default="mad-science/TODO.md", help="the archive to scan")
    p_orph.add_argument("--allow", type=int, default=0,
                        help="grandfathered orphans tolerated (the archive's frozen count, 52)")
    p_orph.add_argument("--since", default=None,
                        help="bound the scan at a rev: only items ADDED since it are orphans "
                             "(default: the archive-frozen marker in the file, else unbounded)")
    p_orph.set_defaults(fn=cmd_orphans)
    p_schema = sub.add_parser("schema", help="emit, write or check the machine-readable register schema")
    p_schema.add_argument("--write", action="store_true",
                          help="write <register dir>/queue.schema.json")
    p_schema.add_argument("--check", action="store_true",
                          help="fail when the committed schema differs from the declared one")
    p_schema.add_argument("--out", help="schema path (default <register dir>/queue.schema.json)")
    p_schema.set_defaults(fn=cmd_schema)
    sub.add_parser("audit", help="report every schema violation; exit 1 when any"
                   ).set_defaults(fn=cmd_audit)
    p_rep = sub.add_parser("repair", help="plan (default) or --apply the one-pass total repair")
    p_rep.add_argument("--apply", action="store_true", help="write the repaired register once")
    p_rep.set_defaults(fn=cmd_repair)
    p_w = sub.add_parser("weight", help="explain one task's arithmetic")
    p_w.add_argument("--id", required=True)
    p_w.set_defaults(fn=cmd_weight)
    p_queue = sub.add_parser("queue", help="print the ordered queue with computed weights")
    p_queue.add_argument("--json", action="store_true",
                         help="the same ordering as JSON (a scheduler's plan source)")
    p_queue.set_defaults(fn=cmd_queue)
    sub.add_parser("questions", help="open owner questions from the register").set_defaults(fn=cmd_questions)
    sub.add_parser("check", help="validate: ids, refs, cycles, estimates").set_defaults(fn=cmd_check)
    p_threads = sub.add_parser("threads",
                               help="resolve every register thread id against the live board")
    p_threads.add_argument("--live", nargs="?", const="", default=None,
                           help="open thread ids from `viboard list`; omit the value to scan "
                                "every open ask for a named thread")
    p_threads.add_argument("--closed", nargs="?", const="", default=None,
                           help="closed thread ids: a closed thread is answered; omit the value "
                                "to scan every open ask")
    p_threads.set_defaults(fn=cmd_threads)
    p_lint = sub.add_parser("lint", help="markdown that will not render (tables, fences)")
    p_lint.add_argument("paths", nargs="*", default=None,
                        help=f"markdown files (default {DEFAULT_BOARD})")
    p_lint.add_argument("--jobs", metavar="EVIDENCE",
                        help="also check the register's running rows against a census evidence file")
    p_lint.set_defaults(fn=cmd_lint)
    p_pub = sub.add_parser("publish", help="write a board from stdin unless the one on disk is newer")
    p_pub.add_argument("--board", default=str(DEFAULT_BOARD), help=f"board file (default {DEFAULT_BOARD})")
    p_pub.add_argument("--expect-sha", default=None,
                       help="sha256 of the board this composition was read from; refuse when the file "
                            "on disk moved (guards a peer's in-place edit carrying the same title)")
    p_pub.add_argument("--expect-remote-sha", default=None,
                       help="sha256 of the board at --remote-ref; refuse when a peer published after "
                            "your read — the disk sha above cannot see that (fetch first)")
    p_pub.add_argument("--remote-ref", default="origin/main",
                       help="ref the remote board is read from (default origin/main)")
    p_pub.add_argument("--base", default="",
                       help="board file you read before composing: a non-blank line a peer added "
                            "after it must survive into stdin, or the publish exits 3")
    p_pub.add_argument("--lock", default=".local/status-board.lock",
                       help="lock file shared with every other board writer (default .local/status-board.lock)")
    p_pub.add_argument("--lock-wait", type=float, default=90.0,
                       help="seconds to wait for the lock before refusing (default 90)")
    p_pub.set_defaults(fn=cmd_publish)

    args = parser.parse_args(argv)
    # A subparser that redefines `--file` (graph) overwrites the global value with its default.
    path = Path(args.file or DEFAULT_QUEUE)
    try:
        if getattr(args, "_fixed_state", None):
            args.state = args._fixed_state
            cmd_update(args, path)
        else:
            args.fn(args, path)
    except QueueError as exc:
        print(f"task-queue: {exc}", file=sys.stderr)
        return exc.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main())