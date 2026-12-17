"""Deterministic Python arm executor replacing legacy ``tools/run-arm.sh``.

Zero head-side repo sync dependency: head ``.30`` is never assumed to hold
an up-to-date repository checkout.  Before each boot, this
module streams a self-contained per-run bundle (recipe YAML, adjacent lane-local
``mods/``, staged local overrides for unmerged shared ``mods/``, and optional
benchmark profile YAML) to ``<remote_stage_dir>/<run-id>/`` on head ``.30`` via
tar-over-SSH, launches ``sparkrun run`` by explicit staged file path under
``--cluster <cluster>``, drives the native boot watchdog with per-rank Docker
exit/OOM capture, harvests logs and outputs back to the workstation, and
guarantees all-rank teardown, survivor verification, and remote stage cleanup in
``try/finally``.
"""

from __future__ import annotations

import json
import logging
import re
import shlex
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import logwire
from .logs import tail_capped
from .config import FleetConfig, NodeConfig
from .fleet import (
    CONTAINER_NAME_RE,
    RECIPE_LABEL,
    ClaimReconciliationResult,
    DaemonStatusResult,
    LauncherStopResult,
    ModelCacheInspectResult,
    PortConflict,
    ReapResult,
    SnapshotCheckResult,
    build_setsid_launch_script,
    build_stop_pgid_script,
    check_beegfs_snapshot,
    check_fleet_daemons,
    check_model_cache_inspect,
    check_port_conflicts,
    extract_task_id,
    pinned_sparkrun_env_prefix,
    probe_dir_holders,
    reap_and_verify,
    reconcile_dead_claims,
    stop_detached_launcher,
    stop_sparkrun_task,
)
from .guardrails import GuardrailError, GuardrailProof, prove_waiver
from .leases import LeaseManager, StaleLeaseReapReport, is_memory_risky_shape
from .models import AutofactoryError, utc_now_iso
from .benchmarks.receipts import write_receipt_json
from .registrysync import ensure_current, head_target
from .ssh import (
    SSHTransport,
    remote_shell_path,
    validate_remote_stage_path,
)
from .watchdog import (
    BootWatchdog,
    HttpRequester,
    RankTarget,
    WatchdogArmError,
    WatchdogResult,
    decide_verdict,
    default_http_call,
    endpoint_reachable,
    harvest_serve_logs,
    probe_earlyoom_syslog,
    probe_rank_serve,
    should_stop,
)

logger = logging.getLogger(__name__)

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SCOPED_MOD_RE = re.compile(r"^@([A-Za-z0-9._-]+)/(?:mods/)?([A-Za-z0-9._-]+)$")
_FORBIDDEN_HEAD_TOKENS = ("sparkrun-recipe-registry",)
_PLACEMENT_REFUSAL_RE = re.compile(
    r"insufficient free capacity|only placed \d+ of \d+ ranks|GPU has an existing allocation"
)


class ExecutionError(AutofactoryError):
    """Base exception for arm staging, preflight, launch, or teardown faults."""


class StagingError(ExecutionError):
    """Raised when building, validating, or uploading a per-run bundle fails."""


class PreflightError(ExecutionError):
    """Raised on an invalid preflight invocation."""


@dataclass(frozen=True)
class RecipeMeta:
    """Minimal recipe metadata parsed with stdlib only (no PyYAML)."""

    model: str = ""
    model_revision: str = ""
    runtime: str = ""
    port: int = 8000
    parallel: int | None = None  # launch slot grant: llama.cpp `parallel`
    min_nodes: int = 1
    max_num_seqs: int | None = None
    mods: tuple[str, ...] = ()
    served_model_name: str = ""
    steered_model_name: str = ""
    command: str = ""
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class StagedBundle:
    """Metadata describing a per-run bundle staged on head ``.30``."""

    run_id: str
    remote_stage_dir: str
    remote_recipe_path: str
    remote_profile_path: str
    remote_outputs_dir: str
    rewritten_shared_mods: tuple[str, ...]
    uses_merged_shared_mods: bool
    recipe_meta: RecipeMeta
    staged_relpaths: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreflightResult:
    """Structured verdict of all pre-launch hardware and cluster safety checks."""

    ok: bool
    status: str  # "ok" | "daemon_down" | "daemon_unreadable" | "claim_busy" | "claim_error" | "port_conflict" | "slots_insufficient" | "cache_unhealthy" | "guardrail_failed"
    detail: str = ""
    daemons: tuple[DaemonStatusResult, ...] = ()
    claims: ClaimReconciliationResult | None = None
    port_conflicts: tuple[PortConflict, ...] = ()
    snapshots: tuple[SnapshotCheckResult, ...] = ()
    cache_inspect: ModelCacheInspectResult | None = None
    guardrail_proofs: tuple[GuardrailProof, ...] = ()


@dataclass(frozen=True)
class ReadyContext:
    """Live serving context passed to benchmark runners once watchdog reaches healthy."""

    run_id: str
    endpoint: str
    task_id: str
    bundle: StagedBundle
    target_nodes: tuple[NodeConfig, ...]
    rank_containers: tuple[RankTarget, ...]
    local_receipt_dir: Path
    # The live SSH transport the watchdog used, so a callback can probe every
    # rank (e.g. per-rank /proc/meminfo) while the serve is still up.
    transport: SSHTransport | None = None


def _post_json(url: str, body: dict[str, Any], *, timeout: float = 3.0) -> dict[str, Any]:
    raw = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url, data=raw, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


