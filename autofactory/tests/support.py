"""Shared fake SSH, fake Docker/sparkrun, fake clock, and mock OpenAI HTTP helpers.

All fixture host addresses use RFC 5737 TEST-NET-2 (``198.51.100.30``–``.35``)
and neutral node IDs (``node-30``–``node-35``) so no RFC1918 or real cluster
hostnames ever enter tracked files.
"""

from __future__ import annotations

import http.server
import io
import json
import shlex
import tarfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from autofactory.api import FactoryAPI
from autofactory.benchmarks.working_conditions import (
    combine_working_conditions,
    make_preheat_record,
)
from autofactory.config import ClusterConfig, FleetConfig, NodeConfig
from autofactory.logs import MAX_LINES, LogFollower
from autofactory.models import NodeRole
from autofactory.ssh import (
    SSHResult,
    build_tar_gz_from_dir,
    build_tar_gz_from_entries,
    extract_tar_gz_safely,
    validate_remote_stage_path,
)


def make_test_fleet_config(
    *,
    remote_stage_dir: str = "~/.local/share/autofactory-stage",
    sparkrun_home: str = "",
) -> FleetConfig:
    """Build a 6-node WOPR-shaped FleetConfig using RFC 5737 TEST-NET-2 addresses."""
    cluster = ClusterConfig(
        name="WOPR",
        ssh_user="op",
        head_node_id="node-30",
        remote_stage_dir=remote_stage_dir,
        beegfs_mount="/mnt/beegfs",
        beegfs_hf_hub="/mnt/beegfs/huggingface/hub",
        ssh_connect_timeout_s=5,
        ssh_server_alive_interval_s=15,
        ssh_server_alive_count_max=3,
        ssh_identity_file=None,
        sparkrun_home=sparkrun_home,
    )
    nodes = (
        NodeConfig("node-30", "198.51.100.30", NodeRole.HEAD, 128.0, memory_risky_exclude=True),
        NodeConfig("node-31", "198.51.100.31", NodeRole.WORKER, 128.0, memory_risky_exclude=False),
        NodeConfig("node-32", "198.51.100.32", NodeRole.WORKER, 128.0, memory_risky_exclude=False),
        NodeConfig("node-33", "198.51.100.33", NodeRole.WORKER, 128.0, memory_risky_exclude=False),
        NodeConfig("node-34", "198.51.100.34", NodeRole.WORKER, 128.0, memory_risky_exclude=False),
        NodeConfig("node-35", "198.51.100.35", NodeRole.WORKER, 128.0, memory_risky_exclude=False),
    )
    return FleetConfig(
        cluster=cluster,
        nodes=nodes,
        source_path=Path("/tmp/test-fleet.toml"),
    )


class FakeClock:
    """Deterministic monotonic + wall clock that advances instantly on sleep()."""

    def __init__(self, *, mono: float = 1000.0, wall: float = 1_764_000_000.0) -> None:
        self._mono = mono
        self._wall = wall
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self._mono

    def time(self) -> float:
        return self._wall

    def advance(self, seconds: float) -> None:
        self._mono += seconds
        self._wall += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)


@dataclass(frozen=True)
class RecordedSSHCall:
    node_id: str
    host: str
    command: str
    stdin_text: str | None
    kind: str = "run"  # "run" | "upload" | "download"


CommandHandler = Callable[[NodeConfig, str, str | None], SSHResult | None]


