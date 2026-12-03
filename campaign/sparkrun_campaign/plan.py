"""What runs next, and on which hosts.

Two plan sources, one placement rule. A **manifest** is a hand-written list whose order is the
plan. A **queue campaign** reads the register (`mad-science/queue.json`) instead: rows that name a
`recipe` and its `tp` are the work, ordered by the register's own weighted order, which is read from
`tools/task-queue.py queue --json` rather than re-derived here -- one implementation of the weight
arithmetic, not two. The declared host set is still the whole node set a campaign may use; the
director discovers *work*, never nodes.

Ordering is the manifest's order. There is no static partition of the plan into per-node slices:
the 2026-11-04 campaign lost 2.02 node-hours because one node's slice ended with a 132-minute arm
while the other node sat idle with nothing queued. A static slice cannot see its peer's queue; a
director that hands the next pending arm to whichever slot is free can, so that is the only
placement rule here.

Assignment is a pure function of (order, arm records, free hosts). It takes no clock and does no
I/O, which is what lets the placement rules -- a leaked host, an arm awaiting a reap, a TP=2 arm
with one host free -- be tested without a fleet.
"""

from __future__ import annotations

import fcntl
import json
import os
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .evidence import Verdict, skip_line
from .state import FAILED, LEASED, PENDING, SKIPPED

#: Runtime keys a recipe may carry. `tp` is the tensor-parallel width; the manifest is where that
#: decision lives because it is a property of the arm, not of the run, and the rank count is
#: `tp * pp` (`pp` defaults to 1 -- tp 2 x pp 3 is the six-node shape, `next_assignment` reads
#: `nodes`). A queue row may ask for a quartet (`tp=4`), which `queue_entries` admits only when
#: four hosts are declared; the register itself stays tp in {1,2,4}.
TP_VALUES = (1, 2)
#: The register, relative to `--repo-root`, when `--queue` is given without a path.
DEFAULT_QUEUE = "mad-science/queue.json"
#: Hosts a memory-risky shape may not take. `.30` is the head: it carries ssh, NetworkManager and
#: BeeGFS, and a global pool overrun there takes those units with it, so the memory-overrunning
#: shapes run on the other five while `.30` stays an ordinary worker for the rest. Shorthand on
#: purpose: tracked files may not carry cluster addresses or the head's hostname (the hygiene
#: gate), so a hostname-declared set names the head through `--exclude-host` /
#: `$CAMPAIGN_EXCLUDE_HOSTS`. A host matches an entry exactly or by the `.30` tail (an address
#: ending in `.30` matches `.30`). A pool that omits the excluded host is the safe case -- nothing
#: there can be leased; the plan refuses only when the record host is itself a declared rank under
#: a name the shorthand cannot match, because then the guard would look installed and do nothing.
MEMORY_RISKY_EXCLUDED_HOSTS = (".30",)
#: Seconds a campaign write waits for the workstation publisher to put its sha on origin before
#: the cycle stops. The publisher timer fires every two minutes (owner directive 2026-12-03).
PUBLISH_WAIT = 150.0
#: Hosts the standing queue supervisor never ranks (owner directive 2026-12-02): `.30` carries the
#: head's own access and pool services, and `.35` is reserved for the owner's production tail. A
#: queue-mode deployment that declares either refuses at start-up. A manifest campaign is a
#: session's own decision and keeps its separate exclusion/record gates.
SUPERVISOR_RESERVED_HOSTS = (".30", ".35")


def barred(host: str, entries: tuple[str, ...] | list[str]) -> bool:
    """Whether `host` matches any exclusion entry (exact, or the `.30` tail shorthand)."""
    return any(host == entry or (entry.startswith(".") and host.endswith(entry))
               for entry in entries)


#: The one flag that turns the record-host refusal into a declared risk. The campaign's `--root`
#: carries `state.json`, its lock, the socket and the receipts, so the host the director runs on is
#: also the host that would notice a lost rank: a shape taking it loses the lease record and the
#: service with the node. Nothing about that is memory safety -- `.30`'s earlyoom window is a
#: different question, and a six-node boot on `.30` needs both answered.
RECORD_RISK_FLAG = "--accept-record-risk"
#: SIOCGIFADDR: an interface's address without a resolver.
_SIOCGIFADDR = 0x8915


def local_identities() -> set[str]:
    """The names and addresses that identify this host, read without a DNS lookup.

    A resolver that hangs must not be able to block a start (the 0.4.2 `getaddrinfo` hang), so
    only `gethostname()` and the interface addresses are read.
    """
    host = socket.gethostname()
    names = {host, host.split(".")[0]}
    return {name.strip().lower() for name in names if name.strip()} | _addresses()


