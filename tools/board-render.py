#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Render the whole `mad-science/STATUS.md` from evidence, the register and `git log`.

Why this exists.  Half the board was already deterministic (`task-queue.py render --board`), and
the other half was re-derived by a model every hour from a 382 KB base: ~100 k tokens of existing
text to emit ~10 KB of cells, with the arithmetic done by hand (a hardcoded direction word came
out inverted against its own parsed deltas, 2026-11-17).  This tool derives every cell: the
`## In flight` rows from one census evidence document, the `## Work Queue` block from the
register through `task-queue.py`'s own `board_rows`/`graph_body`, and the `## Completed Work`
rows from `git log`, filtered to the rolling window the section states.

Landed is a rolling day, not history: the window is always the 24 h before the census, never the
shorter interval since the previous tick — a fast timer would otherwise shrink Completed Work to
the board's own commits.  The table runs newest first and its first line names the start it used.
Older rows live in git and `SESSION-RECORD.md`.

Usage:
    tools/board-render.py --evidence .local/board-evidence/<ISO>.json \
        [--prev <previous evidence>] [--register mad-science/queue.json] [--repo .] [--out -]

`--prev` supplies the base for the deltas; without it the `delta` block recorded inside the
evidence document is used, so a lone evidence file still renders its measurements.

Every cell is derived: no count, direction word or sha is written into this file.  The output is
refused (exit 1) when it fails `lint_markdown`, `address_problems` or `inflight_problems`, the
guards `task-queue.py publish` applies, so a renderer defect cannot reach the board.

Stdlib only, no third-party imports; `task-queue.py` and `board-census.py` are imported by path,
the convention the other dash-named tools use.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "task-queue.py"

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # no tzdata: a fixed EST stamp is still a clock, and the title says ET
    _ET = timezone(timedelta(hours=-5))

_FORBIDDEN_HOST = re.compile(r"spark-(?:head|0[0-9])")

#: A health record older than this cannot speak for the supervisor's current cycle: the director
#: polls every 30 s, so five minutes is ten missed cycles (owner directive 2026-12-03).
HEALTH_MAX_AGE = 300.0


def _module(name: str, path: Path):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # dash-named tool convention
        spec.loader.exec_module(module)
    return sys.modules[name]


def _task_queue():
    return _module("task_queue", TOOL)


def _census_tool():
    return _module("board_census", REPO / "tools" / "board-census.py")


def _cell(text) -> str:
    return " ".join(str(text).split()).replace("|", r"\|")


def _f(number) -> str:
    return "—" if number is None else f"{int(number):,}"


def _delta(number) -> str:
    return "no base" if number is None else f"{int(number):+,}"


def _direction(number) -> str:
    if number is None:
        return "unmeasured"
    return "rose" if number > 0 else "fell" if number < 0 else "unchanged"


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _interval(start, end) -> str:
    if not start or not end:
        return "no base"
    seconds = int((_parse(end) - _parse(start)).total_seconds())
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    return f"{sign}{seconds // 3600} h {(seconds % 3600) // 60} min {seconds % 60} s"


def _stamp(epoch) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _host(name) -> str:
    name = str(name or "?")
    return "—" if _FORBIDDEN_HOST.fullmatch(name) else name


def _fence_hosts(evidence: dict) -> set[str]:
    ledger = (evidence.get("head") or {}).get("lease_ledger") or {}
    return {host for fence in ledger.get("fenced") or [] for host in fence.get("hosts") or []}


def _node_reads(evidence: dict) -> tuple[str, str]:
    reads = sorted(node["read"] for node in (evidence.get("nodes") or {}).values()
                   if isinstance(node, dict) and node.get("read"))
    return (reads[0], reads[-1]) if reads else ("unknown", "unknown")


