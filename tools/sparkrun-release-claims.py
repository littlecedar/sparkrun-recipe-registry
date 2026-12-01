#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Release sparkrun execution claims whose owning process has exited.

Why this exists.  Every mutating sparkrun operation records one row per
destination in `<config>/operations.sqlite3` (`core/coordination.py:
reserve_resources`) and deletes it in a `finally`.  The row names the claiming
process by pid + boot id + start time, so a holder that dies by a signal -- a
launch killed at a tool timeout, a foreground `ssh` run that loses its session --
never runs the delete, and the row stays forever: there is no TTL and no sweep.
A stale row is not a warning, it is a refusal: the conflict rule
(`coordination.py:109`) makes any `*` row conflict with every later request, so
one exited launcher blocks `sparkrun stop` and every launch on the fleet until
somebody reconciles it by owner id (`sparkrun daemon resources reconcile <id>
--acknowledge-effects`).

Doing that by hand is what this tool automates, with the one guard an operator
cannot forget: it reconciles an owner only when its recorded process identity is
provably dead, and never touches a claim whose owner is alive or whose identity
cannot be read.  `--task` answers the question the launcher actually asks --
"would the stop I am about to run be refused?" -- by checking live claims
against the job's recorded hosts.

Usage:
    tools/sparkrun-release-claims.py                    # release every dead owner
    tools/sparkrun-release-claims.py --dry-run          # print the plan, change nothing
    tools/sparkrun-release-claims.py --task <id>        # fail (1) if a live claim blocks it
    tools/sparkrun-release-claims.py --json             # machine-readable

Exit: 0 nothing to release (or everything released), 1 a live claim blocks the
named task, 2 the claim store could not be read or a release did not take
(fail closed).  Stdlib only, like every tool here.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

PROC = Path("/proc")
STATE_DB = "operations.sqlite3"
RECONCILE = ("daemon", "resources", "reconcile")
#: Keys sparkrun writes into `reservations.process` on Linux
#: (`core/process_identity.py`); anything else cannot be compared and is left alone.
IDENTITY_KEYS = ("pid", "boot", "created")


class Unreadable(Exception):
    """The claim store could not be read or a release did not take."""


def _sparkrun_dir(env_var: str, home_suffix: str) -> Path:
    base = os.environ.get(env_var)
    return (Path(base) if base else Path.home() / home_suffix) / "sparkrun"


def default_root() -> Path:
    return _sparkrun_dir("XDG_CONFIG_HOME", ".config")


def default_cache() -> Path:
    return _sparkrun_dir("XDG_CACHE_HOME", ".cache")


def boot_id() -> str:
    return (PROC / "sys/kernel/random/boot_id").read_text().strip()


