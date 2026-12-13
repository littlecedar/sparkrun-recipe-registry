"""Live fleet occupancy, hardware preflight, claim reconciliation, and all-rank reaping.

Every probe separates SSH transport failures (``no_probe``) from negative
cluster facts and fails closed rather than treating an unreachable host or an
unreadable command output as clean.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import FleetConfig, NodeConfig
from .db import FactoryDB
from .models import AutofactoryError, utc_now_iso
from .ssh import SSHResult, SSHTransport

CONTAINER_NAME_RE = re.compile(
    r"^sparkrun_(?P<task>[A-Za-z0-9][A-Za-z0-9_.-]*)_(?:solo|node_\d+)$"
)
RECIPE_LABEL = "sparkrun.recipe"
IDENTITY_KEYS: tuple[str, ...] = ("pid", "boot", "created")
_MODEL_CACHE_STATUS_ORDER: dict[str, int] = {
    "unavailable": 0,
    "incomplete": 1,
    "unverified": 2,
    "complete": 3,
}
_SAFE_OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
RECIPE_REF_RE = re.compile(r"@[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")


def recipe_ref_matches(recipe_ref: str, identity: str) -> bool:
    """True when a container label or status recipe names the same recipe as ``recipe_ref``.

    ``recipe_ref`` is ``@registry/name``.  ``identity`` is sparkrun's
    ``Recipe.qualified_name``: the same ``@registry/name`` for a registry
    recipe, otherwise the YAML path the recipe was loaded from.  In the path
    form only the trailing ``<name>.yaml`` component is compared, so a
    different recipe file in the same lane can never match.
    """
    name = recipe_ref.rsplit("/", 1)[-1]
    return identity == recipe_ref or identity == f"{name}.yaml" or identity.endswith(
        f"/{name}.yaml"
    )


class FleetProbeError(AutofactoryError):
    """Raised when a required fleet probe fails closed (e.g. ``no_probe``)."""


class ClaimReconciliationError(AutofactoryError):
    """Raised when ``sparkrun daemon resources`` cannot be read or reconciled safely."""


@dataclass(frozen=True)
class NodeProbeResult:
    """Live telemetry snapshot for one WOPR node."""

    node_id: str
    host: str
    health: str
    mem_avail_pct: float | None
    beegfs_ok: bool | None
    running_containers: tuple[str, ...]
    detail: str = ""
    probed_at: str = ""


@dataclass(frozen=True)
class PortConflict:
    """Port or host-socket occupancy conflict discovered during preflight."""

    node_id: str
    host: str
    port: int
    holder_kind: str  # "container" | "host_socket" | "no_probe"
    detail: str


@dataclass(frozen=True)
class DaemonStatusResult:
    """Parsed ``sparkrun daemon status`` result for one node."""

    node_id: str
    host: str
    state: str  # "running" | "stopped" | "unresponsive" | "unreadable"
    binary: str = ""
    home: str = ""
    raw: str = ""
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.state == "running"


@dataclass(frozen=True)
class SparkrunClaim:
    """One execution reservation row from ``sparkrun daemon resources list``."""

    owner: str
    resource: str
    pid: int | None
    boot: str
    created: str
    state: str  # "alive" | "dead" | "unknown"
    raw_process: dict[str, Any] | None = None
    command: str = ""


@dataclass(frozen=True)
class ClaimReconciliationResult:
    """Outcome of inspecting and reconciling dead-owner ``sparkrun`` claims."""

    claims: tuple[SparkrunClaim, ...]
    reconciled_owners: tuple[str, ...]
    blocking_claims: tuple[SparkrunClaim, ...]
    skipped_unknown_owners: tuple[str, ...]
    error: str = ""
    #: The rows actually released, so a caller can name the pid it removed.
    reconciled_claims: tuple[SparkrunClaim, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.error and not self.blocking_claims

    @property
    def blocked(self) -> bool:
        return not self.error and bool(self.blocking_claims)


@dataclass(frozen=True)
class ModelCacheInspectResult:
    """Parsed JSON output of ``sparkrun model-cache inspect --json``."""

    status: str  # "complete" | "incomplete" | "unverified" | "unavailable" | "unreadable"
    reports: tuple[dict[str, Any], ...]
    checked_files: int = 0
    failure_count: int = 0
    detail: str = ""


@dataclass(frozen=True)
class SnapshotCheckResult:
    """Host-side BeeGFS pool and snapshot shard integrity verdict for one node."""

    node_id: str
    host: str
    snapshot_path: str
    status: str  # "ok" | "pool_unhealthy" | "pool_reconnecting" | "missing" | "corrupt" | "no_probe"
    total_bytes: int = 0
    has_config_json: bool = False
    index_shards_expected: int = 0
    index_shards_present: int = 0
    missing_shards: tuple[str, ...] = ()
    zero_byte_shards: tuple[str, ...] = ()
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


@dataclass(frozen=True)
class StopTaskResult:
    """Outcome of issuing ``sparkrun stop <bare-task-id>`` on head ``.30``."""

    task_id: str
    ok: bool
    returncode: int | None
    no_probe: bool
    detail: str = ""


@dataclass(frozen=True)
class LauncherStopResult:
    """Outcome of terminating and verifying exit of a detached launcher process group."""

    stopped: bool
    state: str  # "already_gone" | "terminated" | "killed" | "no_pid" | "no_stage_dir" | "boot_mismatch" | "pid_reused" | "alive" | "no_probe" | "unverified"
    pgid: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class TaskStatusProbe:
    """Answer to ``sparkrun status --json`` for one task id on head ``.30``."""

    ok: bool
    task_present: bool
    detail: str = ""


@dataclass(frozen=True)
class RecipeStatusProbe:
    """Answer to ``sparkrun status --json`` for one recipe on head ``.30``."""

    ok: bool
    workload_id: str = ""
    detail: str = ""


@dataclass(frozen=True)
class ReapResult:
    """Outcome of stopping, reaping, and verifying zero container survivors across all ranks."""

    found: tuple[tuple[str, str], ...]
    stopped_tasks: tuple[str, ...]
    removed: tuple[tuple[str, str], ...]
    survivors: tuple[tuple[str, str], ...]
    unprobeable_nodes: tuple[str, ...]
    claim_reconciliation: ClaimReconciliationResult | None = None
    stop_results: tuple[StopTaskResult, ...] = ()
    task_id: str = ""
    port_conflicts: tuple[PortConflict, ...] = ()
    task_status: TaskStatusProbe | None = None
    attempts: int = 1

    @property
    def clean(self) -> bool:
        return (
            not self.survivors
            and not self.unprobeable_nodes
            and not self.port_conflicts
        )

    @property
    def has_stop_or_claim_issues(self) -> bool:
        if self.claim_reconciliation is not None and not self.claim_reconciliation.ok:
            return True
        return any(not sr.ok for sr in self.stop_results)

    def to_dict(self) -> dict[str, Any]:
        """The before/after record a stage run keeps for the watch pass."""
        return {
            "clean": self.clean,
            "task_id": self.task_id,
            "attempts": self.attempts,
            "found": [list(pair) for pair in self.found],
            "stopped_tasks": list(self.stopped_tasks),
            "removed": [list(pair) for pair in self.removed],
            "survivors": [list(pair) for pair in self.survivors],
            "unprobeable_nodes": list(self.unprobeable_nodes),
            "port_conflicts": [
                {
                    "node_id": c.node_id,
                    "port": c.port,
                    "holder_kind": c.holder_kind,
                    "detail": c.detail,
                }
                for c in self.port_conflicts
            ],
            "task_status": (
                {
                    "probed": self.task_status.ok,
                    "task_present": self.task_status.task_present,
                    "detail": self.task_status.detail,
                }
                if self.task_status is not None
                else None
            ),
        }


def is_arm_container(name: str) -> bool:
    """Return True when ``name`` matches the anchored ``sparkrun`` container grammar."""
    return CONTAINER_NAME_RE.match(name.strip()) is not None


def extract_task_id(container_name: str) -> str | None:
    """Extract bare ``<task_id>`` from ``sparkrun_<task_id>_(solo|node_<n>)``."""
    match = CONTAINER_NAME_RE.match(container_name.strip())
    return match.group("task") if match else None


def normalize_bare_task_id(task_id: str) -> str:
    """Validate that a task ID is non-empty and does not carry a ``sparkrun_`` prefix."""
    cleaned = task_id.strip()
    if not cleaned:
        raise ValueError("task_id must be non-empty")
    if cleaned.startswith("sparkrun_"):
        raise ValueError(
            f"task_id {task_id!r} must be the bare <intent>_<launch> id without 'sparkrun_' prefix"
        )
    if not _SAFE_TASK_ID_RE.match(cleaned):
        raise ValueError(f"task_id contains unsafe characters: {task_id!r}")
    return cleaned


def parse_mem_avail_pct(meminfo_text: str) -> float | None:
    """Parse ``/proc/meminfo`` into ``MemAvailable / MemTotal * 100`` (1 decimal)."""
    vals: dict[str, int] = {}
    for line in meminfo_text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            vals[key.strip()] = int(parts[0])
        except ValueError:
            continue
    total = vals.get("MemTotal")
    avail = vals.get("MemAvailable")
    if not total or avail is None:
        return None
    return round(avail * 100.0 / total, 1)


def pinned_sparkrun_env_prefix(fleet_config: FleetConfig) -> str:
    """Return a shell preamble pinning PATH and remote ``HOME`` for ``sparkrun`` CLI calls."""
    if fleet_config.cluster.sparkrun_home:
        home_assign = f"HOME={shlex.quote(fleet_config.cluster.sparkrun_home)}"
    else:
        home_assign = 'HOME="${HOME:-$(eval echo ~)}"'
    return (
        f"export {home_assign} "
        'PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin:$PATH"'
    )


def list_running_containers(
    node: NodeConfig,
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> list[str]:
    """List currently running container names on ``node``; raises on probe failure."""
    res = transport.run(node, "docker ps --format '{{.Names}}'", timeout=timeout)
    if res.no_probe:
        raise FleetProbeError(
            f"{node.node_id} ({node.host}): cannot list running containers (no_probe): "
            f"{res.transport_error}"
        )
    if res.returncode != 0:
        raise FleetProbeError(
            f"{node.node_id} ({node.host}): docker ps failed (rc={res.returncode}): "
            f"{res.stderr.strip()}"
        )
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def probe_node(
    node: NodeConfig,
    transport: SSHTransport,
    *,
    timeout: float = 20.0,
) -> NodeProbeResult:
    """Probe live Docker containers, ``MemAvailable%``, and BeeGFS mount health on one node."""
    ts = utc_now_iso()
    beegfs_mount = shlex.quote(transport.fleet_config.cluster.beegfs_mount)
    beegfs_hub = shlex.quote(transport.fleet_config.cluster.beegfs_hf_hub)
    script = (
        "echo '__DOCKER_START__'\n"
        "docker ps --format '{{.Names}}' 2>&1\n"
        "echo \"__DOCKER_RC__=$?\"\n"
        "echo '__MEM_START__'\n"
        "cat /proc/meminfo 2>/dev/null || true\n"
        "echo '__BEEGFS_START__'\n"
        f"if mount 2>/dev/null | grep -Fq {beegfs_mount} && test -d {beegfs_hub}; then "
        "echo 'BEEGFS=ok'; else echo 'BEEGFS=bad'; fi\n"
    )
    res = transport.run(node, "sh -s", timeout=timeout, stdin_text=script)
    if res.no_probe:
        return NodeProbeResult(
            node_id=node.node_id,
            host=node.host,
            health="unreachable",
            mem_avail_pct=None,
            beegfs_ok=None,
            running_containers=(),
            detail=res.transport_error or "ssh no_probe",
            probed_at=ts,
        )
    out = res.stdout
    if "__DOCKER_START__" not in out or "__MEM_START__" not in out or "__BEEGFS_START__" not in out:
        return NodeProbeResult(
            node_id=node.node_id,
            host=node.host,
            health="degraded",
            mem_avail_pct=None,
            beegfs_ok=None,
            running_containers=(),
            detail=f"incomplete probe output (rc={res.returncode})",
            probed_at=ts,
        )

    docker_part = out.split("__DOCKER_START__", 1)[1].split("__MEM_START__", 1)[0]
    mem_part = out.split("__MEM_START__", 1)[1].split("__BEEGFS_START__", 1)[0]
    beegfs_part = out.split("__BEEGFS_START__", 1)[1]

    docker_rc: int | None = None
    containers: list[str] = []
    for raw_line in docker_part.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("__DOCKER_RC__="):
            try:
                docker_rc = int(line.split("=", 1)[1])
            except ValueError:
                docker_rc = None
            continue
        containers.append(line)

    mem_pct = parse_mem_avail_pct(mem_part)
    beegfs_ok: bool | None = None
    for line in beegfs_part.splitlines():
        stripped = line.strip()
        if stripped == "BEEGFS=ok":
            beegfs_ok = True
        elif stripped == "BEEGFS=bad":
            beegfs_ok = False

    if docker_rc != 0:
        return NodeProbeResult(
            node_id=node.node_id,
            host=node.host,
            health="degraded",
            mem_avail_pct=mem_pct,
            beegfs_ok=beegfs_ok,
            running_containers=(),
            detail=f"docker ps failed (rc={docker_rc})",
            probed_at=ts,
        )
    if beegfs_ok is False:
        return NodeProbeResult(
            node_id=node.node_id,
            host=node.host,
            health="degraded",
            mem_avail_pct=mem_pct,
            beegfs_ok=False,
            running_containers=tuple(containers),
            detail="BeeGFS mount or hub path unavailable",
            probed_at=ts,
        )
    return NodeProbeResult(
        node_id=node.node_id,
        host=node.host,
        health="healthy",
        mem_avail_pct=mem_pct,
        beegfs_ok=beegfs_ok,
        running_containers=tuple(containers),
        detail="",
        probed_at=ts,
    )


def probe_fleet(
    transport: SSHTransport,
    *,
    db: FactoryDB | None = None,
    timeout: float = 20.0,
) -> list[NodeProbeResult]:
    """Probe every configured node and optionally persist telemetry to SQLite."""
    results: list[NodeProbeResult] = []
    for node in transport.fleet_config.nodes:
        probe = probe_node(node, transport, timeout=timeout)
        results.append(probe)
        if db is not None:
            db.update_node_probe(
                node.node_id,
                health=probe.health,
                mem_avail_pct=probe.mem_avail_pct,
                beegfs_ok=probe.beegfs_ok,
                running_containers=list(probe.running_containers),
                probed_at=probe.probed_at,
            )
    return results


def check_port_conflicts(
    nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    port: int,
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> list[PortConflict]:
    """Check both Docker port publications and host TCP sockets (``ss``) on every target node."""
    if port < 1 or port > 65535:
        raise ValueError(f"invalid TCP port: {port}")
    script = (
        f"PORT={int(port)}\n"
        "for n in $(docker ps --format '{{.Names}}' 2>/dev/null); do\n"
        '  if docker port "$n" 2>/dev/null | grep -qE ":${PORT}$"; then\n'
        '    printf "CONTAINER %s\\n" "$n"\n'
        "  fi\n"
        "done\n"
        "if command -v ss >/dev/null 2>&1; then\n"
        '  line=$(sudo -n ss -ltnp 2>/dev/null | grep -E ":${PORT}\\b" | head -1)\n'
        '  [ -n "$line" ] || line=$(ss -ltn 2>/dev/null | grep -E ":${PORT}\\b" | head -1)\n'
        '  [ -n "$line" ] && printf "SOCKET %s\\n" "$line"\n'
        "fi\n"
        "echo '__PORT_PROBE_DONE__'\n"
    )
    conflicts: list[PortConflict] = []
    for node in nodes:
        res = transport.run(node, "sh -s", timeout=timeout, stdin_text=script)
        if res.no_probe:
            conflicts.append(
                PortConflict(
                    node_id=node.node_id,
                    host=node.host,
                    port=port,
                    holder_kind="no_probe",
                    detail=res.transport_error or "ssh no_probe during port check",
                )
            )
            continue
        if res.returncode != 0 or "__PORT_PROBE_DONE__" not in res.stdout:
            conflicts.append(
                PortConflict(
                    node_id=node.node_id,
                    host=node.host,
                    port=port,
                    holder_kind="no_probe",
                    detail=f"port probe incomplete (rc={res.returncode}): {res.stderr.strip()}",
                )
            )
            continue
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if line.startswith("CONTAINER "):
                conflicts.append(
                    PortConflict(
                        node_id=node.node_id,
                        host=node.host,
                        port=port,
                        holder_kind="container",
                        detail=line[len("CONTAINER ") :].strip(),
                    )
                )
            elif line.startswith("SOCKET "):
                conflicts.append(
                    PortConflict(
                        node_id=node.node_id,
                        host=node.host,
                        port=port,
                        holder_kind="host_socket",
                        detail=line[len("SOCKET ") :].strip(),
                    )
                )
    return conflicts


def parse_daemon_status_json(
    raw_json: str,
    *,
    node: NodeConfig,
    binary: str = "",
    home: str = "",
) -> DaemonStatusResult:
    """Parse ``sparkrun daemon status`` JSON output strictly."""
    text = raw_json.strip()
    if not text:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unreadable",
            binary=binary,
            home=home,
            raw="",
            detail="empty daemon status output",
        )
    try:
        payload = json.loads(text)
    except ValueError as exc:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unreadable",
            binary=binary,
            home=home,
            raw=text[:200],
            detail=f"invalid daemon status JSON: {exc}",
        )
    if not isinstance(payload, dict) or not isinstance(payload.get("running"), bool):
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unreadable",
            binary=binary,
            home=home,
            raw=text[:200],
            detail="daemon status JSON missing boolean 'running' field",
        )
    if not payload["running"]:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="stopped",
            binary=binary,
            home=home,
            raw=text[:200],
            detail="sparkrun daemon reports running=false",
        )
    if payload.get("responsive") is False:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unresponsive",
            binary=binary,
            home=home,
            raw=text[:200],
            detail="sparkrun daemon process alive but responsive=false",
        )
    return DaemonStatusResult(
        node_id=node.node_id,
        host=node.host,
        state="running",
        binary=binary,
        home=home,
        raw=text[:200],
        detail="",
    )


def check_daemon_status(
    node: NodeConfig,
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 15.0,
) -> DaemonStatusResult:
    """Probe ``sparkrun daemon status`` on ``node`` with a pinned remote ``HOME``."""
    env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
    bin_q = shlex.quote(sparkrun_bin)
    script = (
        f"{env_prefix}\n"
        f"exe=$(command -v {bin_q} 2>/dev/null) || {{ echo 'EXE=-'; echo \"HOME=$HOME\"; echo 'STATE=no-binary'; exit 0; }}\n"
        'echo "EXE=$exe"\n'
        'echo "HOME=$HOME"\n'
        'echo "__JSON_START__"\n'
        'HOME="$HOME" "$exe" daemon status 2>&1\n'
        'echo ""\n'
        'echo "__JSON_RC__=$?"\n'
    )
    res = transport.run(node, "sh -s", timeout=timeout, stdin_text=script)
    if res.no_probe:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unreadable",
            detail=f"no_probe: {res.transport_error}",
        )
    out = res.stdout
    binary = ""
    home = ""
    for line in out.splitlines():
        if line.startswith("EXE="):
            binary = line[4:].strip()
        elif line.startswith("HOME="):
            home = line[5:].strip()
        elif line.strip() == "STATE=no-binary":
            return DaemonStatusResult(
                node_id=node.node_id,
                host=node.host,
                state="unreadable",
                binary="-",
                home=home,
                detail=f"{sparkrun_bin!r} binary not found on remote PATH",
            )
    if "__JSON_START__" not in out or "__JSON_RC__=" not in out:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unreadable",
            binary=binary,
            home=home,
            raw=out.strip()[:200],
            detail="malformed daemon status probe envelope",
        )
    body, _, rc_tail = out.split("__JSON_START__", 1)[1].rpartition("__JSON_RC__=")
    try:
        cmd_rc = int(rc_tail.strip().splitlines()[0])
    except (IndexError, ValueError):
        cmd_rc = -1
    if cmd_rc != 0:
        return DaemonStatusResult(
            node_id=node.node_id,
            host=node.host,
            state="unreadable",
            binary=binary,
            home=home,
            raw=body.strip()[:200],
            detail=f"sparkrun daemon status exited rc={cmd_rc}",
        )
    return parse_daemon_status_json(body, node=node, binary=binary, home=home)


def check_fleet_daemons(
    nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 15.0,
) -> list[DaemonStatusResult]:
    """Check ``sparkrun daemon status`` on every target node."""
    return [
        check_daemon_status(node, transport, sparkrun_bin=sparkrun_bin, timeout=timeout)
        for node in nodes
    ]


def _has_complete_process_identity(process: Any) -> tuple[bool, int | None, str, str]:
    """Validate that a claim's Linux process identity has ``pid``, ``boot``, and ``created``."""
    if not isinstance(process, dict):
        return False, None, "", ""
    pid = process.get("pid")
    boot = process.get("boot")
    created = process.get("created")
    pid_ok = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0
    boot_ok = isinstance(boot, str) and bool(boot.strip())
    created_ok = (
        (isinstance(created, str) and bool(created.strip()))
        or (isinstance(created, int) and not isinstance(created, bool) and created >= 0)
    )
    if pid_ok and boot_ok and created_ok:
        return True, pid, boot.strip(), str(created).strip()
    return False, pid if pid_ok else None, str(boot or ""), str(created or "")