def _deltas(evidence: dict, prev: dict | None) -> dict:
    """Per-label deltas: recomputed from `--prev`, or the block the census recorded."""
    if prev is None:
        return {label: node.get("delta") or {}
                for label, node in (evidence.get("nodes") or {}).items()
                if isinstance(node, dict)}
    return _census_tool().deltas(evidence.get("nodes") or {}, prev.get("nodes") or {})


# ---------------------------------------------------------------- In flight rows

def census_row(evidence: dict) -> tuple[str, str]:
    nodes = {label: node for label, node in (evidence.get("nodes") or {}).items()
             if isinstance(node, dict)}
    good = {label: node for label, node in nodes.items() if "error" not in node}
    first, last = _node_reads(evidence)
    base = evidence.get("base")
    containers = sum(node.get("containers_all") or 0 for node in good.values())
    volumes = sum(node.get("volumes") or 0 for node in good.values())
    fenced = _fence_hosts(evidence)
    running = sorted(label for label, node in good.items() if node.get("containers_running"))
    research = [label for label in running if label not in fenced]
    held = [label for label in running if label in fenced]

    parts = [f"read `{first}`–`{last}` (each node's own `date -u`) on the base census "
             f"`{base or 'none'}`, **{_interval(base, first)}** after it: "
             f"**{_f(containers)} containers, {_f(volumes)} volumes** fleet-wide"]
    if research:
        parts.append("**research rank** on " + ", ".join(f"`{label}`" for label in research))
    else:
        parts.append("**no research rank**")
    if held:
        parts.append("the fenced hosts hold running containers on "
                     + ", ".join(f"`{label}`" for label in held)
                     + ", excluded from research accounting")
    served = [(label, node["serve"]) for label, node in sorted(good.items()) if node.get("serve")]
    if served:
        parts.append("; ".join(
            f"`/v1/models` **{serve.get('models')}**, `/health` **{serve.get('health')}** "
            f"on `{label}`" for label, serve in served))
    else:
        parts.append("no node probed a serve")
    missing = sorted(label for label, node in nodes.items() if "error" in node)
    if missing:
        parts.append("**no answer** from " + ", ".join(f"`{label}`" for label in missing))
    return ("read-only in tick — booted nothing, claimed nothing, stopped nothing, evicted nothing",
            "; ".join(parts))


def pool_row(evidence: dict) -> tuple[str, str]:
    head = evidence.get("head") or {}
    units = head.get("units") or {}
    if "error" in head or not units:
        return ("— (nobody drives it; head units re-proved each tick)",
                "**unread** — the head's unit states were not collected in this census")
    restarts = (head.get("delta") or {}).get("restarts") or {}
    cells = []
    for name in ("beegfs-mgmtd", "beegfs-meta", "beegfs-storage"):
        unit = units.get(name)
        if not unit:
            continue
        delta = restarts.get(name)
        tail = f", **{_delta(delta)}** on the base" if delta is not None else ""
        cells.append(f"`{name}` **{unit.get('active')}** (Result {unit.get('result')}, "
                     f"NRestarts {_f(unit.get('restarts'))}{tail})")
    what = ("head: " + " · ".join(cells) if cells else "**no unit state read**")
    what += ("; worker unit states and the pool's through-mount reads are not part of this "
             "census")
    return ("— (nobody drives it; head units re-proved each tick)", what)


def live_task_ids(evidence: dict, pattern) -> set[str]:
    """Task ids named by the census's running containers, in the launcher's name shape."""
    return {found.group("task")
            for node in (evidence.get("nodes") or {}).values() if isinstance(node, dict)
            for name in node.get("containers") or []
            if (found := pattern.match(str(name)))}


