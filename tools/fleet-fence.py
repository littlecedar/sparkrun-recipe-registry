#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Declare which fleet nodes may be used and which are reserved for production.

Why this exists.  `autofactoryd` owns the fleet's claim state: a live lease holds its ranks
until it expires, and a permanent fence holds a production serve's ranks **until the fence is
removed** -- every placement path in the factory refuses a fenced node by name.  Declaring or
opening a fence by hand is how a fence gets a typo'd node set or no audit entry at all.  This
command checks the request against the fleet's own files and hands the write to the daemon over
HTTP (`POST`/`PATCH`/`DELETE /api/fences`), so one writer and one `fence_audit_log` cover every
fence; this tool never writes local state.

What it checks.  A daemon that is not configured, unreachable or answers non-2xx is a refusal
(exit 2): a fence that no scheduler reads is worse than none.  `fence` refuses a host no fleet
source names (the daemon's node list, the window lock, `.local/fleet.yaml`, `--nodes`).
`release` needs the exact node set, so a node another session fenced is never unfenced as a side
effect.  A fence whose workload begins with `production` is a production reservation, and
`release` refuses it without `--force`, naming what the fence protects.  `list` and `check` read
the daemon's state read-only.

Usage:
    tools/fleet-fence.py fence <node>... --for <workload> --reason "<why>" [--by <who>]
    tools/fleet-fence.py release <node>... [--reason "<why>"] [--force] [--by <who>]
    tools/fleet-fence.py edit <lease-id> --reason "<why>" [--start "<cmd>"] [--stop "<cmd>"]
                                [--gone-check "<cmd>"] [--healthy-check "<cmd>"] [--by <who>]
    tools/fleet-fence.py list
    tools/fleet-fence.py check <node>...

The endpoint is `--url`, else `AUTOFACTORY_URL`, else `AUTOFACTORY_BOARD_API_URL`.  Nodes may be
named the way the fleet files name them (`node-31`, `.31`, or an address form): they resolve by their
last numeric component against the daemon's own node ids.

`fence` is operator-class on a human's terminal against a loopback daemon (it mints the same 120 s
single-use token `autofactory fleet fence` spends); a piped or agent session is agent-class.  The
class records intent, not authority: any same-UID process can write the token row, so it is not a
security boundary.

Exit: 0 done (or not fenced, for `check`), 2 refused here or the daemon cannot be proven to
have taken the write (fail closed), 3 `check` found a fence.  Standard library plus the sibling
`autofactory` core (itself dependency-free).
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

REPO = Path(__file__).resolve().parent.parent
#: This session's untracked fleet file (`research:` list); absent on a clone with no fleet set.
FLEET = REPO / ".local" / "fleet.yaml"
#: The same pair every reader honours: canonical first, legacy second.
WINDOW_LOCKS = (REPO / ".local" / "fleet-window.lock", REPO / ".scratch" / "fleet-window.lock")
#: A fence whose workload's first word is this is a production reservation: `release` needs
#: `--force`, because the record is the only thing keeping a serve's ranks out of every plan.
PRODUCTION = "production"
TIMEOUT = 15.0


class Refused(Exception):
    """The daemon cannot be proven usable, or the request would damage a claim it did not make."""


def stamp(epoch: float | None) -> str:
    try:
        moment = datetime.fromtimestamp(epoch if epoch is not None else datetime.now().timestamp(),
                                        tz=timezone.utc)
    except (TypeError, ValueError, OSError) as exc:
        raise Refused(f"cannot read a lease timestamp: {epoch!r}") from exc
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def default_actor() -> str:
    return f"operator:{getpass.getuser()}@{socket.gethostname()}"


# --- the daemon ------------------------------------------------------------------------------


def endpoint(given: str | None) -> str:
    """The autofactory base URL from `--url`, `AUTOFACTORY_URL` or `AUTOFACTORY_BOARD_API_URL`."""
    url = (given or os.environ.get("AUTOFACTORY_URL")
           or os.environ.get("AUTOFACTORY_BOARD_API_URL") or "").strip().rstrip("/")
    if not url:
        raise Refused("no autofactory endpoint (set AUTOFACTORY_URL or pass --url); a fence "
                      "written nowhere protects nothing")
    return url


