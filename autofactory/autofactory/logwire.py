"""Minimal RFC 6455 WebSocket wire for the loopback logging daemon.

Server-to-client text frames only, no extensions, no fragmentation. Client
frames are limited to masked control frames (close/ping) plus none of our own
application data. Stdlib only so the logging daemon never imports Django.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import urlsplit

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PROTOCOL = "af.logs.v1"
KEY_PREFIX = "key."
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA
MAX_CLIENT_PAYLOAD = 4096
MAX_SERVER_PAYLOAD = 65536
CLOSE_NORMAL = 1000
CLOSE_GOING_AWAY = 1001
CLOSE_PROTOCOL = 1002
CLOSE_UNSUPPORTED = 1003


class WSProtocolError(Exception):
    def __init__(self, code: int, reason: str) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason


class WSEnded(Exception):
    """Raised by a client when the server closed the stream."""

    def __init__(self, code: int, reason: str) -> None:
        super().__init__(f"websocket closed {code}: {reason}")
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class Frame:
    opcode: int
    payload: bytes
    fin: bool = True


def accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key + GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_frame(opcode: int, payload: bytes, *, mask: bool = False) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    length = len(payload)
    if length < 126:
        header.append((0x80 if mask else 0) | length)
    elif length < (1 << 16):
        header.append((0x80 if mask else 0) | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append((0x80 if mask else 0) | 127)
        header.extend(struct.pack("!Q", length))
    if not mask:
        return bytes(header) + payload
    key = os.urandom(4)
    masked = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return bytes(header) + key + masked


def read_frame(
    stream: Any, *, require_mask: bool = True, max_payload: int | None = None
) -> Frame | None:
    """Read one frame from a buffered binary stream; ``None`` on clean EOF."""
    header = stream.read(2)
    if not header:
        return None
    if len(header) < 2:
        raise WSProtocolError(CLOSE_PROTOCOL, "truncated frame header")
    first, second = header[0], header[1]
    fin = bool(first & 0x80)
    if first & 0x70:
        raise WSProtocolError(CLOSE_PROTOCOL, "RSV bits are not supported")
    opcode = first & 0x0F
    masked = bool(second & 0x80)
    if require_mask and not masked:
        raise WSProtocolError(CLOSE_PROTOCOL, "client frames must be masked")
    length = second & 0x7F
    if length == 126:
        raw = stream.read(2)
        if len(raw) < 2:
            raise WSProtocolError(CLOSE_PROTOCOL, "truncated extended length")
        length = struct.unpack("!H", raw)[0]
    elif length == 127:
        raw = stream.read(8)
        if len(raw) < 8:
            raise WSProtocolError(CLOSE_PROTOCOL, "truncated extended length")
        length = struct.unpack("!Q", raw)[0]
    cap = max_payload if max_payload is not None else (
        MAX_CLIENT_PAYLOAD if require_mask else MAX_SERVER_PAYLOAD
    )
    if length > cap:
        raise WSProtocolError(CLOSE_PROTOCOL, "frame too large")
    key = b""
    if masked:
        key = stream.read(4)
        if len(key) < 4:
            raise WSProtocolError(CLOSE_PROTOCOL, "truncated mask")
    payload = stream.read(length)
    if len(payload) < length:
        raise WSProtocolError(CLOSE_PROTOCOL, "truncated payload")
    if masked:
        payload = bytes(byte ^ key[index % 4] for index, byte in enumerate(payload))
    return Frame(opcode=opcode, payload=payload, fin=fin)


def _split_close(payload: bytes) -> tuple[int, str]:
    if len(payload) >= 2:
        code = struct.unpack("!H", payload[:2])[0]
        return code, payload[2:].decode("utf-8", errors="replace")
    return CLOSE_NORMAL, ""


def key_from_protocol_header(value: str) -> str:
    """Extract ``key.<token>`` from an offered subprotocol list."""
    for token in (part.strip() for part in (value or "").split(",")):
        if token.startswith(KEY_PREFIX):
            return token[len(KEY_PREFIX) :]
    return ""


class WSConnection:
    """Server-side connection bound to one already-upgraded socket."""

    def __init__(self, sock: socket.socket, rfile: Any, wfile: Any) -> None:
        self.sock = sock
        self.rfile = rfile
        self.wfile = wfile
        self.closed = False

    def send_json(self, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_SERVER_PAYLOAD:
            raw = json.dumps(
                {"type": "warn", "code": "frame_too_large", "detail": str(len(raw))}
            ).encode("utf-8")
        self.wfile.write(encode_frame(OP_TEXT, raw))
        self.wfile.flush()

    def send_ping(self, token: bytes = b"") -> None:
        self.wfile.write(encode_frame(OP_PING, token))
        self.wfile.flush()

    def send_close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        if self.closed:
            return
        payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        try:
            self.wfile.write(encode_frame(OP_CLOSE, payload))
            self.wfile.flush()
        except OSError:
            pass
        self.closed = True

    def read_control(self, timeout: float = 0.2) -> list[bytes]:
        """Read one available client frame (close/ping); returns ping payloads."""
        pings: list[bytes] = []
        try:
            frame = read_frame(self.rfile, require_mask=True)
        except (WSProtocolError, OSError):
            self.send_close(CLOSE_PROTOCOL, "protocol error")
            raise
        if frame is None:
            self.closed = True
            return pings
        if not frame.fin:
            self.send_close(CLOSE_UNSUPPORTED, "fragmentation unsupported")
            raise WSProtocolError(CLOSE_UNSUPPORTED, "fragmentation unsupported")
        if frame.opcode == OP_CLOSE:
            code, reason = _split_close(frame.payload)
            self.send_close(code or CLOSE_NORMAL, reason)
            self.closed = True
        elif frame.opcode == OP_PING:
            self.wfile.write(encode_frame(OP_PONG, frame.payload))
            self.wfile.flush()
        elif frame.opcode == OP_PONG:
            pass
        else:
            self.send_close(CLOSE_UNSUPPORTED, "client data frames are not accepted")
            raise WSProtocolError(CLOSE_UNSUPPORTED, "client data frames rejected")
        return pings


class WSClient:
    """Stdlib WebSocket client used by the CLI and the executor subscriber."""

    def __init__(
        self,
        url: str,
        *,
        key: str = "",
        authorization: str = "",
        timeout: float = 10.0,
        origin: str = "",
    ) -> None:
        self.url = url
        self.key = key
        self.authorization = authorization
        self.timeout = timeout
        self.origin = origin
        self.sock: socket.socket | None = None
        self.rfile: Any = None
        self.wfile: Any = None

    def __enter__(self) -> "WSClient":
        return self.connect()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def connect(self) -> "WSClient":
        parsed = urlsplit(self.url)
        if parsed.scheme != "ws" or not parsed.hostname or not parsed.port:
            raise ValueError("WebSocket URL must be ws://host:port/path")
        sock = socket.create_connection((parsed.hostname, parsed.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        client_key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {parsed.hostname}:{parsed.port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {client_key}",
            "Sec-WebSocket-Version: 13",
        ]
        offered = [PROTOCOL]
        if self.key:
            offered.append(KEY_PREFIX + self.key)
        lines.append("Sec-WebSocket-Protocol: " + ", ".join(offered))
        if self.authorization:
            lines.append("Authorization: Bearer " + self.authorization)
        if self.origin:
            lines.append("Origin: " + self.origin)
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
        rfile = sock.makefile("rb")
        status = rfile.readline().decode("latin-1").strip()
        headers: dict[str, str] = {}
        while True:
            raw = rfile.readline()
            if not raw or raw in (b"\r\n", b"\n"):
                break
            name, _, value = raw.decode("latin-1").partition(":")
            headers[name.strip().lower()] = value.strip()
        if " 101 " not in f" {status} ":
            sock.close()
            raise PermissionError(f"websocket upgrade refused: {status}")
        if headers.get("sec-websocket-accept") != accept_key(client_key):
            sock.close()
            raise PermissionError("websocket accept key mismatch")
        self.sock, self.rfile, self.wfile = sock, rfile, sock.makefile("wb")
        return self

    def messages(self, timeout: float | None = None) -> Iterator[dict[str, Any]]:
        if self.sock is None:
            raise RuntimeError("WSClient is not connected")
        # The idle bound must be a socket timeout, not select(): the handshake
        # reads through a buffered reader, so frames that arrived together with
        # the 101 response sit in this process's buffer while the kernel socket
        # looks idle. select() then reports "not ready" and the reader times out
        # holding complete frames (measured 2026-12-10: 20/30 runs of a replay
        # test idled forever after the channel had sent hello, lines and end).
        # shortcut: a timeout mid-frame leaves the stream unusable; the caller
        # treats TimeoutError as "abandon this channel", upgrade with a peeking
        # reader if a caller ever resumes after a timeout.
        self.sock.settimeout(timeout)
        while True:
            try:
                frame = read_frame(self.rfile, require_mask=False)
            except TimeoutError:
                raise TimeoutError("websocket idle") from None
            except OSError:
                return
            if frame is None:
                return
            if not frame.fin:
                self.send_close(CLOSE_PROTOCOL, "fragmentation unsupported")
                return
            if frame.opcode == OP_CLOSE:
                code, reason = _split_close(frame.payload)
                self.send_close(CLOSE_NORMAL, "")
                raise WSEnded(code, reason)
            if frame.opcode == OP_PING:
                self.send_pong(frame.payload)
                continue
            if frame.opcode == OP_PONG:
                continue
            if frame.opcode != OP_TEXT:
                continue
            try:
                payload = json.loads(frame.payload.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(payload, dict):
                yield payload

    def send_pong(self, payload: bytes) -> None:
        if self.wfile is not None:
            self.wfile.write(encode_frame(OP_PONG, payload, mask=True))
            self.wfile.flush()

    def send_close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        if self.wfile is None:
            return
        payload = struct.pack("!H", code) + reason.encode("utf-8")[:120]
        try:
            self.wfile.write(encode_frame(OP_CLOSE, payload, mask=True))
            self.wfile.flush()
        except OSError:
            pass
        self.wfile = None

    def close(self) -> None:
        self.send_close(CLOSE_NORMAL, "")
        try:
            if self.rfile is not None:
                self.rfile.close()
        except OSError:
            pass
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