def classify_claim_row(row: Any) -> SparkrunClaim:
    """Classify one row from ``sparkrun daemon resources list`` JSON output.

    Strict fail-closed rule: an owner is classified ``dead`` ONLY when
    ``alive is False`` AND its stored ``process`` dict carries a valid, complete
    ``(pid, boot, created)`` Linux process identity.  Anything missing,
    malformed, or ``alive is None`` becomes ``unknown`` and is NEVER reconciled.
    """
    if not isinstance(row, dict):
        raise ClaimReconciliationError(f"claim entry must be a JSON object, got {type(row).__name__}")
    owner = row.get("owner")
    resource = row.get("resource")
    if not isinstance(owner, str) or not owner.strip():
        raise ClaimReconciliationError(f"claim row missing non-empty owner: {row!r}")
    if not isinstance(resource, str) or not resource.strip():
        raise ClaimReconciliationError(f"claim row missing non-empty resource: {row!r}")

    process = row.get("process")
    raw_alive = row.get("alive")
    id_ok, pid, boot, created = _has_complete_process_identity(process)
    cmd = str(row.get("command") or "")

    if raw_alive is True:
        state = "alive"
    elif raw_alive is False and id_ok:
        state = "dead"
    else:
        state = "unknown"

    return SparkrunClaim(
        owner=owner.strip(),
        resource=resource.strip(),
        pid=pid,
        boot=boot,
        created=created,
        state=state,
        raw_process=process if isinstance(process, dict) else None,
        command=cmd,
    )