class FakeSSHTransport:
    """Programmable in-memory SSHTransport with recorded calls and virtual remote files."""

    def __init__(self, fleet_config: FleetConfig) -> None:
        self._fleet_config = fleet_config
        self.calls: list[RecordedSSHCall] = []
        self.handlers: list[CommandHandler] = []
        self.uploaded_bundles: dict[str, dict[str, bytes]] = {}
        self.remote_dirs: dict[tuple[str, str], dict[str, bytes]] = {}
        self.upload_error: SSHResult | None = None
        self.head_home: str = "/home/op"
        self.pool_used_bytes: int = 1_000_000_000

    @property
    def fleet_config(self) -> FleetConfig:
        return self._fleet_config

    def resolve_node(self, node: NodeConfig | str) -> NodeConfig:
        if isinstance(node, NodeConfig):
            return node
        for cand in self._fleet_config.nodes:
            if cand.node_id == node or cand.host == node or cand.effective_ssh_host == node:
                return cand
        raise KeyError(f"unknown node: {node!r}")

    def add_handler(self, handler: CommandHandler) -> None:
        self.handlers.append(handler)

    def stream_lines(
        self,
        node: NodeConfig | str,
        command: str,
        *,
        timeout_s: float | None = None,
        idle_timeout_s: float = 300.0,
    ):
        raise NotImplementedError("this fake has no streaming transport")

    def set_remote_files(self, node: NodeConfig | str, remote_dir: str, files: dict[str, bytes]) -> None:
        node_cfg = self.resolve_node(node)
        self.remote_dirs[(node_cfg.node_id, remote_dir.rstrip("/"))] = dict(files)

    def run(
        self,
        node: NodeConfig | str,
        command: str,
        *,
        timeout: float = 30.0,
        stdin_text: str | None = None,
    ) -> SSHResult:
        _ = timeout
        node_cfg = self.resolve_node(node)
        self.calls.append(RecordedSSHCall(node_cfg.node_id, node_cfg.host, command, stdin_text, "run"))
        for handler in self.handlers:
            res = handler(node_cfg, command, stdin_text)
            if res is not None:
                return res
        # Port probes (docker publications + `ss`) report an unbound port.
        if stdin_text is not None and "__PORT_PROBE_DONE__" in stdin_text:
            return SSHResult(node_cfg.host, command, 0, "__PORT_PROBE_DONE__\n", "")
        # The pool measurement (`storage.measure`) reads a head under any sane cap.
        if "df -B1 --output=used" in command:
            return SSHResult(node_cfg.host, command, 0, f"{self.pool_used_bytes}\n", "")
        # Default helper for head $HOME lookup.
        if node_cfg.node_id == self._fleet_config.head_node.node_id and '"$HOME"' in command and "printf" in command:
            return SSHResult(node_cfg.host, command, 0, f"{self.head_home}\n", "")
        return SSHResult(node_cfg.host, command, 0, "", "")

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

    def upload_bytes_tar(
        self,
        entries: dict[str, bytes | tuple[bytes, int]],
        remote_dir: str,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult:
        _ = timeout
        target = node if node is not None else self._fleet_config.head_node
        cleaned = validate_remote_stage_path(remote_dir)
        # Exercise real tar packing to validate archive safety.
        archive = build_tar_gz_from_entries(entries)
        self.calls.append(RecordedSSHCall(target.node_id, target.host, f"upload:{cleaned}", None, "upload"))
        if self.upload_error is not None:
            return self.upload_error
        unpacked: dict[str, bytes] = {}
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    src = tf.extractfile(member)
                    if src is not None:
                        unpacked[member.name] = src.read()
        self.uploaded_bundles[cleaned] = unpacked
        self.remote_dirs[(target.node_id, cleaned)] = dict(unpacked)
        return SSHResult(target.host, f"upload:{cleaned}", 0, "", "")

    def upload_bundle(
        self,
        local_dir: Path,
        remote_dir: str,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult:
        _ = timeout
        target = node if node is not None else self._fleet_config.head_node
        cleaned = validate_remote_stage_path(remote_dir)
        archive = build_tar_gz_from_dir(local_dir)
        self.calls.append(RecordedSSHCall(target.node_id, target.host, f"upload:{cleaned}", None, "upload"))
        if self.upload_error is not None:
            return self.upload_error
        unpacked: dict[str, bytes] = {}
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tf:
            for member in tf.getmembers():
                if member.isfile():
                    src = tf.extractfile(member)
                    if src is not None:
                        unpacked[member.name] = src.read()
        self.uploaded_bundles[cleaned] = unpacked
        self.remote_dirs[(target.node_id, cleaned)] = dict(unpacked)
        return SSHResult(target.host, f"upload:{cleaned}", 0, "", "")

    def download_dir(
        self,
        remote_dir: str,
        local_dir: Path,
        *,
        node: NodeConfig | None = None,
        timeout: float = 120.0,
    ) -> SSHResult:
        _ = timeout
        target = node if node is not None else self._fleet_config.head_node
        cleaned = validate_remote_stage_path(remote_dir)
        self.calls.append(RecordedSSHCall(target.node_id, target.host, f"download:{cleaned}", None, "download"))
        files = self.remote_dirs.get((target.node_id, cleaned))
        if files is None:
            return SSHResult(target.host, f"download:{cleaned}", 2, "", f"missing {cleaned}")
        archive = build_tar_gz_from_entries(files)
        extract_tar_gz_safely(archive, local_dir)
        return SSHResult(target.host, f"download:{cleaned}", 0, "", "")

    def all_commands(self) -> list[str]:
        out: list[str] = []
        for call in self.calls:
            out.append(call.command)
            if call.stdin_text:
                out.append(call.stdin_text)
        return out


@dataclass
class MockOpenAIState:
    """Mutable behavior knobs for :class:`MockOpenAIServer`."""

    model_id: str = "test-model"
    api_key: str = ""
    health_status: int = 200
    models_status: int = 200
    surfaces: dict[str, tuple[int, dict[str, Any]]] = field(
        default_factory=lambda: {
            "/v1/chat/completions": (
                200,
                {"choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}]},
            ),
        }
    )
    requests: list[tuple[str, str, str]] = field(default_factory=list)
    post_bodies: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    response_delay_s: float = 0.0
    get_responder: Callable[[str], tuple[int, dict[str, Any]] | None] | None = None
    post_responder: Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]] | None] | None = None


