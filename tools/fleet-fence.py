#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Declare which fleet nodes may be used and which are reserved for production.

Why this exists.  `.local/fleet-leases.json` is the fleet's claim ledger
(`campaign/sparkrun_campaign/leases.py` owns the format): a live `leases` record holds its ranks
until it expires, and a `fenced` record holds a production serve's ranks **permanently** -- every
placement path refuses a fenced host by name, and `acquire` refuses it even with `takeover`.
Declaring or opening a fence meant editing that shared JSON by hand, which is how a fence gets a
typo'd host set, a lost `fence_log` entry, or no history at all.  This is the one command that
does it, in the ledger's own shape, under the ledger's own lock.

What it writes.  `fence` appends (or updates in place) one record
`{hosts, workload, reason, fenced_by, fenced_at, expiry: null}`.  `release` removes the record
whose host set is **exactly** the named set and appends the campaign's `fence_log` entry
`{actor, removed_at, reason, hosts, removed}` -- so a fence that is gone still has who, when and
why.  Only `fenced` and `fence_log` are touched: `leases`, `version` and every other key round-trip
byte for byte (the same `indent=1, sort_keys=True` serialisation the campaign's `write_json`
uses), expired leases are left for their owner, and the write is tmp + fsync + replace with the
day's first `.bak-YYYYMMDD` copy.

The safety rules.  A missing, unreadable or invalid ledger is a refusal (exit 2), never an empty
fleet.  `fence` refuses a host no fleet source names.  `release` needs the exact host set: a
4-host fence cannot be opened by naming one rank, so a node another session fenced is never
unfenced as a side effect -- `.30`/`.35` included.  A fence whose `--for` workload begins with
`production` is a production reservation, and `release` refuses it without `--force`, naming what
the record protects.

Usage:
    tools/fleet-fence.py fence <node>... --for <workload> --reason "<why>" [--by <who>]
    tools/fleet-fence.py release <node>... [--reason "<why>"] [--force] [--by <who>]
    tools/fleet-fence.py list
    tools/fleet-fence.py check <node>...

Exit: 0 done (or not fenced, for `check`), 2 refused or the ledger cannot be proven readable
(fail closed), 3 `check` found a fence.  Stdlib only, like every tool here.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import getpass
import json
import os
import shutil
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LEDGER = REPO / ".local" / "fleet-leases.json"
#: This session's untracked fleet file (`research:` list); absent on a clone with no fleet set.
FLEET = REPO / ".local" / "fleet.yaml"
#: The same pair `campaign/sparkrun_campaign/leases.py` honours: canonical first, legacy second.
WINDOW_LOCKS = (REPO / ".local" / "fleet-window.lock", REPO / ".scratch" / "fleet-window.lock")
CAMPAIGN_ENV = Path.home() / ".config" / "sparkrun-campaign.env"
#: A fence whose workload's first word is this is a production reservation: `release` needs
#: `--force`, because the record is the only thing keeping a serve's ranks out of every plan.
PRODUCTION = "production"


class Refused(Exception):
    """The ledger cannot be proven usable, or the request would damage a claim it did not make."""


def stamp(epoch: float | None) -> str:
    try:
        moment = datetime.fromtimestamp(epoch if epoch is not None else datetime.now().timestamp(),
                                        tz=timezone.utc)
    except (TypeError, ValueError, OSError) as exc:
        raise Refused(f"cannot read a ledger timestamp: {epoch!r}") from exc
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def default_actor() -> str:
    return f"operator:{getpass.getuser()}@{socket.gethostname()}"


# --- reads -----------------------------------------------------------------------------------


def load_ledger(path: Path) -> dict:
    """The ledger as written by its owner, or a refusal -- never a default empty document."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Refused(f"no lease ledger at {path}: refusing to guess whether anything is fenced")
    except OSError as exc:
        raise Refused(f"cannot read {path}: {exc}")
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise Refused(f"{path} is not valid JSON: {exc}")
    if not isinstance(data, dict):
        raise Refused(f"{path} is not a lease ledger (top level is {type(data).__name__})")
    if not isinstance(data.get("leases"), list):
        raise Refused(f"{path} is not a lease ledger (no `leases` list)")
    for key in ("fenced", "fence_log"):
        if not isinstance(data.get(key, []), list):
            raise Refused(f"{path}: `{key}` must be a list of records")
    data.setdefault("fenced", [])
    data.setdefault("fence_log", [])
    return data


def records(data: dict, key: str) -> list[dict]:
    return [record for record in data.get(key) or [] if isinstance(record, dict)]


def hosts_of(record: dict) -> list[str]:
    """A record's host set; a malformed one is a refusal, because it could hide a hold."""
    hosts = record.get("hosts")
    if hosts is None:
        return []
    if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
        raise Refused(f"a ledger record has a malformed `hosts` field: {hosts!r}")
    return hosts