def _addresses() -> set[str]:
    """This host's IPv4 interface addresses.

    shortcut: IPv4 only -- every host set this fleet declares is IPv4; read
    `/proc/net/if_inet6` too when an IPv6 host set first appears.
    """
    found: set[str] = set()
    for _index, name in socket.if_nameindex():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                packed = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR,
                                     struct.pack("256s", name[:15].encode()))
            except OSError:
                continue
        found.add(socket.inet_ntoa(packed[20:24]))
    return found


def record_hosts(hosts: list[str] | tuple[str, ...],
                 identities: set[str] | None = None) -> tuple[str, ...]:
    """The declared hosts that hold this campaign's record: this machine, by name or address.

    The record root is a directory on the host the director runs on, so the record host is
    detected from the running host, never from a tracked name (the hygiene gate forbids the head's
    hostname in tracked files).
    """
    here = local_identities() if identities is None else identities
    here = {name.strip().lower() for name in here}
    return tuple(host for host in hosts if host.strip().lower() in here)


def record_conflict(owner: str, nodes: int, hosts: list[str] | tuple[str, ...],
                    record: tuple[str, ...] | list[str]) -> None:
    """Refuse a shape that cannot be placed without the host holding the campaign record root.

    `nodes` ranks drawn from `hosts` avoid `record` only while there are that many hosts outside
    it; when there are not, every placement puts a rank on the record host, and losing that node
    takes `state.json`, the lease record and the service that would reap the arm. The two ways
    forward are named, because a guardrail that could be satisfied by reading the code is not one.
    """
    held = [host for host in record if host in hosts]
    if not held:
        return
    outside = len([host for host in hosts if host not in record])
    if nodes <= outside:
        return
    raise PlanError(
        f"{owner}: {nodes} ranks over {len(hosts)} declared hosts cannot avoid "
        f"{', '.join(held)}, which holds the campaign record (state.json, its lock, the socket "
        f"and the receipts under --root): that node dropping takes the lease record and the "
        f"service that would notice. Either run the director from a host that is not a rank -- "
        f"with ~/.config/sparkrun/clusters/WOPR.yaml present there, or tools/run-arm.sh refuses "
        f"it as a launch host -- and keep --root outside the rank set; or declare the risk with "
        f"{RECORD_RISK_FLAG} \"<why>\", which records the acceptance in the journal and "
        f"state.json")


def record_gate(entries: list[dict[str, Any]], hosts: list[str] | tuple[str, ...],
                record: tuple[str, ...] | list[str], accept: str = "") -> list[str]:
    """(lines to print) for the record-host gate: refuse the impossible shapes, else announce.

    With `accept` (the operator's own words) every shape proceeds and the acceptance is printed;
    without it, `record_conflict` refuses the shapes that must take the record host, and the rest
    are left to placement, which keeps that host out of the free list unless the risk is accepted.
    """
    held = [host for host in record if host in hosts]
    if accept:
        return ([f"record-risk-accepted: {','.join(held)} ({accept})"] if held else [])
    for entry in entries:
        record_conflict(str(entry["arm"]), int(entry.get("nodes") or entry["tp"]), hosts, held)
    if not held:
        return []
    return [f"record-held: {','.join(held)} (campaign record root; a shape takes it only when "
            f"{RECORD_RISK_FLAG} declares the risk)"]


def memory_risky(row: dict[str, Any]) -> bool:
    """Whether a shape may not take an excluded host.

    The row decides, explicitly: `memory_risky: true`, or `exclude_hosts` naming hosts for this
    arm alone. Absent both, the shape is judged on its **rank count** -- `nodes`, else `tp` -- and
    four or more ranks is the class that has overrun the pool. `tp` alone is wrong in both
    directions: a TP=2 x PP=3 six-node shape overruns while a ~20 GiB/rank quartet does not, so a
    `tp >= 4` test passes the first and a `tp == 4` test misses it. `node_cost: quartet` stays a
    declaration of its own, and an explicit `memory_risky: false` overrides the rank count for a
    shape measured to fit.
    """
    if "memory_risky" in row:
        return bool(row["memory_risky"])
    return (bool(row.get("exclude_hosts")) or row.get("node_cost") == "quartet"
            or int(row.get("nodes") or row.get("tp") or 1) >= 4)


