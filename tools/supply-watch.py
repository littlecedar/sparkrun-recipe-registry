#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep the authoring line supplied: size bootable capacity against the claimable fleet.

Why this exists.  A fleet is only as busy as the register's bootable `queued` rows, and those only
exist once preparation ran.  When nobody promotes an idea out of `backlogged`, the authoring runner
has nothing in `researching`/`authoring` to drain and the nodes idle -- the supply gap this closes.

The read.  Claimable hosts are the fleet file's `research:` list (`--fleet`, default
`.local/fleet.yaml`) minus every holder: a declared window, an autofactoryd lease, a legacy
fleet-lease ledger record, a fence (via `tools/queue-drip.py --free-hosts`, which owns those gates), and any
host with a container (`ssh red@<host> docker ps -aq`; an unreadable host is not claimable).  When
the register is not bootable-supplied, the run prints why and promotes nothing.

The decision.  Bootable capacity = `queued` rows that resolve (recipe + tp) plus preparing
`researching`/`authoring` rows, in nodes (`single`=1, `pair`=2, `quartet`=4).  When that is below
the claimable host count, the lightest eligible `backlogged` rows (estimate > 0, a bootable
node_cost, provenance) are promoted to `authoring`, claimed by `supply-watch`, until capacity
covers the fleet.  Rows already preparing count, so a second run promotes nothing: the operation
is idempotent.  Promotion writes through `tools/task-queue.py` (the one writer) and retries its
compare-and-swap refusal with a fresh read instead of overwriting a peer.

Usage:
    tools/supply-watch.py --dry-run
    tools/supply-watch.py --nodes <a>,<b>        # explicit hosts, skip the fleet gates
Exit: 0 clean (including "nothing to promote"), 1 a promotion was refused, 2 unusable register
      or fleet read.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
COST_NODES = {"single": 1, "pair": 2, "quartet": 4}
PREP_STATES = ("researching", "authoring")
BOOTABLE_SET = ("queued", "scheduled", "running")
STALE_WRITE = "changed on disk since this command read it"


class SupplyError(RuntimeError):
    """The read cannot answer; promote nothing rather than guess."""


def iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def journal(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": iso(), **entry}, ensure_ascii=False) + "\n")


def load_register(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SupplyError(f"register not found: {path}") from None
    except (OSError, ValueError) as exc:
        raise SupplyError(f"register cannot be read: {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise SupplyError(f"{path}: top level must be an object with a 'tasks' list")
    return data


def capacity(tasks: list[dict]) -> tuple[int, int]:
    """(bootable queued nodes, preparing nodes) — the supply already in the line."""
    queued = sum(COST_NODES[t["node_cost"]] for t in tasks
                 if isinstance(t, dict) and t.get("state") == "queued"
                 and isinstance(t.get("recipe"), str) and t.get("tp") in (1, 2, 4)
                 and t.get("node_cost") in COST_NODES)
    preparing = sum(COST_NODES[t["node_cost"]] for t in tasks
                    if isinstance(t, dict) and t.get("state") in PREP_STATES
                    and t.get("node_cost") in COST_NODES)
    return queued, preparing


def eligible(task: dict) -> bool:
    """A backlogged idea that can become a bootable arm: cost, shape and provenance are there."""
    return (isinstance(task, dict) and task.get("state") == "backlogged"
            and isinstance(task.get("estimate_h"), (int, float))
            and not isinstance(task.get("estimate_h"), bool) and task["estimate_h"] > 0
            and task.get("node_cost") in COST_NODES
            and str(task.get("provenance") or "").strip() != "")


def promote_plan(tasks: list[dict], claimable: int) -> list[dict]:
    """The eligible rows to promote, lightest first, until capacity covers the hosts."""
    queued, preparing = capacity(tasks)
    covered = queued + preparing
    if covered >= claimable:
        return []
    picks = sorted((t for t in tasks if eligible(t)),
                   key=lambda t: (t["estimate_h"], str(t["id"])))
    chosen = []
    for task in picks:
        if covered >= claimable:
            break
        chosen.append(task)
        covered += COST_NODES[task["node_cost"]]
    return chosen


def probe_free(host: str, timeout: int = 15) -> tuple[bool, str]:
    """(claimable, why not). A stopped container consumes nothing and does not hold a host.

    Only a running container blocks: the GPU is the resource, and an exited relay or a reaped
    arm's leftover keeps no allocation. The stopped count is logged once per host so the
    decision is visible rather than silent.
    """
    try:
        proc = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
                               f"red@{host}", "docker ps -q; echo '---'; docker ps -aq | wc -l"],
                              capture_output=True, text=True, timeout=timeout + 5)
    except (subprocess.SubprocessError, OSError) as exc:
        return False, f"ssh to {host} failed: {exc}"
    if proc.returncode != 0:
        return False, f"docker ps on {host} exited {proc.returncode}"
    running_part, _, total_part = proc.stdout.partition("---")
    running = running_part.split()
    if running:
        return False, f"{host} carries {len(running)} running container(s)"
    try:
        stopped = int(total_part.strip().splitlines()[-1])
    except (ValueError, IndexError):
        stopped = 0
    if stopped:
        print(f"host-free: {host} ({stopped} stopped container(s) ignored)")
    return True, ""


def claimable_hosts(ctx: dict, args) -> tuple[list[str], list[str]]:
    """(hosts with no container and no holder, why each other host is not claimable)."""
    if args.nodes:
        hosts = [host.strip() for host in args.nodes.split(",") if host.strip()]
    else:
        proc = subprocess.run([sys.executable, "-B", str(ctx["drip"]),
                               "--free-hosts", "--config", str(args.fleet),
                               "--ledger", str(args.ledger),
                               *(["--factory-url", args.factory_url] if args.factory_url else [])],
                              cwd=str(ctx["root"]), capture_output=True, text=True)
        if proc.returncode == 2:
            raise SupplyError((proc.stderr or proc.stdout).strip() or "queue-drip refused the read")
        if proc.returncode == 3:
            return [], [line for line in (proc.stdout + proc.stderr).splitlines() if line.strip()]
        hosts = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    free, reasons = [], []
    for host in hosts:
        ok, why = probe_free(host)
        (free if ok else reasons).append(host if ok else why)
    return free, reasons


def mutate(ctx: dict, argv: list[str], attempts: int = 4) -> tuple[int, str]:
    """One transition through the writer; retry its CAS refusal, never overwrite it."""
    delay = 0.5
    for attempt in range(1, attempts + 1):
        proc = subprocess.run([sys.executable, "-B", str(ctx["queue"]),
                               "--file", str(ctx["register"]), *argv],
                              cwd=str(ctx["root"]), capture_output=True, text=True)
        text = (proc.stdout + proc.stderr).strip()
        if proc.returncode == 0:
            return 0, text
        if STALE_WRITE not in text or attempt == attempts:
            return proc.returncode, text
        journal(ctx["journal"], {"retry": attempt, "refusal": text.splitlines()[0]})
        time.sleep(delay)
        delay *= 2
    raise SupplyError("unreachable: the retry loop always returns")


def try_lock(handle) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def run(ctx: dict, args) -> int:
    data = load_register(ctx["register"])
    tasks = [t for t in data["tasks"] if isinstance(t, dict)]
    free, reasons = claimable_hosts(ctx, args)
    for why in reasons:
        print(f"supply: {why}")
    queued, preparing = capacity(tasks)
    picks = promote_plan(tasks, len(free))
    total = queued + preparing
    print(f"supply: {len(free)} claimable host(s); {queued} bootable + {preparing} preparing = "
          f"{total} node(s) in the line"
          + (f"; short {max(0, len(free) - total)}" if total < len(free) else ""))
    if not picks:
        print("supply: nothing to promote")
        return 0
    failures = 0
    for task in picks:
        argv = ["update", "--id", task["id"], "--state", "authoring",
                "--claimed-by", "supply-watch"]
        if not str(task.get("notes") or "").strip():
            argv += ["--notes", f"supply-watch: author the recipe for a {task['node_cost']} host slot"]
        if args.dry_run:
            print(f"supply: would promote {task['id']} ({task['node_cost']}, "
                  f"estimate {task['estimate_h']}h)")
            continue
        rc, text = mutate(ctx, argv)
        if rc != 0:
            failures += 1
            print(f"supply: {task['id']}: promotion refused: "
                  f"{text.splitlines()[0] if text else rc}", file=sys.stderr)
            continue
        print(f"supply: promoted {task['id']} ({task['node_cost']}) -> authoring")
        journal(ctx["journal"], {"row": task["id"], "recipe": task.get("recipe"),
                                 "node_cost": task["node_cost"], "claimable": len(free),
                                 "queued": queued, "preparing": preparing})
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Size the bootable queue against the fleet.")
    parser.add_argument("--repo", default=str(REPO), help=f"registry checkout (default {REPO})")
    parser.add_argument("--file", default=None, help="register (default <repo>/mad-science/queue.json)")
    parser.add_argument("--fleet", default=None, help="fleet file (default <repo>/.local/fleet.yaml)")
    parser.add_argument("--ledger", default=None, help="lease ledger (default <repo>/.local/fleet-leases.json)")
    parser.add_argument("--factory-url",
                        default=os.environ.get("AUTOFACTORY_URL")
                        or os.environ.get("AUTOFACTORY_BOARD_API_URL", ""),
                        help="autofactoryd base URL whose leases and fences hold hosts "
                             "(default $AUTOFACTORY_URL)")
    parser.add_argument("--nodes", help="explicit host list; skips the fleet-holder gates")
    parser.add_argument("--dry-run", action="store_true", help="print the decision, write nothing")
    args = parser.parse_args(argv)
    root = Path(args.repo).expanduser()
    ctx = {
        "root": root,
        "register": Path(args.file).expanduser() if args.file
        else root / "mad-science" / "queue.json",
        "queue": root / "tools" / "task-queue.py",
        "drip": root / "tools" / "queue-drip.py",
        "journal": root / ".local" / "supply-watch.jsonl",
        "lock": root / ".local" / "supply-watch.lock",
    }
    args.fleet = Path(args.fleet) if args.fleet else root / ".local" / "fleet.yaml"
    args.ledger = Path(args.ledger) if args.ledger else root / ".local" / "fleet-leases.json"
    try:
        if not ctx["queue"].is_file():
            raise SupplyError(f"{ctx['queue']} is missing: not a registry checkout")
        if args.dry_run:
            return run(ctx, args)
        ctx["lock"].parent.mkdir(parents=True, exist_ok=True)
        with open(ctx["lock"], "a+", encoding="utf-8") as handle:
            if not try_lock(handle):
                print("supply: another watcher holds the lock; skipped")
                return 0
            return run(ctx, args)
    except SupplyError as exc:
        print(f"supply: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
