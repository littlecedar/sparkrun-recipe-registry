"""Native Python boot watchdog preserving all hardware-verified cluster invariants.

Key invariants preserved from operational incidents:
- Refuses to arm (raises :class:`WatchdogArmError`, no stop path) if ``task_id``
  already carries a ``sparkrun_`` prefix or if the resolved container is not
  running on rank 0 at arm time.
- Separates transport failures (``no_probe``) from negative container facts: an
  SSH/exec error never increments the death counter and never triggers stop.
- Gates crash-edge arming (``seen_alive``) on BOTH a matched process AND a
  non-empty ``/tmp/sparkrun_serve.log``, preventing false-positive kills when a
  short-lived ``pre_exec`` Python hook exits before the engine starts.
- Requires two consecutive observed absences (with ``seen_alive`` or a fatal
  serve-log tail line) to declare ``dead``; single transient misses reset.
- Supports ``--require-inference`` probing ``/v1/models`` plus a real 2xx on
  the surface the serve actually exposes: ``/v1/systemone`` or ``/v1/score``
  for decision models (never chat), ``/v1/chat/completions``,
  ``/v1/completions``, ``/v1/embeddings``, or ``/v1/rerank``; ``/health`` 200
  alone stays ``loading`` and missing auth key is ``no_probe`` (never keyless
  fallback).
- Group-scoped stall detection (600 s default) across ALL ranks in the lease
  tracking I/O delta, serve-log growth, and cgroup memory delta >= 128 MiB; an
  unprobeable rank blocks the stall verdict rather than faking a stall.
- Reads ``/var/log/syslog`` directly (since ``earlyoom`` writes to syslog, not
  journald on WOPR) across all ranks for ``sending SIGTERM to process`` lines
  targeting the engine; kernel OOM lines are not earlyoom evidence and
  unreadable logs never fail a boot.
- Harvests ``/tmp/sparkrun_serve.log`` from ALL ranks BEFORE invoking stop so
  ``--rm`` containers never destroy crash logs.
"""

from __future__ import annotations

import http.client
import json
import re
import shlex
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Any

from .config import NodeConfig
from .fleet import (
    list_running_containers,
    normalize_bare_task_id,
    parse_mem_avail_pct,
    stop_sparkrun_task,
)
from .models import AutofactoryError
from .ssh import SSHTransport

SERVE_PATTERN = (
    "dsgb10_rank|dsfront|tensorfold|llama-server|sglang|vllm|python3|python"
    "|flare run|flare-glp-proxy"
)


@dataclass(frozen=True)
class FatalLine:
    """One fatal line an emitter writes, the class a receipt names it by, and its source.

    ``scope`` is ``"any"`` when the pattern is a literal terminal on its own, and
    ``"aneda"`` when only the Aneda launcher/engine prints that phrasing: the
    receipt scan skips an ``aneda`` entry on a run whose recipe says another
    runtime, and every pattern-only call site (probe grep, streamed daemon) sees
    the ``any`` entries only.
    """

    cls: str
    pattern: str
    source: str
    scope: str = "any"


# The Aneda fatal vocabulary, one pattern per emitter line, each read out of the
# emitter in ``source`` (plan step 1). Probe, log daemon and the receipt log scan
# share it. Nothing here matches routine progress (`req.done`, stats, turn/batch,
# prefill lines, a backend/version banner): NCCL and CUDA need an error shape on
# the same line, never the bare name.
ANEDA_FATAL_LINES: tuple[FatalLine, ...] = (
    FatalLine(
        "WatchdogAbort",
        r"event=watchdog\.abort\b",
        "aneda src/engine/server/cmd.cpp (Watchdog::Watchdog _exit(3))",
    ),
    FatalLine(
        "LauncherRefusal",
        r'msg="aneda-launcher: ',
        "recipes/ds4/mods/aneda-launcher/launch.sh (refuse, exit 2)",
    ),
    FatalLine(
        "ServeExited",
        r"a serve process exited \(rc [1-9]\d*\)",
        "recipes/ds4/mods/aneda-launcher/launch.sh (wait -n rc propagation)",
    ),
    FatalLine(
        "Fatal",
        r"\blevel=fatal\b",
        "aneda src/engine/common/log.h + check.h die(), src/frontend/src/log.rs, "
        "src/tools/vision/vision_encoder.py, launch.sh die()",
    ),
    FatalLine(
        "Fatal",
        r"traceback \(most recent call last\)",
        "aneda engine/front Python traceback",
    ),
    # A healthy serve prints `backend=nccl` and `nccl==2.31.2`; only an error
    # shape after the name is a terminal (plan section 4).
    FatalLine(
        "EngineStart",
        r"\b(?:NCCL|CUDA)\b[^\n]{0,200}?\b(?:error|failure|failed|unhandled|timeout|abort|"
        r"not available|invalid)\b",
        "aneda engine start (plan section 4)",
    ),
    FatalLine(
        "EngineStart",
        r"\brank [0-9]+ .*\b(?:missing|timed? out|timeout)\b",
        "aneda rank rendezvous (plan section 4)",
        scope="aneda",
    ),
)
_ANEDA_FATAL_RES = tuple(
    (entry, re.compile(entry.pattern, re.IGNORECASE)) for entry in ANEDA_FATAL_LINES
)