def waiver(owner: str, row: dict[str, Any], risky: bool,
           excluded: tuple[str, ...] | None = None) -> tuple[list[str], str]:
    """(hosts this boot may take despite the exclusion, its declared window name).

    Owner ruling 2026-11-11 (#2): an excluded host is waivable only inside a window named per boot
    and only by that boot's own declaration. A declaration without a window name is the silent
    placement the ruling forbids, so it refuses the plan; when the run's exclusion set is known
    (`excluded`), a waiver naming none of its hosts refuses too, because it could never be used
    and would read as a guard that was not one.
    """
    declared = row.get("allow_hosts") or ()
    window = str(row.get("window") or "").strip()
    if not declared:
        return [], ""
    if not isinstance(declared, (list, tuple)) or not all(
            isinstance(host, str) and host.strip() for host in declared):
        raise PlanError(f"{owner}: allow_hosts must be a list of host strings, got {declared!r}")
    hosts = [host.strip() for host in declared]
    if not risky:
        raise PlanError(f"{owner}: allow_hosts {hosts} without memory_risky; only a memory-risky "
                        "shape may waive the exclusion")
    if not window:
        raise PlanError(f"{owner}: allow_hosts {hosts} without a declared `window` name; the "
                        "exclusion is waivable only inside a window named per boot")
    if excluded is not None and not any(barred(host, excluded) for host in hosts):
        raise PlanError(f"{owner}: allow_hosts {hosts} names no excluded host "
                        f"{list(excluded)}; the waiver would be inert")
    return hosts, window


class PlanError(RuntimeError):
    """The plan cannot be issued as written. Never plan around a broken one."""


class RegisterError(RuntimeError):
    """The register refused a read or a write. Never read as "nothing to do"."""