def is_production(fence: dict) -> bool:
    words = str(fence.get("workload") or "").split()
    return bool(words) and words[0].lower() == PRODUCTION


def fence_text(fence: dict) -> str:
    """The same wording the campaign's readers print, so a refusal is checkable by eye."""
    return (f"fence: {fence.get('reason') or 'no reason recorded'} "
            f"(fenced by {fence.get('fenced_by') or '?'} at {fence.get('fenced_at') or '?'})")


def read_window() -> tuple[Path, dict, list[str]] | None:
    """(path, fields, hosts) for the declared-window lock this checkout honours, or None."""
    for path in WINDOW_LOCKS:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise Refused(f"cannot read the window lock {path}: {exc}")
        fields: dict[str, str] = {}
        for line in text.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                fields.setdefault(key.strip().lower(), value.strip().strip("'\""))
        hosts = [host.strip() for host in fields.get("hosts", "").split(",") if host.strip()]
        return path, fields, hosts
    return None


def fleet_nodes(path: Path) -> list[str]:
    """The `research:` list of `.local/fleet.yaml`, the nodes this session may use."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise Refused(f"cannot read {path}: {exc}")
    nodes: list[str] = []
    inside = False
    for line in lines:
        if not inside:
            inside = line.startswith("research:")
            continue
        stripped = line.strip()
        if stripped.startswith("- "):
            nodes.append(stripped[2:].strip().strip("'\""))
        elif stripped and not stripped.startswith("#"):
            break
    return nodes


def campaign_hosts() -> list[str]:
    """`CAMPAIGN_HOSTS` from the environment or the head's env file, comma-separated."""
    raw = os.environ.get("CAMPAIGN_HOSTS", "")
    if not raw:
        try:
            text = CAMPAIGN_ENV.read_text(encoding="utf-8")
        except OSError:
            return []
        for line in text.splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == "CAMPAIGN_HOSTS":
                raw = value.strip()
                break
    return [host.strip() for host in raw.split(",") if host.strip()]


def known_nodes(data: dict, fleet: list[str], window: tuple | None, extra: list[str]) -> set[str]:
    """Every host the fleet's own records name, plus the two untracked node lists.

    A host is known when the ledger claims it, the window lock declares it, the fleet file lists
    it, or the campaign's host set names it.  Anything else is a typo, and fencing a typo would
    hold nothing while reading as a reservation.
    """
    known = set(fleet) | set(extra) | set(campaign_hosts())
    if window is not None:
        known.update(window[2])
    for key in ("fenced", "leases"):
        for record in records(data, key):
            known.update(hosts_of(record))
    return known


def live_leases(data: dict, now: float) -> list[dict]:
    live = []
    for record in records(data, "leases"):
        try:
            expiry = float(record.get("expires_at") or 0)
        except (TypeError, ValueError) as exc:
            raise Refused(f"lease {record.get('id')!r} has an unreadable expiry: "
                          f"{record.get('expires_at')!r}") from exc
        if expiry > now:
            live.append(record)
    return live


def state_of(node: str, data: dict, window: tuple | None, now: float) -> tuple[str, str, str, str]:
    """(state, who, since, reason) for one node, in the order every reader refuses it."""
    covering = [fence for fence in records(data, "fenced") if node in hosts_of(fence)]
    if covering:
        fence = next((item for item in covering if is_production(item)), covering[0])
        reason = fence_text(fence)
        if fence.get("workload"):
            reason = f"{fence['workload']}: {reason}"
        return ("production" if is_production(fence) else "fenced",
                str(fence.get("fenced_by") or "?"),
                str(fence.get("fenced_at") or "?"),
                reason)
    for lease in live_leases(data, now):
        if node in hosts_of(lease):
            return ("lease",
                    str(lease.get("holder") or "?"),
                    stamp(lease.get("issued_at") or 0),
                    f"lease {lease.get('id') or '?'} until {stamp(float(lease.get('expires_at') or 0))}")
    if window is not None and node in window[2]:
        path, fields, _hosts = window
        return ("window",
                fields.get("session") or "?",
                fields.get("declared_at") or "?",
                fields.get("reason") or f"declared window {path}")
    return ("free", "-", "-", "-")