def list_sparkrun_claims(
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 20.0,
) -> list[SparkrunClaim]:
    """Read ``sparkrun daemon resources list`` JSON from head ``.30``."""
    env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
    cmd = f"{env_prefix}; {shlex.quote(sparkrun_bin)} daemon resources list"
    res = transport.run_head(cmd, timeout=timeout)
    if res.no_probe:
        raise ClaimReconciliationError(
            f"cannot read sparkrun daemon resources list (no_probe): {res.transport_error}"
        )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise ClaimReconciliationError(
            f"sparkrun daemon resources list failed (rc={res.returncode}): {detail}"
        )
    raw = res.stdout.strip()
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ClaimReconciliationError(
            f"invalid JSON from sparkrun daemon resources list: {exc}"
        ) from exc
    if not isinstance(parsed, list):
        raise ClaimReconciliationError(
            f"sparkrun daemon resources list must return a JSON list, got {type(parsed).__name__}"
        )
    return [classify_claim_row(entry) for entry in parsed]


def _claim_blocks_hosts(claim: SparkrunClaim, normalized_hosts: set[str]) -> bool:
    if claim.state not in {"alive", "unknown"}:
        return False
    if claim.resource == "*" or claim.resource.startswith("destination:"):
        return True
    if not normalized_hosts:
        return False
    if claim.resource.startswith("host:"):
        claimed_host = claim.resource[5:].strip().lower()
        return claimed_host in normalized_hosts
    return False


