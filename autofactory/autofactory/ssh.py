"""Non-interactive batch SSH client and streaming tar-over-SSH helpers.

Transport failures (timeouts, connection drops, OpenSSH exit code 255, missing
binary) are strictly separated from remote command exit codes via
``SSHResult.no_probe`` so callers never mistake a broken transport probe for a
negative cluster fact (such as a dead serving process or an empty node).
"""

from __future__ import annotations

from collections import deque
import io
import os
import posixpath
import queue
import shlex
import signal
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator, Protocol, runtime_checkable

from .config import ClusterConfig, FleetConfig, NodeConfig
from .models import AutofactoryError

_FORBIDDEN_REMOTE_PATH_TOKEN = "sparkrun-recipe-registry"
_UNSAFE_REMOTE_DIRS = frozenset({"", "/", "~", "~/", ".", ".."})


class SSHError(AutofactoryError):
    """Base error for SSH command or transfer validation failures."""


class SSHTransportError(SSHError):
    """Raised when an SSH transport error prevents executing or transferring."""


@dataclass(frozen=True)
class SSHResult:
    """Structured result of a single remote SSH command or transfer."""

    host: str
    command: str
    returncode: int | None
    stdout: str
    stderr: str
    transport_error: str = ""
    timed_out: bool = False
    duration_s: float = 0.0
    remote_cleanup_state: str = ""
    remote_cleanup_detail: str = ""

    @property
    def no_probe(self) -> bool:
        """True when SSH transport failed rather than the remote command exiting."""
        return bool(self.transport_error) or self.timed_out or self.returncode is None

    @property
    def ok(self) -> bool:
        """True only when transport succeeded and the remote command exited 0."""
        return not self.no_probe and self.returncode == 0


# PGID stop states that prove no owned process in the recorded group can still
# be running. ``alive``, an empty state, and any transport failure are
# unconfirmed: callers must fail closed instead of assuming cleanup.
CONFIRMED_CLEANUP_STATES = frozenset(
    {
        "already_gone",
        "no_pid",
        "no_marker",
        "terminated",
        "killed",
        "boot_mismatch",
        "pid_reused",
    }
)


def cleanup_confirmed(state: str) -> bool:
    """True only for a stop state that proves the recorded process group is gone."""
    return str(state or "").strip() in CONFIRMED_CLEANUP_STATES


@dataclass(frozen=True)
class PgidStopResult:
    """Outcome of TERM -> KILL verification for a recorded process group."""

    stopped: bool
    state: str
    pgid: int | None = None
    detail: str = ""


def _confirmed_stop_state(state: str) -> str:
    return (
        f'echo "STATE={state}"\n'
        'if [ "$clean" = 1 ]; then rm -rf -- "$d"; fi\n'
        "exit 0\n"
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
    missing_state: str = "no_stage_dir",
    remove_marker_dir: bool = False,
) -> str:
    """Build a POSIX shell script to TERM -> KILL an isolated process group and verify exit.

    The script validates the recorded boot id and process starttime before
    signalling anything, so a recycled PID or a rebooted host is reported as
    ``pid_reused``/``boot_mismatch`` instead of killing an unrelated process.
    """
    dir_q = shlex.quote(remote_dir)
    pgid_q = shlex.quote(pgid_file)
    pid_q = shlex.quote(pid_fallback_file)
    boot_q = shlex.quote(boot_file)
    start_q = shlex.quote(start_file)
    clean = "1" if remove_marker_dir else "0"
    return (
        f"d={dir_q}\n"
        f"clean={clean}\n"
        'if [ ! -d "$d" ]; then '
        f"# legacy STATE=no_stage_dir spells the same absent marker directory\n"
        f"{_confirmed_stop_state(missing_state)}"
        "fi\n"
        f'pgid=$(cat "$d"/{pgid_q} 2>/dev/null || cat "$d"/{pid_q} 2>/dev/null || true)\n'
        'case "$pgid" in ""|*[!0-9]*|0) '
        f"{_confirmed_stop_state('no_pid')}"
        ";; esac\n"
        'echo "PGID=$pgid"\n'
        f'saved_boot=$(cat "$d"/{boot_q} 2>/dev/null || true)\n'
        'cur_boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
        'if [ -n "$saved_boot" ] && [ -n "$cur_boot" ] && [ "$saved_boot" != "$cur_boot" ]; then\n'
        f"  {_confirmed_stop_state('boot_mismatch')}"
        "fi\n"
        f'saved_start=$(cat "$d"/{start_q} 2>/dev/null || true)\n'
        'if [ -n "$saved_start" ] && [ -r "/proc/$pgid/stat" ]; then\n'
        '  cur_start=$(awk \'{sub(/^.*\\) /, ""); print $20}\' "/proc/$pgid/stat" 2>/dev/null || true)\n'
        '  if [ -n "$cur_start" ] && [ "$cur_start" != "$saved_start" ]; then\n'
        f"    {_confirmed_stop_state('pid_reused')}"
        "  fi\n"
        "fi\n"
        'if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        f"  {_confirmed_stop_state('already_gone')}"
        "fi\n"
        'kill -TERM -"$pgid" 2>/dev/null || true\n'
        "i=0\n"
        f'while [ "$i" -lt {int(term_wait_steps)} ]; do\n'
        '  if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        f"    {_confirmed_stop_state('terminated')}"
        "  fi\n"
        "  sleep 0.2\n"
        "  i=$((i + 1))\n"
        "done\n"
        'kill -KILL -"$pgid" 2>/dev/null || true\n'
        "i=0\n"
        f'while [ "$i" -lt {int(kill_wait_steps)} ]; do\n'
        '  if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        f"    {_confirmed_stop_state('killed')}"
        "  fi\n"
        "  sleep 0.2\n"
        "  i=$((i + 1))\n"
        "done\n"
        'if ! kill -0 -"$pgid" 2>/dev/null; then\n'
        f"  {_confirmed_stop_state('killed')}"
        "fi\n"
        'echo "STATE=alive"\n'
        "exit 1\n"
    )