def queue_row(evidence: dict, register: dict) -> tuple[str, str]:
    reg = evidence.get("register") or {}
    sha = reg.get("sha256") or ""
    head_sha = (evidence.get("head") or {}).get("register_sha256")
    tasks = reg.get("tasks") or 0
    done = reg.get("done") or 0
    # Every state the register can hold is named, so the breakdown sums to the total: a cell that
    # printed four states read as missing rows (owner directive 2026-11-22 added `ask` and
    # `scheduled` after this line was written; the preparation states followed 2026-12-02).
    states = [f"{_f(reg.get('done'))} done", f"{_f(reg.get('queued'))} queued",
              f"{_f(reg.get('blocked'))} blocked", f"{_f(reg.get('running'))} running"]
    for key in ("backlogged", "researching", "authoring", "scheduled", "ask", "parking"):
        if reg.get(key):
            states.append(f"{_f(reg.get(key))} {key}")
    what = (f"`{reg.get('path') or 'mad-science/queue.json'}` sha256 **`{sha or 'unread'}`** "
            f"read locally: **{_f(tasks)} tasks: {', '.join(states)} — {_f(tasks - done)} open**")
    if head_sha:
        same = "identical" if head_sha == sha else "**differs**"
        what += f"; the head clone reads **`{head_sha[:8]}…`**, {same}"
    elif "error" in (evidence.get("head") or {}):
        what += "; the head clone's register was not read"
    # Job liveness comes from the census's container names: a cell only when the read can answer.
    tq = _task_queue()
    gaps = tq.job_gaps(register, evidence)
    if not (gaps and all(severity == "skip" for severity, _detail in gaps)):
        live = live_task_ids(evidence, tq.TASK_ID_RE)
        named = {str(task["job_id"]) for task in register.get("tasks") or []
                 if isinstance(task, dict) and task.get("state") == "running" and task.get("job_id")}
        if live or gaps:
            what += f"; {len(live)} live job(s), {len(live - named)} unrepresented"
    return (f"register snapshot `{(sha or 'unread')[:8]}…`; both blocks below rendered from it",
            what)


def fleet_line(evidence: dict, register: dict) -> str | None:
    """The idle-host warning, or None when nothing is idle or nothing is queued.

    Hosts are the census's readable node entries (a failed read is not an idle host, and a
    census that carries no container list cannot answer). Queued rows are the register's own,
    so the line names the fleet state the Work Queue table below it is drawn from.
    """
    readable = [node for node in (evidence.get("nodes") or {}).values()
                if isinstance(node, dict) and "error" not in node]
    if not readable or any("containers" not in node for node in readable):
        return None
    idle = sum(1 for node in readable if not node.get("containers"))
    queued = sum(1 for task in register.get("tasks") or []
                 if isinstance(task, dict) and task.get("state") == "queued")
    if not idle or not queued:
        return None
    return f"**⚠ fleet: {idle} idle of {len(readable)} · {queued} queued**"


def supply_line(evidence: dict, register: dict) -> str | None:
    """The supply-floor warning, or None when the authored buffer covers every claimable host.

    The inverse of `fleet_line`: that one catches idle hosts with work, this one catches work
    that never got authored. A bootable row is a `queued` task carrying `recipe`, the optional
    field a scheduler boots; a queued engineering row is not work a host can take. Hosts are the
    census's readable, container-free nodes that no fence and no live lease holds, so a reserved
    host is no more supply than a busy one.
    """
    nodes = {label: node for label, node in (evidence.get("nodes") or {}).items()
             if isinstance(node, dict)}
    readable = [node for node in nodes.values() if "error" not in node]
    if not readable or any("containers" not in node for node in readable):
        return None
    ledger = (evidence.get("head") or {}).get("lease_ledger") or {}
    at = _parse(evidence["at"]).timestamp()
    held = _fence_hosts(evidence)
    for lease in ledger.get("leases") or []:
        try:
            live = float(lease.get("expires_at") or 0) > at
        except (TypeError, ValueError):
            live = False
        if live:
            held.update(lease.get("hosts") or [])
    hosts = sum(1 for label, node in nodes.items()
                if "error" not in node and not node.get("containers") and label not in held)
    bootable = sum(1 for task in register.get("tasks") or []
                   if isinstance(task, dict) and task.get("state") == "queued"
                   and task.get("recipe"))
    if bootable >= hosts:
        return None
    return (f"**⚠ supply: {bootable} bootable row{'s' if bootable != 1 else ''} · "
            f"{hosts} host{'s' if hosts != 1 else ''}**")