def reconcile_dead_claims(
    transport: SSHTransport,
    *,
    target_hosts: list[str] | tuple[str, ...] = (),
    dry_run: bool = False,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 30.0,
) -> ClaimReconciliationResult:
    """Reconcile ONLY provably dead-owner claims on head ``.30`` and verify removal.

    Never touches live claims or claims with unreadable/incomplete process
    identities.  If any remaining live or unknown claim overlaps ``*`` or any
    host in ``target_hosts``, it is returned in ``blocking_claims`` so the caller
    defers cleanly.
    """
    normalized_hosts = {h.strip().lower() for h in target_hosts if h.strip()}
    try:
        claims = list_sparkrun_claims(transport, sparkrun_bin=sparkrun_bin, timeout=timeout)
    except ClaimReconciliationError as exc:
        return ClaimReconciliationResult(
            claims=(),
            reconciled_owners=(),
            blocking_claims=(),
            skipped_unknown_owners=(),
            error=str(exc),
        )

    states_by_owner: dict[str, set[str]] = {}
    for claim in claims:
        states_by_owner.setdefault(claim.owner, set()).add(claim.state)

    # Only reconcile an owner when EVERY row belonging to that owner is provably dead.
    dead_owners = sorted(
        owner for owner, states in states_by_owner.items() if states == {"dead"}
    )
    unknown_owners = sorted(
        owner for owner, states in states_by_owner.items() if "unknown" in states
    )

    reconciled: list[str] = []
    released: list[SparkrunClaim] = []
    if not dry_run and dead_owners:
        env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
        for owner in dead_owners:
            if not _SAFE_OWNER_RE.match(owner):
                return ClaimReconciliationResult(
                    claims=tuple(claims),
                    reconciled_owners=tuple(reconciled),
                    blocking_claims=(),
                    skipped_unknown_owners=tuple(unknown_owners),
                    error=f"refusing to reconcile unsafe owner id: {owner!r}",
                    reconciled_claims=tuple(released),
                )
            cmd = (
                f"{env_prefix}; "
                f"{shlex.quote(sparkrun_bin)} daemon resources reconcile "
                f"{shlex.quote(owner)} --acknowledge-effects"
            )
            res = transport.run_head(cmd, timeout=timeout)
            if res.no_probe or res.returncode != 0:
                detail = res.transport_error or (res.stderr or res.stdout).strip()
                return ClaimReconciliationResult(
                    claims=tuple(claims),
                    reconciled_owners=tuple(reconciled),
                    blocking_claims=(),
                    skipped_unknown_owners=tuple(unknown_owners),
                    error=(
                        f"failed to reconcile dead owner {owner!r} "
                        f"(rc={res.returncode}): {detail}"
                    ),
                    reconciled_claims=tuple(released),
                )
            reconciled.append(owner)
            released.extend(claim for claim in claims if claim.owner == owner)

        # Re-read claims to verify every reconciled dead owner actually cleared.
        try:
            after_claims = list_sparkrun_claims(transport, sparkrun_bin=sparkrun_bin, timeout=timeout)
        except ClaimReconciliationError as exc:
            return ClaimReconciliationResult(
                claims=tuple(claims),
                reconciled_owners=tuple(reconciled),
                blocking_claims=(),
                skipped_unknown_owners=tuple(unknown_owners),
                error=f"cannot verify claim reconciliation: {exc}",
                reconciled_claims=tuple(released),
            )
        remaining_reconciled = sorted(
            {c.owner for c in after_claims} & set(reconciled)
        )
        if remaining_reconciled:
            return ClaimReconciliationResult(
                claims=tuple(after_claims),
                reconciled_owners=tuple(reconciled),
                blocking_claims=(),
                skipped_unknown_owners=tuple(unknown_owners),
                error=(
                    "sparkrun daemon resources reconcile did not clear dead owner(s): "
                    + ", ".join(remaining_reconciled)
                ),
                reconciled_claims=tuple(released),
            )
        claims = after_claims

    blocking = [c for c in claims if _claim_blocks_hosts(c, normalized_hosts)]
    return ClaimReconciliationResult(
        claims=tuple(claims),
        reconciled_owners=tuple(reconciled),
        blocking_claims=tuple(blocking),
        skipped_unknown_owners=tuple(unknown_owners),
        error="",
        reconciled_claims=tuple(released),
    )


def snapshot_dir_for_model(beegfs_hf_hub: str, model_repo: str, revision: str = "") -> str:
    """Compute the BeeGFS Hugging Face snapshot directory for a model/revision."""
    repo = model_repo.strip().split(":", 1)[0]
    if "/" not in repo:
        raise ValueError(f"model_repo must be '<org>/<name>', got {model_repo!r}")
    org, name = repo.split("/", 1)
    base = f"{beegfs_hf_hub.rstrip('/')}/models--{org}--{name}/snapshots"
    clean_rev = revision.strip()
    return f"{base}/{clean_rev}" if clean_rev else base


