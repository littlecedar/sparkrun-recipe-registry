"""Is a run dead, quiet, stalled, or unresolvable?

A stage run launched through ``sparkrun`` detaches, so log silence alone is not a
liveness signal.  Evidence is read strongest first: the launcher process group,
the run's own container on its rank node (never guessed from a pattern), the
engine/serve probe, forward progress that is not log bytes, the boot watchdog's
own verdict where one was written, and the node's own earlyoom syslog.

Four answers are first-class, not failures: ``quiet`` means the evidence says the
run is alive while its log is silent, ``stalled`` means a live child moved
neither log nor io past the recorded 150 s boot-silence band, and
``unresolvable`` means no rung could be read (a coverage gap the operator must
know about).  Only ``dead``/``stalled`` are conclusions; ``quiet`` and
``unresolvable`` never are.

A keep-alive container stays ``Up (healthy)`` around a child that earlyoom
SIGTERM'd, so the node's own earlyoom line for the boot window is what turns
that shape into ``dead`` with ``oom_verdict=earlyoom`` instead of an endless
``quiet``.  An unreadable syslog is ``earlyoom=unreadable``: it fails closed and
never invents a kill.

A vanished container outranks the heartbeat only once the run's container has
actually been seen: two consecutive scans that find it on none of its reserved
nodes are ``dead`` whatever the heartbeat says and whichever way the scheduler
is paused, but a run that was never seen with a container is ``unknown``, not
``dead``.  Each scan is ``found``/``absent``/``unknown``; ``unknown`` (an ssh or
exec failure) is not a scan and neither counts nor resets the run of absences,
and only ``found`` resets it.  A sighting is a ``found`` scan or a heartbeat
frame that had the container up; ``seen_at`` survives across passes in the
recorded scan event.  A run still unseen after ``absence_grace_s`` of running
(``[watch] absence_grace_s``, default 900) becomes ``never_appeared``: a warning
finding an operator reads, never a kill.

The live tailer writes ``run.heartbeat.jsonl`` beside ``run.log`` (one frame a
minute with node, container, serve, io, tail and exit facts).  When a heartbeat
exists its frames are *the* evidence; when one does not, the ladder falls back
to the container and launcher probes.  A stage row names its receipt's
``run.log`` even when the live artifacts sit one level deeper (``legs/<leg>/``
for a perf boot, beside a ``receipt.json`` for a verification boot), so the run
directory is resolved from the disk before any rung reads it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
import subprocess

import logging
LOGGER = logging.getLogger(__name__)
from typing import Any

from autofactory import health
from autofactory.models import StageRun
from autofactory.watchdog import RankTarget, probe_earlyoom_syslog, probe_rank_serve

# One frame a minute; a tailer silent for ten minutes is itself the evidence.
HEARTBEAT_STALL_S = 600.0
# A frame older than this may not supply current container/serve state.
# Configurable: ``watch.heartbeat_fresh_s``.
HEARTBEAT_FRESH_S = 180.0
# Deliberate teardown (finalizing marker or own receipt) is expected for this
# long before a stuck finalizer is called dead. Configurable:
# ``watch.finalize_grace_s``.
FINALIZE_GRACE_S = 600.0
# A log this quiet is "silent"; it never means dead, only quiet.
LOG_QUIET_S = 900.0
# Forward progress this recent keeps a run alive even with a stale heartbeat.
PROGRESS_ALIVE_S = 1200.0
# The silence a healthy boot never crossed: 150 s was the longest silent stretch
# across 46 boots that reached healthy (2026-11-03, every watchdog receipt on the
# head — recorded in ``tools/boot-watchdog.py``'s ``group_stalled`` docstring and
# AGENTS.md's watchdog paragraph). Configurable: ``watch.boot_silence_s``.
BOOT_SILENCE_S = 150.0
# Two consecutive scans that find the run's container on none of its reserved
# nodes are death, whatever the heartbeat says and whatever the scheduler is
# doing.  A scan that could not run (``unknown``) never counts and never resets
# the run of absences; only a ``found`` scan resets it.
CONTAINER_ABSENT_SCANS = 2
# A run whose container was never seen is not dead on absent scans; past this
# much running time the absence becomes a ``never_appeared`` warning instead.
# Configurable: ``watch.absence_grace_s``.
ABSENCE_GRACE_S = 900.0
CONTAINER_SCAN_EVENT = "watch.container_scan"
SCAN_FOUND = "found"
SCAN_ABSENT = "absent"
SCAN_UNKNOWN = "unknown"
_HEARTBEAT_TAIL_BYTES = 64 * 1024


def epoch(value: Any) -> float:
    """Parse a UTC ISO stamp; ``0.0`` when it is absent or unreadable."""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class RunEvidence:
    """The ladder's conclusion for one open run, with every rung it read."""

    run_id: str
    item_id: str
    verdict: str  # "alive" | "quiet" | "dead" | "stalled" | "unresolvable" | "unknown" | "never_appeared"
    reason: str
    ladder: tuple[dict[str, Any], ...] = ()
    heartbeat_age_s: float | None = None
    log_age_s: float | None = None
    progress_age_s: float | None = None
    task_id: str = ""
    container: str = ""
    node_ids: tuple[str, ...] = ()
    scan_state: str = ""  # "found" | "absent" | "unknown"
    absent_scans: int = 0  # the run of consecutive absent scans, this one included
    prior_scan_state: str = ""
    prior_absent_scans: int = 0
    seen: bool = False  # the container was observed present at least once
    seen_at: str = ""
    prior_seen_at: str = ""
    run_age_s: float | None = None
    absence_grace_s: float | None = None
    receipt_id: str = ""
    engine: str = ""
    silence_band_s: float | None = None
    finalize_grace_s: float | None = None
    finalizing_age_s: float | None = None
    receipt_age_s: float | None = None
    oom_verdict: str = "unknown"  # "earlyoom" | "unknown"
    earlyoom_line: str = ""

    @property
    def dead(self) -> bool:
        return self.verdict == "dead"

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "item_id": self.item_id,
            "verdict": self.verdict,
            "reason": self.reason,
            "ladder": list(self.ladder),
            "heartbeat_age_s": None
            if self.heartbeat_age_s is None
            else int(self.heartbeat_age_s),
            "log_age_s": None if self.log_age_s is None else int(self.log_age_s),
            "progress_age_s": None
            if self.progress_age_s is None
            else int(self.progress_age_s),
            "task_id": self.task_id,
            "container": self.container,
            "node_ids": list(self.node_ids),
            "scan_state": self.scan_state,
            "absent_scans": self.absent_scans,
            "prior_scan_state": self.prior_scan_state,
            "prior_absent_scans": self.prior_absent_scans,
            "seen": self.seen,
            "seen_at": self.seen_at,
            "prior_seen_at": self.prior_seen_at,
            "run_age_s": None if self.run_age_s is None else int(self.run_age_s),
            "absence_grace_s": None
            if self.absence_grace_s is None
            else int(self.absence_grace_s),
            "receipt_id": self.receipt_id,
            "engine": self.engine,
            "silence_band_s": None
            if self.silence_band_s is None
            else int(self.silence_band_s),
            "finalize_grace_s": None
            if self.finalize_grace_s is None
            else int(self.finalize_grace_s),
            "finalizing_age_s": None
            if self.finalizing_age_s is None
            else int(self.finalizing_age_s),
            "receipt_age_s": None
            if self.receipt_age_s is None
            else int(self.receipt_age_s),
            "oom_verdict": self.oom_verdict,
            "earlyoom_line": self.earlyoom_line,
        }