def parse_pgid_stop_output(
    res: SSHResult,
    *,
    label: str = "process group",
    ok_states: frozenset[str] = CONFIRMED_CLEANUP_STATES,
) -> PgidStopResult:
    """Parse stdout/exit of :func:`build_stop_pgid_script` fail-closed."""
    if res.no_probe:
        return PgidStopResult(
            stopped=False,
            state="no_probe",
            detail=res.transport_error or f"ssh no_probe stopping {label}",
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
    if state in ok_states and res.returncode == 0:
        return PgidStopResult(stopped=True, state=state, pgid=pgid)
    if state == "alive":
        return PgidStopResult(
            stopped=False,
            state="alive",
            pgid=pgid,
            detail=f"{label} process group {pgid} survived TERM and KILL",
        )
    detail = (res.stderr or res.stdout).strip()[:200] or f"rc={res.returncode}"
    return PgidStopResult(
        stopped=False,
        state=state or "unverified",
        pgid=pgid,
        detail=f"{label} stop unverified (state={state or 'missing'}): {detail}",
    )


def build_owned_run_script(command: str, marker_dir: str) -> str:
    """Wrap ``command`` in a foreground session whose PGID/identity markers are recorded.

    The command inherits stdin/stdout/stderr and its exit code so callers see
    normal output. A normal exit records ``launch.rc`` and removes the identity
    markers; a killed/timed-out run leaves them for a later verified PGID stop.
    """
    marker_q = shlex.quote(marker_dir)
    cmd_q = shlex.quote(command)
    inner_body = (
        'd="$1"; cmd="$2"\n'
        "pgid=$$\n"
        'boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)\n'
        'start=$(awk \'{sub(/^.*\\) /, ""); print $20}\' "/proc/$pgid/stat" 2>/dev/null || true)\n'
        'printf "%s\\n" "$pgid" > "$d/launch.pgid"\n'
        '[ -n "$boot" ] && printf "%s\\n" "$boot" > "$d/launch.boot" || true\n'
        '[ -n "$start" ] && printf "%s\\n" "$start" > "$d/launch.start" || true\n'
        'bash -c "$cmd"\n'
        "rc=$?\n"
        'printf "%s\\n" "$rc" > "$d/launch.rc"\n'
        'rm -f "$d/launch.pgid" "$d/launch.boot" "$d/launch.start"\n'
        'exit "$rc"\n'
    )
    return (
        f"d={marker_q}\n"
        'mkdir -p -- "$d" || exit 1\n'
        'rm -f "$d/launch.pgid" "$d/launch.boot" "$d/launch.start" "$d/launch.rc"\n'
        "if ! setsid --wait true 2>/dev/null; then\n"
        '  echo "owned run requires setsid --wait; refusing to detach silently" >&2\n'
        "  exit 127\n"
        "fi\n"
        f"setsid --wait bash -c {shlex.quote(inner_body)} _ \"$d\" {cmd_q}\n"
        "rc=$?\n"
        'exit "$rc"\n'
    )


def run_head_owned(
    transport: SSHTransport,
    command: str,
    *,
    timeout: float,
    marker_dir: str,
    cleanup_timeout: float = 20.0,
) -> SSHResult:
    """Run ``command`` on the head under a recorded owned process group.

    A transport failure, timeout, or missing return code is treated as possibly
    leaving the remote process group alive. One bounded stop call TERM -> KILLs
    only the verified recorded group and records ``remote_cleanup_state``/
    ``remote_cleanup_detail`` on the returned :class:`SSHResult`, preserving the
    original timeout/transport fields.
    """
    wrapped = build_owned_run_script(command, marker_dir)
    res = transport.run_head(wrapped, timeout=timeout)
    if not (res.timed_out or res.returncode is None or res.no_probe):
        return res
    stop_script = build_stop_pgid_script(
        marker_dir,
        missing_state="no_marker",
        remove_marker_dir=True,
    )
    try:
        stop_res = transport.run_head(stop_script, timeout=cleanup_timeout)
    except Exception as exc:  # noqa: BLE001 - cleanup failure is unconfirmed, never success
        stop_res = SSHResult(
            host=res.host,
            command=stop_script,
            returncode=None,
            stdout="",
            stderr="",
            transport_error=f"{type(exc).__name__}: {exc}",
            timed_out=False,
        )
    parsed = parse_pgid_stop_output(stop_res, label="owned benchmark process group")
    cleanup_state = parsed.state
    if not parsed.stopped and cleanup_confirmed(cleanup_state):
        # A confirmed label with a non-zero exit is still unverified evidence.
        cleanup_state = "unverified"
    detail_parts: list[str] = []
    if parsed.pgid is not None:
        detail_parts.append(f"pgid={parsed.pgid}")
    if parsed.detail:
        detail_parts.append(parsed.detail)
    detail = "; ".join(detail_parts)
    return replace(
        res,
        remote_cleanup_state=cleanup_state,
        remote_cleanup_detail=detail,
    )


@dataclass(frozen=True)
class SSHStreamLine:
    """One decoded stdout line from a long-lived remote stream."""

    text: str
    nbytes: int
    at: float


class SSHStreamError(SSHError):
    """Typed failure of a streaming SSH command (never a silent hang)."""

    def __init__(self, kind: str, detail: str, *, returncode: int | None = None) -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail
        self.returncode = returncode

    @property
    def no_probe(self) -> bool:
        """True when the transport failed rather than the remote command exiting."""
        return self.kind in {"unreachable", "idle_timeout", "wall_timeout"}


class SSHStream:
    """Iterator of :class:`SSHStreamLine` over one long-lived ``ssh`` process.

    Server-to-client only: stdout is line-split with exact byte counts; stderr is
    kept in a bounded tail. ``close()`` may be called from any thread and kills the
    process group (TERM then KILL) so no child survives teardown.
    """

    _SENTINEL = object()

    def __init__(
        self,
        argv: list[str],
        *,
        host: str,
        command: str,
        timeout_s: float | None = None,
        idle_timeout_s: float = 300.0,
        stderr_tail_lines: int = 200,
    ) -> None:
        self.host = host
        self.command = command
        self.timeout_s = timeout_s
        self.idle_timeout_s = idle_timeout_s
        self.started_at = time.monotonic()
        self._queue: queue.Queue = queue.Queue()
        self._stderr: deque[str] = deque(maxlen=stderr_tail_lines)
        self._closed = threading.Event()
        self._finished = threading.Event()
        self.returncode: int | None = None
        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self._stdout_thread = threading.Thread(
            target=self._read_stdout, name=f"ssh-stream-out-{os.getpid()}", daemon=True
        )
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name=f"ssh-stream-err-{os.getpid()}", daemon=True
        )
        self._stdout_thread.start()
        self._stderr_thread.start()

    # -- reader threads -----------------------------------------------------
    def _read_stdout(self) -> None:
        stream = self._proc.stdout
        assert stream is not None
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                self._queue.put(
                    SSHStreamLine(text=text, nbytes=len(raw), at=time.monotonic())
                )
        finally:
            try:
                rc = self._proc.wait()
            except Exception:  # noqa: BLE001 - never lose the sentinel
                rc = None
            self.returncode = rc
            self._finished.set()
            self._queue.put(self._SENTINEL)

    def _read_stderr(self) -> None:
        stream = self._proc.stderr
        if stream is None:
            return
        try:
            while True:
                raw = stream.readline()
                if not raw:
                    break
                self._stderr.append(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
        except Exception:  # noqa: BLE001 - stderr is best effort
            return

    # -- iteration ----------------------------------------------------------
    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)

    def __iter__(self) -> Iterator[SSHStreamLine]:
        return self

    def __next__(self) -> SSHStreamLine:
        while True:
            if self._closed.is_set():
                raise SSHStreamError("cancelled", "stream closed")
            now = time.monotonic()
            idle_left = self.idle_timeout_s - (
                now - max(self.started_at, getattr(self, "_last_activity", self.started_at))
            )
            wall_left = (
                None if self.timeout_s is None else self.timeout_s - (now - self.started_at)
            )
            timeouts = [t for t in (idle_left, wall_left) if t is not None]
            wait = min(timeouts) if timeouts else None
            if wait is not None and wait <= 0:
                self._terminate()
                if wall_left is not None and wall_left <= 0:
                    raise SSHStreamError(
                        "wall_timeout", f"stream exceeded {self.timeout_s:.0f}s"
                    ) from None
                raise SSHStreamError(
                    "idle_timeout", f"no output for {self.idle_timeout_s:.0f}s"
                ) from None
            try:
                item = self._queue.get(timeout=wait)
            except queue.Empty:
                if self._closed.is_set():
                    raise SSHStreamError("cancelled", "stream closed") from None
                if wall_left is not None and wall_left <= 0:
                    self._terminate()
                    raise SSHStreamError(
                        "wall_timeout", f"stream exceeded {self.timeout_s:.0f}s"
                    ) from None
                self._terminate()
                raise SSHStreamError(
                    "idle_timeout", f"no output for {self.idle_timeout_s:.0f}s"
                ) from None
            if item is self._SENTINEL:
                if self._closed.is_set():
                    raise SSHStreamError("cancelled", "stream closed")
                # stderr is drained by its own thread, and the exit sentinel can be
                # queued before that thread has appended "connect: refused": the
                # typed detail then fell back to "ssh exit 255" (gate run
                # 48467127674). The process is gone, so its pipe reaches EOF; wait
                # for the reader (bounded) before reading the tail.
                self._stderr_thread.join(timeout=2.0)
                rc = self.returncode
                if rc == 255:
                    raise SSHStreamError(
                        "unreachable", self.stderr_tail.strip() or "ssh exit 255", returncode=rc
                    )
                if rc not in (None, 0):
                    self._closed.set()
                    raise SSHStreamError(
                        "remote_error",
                        self.stderr_tail.strip() or f"remote command exited {rc}",
                        returncode=rc,
                    )
                raise StopIteration
            assert isinstance(item, SSHStreamLine)
            self._last_activity = time.monotonic()
            return item

    # -- lifecycle ----------------------------------------------------------
    def _terminate(self, grace_s: float = 2.0) -> None:
        if self._finished.is_set():
            return
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            self._proc.wait(timeout=grace_s)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            os.killpg(os.getpgid(self._proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        try:
            self._proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            pass

    def close(self, grace_s: float = 2.0) -> None:
        """Cancel the stream, kill its process group, and join readers."""
        if self._closed.is_set():
            return
        self._closed.set()
        self._terminate(grace_s)
        for thread in (self._stdout_thread, self._stderr_thread):
            thread.join(timeout=grace_s)
        for pipe in (self._proc.stdout, self._proc.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass
        self._queue.put(self._SENTINEL)

    def __enter__(self) -> "SSHStream":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def validate_remote_stage_path(remote_path: str) -> str:
    """Validate that a remote staging path is safe and never references the registry repo."""
    raw = remote_path.strip()
    # Whitespace is safe: every remote command quotes this path through
    # ``remote_shell_path``. NUL and control characters are not.
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise SSHError(f"unsafe remote path: {remote_path!r}")
    if raw in _UNSAFE_REMOTE_DIRS:
        raise SSHError(f"refusing top-level or empty remote path: {remote_path!r}")
    if _FORBIDDEN_REMOTE_PATH_TOKEN in raw:
        raise SSHError(
            f"remote path must not reference {_FORBIDDEN_REMOTE_PATH_TOKEN!r}: {remote_path!r}"
        )
    parts = raw.split("/")
    if ".." in parts:
        raise SSHError(f"remote path must not contain '..': {remote_path!r}")
    if raw.startswith("-"):
        raise SSHError(f"remote path must not start with '-': {remote_path!r}")
    return raw.rstrip("/")


def remote_shell_path(remote_path: str) -> str:
    """Convert a validated remote path into a safely quoted POSIX shell expression.

    Preserves ``~/`` expansion via ``"$HOME"/<quoted-suffix>`` while quoting
    every literal path component to prevent word-splitting or injection.
    """
    cleaned = validate_remote_stage_path(remote_path)
    if cleaned.startswith("~/"):
        suffix = cleaned[2:].lstrip("/")
        if not suffix:
            raise SSHError(f"refusing bare home directory path: {remote_path!r}")
        return f'"$HOME"/{shlex.quote(suffix)}'
    if not cleaned.startswith("/"):
        raise SSHError(f"remote path must be absolute or start with '~/': {remote_path!r}")
    return shlex.quote(cleaned)


def _validate_tar_relpath(relpath: str) -> str:
    if not relpath or relpath.startswith("/") or "\x00" in relpath:
        raise SSHError(f"unsafe relative tar member path: {relpath!r}")
    parts = relpath.split("/")
    if ".." in parts:
        raise SSHError(f"unsafe relative tar member path: {relpath!r}")
    norm = posixpath.normpath(relpath)
    if norm in {"", ".", ".."} or norm.startswith("../") or norm.startswith("/"):
        raise SSHError(f"unsafe relative tar member path: {relpath!r}")
    return norm


def build_tar_gz_from_entries(
    entries: dict[str, bytes | tuple[bytes, int]],
) -> bytes:
    """Pack an in-memory mapping of ``relpath -> bytes | (bytes, mode)`` into tar.gz."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for raw_path in sorted(entries.keys()):
            rel = _validate_tar_relpath(raw_path)
            payload = entries[raw_path]
            if isinstance(payload, tuple):
                data, mode = payload
            else:
                data, mode = payload, 0o644
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mode = mode & 0o777
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def build_tar_gz_from_dir(local_dir: Path) -> bytes:
    """Pack a local directory tree into tar.gz, refusing escaping symlinks."""
    root = local_dir.resolve()
    if not root.is_dir():
        raise SSHError(f"local bundle directory does not exist: {local_dir}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                target = path.resolve()
                try:
                    target.relative_to(root)
                except ValueError as exc:
                    raise SSHError(
                        f"refusing symlink escaping bundle root: {path} -> {target}"
                    ) from exc
            if path.is_dir():
                continue
            rel = _validate_tar_relpath(path.relative_to(root).as_posix())
            data = path.read_bytes()
            mode = path.stat().st_mode & 0o777
            info = tarfile.TarInfo(name=rel)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def extract_tar_gz_safely(archive_bytes: bytes, dest_dir: Path) -> list[Path]:
    """Safely extract a tar.gz stream into ``dest_dir``, blocking path traversal."""
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    try:
        tf_ctx = tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz")
    except tarfile.TarError as exc:
        raise SSHTransportError(f"invalid tar.gz stream from remote host: {exc}") from exc

    with tf_ctx as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise SSHError(
                    f"refusing non-regular tar member during receipt download: {member.name!r}"
                )
            raw_name = member.name
            if raw_name in {".", "./"}:
                continue
            if raw_name.startswith("/"):
                raise SSHError(f"refusing absolute tar member path: {member.name!r}")
            while raw_name.startswith("./"):
                raw_name = raw_name[2:]
            if not raw_name:
                continue
            rel = _validate_tar_relpath(raw_name)
            target = (dest_root / rel).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError as exc:
                raise SSHError(f"tar member escapes destination directory: {member.name!r}") from exc
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is None:
                continue
            target.write_bytes(src.read())
            extracted.append(target)
    return extracted


@runtime_checkable
class SSHTransport(Protocol):
    """Abstract SSH transport implemented by :class:`SSHClient` and test fakes."""

    @property
    def fleet_config(self) -> FleetConfig: ...

    def run(
        self,
        node: NodeConfig | str,
        command: str,
        *,
        timeout: float = 30.0,
        stdin_text: str | None = None,
    ) -> SSHResult: ...

    def run_head(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        stdin_text: str | None = None,
    ) -> SSHResult: ...

    def stream_lines(
        self,
        node: NodeConfig | str,
        command: str,
        *,
        timeout_s: float | None = None,
        idle_timeout_s: float = 300.0,
    ) -> SSHStream: ...

    def upload_bytes_tar(
        self,
        entries: dict[str, bytes | tuple[bytes, int]],
        remote_dir: str,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult: ...

    def upload_bundle(
        self,
        local_dir: Path,
        remote_dir: str,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult: ...

    def download_dir(
        self,
        remote_dir: str,
        local_dir: Path,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult: ...


class SSHClient:
    """Non-interactive batch OpenSSH client for head and worker WOPR nodes."""

    def __init__(self, fleet_config: FleetConfig, *, ssh_binary: str = "ssh") -> None:
        self._fleet_config = fleet_config
        self._ssh_binary = ssh_binary

    @property
    def fleet_config(self) -> FleetConfig:
        return self._fleet_config

    def resolve_node(self, node: NodeConfig | str) -> NodeConfig:
        if isinstance(node, NodeConfig):
            return node
        for candidate in self._fleet_config.nodes:
            if candidate.node_id == node or candidate.host == node or candidate.effective_ssh_host == node:
                return candidate
        raise SSHError(f"unknown target node for SSH: {node!r}")

    def build_ssh_argv(
        self,
        node: NodeConfig,
        remote_command: str,
        *,
        has_stdin: bool = False,
    ) -> list[str]:
        cluster: ClusterConfig = self._fleet_config.cluster
        target_host = node.effective_ssh_host
        if not target_host or target_host.startswith(".") or target_host.startswith("-"):
            raise SSHError(f"unsafe SSH target host: {target_host!r}")
        argv = [
            self._ssh_binary,
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={cluster.ssh_connect_timeout_s}",
            "-o",
            f"ServerAliveInterval={cluster.ssh_server_alive_interval_s}",
            "-o",
            f"ServerAliveCountMax={cluster.ssh_server_alive_count_max}",
            "-o",
            "LogLevel=ERROR",
            "-p",
            str(node.ssh_port),
        ]
        if cluster.ssh_identity_file is not None:
            argv.extend(["-i", str(cluster.ssh_identity_file)])
        if not has_stdin:
            argv.append("-n")
        argv.extend(["--", f"{cluster.ssh_user}@{target_host}", remote_command])
        return argv

    def run(
        self,
        node: NodeConfig | str,
        command: str,
        *,
        timeout: float = 30.0,
        stdin_text: str | None = None,
    ) -> SSHResult:
        node_cfg = self.resolve_node(node)
        argv = self.build_ssh_argv(node_cfg, command, has_stdin=stdin_text is not None)
        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
            err = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
            return SSHResult(
                host=node_cfg.host,
                command=command,
                returncode=None,
                stdout=out,
                stderr=err,
                transport_error=f"ssh command timed out after {timeout:.1f}s",
                timed_out=True,
                duration_s=time.monotonic() - started,
            )
        except OSError as exc:
            return SSHResult(
                host=node_cfg.host,
                command=command,
                returncode=None,
                stdout="",
                stderr="",
                transport_error=f"ssh exec error: {exc}",
                timed_out=False,
                duration_s=time.monotonic() - started,
            )

        duration = time.monotonic() - started
        if proc.returncode == 255:
            detail = (proc.stderr or "").strip() or "ssh transport failure (exit 255)"
            return SSHResult(
                host=node_cfg.host,
                command=command,
                returncode=255,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                transport_error=detail,
                timed_out=False,
                duration_s=duration,
            )
        return SSHResult(
            host=node_cfg.host,
            command=command,
            returncode=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            transport_error="",
            timed_out=False,
            duration_s=duration,
        )

    def run_head(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        stdin_text: str | None = None,
    ) -> SSHResult:
        return self.run(
            self._fleet_config.head_node,
            command,
            timeout=timeout,
            stdin_text=stdin_text,
        )

    def stream_lines(
        self,
        node: NodeConfig | str,
        command: str,
        *,
        timeout_s: float | None = None,
        idle_timeout_s: float = 300.0,
    ) -> SSHStream:
        node_cfg = self.resolve_node(node)
        argv = self.build_ssh_argv(node_cfg, command)
        return SSHStream(
            argv,
            host=node_cfg.host,
            command=command,
            timeout_s=timeout_s,
            idle_timeout_s=idle_timeout_s,
        )

    def _run_binary(
        self,
        node_cfg: NodeConfig,
        command: str,
        *,
        stdin_bytes: bytes | None = None,
        timeout: float = 120.0,
    ) -> tuple[SSHResult, bytes]:
        argv = self.build_ssh_argv(node_cfg, command, has_stdin=stdin_bytes is not None)
        started = time.monotonic()
        try:
            proc = subprocess.run(
                argv,
                input=stdin_bytes,
                capture_output=True,
                text=False,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            err_b = exc.stderr if isinstance(exc.stderr, bytes) else (exc.stderr or "").encode("utf-8", errors="replace")
            return (
                SSHResult(
                    host=node_cfg.host,
                    command=command,
                    returncode=None,
                    stdout="",
                    stderr=err_b.decode("utf-8", errors="replace"),
                    transport_error=f"ssh transfer timed out after {timeout:.1f}s",
                    timed_out=True,
                    duration_s=time.monotonic() - started,
                ),
                b"",
            )
        except OSError as exc:
            return (
                SSHResult(
                    host=node_cfg.host,
                    command=command,
                    returncode=None,
                    stdout="",
                    stderr="",
                    transport_error=f"ssh transfer exec error: {exc}",
                    timed_out=False,
                    duration_s=time.monotonic() - started,
                ),
                b"",
            )

        duration = time.monotonic() - started
        raw_out = proc.stdout or b""
        err_text = (proc.stderr or b"").decode("utf-8", errors="replace")
        if proc.returncode == 255:
            return (
                SSHResult(
                    host=node_cfg.host,
                    command=command,
                    returncode=255,
                    stdout="",
                    stderr=err_text,
                    transport_error=err_text.strip() or "ssh transfer transport failure (exit 255)",
                    timed_out=False,
                    duration_s=duration,
                ),
                b"",
            )
        return (
            SSHResult(
                host=node_cfg.host,
                command=command,
                returncode=proc.returncode,
                stdout="",
                stderr=err_text,
                transport_error="",
                timed_out=False,
                duration_s=duration,
            ),
            raw_out,
        )

    def upload_bytes_tar(
        self,
        entries: dict[str, bytes | tuple[bytes, int]],
        remote_dir: str,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult:
        """Stream an in-memory tar.gz bundle to ``remote_dir`` over SSH."""
        target = node if node is not None else self._fleet_config.head_node
        dest_expr = remote_shell_path(remote_dir)
        archive = build_tar_gz_from_entries(entries)
        remote_cmd = f"dest={dest_expr} && mkdir -p \"$dest\" && tar -xzf - -C \"$dest\""
        res, _ = self._run_binary(target, remote_cmd, stdin_bytes=archive, timeout=timeout)
        return res

    def upload_bundle(
        self,
        local_dir: Path,
        remote_dir: str,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult:
        """Stream a local directory tree to ``remote_dir`` over tar-over-SSH."""
        target = node if node is not None else self._fleet_config.head_node
        dest_expr = remote_shell_path(remote_dir)
        archive = build_tar_gz_from_dir(local_dir)
        remote_cmd = f"dest={dest_expr} && mkdir -p \"$dest\" && tar -xzf - -C \"$dest\""
        res, _ = self._run_binary(target, remote_cmd, stdin_bytes=archive, timeout=timeout)
        return res

    def download_dir(
        self,
        remote_dir: str,
        local_dir: Path,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult:
        """Stream ``remote_dir`` back to ``local_dir`` via tar-over-SSH."""
        target = node if node is not None else self._fleet_config.head_node
        src_expr = remote_shell_path(remote_dir)
        remote_cmd = (
            f"src={src_expr}; "
            'if [ -d "$src" ]; then tar -czf - -C "$src" .; '
            'else echo "remote directory missing: $src" >&2; exit 2; fi'
        )
        res, raw_out = self._run_binary(target, remote_cmd, stdin_bytes=None, timeout=timeout)
        if not res.ok:
            return res
        extract_tar_gz_safely(raw_out, local_dir)
        return res
