"""Logging daemon: channels, boot→job source switch, keys, fan-out, degrade."""

from __future__ import annotations

import dataclasses
import json
import re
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


class GatedStream:
    """A job stream that holds its second line until the test releases it."""

    def __init__(self, lines: list[str], gate: threading.Event) -> None:
        self.lines = list(lines)
        self.gate = gate
        self.closed = False
        self.returncode = 0

    def __iter__(self):
        yield SSHStreamLine(self.lines[0], len(self.lines[0]) + 1, time.monotonic())
        self.gate.wait(10.0)
        yield SSHStreamLine(self.lines[1], len(self.lines[1]) + 1, time.monotonic())

    def close(self) -> None:
        self.closed = True
        self.gate.set()


def resume_start(command: str) -> int:
    """The 1-based byte offset in a ``tail -c +N`` command; 1 when it asks for everything."""
    match = re.search(r"-c \+(\d+)", command)
    return int(match.group(1)) if match else 1


class ResumeStream:
    """A source that honours ``tail -c +N``: bytes before N are not replayed.

    The real remote skips them, so a stub that replays the whole file makes a
    resume look like fresh data and doubles the persisted offset.
    """

    def __init__(self, text: str, start: int = 1) -> None:
        self.text = text
        self.start = max(1, start)
        self.closed = False
        self.returncode = 0

    def __iter__(self):
        for line in self.text[self.start - 1 :].splitlines():
            yield SSHStreamLine(line, len(line) + 1, time.monotonic())

    def close(self) -> None:
        self.closed = True


class StreamTransport(FakeSSHTransport):
    def __init__(self, fleet, help_text: str) -> None:
        super().__init__(fleet)
        self.help_text = help_text
        self.stream_calls: list[str] = []
        self.job_lines = ["job line 1", "job line 2"]
        self.job_gate: threading.Event | None = None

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
        if self.job_gate is not None:
            return GatedStream(self.job_lines, self.job_gate)
        return FakeStream(self.job_lines)