class MockOpenAIServer:
    """In-process OpenAI-compatible HTTP test server."""

    def __init__(self, state: MockOpenAIState | None = None) -> None:
        self.state = state if state is not None else MockOpenAIState()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> "MockOpenAIServer":
        state = self.state

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _check_auth(self) -> bool:
                if not state.api_key:
                    return True
                auth = self.headers.get("Authorization", "")
                return auth == f"Bearer {state.api_key}"

            def _send_json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except BrokenPipeError:
                    pass  # client hung up (e.g. a timeout test)

            def do_GET(self) -> None:  # noqa: N802
                state.requests.append(("GET", self.path, self.headers.get("Authorization", "")))
                if state.get_responder is not None:
                    custom = state.get_responder(self.path)
                    if custom is not None:
                        self._send_json(custom[0], custom[1])
                        return
                if self.path == "/health":
                    self._send_json(state.health_status, {"status": "ok"})
                    return
                if self.path == "/v1/models":
                    if not self._check_auth():
                        self._send_json(401, {"error": "unauthorized"})
                        return
                    self._send_json(state.models_status, {"data": [{"id": state.model_id}]})
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                parsed_body: dict[str, Any] = {}
                if raw:
                    try:
                        decoded = json.loads(raw.decode("utf-8"))
                        if isinstance(decoded, dict):
                            parsed_body = decoded
                    except ValueError:
                        pass
                state.requests.append(("POST", self.path, self.headers.get("Authorization", "")))
                state.post_bodies.append((self.path, parsed_body))
                if state.response_delay_s > 0.0:
                    time.sleep(state.response_delay_s)
                if not self._check_auth():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if state.post_responder is not None:
                    custom = state.post_responder(self.path, parsed_body)
                    if custom is not None:
                        self._send_json(custom[0], custom[1])
                        return
                if self.path in state.surfaces:
                    code, payload = state.surfaces[self.path]
                    self._send_json(code, payload)
                    return
                self._send_json(404, {"error": "unsupported surface"})

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "MockOpenAIServer":
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()


