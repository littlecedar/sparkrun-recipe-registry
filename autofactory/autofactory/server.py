"""Workstation daemon (``autofactoryd``): ThreadingHTTPServer, SSE stream, and background loops."""

from __future__ import annotations

import http.server
import json
import logging
import mimetypes
from pathlib import Path
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.logs import LogFollower, MAX_LINES
from autofactory.scheduler import FactoryScheduler


STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"


class AutofactoryServer:
    """Workstation HTTP + SSE daemon serving the REST API and zero-npm Web UI."""

    def __init__(
        self,
        api: FactoryAPI,
        *,
        host: str = "127.0.0.1",
        port: int = 8420,
        static_dir: Path = STATIC_DIR,
        scheduler_interval_s: float = 0.0,
        probe_interval_s: float = 0.0,
        sse_poll_interval_s: float = 0.25,
        maintenance_fn: Callable[[], Any] | None = None,
    ) -> None:
        self.api = api
        self.host = host
        self.port = int(port)
        self.static_dir = static_dir
        self.scheduler_interval_s = float(scheduler_interval_s)
        self.probe_interval_s = float(probe_interval_s)
        self.sse_poll_interval_s = float(sse_poll_interval_s)
        self.maintenance_fn = maintenance_fn

        self._httpd: http.server.ThreadingHTTPServer | None = None
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

    @property
    def address(self) -> tuple[str, int]:
        assert self._httpd is not None
        host, port = self._httpd.server_address
        return str(host), int(port)

    @property
    def base_url(self) -> str:
        host, port = self.address
        return f"http://{host}:{port}"

    def start(self, *, background: bool = False) -> "AutofactoryServer":
        api = self.api
        static_dir = self.static_dir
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
                    # Send initial comment heartbeat so clients connect immediately.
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
                            frame = (
                                f"id: {ev.id}\n"
                                f"event: {ev.event_type}\n"
                                f"data: {json.dumps(ev.to_dict())}\n\n"
                            ).encode("utf-8")
                            self.wfile.write(frame)
                        self.wfile.flush()
                        if once:
                            break
                        stop_event.wait(sse_poll)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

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

            def _serve_static(self, rel_path: str) -> None:
                clean = rel_path.lstrip("/") or "index.html"
                target = (static_dir / clean).resolve()
                try:
                    target.relative_to(static_dir.resolve())
                except ValueError:
                    self._send_bytes(403, "text/plain; charset=utf-8", b"forbidden\n")
                    return
                if not target.is_file():
                    self._send_bytes(404, "text/plain; charset=utf-8", b"not found\n")
                    return
                ctype, _ = mimetypes.guess_type(str(target))
                self._send_bytes(200, ctype or "application/octet-stream", target.read_bytes())

            def _handle_api(self, method: str) -> None:
                try:
                    body = self._read_json_body() if method in {"POST", "PATCH", "PUT", "DELETE"} else {}
                except ValueError as exc:
                    payload = json.dumps({"error": "bad_request", "detail": str(exc)}).encode("utf-8")
                    self._send_bytes(400, "application/json; charset=utf-8", payload)
                    return
                resp = api.handle(method, self.path, body)
                self._send_bytes(resp.status, resp.content_type, resp.encode())

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/api/events":
                    self._serve_sse()
                    return
                if parsed.path == "/api/logs/stream":
                    self._serve_log_sse()
                    return
                if parsed.path.startswith("/api/"):
                    self._handle_api("GET")
                    return
                self._serve_static(parsed.path)

            def do_POST(self) -> None:  # noqa: N802
                self._handle_api("POST")

            def do_PATCH(self) -> None:  # noqa: N802
                self._handle_api("PATCH")

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle_api("DELETE")

        class _ReusableThreadingServer(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _ReusableThreadingServer((self.host, self.port), _Handler)

        if self.scheduler_interval_s > 0.0 and api.scheduler is not None:
            t_sched = threading.Thread(target=self._scheduler_loop, name="autofactory-scheduler", daemon=True)
            t_sched.start()
            self._threads.append(t_sched)

        if self.probe_interval_s > 0.0 and api._fleet_prober is not None:
            t_probe = threading.Thread(target=self._probe_loop, name="autofactory-prober", daemon=True)
            t_probe.start()
            self._threads.append(t_probe)

        if background:
            t_http = threading.Thread(target=self._httpd.serve_forever, name="autofactory-http", daemon=True)
            t_http.start()
            self._threads.append(t_http)
            return self

        try:
            self._httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
        return self

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(self.scheduler_interval_s):
            if self.api.scheduler is not None:
                try:
                    self.api.scheduler.tick()
                except Exception:
                    logging.getLogger(__name__).exception("scheduler tick failed")
            if self.maintenance_fn is not None:
                try:
                    self.maintenance_fn()
                except Exception:
                    logging.getLogger(__name__).exception("scheduler maintenance failed")

    def _probe_loop(self) -> None:
        while not self._stop_event.wait(self.probe_interval_s):
            if self.api._fleet_prober is not None:
                try:
                    self.api._fleet_prober()
                except Exception:
                    logging.getLogger(__name__).exception("fleet probe failed")

    def stop(self) -> None:
        self._stop_event.set()
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads.clear()

    def __enter__(self) -> "AutofactoryServer":
        return self.start(background=True)

    def __exit__(self, *_exc: Any) -> None:
        self.stop()