def window_row(evidence: dict) -> tuple[str, str]:
    head = evidence.get("head") or {}
    lock = head.get("window_lock")
    if not lock:
        return ("**not collected** at this read",
                "`.local/fleet-window.lock` was not read in this census")
    if not lock.get("present"):
        return ("**no manual lock** at this read",
                "`.local/fleet-window.lock` is **absent** on the head"
                + (f" (read `{head['read']}`)" if head.get("read") else ""))
    return ("**manual lock held**",
            f"`.local/fleet-window.lock` is present on the head: **{_f(lock.get('size'))} B**, "
            f"mtime **`{lock.get('mtime')}`** local")


def health_error(evidence: dict) -> list[str]:
    """The loud block when the scheduler's health record is failed, missing or stale.

    systemd's `active` is not a queue read: the supervisor can fail its register read every 30 s
    for hours while the unit stays up. The record is the supervisor's own account of its last
    cycle, and a missing or old one is the same failure as a reported `fail` (owner directive
    2026-12-03).
    """
    head = evidence.get("head") or {}
    health = head.get("health")
    at = _parse(evidence["at"])
    if not health:
        reason = "the health file was not read in this census"
    elif not health.get("present"):
        reason = ("`~/.campaign-state/health.json` is absent on the head — the supervisor has "
                  "written no cycle")
    elif health.get("error"):
        reason = f"the health file is not JSON: {health['error']}"
    else:
        record = health.get("record") or {}
        if record.get("queue_read") != "ok":
            return ["## Campaign health FAILED — queue read", "",
                    f"`sparkrun-campaign` last reported "
                    f"**`queue_read: {record.get('queue_read')}`** at `{record.get('ts')}`:", "",
                    "```", str(record.get("detail") or "(no detail)"), "```", "",
                    f"The record names **{_f(record.get('leases'))} live lease(s)**; a unit that "
                    "fails its queue read every 30 s still reports `active` in systemd.", ""]
        try:
            age = (at - _parse(str(record.get("ts")))).total_seconds()
        except (TypeError, ValueError):
            age = None
        if age is None:
            reason = f"the health record's ts is unreadable: {record.get('ts')!r}"
        elif age > HEALTH_MAX_AGE:
            reason = (f"the health record is {age:.0f} s old at this census "
                      f"(> {HEALTH_MAX_AGE:.0f} s): the supervisor is not cycling")
        else:
            return []
    return ["## Campaign health FAILED — no usable record", "",
            f"{reason}.", "",
            "The board cannot say whether the scheduler's queue read works; treat the campaign "
            "row as unknown, not idle.", ""]


def campaign_row(evidence: dict) -> tuple[str, str]:
    head = evidence.get("head") or {}
    campaign = head.get("campaign")
    ledger = head.get("lease_ledger") or {}
    leases = ledger.get("leases") or []
    fences = ledger.get("fenced") or []
    if not campaign:
        return ("`sparkrun-campaign` — state not read",
                "the campaign unit's state was not collected in this census")
    delta = (head.get("delta") or {}).get("campaign_restarts")
    tail = f", **{_delta(delta)}** on the base" if delta is not None else ""
    fenced = ", ".join(f"`{fence.get('fenced_by')}`" for fence in fences if fence.get("fenced_by"))
    what = (f"head user unit `sparkrun-campaign` reads **`{campaign.get('active')}`** / "
            f"**`{campaign.get('sub')}`** (`MainPID` **{_f(campaign.get('pid'))}**, `NRestarts` "
            f"**{_f(campaign.get('restarts'))}**{tail}); the lease ledger holds "
            f"**{len(leases)} lease(s)**" + (f" and fence(s) {fenced}" if fenced else ""))
    health = (head.get("health") or {}).get("record") or {}
    if health.get("queue_read"):
        what += (f"; its last cycle (`{health.get('ts')}`) read the queue "
                 f"**{health.get('queue_read')}**")
    states = health.get("states") or {}
    breakdown = ", ".join(f"{count} {state}" for state, count in states.items())
    runnable = health.get("runnable")
    lead = f"`sparkrun-campaign` — {campaign.get('active')}"
    if isinstance(runnable, int):
        lead += f", {runnable} runnable"
    lead += ", " + ("no lease" if not leases else f"{len(leases)} lease(s)")
    if breakdown:
        what += f"; **{runnable} runnable** ({breakdown})"
    return (lead, what)