def live_identity(pid: int) -> dict | None:
    """The process's sparkrun identity, or None when it is gone or a zombie."""
    try:
        fields = (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return None
    if not fields or fields[0] in {"Z", "X"}:
        return None
    return {"pid": pid, "boot": boot_id(), "created": fields[19]}


def command(pid: int) -> str | None:
    """Best-effort argv, for a message only."""
    try:
        parts = (PROC / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None
    return " ".join(part.decode(errors="replace") for part in parts if part) or None


def claim_state(stored) -> str:
    """'alive', 'dead', or 'unknown' (never reconciled)."""
    if not isinstance(stored, dict) or not all(key in stored for key in IDENTITY_KEYS):
        return "unknown"
    pid = stored["pid"]
    if not isinstance(pid, int) or pid <= 0 or not (PROC / "self/stat").exists():
        return "unknown"
    live = live_identity(pid)
    if live is None:
        return "dead"
    return "alive" if all(live[key] == stored[key] for key in IDENTITY_KEYS) else "dead"


def read_claims(root: Path) -> list[dict]:
    path = Path(root) / STATE_DB
    if not path.exists():
        return []
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=10)
        try:
            rows = db.execute("SELECT owner, resource, process FROM reservations ORDER BY owner, resource").fetchall()
        finally:
            db.close()
    except sqlite3.Error as exc:
        raise Unreadable("%s: %s" % (path, exc)) from exc
    claims = []
    for owner, resource, process in rows:
        try:
            stored = json.loads(process)
        except (TypeError, ValueError):
            stored = None
        pid = stored.get("pid") if isinstance(stored, dict) else None
        claims.append(
            {
                "owner": owner,
                "resource": resource,
                "pid": pid if isinstance(pid, int) else None,
                "state": claim_state(stored),
                "command": command(pid) if isinstance(pid, int) and pid > 0 else None,
            }
        )
    return claims


def task_hosts(cache: Path, task: str) -> set[str] | None:
    """The hosts the job recorded, or None when its metadata is not readable.

    sparkrun writes this file itself (`orchestration/job_metadata.py`); only the
    top-level `hosts:` block list is read.  shortcut: a flow-style or indented
    list reads as None (no provable overlap), never as a false block.
    """
    try:
        lines = (Path(cache) / "jobs" / (task + ".yaml")).read_text().splitlines()
    except OSError:
        return None
    hosts: list[str] = []
    inside = False
    for line in lines:
        if line.startswith("hosts:"):
            if line[len("hosts:") :].strip():
                return None
            inside = True
            continue
        if inside:
            if line.startswith("- "):
                hosts.append(line[2:].strip().strip("'\""))
            elif line.strip():
                break
    return set(hosts) if hosts else None


def blocking(claims: list[dict], hosts: set[str] | None) -> list[dict]:
    """Live claims the named task's mutation would be refused on."""
    return [
        claim
        for claim in claims
        if claim["state"] == "alive"
        and (claim["resource"] == "*" or (hosts and claim["resource"].startswith("host:") and claim["resource"][5:] in hosts))
    ]


def reconcile(sparkrun: str, owner: str) -> None:
    argv = [sparkrun, *RECONCILE, owner, "--acknowledge-effects"]
    try:
        result = subprocess.run(argv, capture_output=True, text=True)
    except OSError as exc:
        raise Unreadable("cannot run %s: %s" % (sparkrun, exc)) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise Unreadable("%s: %s" % (" ".join(argv), detail[-1] if detail else "rc=%d" % result.returncode))


def describe(claim: dict) -> str:
    where = claim["command"] or "<no command line>"
    if claim["state"] == "alive":
        return "%s %s held by running pid %s (%s)" % (claim["owner"], claim["resource"], claim["pid"], where)
    if claim["state"] == "dead":
        return "%s %s held by exited pid %s" % (claim["owner"], claim["resource"], claim["pid"])
    return "%s %s held by an unreadable process identity" % (claim["owner"], claim["resource"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Release sparkrun claims whose owner process has exited.")
    parser.add_argument("--root", type=Path, default=default_root(), help="config dir holding %s" % STATE_DB)
    parser.add_argument("--cache-dir", type=Path, default=default_cache(), help="sparkrun cache dir holding jobs/<id>.yaml")
    parser.add_argument("--task", default="", help="workload id whose mutation must not be blocked")
    parser.add_argument("--sparkrun", default="sparkrun", help="sparkrun executable used to reconcile")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, reconcile nothing")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    try:
        claims = read_claims(args.root)
    except Unreadable as exc:
        print("cannot read the claim list: %s" % exc, file=sys.stderr)
        return 2

    dead = [claim for claim in claims if claim["state"] == "dead"]
    hosts = task_hosts(args.cache_dir, args.task) if args.task else None
    blocked = blocking(claims, hosts) if args.task else []

    released: list[str] = []
    if not args.dry_run:
        for claim in dead:
            try:
                reconcile(args.sparkrun, claim["owner"])
            except Unreadable as exc:
                print("cannot release %s: %s" % (claim["owner"], exc), file=sys.stderr)
                return 2
            released.append(claim["owner"])
        if released:
            try:
                left = {claim["owner"] for claim in read_claims(args.root)} & set(released)
            except Unreadable as exc:
                print("cannot verify the release: %s" % exc, file=sys.stderr)
                return 2
            if left:
                print("reconcile did not release %s" % ", ".join(sorted(left)), file=sys.stderr)
                return 2
            claims = [claim for claim in claims if claim["owner"] not in released]

    status = "blocked" if blocked else "ok"
    if args.json:
        print(
            json.dumps(
                {
                    "root": str(args.root),
                    "task": args.task or None,
                    "claims": claims,
                    "released": released,
                    "blocked": [claim["owner"] for claim in blocked],
                    "status": status,
                }
            )
        )
    else:
        for claim in claims:
            print("%-7s %s" % (claim["state"], describe(claim)))
        if args.dry_run:
            for claim in dead:
                print("would reconcile %s" % claim["owner"])
        for owner in released:
            print("released %s" % owner)
        if blocked:
            print(
                "BLOCKED: a live claim holds the resources a stop for %s needs -- retry when it finishes: %s"
                % (args.task, "; ".join(describe(claim) for claim in blocked))
            )
        if hosts is None and args.task and any(claim["state"] == "alive" for claim in claims):
            print("note: no readable job metadata for %s; host claims are not proven to block" % args.task, file=sys.stderr)
        if not claims and not released:
            print("no execution claims in %s" % (Path(args.root) / STATE_DB))
    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