def _interactive_terminal() -> bool:
    """True only on a human's terminal; an agent session has no tty to prove."""
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def mint_operator_token(url: str) -> str | None:
    """Mint the 120 s single-use token `fence` spends on operator priority.

    The row is written to the daemon host's own database, exactly as
    ``autofactory fleet fence`` does; the daemon consumes it once and never
    infers the class from the transport. Only a human terminal on a loopback
    daemon can mint, so an agent session's fence stays agent-class. This is an
    intent marker, not a security boundary: any same-UID process can write the
    same row.
    """
    if not _interactive_terminal():
        return None
    if (urlsplit(url).hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
        return None
    sys.path.insert(0, str(REPO / "autofactory"))
    try:
        from autofactory.cli import _mint_operator_token
        return _mint_operator_token(source="fleet-fence")
    except Exception as exc:  # noqa: BLE001 - a missing config leaves an agent fence
        print(f"warning: operator token not minted ({exc}); fence is agent-class",
              file=sys.stderr)
        return None


def request(url: str, method: str, path: str, body: dict | None = None,
            headers: dict[str, str] | None = None) -> dict:
    """One JSON call to the daemon; any failure is a refusal naming the call."""
    data = json.dumps(body).encode() if body is not None else None
    sent = {"Content-Type": "application/json"} if data else {}
    sent.update(headers or {})
    req = urllib.request.Request(url + path, data=data, method=method, headers=sent)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise Refused(f"{method} {path}: HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise Refused(f"{method} {url}{path}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise Refused(f"{method} {path}: reply is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise Refused(f"{method} {path}: reply is not a JSON object")
    return payload


def load_fleet(url: str) -> dict:
    """The daemon's node list and active leases, or a refusal -- never a default empty fleet."""
    data = request(url, "GET", "/api/fleet")
    for key in ("nodes", "leases"):
        if not isinstance(data.get(key), list):
            raise Refused(f"GET /api/fleet is not a fleet document (no `{key}` list)")
    return data


def key_of(node: str) -> str:
    """The last numeric component of a node name (`node-31`, `.31` and an address form all key 31)."""
    text = str(node).strip()
    tail = text.rsplit(".", 1)[-1] if "." in text else text.rsplit("-", 1)[-1]
    return tail if tail.isdigit() else text


def node_ids(fleet: dict) -> dict[str, str]:
    """key -> the daemon's node id, from its own node list."""
    ids: dict[str, str] = {}
    for node in fleet.get("nodes") or []:
        if not isinstance(node, dict) or not node.get("node_id"):
            raise Refused(f"a fleet node record has no `node_id`: {node!r}")
        ids[key_of(str(node["node_id"]))] = str(node["node_id"])
    return ids


def fences(fleet: dict) -> list[dict]:
    return [lease for lease in fleet.get("leases") or []
            if isinstance(lease, dict) and lease.get("purpose") == "fence"]


def hosts_of(record: dict) -> list[str]:
    """A record's node set; a malformed one is a refusal, because it could hide a hold."""
    hosts = record.get("node_ids")
    if hosts is None:
        return []
    if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
        raise Refused(f"a lease record has a malformed `node_ids` field: {hosts!r}")
    return hosts


def covers(node: str, host: str) -> bool:
    """Whether a record's node is the node a reader named: same key, or the same literal."""
    return node == host or key_of(node) == key_of(host)


def resolve(nodes: list[str], ids: dict[str, str]) -> list[str]:
    """The daemon ids for the named nodes, or a refusal naming every host the fleet does not."""
    resolved = []
    for node in nodes:
        found = ids.get(key_of(node))
        if found is None:
            raise Refused(f"unknown node {node!r} -- not in the daemon's fleet "
                          f"({','.join(sorted(ids.values())) or 'no nodes synced'})")
        resolved.append(found)
    return resolved


def is_production(fence: dict) -> bool:
    words = str(fence.get("workload") or "").split()
    return bool(words) and words[0].lower() == PRODUCTION


def fence_text(fence: dict) -> str:
    """The wording every reader prints, so a refusal is checkable by eye."""
    return (f"fence: {fence.get('reason') or 'no reason recorded'} "
            f"(fenced by {fence.get('holder') or '?'} at {fence.get('acquired_at') or '?'})")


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
        raise Refused(f"cannot read {path}: {exc}") from exc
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


def known_nodes(fleet: dict, extra: list[str], window: tuple | None) -> dict[str, str]:
    """key -> name for every host the daemon and the fleet's own files name.

    A host is known when the daemon lists it, the window lock declares it, the fleet file lists
    it, or `--nodes` names it.  Anything else is a typo, and fencing a typo would hold nothing
    while reading as a reservation.  The daemon's own node id wins as the printed name, so one
    rank named three ways is one row.
    """
    known: dict[str, str] = {}
    for node in fleet.get("nodes") or []:
        if isinstance(node, dict) and node.get("node_id"):
            known.setdefault(key_of(str(node["node_id"])), str(node["node_id"]))
    for name in [*extra, *(window[2] if window is not None else []), *fleet_nodes(FLEET),
                 *(host for record in fences(fleet) for host in hosts_of(record))]:
        known.setdefault(key_of(name), name)
    return known


def live_leases(fleet: dict, now: float) -> list[dict]:
    live = []
    for record in fleet.get("leases") or []:
        if not isinstance(record, dict) or record.get("purpose") == "fence":
            continue
        try:
            expiry = float(record.get("expires_at") or 0)
        except (TypeError, ValueError) as exc:
            raise Refused(f"lease {record.get('id')!r} has an unreadable expiry: "
                          f"{record.get('expires_at')!r}") from exc
        if record.get("permanent") or expiry > now:
            live.append(record)
    return live


def state_of(node: str, fleet: dict, window: tuple | None, now: float) -> tuple[str, str, str, str]:
    """(state, who, since, reason) for one node, in the order every reader refuses it."""
    covering = [fence for fence in fences(fleet)
                if any(covers(node, host) for host in hosts_of(fence))]
    if covering:
        fence = next((item for item in covering if is_production(item)), covering[0])
        reason = fence_text(fence)
        if fence.get("workload"):
            reason = f"{fence['workload']}: {reason}"
        return ("production" if is_production(fence) else "fenced",
                str(fence.get("holder") or "?"),
                str(fence.get("acquired_at") or "?"),
                reason)
    for lease in live_leases(fleet, now):
        if any(covers(node, host) for host in hosts_of(lease)):
            return ("lease",
                    str(lease.get("holder") or "?"),
                    str(lease.get("acquired_at") or "?"),
                    f"lease {lease.get('id') or '?'} until "
                    f"{stamp(float(lease.get('expires_at') or 0))}")
    if window is not None and any(covers(node, host) for host in window[2]):
        path, fields, _hosts = window
        return ("window",
                fields.get("session") or "?",
                fields.get("declared_at") or "?",
                fields.get("reason") or f"declared window {path}")
    return ("free", "-", "-", "-")


# --- commands --------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=None,
                        help="autofactoryd base URL (default: $AUTOFACTORY_URL)")
    common.add_argument("--fleet", type=Path, default=FLEET,
                        help="untracked fleet file whose `research:` list names usable nodes")
    common.add_argument("--nodes", dest="known", default="",
                        help="extra known hosts, comma-separated (a tracked file carries no address)")
    common.add_argument("--by", default=default_actor(), help="the actor recorded in the audit log")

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
                                  help="open the fence whose node set is exactly these")
    release.add_argument("nodes", nargs="+")
    release.add_argument("--reason", default="released via tools/fleet-fence.py",
                         help="why, recorded in the append-only fence_audit_log")
    release.add_argument("--force", action="store_true", help="release a production fence")

    edit = commands.add_parser("edit", parents=[common],
                               help="edit a fence's recorded commands in place, audited")
    edit.add_argument("lease_id", help="the fence lease id (`list` shows it)")
    edit.add_argument("--reason", required=True,
                      help="why, recorded in the append-only fence_audit_log")
    edit.add_argument("--start", dest="start_command", default=None,
                      help="recorded start command")
    edit.add_argument("--stop", dest="stop_command", default=None,
                      help="recorded stop command")
    edit.add_argument("--gone-check", dest="gone_check", default=None,
                      help="command proving the workload is gone")
    edit.add_argument("--healthy-check", dest="healthy_check", default=None,
                      help="command proving the workload is healthy")

    commands.add_parser("list", parents=[common], help="node, state, who, since, reason")
    check = commands.add_parser("check", parents=[common],
                                help="exit 3 when any named node is fenced")
    check.add_argument("nodes", nargs="+")

    args = parser.parse_args(argv)
    extra = [host.strip() for host in args.known.split(",") if host.strip()]

    try:
        url = endpoint(args.url)
        now = datetime.now().timestamp()
        if args.command == "fence":
            nodes = [node.strip() for node in args.nodes if node.strip()]
            workload, reason = args.workload.strip(), args.reason.strip()
            if not workload or not reason:
                raise Refused("a fence records what it is for (`--for`) and why (`--reason`)")
            fleet = load_fleet(url)
            window = read_window()
            known = known_nodes(fleet, extra, window)
            unknown = [node for node in nodes if key_of(node) not in known]
            if unknown:
                raise Refused(
                    f"unknown node(s): {','.join(unknown)} -- not in the daemon's fleet, the "
                    f"window lock, {args.fleet} or --nodes; known: "
                    f"{','.join(sorted(known.values())) or '(none)'}")
            ids = resolve(nodes, node_ids(fleet))
            token = mint_operator_token(url)
            request(url, "POST", "/api/fences",
                    {"node_ids": ids, "workload": workload, "reason": reason,
                     "actor": args.by},
                    headers={"X-Autofactory-Operator": token} if token else None)
            print(f"fenced {','.join(ids)} for {workload} ({args.by}"
                  + (", operator-class)" if token else ", agent-class)"))
            return 0
        if args.command == "release":
            nodes = [node.strip() for node in args.nodes if node.strip()]
            fleet = load_fleet(url)
            window = read_window()
            known = known_nodes(fleet, extra, window)
            unknown = [node for node in nodes if key_of(node) not in known]
            if unknown:
                raise Refused(f"unknown node(s): {','.join(unknown)} -- not in the daemon's fleet")
            wanted = sorted(set(resolve(nodes, node_ids(fleet))))
            matching = [fence for fence in fences(fleet)
                        if sorted(hosts_of(fence)) == wanted]
            if not matching:
                present = "; ".join(",".join(hosts_of(fence)) for fence in fences(fleet))
                raise Refused(f"no fence covers exactly {','.join(wanted)}"
                              + (f"; fenced now: {present}" if present else "; nothing is fenced"))
            protected = [fence for fence in matching if is_production(fence)]
            if protected and not args.force:
                raise Refused(
                    "refusing to release a production fence without --force: "
                    + "; ".join(f"{','.join(hosts_of(fence))} "
                                f"({fence.get('workload') or 'production'})"
                                for fence in protected))
            request(url, "DELETE", "/api/fences",
                    {"node_ids": wanted, "actor": args.by, "reason": args.reason.strip(),
                     "force": bool(args.force)})
            fleet = load_fleet(url)
            print(f"released {','.join(wanted)} (removal recorded in fence_audit_log)")
            for node in wanted:
                state, who, since, why = state_of(node, fleet, window, now)
                if state == "free":
                    research = {key_of(host) for host in fleet_nodes(FLEET)}
                    why = ("no fence, lease or declared window; in the research set"
                           if key_of(node) in research
                           else "no fence, lease or declared window; not in the research "
                                "set, so no drip will place there")
                    print(f"  {node}: free -- {why}")
                else:
                    print(f"  {node}: {state} ({who} since {since}) -- {why}")
            return 0
        if args.command == "edit":
            fleet = load_fleet(url)
            existing = next((fence for fence in fences(fleet)
                             if str(fence.get("id")) == args.lease_id), None)
            if existing is None:
                raise Refused(
                    f"no fence {args.lease_id!r} on the daemon's fleet; `list` shows every fence")
            edits = {field: getattr(args, field)
                     for field in ("start_command", "stop_command",
                                   "gone_check", "healthy_check")
                     if getattr(args, field) is not None}
            if not edits:
                raise Refused("edit needs at least one of --start, --stop, "
                              "--gone-check or --healthy-check")
            # The daemon's one audited edit path: PATCH changes only the recorded
            # commands, never the nodes, workload kind or the hold.
            request(url, "PATCH", f"/api/fences/{quote(args.lease_id, safe='')}",
                    {"reason": args.reason.strip(), "actor": args.by, **edits})
            fleet = load_fleet(url)
            edited = next((fence for fence in fences(fleet)
                           if str(fence.get("id")) == args.lease_id), None) or existing
            print(f"edited {args.lease_id} ({args.by}): {fence_text(edited)}")
            spec = edited.get("workload_spec") or {}
            for field in ("start", "stop", "gone_check", "healthy_check"):
                print(f"  {field}: {spec.get(field) or '(unset)'}")
            return 0
        fleet = load_fleet(url)
        window = read_window()
        if args.command == "list":
            nodes = sorted(known_nodes(fleet, extra, window).values())
            rows = [tuple([node, *state_of(node, fleet, window, now)]) for node in nodes]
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
                covering = [fence for fence in fences(fleet)
                            if any(covers(node, host) for host in hosts_of(fence))]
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