class LogSubscription:
    """Subscribes to a logging-daemon channel; never stops a task itself."""

    def __init__(
        self,
        logs_url: str,
        body: dict[str, Any],
        *,
        max_create_attempts: int = 3,
        wait_fn: Callable[[float], bool] | None = None,
    ) -> None:
        self.logs_url = logs_url.rstrip("/")
        self.body = dict(body)
        self.failure = ""
        self._max_create_attempts = max(1, max_create_attempts)
        self._wait = wait_fn
        self.fatal = threading.Event()
        self.fatal_line = ""
        self.fatal_source = ""
        self.job_failed = False
        self.job_fatal_line = ""
        self.job_fatal_source = ""
        self.on_fatal: Callable[[str, str], None] | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._channel = ""
        self._key = ""

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name=f"log-sub-{self.body.get('run_id', 'x')}", daemon=True
        )
        self._thread.start()

    def mark_ready(self) -> None:
        self._ready.set()

    def attach(self, job_id: str) -> None:
        if self._stop.is_set():
            return
        payload = dict(self.body)
        payload["job_id"] = job_id
        try:
            _post_json(self.logs_url + "/channels", payload)
        except Exception:  # noqa: BLE001 - attach is best effort
            logger.debug("log channel attach failed", exc_info=True)

    def stop(self) -> None:
        self._stop.set()
        self._revoke()

    def _revoke(self) -> None:
        """Best-effort channel delete so a finished run holds no logging-daemon slot."""
        channel, key = self._channel, self._key
        if not channel or not key:
            return
        self._channel = ""
        self._key = ""
        request = urllib.request.Request(
            f"{self.logs_url}/channels/{channel}",
            method="DELETE",
            headers={"Authorization": f"Bearer {key}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=3.0):
                pass
        except Exception:  # noqa: BLE001 - the daemon's GC reaps it later
            logger.debug("log channel revoke failed", exc_info=True)

    def _note(self, line: str, source: str) -> None:
        if not line:
            return
        self.fatal_line = line
        self.fatal_source = source
        self.fatal.set()
        if self._ready.is_set() and self.on_fatal is not None and not self.job_failed:
            confirmed = False
            try:
                confirmed = bool(self.on_fatal(line, source))
            except Exception:  # noqa: BLE001 - fail-fast must never break the subscriber
                logger.exception("log fail-fast callback failed")
            if confirmed:
                self.job_failed = True
                self.job_fatal_line = line
                self.job_fatal_source = source

    def _run(self) -> None:
        try:
            self._follow()
        finally:
            self._revoke()

    def _follow(self) -> None:
        wait = self._wait or self._stop.wait
        backoff = 1.0
        create_failures = 0
        while not self._stop.is_set():
            created = False
            error: Exception | None = None
            try:
                try:
                    info = _post_json(self.logs_url + "/channels", self.body)
                except urllib.error.HTTPError as exc:
                    body = exc.read(500).decode("utf-8", errors="replace")
                    message = f"HTTP {exc.code} {body.strip()}".strip()
                    self.failure = message
                    logger.warning("log channel create failed: %s", message)
                    # A 4xx other than 429 is permanent: the daemon will reject the
                    # same request for the run's whole life, so stop retrying and
                    # leave the failure to the stage run row.
                    if 400 <= exc.code < 500 and exc.code != 429:
                        return
                    raise RuntimeError(message) from exc
                created = True
                # A transient daemon hiccup that later recovers is not a missing
                # log; only a run that never got a channel records one.
                create_failures = 0
                self.failure = ""
                self._channel = str(info.get("channel") or "")
                url = str(info.get("ws_url") or "")
                key = str(info.get("key") or "")
                self._key = key
                if not url or not key:
                    raise RuntimeError("log channel response missing ws_url/key")
                with logwire.WSClient(url, key=key, timeout=30.0) as client:
                    try:
                        for message in client.messages(timeout=30.0):
                            if self._stop.is_set():
                                return
                            kind = message.get("type")
                            if kind == "state" and message.get("state") == "fatal":
                                self._note(
                                    str(message.get("line") or ""),
                                    str(message.get("src") or "job"),
                                )
                            elif kind == "end":
                                return
                    except TimeoutError:
                        pass
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - daemon down/restarted: retry with backoff
                error = exc
                if self._stop.is_set():
                    return
                logger.debug("log subscription reconnect", exc_info=True)
            if not created:
                # A channel that cannot be created never will be for this run:
                # give up after a few attempts instead of warning every backoff
                # tick for the whole boot. The run itself proceeds unlogged.
                create_failures += 1
                if not self.failure:
                    self.failure = str(error) or type(error).__name__
                if create_failures >= self._max_create_attempts:
                    logger.warning(
                        "log channel create abandoned after %d attempts; run continues without live logs: %s",
                        create_failures,
                        self.failure,
                    )
                    return
            if wait(backoff):
                return
            backoff = min(10.0, backoff * 2.0)


@dataclass(frozen=True)
class ExecutionRequest:
    """Parameters governing a single deterministic arm boot and optional benchmark callback."""

    run_id: str
    repo_dir: Path
    recipe_rel_path: str
    target_nodes: tuple[NodeConfig, ...]
    local_receipt_dir: Path
    profile_rel_path: str = ""
    unmerged_shared_mods: tuple[str, ...] = ()
    sparkrun_opts: tuple[str, ...] = ()
    serving_port: int | None = None
    min_parallel_slots: int | None = None
    require_complete_manifest: bool = False
    memory_risky: bool = False
    window_name: str = ""
    waive_excluded_nodes: tuple[str, ...] = ()
    require_inference: bool = False
    api_key_file: str = ""
    appear_timeout_s: float = 900.0
    appear_poll_s: float = 5.0
    ready_timeout_s: float = 2250.0
    stall_s: float = 600.0
    dead_grace_s: float = 120.0
    watchdog_interval_s: float = 10.0
    registry_name: str = "littlecedar"
    lease_id: str = ""
    on_launch_recorded: Callable[[dict[str, Any]], None] | None = None
    on_ready: Callable[[ReadyContext], Any] | None = None
    on_teardown: Callable[[], None] | None = None
    logs_url: str = ""


@dataclass(frozen=True)
class ExecutionResult:
    """Complete outcome of one arm execution including teardown verification."""

    run_id: str
    status: str  # "healthy" | "preflight_failed" | "claim_busy" | "placement_refused" | "boot_failed" | "appear_timeout" | "watchdog_failed" | "job_died" | "callback_error"
    detail: str = ""
    bundle: StagedBundle | None = None
    preflight: PreflightResult | None = None
    task_id: str = ""
    endpoint: str = ""
    watchdog: WatchdogResult | None = None
    oom_verdict: str = "unknown"  # "clean" | "earlyoom-terminated" | "cgroup-oom" | "unknown"
    oom_note: str = ""  # why ``unknown`` was reached (executor attribution note)
    reap_result: ReapResult | None = None
    teardown_clean: bool = False
    stage_cleaned: bool = False
    launcher_stopped: bool = True
    launcher_stop: LauncherStopResult | None = None
    callback_result: Any = None
    harvested_files: tuple[str, ...] = ()
    harvest_errors: tuple[str, ...] = ()
    teardown_errors: tuple[str, ...] = ()
    fatal_line: str = ""
    fatal_source: str = ""
    log_channel_error: str = ""

    def teardown_record(self) -> dict[str, Any]:
        """The before/after teardown evidence a stage run writes into ``output``."""
        if self.reap_result is not None:
            return self.reap_result.to_dict()
        return {"clean": self.teardown_clean, "task_id": self.task_id}


@dataclass(frozen=True)
class StartupReconcileReport:
    """Outcome of crash-recovery reconciliation run at daemon startup."""

    claims: ClaimReconciliationResult
    stale_leases: StaleLeaseReapReport | None
    swept_stage_dirs: tuple[str, ...]
    kept_stage_dirs: tuple[str, ...]
    stage_sweep_error: str = ""


def assert_no_head_repo_reference(command_or_path: str) -> None:
    """Refuse any remote command or path pointing at a synced head repo or registry ref."""
    for token in _FORBIDDEN_HEAD_TOKENS:
        if token in command_or_path:
            raise StagingError(
                f"refusing remote command/path referencing forbidden head repo {token!r}: "
                f"{command_or_path!r}"
            )


def _strip_yaml_comment(raw: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(raw):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1].isspace():
                return raw[:idx].rstrip()
    return raw.rstrip()


def _unquote_yaml_scalar(value: str) -> str:
    v = _strip_yaml_comment(value).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
        return v[1:-1].strip()
    return v


def parse_recipe_meta(yaml_text: str) -> RecipeMeta:
    """Extract key metadata from a v2 sparkrun recipe YAML using stdlib only."""
    model = ""
    model_revision = ""
    runtime = ""
    port = 8000
    parallel: int | None = None
    min_nodes = 1
    max_num_seqs: int | None = None
    mods: list[str] = []
    served_model_name = ""
    steered_model_name = ""
    command = ""
    env: dict[str, str] = {}
    env_pending = ""
    env_indent = 0
    _BLOCK = {"", ">", ">-", "|", "|-", ">+", "|+"}

    section: str | None = None
    for raw_line in yaml_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            section = None
            env_pending = ""
            key, sep, rest = stripped.partition(":")
            if not sep:
                continue
            k = key.strip()
            val = _unquote_yaml_scalar(rest)
            if k == "model":
                model = val
            elif k == "model_revision":
                model_revision = val
            elif k == "runtime":
                runtime = val
            elif k == "port" and val.isdigit():
                port = int(val)
            elif k == "min_nodes" and val.isdigit():
                min_nodes = max(1, int(val))
            elif k in {"defaults", "mods"}:
                section = k
                if k == "mods" and val.startswith("[") and val.endswith("]"):
                    for part in val[1:-1].split(","):
                        item = _unquote_yaml_scalar(part)
                        if item:
                            mods.append(item)
            elif k == "env":
                section = "env"
                env_indent = 0
            elif k == "command":
                section = "command"
                if val not in _BLOCK:
                    command = val
            continue

        # `command: >` and `KEY: >-` are folded into one space-joined line: the
        # argv check compares what sparkrun would pass, not the YAML layout.
        if section == "command":
            command = f"{command} {stripped}".strip()
            continue
        if section == "env":
            key, sep, rest = stripped.partition(":")
            if sep and (env_indent == 0 or indent <= env_indent):
                env_indent = indent
                k = key.strip()
                val = _unquote_yaml_scalar(rest)
                if val in _BLOCK:
                    env_pending = k
                    env.setdefault(k, "")
                else:
                    env_pending = ""
                    env[k] = val
            elif env_pending:
                env[env_pending] = f"{env[env_pending]} {stripped}".strip()
            continue

        if section == "defaults":
            key, sep, rest = stripped.partition(":")
            if not sep:
                continue
            k = key.strip()
            val = _unquote_yaml_scalar(rest)
            if k == "port" and val.isdigit():
                port = int(val)
            elif k == "served_model_name":
                served_model_name = val
            elif k in {"steered_model_name", "weightless_model_name"}:
                steered_model_name = val
            elif k == "parallel" and val.isdigit():
                # llama.cpp grants slots with `parallel`; vLLM's `max_num_seqs`
                # is a serving cap recorded separately, not a launch grant.
                parallel = int(val)
            elif k == "max_num_seqs" and val.isdigit():
                max_num_seqs = int(val)
        elif section == "mods":
            if stripped.startswith("- "):
                entry = _unquote_yaml_scalar(stripped[2:])
                if entry.startswith("name:"):
                    entry = _unquote_yaml_scalar(entry[len("name:") :])
                if entry:
                    mods.append(entry)
            elif stripped.startswith("name:"):
                entry = _unquote_yaml_scalar(stripped[len("name:") :])
                if entry:
                    mods.append(entry)

    if not steered_model_name:
        steered_model_name = env.get("WEIGHTLESS_STEER_MODEL", "")

    return RecipeMeta(
        model=model,
        model_revision=model_revision,
        runtime=runtime,
        port=port,
        parallel=parallel,
        min_nodes=min_nodes,
        max_num_seqs=max_num_seqs,
        mods=tuple(mods),
        served_model_name=served_model_name,
        steered_model_name=steered_model_name,
        command=command,
        env=tuple(env.items()),
    )


def rendered_argv(meta: RecipeMeta) -> dict[str, Any]:
    """The container command and env the recipe declares, its placeholders resolved."""
    values = {
        "model": meta.model,
        "model_revision": meta.model_revision,
        "served_model_name": meta.served_model_name,
        "port": str(meta.port),
    }
    command = meta.command
    for key, value in values.items():
        command = command.replace("{" + key + "}", value)
    return {"command": command, "env": dict(meta.env)}


def apply_launch_overrides(
    argv: dict[str, Any], sparkrun_opts: tuple[str, ...]
) -> dict[str, Any]:
    """The argv a run actually launches: the recipe render plus ``-o`` overrides."""
    launched = {
        "command": str(argv.get("command") or ""),
        "env": dict(argv.get("env") or {}),
    }
    for index, token in enumerate(sparkrun_opts):
        candidate = ""
        if token in {"-o", "--option"} and index + 1 < len(sparkrun_opts):
            candidate = sparkrun_opts[index + 1]
        elif token.startswith("env.") or token.startswith("port="):
            candidate = token
        key, sep, value = candidate.partition("=")
        if not sep:
            continue
        if key.startswith("env."):
            launched["env"][key[len("env.") :]] = value
        elif key == "port":
            launched["command"] = re.sub(r"--port \S+", f"--port {value}", launched["command"])
    return launched


def argv_differences(launched: dict[str, Any], declared: dict[str, Any]) -> list[str]:
    """Keys whose launched value differs from the recipe's declaration."""
    launched_env = launched.get("env") or {}
    declared_env = declared.get("env") or {}
    out = [
        f"env.{key}"
        for key in sorted(set(launched_env) | set(declared_env))
        if launched_env.get(key) != declared_env.get(key)
    ]
    if str(launched.get("command") or "") != str(declared.get("command") or ""):
        out.append("command")
    return out


def argv_disagreement(launched: dict[str, Any], declared: dict[str, Any]) -> str:
    """Why a rendered argv names a flag the recipe does not declare; ``""`` when it agrees."""
    declared_env = declared.get("env") or {}
    unknown = [
        key[len("env.") :]
        for key in argv_differences(launched, declared)
        if key.startswith("env.") and key[len("env.") :] not in declared_env
    ]
    if not unknown:
        return ""
    return f"rendered argv names env keys the recipe does not declare: {', '.join(unknown)}"


def rewrite_staged_recipe_shared_mods(
    yaml_text: str,
    override_mod_names: set[str],
    *,
    registry_name: str = "littlecedar",
) -> tuple[str, tuple[str, ...], bool]:
    """Rewrite unmerged ``@<registry>/mods/<name>`` refs to local ``mods/<name>`` in staged YAML.

    Returns ``(rewritten_yaml, rewritten_mod_names, uses_remaining_merged_shared_mods)``.
    The caller's workstation clone file is NEVER modified — only the in-memory
    staged copy uploaded to head ``.30`` is rewritten.
    """
    if not override_mod_names and f"@{registry_name}/" not in yaml_text:
        return yaml_text, (), False

    rewritten_mods: list[str] = []
    remaining_merged = False
    out_lines: list[str] = []
    in_mods = False

    for raw_line in yaml_text.splitlines(keepends=True):
        stripped = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        if stripped and not stripped.startswith("#"):
            if indent == 0:
                in_mods = stripped.startswith("mods:")
                if in_mods and "[" in stripped and "]" in stripped:
                    line = raw_line
                    for mod_name in sorted(override_mod_names):
                        scoped_full = f"@{registry_name}/mods/{mod_name}"
                        scoped_short = f"@{registry_name}/{mod_name}"
                        if scoped_full in line:
                            line = line.replace(scoped_full, f"mods/{mod_name}")
                            rewritten_mods.append(mod_name)
                        elif scoped_short in line:
                            line = line.replace(scoped_short, f"mods/{mod_name}")
                            rewritten_mods.append(mod_name)
                    if f"@{registry_name}/" in _strip_yaml_comment(line):
                        remaining_merged = True
                    out_lines.append(line)
                    continue
            elif in_mods and stripped.startswith("- "):
                line = raw_line
                matched_override = False
                for mod_name in sorted(override_mod_names):
                    scoped_full = f"@{registry_name}/mods/{mod_name}"
                    scoped_short = f"@{registry_name}/{mod_name}"
                    if scoped_full in line:
                        line = line.replace(scoped_full, f"mods/{mod_name}", 1)
                        rewritten_mods.append(mod_name)
                        matched_override = True
                        break
                    if scoped_short in line:
                        line = line.replace(scoped_short, f"mods/{mod_name}", 1)
                        rewritten_mods.append(mod_name)
                        matched_override = True
                        break
                if not matched_override:
                    clean_entry = _unquote_yaml_scalar(stripped[2:])
                    if _SCOPED_MOD_RE.match(clean_entry):
                        remaining_merged = True
                out_lines.append(line)
                continue
        out_lines.append(raw_line)

    return "".join(out_lines), tuple(dict.fromkeys(rewritten_mods)), remaining_merged


def _parse_opt_override(sparkrun_opts: tuple[str, ...], key: str) -> str | None:
    for idx, token in enumerate(sparkrun_opts):
        if token in {"-o", "--option"} and idx + 1 < len(sparkrun_opts):
            cand = sparkrun_opts[idx + 1]
            if cand.startswith(f"{key}="):
                return cand.split("=", 1)[1].strip()
        elif token.startswith(f"{key}="):
            return token.split("=", 1)[1].strip()
    return None


def _collect_dir_entries(
    src_dir: Path,
    dest_prefix: str,
    entries: dict[str, bytes | tuple[bytes, int]],
) -> None:
    root = src_dir.resolve()
    for path in sorted(root.rglob("*")):
        if path.is_dir():
            continue
        if path.is_symlink():
            target = path.resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise StagingError(
                    f"refusing mod symlink escaping directory: {path} -> {target}"
                ) from exc
        rel = path.relative_to(root).as_posix()
        arcname = f"{dest_prefix.rstrip('/')}/{rel}"
        mode = path.stat().st_mode & 0o777
        entries[arcname] = (path.read_bytes(), mode)


def _exit_capture_script(capture_dir: str, max_seconds: int, recipe_label: str) -> str:
    """Self-contained per-rank Docker create/die/oom capture script under ``setsid``."""
    inner_body = (
        'CAP="$1"; MAX="$2"; LABEL="$3"\n'
        "pgid=$$\n"
        'boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
        'pstart=$(awk \'{sub(/^.*\\) /, ""); print $20}\' "/proc/$pgid/stat" 2>/dev/null || true)\n'
        'printf "%s\\n" "$pgid" > "$CAP/pid"\n'
        'printf "%s\\n" "$pgid" > "$CAP/pgid"\n'
        '[ -n "$boot" ] && printf "%s\\n" "$boot" > "$CAP/boot"\n'
        '[ -n "$pstart" ] && printf "%s\\n" "$pstart" > "$CAP/start"\n'
        'FIFO="$CAP.fifo"; rm -f "$FIFO"; mkfifo "$FIFO" || exit 1\n'
        'exec 3<> "$FIFO"\n'
        "FOLLOW=(); EV=\n"
        'cleanup() { [ -n "$EV" ] && kill "$EV" 2>/dev/null; for p in ${FOLLOW[@]+"${FOLLOW[@]}"}; do kill "$p" 2>/dev/null; done; rm -f "$FIFO"; }\n'
        "trap cleanup EXIT TERM INT HUP\n"
        "start=$SECONDS; created=0\n"
        "docker events --filter type=container --filter event=create --filter event=die --filter event=oom "
        '--filter "label=$LABEL" '
        '--format "{{.Action}} {{.Actor.ID}} {{.Actor.Attributes.name}} {{.Actor.Attributes.exitCode}}" '
        '< /dev/null > "$FIFO" 2> "$CAP/events.stream.err" &\n'
        "EV=$!\n"
        'while [ $((SECONDS - start)) -lt "$MAX" ]; do\n'
        '  kill -0 "$EV" 2>/dev/null || break\n'
        '  if read -r -t 5 act id name code <&3; then\n'
        '    [ -z "${act:-}" ] && continue\n'
        '    case "$act" in\n'
        "      create)\n"
        "        created=$((created + 1))\n"
        '        printf "# capture: create %s %s\\n" "$name" "$id" >> "$CAP/$name.log"\n'
        '        ( docker logs -f "$id" < /dev/null >> "$CAP/$name.log" 2>> "$CAP/$name.err" ) &\n'
        "        FOLLOW+=($!)\n"
        "        ;;\n"
        "      die)\n"
        '        [ "$code" = "<no value>" ] && code=unknown\n'
        '        printf "# capture: die exit=%s\\n" "$code" >> "$CAP/$name.die"\n'
        "        ;;\n"
        "      oom)\n"
        '        printf "# capture: oom %s %s\\n" "$id" "$name" >> "$CAP/$name.oom"\n'
        "        ;;\n"
        "    esac\n"
        "  fi\n"
        "done\n"
        '[ "$created" -eq 0 ] && printf "# capture: no container created carrying %s\\n" "$LABEL" > "$CAP/no-capture.txt"\n'
    )
    return (
        "set -u\n"
        f"CAP={shlex.quote(capture_dir)}\n"
        f"MAX={int(max_seconds)}\n"
        f"LABEL={shlex.quote(f'{RECIPE_LABEL}={recipe_label}')}\n"
        'mkdir -p "$CAP" || exit 1\n'
        f'setsid bash -c {shlex.quote(inner_body)} _ "$CAP" "$MAX" "$LABEL" '
        "< /dev/null > /dev/null 2>&1 &\n"
    )


def attribute_oom_verdict(
    *,
    watchdog_result: WatchdogResult | None,
    capture_root: Path,
    launch_log_text: str,
    produced_artifact: bool,
    earlyoom_detected: bool = False,
) -> tuple[str, str]:
    """Attribute ``oom_verdict`` and a note recording why ``unknown`` was reached."""
    if earlyoom_detected or (
        watchdog_result is not None and watchdog_result.oom_verdict == "earlyoom-terminated"
    ):
        note = "earlyoom termination evidence recorded on the boot"
        for line in launch_log_text.splitlines():
            if "earlyoom" in line.lower():
                note = f"earlyoom line: {line.strip()[:200]}"
                break
        return "earlyoom-terminated", note

    oom_hits: list[str] = []
    die_codes: set[int] = set()
    if capture_root.is_dir():
        for oom_file in capture_root.rglob("*.oom"):
            if oom_file.read_text(encoding="utf-8", errors="replace").strip():
                oom_hits.append(oom_file.name)
        for die_file in capture_root.rglob("*.die"):
            text = die_file.read_text(encoding="utf-8", errors="replace")
            for match in re.finditer(r"die exit=(\d+)", text):
                die_codes.add(int(match.group(1)))

    for match in re.finditer(r"exit status (\d+)", launch_log_text):
        die_codes.add(int(match.group(1)))

    if oom_hits and not produced_artifact:
        return "cgroup-oom", f"docker oom capture: {', '.join(sorted(oom_hits))}"
    if not produced_artifact:
        return "unknown", "boot produced no artifact, so OOM attribution is unavailable"
    if 137 in die_codes or 143 in die_codes:
        return "unknown", "rank exited 137/143 with an artifact; OOM vs external SIGKILL is ambiguous"
    return "clean", ""


def _failure_detail_with_launch_tail(detail: str, launch_log_text: str) -> str:
    """Append the launch-log tail to a failure detail so the final exception survives.

    The watchdog's mid-write ``tail`` poll can catch a traceback before its last
    frames are written; the harvested ``launch.log`` holds the complete log, so
    its capped tail is spliced in to guarantee the final exception is recorded.
    """
    tail = tail_capped(launch_log_text)
    if not tail or tail.strip() in detail:
        return detail
    return f"{detail}\n--- launch.log tail ---\n{tail}" if detail else tail


class ArmExecutor:
    """Deterministic Python arm executor with SSH bundle staging and guaranteed all-rank cleanup."""

    # A capability marker the support track checks before it asks on_ready to
    # probe every rank: older executors cannot hand the live transport over.
    supports_ready_transport = True

    def __init__(
        self,
        fleet_config: FleetConfig,
        transport: SSHTransport,
        *,
        sparkrun_bin: str = "sparkrun",
        lease_manager: LeaseManager | None = None,
        http_call: HttpRequester = default_http_call,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._fleet_config = fleet_config
        self._transport = transport
        self._sparkrun_bin = sparkrun_bin
        self._lease_manager = lease_manager
        self._http_call = http_call
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep_fn
        self._resolved_stage_base: str | None = None

    def _record_launch_meta(self, request: ExecutionRequest, meta: dict[str, Any]) -> None:
        if self._lease_manager is not None and request.lease_id.strip():
            self._lease_manager.record_launch(request.lease_id.strip(), meta)
        if request.on_launch_recorded is not None:
            request.on_launch_recorded(meta)

    def resolve_remote_stage_base(self) -> str:
        """Resolve ``cluster.remote_stage_dir`` into a verified absolute path on head ``.30``."""
        if self._resolved_stage_base is not None:
            return self._resolved_stage_base

        configured = validate_remote_stage_path(self._fleet_config.cluster.remote_stage_dir)
        assert_no_head_repo_reference(configured)

        if configured.startswith("/"):
            self._resolved_stage_base = configured
            return configured

        # Expand leading ~/ on head .30 once so staged recipe/profile paths are exact absolutes.
        suffix = configured[2:].lstrip("/")
        if self._fleet_config.cluster.sparkrun_home:
            home = self._fleet_config.cluster.sparkrun_home.rstrip("/")
        else:
            res = self._transport.run_head('printf "%s\\n" "$HOME"', timeout=15.0)
            if not res.ok or not res.stdout.strip().startswith("/"):
                raise StagingError(
                    f"cannot resolve head $HOME for remote_stage_dir {configured!r}: "
                    f"{res.transport_error or res.stderr.strip()}"
                )
            home = res.stdout.strip().splitlines()[0].rstrip("/")
        resolved = validate_remote_stage_path(f"{home}/{suffix}")
        assert_no_head_repo_reference(resolved)
        self._resolved_stage_base = resolved
        return resolved

    def stage_run_bundle(self, request: ExecutionRequest) -> StagedBundle:
        """Build and stream a self-contained per-run tar bundle to head ``.30``."""
        run_id = request.run_id.strip()
        if not _SAFE_RUN_ID_RE.match(run_id):
            raise StagingError(f"unsafe run_id for staging: {request.run_id!r}")

        repo_root = request.repo_dir.resolve()
        recipe_rel = request.recipe_rel_path.strip().lstrip("/")
        if not recipe_rel or ".." in PurePosixPath(recipe_rel).parts:
            raise StagingError(f"unsafe recipe_rel_path: {request.recipe_rel_path!r}")
        recipe_src = (repo_root / recipe_rel).resolve()
        try:
            recipe_src.relative_to(repo_root)
        except ValueError as exc:
            raise StagingError(f"recipe path escapes repo_dir: {recipe_src}") from exc
        if not recipe_src.is_file():
            raise StagingError(f"recipe file not found in workspace: {recipe_src}")

        original_yaml = recipe_src.read_text(encoding="utf-8")
        override_set = {m.strip() for m in request.unmerged_shared_mods if m.strip()}
        staged_yaml, rewritten_mods, uses_merged = rewrite_staged_recipe_shared_mods(
            original_yaml,
            override_set,
            registry_name=request.registry_name,
        )
        recipe_meta = parse_recipe_meta(original_yaml)

        recipe_posix = PurePosixPath(recipe_rel)
        recipe_parent_posix = recipe_posix.parent.as_posix()
        entries: dict[str, bytes | tuple[bytes, int]] = {
            recipe_posix.as_posix(): (staged_yaml.encode("utf-8"), 0o644)
        }

        # Include adjacent lane-local `mods/` directory so sparkrun Rule 2 resolves them locally.
        lane_mods_dir = recipe_src.parent / "mods"
        if lane_mods_dir.is_dir():
            dest_prefix = (
                f"{recipe_parent_posix}/mods"
                if recipe_parent_posix not in {"", "."}
                else "mods"
            )
            _collect_dir_entries(lane_mods_dir, dest_prefix, entries)

        # Include unmerged shared mods adjacent to the staged recipe so Rule 2 picks them up.
        for mod_name in rewritten_mods:
            shared_src = (repo_root / "mods" / mod_name).resolve()
            if not shared_src.is_dir() or not (shared_src / "run.sh").is_file():
                raise StagingError(
                    f"unmerged shared mod {mod_name!r} missing valid run.sh at {shared_src}"
                )
            dest_prefix = (
                f"{recipe_parent_posix}/mods/{mod_name}"
                if recipe_parent_posix not in {"", "."}
                else f"mods/{mod_name}"
            )
            _collect_dir_entries(shared_src, dest_prefix, entries)

        # Include benchmark profile if requested.
        remote_profile_rel = ""
        if request.profile_rel_path.strip():
            prof_rel = request.profile_rel_path.strip().lstrip("/")
            if ".." in PurePosixPath(prof_rel).parts:
                raise StagingError(f"unsafe profile_rel_path: {request.profile_rel_path!r}")
            prof_src = (repo_root / prof_rel).resolve()
            try:
                prof_src.relative_to(repo_root)
            except ValueError as exc:
                raise StagingError(f"profile path escapes repo_dir: {prof_src}") from exc
            if not prof_src.is_file():
                raise StagingError(f"benchmark profile not found: {prof_src}")
            remote_profile_rel = PurePosixPath(prof_rel).as_posix()
            entries[remote_profile_rel] = (prof_src.read_bytes(), 0o644)

        stage_base = self.resolve_remote_stage_base()
        remote_stage_dir = validate_remote_stage_path(f"{stage_base}/{run_id}")
        assert_no_head_repo_reference(remote_stage_dir)

        upload_res = self._transport.upload_bytes_tar(entries, remote_stage_dir)
        if not upload_res.ok:
            raise StagingError(
                f"failed to upload staged bundle to head:{remote_stage_dir}: "
                f"{upload_res.transport_error or upload_res.stderr.strip()}"
            )

        # Keep the head's registry clone current when already-merged shared mods
        # are referenced. One policy owns the clone: behind is fast-forwarded,
        # current is in_sync, and dirty or diverged refuses the staging so no
        # boot launches stale shared content.
        if uses_merged:
            target = head_target(
                self._fleet_config,
                request.registry_name,
                self._transport,
                sparkrun_bin=self._sparkrun_bin,
            )
            fact = ensure_current(target)
            if fact["outcome"] not in {"ok", "in_sync"}:
                try:
                    self._cleanup_remote_stage_dir(remote_stage_dir)
                except Exception:
                    pass
                raise StagingError(
                    f"registry clone {fact['path'] or request.registry_name} on head "
                    f"is not current: {fact['outcome']} {fact['detail']}".strip()
                )

        remote_recipe_path = f"{remote_stage_dir}/{recipe_posix.as_posix()}"
        remote_profile_path = (
            f"{remote_stage_dir}/{remote_profile_rel}" if remote_profile_rel else ""
        )
        remote_outputs_dir = f"{remote_stage_dir}/outputs"
        return StagedBundle(
            run_id=run_id,
            remote_stage_dir=remote_stage_dir,
            remote_recipe_path=remote_recipe_path,
            remote_profile_path=remote_profile_path,
            remote_outputs_dir=remote_outputs_dir,
            rewritten_shared_mods=rewritten_mods,
            uses_merged_shared_mods=uses_merged,
            recipe_meta=recipe_meta,
            staged_relpaths=tuple(sorted(entries.keys())),
        )

    def run_preflight(
        self,
        request: ExecutionRequest,
        bundle: StagedBundle,
    ) -> PreflightResult:
        """Execute all fail-closed hardware, daemon, claim, port, cache, and guardrail checks."""
        nodes = request.target_nodes
        if not nodes:
            raise PreflightError("target_nodes must be non-empty")

        # 1. Per-node sparkrun daemon status JSON with pinned remote $HOME.
        daemons = tuple(
            check_fleet_daemons(nodes, self._transport, sparkrun_bin=self._sparkrun_bin)
        )
        unreadable_d = [d for d in daemons if d.state == "unreadable"]
        if unreadable_d:
            return PreflightResult(
                ok=False,
                status="daemon_unreadable",
                detail="unreadable sparkrun daemon status on: "
                + ", ".join(f"{d.node_id} ({d.detail})" for d in unreadable_d),
                daemons=daemons,
            )
        down_d = [d for d in daemons if not d.ok]
        if down_d:
            return PreflightResult(
                ok=False,
                status="daemon_down",
                detail="sparkrun daemon not running/responsive on: "
                + ", ".join(f"{d.node_id} ({d.state})" for d in down_d),
                daemons=daemons,
            )

        # 2. Fail-closed dead-owner sparkrun execution claim reconciliation.
        claim_res = reconcile_dead_claims(
            self._transport,
            target_hosts=[n.host for n in nodes],
            sparkrun_bin=self._sparkrun_bin,
        )
        if claim_res.error:
            return PreflightResult(
                ok=False,
                status="claim_error",
                detail=claim_res.error,
                daemons=daemons,
                claims=claim_res,
            )
        if claim_res.blocked:
            desc = ", ".join(
                f"{c.owner}:{c.resource}({c.state})" for c in claim_res.blocking_claims
            )
            return PreflightResult(
                ok=False,
                status="claim_busy",
                detail=f"live/unreadable sparkrun claim blocks target host(s): {desc}",
                daemons=daemons,
                claims=claim_res,
            )

        # 3. Port & host-socket collision check (catches both containers and e.g. beegfs-mgmtd:8010).
        port_override = _parse_opt_override(request.sparkrun_opts, "port")
        if request.serving_port is not None:
            effective_port = request.serving_port
        elif port_override and port_override.isdigit():
            effective_port = int(port_override)
        else:
            effective_port = bundle.recipe_meta.port
        conflicts = tuple(check_port_conflicts(nodes, effective_port, self._transport))
        if conflicts:
            return PreflightResult(
                ok=False,
                status="port_conflict",
                detail="port conflict(s): "
                + "; ".join(
                    f"{c.node_id}:{c.port} {c.holder_kind} ({c.detail})" for c in conflicts
                ),
                daemons=daemons,
                claims=claim_res,
                port_conflicts=conflicts,
            )

        # 4. Slot-grant check (llama.cpp parallel before a C10 ladder).
        if request.min_parallel_slots is not None:
            opt_par = _parse_opt_override(request.sparkrun_opts, "parallel")
            effective_slots = (
                int(opt_par)
                if (opt_par and opt_par.isdigit())
                else bundle.recipe_meta.parallel
            )
            if effective_slots is not None and effective_slots < request.min_parallel_slots:
                return PreflightResult(
                    ok=False,
                    status="slots_insufficient",
                    detail=(
                        f"recipe grants parallel={effective_slots}, below required "
                        f"min_parallel_slots={request.min_parallel_slots}"
                    ),
                    daemons=daemons,
                    claims=claim_res,
                )

        # 5. BeeGFS mount/snapshot residency + `sparkrun model-cache inspect --json`.
        snapshots: list[SnapshotCheckResult] = []
        cache_inspect: ModelCacheInspectResult | None = None
        if bundle.recipe_meta.model:
            for node in nodes:
                snap = check_beegfs_snapshot(
                    node,
                    bundle.recipe_meta.model,
                    bundle.recipe_meta.model_revision,
                    self._transport,
                )
                snapshots.append(snap)
            bad_snaps = [s for s in snapshots if not s.ok]
            if bad_snaps:
                return PreflightResult(
                    ok=False,
                    status="cache_unhealthy",
                    detail="BeeGFS snapshot preflight failed: "
                    + "; ".join(f"{s.node_id} {s.status} ({s.detail})" for s in bad_snaps),
                    daemons=daemons,
                    claims=claim_res,
                    snapshots=tuple(snapshots),
                )

            cache_inspect = check_model_cache_inspect(
                bundle.recipe_meta.model,
                bundle.recipe_meta.model_revision,
                nodes,
                self._transport,
                sparkrun_bin=self._sparkrun_bin,
            )
            if cache_inspect.status in {"incomplete", "unavailable", "unreadable"} or (
                request.require_complete_manifest and cache_inspect.status != "complete"
            ):
                return PreflightResult(
                    ok=False,
                    status="cache_unhealthy",
                    detail=(
                        f"sparkrun model-cache inspect status={cache_inspect.status} "
                        f"(failures={cache_inspect.failure_count}, {cache_inspect.detail})"
                    ),
                    daemons=daemons,
                    claims=claim_res,
                    snapshots=tuple(snapshots),
                    cache_inspect=cache_inspect,
                )

        # 6. Memory-risky .30 exclusion & live guardrail proof check.
        proofs: list[GuardrailProof] = []
        if is_memory_risky_shape(len(nodes), memory_risky=request.memory_risky):
            waived_set = set(request.waive_excluded_nodes)
            for node in nodes:
                if not node.memory_risky_exclude:
                    continue
                if node.node_id not in waived_set:
                    return PreflightResult(
                        ok=False,
                        status="guardrail_failed",
                        detail=(
                            f"node {node.node_id} ({node.host}) is excluded for memory-risky "
                            f"shape (ranks={len(nodes)}, memory_risky={request.memory_risky}) "
                            "and has no explicit waiver"
                        ),
                        daemons=daemons,
                        claims=claim_res,
                        snapshots=tuple(snapshots),
                        cache_inspect=cache_inspect,
                    )
                try:
                    proof = prove_waiver(
                        node,
                        window_name=request.window_name,
                        transport=self._transport,
                    )
                except GuardrailError as exc:
                    return PreflightResult(
                        ok=False,
                        status="guardrail_failed",
                        detail=str(exc),
                        daemons=daemons,
                        claims=claim_res,
                        snapshots=tuple(snapshots),
                        cache_inspect=cache_inspect,
                    )
                proofs.append(proof)

        return PreflightResult(
            ok=True,
            status="ok",
            daemons=daemons,
            claims=claim_res,
            snapshots=tuple(snapshots),
            cache_inspect=cache_inspect,
            guardrail_proofs=tuple(proofs),
        )

    def _build_launch_command(
        self,
        bundle: StagedBundle,
        nodes: tuple[NodeConfig, ...],
        sparkrun_opts: tuple[str, ...],
    ) -> str:
        """Build the exact head-node ``sparkrun run`` command using the staged recipe path."""
        recipe_arg = bundle.remote_recipe_path
        if recipe_arg.startswith("@"):
            raise StagingError(
                f"refusing registry-qualified recipe ref {recipe_arg!r}; "
                "autofactory must launch by explicit staged file path"
            )
        assert_no_head_repo_reference(recipe_arg)
        hosts_csv = ",".join(n.host for n in nodes)
        argv = [
            shlex.quote(self._sparkrun_bin),
            "run",
            shlex.quote(recipe_arg),
            "--cluster",
            shlex.quote(self._fleet_config.cluster.name),
            "-H",
            shlex.quote(hosts_csv),
        ]
        for opt in sparkrun_opts:
            argv.append(shlex.quote(opt))
        env_prefix = pinned_sparkrun_env_prefix(self._fleet_config)
        launch_cmd = f"{env_prefix}; {' '.join(argv)}"
        assert_no_head_repo_reference(launch_cmd)
        return launch_cmd

    def _poll_launcher(self, remote_stage_dir: str) -> tuple[bool, int | None, str]:
        """Check whether the detached head launcher process group is alive, plus rc and tail."""
        stage_q = shlex.quote(remote_stage_dir)
        cmd = (
            f"d={stage_q}\n"
            'pgid=$(cat "$d/launch.pgid" 2>/dev/null || cat "$d/launch.pid" 2>/dev/null || true)\n'
            'alive=0\n'
            'case "$pgid" in ""|*[!0-9]*|0) pgid="" ;; esac\n'
            'if [ -n "$pgid" ]; then\n'
            '  saved_boot=$(cat "$d/launch.boot" 2>/dev/null || true)\n'
            '  cur_boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
            '  saved_start=$(cat "$d/launch.start" 2>/dev/null || true)\n'
            '  same=1\n'
            '  if [ -n "$saved_boot" ] && [ -n "$cur_boot" ] && [ "$saved_boot" != "$cur_boot" ]; then same=0; fi\n'
            '  if [ "$same" -eq 1 ] && [ -n "$saved_start" ] && [ -r "/proc/$pgid/stat" ]; then\n'
            '    cur_start=$(awk \'{sub(/^.*\\) /, ""); print $20}\' "/proc/$pgid/stat" 2>/dev/null || true)\n'
            '    if [ -n "$cur_start" ] && [ "$cur_start" != "$saved_start" ]; then same=0; fi\n'
            '  fi\n'
            '  if [ "$same" -eq 1 ] && kill -0 -"$pgid" 2>/dev/null; then alive=1; fi\n'
            'fi\n'
            'echo "ALIVE=$alive"\n'
            'if [ -f "$d/launch.rc" ]; then echo "RC=$(cat "$d/launch.rc")"; fi\n'
            'echo "__TAIL__"\n'
            'tail -n 120 "$d/launch.log" 2>/dev/null || true\n'
        )
        res = self._transport.run_head(cmd, timeout=15.0)
        if res.no_probe or res.returncode != 0:
            # Fail open on transient SSH error while polling launcher liveness.
            return True, None, ""
        alive = False
        rc: int | None = None
        head, _, tail = res.stdout.partition("__TAIL__")
        for line in head.splitlines():
            s = line.strip()
            if s == "ALIVE=1":
                alive = True
            elif s.startswith("RC="):
                try:
                    rc = int(s[3:].strip())
                except ValueError:
                    rc = None
        return alive, rc, tail.strip()

    def _cleanup_remote_stage_dir(self, remote_stage_dir: str) -> bool:
        """Delete ``remote_stage_dir`` on head ``.30`` after verifying it stays under stage base."""
        stage_base = self.resolve_remote_stage_base().rstrip("/")
        cleaned = validate_remote_stage_path(remote_stage_dir)
        assert_no_head_repo_reference(cleaned)
        if not cleaned.startswith(stage_base + "/") or cleaned == stage_base:
            raise StagingError(
                f"refusing to delete path outside remote_stage_dir base ({stage_base}): {cleaned!r}"
            )
        res = self._transport.run_head(f"rm -rf -- {shlex.quote(cleaned)}", timeout=30.0)
        return res.ok

    def _preflight_alive(
        self, rank0: NodeConfig, scoped_ps_id_cmd: str, pre_ids: set[str]
    ) -> bool | None:
        """True when a run-labelled container exists, False when provably none, None on no_probe."""
        res = self._transport.run(rank0, scoped_ps_id_cmd, timeout=15.0)
        if res.no_probe or res.returncode != 0:
            return None
        for line in res.stdout.splitlines():
            parts = line.strip().split()
            if parts and parts[0] not in pre_ids:
                return True
        return False

    def _job_alive(self, rank_targets: list[RankTarget]) -> bool | None:
        if not rank_targets:
            return None
        try:
            sample = probe_rank_serve(rank_targets[0], self._transport)
        except Exception:  # noqa: BLE001 - a probe failure is no_probe, never death
            return None
        return sample.pid_alive

    def _confirm_dead(
        self,
        *,
        alive_provider: Callable[[], bool | None],
        endpoint_provider: Callable[[], bool] | None,
        fatal: str,
        seen_alive: bool,
    ) -> bool:
        """Two observed absences plus the shared verdict rules; loading/no_probe never fail."""
        dead = 0
        for attempt in range(2):
            alive = alive_provider()
            if alive is None or alive is True:
                return False
            dead += 1
            ok = bool(endpoint_provider()) if endpoint_provider is not None else False
            verdict = decide_verdict(
                ok,
                alive,
                dead,
                seen_alive=seen_alive,
                fatal=fatal,
            )
            if verdict != "dead" and not should_stop(verdict, 0.0, 0.0):
                return False
            if attempt == 0:
                self._sleep(2.0)
        return True

    def _job_fail_fast(
        self,
        line: str,
        source: str,
        *,
        endpoint: str,
        task_id: str,
        rank_targets: list[RankTarget],
        streamer: LogSubscription,
    ) -> bool:
        if not self._confirm_dead(
            alive_provider=lambda: self._job_alive(rank_targets),
            endpoint_provider=lambda: endpoint_reachable(endpoint, http_call=self._http_call),
            fatal=line,
            seen_alive=True,
        ):
            return False
        try:
            stop_sparkrun_task(task_id, self._transport, sparkrun_bin=self._sparkrun_bin)
        except Exception:  # noqa: BLE001 - the finally reap still owns teardown
            logger.exception("fail-fast stop_sparkrun_task failed")
        return True

    def execute(self, request: ExecutionRequest) -> ExecutionResult:
        """Stage, preflight, launch, monitor, harvest, and guarantee all-rank teardown."""
        nodes = request.target_nodes
        if not nodes:
            raise PreflightError("ExecutionRequest.target_nodes must be non-empty")

        request.local_receipt_dir.mkdir(parents=True, exist_ok=True)
        bundle = self.stage_run_bundle(request)

        self._record_launch_meta(
            request,
            {
                "run_id": request.run_id,
                "remote_stage_dir": bundle.remote_stage_dir,
                "remote_recipe_path": bundle.remote_recipe_path,
                "node_ids": [n.node_id for n in nodes],
                "sparkrun_task_id": "",
            },
        )

        status = "boot_failed"
        detail = ""
        preflight: PreflightResult | None = None
        task_id = ""
        endpoint = ""
        effective_port: int | None = None
        watchdog_res: WatchdogResult | None = None
        callback_result: Any = None
        reap_res: ReapResult | None = None
        stage_cleaned = False
        teardown_clean = False
        launcher_started = False
        launcher_stopped = True
        launcher_stop: LauncherStopResult | None = None
        launcher_pgid: int | None = None
        launch_started_wall: float | None = None
        earlyoom_pre_arm_detected = False
        capture_armed = False
        capture_dir = f"/tmp/autofactory-exitcap-{bundle.run_id}"
        rank_targets: list[RankTarget] = []
        harvested_files: list[str] = []
        harvest_errors: list[str] = []
        teardown_errors: list[str] = []
        produced_artifact = False
        fatal_line = ""
        fatal_source = ""
        streamer: LogSubscription | None = None
        boot_fatal_checked = False

        class _AbortExecution(Exception):
            """Internal control-flow signal so every exit path builds result after finally."""

        try:
            # The rendered argv is on disk before any container starts, so a
            # wrong flag is visible without a boot; an undeclared env key refuses
            # the run here, inside the try, so its staged bundle is still cleaned.
            declared = rendered_argv(bundle.recipe_meta)
            launched = apply_launch_overrides(declared, request.sparkrun_opts)
            disagreement = argv_disagreement(launched, declared)
            write_receipt_json(
                request.local_receipt_dir,
                {
                    "run_id": request.run_id,
                    "rendered_argv": launched,
                    "argv_differences": argv_differences(launched, declared),
                    "failure_class": "staging" if disagreement else "",
                    "written_at": utc_now_iso(),
                },
            )
            if disagreement:
                raise StagingError(disagreement)
            if request.logs_url:
                try:
                    streamer = LogSubscription(
                        request.logs_url,
                        {
                            "run_id": request.run_id,
                            "remote_stage_dir": bundle.remote_stage_dir,
                            "node_ids": [n.node_id for n in nodes],
                            "persist_path": str(
                                request.local_receipt_dir / "run.log"
                            ),
                        },
                    )
                    streamer.start()
                except Exception:  # noqa: BLE001 - logd is optional
                    logger.warning("log_daemon_offline: %s", request.logs_url)
                    streamer = None
            preflight = self.run_preflight(request, bundle)
            if not preflight.ok:
                status = "claim_busy" if preflight.status == "claim_busy" else "preflight_failed"
                detail = preflight.detail
                raise _AbortExecution()

            # Determine effective serving port.
            port_override = _parse_opt_override(request.sparkrun_opts, "port")
            if request.serving_port is not None:
                effective_port = request.serving_port
            elif port_override and port_override.isdigit():
                effective_port = int(port_override)
            else:
                effective_port = bundle.recipe_meta.port
            rank0 = nodes[0]
            endpoint = f"http://{rank0.host}:{effective_port}"

            # Filter container discovery strictly by this run's unique staged recipe label.
            label_filter = shlex.quote(f"label={RECIPE_LABEL}={bundle.remote_recipe_path}")
            scoped_ps_id_cmd = f"docker ps --filter {label_filter} --format '{{{{.ID}}}} {{{{.Names}}}}'"
            scoped_ps_name_cmd = f"docker ps --filter {label_filter} --format '{{{{.Names}}}}'"

            pre_res = self._transport.run(rank0, scoped_ps_id_cmd, timeout=15.0)
            pre_ids: set[str] = set()
            if pre_res.ok:
                for line in pre_res.stdout.splitlines():
                    parts = line.strip().split()
                    if parts:
                        pre_ids.add(parts[0])

            # Arm per-rank Docker create/die/oom exit capture on ALL target nodes before launch.
            cap_max = int(request.ready_timeout_s + 900)
            cap_script = _exit_capture_script(capture_dir, cap_max, bundle.remote_recipe_path)
            for node in nodes:
                self._transport.run(node, "bash -s", timeout=20.0, stdin_text=cap_script)
            capture_armed = True

            # Launch detached on head `.30` inside an isolated `setsid` process group.
            launch_cmd = self._build_launch_command(bundle, nodes, request.sparkrun_opts)
            wrapper = build_setsid_launch_script(
                launch_cmd,
                bundle.remote_stage_dir,
                bundle.remote_outputs_dir,
            )
            assert_no_head_repo_reference(wrapper)
            launch_started_wall = self._wall_clock()
            start_res = self._transport.run_head(wrapper, timeout=30.0)
            if not start_res.ok:
                status = "boot_failed"
                detail = (
                    f"failed to start sparkrun run on head: "
                    f"{start_res.transport_error or start_res.stderr.strip()}"
                )
                raise _AbortExecution()
            launcher_started = True
            for raw_ln in start_res.stdout.splitlines():
                stripped_ln = raw_ln.strip()
                if stripped_ln.startswith("PGID="):
                    val = stripped_ln[len("PGID=") :].strip()
                    if val.isdigit():
                        launcher_pgid = int(val)
                        break

            # Wait for rank-0 container AND all peer-rank containers carrying this run's
            # exact unique `sparkrun.recipe=<staged path>` label before arming watchdog.
            appear_start = self._clock()
            rank0_container = ""
            confirmed_peers: dict[int, RankTarget] = {}
            while True:
                if (
                    streamer is not None
                    and streamer.fatal.is_set()
                    and not boot_fatal_checked
                ):
                    boot_fatal_checked = True
                    if self._confirm_dead(
                        alive_provider=lambda: self._preflight_alive(
                            rank0, scoped_ps_id_cmd, pre_ids
                        ),
                        endpoint_provider=None,
                        fatal=streamer.fatal_line,
                        seen_alive=False,
                    ):
                        status = "boot_failed"
                        fatal_line = streamer.fatal_line
                        fatal_source = streamer.fatal_source
                        detail = f"fatal in {streamer.fatal_source}: {streamer.fatal_line}"[:500]
                        raise _AbortExecution()
                if not rank0_container:
                    ps_res = self._transport.run(rank0, scoped_ps_id_cmd, timeout=15.0)
                    if ps_res.ok:
                        for line in ps_res.stdout.splitlines():
                            parts = line.strip().split()
                            if len(parts) >= 2:
                                cid, cname = parts[0], parts[1]
                            elif len(parts) == 1:
                                cid, cname = "", parts[0]
                            else:
                                continue
                            if cid and cid in pre_ids:
                                continue
                            if not CONTAINER_NAME_RE.match(cname):
                                continue
                            if len(nodes) > 1:
                                valid_rank0_name = cname.endswith("_node_0")
                            else:
                                valid_rank0_name = cname.endswith("_solo") or cname.endswith("_node_0")
                            if valid_rank0_name:
                                rank0_container = cname
                                break
                    if rank0_container:
                        extracted_tid = extract_task_id(rank0_container)
                        if not extracted_tid:
                            status = "boot_failed"
                            detail = (
                                f"cannot extract bare task_id from container {rank0_container!r}"
                            )
                            raise _AbortExecution()
                        task_id = extracted_tid
                        if streamer is not None:
                            streamer.attach(task_id)
                        launch_update: dict[str, Any] = {
                            "run_id": request.run_id,
                            "remote_stage_dir": bundle.remote_stage_dir,
                            "remote_recipe_path": bundle.remote_recipe_path,
                            "node_ids": [n.node_id for n in nodes],
                            "sparkrun_task_id": task_id,
                        }
                        if launcher_pgid is not None:
                            launch_update["launcher_pgid"] = launcher_pgid
                        self._record_launch_meta(request, launch_update)

                if rank0_container:
                    if len(nodes) == 1:
                        break
                    used_names = {rank0_container} | {
                        rt.container for rt in confirmed_peers.values()
                    }
                    for rank_idx, peer_node in enumerate(nodes[1:], start=1):
                        if rank_idx in confirmed_peers:
                            continue
                        peer_res = self._transport.run(peer_node, scoped_ps_name_cmd, timeout=15.0)
                        if not peer_res.ok:
                            continue
                        candidates = [
                            ln.strip()
                            for ln in peer_res.stdout.splitlines()
                            if ln.strip()
                            and CONTAINER_NAME_RE.match(ln.strip())
                            and extract_task_id(ln.strip()) == task_id
                        ]
                        expected_name = f"sparkrun_{task_id}_node_{rank_idx}"
                        chosen_peer = ""
                        if expected_name in candidates:
                            chosen_peer = expected_name
                        else:
                            for cand in candidates:
                                if cand not in used_names:
                                    chosen_peer = cand
                                    break
                        if chosen_peer:
                            confirmed_peers[rank_idx] = RankTarget(peer_node, chosen_peer)
                            used_names.add(chosen_peer)
                    if len(confirmed_peers) == len(nodes) - 1:
                        break

                l_alive, l_rc, l_tail = self._poll_launcher(bundle.remote_stage_dir)
                if not l_alive:
                    if "Execution resources are busy" in l_tail:
                        status = "claim_busy"
                        detail = "sparkrun refused execution claim (Execution resources are busy)"
                    elif _PLACEMENT_REFUSAL_RE.search(l_tail):
                        status = "placement_refused"
                        detail = f"sparkrun refused placement: {l_tail[-300:]}"
                    else:
                        status = "boot_failed"
                        detail = (
                            f"sparkrun launcher exited rc={l_rc} before all ranks appeared: "
                            f"{l_tail[-300:]}"
                        )
                    raise _AbortExecution()

                if self._clock() - appear_start >= request.appear_timeout_s:
                    status = "appear_timeout"
                    if not rank0_container:
                        detail = (
                            f"no rank-0 container carrying {RECIPE_LABEL}={bundle.remote_recipe_path} "
                            f"appeared within {request.appear_timeout_s:.0f}s"
                        )
                    else:
                        missing = [
                            peer_node.node_id
                            for rank_idx, peer_node in enumerate(nodes[1:], start=1)
                            if rank_idx not in confirmed_peers
                        ]
                        detail = (
                            f"peer rank container(s) carrying {RECIPE_LABEL}={bundle.remote_recipe_path} "
                            f"did not appear within {request.appear_timeout_s:.0f}s for task "
                            f"{task_id} on: {', '.join(missing)}"
                        )
                    raise _AbortExecution()
                self._sleep(request.appear_poll_s)

            peer_ranks = [confirmed_peers[idx] for idx in range(1, len(nodes))]
            rank_targets = [RankTarget(rank0, rank0_container), *peer_ranks]

            watchdog = BootWatchdog(
                self._transport,
                http_call=self._http_call,
                clock=self._clock,
                wall_clock=self._wall_clock,
                sleep_fn=self._sleep,
                sparkrun_bin=self._sparkrun_bin,
            )
            try:
                watchdog_res = watchdog.wait_until_ready(
                    endpoint=endpoint,
                    task_id=task_id,
                    rank0_node=rank0,
                    rank0_container=rank0_container,
                    peer_ranks=peer_ranks,
                    log_dir=request.local_receipt_dir,
                    interval_s=request.watchdog_interval_s,
                    dead_grace_s=request.dead_grace_s,
                    stall_s=request.stall_s,
                    ready_timeout_s=request.ready_timeout_s,
                    require_inference=request.require_inference,
                    api_key_file=request.api_key_file,
                    launcher_check=lambda: self._poll_launcher(bundle.remote_stage_dir),
                    earlyoom_since_epoch=launch_started_wall,
                    fatal_supplier=(
                        (lambda: streamer.fatal_line or None) if streamer is not None else None
                    ),
                    wake=streamer.fatal if streamer is not None else None,
                    dead_confirm_s=2.0,
                )
            except WatchdogArmError as exc:
                # A container that exits between appearing and arming is a boot
                # failure, not an unexpected executor exception: keep the launch
                # tail so the serve/model error is visible to triage.
                status = "boot_failed"
                detail = f"watchdog arm refused: {exc}"
                raise _AbortExecution() from exc
            harvested_files.extend(watchdog_res.harvested_logs)

            if watchdog_res.verdict != "healthy":
                status = "watchdog_failed"
                detail = f"watchdog verdict={watchdog_res.verdict}: {watchdog_res.detail}"
                raise _AbortExecution()

            status = "healthy"
            produced_artifact = True
            if streamer is not None:
                streamer.mark_ready()
                if task_id and rank_targets:
                    streamer.on_fatal = lambda line, src: self._job_fail_fast(
                        line,
                        src,
                        endpoint=endpoint,
                        task_id=task_id,
                        rank_targets=rank_targets,
                        streamer=streamer,
                    )
            if request.on_ready is not None:
                ctx = ReadyContext(
                    run_id=request.run_id,
                    endpoint=endpoint,
                    task_id=task_id,
                    bundle=bundle,
                    target_nodes=nodes,
                    rank_containers=tuple(rank_targets),
                    local_receipt_dir=request.local_receipt_dir,
                    transport=self._transport,
                )
                try:
                    callback_result = request.on_ready(ctx)
                except Exception as exc:
                    status = "callback_error"
                    detail = f"on_ready callback raised {type(exc).__name__}: {exc}"
                    # The boot still produced a live serve; a callback failure is a
                    # measurement failure, and clearing this made the OOM verdict
                    # 'unknown' on every arm whose benchmark could not run.
                if streamer is not None and streamer.job_failed:
                    status = "job_died"
                    fatal_line = streamer.job_fatal_line
                    fatal_source = streamer.job_fatal_source
                    detail = f"fatal in {streamer.job_fatal_source}: {streamer.job_fatal_line}"[:500]
                    produced_artifact = False

            # Harvest live serve logs from all ranks before teardown removes --rm containers.
            if rank_targets:
                try:
                    live_logs = harvest_serve_logs(
                        rank_targets,
                        request.local_receipt_dir,
                        self._transport,
                        prefix="serve-live",
                    )
                    harvested_files.extend(str(p) for p in live_logs)
                except Exception as exc:
                    msg = f"serve-log-harvest: {type(exc).__name__}: {exc}"
                    harvest_errors.append(msg)
                    teardown_errors.append(msg)

        except _AbortExecution:
            # If the boot failed before watchdog armed, still check earlyoom since launch start.
            if watchdog_res is None and launch_started_wall is not None and launcher_started:
                for node in nodes:
                    try:
                        _st, hit = probe_earlyoom_syslog(
                            node, launch_started_wall, self._transport
                        )
                        if hit is not None:
                            earlyoom_pre_arm_detected = True
                            break
                    except Exception:
                        pass
        finally:
            # The runner is entering deliberate teardown: publish it before any
            # container stops so the watch never mistakes the gap for a dead run.
            if request.on_teardown is not None:
                try:
                    request.on_teardown()
                except Exception:  # noqa: BLE001 - teardown must never be blocked
                    logger.exception("on_teardown callback failed")
            # 0. Stop the log subscription first: no channel thread outlives teardown.
            if streamer is not None:
                streamer.stop()

            # 1. Stop detached head launcher process group (TERM -> KILL) and verify exit.
            if launcher_started:
                try:
                    launcher_stop = stop_detached_launcher(
                        bundle.remote_stage_dir,
                        self._transport,
                    )
                    launcher_stopped = launcher_stop.stopped
                    if not launcher_stopped:
                        teardown_errors.append(
                            f"launcher-stop({launcher_stop.state}): {launcher_stop.detail}"
                        )
                except Exception as exc:
                    launcher_stopped = False
                    launcher_stop = LauncherStopResult(
                        stopped=False,
                        state="unverified",
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                    teardown_errors.append(f"launcher-stop: {type(exc).__name__}: {exc}")

            # 2. Stop per-rank exit/OOM capture watchers, harvest capture files, clean remote /tmp capture dir.
            # Every sub-step is independently guarded so a harvest error never skips cleanup or reap.
            capture_local_root = request.local_receipt_dir / "exit-capture"
            if capture_armed:
                cap_q = shlex.quote(capture_dir)
                cap_stop_script = build_stop_pgid_script(
                    capture_dir,
                    pgid_file="pgid",
                    pid_fallback_file="pid",
                    boot_file="boot",
                    start_file="start",
                    term_wait_steps=5,
                    kill_wait_steps=5,
                )
                for node in nodes:
                    try:
                        self._transport.run(node, cap_stop_script, timeout=15.0)
                    except Exception as exc:
                        teardown_errors.append(
                            f"exit-capture-stop({node.node_id}): {type(exc).__name__}: {exc}"
                        )
                    try:
                        dl_cap = self._transport.download_dir(
                            capture_dir,
                            capture_local_root / node.node_id,
                            node=node,
                            timeout=30.0,
                        )
                        if dl_cap.ok and (capture_local_root / node.node_id).is_dir():
                            for p in sorted((capture_local_root / node.node_id).rglob("*")):
                                if p.is_file():
                                    harvested_files.append(str(p))
                        elif dl_cap.no_probe:
                            msg = (
                                f"exit-capture-harvest({node.node_id}): "
                                f"{dl_cap.transport_error or dl_cap.stderr.strip()}"
                            )
                            harvest_errors.append(msg)
                            teardown_errors.append(msg)
                    except Exception as exc:
                        msg = f"exit-capture-harvest({node.node_id}): {type(exc).__name__}: {exc}"
                        harvest_errors.append(msg)
                        teardown_errors.append(msg)
                    try:
                        self._transport.run(
                            node,
                            f"rm -rf -- {cap_q} {shlex.quote(capture_dir + '.fifo')}",
                            timeout=15.0,
                        )
                    except Exception as exc:
                        teardown_errors.append(
                            f"exit-capture-cleanup({node.node_id}): {type(exc).__name__}: {exc}"
                        )

            # 3. Harvest remote stage logs/outputs (launch.log, outputs/) back to workstation.
            remote_stage_local = request.local_receipt_dir / "remote-stage"
            if launcher_started:
                try:
                    dl_stage = self._transport.download_dir(
                        bundle.remote_stage_dir,
                        remote_stage_local,
                        timeout=60.0,
                    )
                    if dl_stage.ok and remote_stage_local.is_dir():
                        for p in sorted(remote_stage_local.rglob("*")):
                            if p.is_file():
                                harvested_files.append(str(p))
                    elif not dl_stage.ok:
                        msg = (
                            f"stage-harvest: rc={dl_stage.returncode} "
                            f"{dl_stage.transport_error or dl_stage.stderr.strip()}"
                        )
                        harvest_errors.append(msg)
                        teardown_errors.append(msg)
                except Exception as exc:
                    msg = f"stage-harvest: {type(exc).__name__}: {exc}"
                    harvest_errors.append(msg)
                    teardown_errors.append(msg)

            # 4. Guaranteed scoped all-rank teardown + verified re-probe whenever launch was attempted.
            if launcher_started or task_id:
                try:
                    reap_res = reap_and_verify(
                        nodes,
                        self._transport,
                        recipe_label=bundle.remote_recipe_path,
                        task_id=task_id or None,
                        sparkrun_bin=self._sparkrun_bin,
                        reconcile_claims=True,
                        port=effective_port,
                        sleep_fn=self._sleep,
                    )
                    if (
                        reap_res.claim_reconciliation is not None
                        and not reap_res.claim_reconciliation.ok
                    ):
                        if reap_res.claim_reconciliation.error:
                            teardown_errors.append(
                                f"reap-claim-error: {reap_res.claim_reconciliation.error}"
                            )
                        elif reap_res.claim_reconciliation.blocking_claims:
                            bc = ", ".join(
                                f"{c.owner}:{c.resource}({c.state})"
                                for c in reap_res.claim_reconciliation.blocking_claims
                            )
                            teardown_errors.append(f"reap-claim-busy: {bc}")
                    for sr in reap_res.stop_results:
                        if not sr.ok:
                            teardown_errors.append(
                                f"sparkrun-stop({sr.task_id}): rc={sr.returncode} {sr.detail}"
                            )
                    for node_id, name in reap_res.survivors:
                        teardown_errors.append(f"survivor({node_id}): {name}")
                    for conflict in reap_res.port_conflicts:
                        teardown_errors.append(
                            f"port({conflict.node_id}:{conflict.port}): "
                            f"{conflict.holder_kind} {conflict.detail}"
                        )
                    for node_id in reap_res.unprobeable_nodes:
                        teardown_errors.append(
                            f"unprobeable({node_id}): teardown could not be verified"
                        )
                    teardown_clean = bool(reap_res.clean and launcher_stopped)
                except Exception as exc:
                    teardown_clean = False
                    teardown_errors.append(f"reap: {type(exc).__name__}: {exc}")
            else:
                teardown_clean = True

            # 5. Always remove remote per-run staging directory on head `.30`, then
            # prove no same-user process still sits in it.
            try:
                stage_cleaned = self._cleanup_remote_stage_dir(bundle.remote_stage_dir)
                if not stage_cleaned:
                    teardown_errors.append(
                        f"stage-cleanup: failed to remove {bundle.remote_stage_dir}"
                    )
                    teardown_clean = False
                holders = probe_dir_holders(bundle.remote_stage_dir, self._transport)
                if holders is None:
                    teardown_errors.append(
                        f"stage-holder-probe: unverified for {bundle.remote_stage_dir}"
                    )
                    teardown_clean = False
                elif holders:
                    teardown_errors.append(
                        "stage-holders: " + "; ".join(holders)
                    )
                    teardown_clean = False
            except Exception as exc:
                stage_cleaned = False
                teardown_clean = False
                teardown_errors.append(f"stage-cleanup: {type(exc).__name__}: {exc}")

        launch_log_path = request.local_receipt_dir / "remote-stage" / "launch.log"
        launch_log_text = (
            launch_log_path.read_text(encoding="utf-8", errors="replace")
            if launch_log_path.is_file()
            else ""
        )
        oom_verdict, oom_note = attribute_oom_verdict(
            watchdog_result=watchdog_res,
            capture_root=request.local_receipt_dir / "exit-capture",
            launch_log_text=launch_log_text,
            produced_artifact=produced_artifact,
            earlyoom_detected=earlyoom_pre_arm_detected,
        )

        if status != "healthy" and launch_log_text:
            detail = _failure_detail_with_launch_tail(detail, launch_log_text)

        return ExecutionResult(
            run_id=request.run_id,
            status=status,
            detail=detail,
            bundle=bundle,
            preflight=preflight,
            task_id=task_id,
            endpoint=endpoint,
            watchdog=watchdog_res,
            oom_verdict=oom_verdict,
            oom_note=oom_note,
            reap_result=reap_res,
            teardown_clean=teardown_clean,
            stage_cleaned=stage_cleaned,
            launcher_stopped=launcher_stopped,
            launcher_stop=launcher_stop,
            callback_result=callback_result,
            harvested_files=tuple(dict.fromkeys(harvested_files)),
            harvest_errors=tuple(harvest_errors),
            teardown_errors=tuple(teardown_errors),
            fatal_line=fatal_line,
            fatal_source=fatal_source,
            log_channel_error=streamer.failure if streamer is not None else "",
        )

    def sweep_orphaned_stage_dirs(
        self,
        *,
        active_run_ids: set[str] | frozenset[str] = frozenset(),
    ) -> tuple[tuple[str, ...], tuple[str, ...], str]:
        """Remove stale per-run stage directories on head ``.30`` not owned by active runs."""
        try:
            stage_base = self.resolve_remote_stage_base()
        except StagingError as exc:
            return (), (), str(exc)

        base_expr = remote_shell_path(stage_base)
        list_cmd = (
            f"base={base_expr}; "
            'if [ -d "$base" ]; then ls -1A "$base"; fi'
        )
        assert_no_head_repo_reference(list_cmd)
        res = self._transport.run_head(list_cmd, timeout=20.0)
        if res.no_probe or res.returncode != 0:
            return (), (), res.transport_error or res.stderr.strip() or f"rc={res.returncode}"

        swept: list[str] = []
        kept: list[str] = []
        for raw_entry in res.stdout.splitlines():
            name = raw_entry.strip()
            if not name:
                continue
            if not _SAFE_RUN_ID_RE.match(name):
                kept.append(name)
                continue
            if name in active_run_ids:
                kept.append(name)
                continue
            target_dir = f"{stage_base.rstrip('/')}/{name}"
            if self._cleanup_remote_stage_dir(target_dir):
                swept.append(name)
            else:
                kept.append(name)
        return tuple(swept), tuple(kept), ""

    def reconcile_on_startup(
        self,
        *,
        lease_manager: LeaseManager | None = None,
        active_run_ids: set[str] | frozenset[str] = frozenset(),
        actor: str = "startup-reconcile",
    ) -> StartupReconcileReport:
        """Reconcile dead sparkrun claims, reap expired leases, and sweep orphan stage dirs."""
        claims = reconcile_dead_claims(
            self._transport,
            target_hosts=[n.host for n in self._fleet_config.nodes],
            sparkrun_bin=self._sparkrun_bin,
        )
        stale_report: StaleLeaseReapReport | None = None
        if lease_manager is not None:
            stale_report = lease_manager.reap_and_expire_stale_leases(actor=actor)
        swept, kept, sweep_err = self.sweep_orphaned_stage_dirs(
            active_run_ids=active_run_ids
        )
        return StartupReconcileReport(
            claims=claims,
            stale_leases=stale_report,
            swept_stage_dirs=swept,
            kept_stage_dirs=kept,
            stage_sweep_error=sweep_err,
        )