class LogDaemonTests(unittest.TestCase):
    #: A streaming test connects *after* the job stream ends and expects the buffered
    #: replay; a 50 ms grace made that a race (gate run 48465643813: 410 Gone). The
    #: expiry test asks for the short window explicitly.
    GRACE_S = 30.0

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.fleet = make_test_fleet_config()
        self.transport = StreamTransport(self.fleet, HELP_FULL)
        self._start(self.GRACE_S)

    def _start(self, grace_s: float) -> None:
        app = SimpleNamespace(
            logs=LogsConfig(port=0, idle_ttl_s=30.0, persist_bytes=1 << 20, grace_s=grace_s),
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

    def test_leg_suffixed_run_id_is_accepted(self) -> None:
        # The executor namespaces an ABBA leg channel as f"{stage_run_id}-{label}".
        info = self._post(
            "/channels",
            {
                "run_id": "run-b254c4b57c33-a1",
                "remote_stage_dir": f"{self.fleet.cluster.remote_stage_dir.rstrip('/')}/run-b254c4b57c33",
                "node_ids": ["node-31"],
            },
        )
        self.assertTrue(info["key"])
        self.assertEqual(self.daemon.channels[info["channel"]].run_id, "run-b254c4b57c33-a1")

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

    def test_a_client_attached_when_the_channel_stops_receives_end(self) -> None:
        """A stop must deliver the end frame to a subscriber that is already attached.

        The daemon stops channels on shutdown, on delete and on GC. Before this
        test, `stop()` set `_stop` before broadcasting, so the websocket loop
        exited without draining and the client idled until its own timeout.
        """
        gate = threading.Event()
        self.transport.job_gate = gate
        info = self._post("/channels", {"job_id": "abc123"})
        with logwire.WSClient(info["ws_url"], key=info["key"], timeout=5) as ws:
            messages = ws.messages(timeout=5)
            self.assertEqual(next(messages).get("type"), "hello")
            channel = self.daemon.channels[info["channel"]]
            self.assertIsNotNone(channel, "the channel vanished before the stop")
            channel.stop("ended")
            seen = []
            try:
                for message in messages:
                    seen.append(message)
                    if message.get("type") == "end":
                        break
            except (logwire.WSEnded, TimeoutError):
                pass
        self.assertTrue(any(m.get("type") == "end" for m in seen), seen)

    def test_a_client_attached_after_the_stop_gets_the_replayed_end(self) -> None:
        info = self._post("/channels", {"job_id": "abc123"})
        deadline = time.monotonic() + 5.0
        channel = None
        while time.monotonic() < deadline:
            channel = self.daemon.channels.get(info["channel"])
            if channel is not None and channel.ended_at is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(channel, "the channel disappeared before it ended")
        self.assertIsNotNone(channel.ended_at, "the fake job stream never ended")
        messages = []
        with logwire.WSClient(info["ws_url"], key=info["key"], timeout=3) as ws:
            for message in ws.messages(timeout=3):
                messages.append(message)
                if message.get("type") == "end":
                    break
        lines = [m["line"] for m in messages if m.get("type") == "line"]
        self.assertIn("job line 1", lines)
        self.assertTrue(any(m.get("type") == "end" for m in messages), messages)

    def test_ended_channel_beyond_grace_is_410(self) -> None:
        self.daemon.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._start(0.05)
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


class BreaksOnce:
    """A stream that yields lines, then fails with an SSH error on its first use."""

    failed = False

    def __init__(self, lines: list[str], kind: str = "unreachable") -> None:
        self.lines = list(lines)
        self.kind = kind
        self.closed = False

    def __iter__(self):
        for line in self.lines:
            yield SSHStreamLine(line, len(line) + 1, time.monotonic())
        if not BreaksOnce.failed:
            BreaksOnce.failed = True
            raise SSHStreamError(self.kind, "link dropped")
        return

    def close(self) -> None:
        self.closed = True


class HeartbeatTransport(StreamTransport):
    """Streams that can break once, plus a programmable fleet-status report."""

    def __init__(self, fleet, help_text: str, *, status: dict | None = None, serve: str = "alive") -> None:
        super().__init__(fleet, help_text)
        self.status = status
        self.serve = serve
        self.io: int | None = None
        self.head_commands: list[str] = []
        self.job_failures = 0

    def run_head(self, command, *, timeout=60.0, stdin_text=None):
        self.head_commands.append(command)
        if "cluster status" in command:
            if self.status is None:
                return SSHResult("head", command, 0, "", "")
            return SSHResult("head", command, 0, json.dumps(self.status), "")
        return super().run_head(command, timeout=timeout, stdin_text=stdin_text)

    def run(self, node, command, *, timeout=30.0, stdin_text=None):
        if "sparkrun_serve.pid" in command:
            body = f"{self.serve}\n"
            if self.io is not None:
                body += f"rchar: {self.io}\nwchar: {self.io}\n"
            return SSHResult("host", command, 0, body, "")
        return super().run(node, command, timeout=timeout, stdin_text=stdin_text)

    def stream_lines(self, node, command, *, timeout_s=None, idle_timeout_s=300.0):
        if (
            self.job_failures > 0
            and " logs " in command
            and "launch.log" not in command
            and "serve.log" not in command
        ):
            self.job_failures -= 1
            self.stream_calls.append(command)
            raise SSHStreamError("remote_error", "task not registered")
        self.stream_calls.append(command)
        if "sparkrun_serve.log" in command and not BreaksOnce.failed:
            return BreaksOnce(["serve ready"])
        if "launch.log" in command:
            return FakeStream(["launch up"])
        if "sparkrun_serve.log" in command:
            return ResumeStream("serve ready\n", resume_start(command))
        if self.job_gate is not None:
            return GatedStream(self.job_lines, self.job_gate)
        return FakeStream(self.job_lines)


def status_report(*, up: list[str] = (), down: dict[str, str] | None = None, containers: list[dict] | None = None) -> dict:
    return {
        "groups": {},
        "solo_entries": containers or [],
        "idle_hosts": list(up),
        "preparing_hosts": [],
        "pending_ops": [],
        "errors": dict(down or {}),
        "total_containers": len(containers or []),
        "host_count": len(up) + len(down or {}),
    }


class RunIdShapeTests(unittest.TestCase):
    """A perf leg id (``run-<id>-a1``) is a real run id; malformed shapes stay rejected."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.fleet = make_test_fleet_config()
        app = SimpleNamespace(
            logs=LogsConfig(port=0, idle_ttl_s=30.0, persist_bytes=1 << 20, grace_s=0.05, heartbeat_s=0.15),
            paths=SimpleNamespace(state_dir=self.root, logs_dir=self.root / "logs"),
            sparkrun=SimpleNamespace(binary="sparkrun"),
        )
        self.cfg = SimpleNamespace(app=app, fleet=self.fleet)
        self.daemon = LogDaemon(self.cfg, StreamTransport(self.fleet, HELP_FULL))
        self.addCleanup(self._td.cleanup)

    def test_perf_leg_run_id_creates_a_channel_with_its_own_log(self) -> None:
        from autofactory.logdaemon import ChannelError

        run_id = "run-abc-a1"
        info = self.daemon.create_channel(
            {
                "run_id": run_id,
                "remote_stage_dir": f"{self.fleet.cluster.remote_stage_dir.rstrip('/')}/{run_id}",
                "node_ids": ["node-31"],
            }
        )
        self.addCleanup(
            self.daemon.delete_channel,
            str(info.get("channel") or ""),
            str(info.get("key") or ""),
        )
        self.assertTrue(info.get("channel"))
        self.assertEqual(
            self.daemon._validate_persist(None, run_id),
            (self.root / "logs" / "channels" / f"{run_id}.log").resolve(),
        )
        for bad in ("run-ABC", "run-a_b", "../run-abc", "run-abc/../x", "run-abc."):
            with self.assertRaises(ChannelError) as ctx:
                self.daemon.create_channel({"run_id": bad})
            self.assertIn("invalid run_id", str(ctx.exception))


class RunLogHeartbeatTests(unittest.TestCase):
    """The run artifact: heartbeat frames, resume offsets, claim, probe-derived node state."""

    def setUp(self) -> None:
        BreaksOnce.failed = False
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.fleet = make_test_fleet_config()
        self.transport = HeartbeatTransport(self.fleet, HELP_FULL)
        app = SimpleNamespace(
            logs=LogsConfig(
                port=0, idle_ttl_s=30.0, persist_bytes=1 << 20, grace_s=0.05,
                heartbeat_s=0.15, reconnect_max_s=0.05,
            ),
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

    def _post(self, body: dict) -> dict:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/channels",
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())

    def _boot(self, persist: Path) -> dict:
        return self._post(
            {
                "run_id": "run-abc",
                "remote_stage_dir": f"{self.fleet.cluster.remote_stage_dir.rstrip('/')}/run-abc",
                "node_ids": ["node-31"],
                "persist_path": str(persist),
            }
        )

    def _frames(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def _await(self, predicate, timeout: float = 6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("condition not met in time")

    def test_heartbeat_frame_carries_sources_offsets_and_node_evidence(self) -> None:
        self.transport.status = status_report(up=["198.51.100.31"])
        receipt = self.root / "receipt"
        info = self._boot(receipt / "run.log")
        heartbeat = receipt / "run.heartbeat.jsonl"
        frames = self._await(lambda: self._frames(heartbeat) or None)
        frame = frames[-1]
        self.assertEqual(frame["v"], 1)
        self.assertEqual(frame["run"], "run-abc")
        self.assertIn(frame["tail"], {"attached", "retrying", "attaching"})
        self.assertIn("launch", [s["src"] for s in frame["sources"]])
        self.assertEqual(frame["node"], "up")
        self.assertEqual(frame["node_ev"]["src"], "cluster_status")
        self.assertTrue(frame["node_ev"]["reachable"])
        self.assertTrue(info["key"])
        # A served task id is absent from the report body, so the container is absent.
        self.assertEqual(frame["ctr"], "absent")
        self.assertTrue(frame.get("probe_t"))

    def test_job_stream_remote_errors_keep_the_channel_and_heartbeat_alive(self) -> None:
        self.transport.job_failures = 40
        receipt = self.root / "receipt"
        info = self._boot(receipt / "run.log")
        heartbeat = receipt / "run.heartbeat.jsonl"
        self._await(lambda: self._frames(heartbeat) or None)
        self._post({"run_id": "run-abc", "job_id": "abc123"})
        channel = self.daemon.channels[info["channel"]]
        self._await(lambda: channel.state == "unreachable" or None)
        self.assertIsNone(channel.ended_at)
        self.assertFalse(channel._boot_stop.is_set())
        frames = self._await(
            lambda: [f for f in self._frames(heartbeat) if f.get("state") == "unreachable"]
            or None
        )
        self.assertTrue(frames[-1].get("probe_t"))
        count = len(self._frames(heartbeat))
        later = self._await(
            lambda: (lambda all_frames: all_frames if len(all_frames) > count else None)(
                self._frames(heartbeat)
            )
        )
        self.assertNotEqual(later[-1]["t"], frames[-1]["t"])
        self.assertNotIn("failed", [f.get("state") for f in later])
        self.transport.job_failures = 0
        self._await(
            lambda: (receipt / "run.log").is_file()
            and "job line 1" in (receipt / "run.log").read_text()
        )
        self._await(lambda: channel.ended_at or None)
        self.assertEqual(channel.state, "ended")
        terminal = [f for f in self._frames(heartbeat) if f.get("state") == "ended"]
        self.assertEqual(len(terminal), 1)
        self.assertNotIn("failed", [f.get("state") for f in self._frames(heartbeat)])

    def test_permanent_job_failure_is_bounded_by_max_channel_lifetime(self) -> None:
        self.transport.job_failures = 1000
        receipt = self.root / "receipt"
        info = self._boot(receipt / "run.log")
        heartbeat = receipt / "run.heartbeat.jsonl"
        self._await(lambda: self._frames(heartbeat) or None)
        channel = self.daemon.channels[info["channel"]]
        channel.cfg = dataclasses.replace(channel.cfg, max_channel_s=0.2, reconnect_max_s=0.05)
        self._post({"run_id": "run-abc", "job_id": "abc123"})
        self._await(lambda: channel.ended_at or None)
        self.assertEqual(channel.state, "failed")
        self.assertGreaterEqual(time.monotonic() - channel.created_at, 0.2)
        frames = self._frames(heartbeat)
        self.assertTrue(frames[-1].get("probe_t"))
        self.assertEqual(frames[-1].get("state"), "failed")

    def test_terminal_frame_on_stop(self) -> None:
        receipt = self.root / "receipt"
        info = self._boot(receipt / "run.log")
        heartbeat = receipt / "run.heartbeat.jsonl"
        self._await(lambda: self._frames(heartbeat) or None)
        self.daemon.channels[info["channel"]].stop("shutdown")
        frames = self._frames(heartbeat)
        self.assertEqual(frames[-1]["tail"], "killed")
        self.assertIn("shutdown", frames[-1]["reason"])

    def test_reconnect_resumes_at_the_persisted_offset(self) -> None:
        receipt = self.root / "receipt"
        self._boot(receipt / "run.log")
        self._await(
            lambda: [c for c in self.transport.stream_calls if "sparkrun_serve.log" in c][1:]
        )
        serve_calls = [c for c in self.transport.stream_calls if "sparkrun_serve.log" in c]
        expected = len("serve ready") + 1
        self.assertIn(f"-c +{expected + 1}", serve_calls[1])
        offsets = json.loads((receipt / "run.offsets.json").read_text())
        self.assertEqual(offsets.get("serve:node-31"), expected)
        # A resume must not replay what the offset already covers: the run log
        # carries the line once, however often the stream reconnects.
        run_log = receipt / "run.log"
        self._await(lambda: run_log.is_file() and "serve ready" in run_log.read_text())
        self.assertEqual(run_log.read_text().count("serve ready"), 1)

    def test_live_claim_refuses_a_second_tailer(self) -> None:
        from autofactory.logdaemon import claim_run_log

        path = self.root / "run.log.owner"
        self.assertTrue(claim_run_log(path)[0])
        ok, detail = claim_run_log(path)
        self.assertFalse(ok)
        self.assertIn("held by pid", detail)
        path.write_text(json.dumps({"host": "x", "pid": 999999, "boot_id": "stale", "starttime": "0"}))
        self.assertTrue(claim_run_log(path)[0])

    def test_heartbeat_carries_the_serve_io_counters_for_the_stall_rule(self) -> None:
        # A container-up rank must record the cumulative io totals the watch
        # ladder diffs across two frames; an unreadable pair stays null.
        # sparkrun reports the solo workload_id with the container prefix; the
        # real shape must match the bare channel job_id.
        self.transport.status = status_report(
            containers=[
                {"host": "198.51.100.31", "workload_id": "sparkrun_abc123", "status": "Up 5 minutes"}
            ]
        )
        self.transport.io = 7
        # Hold the attached job stream open so the channel keeps probing ranks.
        self.transport.job_gate = threading.Event()
        receipt = self.root / "receipt"
        # The real shape: a boot channel with its rank nodes, then the served task
        # id attached to the same channel once sparkrun reports it.
        self._boot(receipt / "run.log")
        self._post({"run_id": "run-abc", "job_id": "abc123"})
        heartbeat = receipt / "run.heartbeat.jsonl"
        frames = self._await(
            lambda: [f for f in self._frames(heartbeat) if f["ctr"] == "up"] or None
        )
        rank = frames[-1]["nodes"]["node-31"]
        self.assertEqual(rank["serve"], "alive")
        self.assertEqual(rank["io"], [7, 7])
        # A probe that cannot read io is null evidence, never a fabricated counter.
        self.transport.io = None
        nulled = self._await(
            lambda: [
                f for f in self._frames(heartbeat)
                if f["ctr"] == "up" and f["nodes"]["node-31"]["io"] is None
            ]
            or None
        )
        self.assertIsNone(nulled[-1]["nodes"]["node-31"]["io"])

    def test_bare_workload_id_still_matches_for_older_status_shapes(self) -> None:
        self.transport.status = status_report(
            containers=[{"host": "198.51.100.31", "workload_id": "abc123", "status": "up"}]
        )
        self.transport.job_gate = threading.Event()
        receipt = self.root / "receipt"
        self._boot(receipt / "run.log")
        self._post({"run_id": "run-abc", "job_id": "abc123"})
        frames = self._await(
            lambda: [f for f in self._frames(receipt / "run.heartbeat.jsonl") if f["ctr"] == "up"]
            or None
        )
        self.assertEqual(frames[-1]["nodes"]["node-31"]["serve"], "alive")

    def test_boot_serve_source_tails_inside_the_rank_container(self) -> None:
        receipt = self.root / "receipt"
        self._boot(receipt / "run.log")
        serve_calls = self._await(
            lambda: [c for c in self.transport.stream_calls if "sparkrun_serve.log" in c]
            or None
        )
        command = serve_calls[0]
        # The serve log path exists only inside the container; the node host
        # path returns nothing.  The tail must resolve the run's container by
        # its unique staged-recipe label and exec inside it.
        self.assertIn("docker ps", command)
        self.assertIn("sparkrun.recipe", command)
        self.assertIn("docker exec", command)
        self.assertIn("/tmp/sparkrun_serve.log", command)
        self.assertIn(self.fleet.cluster.remote_stage_dir.rstrip("/") + "/run-abc", command)

    def test_node_down_comes_from_the_fleet_probe_not_our_tailer(self) -> None:
        # The fleet can reach the node and sees it idle: our stream error alone must not read as down.
        self.transport.status = status_report(up=["198.51.100.31"])
        receipt = self.root / "receipt"
        self._boot(receipt / "run.log")
        heartbeat = receipt / "run.heartbeat.jsonl"
        frames = self._await(lambda: self._frames(heartbeat) or None)
        self.assertEqual(frames[-1]["node"], "up")
        # Now the fleet says the node is unreachable, which is a machine failure.
        self.transport.status = status_report(down={"198.51.100.31": "ssh exit 255"})
        frames = self._await(
            lambda: [f for f in self._frames(heartbeat) if f["node"] == "down"] or None
        )
        self.assertEqual(frames[-1]["node_ev"]["src"], "cluster_status")
        self.assertEqual(frames[-1]["ctr"], "unprobeable")
        # A probe that cannot be read is unknown, never "down".
        self.transport.status = None
        frames = self._await(
            lambda: [f for f in self._frames(heartbeat) if f["node"] == "unknown"] or None
        )
        self.assertIn("probe", frames[-1]["node_ev"]["detail"])

    def test_rotation_renames_and_reports_the_event(self) -> None:
        receipt = self.root / "receipt"
        info = self._boot(receipt / "run.log")
        channel = self.daemon.channels[info["channel"]]
        channel.cfg = dataclasses.replace(channel.cfg, persist_bytes=256)
        self._await(lambda: channel._source_state or None)
        for index in range(60):
            channel.emit("serve:node-31", f"line {index} " + "x" * 40)
        self.assertTrue((receipt / "run.log.1").is_file())
        self.assertGreaterEqual(channel._rotations, 1)
        channel._write_heartbeat()
        self.assertEqual(
            self._frames(receipt / "run.heartbeat.jsonl")[-1]["rotated"], channel._rotations
        )


if __name__ == "__main__":
    unittest.main()