def heartbeat_path(log_path: str) -> Path | None:
    """``<run>.heartbeat.jsonl`` beside a persisted ``run.log``, or None."""
    if not str(log_path or "").strip():
        return None
    path = Path(log_path)
    if path.name != "run.log":
        return None
    return path.with_name("run.heartbeat.jsonl")


def read_heartbeat(log_path: str) -> list[dict[str, Any]]:
    """The tail of a run's heartbeat frames, oldest first; malformed lines skipped."""
    path = heartbeat_path(log_path)
    if path is None:
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > _HEARTBEAT_TAIL_BYTES:
                handle.seek(size - _HEARTBEAT_TAIL_BYTES)
            data = handle.read()
    except OSError:
        return []
    frames: list[dict[str, Any]] = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        stripped = raw.strip()
        if not stripped.startswith("{"):
            continue
        try:
            frame = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(frame, dict):
            frames.append(frame)
    return frames


def _mtime_age(path: Path | None, now: float) -> float | None:
    if path is None:
        return None
    try:
        return max(0.0, now - path.stat().st_mtime)
    except OSError:
        return None


def _rung(name: str, verdict: str, detail: str) -> dict[str, Any]:
    return {"rung": name, "verdict": verdict, "detail": detail[:300]}


def run_log_path(log_path: str) -> str:
    """The log whose heartbeat and mtime are this run's live evidence.

    A runner that writes beside its own ``log_path`` (an omp transcript, a
    ``run.log``) keeps it unchanged.  Two ``ssh_exec`` shapes move the evidence:
    a verification stage records ``<receipt>/receipt.json`` while the live
    tailer writes ``<receipt>/run.log`` and its heartbeat beside it, and a perf
    stage records ``<receipt>/run.log`` on its row while every boot's artifacts
    land under ``<receipt>/legs/<leg>/``.  The legs run in plan order
    (a1, b1, b2, a2), so the newest artifact stamp is the live one.
    """
    raw = str(log_path or "")
    if not raw.strip():
        return ""
    path = Path(raw)
    if path.name == "receipt.json":
        if (path.parent / "run.log").exists() or (path.parent / "run.heartbeat.jsonl").exists():
            return str(path.parent / "run.log")
        return raw
    if path.name != "run.log" or path.exists():
        return raw
    leg = newest_leg(path.parent)
    return str(leg / "run.log") if leg is not None else raw


def newest_leg(root: Path) -> Path | None:
    """The newest ``legs/<leg>/`` under a receipt root, or None when there is none."""
    legs = root / "legs"
    try:
        candidates = [entry for entry in legs.iterdir() if entry.is_dir()]
    except OSError:
        return None
    return max(candidates, key=_leg_stamp, default=None)


def _leg_stamp(leg: Path) -> float:
    """A leg's newest artifact stamp; the directory mtime lags file writes."""
    stamps: list[float] = []
    for path in (leg, leg / "run.log", leg / "run.heartbeat.jsonl", leg / "receipt.json"):
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(stamps, default=0.0)