# --- writes ----------------------------------------------------------------------------------


@contextlib.contextmanager
def locked(path: Path):
    """The same sibling lock the campaign's `Ledger` takes, so both writers serialise."""
    fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_ledger(path: Path, data: dict) -> None:
    """Durably replace `path`: the day's first `.bak`, then temp, fsync, replace, dir fsync."""
    backup = path.with_name(path.name + ".bak-" + datetime.now().strftime("%Y%m%d"))
    if not backup.exists():
        shutil.copy2(path, backup)
    payload = json.dumps(data, indent=1, sort_keys=True) + "\n"
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def apply_fence(data: dict, nodes: list[str], workload: str, reason: str, who: str,
                now: float) -> tuple[str, dict]:
    """Append one fence for `nodes`, update the record with that exact host set, or no-op."""
    wanted = sorted(set(nodes))
    matching = [fence for fence in records(data, "fenced")
                if sorted(hosts_of(fence)) == wanted]
    if len(matching) > 1:
        raise Refused(f"{len(matching)} fence records already cover exactly {','.join(wanted)}; "
                      "release them before re-fencing")
    if matching:
        fence = matching[0]
        if (str(fence.get("workload") or "") == workload
                and str(fence.get("reason") or "") == reason
                and str(fence.get("fenced_by") or "") == who):
            return "unchanged", fence
        fence.update({"workload": workload, "reason": reason, "fenced_by": who})
        return "updated", fence
    fence = {"hosts": wanted, "workload": workload, "reason": reason, "fenced_by": who,
             "fenced_at": stamp(now), "expiry": None}
    data["fenced"].append(fence)
    return "fenced", fence


def apply_release(data: dict, nodes: list[str], who: str, reason: str, now: float,
                  force: bool) -> list[dict]:
    """Remove the fence whose host set is exactly `nodes`, logging each removal."""
    wanted = sorted(set(nodes))
    matching = [fence for fence in records(data, "fenced")
                if sorted(hosts_of(fence)) == wanted]
    if not matching:
        present = "; ".join(",".join(hosts_of(fence)) for fence in records(data, "fenced"))
        raise Refused(f"no fence covers exactly {','.join(wanted)}"
                      + (f"; fenced now: {present}" if present else "; nothing is fenced"))
    protected = [fence for fence in matching if is_production(fence)]
    if protected and not force:
        raise Refused(
            "refusing to release a production fence without --force: "
            + "; ".join(f"{','.join(hosts_of(fence))} ({fence.get('workload') or 'production'})"
                        for fence in protected))
    data["fenced"] = [fence for fence in data["fenced"]
                      if not (isinstance(fence, dict) and sorted(hosts_of(fence)) == wanted)]
    at = stamp(now)
    entries: list[dict] = []
    for fence in matching:
        entry = {"actor": who, "removed_at": at, "reason": reason,
                 "hosts": hosts_of(fence), "removed": fence}
        data["fence_log"].append(entry)
        entries.append(entry)
    return entries