def parse_model_cache_inspect_json(raw_stdout: str) -> ModelCacheInspectResult:
    """Parse JSON list output from ``sparkrun model-cache inspect --json``."""
    text = raw_stdout.strip()
    if not text:
        return ModelCacheInspectResult(
            status="unreadable",
            reports=(),
            detail="empty output from sparkrun model-cache inspect --json",
        )
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return ModelCacheInspectResult(
            status="unreadable",
            reports=(),
            detail=f"invalid JSON from sparkrun model-cache inspect: {exc}",
        )
    if not isinstance(parsed, list) or not parsed:
        return ModelCacheInspectResult(
            status="unreadable",
            reports=(),
            detail="sparkrun model-cache inspect returned no cache reports",
        )

    worst: str | None = None
    max_checked = 0
    total_failures = 0
    details: list[str] = []
    valid_reports: list[dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            return ModelCacheInspectResult(
                status="unreadable",
                reports=(),
                detail="non-object report in sparkrun model-cache inspect output",
            )
        status = entry.get("status")
        if not isinstance(status, str) or status not in _MODEL_CACHE_STATUS_ORDER:
            return ModelCacheInspectResult(
                status="unreadable",
                reports=(),
                detail=f"unknown model-cache inspect status: {status!r}",
            )
        valid_reports.append(entry)
        if worst is None or _MODEL_CACHE_STATUS_ORDER[status] < _MODEL_CACHE_STATUS_ORDER[worst]:
            worst = status
        checked = entry.get("checked_files", 0)
        if isinstance(checked, int) and not isinstance(checked, bool):
            max_checked = max(max_checked, checked)
        failures = entry.get("failures") or []
        if isinstance(failures, list):
            total_failures += len(failures)
        entry_detail = str(entry.get("detail") or "").strip()
        if entry_detail:
            host_label = str(entry.get("host") or "?")
            details.append(f"{host_label}: {entry_detail}")

    return ModelCacheInspectResult(
        status=worst or "unreadable",
        reports=tuple(valid_reports),
        checked_files=max_checked,
        failure_count=total_failures,
        detail="; ".join(details),
    )


def check_model_cache_inspect(
    model_repo: str,
    revision: str,
    target_nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 60.0,
) -> ModelCacheInspectResult:
    """Run ``sparkrun model-cache inspect --json`` from head ``.30`` against target hosts."""
    env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
    parts = [shlex.quote(sparkrun_bin), "model-cache", "inspect", shlex.quote(model_repo)]
    if revision.strip():
        parts.extend(["--revision", shlex.quote(revision.strip())])
    if target_nodes:
        hosts_csv = ",".join(n.host for n in target_nodes)
        parts.extend(["-H", shlex.quote(hosts_csv)])
    else:
        parts.extend(["--cluster", shlex.quote(transport.fleet_config.cluster.name)])
    parts.append("--json")
    cmd = f"{env_prefix}; {' '.join(parts)}"
    res = transport.run_head(cmd, timeout=timeout)
    if res.no_probe:
        return ModelCacheInspectResult(
            status="unreadable",
            reports=(),
            detail=f"no_probe: {res.transport_error}",
        )
    # Note: `sparkrun model-cache inspect --json` exits 1 when any report is not
    # `complete` while still printing the valid JSON report list on stdout.
    parsed = parse_model_cache_inspect_json(res.stdout)
    if parsed.status == "unreadable" and res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        return ModelCacheInspectResult(
            status="unreadable",
            reports=(),
            detail=f"model-cache inspect rc={res.returncode}: {err[:200]}",
        )
    return parsed


def check_beegfs_snapshot(
    node: NodeConfig,
    model_repo: str,
    revision: str,
    transport: SSHTransport,
    *,
    timeout: float = 30.0,
) -> SnapshotCheckResult:
    """Verify BeeGFS mount health, ``du -sbL``, ``config.json``, and shard residency on ``node``."""
    cluster = transport.fleet_config.cluster
    snap_path = snapshot_dir_for_model(cluster.beegfs_hf_hub, model_repo, revision)
    beegfs_mount = cluster.beegfs_mount
    py_payload = json.dumps({"mount": beegfs_mount, "snapshot": snap_path})
    script = (
        "set -u\n"
        f"MOUNT={shlex.quote(beegfs_mount)}\n"
        f"SNAP={shlex.quote(snap_path)}\n"
        "mgmtd=$(mount 2>/dev/null | sed -n 's/.*sysMgmtdHost=\\([0-9.]*\\).*/\\1/p' | head -1)\n"
        "if ! mount 2>/dev/null | grep -Fq \"$MOUNT\"; then\n"
        '  echo \'{"status":"pool_unhealthy","detail":"beegfs mount absent"}\'\n'
        "  exit 0\n"
        "fi\n"
        "role=client\n"
        'if [ -n "$mgmtd" ] && ip -4 -o addr show 2>/dev/null | grep -qw "$mgmtd"; then role=mgmtd; fi\n'
        "fault=\n"
        "for u in beegfs-mgmtd beegfs-meta beegfs-storage; do\n"
        '  st=$(systemctl is-active "$u" 2>&1 | head -1)\n'
        '  case "$st" in\n'
        "    active|*'could not be found'*|*'not-found'*|*'No such file'*) continue ;;\n"
        "  esac\n"
        '  case "$u" in\n'
        '    beegfs-storage) fault="${fault:+$fault,}unit-$u-$st" ;;\n'
        '    *) [ "$role" = mgmtd ] && fault="${fault:+$fault,}unit-$u-$st" ;;\n'
        "  esac\n"
        "done\n"
        'if [ -n "$fault" ]; then\n'
        '  printf \'{"status":"pool_unhealthy","detail":"%s"}\\n\' "$fault"\n'
        "  exit 0\n"
        "fi\n"
        'if [ ! -d "$SNAP" ]; then\n'
        '  echo \'{"status":"missing","detail":"snapshot directory absent"}\'\n'
        "  exit 0\n"
        "fi\n"
        'DU_BYTES=$(du -sbL "$SNAP" 2>/dev/null | awk \'NR==1 {print $1}\')\n'
        'DU_BYTES=${DU_BYTES:-0}\n'
        "python3 - \"$SNAP\" \"$DU_BYTES\" <<'PY'\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "snap = Path(sys.argv[1])\n"
        "du_bytes = int(sys.argv[2]) if sys.argv[2].isdigit() else 0\n"
        "entries = list(snap.iterdir())\n"
        "if not entries or du_bytes <= 0:\n"
        "    print(json.dumps({'status': 'missing', 'total_bytes': du_bytes, 'detail': 'snapshot directory empty'}))\n"
        "    sys.exit(0)\n"
        "has_config = (snap / 'config.json').is_file() and (snap / 'config.json').stat().st_size > 0\n"
        "idx_path = snap / 'model.safetensors.index.json'\n"
        "missing, zero = [], []\n"
        "expected = present = 0\n"
        "if idx_path.is_file():\n"
        "    try:\n"
        "        idx = json.loads(idx_path.read_text(encoding='utf-8'))\n"
        "        shards = sorted(set((idx.get('weight_map') or {}).values()))\n"
        "    except Exception as exc:\n"
        "        print(json.dumps({'status': 'corrupt', 'total_bytes': du_bytes, 'has_config_json': has_config, 'detail': f'unreadable safetensors index: {exc}'}))\n"
        "        sys.exit(0)\n"
        "    expected = len(shards)\n"
        "    for rel in shards:\n"
        "        p = snap / rel\n"
        "        if not p.exists():\n"
        "            missing.append(rel)\n"
        "        else:\n"
        "            try:\n"
        "                sz = p.stat().st_size\n"
        "            except OSError:\n"
        "                missing.append(rel)\n"
        "                continue\n"
        "            if sz <= 0:\n"
        "                zero.append(rel)\n"
        "            else:\n"
        "                present += 1\n"
        "else:\n"
        "    weights = [p for p in entries if p.name.endswith(('.safetensors', '.gguf', '.bin'))]\n"
        "    expected = len(weights)\n"
        "    for p in weights:\n"
        "        try:\n"
        "            sz = p.stat().st_size\n"
        "        except OSError:\n"
        "            missing.append(p.name)\n"
        "            continue\n"
        "        if sz <= 0:\n"
        "            zero.append(p.name)\n"
        "        else:\n"
        "            present += 1\n"
        "status = 'ok'\n"
        "detail = ''\n"
        "if missing or zero:\n"
        "    status = 'corrupt'\n"
        "    detail = f'missing={len(missing)} zero_byte={len(zero)}'\n"
        "elif expected == 0 and not has_config:\n"
        "    status = 'corrupt'\n"
        "    detail = 'no weight shards and no config.json present'\n"
        "print(json.dumps({\n"
        "    'status': status,\n"
        "    'total_bytes': du_bytes,\n"
        "    'has_config_json': has_config,\n"
        "    'index_shards_expected': expected,\n"
        "    'index_shards_present': present,\n"
        "    'missing_shards': missing,\n"
        "    'zero_byte_shards': zero,\n"
        "    'detail': detail,\n"
        "}))\n"
        "PY\n"
    )
    _ = py_payload  # kept explicit for clarity of checked paths
    res = transport.run(node, "sh -s", timeout=timeout, stdin_text=script)
    if res.no_probe:
        return SnapshotCheckResult(
            node_id=node.node_id,
            host=node.host,
            snapshot_path=snap_path,
            status="no_probe",
            detail=res.transport_error or "ssh no_probe",
        )
    if res.returncode != 0 or not res.stdout.strip():
        return SnapshotCheckResult(
            node_id=node.node_id,
            host=node.host,
            snapshot_path=snap_path,
            status="pool_reconnecting" if "Communication error" in res.stderr else "no_probe",
            detail=(res.stderr or res.stdout).strip()[:200] or f"rc={res.returncode}",
        )
    last_line = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()][-1]
    try:
        data = json.loads(last_line)
    except ValueError as exc:
        return SnapshotCheckResult(
            node_id=node.node_id,
            host=node.host,
            snapshot_path=snap_path,
            status="no_probe",
            detail=f"unparseable snapshot probe JSON: {exc}",
        )
    return SnapshotCheckResult(
        node_id=node.node_id,
        host=node.host,
        snapshot_path=snap_path,
        status=str(data.get("status") or "no_probe"),
        total_bytes=int(data.get("total_bytes") or 0),
        has_config_json=bool(data.get("has_config_json", False)),
        index_shards_expected=int(data.get("index_shards_expected") or 0),
        index_shards_present=int(data.get("index_shards_present") or 0),
        missing_shards=tuple(str(x) for x in (data.get("missing_shards") or ())),
        zero_byte_shards=tuple(str(x) for x in (data.get("zero_byte_shards") or ())),
        detail=str(data.get("detail") or ""),
    )


