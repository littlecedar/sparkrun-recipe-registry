"""Non-interactive batch SSH client and streaming tar-over-SSH helpers.

Transport failures (timeouts, connection drops, OpenSSH exit code 255, missing
binary) are strictly separated from remote command exit codes via
``SSHResult.no_probe`` so callers never mistake a broken transport probe for a
negative cluster fact (such as a dead serving process or an empty node).
"""

from __future__ import annotations

import io
import os
import posixpath
import shlex
import subprocess
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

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

    @property
    def no_probe(self) -> bool:
        """True when SSH transport failed rather than the remote command exiting."""
        return bool(self.transport_error) or self.timed_out or self.returncode is None

    @property
    def ok(self) -> bool:
        """True only when transport succeeded and the remote command exited 0."""
        return not self.no_probe and self.returncode == 0


def validate_remote_stage_path(remote_path: str) -> str:
    """Validate that a remote staging path is safe and never references the registry repo."""
    raw = remote_path.strip()
    if not raw or any(ch.isspace() for ch in raw) or "\x00" in raw:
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