# --- commands --------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--ledger", type=Path, default=LEDGER,
                        help="fleet lease ledger (default: <repo>/.local/fleet-leases.json)")
    common.add_argument("--fleet", type=Path, default=FLEET,
                        help="untracked fleet file whose `research:` list names usable nodes")
    common.add_argument("--nodes", dest="known", default="",
                        help="extra known hosts, comma-separated (a tracked file carries no address)")
    common.add_argument("--by", default=default_actor(), help="who is recorded in the ledger")

    parser = argparse.ArgumentParser(
        description="Declare which fleet nodes are reserved and which may be used.")
    commands = parser.add_subparsers(dest="command", required=True)

    fence = commands.add_parser("fence", parents=[common],
                                help="reserve nodes until the fence is released")
    fence.add_argument("nodes", nargs="+")
    fence.add_argument("--for", dest="workload", required=True,
                       help="what the reservation is for; a workload starting with `production` "
                            "needs --force to release")
    fence.add_argument("--reason", required=True, help="why, in the operator's words")

    release = commands.add_parser("release", parents=[common],
                                  help="open the fence whose host set is exactly these")
    release.add_argument("nodes", nargs="+")
    release.add_argument("--reason", default="released via tools/fleet-fence.py",
                         help="why, recorded in the append-only fence_log")
    release.add_argument("--force", action="store_true", help="release a production fence")

    commands.add_parser("list", parents=[common], help="node, state, who, since, reason")
    check = commands.add_parser("check", parents=[common],
                                help="exit 3 when any named node is fenced")
    check.add_argument("nodes", nargs="+")

    args = parser.parse_args(argv)
    extra = [host.strip() for host in args.known.split(",") if host.strip()]

    try:
        if args.command in ("fence", "release"):
            with locked(args.ledger):
                data = load_ledger(args.ledger)
                window = read_window()
                if args.command == "fence":
                    nodes = [node.strip() for node in args.nodes]
                    workload, reason = args.workload.strip(), args.reason.strip()
                    if not workload or not reason:
                        raise Refused("a fence records what it is for (`--for`) and why (`--reason`)")
                    known = known_nodes(data, fleet_nodes(args.fleet), window, extra)
                    unknown = [node for node in nodes if node not in known]
                    if unknown:
                        raise Refused(
                            f"unknown node(s): {','.join(unknown)} -- not in the ledger, the window "
                            f"lock, {args.fleet}, CAMPAIGN_HOSTS or --nodes; known: "
                            f"{','.join(sorted(known)) or '(none)'}")
                    verdict, record = apply_fence(data, nodes, workload, reason, args.by,
                                                  datetime.now().timestamp())
                    if verdict != "unchanged":
                        write_ledger(args.ledger, data)
                    hosts = ",".join(hosts_of(record))
                    if verdict == "unchanged":
                        print(f"already fenced {hosts} for {record['workload']} "
                              f"(by {record['fenced_by']} at {record['fenced_at']})")
                    else:
                        print(f"{verdict} {hosts} for {record['workload']} "
                              f"(by {record['fenced_by']} at {record['fenced_at']})")
                else:
                    now = datetime.now().timestamp()
                    nodes = [node.strip() for node in args.nodes]
                    entries = apply_release(data, nodes, args.by, args.reason.strip(), now,
                                            args.force)
                    write_ledger(args.ledger, data)
                    for entry in entries:
                        hosts = ",".join(entry["hosts"])
                        print(f"released {hosts} (was {fence_text(entry['removed'])}; "
                              f"removal recorded in fence_log)")
                    for node in sorted({host for entry in entries for host in entry["hosts"]}):
                        state, who, since, why = state_of(node, data, window, now)
                        if state == "free":
                            why = ("no fence, lease or declared window; in the research set"
                                   if node in fleet_nodes(args.fleet)
                                   else "no fence, lease or declared window; not in the research "
                                        "set, so no drip will place there")
                            print(f"  {node}: free -- {why}")
                        else:
                            print(f"  {node}: {state} ({who} since {since}) -- {why}")
        else:
            data = load_ledger(args.ledger)
            window = read_window()
            if args.command == "list":
                nodes = sorted(known_nodes(data, fleet_nodes(args.fleet), window, extra))
                rows = [tuple([node, *state_of(node, data, window, datetime.now().timestamp())])
                        for node in nodes]
                header = ("NODE", "STATE", "WHO", "SINCE", "REASON")
                widths = [max(len(header[index]), *(len(row[index]) for row in rows))
                          for index in range(4)]
                for row in (header, *rows):
                    print("%-*s  %-*s  %-*s  %-*s  %s"
                          % (widths[0], row[0], widths[1], row[1], widths[2], row[2],
                             widths[3], row[3], row[4]))
            else:
                hits = []
                for node in args.nodes:
                    covering = [fence for fence in records(data, "fenced")
                                if node in hosts_of(fence)]
                    if covering:
                        fence = next((item for item in covering if is_production(item)),
                                     covering[0])
                        hits.append((node, fence))
                for node, fence in hits:
                    print(f"fenced {node}: {fence_text(fence)}")
                if hits:
                    return 3
    except Refused as exc:
        print(f"fleet-fence: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