def lease_row(evidence: dict) -> tuple[str, str]:
    ledger = (evidence.get("head") or {}).get("lease_ledger") or {}
    leases = ledger.get("leases") or []
    fences = ledger.get("fenced") or []
    if not ledger:
        return ("**not collected** at this read",
                "the head's lease ledger was not read in this census")
    cells = []
    for fence in fences:
        hosts = ", ".join(f"`{host}`" for host in fence.get("hosts") or [])
        serve = fence.get("serve") or {}
        cells.append(f"fence **`{fence.get('fenced_by')}`** on {hosts or '—'} "
                     f"(`fenced_at` `{fence.get('fenced_at')}`, "
                     f"{fence.get('reason') or 'no reason recorded'}, serve "
                     f"`{serve.get('task_id')}` / image `{serve.get('image_id')}`)")
    what = (f"the head's repo ledger `.local/fleet-leases.json` "
            f"({_f(ledger.get('size'))} B, sha **`{(ledger.get('sha256') or 'unread')[:8]}…`**, "
            f"mtime **`{ledger.get('mtime')}`** local) holds "
            + ("; ".join(cells) if cells else "no fence")
            + f" and **{len(leases)} lease(s)**")
    return (f"**{len(fences)} fence(s), {len(leases)} lease(s)**", what)


def publication_row(evidence: dict, evidence_name: str) -> tuple[str, str]:
    first, last = _node_reads(evidence)
    register = evidence.get("register") or {}
    base = evidence.get("base")
    what = (f"fresh census (`{first}`–`{last}`) written to `{evidence_name}` and composed on the "
            f"base census `{base or 'none'}`; the queue blocks are rendered from "
            f"`{register.get('path') or 'mad-science/queue.json'}` sha "
            f"**`{(register.get('sha256') or 'unread')[:8]}…`**, and the landed rows from "
            f"`git log` over the 24 h before this census")
    return ("tick", what)