class FactoryTestServer:
    """Stdlib transport for tests: the two SSE streams plus ``FactoryAPI.handle``.

    Models the t10 Django frames exactly (named frame + default ``message`` tick for
    events, named ``log`` only for the log tail) so the Django-free suites keep
    exercising the real wire format without importing Django.
    """

    def __init__(self, api: FactoryAPI, *, sse_poll_interval_s: float = 0.25) -> None:
        self.api = api
        self.sse_poll_interval_s = float(sse_poll_interval_s)
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    @property
    def address(self) -> tuple[str, int]:
        assert self._server is not None
        host, port = self._server.server_address
        return str(host), int(port)

    @property
    def base_url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}"

    def start(self, *, background: bool = False) -> "FactoryTestServer":
        api = self.api
        stop_event = self._stop_event
        sse_poll = self.sse_poll_interval_s

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _read_json_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                if not raw.strip():
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("JSON request body must be an object")
                return parsed

            def _send_bytes(self, status: int, content_type: str, payload: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)

            def _serve_sse(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                last_id = int(
                    qs.get("after_id", [self.headers.get("Last-Event-ID", "0")])[0] or 0
                )
                once = qs.get("once", ["0"])[0] in {"1", "true", "yes"}
                entity_type = qs.get("entity_type", [None])[0] or None
                entity_id = qs.get("entity_id", [None])[0] or None

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                if once:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                else:
                    self.send_header("Connection", "keep-alive")
                self.end_headers()

                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while not stop_event.is_set():
                        events = api.db.list_events(
                            after_id=last_id,
                            entity_type=entity_type,
                            entity_id=entity_id,
                            limit=50,
                        )
                        for ev in events:
                            last_id = ev.id
                            self.wfile.write(
                                (
                                    f"id: {ev.id}\n"
                                    f"event: {ev.event_type}\n"
                                    f"data: {json.dumps(ev.to_dict())}\n\n"
                                ).encode("utf-8")
                            )
                            self.wfile.write(
                                (
                                    "event: message\n"
                                    f"data: {json.dumps({'id': ev.id, 'type': ev.event_type})}\n\n"
                                ).encode("utf-8")
                            )
                        self.wfile.flush()
                        if once:
                            break
                        stop_event.wait(sse_poll)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
                finally:
                    api.db.close_thread_connection()

            def _serve_log_sse(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                try:
                    n = int(qs.get("lines", ["300"])[0] or 300)
                except ValueError:
                    n = 300
                n = max(1, min(MAX_LINES, n))
                once = qs.get("once", ["0"])[0] in {"1", "true", "yes"}

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                if once:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                else:
                    self.send_header("Connection", "keep-alive")
                self.end_headers()

                follower = LogFollower(api.log_path)
                try:
                    self.wfile.write(b": connected\n\n")
                    for line in follower.start(n):
                        self.wfile.write(
                            f"event: log\ndata: {json.dumps({'line': line})}\n\n".encode("utf-8")
                        )
                    self.wfile.flush()
                    while not stop_event.is_set():
                        if once:
                            break
                        for line in follower.poll():
                            self.wfile.write(
                                f"event: log\ndata: {json.dumps({'line': line})}\n\n".encode("utf-8")
                            )
                        self.wfile.flush()
                        stop_event.wait(sse_poll)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def _handle_api(self, method: str) -> None:
                try:
                    body = (
                        self._read_json_body()
                        if method in {"POST", "PATCH", "PUT", "DELETE"}
                        else {}
                    )
                except ValueError as exc:
                    payload = json.dumps(
                        {"error": "bad_request", "detail": str(exc)}
                    ).encode("utf-8")
                    self._send_bytes(400, "application/json; charset=utf-8", payload)
                    return
                try:
                    resp = api.handle(method, self.path, body, dict(self.headers))
                    self._send_bytes(resp.status, resp.content_type, resp.encode())
                finally:
                    # ThreadingHTTPServer gives each request a fresh thread, so its
                    # thread-local SQLite connection must be closed like the Django
                    # ThreadDBCloseMiddleware does; otherwise every request leaks fds.
                    api.db.close_thread_connection()

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/api/events":
                    self._serve_sse()
                    return
                if parsed.path == "/api/logs/stream":
                    self._serve_log_sse()
                    return
                self._handle_api("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle_api("POST")

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle_api("PATCH")

            def do_PUT(self) -> None:  # noqa: N802
                self._handle_api("PUT")

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle_api("DELETE")

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        if background:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
            return self
        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return self

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> "FactoryTestServer":
        return self.start(background=True)

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def with_working_conditions(
    payload: dict[str, Any],
    *,
    lane_kind: str = "chat",
    cold: dict[str, Any] | None = None,
    warm: dict[str, Any] | None = None,
    preheat: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach a valid cold/preheat/warm block for receipt/unit-test fixtures."""
    record = preheat or make_preheat_record(
        lane_kind=lane_kind,
        spec={"fixture": True, "requests": 1},
        completed=1,
        requests=1,
        elapsed_s=0.01,
        telemetry={"fixture": True},
        outcomes=[{"ok": True, "status": 200}],
    )
    return combine_working_conditions(
        lane_kind=lane_kind,
        cold=payload if cold is None else cold,
        warm=payload if warm is None else warm,
        preheat=record,
        cold_elapsed_s=0.1,
        warm_elapsed_s=0.1,
        preheat_elapsed_s=0.01,
    )


def valid_guardrail_handler(
    *,
    earlyoom_line: str = "412 /usr/bin/earlyoom -m 4,1 -s 100,95 --prefer (vllm|sglang)",
    unit_scores: dict[str, int] | None = None,
) -> CommandHandler:
    """Return a FakeSSHTransport handler answering guardrail probes."""
    scores = unit_scores if unit_scores is not None else {
        "ssh.service": -1000,
        "NetworkManager.service": -900,
        "user@1000.service": -500,
        "beegfs-mgmtd.service": -900,
        "beegfs-meta.service": -900,
        "beegfs-storage.service": -900,
    }

    def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
        if cmd == "pgrep -a earlyoom":
            if not earlyoom_line:
                return SSHResult(node.host, cmd, 1, "", "")
            return SSHResult(node.host, cmd, 0, earlyoom_line + "\n", "")
        if cmd.startswith("systemctl show -p OOMScoreAdjust --value "):
            unit = shlex.split(cmd)[-1]
            if unit not in scores:
                return SSHResult(node.host, cmd, 1, "", "unit not found")
            return SSHResult(node.host, cmd, 0, f"{scores[unit]}\n", "")
        return None

    return _handle