def find_arm_containers(
    nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    transport: SSHTransport,
    *,
    recipe_label: str | None = None,
    task_id: str | None = None,
    timeout: float = 15.0,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Find matching arm containers across ALL ``nodes`` (never rank 0 only).

    Returns ``(matches, unprobeable_node_ids)`` where each match is
    ``(node_id, container_name)`` verified against :data:`CONTAINER_NAME_RE`.
    """
    bare_tid = normalize_bare_task_id(task_id) if task_id else None
    matches: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    unprobeable: list[str] = []

    for node in nodes:
        node_failed = False
        candidate_names: list[str] = []

        if recipe_label:
            cmd = (
                "docker ps -a --filter "
                + shlex.quote(f"label={RECIPE_LABEL}={recipe_label}")
                + " --format '{{.Names}}'"
            )
            res = transport.run(node, cmd, timeout=timeout)
            if res.no_probe or res.returncode != 0:
                node_failed = True
            else:
                for line in res.stdout.splitlines():
                    name = line.strip()
                    if name and is_arm_container(name):
                        candidate_names.append(name)

        if bare_tid and not node_failed:
            cmd = (
                "docker ps -a --filter "
                + shlex.quote(f"name=sparkrun_{bare_tid}")
                + " --format '{{.Names}}'"
            )
            res = transport.run(node, cmd, timeout=timeout)
            if res.no_probe or res.returncode != 0:
                node_failed = True
            else:
                for line in res.stdout.splitlines():
                    name = line.strip()
                    if name and extract_task_id(name) == bare_tid:
                        candidate_names.append(name)

        if not recipe_label and not bare_tid:
            cmd = "docker ps -a --format '{{.Names}}'"
            res = transport.run(node, cmd, timeout=timeout)
            if res.no_probe or res.returncode != 0:
                node_failed = True
            else:
                for line in res.stdout.splitlines():
                    name = line.strip()
                    if name and is_arm_container(name):
                        candidate_names.append(name)

        if node_failed:
            unprobeable.append(node.node_id)
            continue

        for name in candidate_names:
            pair = (node.node_id, name)
            if pair not in seen:
                seen.add(pair)
                matches.append(pair)

    return matches, unprobeable


def find_recipe_containers(
    nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    transport: SSHTransport,
    *,
    recipe_ref: str,
    timeout: float = 15.0,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Find arm containers whose ``sparkrun.recipe`` label names ``recipe_ref``.

    Read-only.  Returns ``(matches, unprobeable_node_ids)``; an unreadable
    docker probe on a node lands in ``unprobeable`` so the caller fails closed.
    """
    matches: list[tuple[str, str]] = []
    unprobeable: list[str] = []
    cmd = "docker ps -a --format '{{.Names}} :: {{.Label \"sparkrun.recipe\"}}'"
    for node in nodes:
        res = transport.run(node, cmd, timeout=timeout)
        if res.no_probe or res.returncode != 0:
            unprobeable.append(node.node_id)
            continue
        for line in res.stdout.splitlines():
            name, _, label = line.partition(" :: ")
            name = name.strip()
            if name and is_arm_container(name) and recipe_ref_matches(recipe_ref, label.strip()):
                matches.append((node.node_id, name))
    return matches, unprobeable


def inspect_remaining_containers(
    nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Read-only check across ALL ``nodes`` for any running container or any ``sparkrun_*`` container.

    Never stops or removes containers.  Returns ``(containers, unprobeable_node_ids)``
    so callers can verify nodes are genuinely clean before releasing an expired lease.
    """
    containers: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    unprobeable: list[str] = []

    for node in nodes:
        run_res = transport.run(node, "docker ps --format '{{.Names}}'", timeout=timeout)
        all_res = transport.run(node, "docker ps -a --format '{{.Names}}'", timeout=timeout)
        if run_res.no_probe or run_res.returncode != 0 or all_res.no_probe or all_res.returncode != 0:
            unprobeable.append(node.node_id)
            continue

        for raw in run_res.stdout.splitlines():
            name = raw.strip()
            if name:
                pair = (node.node_id, name)
                if pair not in seen:
                    seen.add(pair)
                    containers.append(pair)
        for raw in all_res.stdout.splitlines():
            name = raw.strip()
            if name and is_arm_container(name):
                pair = (node.node_id, name)
                if pair not in seen:
                    seen.add(pair)
                    containers.append(pair)

    return containers, unprobeable


def build_setsid_launch_script(
    launch_cmd: str,
    remote_stage_dir: str,
    remote_outputs_dir: str,
) -> str:
    """Build a head-node shell script launching ``launch_cmd`` inside an isolated ``setsid`` process group."""
    stage_q = shlex.quote(remote_stage_dir)
    outputs_q = shlex.quote(remote_outputs_dir)
    cmd_q = shlex.quote(launch_cmd)
    inner_body = (
        'd="$1"; cmd="$2"\n'
        "pgid=$$\n"
        'boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
        'start=$(awk \'{sub(/^.*\\) /, ""); print $20}\' "/proc/$pgid/stat" 2>/dev/null || true)\n'
        'printf "%s\\n" "$pgid" > "$d/launch.pid"\n'
        'printf "%s\\n" "$pgid" > "$d/launch.pgid"\n'
        '[ -n "$boot" ] && printf "%s\\n" "$boot" > "$d/launch.boot"\n'
        '[ -n "$start" ] && printf "%s\\n" "$start" > "$d/launch.start"\n'
        'bash -c "$cmd" > "$d/launch.log" 2>&1\n'
        "rc=$?\n"
        'printf "%s\\n" "$rc" > "$d/launch.rc"\n'
        'exit "$rc"\n'
    )
    return (
        f"mkdir -p {stage_q} {outputs_q}\n"
        f"rm -f {stage_q}/launch.pid {stage_q}/launch.pgid "
        f"{stage_q}/launch.boot {stage_q}/launch.start {stage_q}/launch.rc\n"
        f"setsid bash -c {shlex.quote(inner_body)} _ {stage_q} {cmd_q} "
        "< /dev/null > /dev/null 2>&1 &\n"
        "i=0\n"
        'while [ "$i" -lt 40 ]; do\n'
        f'  [ -s {stage_q}/launch.pgid ] && break\n'
        f'  [ -f {stage_q}/launch.rc ] && break\n'
        "  sleep 0.05\n"
        "  i=$((i + 1))\n"
        "done\n"
        f'if [ -s {stage_q}/launch.pgid ]; then\n'
        f'  printf "PGID=%s\\n" "$(cat {stage_q}/launch.pgid)"\n'
        "  exit 0\n"
        "fi\n"
        'echo "failed to record launch.pgid" >&2\n'
        "exit 1\n"
    )


def build_stop_pgid_script(
    remote_dir: str,
    *,
    pgid_file: str = "launch.pgid",
    pid_fallback_file: str = "launch.pid",
    boot_file: str = "launch.boot",
    start_file: str = "launch.start",
    term_wait_steps: int = 25,
    kill_wait_steps: int = 15,
) -> str:
    """Build a POSIX shell script to TERM -> KILL an isolated process group and verify exit."""
    dir_q = shlex.quote(remote_dir)
    pgid_q = shlex.quote(pgid_file)
    pid_q = shlex.quote(pid_fallback_file)
    boot_q = shlex.quote(boot_file)
    start_q = shlex.quote(start_file)
    return (
        f"d={dir_q}\n"
        'if [ ! -d "$d" ]; then echo "STATE=no_stage_dir"; exit 0; fi\n'
        f'pgid=$(cat "$d"/{pgid_q} 2>/dev/null || cat "$d"/{pid_q} 2>/dev/null || true)\n'
        'case "$pgid" in ""|*[!0-9]*|0) echo "STATE=no_pid"; exit 0 ;; esac\n'
        'echo "PGID=$pgid"\n'
        f'saved_boot=$(cat "$d"/{boot_q} 2>/dev/null || true)\n'
        'cur_boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
        'if [ -n "$saved_boot" ] && [ -n "$cur_boot" ] && [ "$saved_boot" != "$cur_boot" ]; then\n'
        '  echo "STATE=boot_mismatch"\n'
        "  exit 0\n"
        "fi\n"
        f'saved_start=$(cat "$d"/{start_q} 2>/dev/null || true)\n'
        'if [ -n "$saved_start" ] && [ -r "/proc/$pgid/stat" ]; then\n'
        '  cur_start=$(awk \'{sub(/^.*\\) /, ""); print $20}\' "/proc/$pgid/stat" 2>/dev/null || true)\n'
        '  if [ -n "$cur_start" ] && [ "$cur_start" != "$saved_start" ]; then\n'
        '    echo "STATE=pid_reused"\n'
        "    exit 0\n"
        "  fi\n"
        "fi\n"
        'if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        '  echo "STATE=already_gone"\n'
        "  exit 0\n"
        "fi\n"
        'kill -TERM -"$pgid" 2>/dev/null || true\n'
        "i=0\n"
        f'while [ "$i" -lt {int(term_wait_steps)} ]; do\n'
        '  if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        '    echo "STATE=terminated"\n'
        "    exit 0\n"
        "  fi\n"
        "  sleep 0.2\n"
        "  i=$((i + 1))\n"
        "done\n"
        'kill -KILL -"$pgid" 2>/dev/null || true\n'
        "i=0\n"
        f'while [ "$i" -lt {int(kill_wait_steps)} ]; do\n'
        '  if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        '    echo "STATE=killed"\n'
        "    exit 0\n"
        "  fi\n"
        "  sleep 0.2\n"
        "  i=$((i + 1))\n"
        "done\n"
        'if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        '  echo "STATE=killed"\n'
        "  exit 0\n"
        "fi\n"
        'echo "STATE=alive"\n'
        "exit 1\n"
    )


def parse_launcher_stop_output(res: SSHResult) -> LauncherStopResult:
    """Parse stdout/exit of :func:`build_stop_pgid_script` fail-closed."""
    if res.no_probe:
        return LauncherStopResult(
            stopped=False,
            state="no_probe",
            detail=res.transport_error or "ssh no_probe stopping launcher",
        )
    state = ""
    pgid: int | None = None
    for raw in res.stdout.splitlines():
        line = raw.strip()
        if line.startswith("STATE="):
            state = line[len("STATE=") :].strip()
        elif line.startswith("PGID="):
            raw_pgid = line[len("PGID=") :].strip()
            if raw_pgid.isdigit():
                pgid = int(raw_pgid)
    ok_states = {
        "already_gone",
        "terminated",
        "killed",
        "no_pid",
        "no_stage_dir",
        "boot_mismatch",
        "pid_reused",
    }
    if state in ok_states and res.returncode == 0:
        return LauncherStopResult(stopped=True, state=state, pgid=pgid)
    if state == "alive":
        return LauncherStopResult(
            stopped=False,
            state="alive",
            pgid=pgid,
            detail=f"launcher process group {pgid} survived TERM and KILL",
        )
    detail = (res.stderr or res.stdout).strip()[:200] or f"rc={res.returncode}"
    return LauncherStopResult(
        stopped=False,
        state=state or "unverified",
        pgid=pgid,
        detail=f"launcher stop unverified (state={state or 'missing'}): {detail}",
    )


def stop_detached_launcher(
    remote_stage_dir: str,
    transport: SSHTransport,
    *,
    term_wait_steps: int = 25,
    kill_wait_steps: int = 15,
    timeout: float = 25.0,
) -> LauncherStopResult:
    """Terminate a detached ``setsid`` launcher process group on head ``.30`` and verify exit."""
    script = build_stop_pgid_script(
        remote_stage_dir,
        term_wait_steps=term_wait_steps,
        kill_wait_steps=kill_wait_steps,
    )
    res = transport.run_head(script, timeout=timeout)
    return parse_launcher_stop_output(res)


def stop_sparkrun_task(
    task_id: str,
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 120.0,
) -> SSHResult:
    """Issue ``sparkrun stop <bare-task-id>`` on head ``.30`` with pinned ``HOME``."""
    bare_tid = normalize_bare_task_id(task_id)
    env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
    cmd = f"{env_prefix}; {shlex.quote(sparkrun_bin)} stop {shlex.quote(bare_tid)}"
    return transport.run_head(cmd, timeout=timeout)


def _sparkrun_status_json(
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 30.0,
) -> tuple[dict[str, Any] | None, str]:
    """Fetch ``sparkrun status --json`` from the head; ``(payload, error_detail)``."""
    cluster = transport.fleet_config.cluster.name
    env_prefix = pinned_sparkrun_env_prefix(transport.fleet_config)
    cmd = (
        f"{env_prefix}; {shlex.quote(sparkrun_bin)} status --json "
        f"--cluster {shlex.quote(cluster)}"
    )
    res = transport.run_head(cmd, timeout=timeout)
    if res.no_probe or res.returncode != 0:
        detail = res.transport_error or (res.stderr or res.stdout).strip()[:200]
        return None, f"rc={res.returncode}: {detail}"
    try:
        payload = json.loads(res.stdout)
    except ValueError as exc:
        return None, f"unparseable status json: {exc}"
    if not isinstance(payload, dict):
        return None, "status json is not an object"
    return payload, ""


def probe_sparkrun_task_present(
    task_id: str,
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 30.0,
) -> TaskStatusProbe:
    """Ask ``sparkrun status --json`` on head ``.30`` whether the bare task still exists.

    The sanctioned task probe: its answer is authoritative for task bookkeeping
    (a stale task row with no container), while container survivors are named by
    :func:`find_arm_containers`.  An unreadable answer is ``ok=False`` so the
    caller falls back to the docker name probe instead of guessing.
    """
    bare_tid = normalize_bare_task_id(task_id)
    payload, detail = _sparkrun_status_json(
        transport, sparkrun_bin=sparkrun_bin, timeout=timeout
    )
    if payload is None:
        return TaskStatusProbe(False, False, detail)
    ids = {str(cid) for cid in (payload.get("groups") or {})}
    for entry in payload.get("solo_entries") or []:
        if isinstance(entry, dict):
            ids.add(str(entry.get("workload_id") or ""))
    bare_ids = {i.removeprefix("sparkrun_") for i in ids if i}
    return TaskStatusProbe(True, bare_tid in bare_ids, "")


def probe_sparkrun_recipe_present(
    recipe_ref: str,
    transport: SSHTransport,
    *,
    sparkrun_bin: str = "sparkrun",
    timeout: float = 30.0,
) -> RecipeStatusProbe:
    """Ask ``sparkrun status --json`` on head ``.30`` whether a recipe still has a job.

    Matches the ``meta.recipe`` of every group and solo entry with
    :func:`recipe_ref_matches`; the first match's workload id is returned so the
    refusal can name the task that is still running.
    """
    payload, detail = _sparkrun_status_json(
        transport, sparkrun_bin=sparkrun_bin, timeout=timeout
    )
    if payload is None:
        return RecipeStatusProbe(False, detail=detail)
    for entry in payload.get("solo_entries") or []:
        if isinstance(entry, dict) and _status_recipe_matches(recipe_ref, entry.get("meta")):
            return RecipeStatusProbe(
                True, workload_id=str(entry.get("workload_id") or ""), detail=""
            )
    for workload_id, group in (payload.get("groups") or {}).items():
        if isinstance(group, dict) and _status_recipe_matches(recipe_ref, group.get("meta")):
            return RecipeStatusProbe(True, workload_id=str(workload_id))
    return RecipeStatusProbe(True)


def _status_recipe_matches(recipe_ref: str, meta: Any) -> bool:
    recipe = str(meta.get("recipe") or "") if isinstance(meta, dict) else ""
    return bool(recipe) and recipe_ref_matches(recipe_ref, recipe)


def probe_dir_holders(
    remote_dir: str,
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> list[str] | None:
    """Head-side processes whose cwd is ``remote_dir``; ``None`` when unprobeable.

    shortcut: cwd only, same-user only; upgrade to open-fd scanning if a
    launcher ever escapes its verified process group.
    """
    d = shlex.quote(remote_dir)
    script = (
        f"DIR={d}\n"
        'for p in /proc/[0-9]*; do\n'
        '  c=$(readlink "$p/cwd" 2>/dev/null) || continue\n'
        '  case "$c" in "$DIR"|"$DIR"/*|"$DIR "*) printf "HOLDER %s %s\\n" "${p##*/}" "$c" ;; esac\n'
        "done\n"
        "echo '__DIR_PROBE_DONE__'\n"
    )
    res = transport.run_head(script, timeout=timeout)
    if res.no_probe or res.returncode != 0 or "__DIR_PROBE_DONE__" not in res.stdout:
        return None
    return [
        line.strip()[len("HOLDER ") :]
        for line in res.stdout.splitlines()
        if line.strip().startswith("HOLDER ")
    ]


def reap_and_verify(
    nodes: list[NodeConfig] | tuple[NodeConfig, ...],
    transport: SSHTransport,
    *,
    recipe_label: str | None = None,
    task_id: str | None = None,
    sparkrun_bin: str = "sparkrun",
    reconcile_claims: bool = True,
    port: int | None = None,
    attempts: int = 3,
    retry_delay_s: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout: float = 30.0,
) -> ReapResult:
    """Stop, reap by exact name across ALL ranks, and verify zero survivors.

    Strictly requires ``recipe_label`` or ``task_id`` so an unscoped call can
    NEVER touch foreign or operator containers.  Never uses list expansion
    (``docker rm -f $(docker ps -aq)``), ``xargs``, or ``docker container prune``.
    Removal is always by the exact container name.  The survivors / port probe
    is re-asserted ``attempts`` times (bounded, ``retry_delay_s`` apart) before
    the result is declared dirty.  ``ReapResult.clean`` is True ONLY when zero
    matching containers survive, every target node was verified, and — when
    ``port`` is given — no holder listens on it.
    """
    clean_label = (recipe_label or "").strip() or None
    clean_tid = normalize_bare_task_id(task_id) if task_id else None
    if clean_label is None and clean_tid is None:
        raise ValueError(
            "reap_and_verify requires recipe_label or task_id; refusing unscoped reap"
        )

    node_map = {n.node_id: n for n in nodes}
    found, _unprobeable_before = find_arm_containers(
        nodes,
        transport,
        recipe_label=clean_label,
        task_id=clean_tid,
        timeout=timeout,
    )

    claim_res: ClaimReconciliationResult | None = None
    if reconcile_claims:
        claim_res = reconcile_dead_claims(
            transport,
            target_hosts=[n.host for n in nodes],
            sparkrun_bin=sparkrun_bin,
            timeout=timeout,
        )

    tasks_to_stop: set[str] = set()
    if clean_tid:
        tasks_to_stop.add(clean_tid)
    for _, name in found:
        extracted = extract_task_id(name)
        if extracted:
            tasks_to_stop.add(extracted)

    stopped_tasks: list[str] = []
    stop_results: list[StopTaskResult] = []
    for tid in sorted(tasks_to_stop):
        stop_res = stop_sparkrun_task(tid, transport, sparkrun_bin=sparkrun_bin)
        detail = (
            stop_res.transport_error
            or (stop_res.stderr or stop_res.stdout).strip()[:300]
        )
        stop_results.append(
            StopTaskResult(
                task_id=tid,
                ok=stop_res.ok,
                returncode=stop_res.returncode,
                no_probe=stop_res.no_probe,
                detail=detail,
            )
        )
        if stop_res.ok:
            stopped_tasks.append(tid)

    # Re-assert across ALL ranks, removing only exact surviving names, bounded.
    # A dirty probe re-asserts (never one sample): docker rm -f is synchronous,
    # but a container in removal or a leftover task row needs the second look.
    removed: list[tuple[str, str]] = []
    survivors: list[tuple[str, str]] = []
    unprobeable_after: list[str] = []
    task_status: TaskStatusProbe | None = None
    rounds = max(1, int(attempts))
    attempt = 0
    for attempt in range(1, rounds + 1):
        survivors, unprobeable_after = find_arm_containers(
            nodes,
            transport,
            recipe_label=clean_label,
            task_id=clean_tid,
            timeout=timeout,
        )
        task_status = (
            probe_sparkrun_task_present(clean_tid, transport, sparkrun_bin=sparkrun_bin)
            if clean_tid
            else None
        )
        if not survivors and not unprobeable_after:
            break
        for node_id, container_name in survivors:
            if not is_arm_container(container_name):
                continue
            rm_res = transport.run(
                node_map[node_id],
                f"docker rm -f {shlex.quote(container_name)}",
                timeout=timeout,
            )
            if rm_res.ok:
                removed.append((node_id, container_name))
        if attempt < rounds:
            sleep_fn(retry_delay_s)

    port_conflicts = (
        tuple(check_port_conflicts(nodes, port, transport, timeout=timeout))
        if port is not None
        else ()
    )
    return ReapResult(
        found=tuple(found),
        stopped_tasks=tuple(stopped_tasks),
        removed=tuple(removed),
        survivors=tuple(survivors),
        unprobeable_nodes=tuple(unprobeable_after),
        claim_reconciliation=claim_res,
        stop_results=tuple(stop_results),
        task_id=clean_tid or "",
        port_conflicts=port_conflicts,
        task_status=task_status,
        attempts=attempt,
    )