def node_row(evidence: dict, label: str, delta: dict) -> str:
    node = (evidence.get("nodes") or {}).get(label) or {}
    if "error" in node:
        return f"| {label} | **unreachable** — census error | {_cell(node['error'])} |"
    running = node.get("containers_running") or 0
    if running and label in _fence_hosts(evidence):
        role = "**fenced serve** — excluded from the research census"
    elif running:
        role = f"**live containers** — {running} running, research accounting"
    else:
        role = "**nothing live (no reservation)** — idle"
    first = (f"`{node.get('read')}` (`{_host(node.get('host'))}`): `docker ps -aq` "
             f"**{_f(node.get('containers_all'))}**, running **{_f(running)}**, volumes "
             f"**{_f(node.get('volumes'))}**, `:8000` listeners "
             f"**{_f(node.get('listeners_8000'))}**")
    if node.get("serve"):
        first += (f", `/v1/models` **{node['serve'].get('models')}**, `/health` "
                  f"**{node['serve'].get('health')}**")
    segments = [first]
    root = node.get("root") or {}
    segments.append(f"root **{_f(root.get('avail'))} B avail** ({_delta(delta.get('avail'))}, "
                    f"{_direction(delta.get('avail'))}) · **{_f(root.get('used'))} B used** "
                    f"({_delta(delta.get('used'))}, {_direction(delta.get('used'))})")
    if node.get("btime") is not None:
        segments.append(f"boot **`{_stamp(node['btime'])}`** (`btime`), `uptime` "
                        f"**{_f(node.get('uptime_s'))} s**")
    mem = node.get("mem") or {}
    mem_delta = delta.get("mem") or {}
    segments.append(
        ", ".join(f"`{key}` **{_f(value)} kB** ({_delta(mem_delta.get(key))})"
                  for key, value in mem.items()))
    ring = node.get("ring") or {}
    window = ring.get("window") or {}
    ring_delta = delta.get("ring") or {}
    # Only the ring's size is comparable tick to tick: each tick's in-window count is taken over
    # its own window (this census's base to this read), so subtracting the previous document's
    # count compares two different intervals and would read as a fall that never happened.
    segments.append(
        f"ring **{_f(ring.get('all'))}** events all-types "
        f"({_delta(ring_delta.get('all'))}), **{_f(window.get('lifecycle'))}** in-window "
        f"lifecycle and **{_f(window.get('exec'))}** in-window `exec`, oldest "
        f"`{ring.get('oldest')}`, newest `{ring.get('newest')}`")
    return f"| {label} | {role} | {_cell('<br>'.join(segments))} |"


def live_lease_rows(evidence: dict) -> list[str]:
    ledger = (evidence.get("head") or {}).get("lease_ledger") or {}
    at = _parse(evidence["at"]).timestamp()
    rows = []
    for lease in ledger.get("leases") or []:
        try:
            live = float(lease.get("expires_at") or 0) > at
        except (TypeError, ValueError):
            live = False
        if not live:
            continue
        hosts = ", ".join(f"`{host}`" for host in lease.get("hosts") or []) or "—"
        rows.append(f"| `{lease.get('id') or 'lease'}` | {_cell(lease.get('holder') or '—')} | "
                    f"{hosts} leased"
                    + (f" for `{lease.get('window')}`" if lease.get("window") else "")
                    + f"; expires `{_stamp(lease['expires_at'])}` |")
    return rows


# ---------------------------------------------------------------- Work queue / Landed

#: The Landed table is a rolling day, not history: a tick after a long gap must not replay a week
#: of commits, and a short interval must not shrink it to the board's own commits.  The owner reads
#: it for the day's work, so the start is always the 24 h before the census, never the base stamp.
LANDED_WINDOW = timedelta(hours=24)


def landed_window(evidence: dict) -> datetime:
    """The first instant Completed Work covers: the 24 h before this census, always.

    The base census stamp used to raise this start, so an ordinary timer fire showed only the
    commits since the previous tick — which, on a fast tick, are the board commits themselves.
    The base is still the delta interval for the In flight columns; it has no say here.
    """
    return _parse(evidence["at"]) - LANDED_WINDOW


def landed_window_line(evidence: dict) -> str:
    """One derived line naming the window, so a reader can tell why older rows are absent."""
    stamp = landed_window(evidence).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"Window: commits since `{stamp}` — the 24 h before this census, newest first."


