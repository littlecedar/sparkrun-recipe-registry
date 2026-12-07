"""Logging daemon: channels, boot→job source switch, keys, fan-out, degrade."""

from __future__ import annotations

import json
import threading
import time
import unittest
import urllib.request
from pathlib import Path
import tempfile
from types import SimpleNamespace

from autofactory import logwire
from autofactory.config import LogsConfig
from autofactory.logdaemon import LogDaemon, Subscriber
from autofactory.ssh import SSHResult, SSHStreamError, SSHStreamLine
from tests.support import FakeSSHTransport, make_test_fleet_config


HELP_FULL = """Usage: sparkrun logs [OPTIONS] TARGET
  -n, --lines, --tail INTEGER RANGE
  -f, --follow
  -a, --all-sources
  --cluster CLUSTER
"""
HELP_OLD = """Usage: sparkrun logs [OPTIONS] TARGET
  -f, --follow
"""


class FakeStream:
    def __init__(self, lines: list[str], *, fatal_at: int = -1) -> None:
        self.lines = list(lines)
        self.fatal_at = fatal_at
        self.closed = False
        self.returncode = 0

    def __iter__(self):
        for index, line in enumerate(self.lines):
            if self.closed:
                raise SSHStreamError("cancelled", "closed")
            if index == self.fatal_at:
                yield SSHStreamLine("Traceback (most recent call last):", 1, time.monotonic())
                continue
            yield SSHStreamLine(line, len(line) + 1, time.monotonic())
            time.sleep(0.01)
        return

    def close(self) -> None:
        self.closed = True


class StreamTransport(FakeSSHTransport):
    def __init__(self, fleet, help_text: str) -> None:
        super().__init__(fleet)
        self.help_text = help_text
        self.stream_calls: list[str] = []
        self.job_lines = ["job line 1", "job line 2"]

    def run_head(self, command, *, timeout=60.0, stdin_text=None):
        if "--version" in command:
            return SSHResult("head", command, 0, "sparkrun, version 9.9.9", "")
        if "logs --help" in command:
            return SSHResult("head", command, 0, self.help_text, "")
        if "$HOME" in command:
            return SSHResult("head", command, 0, "/home/red\n", "")
        return SSHResult("head", command, 0, "", "")

    def stream_lines(self, node, command, *, timeout_s=None, idle_timeout_s=300.0):
        self.stream_calls.append(command)
        if "launch.log" in command:
            return FakeStream(["launch up"])
        if "sparkrun_serve.log" in command:
            return FakeStream(["serve ready"])
        return FakeStream(self.job_lines)


class LogDaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.fleet = make_test_fleet_config()
        self.transport = StreamTransport(self.fleet, HELP_FULL)
        app = SimpleNamespace(
            logs=LogsConfig(port=0, idle_ttl_s=30.0, persist_bytes=1 << 20, grace_s=0.05),
            paths=SimpleNamespace(state_dir=self.root, logs_dir=self.root / "logs"),
            sparkrun=SimpleNamespace(binary="sparkrun"),
        )
        self.cfg = SimpleNamespace(app=app, fleet=self.fleet)
        self.daemon = LogDaemon(self.cfg, self.transport)
        self.server = self.daemon.build_server()
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.daemon.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._td.cleanup()

    def _post(self, path: str, body: dict, key: str = "") -> dict:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode(),
            method="POST",
            headers=headers,
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())

    def test_job_channel_streams_and_ends(self) -> None:
        info = self._post("/channels", {"job_id": "abc123"})
        self.assertTrue(info["key"])
        # The channel starts its supervisor thread before the POST returns, so
        # the first stream call can land just after it.
        deadline = time.monotonic() + 5
        while not self.transport.stream_calls and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn("--tail 0", self.transport.stream_calls[-1])
        messages = []
        with logwire.WSClient(info["ws_url"], key=info["key"], timeout=3) as ws:
            try:
                for message in ws.messages(timeout=3):
                    messages.append(message)
                    if message.get("type") == "end":
                        break
            except (logwire.WSEnded, TimeoutError):
                pass
        lines = [m["line"] for m in messages if m.get("type") == "line"]
        self.assertIn("job line 1", lines)
        channel = self.daemon.channels.get(info["channel"])
        self.assertTrue(
            any(m.get("type") in {"end", "state"} for m in messages),
            (messages, channel.state if channel else None, channel.ended_at if channel else None, self.transport.stream_calls),
        )

    def test_boot_channel_switches_to_job_and_emits_source(self) -> None:
        info = self._post(
            "/channels",
            {
                "run_id": "run-abc",
                "remote_stage_dir": f"{self.fleet.cluster.remote_stage_dir.rstrip('/')}/run-abc",
                "node_ids": ["node-31"],
                "persist_path": str(self.root / "logs" / "arm.log"),
            },
        )
        with logwire.WSClient(info["ws_url"], key=info["key"], timeout=10) as ws:
            iterator = ws.messages(timeout=10)
            seen = []
            for _ in range(8):
                try:
                    seen.append(next(iterator))
                except (StopIteration, logwire.WSEnded, TimeoutError):
                    break
                if any(
                    m.get("type") == "line" and "launch up" in m.get("line", "") for m in seen
                ):
                    break
            self.assertTrue(any(m.get("type") == "line" for m in seen))
            self._post("/channels", {"run_id": "run-abc", "job_id": "abc123"})
            source_seen = False
            for _ in range(30):
                try:
                    message = next(iterator)
                except (StopIteration, logwire.WSEnded, TimeoutError):
                    break
                if message.get("type") == "source":
                    source_seen = True
                if message.get("type") == "end":
                    break
            self.assertTrue(source_seen)
        self.assertTrue((self.root / "logs" / "arm.log").is_file())

    def test_wrong_key_and_query_key_are_refused(self) -> None:
        info = self._post("/channels", {"job_id": "abc123"})
        with self.assertRaises(PermissionError):
            logwire.WSClient(info["ws_url"], key="wrong", timeout=2).connect()
        bad_url = info["ws_url"] + f"?key={info['key']}"
        with self.assertRaises(PermissionError):
            logwire.WSClient(bad_url, timeout=2).connect()

    def test_capability_degrade_warns(self) -> None:
        self.daemon._caps = None
        self.transport.help_text = HELP_OLD
        info = self._post("/channels", {"job_id": "old1"})
        time.sleep(0.4)
        self.assertIn("-f", self.transport.stream_calls[-1])
        self.assertNotIn("--tail", self.transport.stream_calls[-1])
        self.assertNotIn("--lines", self.transport.stream_calls[-1])
        self.assertNotIn("-a", self.transport.stream_calls[-1])
        self.assertNotIn("--cluster", self.transport.stream_calls[-1])
        self.assertTrue(info["key"])

    def test_health(self) -> None:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=3) as response:
            self.assertEqual(json.loads(response.read())["ok"], True)

    def test_unknown_channel_is_404(self) -> None:
        with self.assertRaises(PermissionError) as caught:
            logwire.WSClient(
                f"ws://127.0.0.1:{self.port}/ws/does-not-exist", key="x", timeout=2
            ).connect()
        self.assertIn("404", str(caught.exception))

    def test_ended_channel_beyond_grace_is_410(self) -> None:
        info = self._post("/channels", {"job_id": "abc123"})
        # The fake job stream ends cleanly; wait for the channel to terminate.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            channel = self.daemon.channels.get(info["channel"])
            if channel is not None and channel.ended_at is not None:
                break
            time.sleep(0.02)
        time.sleep(0.1)
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/channels/{info['channel']}",
            headers={"Authorization": f"Bearer {info['key']}"},
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=3)
        self.assertEqual(caught.exception.code, 410)

    def test_slow_subscriber_overflow_is_marked_for_1013(self) -> None:
        import queue as queue_module

        subscriber = Subscriber()
        for index in range(1001):
            subscriber.push({"type": "line", "seq": index, "line": "x"})
        self.assertTrue(subscriber.overflowed)
        frames = []
        while True:
            try:
                frames.append(subscriber.queue.get_nowait())
            except queue_module.Empty:
                break
        self.assertIsNone(frames[-1])
        self.assertEqual(len(frames), 1000)

    def test_boot_channel_accepts_head_resolved_stage_dir(self) -> None:
        info = self._post(
            "/channels",
            {
                "run_id": "run-abs",
                "remote_stage_dir": "/home/red/.local/share/autofactory-stage/run-abs",
                "node_ids": ["node-31"],
            },
        )
        self.assertTrue(info["key"])

    def test_boot_channel_rejects_foreign_home_stage_dir(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._post(
                "/channels",
                {
                    "run_id": "run-foreign",
                    "remote_stage_dir": "/home/other/.local/share/autofactory-stage/run-foreign",
                    "node_ids": ["node-31"],
                },
            )
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