class Register:
    """The queue register: plan source and the one writer of claims, via `tools/task-queue.py`.

    Shelled out, never imported: `tools/` is stdlib-only and dash-named, and the tool owns the
    register's atomic save -- a second writer here would race its own lock out of existence. The
    ordering, the tiering and the weight arithmetic are the tool's too, so this package carries no
    second copy to drift.
    """

    def __init__(self, tool: str | Path, queue: str | Path, session: str,
                 run: Callable[..., Any] = subprocess.run, publish: bool = True):
        self.tool = Path(tool)
        self.queue = Path(queue)
        self.session = session
        self._run = run
        #: Rows the tolerant `queue --json` named as defective, with their reasons.
        self.skipped: list[dict[str, Any]] = []
        #: A machine write must reach origin (owner directive 2026-12-03): the campaign's own
        #: placement reads origin, so a local-only block would be re-leased and re-failed.
        self.publish = publish
        self.publish_failed = ""
        parent = self.queue.parent
        self.repo_root = parent.parent if parent.name == "mad-science" else parent

    def _call(self, *args: str) -> str:
        command = [sys.executable, "-B", str(self.tool), "--file", str(self.queue), *args]
        result = self._run(command, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise RegisterError(f"{' '.join(args)}: rc={result.returncode}: "
                                f"{(result.stderr or '').strip()[:300]}")
        if self.publish and args and args[0] in ("update", "add"):
            self._publish(args)
        return result.stdout

    def _publish(self, args: tuple[str, ...]) -> None:
        """Commit and push the register write; a push race is retried, a conflict refuses loudly.

        The campaign's placement reads `origin/main`, so a local-only write would be invisible to
        the next cycle: `hy-mt3` was blocked in the head's worktree while origin still queued it,
        and the campaign re-leased and re-failed it (measured 2026-12-03). A push race is one
        fetch+rebase and one retry; a conflict aborts the rebase and raises, never a silent local
        hold.
        """
        root = Path(self.repo_root)
        if not (root / ".git").exists():
            return
        task = args[args.index("--id") + 1] if "--id" in args else "register"
        state = args[args.index("--state") + 1] if "--state" in args else ""
        message = f"Campaign: {task} {state}".strip()
        env = {**os.environ, "HOME": str(Path.home())}

        def run(*argv: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", str(root), *argv],
                                  capture_output=True, text=True, env=env)

        add = run("add", "--", "mad-science/queue.json")
        if add.returncode != 0:
            self.publish_failed = f"register add failed: {(add.stderr or add.stdout).strip()[:300]}"
            raise RegisterError(self.publish_failed)
        commit = run("commit", "-m", message, "--", "mad-science/queue.json")
        if commit.returncode != 0 and "nothing to commit" not in (commit.stdout + commit.stderr):
            self.publish_failed = (
                f"register commit failed: {(commit.stderr or commit.stdout).strip()[:300]}")
            raise RegisterError(self.publish_failed)
        for attempt in (1, 2):
            push = run("push", "origin", "HEAD:main")
            if push.returncode == 0:
                self.publish_failed = ""
                return
            if attempt == 2:
                # The head has no GitHub credential: commit locally, journal the pending sha,
                # and wait for the workstation publisher to put it on origin. No local-only
                # write proceeds; the wait expiring stops the cycle (owner directive 2026-12-03).
                sha = run("rev-parse", "HEAD").stdout.strip()
                print(f"publish-pending {sha}", flush=True)
                deadline = time.time() + PUBLISH_WAIT
                while time.time() < deadline:
                    run("fetch", "--quiet", "origin", "main")
                    if run("merge-base", "--is-ancestor", sha,
                           "origin/main").returncode == 0:
                        self.publish_failed = ""
                        print(f"publish: {sha[:8]} is on origin/main", flush=True)
                        return
                    time.sleep(5)
                self.publish_failed = (
                    f"publish-pending {sha} not on origin/main after 150 s")
                raise RegisterError(self.publish_failed)
            run("fetch", "origin", "main")
            rebase = run("rebase", "origin/main")
            if rebase.returncode != 0:
                run("rebase", "--abort")
                self.publish_failed = (
                    f"register push race could not be rebased: "
                    f"{(rebase.stderr or rebase.stdout).strip()[:300]}")
                raise RegisterError(self.publish_failed)

    def rows(self) -> list[dict[str, Any]]:
        """Every runnable task, in the register's own weighted order; defects are kept aside.

        The tool's scheduler read is tolerant: a defective row is named in `skipped` with its
        reason and the rest is ordered (owner directive 2026-12-03). A legacy list is accepted.
        """
        try:
            payload = json.loads(self._call("queue", "--json"))
        except ValueError as exc:
            raise RegisterError(f"{self.queue}: queue --json is not JSON: {exc}") from exc
        if isinstance(payload, list):
            self.skipped = []
            return payload
        if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
            raise RegisterError(f"{self.queue}: queue --json is not a task list")
        self.skipped = [entry for entry in payload.get("skipped") or []
                        if isinstance(entry, dict)]
        return payload["tasks"]

    def publish_register(self) -> str:
        """Push a register divergence that is ahead of origin; return the commit or "".

        The fallback for a write whose publish failed or a peer's local commit: before every read,
        an ahead worktree register is pushed and logged, so placement never runs on a local-only
        state (owner directive 2026-12-03).
        """
        root = Path(self.repo_root)
        if not (root / ".git").exists():
            return ""
        env = {**os.environ, "HOME": str(Path.home())}

        def run(*argv: str) -> subprocess.CompletedProcess:
            return subprocess.run(["git", "-C", str(root), *argv],
                                  capture_output=True, text=True, env=env)

        run("fetch", "origin", "main")
        counts = run("rev-list", "--left-right", "--count", "origin/main...HEAD")
        try:
            ahead = int((counts.stdout or "0 0").split()[1])
        except (IndexError, ValueError):
            ahead = 0
        if ahead <= 0:
            return ""
        if run("diff", "--quiet", "HEAD", "--", "mad-science/queue.json").returncode != 0:
            run("add", "--", "mad-science/queue.json")
            run("commit", "-m", "Campaign: publish the register divergence",
                "--", "mad-science/queue.json")
        for attempt in (1, 2):
            push = run("push", "origin", "HEAD:main")
            if push.returncode == 0:
                return run("rev-parse", "HEAD").stdout.strip()
            run("fetch", "origin", "main")
            rebase = run("rebase", "origin/main")
            if rebase.returncode != 0:
                run("rebase", "--abort")
                self.publish_failed = (
                    f"register divergence could not be rebased: "
                    f"{(rebase.stderr or rebase.stdout).strip()[:300]}")
                raise RegisterError(self.publish_failed)
        self.publish_failed = (
            f"register divergence push refused: {(push.stderr or push.stdout).strip()[:300]}")
        raise RegisterError(self.publish_failed)

    def update(self, task_id: str, **fields: Any) -> None:
        """The tool is the writer: `update` relinks, validates, then replaces the file atomically."""
        argv = ["update", "--id", task_id]
        for key, value in fields.items():
            argv += [f"--{key.replace('_', '-')}", str(value)]
        self._call(*argv)

    def state(self, task_id: str) -> str:
        """The row's state as the file says now, or "" when the row is gone."""
        return next((str(row.get("state", "")) for row in self.rows()
                     if row.get("id") == task_id), "")

    def note(self, task_id: str, why: str) -> str:
        """The row's notes with `why` appended, because `--notes` replaces the whole cell."""
        current = next((str(row.get("notes", "")) for row in self.rows()
                        if row.get("id") == task_id), "")
        return f"{current} — {why}" if current else why

    def ask(self, task_id: str, arm: str, why: str, mdir: str = "") -> str:
        """The human-intervention row that holds a blocked arm; returns its id.

        A `blocked` row must name its blocker (`QUEUE.md` §States and transitions, owner directive
        2026-11-22), and a campaign's non-measured outcome *is* an owner question: the arm could not
        be measured and a human has to look. The ask is created once per (row, question) and reused
        — a second identical question would split the owner's answer across two rows — and a `done`
        ask (already answered) is not reopened: the next block of the same row gets a numbered one.
        """
        base = f"ask-campaign-{task_id}"
        for candidate in [base, *[f"{base}-{n}" for n in range(2, 10)]]:
            state = self.state(candidate)
            if not state:
                self._call(
                    "add", "--id", candidate, "--state", "ask", "--estimate-h", "0.5",
                    "--title", f"Ask: human intervention for {arm} — {why}",
                    "--notes",
                    (f"QUESTION FOR THE OWNER: the campaign could not measure {arm} — {why}. "
                     f"The row {task_id} is blocked on this answer; nothing else is outstanding. "
                     f"OPTIONS: (a) the arm is not worth another attempt — close {task_id} with the "
                     f"reason; (b) it is — say what to change and return {task_id} to queued. "
                     f"ANSWER: done --id {candidate}, then act on {task_id}."),
                    "--provenance",
                    (f"campaign settle: {arm} ({why}); arm receipt {mdir or '-'}"),
                    "--blocks", task_id)
                return candidate
            if state != "done":
                blocks = self._blocks(candidate)
                if task_id not in blocks:
                    self._call("update", "--id", candidate,
                               "--blocks", ",".join([*blocks, task_id]))
                return candidate
        raise RegisterError(f"{task_id}: no free ask id for the human-intervention row "
                            f"({base} and 8 suffixes are all done)")

    def _blocks(self, task_id: str) -> list[str]:
        """The row's `blocks` list as the file says now."""
        return next(([str(b) for b in row.get("blocks", [])] for row in self.rows()
                     if row.get("id") == task_id), [])


def row_arm(row: dict[str, Any]) -> str:
    """The arm a register row names: its recipe's basename, or "" for an authoring row."""
    recipe = row.get("recipe")
    return Path(str(recipe)).stem if recipe else ""


def row_runnable(row: dict[str, Any], session: str) -> bool:
    """A row a campaign may claim now: explicit `queued` (or our own claim), no hold."""
    state = row.get("state")
    ours = state == "running" and row.get("claimed_by") == session
    return (state == "queued" or ours) and row.get("blocked_by") == []


def done_sibling(rows: list[dict[str, Any]], arm: str, task: str) -> str:
    """The id of a `done` row naming this recipe other than `task`, or "".

    Owner decision 2026-11-22: a done sibling no longer holds its recipe, so a measured arm may
    be re-run. The reuse row must produce **its own** receipt — the one already on disk is the
    sibling's — so both the plan and the director's receipt adoption ask this question.
    """
    for row in rows:
        if (row.get("state") == "done" and str(row.get("id", "")) != task
                and row.get("recipe") and Path(str(row["recipe"])).stem == arm):
            return str(row.get("id", ""))
    return ""


def sibling_hold(others: list[dict[str, Any]], session: str) -> str:
    """The strictest row sharing a recipe that holds it, as a log phrase, or "".

    One recipe named by several rows is one arm. A `blocked` row holds it (that row is an
    external gate on the arm) and another session's `running` row holds it — the double-boot
    protection is the rule's point, not the recipe's ownership. A **`done`** row does not hold:
    owner decision 2026-11-22, reuse is allowed and the reuse row writes its own receipt (see
    `done_sibling` and the director's adoption guard). Two runnable rows are not a hold but an
    ambiguity `queue_entries` skips by name.
    """
    order = {"blocked": 0, "running": 1}
    held = [row for row in others
            if row.get("state") != "done" and not row_runnable(row, session)]
    if not held:
        return ""
    worst = min(held, key=lambda row: order.get(str(row.get("state")), 3))
    state = worst.get("state")
    if state == "queued":
        held_by = ", ".join(str(ref) for ref in worst.get("blocked_by") or [])
        return (f"sibling {worst.get('id', '?')} is held by "
                f"{held_by or 'a missing blocked_by list'}")
    return f"sibling {worst.get('id', '?')} is {state!r}"


def queue_entries(rows: list[dict[str, Any]], hosts: list[str], session: str,
                  held: set[str] | frozenset[str] = frozenset(),
                  excluded_hosts: tuple[str, ...] = MEMORY_RISKY_EXCLUDED_HOSTS,
                  record: tuple[str, ...] | None = None,
                  ) -> tuple[list[dict[str, Any]], list[str], dict[str, str]]:
    """(entries, explanation lines, arm -> why it is not runnable) from the register's ordering.

    Only `queued` rows that name a `recipe` and `tp` are work: `blocked`/`done` are somebody else's
    answer and `running` is another session's claim. `backlogged` is not prepared work, and
    `researching`/`authoring` are excluded by state — preparation has an owner and is never handed
    to a scheduler — so the preparation rows are counted on their own line instead of listed: the
    register is mostly prose work and a line per row would bury the exclusions that matter. A row
    whose `tp` exceeds the declared host count is still adopted, never truncated onto fewer nodes:
    it is the plan build that records it `unplaceable` by name (`plan.unplaceable_reason`), because
    a row dropped here would be indistinguishable from a row the register holds. A row whose
    `blocked_by` is
    not an explicit empty list is held too, whatever its `state`: the mirror is the register's
    structural hold, and a missing field is not an edit that opens one. A recipe named by several
    rows is one arm, so a `blocked` or `done` sibling holds it even while the row being read says
    `queued` (the skip names the sibling and its state); two runnable rows for one recipe are an
    ambiguity skipped by name for that tick, because the register has not said which row the
    numbers would close.

    A `running` row under this campaign's own session id is still offered when `held` (the arms the
    campaign already has) contains it: that is the in-flight arm a restart must finish, and the
    campaign's own lease/reap record is what makes re-assignment safe. The same row with no
    campaign state behind it is a stale claim from a root that was lost -- refused by name, because
    adopting it would boot an arm whose previous boot nobody has verified stopped.

    `record` is the declared hosts that hold this campaign's record root; it decides whether an
    exclusion that matches no declared host is vacuous (the excluded host is not in the pool) or a
    broken guard (the record host is a rank under a name the shorthand cannot match).
    """
    record = record_hosts(hosts) if record is None else tuple(record)
    entries: list[dict[str, Any]] = []
    lines: list[str] = []
    excluded: dict[str, str] = {}
    owner: dict[str, str] = {}
    authoring = 0
    preparing = 0
    by_recipe: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("recipe"):
            by_recipe.setdefault(row_arm(row), []).append(row)
    for row in rows:
        task = str(row.get("id", "?"))
        state = row.get("state")
        recipe, tp = row.get("recipe"), row.get("tp")
        if not recipe or not tp:
            if state == "queued":
                authoring += 1      # queued prose/work rows: counted, because that is the queue
            elif state in ("researching", "authoring"):
                preparing += 1      # preparation has an owner; the scheduler never takes it
            continue
        arm = Path(str(recipe)).stem
        blocked_by = row.get("blocked_by")
        if blocked_by != []:
            # An explicit empty mirror is the register's "nothing holds this"; a live edge is a
            # hold whatever `state` says, and a missing field is not an edit that opens one.
            reason = ("register row has no blocked_by list" if not isinstance(blocked_by, list)
                      else f"blocked by {', '.join(str(ref) for ref in blocked_by)}")
            lines.append(f"queue-skip: {task} ({reason})")
            excluded[arm] = reason
            continue
        ours = state == "running" and row.get("claimed_by") == session
        if state != "queued" and not (ours and arm in held):
            reason = (f"claimed running by {session} with no campaign state (stale claim)"
                      if ours else
                      f"claimed running by {row.get('claimed_by') or 'another session'}"
                      if state == "running" else f"register state {state}")
            lines.append(f"queue-skip: {task} ({reason})")
            excluded[arm] = reason
            continue
        if state == "queued":
            # A row that cannot state its cost is not schedulable: the supervisor plans against
            # the register's estimate, and `0`/absent reads as free work that is not free.
            estimate = row.get("estimate_h")
            if (isinstance(estimate, bool) or not isinstance(estimate, (int, float))
                    or estimate <= 0):
                reason = (f"estimate_h {estimate!r} is not a positive number; a row without a "
                          "cost is not scheduled")
                lines.append(f"queue-skip: {task} ({reason})")
                excluded[arm] = reason
                continue
        risky = memory_risky(row)
        declared = row.get("exclude_hosts") or ()
        per_arm = tuple(str(host) for host in declared) if isinstance(declared, (list, tuple)) else ()
        allow, window = waiver(task, row, risky, tuple(excluded_hosts) + per_arm)
        if risky and tp <= len(hosts):
            # A shape that cannot be placed without an excluded host is refused by name, never
            # narrowed onto that host: the row stays queued for a human to reshape. A declared
            # waiver is the one exception, and the director proves the host's guardrails before
            # the lease record exists. A shape over the declared host count is not a spill risk
            # (it can never be placed at all): it is adopted, and the plan records it
            # `unplaceable` by name, so it never holds `drained()` false.
            barred_for_arm = tuple(excluded_hosts) + per_arm
            if barred_for_arm and not any(barred(host, barred_for_arm) for host in hosts):
                # A pool that omits the excluded host is the safe case -- nothing there can be
                # leased. Fail closed only when the record host is itself a declared rank under a
                # name the shorthand cannot match: then the guard would look installed and do
                # nothing while ordering took that host first.
                if record:
                    raise PlanError(
                        f"{task}: exclusion {', '.join(barred_for_arm)} matched no declared host "
                        f"{hosts!r} but {', '.join(record)} holds the campaign record; declare "
                        f"the head under one of those names or pass --exclude-host")
            safe = [host for host in hosts if not barred(host, barred_for_arm)]
            waived = [host for host in hosts
                      if barred(host, barred_for_arm) and barred(host, allow)]
            if tp > len(safe) + len(waived):
                hit = [host for host in hosts
                       if barred(host, barred_for_arm) and host not in waived]
                reason = (f"memory-risky shape needs {tp} ranks, {len(safe) + len(waived)} "
                          f"declared outside {', '.join(hit) or 'the excluded hosts'}")
                lines.append(f"queue-skip: {task} ({reason})")
                excluded[arm] = reason
                continue
        hold = sibling_hold([other for other in by_recipe.get(arm, []) if other is not row],
                            session)
        if hold:
            reason = f"recipe also named by {hold}"
            lines.append(f"queue-skip: {task} ({reason})")
            excluded[arm] = reason
            continue
        if arm in owner:
            # Two runnable rows for one recipe are an ambiguity, not a broken register: skip that
            # recipe for this tick and name both rows, so every other arm still runs.
            previous = owner[arm]
            entries[:] = [entry for entry in entries if entry["arm"] != arm]
            reason = f"{previous} and {task} both name recipe {recipe}"
            lines.append(f"queue-skip: {arm} ({reason})")
            excluded[arm] = reason
            owner[arm] = task
            continue
        owner[arm] = task
        entries.append({"arm": arm, "path": recipe, "tp": int(tp), "pp": 1, "nodes": int(tp),
                        "env": dict(row.get("env") or {}), "task": task,
                        "memory_risky": risky, "exclude_hosts": list(per_arm),
                        "allow_hosts": allow, "window": window,
                        "reuse": done_sibling(rows, arm, task)})
    if authoring:
        lines.append(f"queue: {authoring} row(s) queued without a recipe (authoring, not bootable)")
    if preparing:
        lines.append(f"queue: {preparing} row(s) researching/authoring — excluded by state, "
                     f"not bootable")
    return entries, lines, excluded


def load_manifest(path: str | Path) -> list[dict[str, Any]]:
    """Read and validate a campaign manifest: a JSON list of {arm, path, tp, pp?, env?}.

    `nodes` is `tp * pp`, so the six-node TP=2 x PP=3 shape is expressible here while the
    register's `tp` stays in {1, 2, 4}. `memory_risky`, `allow_hosts` and `window` are the same
    head-host waiver a register row may declare, and the director proves its guardrails before
    the lease.
    """
    path = Path(path)
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PlanError(f"cannot read {path}: {exc}") from exc
    except ValueError as exc:
        raise PlanError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(entries, list):
        raise PlanError(f"{path} must hold a list of arms")
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise PlanError(f"{path}: entry {index} is a {type(entry).__name__}, not an object")
        arm = entry.get("arm")
        recipe = entry.get("path")
        if not isinstance(arm, str) or not arm:
            raise PlanError(f"{path}: entry {index} has no `arm` string")
        if not isinstance(recipe, str) or not recipe:
            raise PlanError(f"{path}: {arm} has no `path` string")
        if arm in seen:
            raise PlanError(f"{path}: {arm} appears twice")
        seen.add(arm)
        tp = entry.get("tp", 1)
        if tp not in TP_VALUES:
            raise PlanError(f"{path}: {arm} has tp={tp!r}; expected one of {TP_VALUES}")
        pp = entry.get("pp", 1)
        if not isinstance(pp, int) or isinstance(pp, bool) or pp < 1:
            raise PlanError(f"{path}: {arm} has pp={pp!r}; expected a positive integer")
        env = entry.get("env") or {}
        if not isinstance(env, dict):
            raise PlanError(f"{path}: {arm} has a non-object `env`")
        nodes = int(tp) * pp
        risky = memory_risky({**entry, "nodes": nodes})
        allow, window = waiver(f"{path}: {arm}", entry, risky)
        out.append({"arm": arm, "path": recipe, "tp": int(tp), "pp": pp,
                    "nodes": nodes, "env": dict(env), "memory_risky": risky,
                    "exclude_hosts": [], "allow_hosts": allow, "window": window})
    return out


def build(
    entries: list[dict[str, Any]],
    verdicts: dict[str, Verdict],
    measured: dict[str, str],
    root: str | Path = ".",
) -> tuple[list[str], list[str]]:
    """(arm order, explanation lines). Every exclusion is named, so "not planned" is checkable.

    A recipe the tree records as a measured negative is excluded by the skip source, never by a
    remembered list -- that is what printed `skip:` lines are for. An arm with a measurement
    already on disk is excluded too, and says where its numbers are.
    """
    order: list[str] = []
    lines: list[str] = []
    for entry in entries:
        arm = entry["arm"]
        missing = Path(root) / entry["path"]
        if not missing.is_file():
            raise PlanError(f"{arm}: {entry['path']} does not exist under {root}")
        order.append(arm)
        if arm in verdicts:
            lines.append(skip_line(verdicts[arm]))
        elif arm in measured:
            lines.append(f"measured: {arm} ({measured[arm]})")
    return order, lines


def unplaceable_reason(record: dict[str, Any], hosts: list[str] | tuple[str, ...],
                       max_nodes: int | None = None) -> str:
    """Why this campaign can never hold the shape, or "" when it can.

    Checked when the plan is built, never at assignment: a shape the declared hosts (or the
    operator's `--max-nodes`) cannot hold must be recorded `unplaceable`, not left pending. A
    pending arm holds `drained()` false, and until 2026-11-21 that gate also stopped the register
    poll, so one impossible quartet hid every row queued behind it for seventeen hours.
    """
    nodes = int(record.get("nodes") or record.get("tp") or 1)
    if nodes > len(hosts):
        return f"needs {nodes} ranks; campaign declares {len(hosts)} hosts"
    if max_nodes is not None and nodes > int(max_nodes):
        return f"needs {nodes} ranks; --max-nodes {int(max_nodes)}"
    return ""


def next_assignment(
    order: list[str],
    arms: dict[str, dict[str, Any]],
    free_hosts: list[str],
    retries: int = 0,
    excluded_hosts: tuple[str, ...] = MEMORY_RISKY_EXCLUDED_HOSTS,
    now: float = 0.0,
) -> tuple[str, tuple[str, ...]] | None:
    """The next arm and the hosts it takes, or None when no pending arm fits.

    An arm is eligible while it is pending, or failed with retries left. It must have no reap
    outstanding: a host may still be running the arm's own container, and handing the arm out
    again while that is unverified is how a second boot lands on a held port. A TP=2 arm takes two
    hosts in one lease -- `tools/run-arm.sh` is launched once with both, so one worker owns the pair.

    Hosts keep the declared order except that excluded ones come last, so a shape with room on
    the safe hosts never takes the head whatever its `nodes`. A record that does not carry
    `memory_risky` is classified by its rank count, the same rule `load_manifest` applies. A
    memory-risky shape that is short on free safe hosts waits instead of spilling onto one; the
    plan has already refused it by name when the declared set could never cover it, and truncating
    onto the excluded host is the 2026-11-10 defect. The one way a risky shape takes an excluded
    host is that boot's own declaration (`allow_hosts` + `window`), and even then it is tried only
    after every safe host -- the director proves the host's guardrails before the lease. A risky
    shape still runs when the safe hosts cover it: a ~20 GiB/rank quartet on five safe hosts is
    placed, never refused.
    """
    free = list(free_hosts)
    for arm in order:
        record = arms.get(arm)
        if record is None:
            raise PlanError(f"{arm} is in the plan order but has no arm record")
        status = record["status"]
        eligible = status == PENDING or (
            status == FAILED
            and record["failures"] <= retries
            and float(record.get("backoff_until") or 0.0) <= now
        )
        if not eligible or status == SKIPPED or status == LEASED:
            continue
        if record["needs_reap"]:
            continue
        need = int(record.get("nodes") or record["tp"])
        barred_for_arm = tuple(excluded_hosts) + tuple(record.get("exclude_hosts") or ())
        allow = tuple(record.get("allow_hosts") or ())
        safe = [host for host in free if not barred(host, barred_for_arm)]
        if memory_risky(record):
            waived = [host for host in free
                      if barred(host, barred_for_arm) and barred(host, allow)]
            if len(safe) + len(waived) < need:
                continue
            return arm, tuple((safe + waived)[:need])
        if len(free) < need:
            continue
        tail = [host for host in free if barred(host, barred_for_arm)]
        return arm, tuple((safe + tail)[:need])
    return None