def landed_rows(repo: Path, since: datetime) -> list[str]:
    """Rows for commits authored at or after `since`, newest first, as `git log` orders them."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "log", "--format=%h %at %s"],
            capture_output=True, text=True)
    except OSError as exc:
        return [f"| — | — | `git log` unavailable: {_cell(exc)} |"]
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip().splitlines()
        return [f"| — | — | `git log` failed: {_cell(detail[-1] if detail else proc.returncode)} |"]
    rows = []
    for line in proc.stdout.splitlines():
        fields = line.split(" ", 2)
        if len(fields) != 3:
            continue
        sha, epoch, subject = fields
        if int(epoch) < since.timestamp():
            continue
        when = datetime.fromtimestamp(int(epoch), timezone.utc).astimezone(_ET)
        rows.append(f"| {when.strftime('%m-%d %H:%M')} | `{sha}` | {_cell(subject)} |")
    return rows


def render(evidence: dict, prev: dict | None, register: Path, repo: Path,
           evidence_name: str) -> str:
    tq = _task_queue()
    data = tq.load(register)
    deltas = _deltas(evidence, prev)
    at = _parse(evidence["at"]).astimezone(_ET)
    title = f"# Board"
    subtitle = f"_Generated {at.strftime('%Y-%m-%d %H:%M')} ET_"

    cells = [census_row(evidence), pool_row(evidence), queue_row(evidence, data),
             window_row(evidence), campaign_row(evidence), lease_row(evidence),
             publication_row(evidence, evidence_name)]
    keys = ["census", "pool", "queue", "window", "campaign", "lease", "publication"]
    health = health_error(evidence)
    if health:
        # Never a normal campaign row over a failed/missing/stale record: the loud block above
        # is the verdict, and the row says so instead of implying an idle supervisor.
        cells[keys.index("campaign")] = (
            "`sparkrun-campaign` — **health FAILED**",
            "the supervisor's own health record is failed, missing or stale; see the block above")
    inflight = [f"| {key} | {_cell(owner)} | {_cell(what)} |"
                for key, (owner, what) in zip(keys, cells)]
    inflight += [node_row(evidence, label, deltas.get(label) or {})
                 for label in sorted(evidence.get("nodes") or {})]
    inflight += live_lease_rows(evidence)
    fleet = [line for line in (fleet_line(evidence, data), supply_line(evidence, data)) if line]

    graph, graph_warnings = tq.graph_body(data)
    for warning in graph_warnings:
        print(f"board-render: graph: {warning}", file=sys.stderr)

    lines = [title, subtitle]
    if health:
        lines += ["", *health]
    lines += ["", "## In flight",
              "| where | owner | what |",
              "|---|---|---|", *inflight]
    for warning in fleet:
        lines += ["", warning]
    lines += ["", "## Work Queue", "```mermaid", *graph, "```", "",
              *tq.board_rows(data, register),
              "", "## Completed Work", landed_window_line(evidence), "",
              "| time ET | commit | one clause |", "|---|---|---|",
              *landed_rows(repo, landed_window(evidence))]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render STATUS.md from census evidence.")
    parser.add_argument("--evidence", required=True, help="census evidence JSON")
    parser.add_argument("--prev", help="previous evidence JSON, for the deltas")
    parser.add_argument("--register", default="mad-science/queue.json",
                        help="task register, relative to --repo")
    parser.add_argument("--repo", default=".", help="checkout the register and git log live in")
    parser.add_argument("--out", default="-", help="output path (default: stdout)")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    register = Path(args.register)
    if not register.is_absolute():
        register = repo / register
    try:
        evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
        prev = json.loads(Path(args.prev).read_text(encoding="utf-8")) if args.prev else None
    except (OSError, ValueError) as exc:
        print(f"board-render: cannot read its inputs: {exc}", file=sys.stderr)
        return 1
    try:
        text = render(evidence, prev, register, repo, Path(args.evidence).name)
    except Exception as exc:  # a QueueError from the register, or a malformed evidence document
        print(f"board-render: {exc}", file=sys.stderr)
        return 1

    tq = _task_queue()
    problems = ([(line, rule, detail) for line, rule, detail in tq.lint_markdown(text)]
                + [(line, "cluster-address", hit) for line, hit in tq.address_problems(text)]
                + list(tq.inflight_problems(text)))
    if problems:
        for line, rule, detail in problems:
            print(f"board-render:{line}: {rule}: {detail}", file=sys.stderr)
        return 1
    if args.out == "-":
        sys.stdout.write(text)
    else:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
