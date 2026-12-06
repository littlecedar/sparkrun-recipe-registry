"""RFC 6455 wire checks: accept vector, masking, frames, client handshake."""

from __future__ import annotations

import base64
import io
import json
import socket
import threading
import time
import unittest

from autofactory.logwire import (
    CLOSE_NORMAL,
    OP_CLOSE,
    OP_PING,
    OP_TEXT,
    WSEnded,
    WSClient,
    accept_key,
    encode_frame,
    key_from_protocol_header,
    read_frame,
)


class FrameTests(unittest.TestCase):
    def test_accept_key_matches_rfc6455_vector(self) -> None:
        self.assertEqual(
            accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )

    def test_server_frame_roundtrip_and_masking(self) -> None:
        for payload in (b"", b"hi", b"x" * 200, b"y" * 60000):
            frame = encode_frame(OP_TEXT, payload)
            decoded = read_frame(io.BytesIO(frame), require_mask=False)
            self.assertIsNotNone(decoded)
            self.assertEqual(decoded.payload, payload)
            if len(payload) <= 200:
                masked = encode_frame(OP_TEXT, payload, mask=True)
                self.assertNotEqual(masked[2:], payload[: len(masked) - 2])
                decoded = read_frame(io.BytesIO(masked), require_mask=True)
                self.assertEqual(decoded.payload, payload)

    def test_unmasked_client_frame_is_rejected(self) -> None:
        frame = encode_frame(OP_TEXT, b"nope", mask=False)
        with self.assertRaises(Exception) as caught:
            read_frame(io.BytesIO(frame), require_mask=True)
        self.assertIn("masked", str(caught.exception))

    def test_key_from_protocol_header(self) -> None:
        self.assertEqual(
            key_from_protocol_header("af.logs.v1, key.abc-123"), "abc-123"
        )
        self.assertEqual(key_from_protocol_header("af.logs.v1"), "")


class ClientServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.seen: dict[str, str] = {}

    def tearDown(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def test_client_handshake_messages_and_close(self) -> None:
        def server() -> None:
            conn, _ = self.sock.accept()
            rfile = conn.makefile("rb")
            request = rfile.readline().decode("latin-1")
            headers: dict[str, str] = {}
            while True:
                line = rfile.readline()
                if not line or line in (b"\r\n", b"\n"):
                    break
                name, _, value = line.decode("latin-1").partition(":")
                headers[name.strip().lower()] = value.strip()
            self.seen = {"request": request, **headers}
            key = headers.get("sec-websocket-key", "")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept_key(key)}\r\n\r\n"
                ).encode("ascii")
            )
            conn.sendall(encode_frame(OP_TEXT, json.dumps({"type": "hello", "seq": 0}).encode()))
            conn.sendall(encode_frame(OP_TEXT, json.dumps({"type": "line", "line": "x"}).encode()))
            conn.sendall(encode_frame(OP_PING, b"p"))
            # Read the client's pong (masked) and close.
            frame = read_frame(rfile, require_mask=True)
            self.assertEqual(frame.opcode, 0xA)
            conn.sendall(encode_frame(OP_CLOSE, b"\x03\xe8"))
            time.sleep(0.1)
            conn.close()

        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        client = WSClient(f"ws://127.0.0.1:{self.port}/ws/ch", key="secret-token", timeout=3.0)
        client.connect()
        messages = []
        with self.assertRaises(WSEnded):
            for message in client.messages(timeout=3.0):
                messages.append(message)
        client.close()
        self.assertEqual([m["type"] for m in messages], ["hello", "line"])
        self.assertIn("key.secret-token", self.seen.get("sec-websocket-protocol", ""))
        self.assertNotIn("secret-token", self.seen.get("request", ""))


if __name__ == "__main__":
    unittest.main()