def fatal_line_match(text: str, *, runtime: str | None = None) -> FatalLine | None:
    """The vocabulary entry this line is fatal under, else None.

    ``runtime`` is the run's recipe runtime when the caller can read it. An
    ``aneda``-scoped entry never matches any other runtime; a caller that cannot
    see the runtime (the streamed daemon, the in-container probe) matches only
    the ``any`` entries, each of which is a literal terminal on its own.
    """
    if is_config_echo(text):
        return None
    aneda = str(runtime or "").strip().lower() == "aneda"
    for entry, compiled in _ANEDA_FATAL_RES:
        if entry.scope == "aneda" and not aneda:
            continue
        if compiled.search(text):
            return entry
    return None


# SGLang prints its whole ServerArgs dataclass on one line. Fields such as
# device='cuda' and a *_timeout pair otherwise satisfy a cross-field match on
# a healthy boot (run-35953d9edc34, 2026-12-21 10:10:47).
_CONFIG_ECHO_RE = re.compile(r"(?:^|\]\s*)server_args=ServerArgs\(")


def is_config_echo(text: str) -> bool:
    """True for an engine's one-line config dump, which is never fatal."""
    return bool(_CONFIG_ECHO_RE.search(text))


# One shared fatal-evidence pattern: the in-container probe grep, the logging
# daemon's streamed lines, and the receipt log scan all use it. Only the
# runtime-independent entries go in here: a pattern-only call site cannot gate.
_LEGACY_FATAL_PATTERN = (
    "traceback \\(most recent|notimplementederror|cuda error|received sigquit|"
    "killed|runtimeerror|assertionerror|segmentation fault|out of memory"
)
SERVE_FATAL_PATTERN = "|".join(
    [entry.pattern for entry in ANEDA_FATAL_LINES if entry.scope == "any"]
    + [_LEGACY_FATAL_PATTERN]
)
SERVE_FATAL_RE = re.compile(SERVE_FATAL_PATTERN, re.IGNORECASE)
PID_SKIP: tuple[str, ...] = ("pgrep", "boot-watchdog", '"sh -c"', '"sh -s"', "logprefix")
MEM_PROGRESS_FLOOR = 128 << 20  # 128 MiB

API_KEY_FILES: tuple[str, ...] = (
    "/cache/runtime/picom/run/api-key",
    "/cache/runtime/aneda/run/api-key",
)

INFERENCE_SURFACES: tuple[tuple[str, str, dict[str, Any]], ...] = (
    (
        "decision",
        "/v1/systemone",
        {
            "state": "I was charged twice this month, please refund one of them.",
            "questions": {
                "refund": {
                    "type": "noul",
                    "instructions": "Is the customer asking for a refund?",
                },
            },
        },
    ),
    (
        "score",
        "/v1/score",
        {"text_1": "ping", "text_2": ["ping"]},
    ),
    (
        "chat",
        "/v1/chat/completions",
        {"max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]},
    ),
    (
        "completions",
        "/v1/completions",
        {"prompt": "ping", "max_tokens": 1},
    ),
    (
        "embeddings",
        "/v1/embeddings",
        {"input": "ping"},
    ),
    (
        "rerank",
        "/v1/rerank",
        {"query": "ping", "documents": ["ping"]},
    ),
)

_DECISION_SURFACES = frozenset({"decision", "score"})
_DECISION_MODALITIES = frozenset({"decision", "decisions"})
_TEXT_MODALITIES = frozenset({"text", "completion", "completions", "chat"})

EARLYOOM_SIGTERM_RE = re.compile(r'sending SIGTERM to process \d+ "([^"]+)"')
EARLYOOM_VICTIMS: tuple[str, ...] = (
    "vllm",
    "sglang",
    "llama-server",
    "dsgb10",
    "dsfront",
    "tensorfold",
    "engine",
)
_ISO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)
_BSD_TS_RE = re.compile(r"^([A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})\b")
_TZ_OFFSET_RE = re.compile(r"^(?:(Z)|([+-])(\d{2}):?(\d{2}))$")

HttpRequester = Callable[
    [str, dict[str, Any] | None, dict[str, str] | None, float],
    tuple[int, bytes] | None,
]
StopCallback = Callable[[str], Any]
LauncherStatusCallback = Callable[[], tuple[bool, int | None, str]]


class WatchdogArmError(AutofactoryError):
    """Raised when the watchdog refuses to arm (no stop path is executed)."""


@dataclass(frozen=True)
class RankTarget:
    """One node + container rank monitored by the boot watchdog."""

    node: NodeConfig
    container: str


@dataclass(frozen=True)
class RankSample:
    """Single in-container probe sample for one rank."""

    pid_alive: bool | None  # None => no_probe
    io: tuple[int, int] | None
    logsize: int | None
    mem_bytes: int | None
    fatal: str | None

    @property
    def container_up(self) -> bool | None:
        if self.pid_alive is None:
            return None
        return self.logsize is not None


@dataclass(frozen=True)
class WatchdogResult:
    """Final structured verdict of a boot watchdog run."""

    verdict: str  # "healthy" | "dead" | "dead_candidate" | "stalled" | "earlyoom" | "timeout" | "launcher_exited"
    task_id: str
    ranks: tuple[RankTarget, ...]
    elapsed_s: float
    oom_verdict: str = "unknown"  # "earlyoom-terminated" | "unknown"
    surface: str | None = None
    stopped: bool = False
    earlyoom_line: str = ""
    fatal_line: str = ""
    harvested_logs: tuple[str, ...] = ()
    checks: int = 0
    detail: str = ""
    log_lines: tuple[str, ...] = ()