def _leg_rung(leg: Path) -> dict[str, Any]:
    """Which leg is live and what its launch receipt recorded."""
    try:
        receipt = json.loads((leg / "receipt.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        receipt = {}
    written = str(receipt.get("written_at") or "") if isinstance(receipt, dict) else ""
    failure = str(receipt.get("failure_class") or "") if isinstance(receipt, dict) else ""
    detail = f"newest leg {leg.name}"
    if written:
        detail += f", launch receipt written {written}"
    if failure:
        detail += f", failure class {failure}"
    return _rung("leg", "resolved", detail)


def _local_pid_rung(log_path: str) -> tuple[dict[str, Any], bool | None]:
    """The local process that owns an omp-style run transcript."""
    if not str(log_path or "").strip():
        return _rung("launcher", "unknown", "no run log to resolve a pid"), None
    try:
        pid = int(Path(log_path).with_suffix(".pid").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return _rung("launcher", "unknown", "no .pid beside the run log"), None
    alive = health.pid_alive(pid)
    return (
        _rung(
            "launcher",
            "alive" if alive else "dead",
            f"local run pid {pid} is {'alive' if alive else 'gone'}",
        ),
        alive,
    )


def _container_name(task_id: str, rank: int) -> str:
    return f"sparkrun_{task_id}_node_{rank}"


def _container_names(task_id: str, rank: int, node_count: int) -> tuple[str, ...]:
    """Exact container names this rank can carry: ``_solo`` or ``_node_<rank>``.

    sparkrun names a one-node launch ``sparkrun_<task>_solo`` and a multi-rank
    launch ``sparkrun_<task>_node_<rank>`` (see ``watchdog.pick_container`` and
    ``fleet.CONTAINER_NAME_RE``); a one-node run may still hold either shape, so
    both count as present.
    """
    name = _container_name(task_id, rank)
    if node_count == 1 and rank == 0:
        return (f"sparkrun_{task_id}_solo", name)
    return (name,)


def container_scan_state(verdict: str) -> str:
    """One scan outcome from ``probe_container_states``' verdict.

    ``found`` means the container exists on at least one reserved node (running,
    exited, or partial); only ``absent`` — the scan ran and found nothing on any
    node — may feed the absence rule. Everything else is ``unknown``.
    """
    if verdict == "absent":
        return SCAN_ABSENT
    if verdict in {"running", "partial", "exited"}:
        return SCAN_FOUND
    return SCAN_UNKNOWN


def next_absent_scans(prior: int, state: str) -> int:
    """The consecutive-absence run: ``absent`` increments, ``found`` resets, ``unknown`` holds."""
    prior = max(0, int(prior))
    if state == SCAN_ABSENT:
        return prior + 1
    if state == SCAN_FOUND:
        return 0
    return prior


def _stamp(now: float) -> str:
    """The UTC ISO stamp a first sighting is recorded with."""
    return datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds")


def frame_sees_container(frame: dict[str, Any]) -> bool:
    """True when a heartbeat frame had the run's container up on any rank."""
    if str(frame.get("ctr") or "") == "up":
        return True
    nodes = frame.get("nodes")
    if not isinstance(nodes, dict):
        return False
    return any(
        isinstance(rank, dict) and str(rank.get("ctr") or "") == "up"
        for rank in nodes.values()
    )


def never_seen(
    where: str, absent_scans: int, run_age_s: float | None, grace_s: float
) -> tuple[str, str]:
    """Absence without a sighting is ``unknown`` inside the grace, a warning after.

    The pre-container window is exactly this shape: the launcher is alive and
    the container has not appeared yet, so two absent scans must not kill it.
    ``never_appeared`` is a warn-severity ladder answer, never ``dead``.
    """
    if run_age_s is not None and run_age_s >= float(grace_s):
        return "never_appeared", (
            f"no container was ever seen on any reserved node ({where}) in "
            f"{int(run_age_s)}s of run time (grace {int(grace_s)}s); "
            "a warning, not a kill"
        )
    return "unknown", (
        f"no container seen yet on any reserved node ({where}) after "
        f"{absent_scans} absent scan(s); not death inside the {int(grace_s)}s "
        "boot grace"
    )


def container_scan_text(state: str, absent_scans: int, node_ids: tuple[str, ...] | list[str]) -> str:
    """The one human-readable line a scan event and the ladder rung both carry."""
    where = ", ".join(str(node) for node in node_ids) or "no recorded node"
    if state == SCAN_ABSENT:
        return (
            f"no container on any reserved node ({where}); "
            f"scan {absent_scans}/{CONTAINER_ABSENT_SCANS} absent"
        )
    if state == SCAN_FOUND:
        return f"container present on {where}; absence run reset"
    return (
        f"container scan unknown ({where}); "
        f"absence run {absent_scans}/{CONTAINER_ABSENT_SCANS} unchanged"
    )


def prior_container_scan(db: Any, run_id: str) -> tuple[str, int, str]:
    """The last recorded container scan for a run: ``(state, absent_scans, seen_at)``.

    ``seen_at`` is the run's first sighting of its container, empty when it was
    never seen.  History is best-effort: an unreadable event log returns
    ``("", 0, "")``, which starts a fresh absence run rather than inventing one.
    """
    try:
        rows = db.list_recent_events(
            entity_type="stage_run",
            entity_id=run_id,
            event_type=CONTAINER_SCAN_EVENT,
            limit=1,
        )
    except Exception:  # noqa: BLE001 - history is best-effort, never a crash
        return "", 0, ""
    if not rows:
        return "", 0, ""
    payload = rows[-1].payload if isinstance(rows[-1].payload, dict) else {}
    try:
        return (
            str(payload.get("state") or ""),
            max(0, int(payload.get("absent_scans") or 0)),
            str(payload.get("seen_at") or ""),
        )
    except (TypeError, ValueError):
        return str(payload.get("state") or ""), 0, str(payload.get("seen_at") or "")


def probe_container_states(
    transport: Any, node_ids: list[str], task_id: str
) -> dict[str, Any]:
    """Exact-name container state per rank; unknown on any transport failure."""
    if transport is None or not task_id or not node_ids:
        return {"verdict": "unknown", "detail": "no transport, task id or node", "ranks": {}}
    ranks: dict[str, Any] = {}
    unknown = 0
    running = 0
    absent = 0
    for rank, node_id in enumerate(node_ids):
        names = _container_names(task_id, rank, len(node_ids))
        pattern = "^(" + "|".join(re.escape(name) for name in names) + ")$"
        command = (
            f"docker ps -a --filter {shlex.quote('name=' + pattern)} "
            "--format '{{.Names}}|{{.State}}|{{.Status}}'"
        )
        try:
            res = transport.run(node_id, command, timeout=20.0)
        except Exception as exc:  # noqa: BLE001 - a probe failure is not a fact
            ranks[str(rank)] = {"node_id": node_id, "state": "unknown", "detail": str(exc)[:200]}
            unknown += 1
            continue
        if res.no_probe or res.returncode != 0:
            detail = (res.stderr or res.transport_error or "probe failed")[:200]
            ranks[str(rank)] = {"node_id": node_id, "state": "unknown", "detail": detail}
            unknown += 1
            continue
        match = ""
        state = ""
        status = ""
        for line in res.stdout.splitlines():
            parts = line.strip().split("|")
            if len(parts) >= 2 and parts[0] in names:
                match = parts[0]
                state = parts[1]
                status = parts[2] if len(parts) > 2 else ""
                break
        if not match:
            ranks[str(rank)] = {"node_id": node_id, "state": "absent", "detail": "no such container"}
            absent += 1
        else:
            ranks[str(rank)] = {
                "node_id": node_id,
                "name": match,
                "state": state or "unknown",
                "status": status[:120],
            }
            if state == "running":
                running += 1
    if unknown:
        verdict = "unknown"
    elif running == len(node_ids):
        verdict = "running"
    elif absent == len(node_ids):
        verdict = "absent"
    elif running:
        verdict = "partial"
    else:
        verdict = "exited"
    return {
        "verdict": verdict,
        "detail": f"{running} running, {absent} absent, {unknown} unprobeable of {len(node_ids)}",
        "ranks": ranks,
    }


def _launcher_rung(
    transport: Any, receipt_dir: Path, head_node_id: str
) -> tuple[dict[str, Any], bool | None]:
    """The detached head launcher's process group, only meaningful with no container."""
    stage = receipt_dir / "remote-stage"
    try:
        pid = (stage / "launch.pid").read_text(encoding="utf-8").strip()
        boot = (stage / "launch.boot").read_text(encoding="utf-8").strip()
        start = (stage / "launch.start").read_text(encoding="utf-8").strip()
    except OSError:
        return _rung("launcher", "unknown", "no recorded launcher pid"), None
    if not pid or not pid.isdigit() or transport is None or not head_node_id:
        return _rung("launcher", "unknown", "launcher record incomplete"), None
    command = (
        f"pid={shlex.quote(pid)}\n"
        f"saved_boot={shlex.quote(boot)}\n"
        f"saved_start={shlex.quote(start)}\n"
        'cur_boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
        'same=1\n'
        'if [ -n "$saved_boot" ] && [ -n "$cur_boot" ] && [ "$saved_boot" != "$cur_boot" ]; '
        "then same=0; fi\n"
        'if [ "$same" -eq 1 ]; then\n'
        '  cur_start=$(awk \'{print $22}\' "/proc/$pid/stat" 2>/dev/null || true)\n'
        '  if [ -n "$saved_start" ] && [ -n "$cur_start" ] && '
        '[ "$saved_start" != "$cur_start" ]; then same=0; fi\n'
        "fi\n"
        'alive=0\n'
        'if [ "$same" -eq 1 ] && kill -0 "$pid" 2>/dev/null; then alive=1; fi\n'
        'echo "ALIVE=$alive"\n'
    )
    try:
        res = transport.run(head_node_id, command, timeout=15.0)
    except Exception as exc:  # noqa: BLE001
        return _rung("launcher", "unknown", f"launcher probe failed: {exc}"), None
    if res.no_probe or res.returncode != 0:
        return _rung("launcher", "unknown", "launcher probe failed"), None
    answer = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
    if answer == "ALIVE=1":
        return _rung("launcher", "alive", f"launcher pid {pid} is alive"), True
    if answer == "ALIVE=0":
        return _rung("launcher", "dead", f"launcher pid {pid} is gone"), False
    return _rung("launcher", "unknown", "launcher probe unreadable"), None


def _serve_probe_rung(
    transport: Any, node_ids: list[str], task_id: str, container_summary: dict[str, Any]
) -> tuple[dict[str, Any], bool | None]:
    """The serve child inside rank 0's container (not the container's own uptime)."""
    if transport is None or not task_id or not node_ids:
        return _rung("serve_probe", "unknown", "no container to probe"), None
    if container_summary.get("verdict") not in {"running", "partial"}:
        return _rung("serve_probe", "unknown", "container is not running"), None
    try:
        node = transport.resolve_node(node_ids[0])
    except Exception:  # noqa: BLE001
        node = None
    if node is None:
        return _rung("serve_probe", "unknown", "rank node is unknown"), None
    try:
        sample = probe_rank_serve(RankTarget(node=node, container=_container_name(task_id, 0)), transport)
    except Exception as exc:  # noqa: BLE001
        return _rung("serve_probe", "unknown", f"probe failed: {exc}"), None
    if sample.pid_alive is None:
        return _rung("serve_probe", "unknown", "serve probe unprobeable"), None
    return (
        _rung(
            "serve_probe",
            "alive" if sample.pid_alive else "gone",
            "serve child is " + ("alive" if sample.pid_alive else "gone"),
        ),
        bool(sample.pid_alive),
    )


def _heartbeat_view(frames: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    if not frames:
        return None
    last = frames[-1]
    age = None
    stamp = epoch(last.get("t"))
    if stamp:
        age = max(0.0, now - stamp)
    sources = last.get("sources") if isinstance(last.get("sources"), list) else []
    ages: list[float] = []
    for src in sources:
        if not isinstance(src, dict):
            continue
        stamped = epoch(src.get("at_t"))
        if stamped:
            ages.append(max(0.0, now - stamped))
        elif src.get("age_s") is not None:
            # A frame's age_s is relative to the frame's own timestamp; age it
            # to now so a stale frame cannot report a fresh log.
            base = float(src["age_s"])
            ages.append(base + age if age is not None else base)
    log_age = min(ages) if ages else None
    probe_t = str(last.get("probe_t") or "")
    if not probe_t:
        node_ev = last.get("node_ev") if isinstance(last.get("node_ev"), dict) else {}
        probe_t = str(node_ev.get("ts") or "")
    probe_stamp = epoch(probe_t)
    probe_age = max(0.0, now - probe_stamp) if probe_stamp else None
    return {
        "frame": last,
        "age_s": age,
        "probe_t": probe_t,
        "probe_age_s": probe_age,
        "log_age_s": log_age,
        "task": str(last.get("task") or ""),
        # The frame's own order is the lease order (the tailer builds it from
        # ``node_ids``); sorting it would swap node↔rank and fake an absence.
        "node_ids": list(str(n) for n in (last.get("nodes") or {})),
        "ctr": str(last.get("ctr") or ""),
        "serve": str(last.get("serve") or ""),
        "node": str(last.get("node") or ""),
        "tail": str(last.get("tail") or ""),
        "state": str(last.get("state") or ""),
        "exit": last.get("exit"),
        "reason": str(last.get("reason") or ""),
    }


def _io_flat(frames: list[dict[str, Any]], silence_s: float) -> bool | None:
    """True only when every rank's io counters stood still across the window.

    Two heartbeat frames at least ``silence_s`` apart carry each rank's cumulative
    ``/proc/<pid>/io`` read+write totals.  ``None`` (unmeasured) when the window is
    too short, when any rank has no counter in either frame, or when a counter went
    backwards (a restart is not stillness): the stall rule fails closed on it.
    """
    if len(frames) < 2:
        return None
    last = frames[-1]
    last_t = epoch(last.get("t"))
    base = next(
        (f for f in frames if last_t - epoch(f.get("t")) >= silence_s), frames[0]
    )
    if last_t - epoch(base.get("t")) < silence_s:
        return None

    def totals(frame: dict[str, Any]) -> dict[str, int] | None:
        nodes = frame.get("nodes")
        if not isinstance(nodes, dict) or not nodes:
            return None
        out: dict[str, int] = {}
        for node_id, info in nodes.items():
            io = (info or {}).get("io") if isinstance(info, dict) else None
            if not isinstance(io, (list, tuple)) or len(io) != 2:
                return None
            out[str(node_id)] = int(io[0]) + int(io[1])
        return out

    before, after = totals(base), totals(last)
    if before is None or after is None or set(before) != set(after):
        return None
    return all(after[node_id] == before[node_id] for node_id in before)


def _earlyoom_rung(
    transport: Any, node_ids: list[str], since_epoch: float
) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """The node's own earlyoom SIGTERM of this boot's engine, read per rank.

    ``/var/log/syslog`` is where earlyoom writes on WOPR, so this reuses the boot
    watchdog's probe.  A hit wins over any later unreadable rank; every rank
    readable with no hit is ``none``; anything else is ``unreadable`` — never a
    pass.
    """
    if transport is None or not node_ids or not since_epoch:
        return _rung("earlyoom", "unknown", "no rank node or boot start to read"), None
    status = ""
    for node_id in node_ids:
        try:
            node = transport.resolve_node(node_id)
        except Exception:  # noqa: BLE001 - an unknown node is an unreadable log
            status = "unreadable"
            continue
        try:
            state, hit = probe_earlyoom_syslog(node, since_epoch, transport)
        except Exception:  # noqa: BLE001 - a probe failure is not a fact
            state, hit = "unreadable", None
        if hit is not None:
            return _rung("earlyoom", "found", f"{hit[0]}: {hit[1]}"), hit
        if state == "unreadable" or not status:
            status = state
    return _rung("earlyoom", status or "unreadable", "no earlyoom SIGTERM since the boot start"), None


def collect_run_evidence(
    db: Any,
    run: StageRun,
    item: Any,
    *,
    now: float,
    transport: Any = None,
    head_node_id: str = "",
    silence_s: float = BOOT_SILENCE_S,
    prior_absent: int = 0,
    prior_scan_state: str = "",
    prior_seen_at: str = "",
    absence_grace_s: float = ABSENCE_GRACE_S,
    finalize_grace_s: float = FINALIZE_GRACE_S,
    heartbeat_fresh_s: float = HEARTBEAT_FRESH_S,
) -> RunEvidence:
    """Run the ladder for one open stage run and classify it.

    ``prior_absent`` is the run of consecutive absent scans the last recorded
    ``watch.container_scan`` event carries for this run, and ``prior_seen_at``
    is that event's first sighting; the caller reads both so the rule survives
    across passes.  ``absence_grace_s`` bounds how long a never-seen run may run
    before the absence becomes a ``never_appeared`` warning.
    """
    ladder: list[dict[str, Any]] = []
    receipt = _receipt_for_run(db, run)
    log_path = run_log_path(run.log_path)
    receipt_dir = Path(log_path).parent if log_path else None
    if receipt is not None and getattr(receipt, "receipt_dir", ""):
        receipt_dir = Path(receipt.receipt_dir)
    finalizing_at = str(getattr(run, "finalizing_at", "") or "")
    finalizing_age_s = (
        max(0.0, now - epoch(finalizing_at)) if finalizing_at else None
    )
    receipt_age_s: float | None = None
    if receipt is not None and str(
        getattr(receipt, "stage_run_id", "") or ""
    ) == str(getattr(run, "id", "")):
        created = epoch(getattr(receipt, "created_at", ""))
        if created > 0:
            receipt_age_s = max(0.0, now - created)
    if finalizing_age_s is not None:
        ladder.append(
            _rung(
                "finalizing",
                "active",
                f"deliberate teardown since {finalizing_at} "
                f"({int(finalizing_age_s)}s ago)",
            )
        )
    elif receipt_age_s is not None:
        ladder.append(
            _rung(
                "finalizing",
                "receipt",
                f"own receipt recorded {int(receipt_age_s)}s ago",
            )
        )
    if log_path and Path(log_path).parent.parent.name == "legs":
        ladder.append(_leg_rung(Path(log_path).parent))

    frames = read_heartbeat(log_path)
    heart = _heartbeat_view(frames, now)
    log_age = _mtime_age(Path(log_path) if log_path else None, now)
    if heart is not None and heart.get("log_age_s") is not None:
        log_age = heart["log_age_s"]
    io_flat = _io_flat(frames, float(silence_s))

    task_id = (heart or {}).get("task") or str(getattr(receipt, "sparkrun_task_id", "") or "")
    node_ids = list((heart or {}).get("node_ids") or [])
    if not node_ids and receipt is not None:
        node_ids = [str(h) for h in getattr(receipt, "hosts", ()) or ()]

    progress_at = max(
        epoch(run.started_at),
        epoch(getattr(item, "updated_at", "")),
        epoch(getattr(receipt, "created_at", "")) if receipt is not None else 0.0,
    )
    progress_age = max(0.0, now - progress_at) if progress_at else None
    started_at = epoch(run.started_at)
    run_age_s = max(0.0, now - started_at) if started_at else None

    if heart is not None:
        ladder.append(
            _rung(
                "heartbeat",
                "present",
                f"frame {int(heart['age_s'] or 0)}s old: ctr={heart['ctr']} "
                f"serve={heart['serve']} tail={heart['tail']} state={heart['state']}",
            )
        )
    else:
        ladder.append(_rung("heartbeat", "absent", "no run.heartbeat.jsonl for this run"))

    container = probe_container_states(transport, node_ids, task_id)
    ladder.append(
        _rung("container", str(container["verdict"]), str(container["detail"]))
    )
    scan_state = container_scan_state(str(container.get("verdict") or ""))
    absent_scans = next_absent_scans(prior_absent, scan_state)
    seen_now = scan_state == SCAN_FOUND or any(
        frame_sees_container(frame) for frame in frames
    )
    seen_at = prior_seen_at or (_stamp(now) if seen_now else "")
    ladder.append(
        _rung(
            "container_scan",
            scan_state,
            container_scan_text(scan_state, absent_scans, node_ids),
        )
    )
    ladder.append(
        _rung(
            "sighting",
            "seen" if seen_at else "never",
            f"container first seen {seen_at}" if seen_at else "container never seen on any rank",
        )
    )
    serve = _serve_probe_rung(transport, node_ids, task_id, container)
    ladder.append(serve[0])
    launcher_candidates = _launcher_rung(
        transport, receipt_dir, head_node_id
    ) if receipt_dir is not None else (_rung("launcher", "unknown", "no receipt dir"), None)
    # Only meaningful with no container and no serve process: otherwise the
    # launcher legitimately exited after handing the run to sparkrun. A local
    # .pid (an omp-style transcript) is the same rung for agent runs.
    if container.get("verdict") == "running" or serve[1] is True:
        launcher = (
            _rung("launcher", "not-applicable", "container or serve child is the live owner"),
            None,
        )
    else:
        local_rung, local_alive = _local_pid_rung(log_path)
        launcher = (local_rung, local_alive) if local_alive is not None else launcher_candidates
    ladder.append(launcher[0])
    if progress_age is not None:
        ladder.append(
            _rung(
                "progress",
                "recent" if progress_age <= PROGRESS_ALIVE_S else "stale",
                f"last non-log progress {int(progress_age)}s ago",
            )
        )

    verdict, reason = _classify(
        heart=heart,
        container=container,
        serve_alive=serve[1],
        launcher_alive=launcher[1],
        progress_age=progress_age,
        log_age=log_age,
        task_id=task_id,
        node_ids=node_ids,
        io_flat=io_flat,
        silence_s=float(silence_s),
        scan_state=scan_state,
        absent_scans=absent_scans,
        seen=bool(seen_at),
        run_age_s=run_age_s,
        absence_grace_s=float(absence_grace_s),
        finalizing_age_s=finalizing_age_s,
        receipt_age_s=receipt_age_s,
        finalize_grace_s=float(finalize_grace_s),
        heartbeat_fresh_s=float(heartbeat_fresh_s),
    )
    # earlyoom is the one rung that outranks a keep-alive's "health": read it only
    # when the run is not already clearly alive, so a healthy boot costs no probe.
    earlyoom: tuple[str, str] | None = None
    if verdict in {"quiet", "unresolvable"} and (
        serve[1] is not True
        or container.get("verdict") != "running"
        or log_age is None
        or log_age >= float(silence_s)
    ):
        rung, earlyoom = _earlyoom_rung(transport, node_ids, epoch(run.started_at))
        ladder.append(rung)
        if earlyoom is not None:
            verdict = "dead"
            reason = (
                f"earlyoom SIGTERM'd {earlyoom[0]} during the boot: {earlyoom[1][:200]}"
            )
    if receipt is not None:
        ladder.append(
            _rung("receipt", str(getattr(receipt, "boot_verdict", "") or "recorded"),
                  f"receipt {getattr(receipt, 'id', '')}")
        )
    return RunEvidence(
        run_id=run.id,
        item_id=run.item_id,
        verdict=verdict,
        reason=reason,
        ladder=tuple(ladder),
        heartbeat_age_s=None if heart is None else heart.get("age_s"),
        log_age_s=log_age,
        progress_age_s=progress_age,
        task_id=task_id,
        container=_container_name(task_id, 0) if task_id else "",
        node_ids=tuple(str(node) for node in node_ids),
        scan_state=scan_state,
        absent_scans=absent_scans,
        prior_scan_state=prior_scan_state,
        prior_absent_scans=max(0, int(prior_absent)),
        seen=bool(seen_at),
        seen_at=seen_at,
        prior_seen_at=str(prior_seen_at or ""),
        run_age_s=run_age_s,
        absence_grace_s=float(absence_grace_s),
        finalize_grace_s=float(finalize_grace_s),
        finalizing_age_s=finalizing_age_s,
        receipt_age_s=receipt_age_s,
        receipt_id=str(getattr(receipt, "id", "") or "") if receipt is not None else "",
        engine=str(getattr(item, "runtime_name", "") or ""),
        silence_band_s=float(silence_s),
        oom_verdict="earlyoom" if earlyoom is not None else "unknown",
        earlyoom_line=earlyoom[1] if earlyoom is not None else "",
    )


def _receipt_for_run(db: Any, run: StageRun) -> Any:
    try:
        receipts = db.list_receipts(item_id=run.item_id)
    except Exception:  # noqa: BLE001 - evidence is best-effort, never fatal
        return None
    for receipt in receipts:
        if str(getattr(receipt, "stage_run_id", "") or "") == run.id:
            return receipt
    return None


def _classify(
    *,
    heart: dict[str, Any] | None,
    container: dict[str, Any],
    serve_alive: bool | None,
    launcher_alive: bool | None,
    progress_age: float | None,
    log_age: float | None,
    task_id: str,
    node_ids: list[str],
    io_flat: bool | None = None,
    silence_s: float = BOOT_SILENCE_S,
    scan_state: str = "",
    absent_scans: int = 0,
    seen: bool = False,
    run_age_s: float | None = None,
    absence_grace_s: float = ABSENCE_GRACE_S,
    finalizing_age_s: float | None = None,
    receipt_age_s: float | None = None,
    finalize_grace_s: float = FINALIZE_GRACE_S,
    heartbeat_fresh_s: float = HEARTBEAT_FRESH_S,
) -> tuple[str, str]:
    """The verdict rules, in order: silence is never death on its own.

    Absence is death only for a run whose container was seen at least once; a
    run never seen is ``unknown`` (nothing) inside ``absence_grace_s`` and a
    ``never_appeared`` warning after it, so the pre-container window is safe.
    """
    silence = "log silent"
    if log_age is not None:
        silence = f"log silent {int(log_age)}s"

    # 0. Deliberate teardown or its own receipt: the runner is finishing.  Keep
    # it quiet for the grace band, then catch a stuck finalizer as dead.
    settle_age = finalizing_age_s if finalizing_age_s is not None else receipt_age_s
    if settle_age is not None:
        if settle_age <= float(finalize_grace_s):
            return "quiet", (
                f"run is finalizing ({int(settle_age)}s since teardown/receipt; "
                f"grace {int(finalize_grace_s)}s): deliberate teardown, "
                "containers may be gone"
            )
        return "dead", (
            f"run finalizing {int(settle_age)}s past grace {int(finalize_grace_s)}s; "
            "finalizer never finished"
        )

    # Two successful scans with no container on any reserved node are death on
    # their own, but only once the container has actually been seen: the exact
    # pre-container window that must not kill a healthy boot.
    if absent_scans >= CONTAINER_ABSENT_SCANS:
        where = ", ".join(str(node) for node in node_ids) or "no recorded node"
        if not seen:
            return never_seen(where, absent_scans, run_age_s, absence_grace_s)
        return "dead", (
            f"no container on any reserved node ({where}) for {absent_scans} "
            f"consecutive scans"
        )

    # The live container probe is the current container truth when it ran.
    container_verdict = str(container.get("verdict") or "")
    if container_verdict == "exited":
        return "dead", "container exited on every rank"
    if container_verdict == "partial":
        return "unresolvable", "the run's container is running on only some ranks"
    if container_verdict == "absent":
        where = ", ".join(str(node) for node in node_ids) or "no recorded node"
        if not seen:
            return never_seen(where, absent_scans, run_age_s, absence_grace_s)
        if launcher_alive is False:
            return "dead", "container gone on every rank and the launcher is dead"
        if launcher_alive is True:
            return "quiet", f"launcher alive; {silence}"
        return "quiet", (
            f"container absent on {absent_scans} scan(s); awaiting a second "
            f"consecutive scan; {silence}"
        )

    age_val: float | None = None
    if heart is not None and heart.get("age_s") is not None:
        try:
            age_val = float(heart.get("age_s"))
        except (TypeError, ValueError):
            age_val = None
    heart_fresh = age_val is not None and age_val <= float(heartbeat_fresh_s)

    if container_verdict == "running":
        # A live container cannot be dead from absence or a stale frame. Only
        # fresh heartbeat facts may qualify the verdict (serve gone / stalled).
        if heart is not None and heart_fresh:
            ctr = str(heart.get("ctr") or "")
            serve = str(heart.get("serve") or "")
            active = (
                progress_age is not None and progress_age <= PROGRESS_ALIVE_S
            ) or (log_age is not None and log_age < float(silence_s))
            if (
                ctr == "up"
                and serve in {"gone", "absent"}
                and serve_alive is not True
            ):
                if active:
                    return "quiet", (
                        f"container running on every rank; serve child is {serve} "
                        f"but the run is active ({silence})"
                    )
                if heart.get("exit") is None:
                    return "quiet", (
                        f"container running on every rank; serve child is {serve} "
                        f"but no launch exit agrees; {silence}"
                    )
                return "dead", (
                    f"keep-alive container up but the serve child is {serve}; "
                    f"no forward progress ({silence})"
                )
            if (
                ctr == "up"
                and serve == "alive"
                and io_flat is True
                and log_age is not None
                and log_age >= float(silence_s)
                and progress_age is not None
                and progress_age >= float(silence_s)
            ):
                return "stalled", (
                    f"serve child alive but no log or io movement for {int(log_age)}s "
                    f"(boot silence band {int(silence_s)}s)"
                )
        return "quiet", (
            "container running on every rank; "
            f"{'heartbeat fresh' if heart_fresh else 'heartbeat stale or absent'}; "
            f"{silence}"
        )

    if heart is not None:
        if age_val is None:
            return "quiet", f"heartbeat frame has no timestamp; {silence}"
        if age_val > HEARTBEAT_STALL_S:
            live_owner = (
                launcher_alive is True
                or (log_age is not None and log_age < float(silence_s))
                or (progress_age is not None and progress_age <= PROGRESS_ALIVE_S)
            )
            if live_owner:
                return "quiet", (
                    f"heartbeat stopped {int(age_val)}s ago but the run has live "
                    f"evidence ({silence})"
                )
            return "dead", (
                f"heartbeat stopped {int(age_val)}s ago and no forward progress for "
                f"{'unknown' if progress_age is None else int(progress_age)}s"
            )
        if not heart_fresh:
            return "quiet", (
                f"heartbeat {int(age_val)}s old (stale past {int(heartbeat_fresh_s)}s); "
                f"no live-state conclusion; {silence}"
            )
        ctr = str(heart.get("ctr") or "")
        serve = str(heart.get("serve") or "")
        reason = str(heart.get("reason") or "")
        if ctr in {"absent", "exited", "dead"}:
            if not seen:
                where = ", ".join(str(node) for node in node_ids) or "no recorded node"
                return never_seen(where, absent_scans, run_age_s, absence_grace_s)
            return "dead", f"container {ctr} on every rank ({reason or 'heartbeat'})"
        if ctr == "up" and serve in {"gone", "absent"}:
            active = (
                progress_age is not None and progress_age <= PROGRESS_ALIVE_S
            ) or (log_age is not None and log_age < float(silence_s))
            if active:
                return "quiet", f"serve child is {serve} but the run is active ({silence})"
            if heart.get("exit") is None:
                return "quiet", (
                    f"serve child is {serve} but no launch exit agrees; {silence}"
                )
            return "dead", (
                f"keep-alive container up but the serve child is {serve}; "
                f"no forward progress ({silence})"
            )
        # A live child that moved neither log nor io past the recorded boot-silence
        # band is frozen, not loading: no healthy boot was silent this long. The
        # io half fails closed — an unmeasured counter never stalls a run.
        if (
            ctr == "up"
            and serve == "alive"
            and io_flat is True
            and log_age is not None
            and log_age >= float(silence_s)
            and progress_age is not None
            and progress_age >= float(silence_s)
        ):
            return "stalled", (
                f"serve child alive but no log or io movement for {int(log_age)}s "
                f"(boot silence band {int(silence_s)}s)"
            )
        if ctr == "up" and serve in {"alive", ""}:
            return "quiet", f"container up, serve {serve or 'unprobed'}; {silence}"
        if str(heart.get("node") or "") == "down":
            return "unresolvable", "the run's node is down; the heartbeat cannot probe it"
        return "quiet", f"heartbeat alive ({serve or 'serve unprobed'}); {silence}"

    # No heartbeat: evidence-only mode. Only observed absence may be dead.
    if container.get("verdict") == "running":
        return "quiet", f"container running on every rank; {silence}"
    if container.get("verdict") == "partial":
        return "unresolvable", "the run's container is running on only some ranks"
    if container.get("verdict") == "absent" and launcher_alive is False:
        return "dead", "container gone on every rank and the launcher is dead"
    if launcher_alive is True:
        return "quiet", f"launcher alive; {silence}"
    if launcher_alive is False and not task_id:
        return "dead", "the local run process is gone"
    if not task_id and not node_ids and launcher_alive is None:
        return "unresolvable", (
            "no task id, rank nodes, launcher pid or heartbeat to resolve; "
            "this is a coverage gap, not death"
        )
    return "unresolvable", "no rung could be read conclusively (coverage gap, not death)"

def shared_checkout_state(path: Path | str) -> dict[str, Any] | None:
    """Read the operator clone's branch and dirty count; never writes, never guesses.

    Two bounded ``git -C`` calls.  A missing directory, a non-repository and a
    timeout all return ``None`` (an unreadable checkout is not a finding).
    """
    target = str(path)
    try:
        branch = subprocess.run(
            ["git", "-C", target, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if branch.returncode != 0 or not branch.stdout.strip():
            return None
        # Dirt is tracked changes only: untracked scratch does not stop a
        # branch switch, which is the harm this detector exists for.
        status = subprocess.run(
            ["git", "-C", target, "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if status.returncode != 0:
            return None
        untracked_probe = subprocess.run(
            ["git", "-C", target, "ls-files", "--others", "--exclude-standard"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line for line in status.stdout.splitlines() if line.strip()]
    untracked = (
        len([line for line in untracked_probe.stdout.splitlines() if line.strip()])
        if untracked_probe.returncode == 0
        else None
    )
    behind: int | None = None
    try:
        upstream = subprocess.run(
            ["git", "-C", target, "rev-parse", "--abbrev-ref", "--symbolic-full-name",
             "@{upstream}"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if upstream.returncode == 0 and upstream.stdout.strip():
            count = subprocess.run(
                ["git", "-C", target, "rev-list", "--count",
                 f"HEAD..{upstream.stdout.strip()}"],
                capture_output=True, text=True, timeout=20, check=False,
            )
            if count.returncode == 0 and count.stdout.strip().isdigit():
                behind = int(count.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        behind = None
    return {
        "path": target,
        "branch": branch.stdout.strip(),
        "dirty": len(lines),
        "untracked": untracked,
        "first": lines[0][:200] if lines else "",
        # The first three path names, for the dirt-age finding's message.
        "paths": [line[3:] for line in lines[:3]],
        # Informational only: a checkout sitting on main while origin advances is
        # the normal state between pulls and never changes a finding's severity.
        "behind_by": behind,
    }


def registry_clone_state(path: str | Path) -> dict[str, Any]:
    """One registry clone's branch, HEAD and tracked dirt; never writes, never guesses.

    Three bounded ``git -C`` calls.  A missing ``.git`` is ``absent``; a clone
    git cannot read is ``unreadable`` — both are evidence the detector reports.
    """
    target = Path(path)
    out: dict[str, Any] = {
        "path": str(target),
        "state": "absent",
        "branch": "",
        "detached": False,
        "head": "",
        "dirty": 0,
        "first": "",
    }
    if not (target / ".git").exists():
        return out
    out["state"] = "unreadable"
    try:
        head = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if head.returncode != 0 or not head.stdout.strip():
            return out
        branch = subprocess.run(
            ["git", "-C", str(target), "symbolic-ref", "--short", "-q", "HEAD"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        status = subprocess.run(
            ["git", "-C", str(target), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if status.returncode != 0:
            return out
    except (OSError, subprocess.SubprocessError):
        return out
    lines = [line for line in status.stdout.splitlines() if line.strip()]
    named = branch.stdout.strip() if branch.returncode == 0 else ""
    out.update(
        state="present",
        head=head.stdout.strip(),
        branch=named,
        detached=not named,
        dirty=len(lines),
        first=lines[0][:200] if lines else "",
    )
    return out


def registry_freshness_state(
    ctx: Any, leases: list[dict[str, Any]], now: float
) -> dict[str, Any]:
    """The last sync fact, live clone probes, and the carrying proof per fence.

    With no transport the head probe and the proofs are omitted, so the detector
    degrades to the recorded fact instead of inventing a finding.
    """
    from autofactory import registrysync
    from autofactory.config import RegistrySyncConfig

    del now  # content decides, never a timestamp
    app = getattr(getattr(ctx, "cfg", None), "app", None)
    cfg = getattr(app, "registry_sync", None)
    if not isinstance(cfg, RegistrySyncConfig):
        cfg = RegistrySyncConfig()
    transport = getattr(ctx, "transport", None)
    fleet = getattr(getattr(ctx, "cfg", None), "fleet", None)
    targets: list[dict[str, Any]] = []
    for registry in cfg.registries:
        local = registry_clone_state(registrysync.local_clone_path(registry))
        targets.append({"registry": registry, "kind": "local", "host": "localhost", **local})
        if transport is None or fleet is None:
            continue
        probe = registrysync.probe_clone(
            registrysync.head_target(fleet, registry, transport)
        )
        targets.append(
            {
                "registry": registry,
                "kind": "head",
                "host": probe["host"],
                "path": probe["path"],
                "state": probe["state"],
                "branch": probe["branch"],
                "head": probe["head"],
                "detached": probe["state"] == "present" and not probe["branch"],
                "dirty": probe["dirty"],
                "first": probe["first"],
            }
        )
    fences: list[dict[str, Any]] = []
    if transport is not None:
        for lease in leases:
            if lease.get("released_at") or not lease.get("permanent"):
                continue
            spec = lease.get("workload_spec") or {}
            if str(spec.get("kind") or "") != "sparkrun":
                continue
            ref = registrysync.fence_recipe_ref(spec)
            if not ref:
                continue
            recorded = str(spec.get("recipe_revision") or "")
            proof = registrysync.recipe_carrying_proof(transport, ref, recorded)
            fences.append(
                {
                    "fence_id": str(lease.get("id") or ""),
                    "ref": ref,
                    "recipe_revision": recorded,
                    "outcome": proof.outcome,
                    "path": proof.path,
                    "found": proof.found,
                    "detail": proof.detail,
                }
            )
    db = getattr(ctx, "db", None)
    return {
        "registries": list(cfg.registries),
        "branch": cfg.branch,
        "fact": registrysync.latest_sync_fact(db) if db is not None else None,
        "targets": targets,
        "fences": fences,
    }


def _test_id(text: str) -> str:
    for line in text.splitlines():
        if "FAIL:" in line or "FAILED (" in line or "Error:" in line:
            return line.strip()[:200]
    return ""


def classify_flakes(runs_by_head: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """A later success for a job whose earlier attempt failed or was cancelled."""
    pairs: list[dict[str, Any]] = []
    for sha, runs in runs_by_head.items():
        by_name: dict[str, list[dict[str, Any]]] = {}
        for run in runs:
            for job in run.get("jobs", []):
                by_name.setdefault(str(job.get("name") or ""), []).append(
                    {
                        "job_id": job.get("id"),
                        "conclusion": str(job.get("conclusion") or ""),
                        "started_at": str(job.get("started_at") or job.get("completed_at")
                                         or run.get("created_at") or ""),
                        "workflow": str(run.get("workflow_name") or ""),
                        "attempt": run.get("attempt"),
                    }
                )
        for name, seq in by_name.items():
            seq.sort(key=lambda row: row["started_at"])
            failed = next(
                (row for row in seq if row["conclusion"] in {"failure", "cancelled"}), None
            )
            if failed is None:
                continue
            passed = next(
                (row for row in seq
                 if row["conclusion"] == "success"
                 and row["started_at"] >= failed["started_at"]),
                None,
            )
            if passed is None:
                continue
            pairs.append(
                {
                    "head_sha": sha,
                    "job": name,
                    "workflow": failed["workflow"],
                    "failed_attempt": failed["attempt"],
                    "passed_attempt": passed["attempt"],
                    "failed_at": failed["started_at"],
                    "passed_at": passed["started_at"],
                    "failed_job_id": failed["job_id"],
                    "test_id": "",
                }
            )
    return pairs


def _gh(gh: str, args: list[str], *, cwd: str, runner, timeout: float = 30.0) -> str:
    res = runner(
        [gh, *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or "gh failed").strip()[:200])
    return res.stdout


def github_flakes(
    gh_bin: str,
    repo_dir: Path | str,
    *,
    now: float,
    runner=subprocess.run,
    max_heads: int = 5,
    window_s: float = 86400.0,
) -> dict[str, Any]:
    """Recent workflow flakes for this repository; any failure is no evidence."""
    import json as _json

    try:
        slug = _gh(
            gh_bin, ["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
            cwd=str(repo_dir), runner=runner, timeout=20.0,
        ).strip()
        if not slug:
            raise RuntimeError("gh repo view returned no name")
        listing = _json.loads(
            _gh(gh_bin, ["api", f"repos/{slug}/actions/runs?per_page=100"],
                cwd=str(repo_dir), runner=runner)
        )
        recent = [
            run for run in listing.get("workflow_runs", [])
            if epoch(run.get("created_at")) >= now - window_s
        ]
        heads: list[str] = []
        for run in sorted(recent, key=lambda r: str(r.get("created_at") or ""), reverse=True):
            sha = str(run.get("head_sha") or "")
            if sha and sha not in heads:
                heads.append(sha)
            if len(heads) >= max_heads:
                break
        runs_by_head: dict[str, list[dict[str, Any]]] = {}
        for sha in heads:
            payload = _json.loads(
                _gh(gh_bin,
                    ["api", f"repos/{slug}/actions/runs?head_sha={sha}&per_page=20"],
                    cwd=str(repo_dir), runner=runner)
            )
            runs_by_head[sha] = []
            for run in payload.get("workflow_runs", []):
                jobs = _json.loads(
                    _gh(gh_bin,
                        ["api", f"repos/{slug}/actions/runs/{run.get('id')}/jobs?per_page=100"],
                        cwd=str(repo_dir), runner=runner)
                )
                runs_by_head[sha].append(
                    {
                        "workflow_name": str(run.get("name") or ""),
                        "created_at": str(run.get("created_at") or ""),
                        "attempt": run.get("run_attempt"),
                        "jobs": [
                            {
                                "id": job.get("id"),
                                "name": job.get("name"),
                                "conclusion": job.get("conclusion"),
                                "started_at": job.get("started_at"),
                                "completed_at": job.get("completed_at"),
                            }
                            for job in jobs.get("jobs", [])
                        ],
                    }
                )
        pairs = classify_flakes(runs_by_head)
        for pair in pairs:
            try:
                pair["test_id"] = _test_id(
                    _gh(gh_bin, ["api", f"repos/{slug}/actions/jobs/{pair['failed_job_id']}/logs"],
                        cwd=str(repo_dir), runner=runner)
                )
            except Exception:  # noqa: BLE001 - a missing log is an empty test id
                pair["test_id"] = ""
        return {"pairs": pairs, "error": "", "heads": len(heads)}
    except Exception as exc:  # noqa: BLE001 - no evidence this pass, never a finding
        LOGGER.warning("flaky gate evidence unavailable: %s", exc)
        return {"pairs": [], "error": f"{type(exc).__name__}: {exc}"[:300], "heads": 0}