def default_http_call(
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, bytes] | None:
    """Execute GET (payload is None) or POST JSON; returns ``(status, body)`` or None."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(1 << 16)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(1 << 16)
        except (OSError, http.client.HTTPException):
            body = b""
        finally:
            exc.close()
        return exc.code, body
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return None


def endpoint_reachable(
    endpoint: str,
    *,
    http_call: HttpRequester = default_http_call,
    timeout: float = 5.0,
) -> bool:
    """Return True when keyless ``/health`` returns 2xx or ``/v1/models`` returns < 500."""
    base = endpoint.rstrip("/")
    for path in ("/health", "/v1/models"):
        ans = http_call(base + path, None, None, timeout)
        if ans is None:
            continue
        status = ans[0]
        if path == "/health" and 200 <= status < 300:
            return True
        if path == "/v1/models" and 200 <= status < 500:
            return True
    return False


def _declares_only_decision_outputs(parsed: Any) -> bool:
    """True when ``/v1/models`` says the serve emits decisions, not chat text."""
    rows = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict):
            continue
        arch = row.get("architecture")
        modalities = (
            arch.get("output_modalities")
            if isinstance(arch, dict)
            else row.get("output_modalities")
        )
        if not isinstance(modalities, list):
            continue
        names = {str(m).strip().lower() for m in modalities if str(m).strip()}
        if names & _DECISION_MODALITIES and not (names & _TEXT_MODALITIES):
            return True
    return False


def _inference_surfaces(parsed: Any) -> tuple[tuple[str, str, dict[str, Any]], ...]:
    if _declares_only_decision_outputs(parsed):
        return tuple(
            surface for surface in INFERENCE_SURFACES if surface[0] in _DECISION_SURFACES
        )
    return INFERENCE_SURFACES


def probe_inference(
    endpoint: str,
    api_key: str,
    *,
    http_call: HttpRequester = default_http_call,
    timeout: float = 10.0,
) -> tuple[str, str | None]:
    """Verify ``/v1/models`` plus one real 2xx inference surface response.

    Returns ``(state, surface)`` where ``state`` is ``"ok"``, ``"down"``, or
    ``"unprobed"`` (when ``/v1/models`` refuses keyless access and no key was
    available; never falls back to ``/health``). Decision models are probed on
    their own ``/v1/systemone`` or ``/v1/score`` surface; they never receive a
    chat-completion request.
    """
    base = endpoint.rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    models = http_call(base + "/v1/models", None, headers, timeout)
    if models is not None and models[0] in (401, 403) and not api_key:
        return "unprobed", None
    if models is None or not (200 <= models[0] < 300):
        return "down", None
    try:
        parsed = json.loads(models[1].decode("utf-8", errors="replace"))
        model_id = parsed["data"][0]["id"]
    except (ValueError, KeyError, IndexError, TypeError):
        return "down", None

    for surface_name, path, body in _inference_surfaces(parsed):
        answer = http_call(base + path, {"model": model_id, **body}, headers, timeout)
        if answer is None:
            return "down", None
        if 200 <= answer[0] < 300:
            return "ok", surface_name
        if answer[0] in (401, 403):
            return "down", None
    return "down", None


def resolve_api_key(
    api_key_file: str,
    rank0: RankTarget,
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> tuple[str, list[str]]:
    """Resolve bearer key from local path first, else via ``docker exec cat`` on rank 0."""
    candidates = (api_key_file,) if api_key_file else API_KEY_FILES
    tried: list[str] = list(candidates)
    for candidate in candidates:
        try:
            key = Path(candidate).expanduser().read_text(encoding="utf-8").strip()
        except OSError:
            key = ""
        if key:
            return key, tried

    for candidate in candidates:
        tried.append(f"{rank0.node.node_id}:{rank0.container}:{candidate}")
        cmd = f"docker exec {shlex.quote(rank0.container)} cat {shlex.quote(candidate)}"
        res = transport.run(rank0.node, cmd, timeout=timeout)
        if res.no_probe:
            return "", tried
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip(), tried
    return "", tried


def pick_container(running_names: list[str], task_id: str) -> str:
    """Pick the rank-0 container name for ``task_id`` from running names."""
    for name in running_names:
        if name == f"sparkrun_{task_id}_node_0":
            return name
    for name in running_names:
        if name == f"sparkrun_{task_id}_solo":
            return name
    for name in running_names:
        if task_id in name and name.endswith("_node_0"):
            return name
    for name in running_names:
        if task_id in name:
            return name
    return f"sparkrun_{task_id}_node_0"


def check_arm_refusal(task_id: str, container: str, running_names: list[str]) -> str | None:
    """Return refusal reason when watchdog must NOT arm, or None when safe to arm."""
    if task_id.startswith("sparkrun_"):
        return (
            f"task_id {task_id!r} already carries the 'sparkrun_' prefix; "
            "pass the bare <intent>_<launch> task id"
        )
    if container not in running_names:
        shown = ", ".join(running_names[:5]) if running_names else "none"
        return (
            f"container {container!r} is not running on rank 0 at arm time "
            f"(running: {shown})"
        )
    return None


def probe_script(pattern: str = SERVE_PATTERN) -> str:
    """In-container shell probe fed via stdin to avoid argv pattern self-matching.

    The serve pid is found by scanning `/proc` directly: a bare container has no
    `pgrep` (measured 2026-12-11 on the decision lane, where its absence read as a
    dead serve and burned every leg's readiness ceiling).  `SCAN ok|err` separates
    "scanned, matched nothing" (the serve is gone) from "the scan could not run"
    (unknown) — only the former may feed a failure verdict.  `pattern` is a
    `|`-alternation of literal cmdline fragments (no regex; the shipped patterns
    are plain names).
    """
    skip_cases = "|".join(f"*{skip}*" for skip in PID_SKIP)
    match_cases = "|".join(f"*{shlex.quote(tok)}*" for tok in pattern.split("|") if tok)
    return (
        'PROC_ROOT="${PROC_ROOT:-/proc}"\n'
        "seen=0\n"
        'for p in "$PROC_ROOT"/[0-9]*; do\n'
        '  [ -d "$p" ] || continue\n'
        "  seen=1\n"
        '  cmd=$(tr \'\\0\' \' \' < "$p/cmdline" 2>/dev/null)\n'
        '  case "$cmd" in\n'
        f"    {skip_cases}) continue ;;\n"
        "  esac\n"
        '  case "$cmd" in\n'
        f'    {match_cases}) echo "PID ${{p##*/}}"; cat "$p/io" 2>/dev/null ;;\n'
        "  esac\n"
        "done\n"
        '[ "$seen" = 1 ] && echo "SCAN ok" || echo "SCAN err"\n'
        'echo "LOGSIZE $(wc -c < /tmp/sparkrun_serve.log 2>/dev/null || echo 0)"\n'
        'echo "MEM $(cat /sys/fs/cgroup/memory.current 2>/dev/null || cat /sys/fs/cgroup/memory/memory.usage_in_bytes 2>/dev/null || echo 0)"\n'
        f"echo \"FATAL $(tail -n 5 /tmp/sparkrun_serve.log 2>/dev/null | grep -oiE {shlex.quote(SERVE_FATAL_PATTERN)} | head -1)\"\n"
    )


def parse_io(text: str) -> tuple[int, int] | None:
    vals: dict[str, int] = {}
    for line in text.splitlines():
        key, sep, raw = line.partition(":")
        if not sep:
            continue
        try:
            vals[key.strip()] = int(raw.strip())
        except ValueError:
            continue
    if "rchar" in vals and "wchar" in vals:
        return vals["rchar"], vals["wchar"]
    return None


def pick_busiest_io(text: str) -> tuple[bool, tuple[int, int] | None]:
    best: tuple[int, int] | None = None
    alive = False
    for chunk in text.split("PID ")[1:]:
        pid_text, _, body = chunk.partition("\n")
        if pid_text.strip():
            alive = True
        io = parse_io(body)
        if io is None:
            continue
        if best is None or io[0] > best[0]:
            best = io
    return alive, best


def parse_logsize(text: str) -> int | None:
    for line in text.splitlines():
        if line.startswith("LOGSIZE "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def parse_mem(text: str) -> int | None:
    for line in text.splitlines():
        if line.startswith("MEM "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def parse_fatal(text: str) -> str | None:
    for line in text.splitlines():
        if line.startswith("FATAL "):
            val = line[len("FATAL ") :].strip()
            return val or None
    return None


def probe_rank_serve(
    rank: RankTarget,
    transport: SSHTransport,
    *,
    pattern: str = SERVE_PATTERN,
    timeout: float = 30.0,
) -> RankSample:
    """Sample serve-child liveness, I/O, log size, cgroup memory, and fatal tail on one rank."""
    script = probe_script(pattern)
    res = transport.run(
        rank.node,
        f"docker exec -i {shlex.quote(rank.container)} sh -s",
        timeout=timeout,
        stdin_text=script,
    )
    if res.no_probe:
        return RankSample(None, None, None, None, None)
    err = res.stderr or ""
    if "No such container" in err or "is not running" in err:
        return RankSample(False, None, None, None, None)
    if "LOGSIZE " not in res.stdout:
        return RankSample(None, None, None, None, None)
    logsize = parse_logsize(res.stdout)
    mem_bytes = parse_mem(res.stdout)
    fatal = parse_fatal(res.stdout)
    if "SCAN err" in res.stdout:
        # The scan could not run: unknown, never an observed absence.
        return RankSample(None, None, logsize, mem_bytes, fatal)
    alive, io = pick_busiest_io(res.stdout)
    return RankSample(
        pid_alive=alive,
        io=io,
        logsize=logsize,
        mem_bytes=mem_bytes,
        fatal=fatal,
    )


def decide_verdict(
    endpoint_ok: bool,
    pid_alive: bool | None,
    consecutive_dead: int,
    *,
    seen_alive: bool = False,
    fatal: str | None = None,
) -> str:
    """Pure classification for a single check cycle.

    An answering endpoint is proof of a live server, so no pid observation may hold
    it at `loading`: a serve-pattern miss (or a pid tool missing from the image) would
    otherwise wait out the whole readiness ceiling on a healthy boot.
    """
    if endpoint_ok:
        return "healthy"
    if pid_alive is None:
        return "no_probe"
    if pid_alive:
        return "loading"
    if (seen_alive or fatal) and consecutive_dead >= 2:
        return "dead"
    return "dead_candidate"


def progressed(ok: bool, io_delta: int, log_delta: int, mem_delta: int) -> bool:
    """Return True when the load made verifiable progress beyond jitter floors."""
    return ok or io_delta > 0 or log_delta > 0 or abs(mem_delta) >= MEM_PROGRESS_FLOOR


def group_stalled(
    endpoint_ok: bool,
    alives: list[bool | None],
    idle_s: float,
    stall_s: float,
) -> bool:
    """Return True only when every rank is provably alive and group idle >= ``stall_s``."""
    if endpoint_ok or not alives or any(a is not True for a in alives):
        return False
    return idle_s >= stall_s


def should_stop(verdict: str, dead_grace_s: float, dead_for_s: float | None) -> bool:
    """Return True when the verdict has sufficient evidence to harvest and stop."""
    if verdict in {"dead", "stalled", "earlyoom"}:
        return True
    if verdict == "dead_candidate":
        return dead_for_s is not None and dead_for_s >= dead_grace_s
    return False


def _parse_tz_offset(raw: str) -> timezone | None:
    """Parse a timezone offset like ``Z``, ``-0500``, or ``+05:30`` into a :class:`timezone`."""
    match = _TZ_OFFSET_RE.match(raw.strip())
    if not match:
        return None
    if match.group(1) == "Z":
        return timezone.utc
    sign = 1 if match.group(2) == "+" else -1
    hours = int(match.group(3))
    minutes = int(match.group(4))
    if hours > 23 or minutes > 59:
        return None
    return timezone(timedelta(minutes=sign * (hours * 60 + minutes)))


def _parse_syslog_timestamp(
    line: str,
    *,
    reference_epoch: float,
    default_tz: timezone | None = None,
) -> float | None:
    tz = default_tz if default_tz is not None else timezone.utc
    iso_m = _ISO_TS_RE.match(line)
    if iso_m:
        raw = iso_m.group(1)
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.timestamp()

    bsd_m = _BSD_TS_RE.match(line)
    if bsd_m:
        ref_dt = datetime.fromtimestamp(reference_epoch, tz=tz)
        try:
            parsed = datetime.strptime(f"{ref_dt.year} {bsd_m.group(1)}", "%Y %b %d %H:%M:%S")
        except ValueError:
            return None
        dt = parsed.replace(tzinfo=tz)
        # Handle Dec 31 / Jan 1 syslog rollover across year boundaries.
        if dt - ref_dt > timedelta(days=180):
            try:
                dt = dt.replace(year=ref_dt.year - 1)
            except ValueError:
                pass
        elif ref_dt - dt > timedelta(days=180):
            try:
                dt = dt.replace(year=ref_dt.year + 1)
            except ValueError:
                pass
        return dt.timestamp()
    return None


def parse_earlyoom_kill(
    text: str,
    *,
    since_epoch: float | None = None,
    victims: tuple[str, ...] = EARLYOOM_VICTIMS,
    default_tz: timezone | None = None,
) -> tuple[str, str] | None:
    """Extract ``(victim, line)`` for an ``earlyoom`` SIGTERM of a serving process.

    Kernel ``Out of memory: Killed process`` lines are NOT earlyoom evidence and
    return ``None``.  When ``since_epoch`` is given and a line carries a
    parseable timestamp, entries older than ``since_epoch - 2.0`` are ignored.
    Naive ISO and BSD syslog timestamps are interpreted in ``default_tz`` (the
    remote node's local timezone when probed) rather than assuming UTC; lines
    carrying an explicit offset always honor their own offset.
    """
    latest: tuple[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or "earlyoom" not in line.lower():
            continue
        match = EARLYOOM_SIGTERM_RE.search(line)
        if not match:
            continue
        victim = match.group(1)
        if not any(token in victim.lower() for token in victims):
            continue
        if since_epoch is not None:
            ts = _parse_syslog_timestamp(
                line, reference_epoch=since_epoch, default_tz=default_tz
            )
            if ts is not None and ts < since_epoch - 2.0:
                continue
        latest = (victim, line)
    return latest


def probe_earlyoom_syslog(
    node: NodeConfig,
    since_epoch: float,
    transport: SSHTransport,
    *,
    timeout: float = 20.0,
) -> tuple[str, tuple[str, str] | None]:
    """Read ``/var/log/syslog`` first (where earlyoom logs on WOPR), else journald.

    Emits the node's local UTC offset (``date +%z``) so naive local timestamps
    in ``/var/log/syslog`` are interpreted accurately in the node's timezone.
    Returns ``("found", (victim, line))``, ``("none", None)``, or
    ``("unreadable", None)``.  Unreadable logs fail open and never kill a boot.
    """
    script = (
        'printf "__NODE_CLOCK__ %s %s\\n" "$(date +%s 2>/dev/null || true)" "$(date +%z 2>/dev/null || true)"\n'
        "if [ -r /var/log/syslog ]; then\n"
        "  matches=$(grep -i earlyoom /var/log/syslog 2>/dev/null)\n"
        "  rc=$?\n"
        '  [ "$rc" -le 1 ] || exit 1\n'
        "  printf '%s\\n' \"$matches\" | tail -n 100\n"
        "  exit 0\n"
        "fi\n"
        f"journalctl -t earlyoom --since {shlex.quote(f'@{int(since_epoch)}')} --no-pager 2>/dev/null\n"
    )
    res = transport.run(node, "sh -s", timeout=timeout, stdin_text=script)
    if res.no_probe or res.returncode != 0:
        return "unreadable", None

    node_tz: timezone | None = None
    body_lines: list[str] = []
    for raw in res.stdout.splitlines():
        if raw.startswith("__NODE_CLOCK__ "):
            parts = raw.split()
            if len(parts) >= 3:
                node_tz = _parse_tz_offset(parts[2])
            continue
        body_lines.append(raw)

    hit = parse_earlyoom_kill(
        "\n".join(body_lines),
        since_epoch=since_epoch,
        default_tz=node_tz,
    )
    return ("found", hit) if hit else ("none", None)


def read_node_mem_avail(
    node: NodeConfig,
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> float | None:
    res = transport.run(node, "cat /proc/meminfo", timeout=timeout)
    if not res.ok:
        return None
    return parse_mem_avail_pct(res.stdout)


def read_node_mem_avail_gib(
    node: NodeConfig,
    transport: SSHTransport,
    *,
    timeout: float = 15.0,
) -> float | None:
    """Read ``MemAvailable`` from a rank's ``/proc/meminfo`` in GiB, or None."""
    res = transport.run(node, "cat /proc/meminfo", timeout=timeout)
    if not res.ok:
        return None
    for line in res.stdout.splitlines():
        if not line.startswith("MemAvailable:"):
            continue
        parts = line.split()
        if len(parts) < 2:
            return None
        try:
            return int(parts[1]) / (1024 * 1024)
        except ValueError:
            return None
    return None


def harvest_serve_logs(
    ranks: list[RankTarget] | tuple[RankTarget, ...],
    log_dir: Path,
    transport: SSHTransport,
    *,
    prefix: str = "serve-reaped",
    timeout: float = 25.0,
) -> list[Path]:
    """Best-effort harvest of ``/tmp/sparkrun_serve.log`` across ALL ranks BEFORE stop."""
    log_dir.mkdir(parents=True, exist_ok=True)
    harvested: list[Path] = []
    script = (
        "f=/tmp/sparkrun_serve.log\n"
        'if [ -r "$f" ]; then\n'
        '  echo "META $(wc -c < "$f") $(stat -c %Y "$f")"\n'
        '  cat "$f"\n'
        "else\n"
        '  echo "MISSING"\n'
        "fi\n"
    )
    for rank in ranks:
        res = transport.run(
            rank.node,
            f"docker exec -i {shlex.quote(rank.container)} sh -s",
            timeout=timeout,
            stdin_text=script,
        )
        dest = log_dir / f"{prefix}-{rank.node.node_id}-{rank.container}.log"
        if res.ok and res.stdout.startswith("META "):
            lines = res.stdout.splitlines(keepends=True)
            meta = lines[0].strip()
            body = "".join(lines[1:])
            dest.write_text(f"# {meta}\n{body}", encoding="utf-8")
            harvested.append(dest)
            continue

        # Fallback: best-effort docker logs tail while container still exists.
        fb = transport.run(
            rank.node,
            f"docker logs --tail 200 {shlex.quote(rank.container)} 2>&1",
            timeout=timeout,
        )
        if fb.ok and (fb.stdout.strip() or fb.stderr.strip()):
            dest.write_text(
                f"# fallback docker logs\n{fb.stdout}{fb.stderr}",
                encoding="utf-8",
            )
            harvested.append(dest)
    return harvested


class BootWatchdog:
    """Evidence-based multi-rank boot watchdog."""

    def __init__(
        self,
        transport: SSHTransport,
        *,
        http_call: HttpRequester = default_http_call,
        stop_fn: StopCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
        sparkrun_bin: str = "sparkrun",
    ) -> None:
        self._transport = transport
        self._http_call = http_call
        self._stop_fn = stop_fn
        self._clock = clock
        self._wall_clock = wall_clock
        self._sleep = sleep_fn
        self._sparkrun_bin = sparkrun_bin

    def _stop(self, task_id: str) -> None:
        if self._stop_fn is not None:
            self._stop_fn(task_id)
        else:
            stop_sparkrun_task(task_id, self._transport, sparkrun_bin=self._sparkrun_bin)

    def wait_until_ready(
        self,
        *,
        endpoint: str,
        task_id: str,
        rank0_node: NodeConfig,
        rank0_container: str = "",
        peer_ranks: list[RankTarget] | tuple[RankTarget, ...] = (),
        log_dir: Path,
        interval_s: float = 10.0,
        dead_grace_s: float = 120.0,
        stall_s: float = 600.0,
        ready_timeout_s: float = 2250.0,
        mem_warn_pct: float = 8.0,
        serve_pattern: str = SERVE_PATTERN,
        require_inference: bool = False,
        api_key_file: str = "",
        launcher_check: LauncherStatusCallback | None = None,
        earlyoom_since_epoch: float | None = None,
        fatal_supplier: Callable[[], str | None] | None = None,
        wake: threading.Event | None = None,
        dead_confirm_s: float = 2.0,
    ) -> WatchdogResult:
        """Arm and monitor a boot until healthy, dead/stalled/earlyoom/timeout."""
        # Arm check 1: reject doubled `sparkrun_` prefix before probing anything.
        if task_id.startswith("sparkrun_"):
            raise WatchdogArmError(
                f"refusing to arm watchdog: task_id {task_id!r} already carries 'sparkrun_' prefix"
            )
        bare_tid = normalize_bare_task_id(task_id)

        try:
            running = list_running_containers(rank0_node, self._transport)
        except Exception as exc:
            raise WatchdogArmError(
                f"refusing to arm watchdog: cannot list containers on {rank0_node.node_id}: {exc}"
            ) from exc

        resolved_container = rank0_container or pick_container(running, bare_tid)
        refusal = check_arm_refusal(bare_tid, resolved_container, running)
        if refusal is not None:
            raise WatchdogArmError(f"refusing to arm watchdog: {refusal}")

        # Arm check 2: confirm every declared peer rank container is actually running.
        for peer in peer_ranks:
            try:
                peer_running = list_running_containers(peer.node, self._transport)
            except Exception as exc:
                raise WatchdogArmError(
                    f"refusing to arm watchdog: cannot list containers on peer {peer.node.node_id}: {exc}"
                ) from exc
            if peer.container not in peer_running:
                shown = ", ".join(peer_running[:5]) if peer_running else "none"
                raise WatchdogArmError(
                    f"refusing to arm watchdog: peer container {peer.container!r} is not running "
                    f"on {peer.node.node_id} at arm time (running: {shown})"
                )

        ranks: tuple[RankTarget, ...] = (
            RankTarget(rank0_node, resolved_container),
            *peer_ranks,
        )
        log_lines: list[str] = [
            f"WATCHDOG arm: task={bare_tid} container={resolved_container} "
            f"node={rank0_node.node_id} ranks={len(ranks)}"
        ]

        api_key = ""
        if require_inference:
            api_key, tried = resolve_api_key(api_key_file, ranks[0], self._transport)
            if not api_key:
                log_lines.append(
                    f"WATCHDOG: no bearer key readable at {', '.join(tried)}; "
                    "keyless refusal on /v1/models will classify as no_probe"
                )

        started_wall = self._wall_clock()
        earlyoom_since = (
            started_wall if earlyoom_since_epoch is None else float(earlyoom_since_epoch)
        )
        started_mono = self._clock()
        last_progress = started_mono
        dead_since: float | None = None
        consecutive_dead = 0
        seen_alive = False
        prev_io: dict[tuple[str, str], tuple[int, int]] = {}
        prev_log: dict[tuple[str, str], int] = {}
        mem_baseline: dict[tuple[str, str], int] = {}
        checks = 0

        while True:
            checks += 1
            unprobed_infer = False
            surface: str | None = None

            if require_inference:
                inferred, surface = probe_inference(
                    endpoint, api_key, http_call=self._http_call
                )
                unprobed_infer = inferred == "unprobed"
                ok = inferred == "ok"
                health_ok = ok or (
                    not unprobed_infer
                    and endpoint_reachable(endpoint, http_call=self._http_call)
                )
            else:
                ok = endpoint_reachable(endpoint, http_call=self._http_call)
                health_ok = ok

            samples = [
                probe_rank_serve(r, self._transport, pattern=serve_pattern)
                for r in ranks
            ]
            s0 = samples[0]
            alive0 = s0.pid_alive
            cup0 = s0.container_up

            mem_pct = read_node_mem_avail(rank0_node, self._transport)
            if mem_pct is not None and mem_pct < mem_warn_pct:
                log_lines.append(
                    f"WATCHDOG WARN: {rank0_node.node_id} mem_avail={mem_pct}% < {mem_warn_pct}%"
                )

            # Check earlyoom across ALL ranks whenever endpoint is not yet ready.
            earlyoom_status = ""
            earlyoom_hit: tuple[str, str] | None = None
            if not ok:
                for rank in ranks:
                    st, hit = probe_earlyoom_syslog(
                        rank.node, earlyoom_since, self._transport
                    )
                    if hit is not None:
                        earlyoom_status = "found"
                        earlyoom_hit = hit
                        break
                    if not earlyoom_status or st == "unreadable":
                        earlyoom_status = st

            # Arm crash-edge ONLY when rank 0 has BOTH a live process AND a non-empty
            # /tmp/sparkrun_serve.log (immune to short-lived pre_exec Python hooks).
            if alive0 is True and s0.logsize is not None and s0.logsize > 0:
                seen_alive = True

            moved = ok
            peer_moved = 0
            unprobeable = 0
            delta0 = log_delta0 = mem_delta0 = -1

            for idx, (rank, sample) in enumerate(zip(ranks, samples)):
                if sample.pid_alive is None:
                    unprobeable += 1
                key = (rank.node.node_id, rank.container)
                rd = rl = rm = -1
                if sample.io is not None:
                    if key in prev_io:
                        rd = (sample.io[0] - prev_io[key][0]) + (sample.io[1] - prev_io[key][1])
                    prev_io[key] = sample.io
                if sample.logsize is not None:
                    if key in prev_log:
                        rl = sample.logsize - prev_log[key]
                    prev_log[key] = sample.logsize
                if sample.mem_bytes is not None:
                    if key not in mem_baseline:
                        mem_baseline[key] = sample.mem_bytes
                    else:
                        rm = sample.mem_bytes - mem_baseline[key]
                        if abs(rm) >= MEM_PROGRESS_FLOOR:
                            mem_baseline[key] = sample.mem_bytes
                if progressed(False, rd, rl, rm):
                    moved = True
                    if idx > 0:
                        peer_moved += 1
                if idx == 0:
                    delta0, log_delta0, mem_delta0 = rd, rl, rm

            # Only observed absences increment `consecutive_dead`; `no_probe` (`None`) resets.
            if alive0 is False and not ok:
                consecutive_dead += 1
            else:
                consecutive_dead = 0

            streamed_fatal = fatal_supplier() if fatal_supplier is not None else None
            fatal = s0.fatal or streamed_fatal
            verdict = decide_verdict(
                ok,
                alive0,
                consecutive_dead,
                seen_alive=seen_alive,
                fatal=fatal,
            )
            if verdict == "dead_candidate" and alive0 is False and cup0 and health_ok and not seen_alive:
                verdict = "loading"

            now_mono = self._clock()
            elapsed_s = now_mono - started_mono
            if moved:
                last_progress = now_mono
            idle_s = now_mono - last_progress

            if group_stalled(ok, [s.pid_alive for s in samples], idle_s, stall_s):
                verdict = "stalled"

            if unprobed_infer:
                verdict = "no_probe"

            if earlyoom_hit is not None:
                verdict = "earlyoom"

            log_lines.append(
                f"WATCHDOG t={int(elapsed_s)}s verdict={verdict} "
                f"endpoint={'unprobed' if unprobed_infer else 'ok' if ok else 'down'} "
                f"serve_pid={'alive' if alive0 is True else 'gone' if alive0 is False else 'unprobed'} "
                f"io_delta={delta0} log_delta={log_delta0} mem_delta={mem_delta0} "
                f"mem_avail={'unreadable' if mem_pct is None else f'{mem_pct}%'} "
                f"idle={int(idle_s)}s ranks={len(ranks)} peer_moved={peer_moved} "
                f"unprobeable={unprobeable}"
                + (f" earlyoom={earlyoom_status}" if earlyoom_status else "")
                + (f" surface={surface}" if ok and surface else "")
            )

            if verdict == "dead_candidate":
                if dead_since is None:
                    dead_since = now_mono
            else:
                dead_since = None
            dead_for_s = None if dead_since is None else now_mono - dead_since

            if verdict == "healthy":
                self._write_log_file(log_dir, bare_tid, log_lines)
                return WatchdogResult(
                    verdict="healthy",
                    task_id=bare_tid,
                    ranks=ranks,
                    elapsed_s=elapsed_s,
                    oom_verdict="unknown",
                    surface=surface,
                    stopped=False,
                    checks=checks,
                    log_lines=tuple(log_lines),
                )

            if should_stop(verdict, dead_grace_s, dead_for_s):
                harvested = harvest_serve_logs(ranks, log_dir, self._transport)
                self._stop(bare_tid)
                self._write_log_file(log_dir, bare_tid, log_lines)
                return WatchdogResult(
                    verdict=verdict,
                    task_id=bare_tid,
                    ranks=ranks,
                    elapsed_s=elapsed_s,
                    oom_verdict="earlyoom-terminated" if verdict == "earlyoom" else "unknown",
                    surface=surface,
                    stopped=True,
                    earlyoom_line=earlyoom_hit[1] if earlyoom_hit else "",
                    fatal_line=fatal or "",
                    harvested_logs=tuple(str(p) for p in harvested),
                    checks=checks,
                    detail=(
                        f"earlyoom killed {earlyoom_hit[0]}"
                        if earlyoom_hit
                        else fatal or verdict
                    ),
                    log_lines=tuple(log_lines),
                )

            # Check if the `sparkrun run` launcher exited non-zero before readiness.
            if launcher_check is not None:
                l_running, l_rc, l_tail = launcher_check()
                if not l_running and l_rc is not None and l_rc != 0:
                    log_lines.append(
                        f"WATCHDOG: launcher exited rc={l_rc} before readiness: {l_tail}"
                    )
                    harvested = harvest_serve_logs(ranks, log_dir, self._transport)
                    self._stop(bare_tid)
                    self._write_log_file(log_dir, bare_tid, log_lines)
                    return WatchdogResult(
                        verdict="launcher_exited",
                        task_id=bare_tid,
                        ranks=ranks,
                        elapsed_s=elapsed_s,
                        oom_verdict="unknown",
                        stopped=True,
                        harvested_logs=tuple(str(p) for p in harvested),
                        checks=checks,
                        detail=f"launcher exited rc={l_rc}: {l_tail}",
                        log_lines=tuple(log_lines),
                    )

            if elapsed_s >= ready_timeout_s:
                log_lines.append(
                    f"WATCHDOG: readiness ceiling {ready_timeout_s:.0f}s exceeded; harvesting and stopping"
                )
                harvested = harvest_serve_logs(ranks, log_dir, self._transport)
                self._stop(bare_tid)
                self._write_log_file(log_dir, bare_tid, log_lines)
                return WatchdogResult(
                    verdict="timeout",
                    task_id=bare_tid,
                    ranks=ranks,
                    elapsed_s=elapsed_s,
                    oom_verdict="unknown",
                    stopped=True,
                    harvested_logs=tuple(str(p) for p in harvested),
                    checks=checks,
                    detail=f"readiness timeout after {ready_timeout_s:.0f}s",
                    log_lines=tuple(log_lines),
                )

            delay = dead_confirm_s if (fatal and verdict == "dead_candidate") else interval_s
            if wake is not None and fatal:
                # A streamed fatal already arrived: run the second absence probe now
                # (the two-observation rule still gates the stop).
                wake.wait(0.0)
                wake.clear()
            else:
                self._sleep(delay)

    @staticmethod
    def _write_log_file(log_dir: Path, task_id: str, lines: list[str]) -> Path:
        log_dir.mkdir(parents=True, exist_ok=True)
        dest = log_dir / f"watchdog-{task_id}.log"
        dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return dest
