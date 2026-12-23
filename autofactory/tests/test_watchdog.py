"""Unit tests and negative controls for watchdog.py."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from autofactory.config import NodeConfig
from autofactory.ssh import SSHResult
from autofactory.watchdog import (
    MEM_PROGRESS_FLOOR,
    SERVE_PATTERN,
    BootWatchdog,
    RankTarget,
    WatchdogArmError,
    decide_verdict,
    default_http_call,
    parse_earlyoom_kill,
    pick_busiest_io,
    probe_inference,
    probe_script,
)
from tests.support import (
    FakeClock,
    FakeSSHTransport,
    MockOpenAIServer,
    MockOpenAIState,
    make_test_fleet_config,
)


def _sample_out(
    *,
    pid: int | None = 100,
    rchar: int = 1000,
    wchar: int = 100,
    logsize: int = 256,
    mem: int = 1 << 30,
    fatal: str = "",
) -> str:
    lines: list[str] = []
    if pid is not None:
        lines.append(f"PID {pid}")
        lines.append(f"rchar: {rchar}")
        lines.append(f"wchar: {wchar}")
    lines.append(f"LOGSIZE {logsize}")
    lines.append(f"MEM {mem}")
    lines.append(f"FATAL {fatal}")
    return "\n".join(lines) + "\n"


class WatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()
        self.node0 = self.fleet.node_by_id("node-31")
        self.node1 = self.fleet.node_by_id("node-32")

    def test_arm_refusal_negative_controls(self) -> None:
        """Negative controls: doubled sparkrun_ prefix or absent container refuse to arm with 0 stops."""
        ssh = FakeSSHTransport(self.fleet)
        ssh.add_handler(
            lambda n, cmd, _s: SSHResult(n.host, cmd, 0, "sparkrun_real_solo\n", "")
            if cmd == "docker ps --format '{{.Names}}'"
            else None
        )
        stops: list[str] = []
        clock = FakeClock()
        wd = BootWatchdog(ssh, stop_fn=stops.append, clock=clock.monotonic, wall_clock=clock.time, sleep_fn=clock.sleep)

        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(WatchdogArmError):
                wd.wait_until_ready(
                    endpoint="http://198.51.100.31:8000",
                    task_id="sparkrun_real",
                    rank0_node=self.node0,
                    log_dir=Path(td),
                )
            with self.assertRaises(WatchdogArmError):
                wd.wait_until_ready(
                    endpoint="http://198.51.100.31:8000",
                    task_id="missing_task",
                    rank0_node=self.node0,
                    log_dir=Path(td),
                )
        self.assertEqual(stops, [])

    def test_no_probe_is_never_treated_as_death_negative_control(self) -> None:
        """Negative control: SSH no_probe transport errors never increment dead count or trigger stop."""
        ssh = FakeSSHTransport(self.fleet)
        probe_calls = {"n": 0}
        stops: list[str] = []
        clock = FakeClock()

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_t1_solo\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                probe_calls["n"] += 1
                if probe_calls["n"] <= 4:
                    return SSHResult(
                        node.host, cmd, 255, "", "ssh timeout", transport_error="ssh timeout"
                    )
                return SSHResult(node.host, cmd, 0, _sample_out(pid=200, logsize=512), "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)

        def _http(url, _payload, _headers, _timeout):
            if probe_calls["n"] >= 4 and url.endswith("/health"):
                return 200, b"ok"
            return None

        wd = BootWatchdog(
            ssh,
            http_call=_http,
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t1",
                rank0_node=self.node0,
                log_dir=Path(td),
                interval_s=10.0,
            )
        self.assertEqual(res.verdict, "healthy")
        self.assertFalse(res.stopped)
        self.assertEqual(stops, [])
        self.assertTrue(any("verdict=no_probe" in line for line in res.log_lines))

    def test_pre_exec_false_positive_crash_negative_control(self) -> None:
        """Negative control: pre_exec python exiting with LOGSIZE 0 must NOT arm seen_alive or kill boot."""
        ssh = FakeSSHTransport(self.fleet)
        step = {"n": 0}
        stops: list[str] = []
        clock = FakeClock()

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_t2_solo\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                step["n"] += 1
                if step["n"] == 1:
                    # pre_exec Python mod running while /tmp/sparkrun_serve.log is empty (0 bytes)
                    return SSHResult(node.host, cmd, 0, _sample_out(pid=55, logsize=0), "")
                if step["n"] in (2, 3, 4):
                    # pre_exec exited; engine not yet spawned — 3 consecutive absences with LOGSIZE 0
                    return SSHResult(node.host, cmd, 0, _sample_out(pid=None, logsize=0), "")
                # Engine starts and writes serve log
                return SSHResult(node.host, cmd, 0, _sample_out(pid=99, logsize=1024), "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)

        def _http(url, _payload, _headers, _timeout):
            if step["n"] >= 4 and url.endswith("/health"):
                return 200, b"ok"
            return None

        wd = BootWatchdog(
            ssh,
            http_call=_http,
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t2",
                rank0_node=self.node0,
                log_dir=Path(td),
                interval_s=10.0,
                dead_grace_s=120.0,
            )
        self.assertEqual(res.verdict, "healthy")
        self.assertEqual(stops, [])
        self.assertFalse(any("verdict=dead " in line for line in res.log_lines))

    def test_two_consecutive_absences_harvest_all_ranks_before_stop(self) -> None:
        """Single miss resets; 2 consecutive absences after seen_alive harvest ALL ranks BEFORE stop."""
        ssh = FakeSSHTransport(self.fleet)
        rank0_calls = {"n": 0}
        events_order: list[str] = []
        clock = FakeClock()

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                cname = "sparkrun_t3_node_0" if node.node_id == "node-31" else "sparkrun_t3_node_1"
                return SSHResult(node.host, cmd, 0, f"{cname}\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                if node.node_id == "node-31":
                    rank0_calls["n"] += 1
                    seq = {
                        1: _sample_out(pid=101, logsize=400),  # alive + log -> seen_alive=True
                        2: _sample_out(pid=None, logsize=400),  # 1st transient miss
                        3: _sample_out(pid=102, logsize=600),  # alive again -> resets counter!
                        4: _sample_out(pid=None, logsize=600),  # 1st confirmed absence
                        5: _sample_out(pid=None, logsize=600),  # 2nd consecutive absence -> DEAD!
                    }
                    return SSHResult(node.host, cmd, 0, seq[rank0_calls["n"]], "")
                return SSHResult(node.host, cmd, 0, _sample_out(pid=201, logsize=300), "")
            if cmd.startswith("docker exec -i ") and stdin and "/tmp/sparkrun_serve.log" in stdin:
                events_order.append(f"harvest:{node.node_id}")
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    f"META 24 1764000010\ncrash trace on {node.node_id}\n",
                    "",
                )
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)

        def _stop(tid: str) -> None:
            events_order.append(f"stop:{tid}")

        wd = BootWatchdog(
            ssh,
            http_call=lambda *_a: None,
            stop_fn=_stop,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t3",
                rank0_node=self.node0,
                peer_ranks=(RankTarget(self.node1, "sparkrun_t3_node_1"),),
                log_dir=Path(td),
                interval_s=10.0,
            )
            self.assertEqual(res.verdict, "dead")
            self.assertTrue(res.stopped)
            self.assertEqual(res.checks, 5)
            # Harvest MUST run on BOTH ranks strictly BEFORE stop!
            self.assertEqual(events_order, ["harvest:node-31", "harvest:node-32", "stop:t3"])
            self.assertEqual(len(res.harvested_logs), 2)
            self.assertIn("crash trace on node-32", Path(res.harvested_logs[1]).read_text(encoding="utf-8"))

    def test_require_inference_surfaces_and_auth_against_mock_http_server(self) -> None:
        """Verify --require-inference rejects /health-only 200, missing auth, and supports chat + embeddings."""
        state = MockOpenAIState(
            model_id="ds4-test",
            api_key="secret-token-123",
            health_status=200,
            surfaces={"/v1/chat/completions": (503, {"error": "engine warming up"})},
        )
        with MockOpenAIServer(state) as srv:
            ssh = FakeSSHTransport(self.fleet)
            check_n = {"n": 0}
            key_readable = {"ok": False}

            def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
                if cmd == "docker ps --format '{{.Names}}'":
                    return SSHResult(node.host, cmd, 0, "sparkrun_t4_solo\n", "")
                if cmd.startswith("docker exec ") and " cat " in cmd:
                    if key_readable["ok"]:
                        return SSHResult(node.host, cmd, 0, "secret-token-123\n", "")
                    return SSHResult(node.host, cmd, 1, "", "No such file")
                if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                    check_n["n"] += 1
                    if key_readable["ok"] and check_n["n"] >= 3:
                        state.surfaces["/v1/chat/completions"] = (200, {"choices": [{"message": {"content": "ok"}}]})
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        _sample_out(pid=301, rchar=1000 * check_n["n"], logsize=100 * check_n["n"]),
                        "",
                    )
                if cmd == "cat /proc/meminfo":
                    return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
                if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                    return SSHResult(node.host, cmd, 0, "", "")
                return None

            ssh.add_handler(_handle)

            # Case 1: Keyed /v1/models with unreadable key -> stays no_probe until timeout (NEVER healthy).
            clock1 = FakeClock()
            wd1 = BootWatchdog(
                ssh,
                http_call=default_http_call,
                stop_fn=lambda _t: None,
                clock=clock1.monotonic,
                wall_clock=clock1.time,
                sleep_fn=clock1.sleep,
            )
            with tempfile.TemporaryDirectory() as td:
                res1 = wd1.wait_until_ready(
                    endpoint=srv.base_url,
                    task_id="t4",
                    rank0_node=self.node0,
                    log_dir=Path(td),
                    interval_s=10.0,
                    ready_timeout_s=20.0,
                    require_inference=True,
                )
            self.assertEqual(res1.verdict, "timeout")
            self.assertTrue(any("verdict=no_probe" in ln for ln in res1.log_lines))

            # Case 2: Readable key via docker exec; /health 200 with 503 chat holds at loading, then 200 -> chat.
            key_readable["ok"] = True
            check_n["n"] = 0
            clock2 = FakeClock()
            wd2 = BootWatchdog(
                ssh,
                http_call=default_http_call,
                stop_fn=lambda _t: None,
                clock=clock2.monotonic,
                wall_clock=clock2.time,
                sleep_fn=clock2.sleep,
            )
            with tempfile.TemporaryDirectory() as td:
                res2 = wd2.wait_until_ready(
                    endpoint=srv.base_url,
                    task_id="t4",
                    rank0_node=self.node0,
                    log_dir=Path(td),
                    interval_s=10.0,
                    require_inference=True,
                )
            self.assertEqual(res2.verdict, "healthy")
            self.assertEqual(res2.surface, "chat")
            self.assertGreaterEqual(res2.checks, 3)

            # Case 3: Pooling engine (no chat/completions, serves /v1/embeddings).
            state.api_key = ""
            state.surfaces = {"/v1/embeddings": (200, {"data": [{"embedding": [0.1, 0.2]}]})}
            clock3 = FakeClock()
            wd3 = BootWatchdog(
                ssh,
                http_call=default_http_call,
                stop_fn=lambda _t: None,
                clock=clock3.monotonic,
                wall_clock=clock3.time,
                sleep_fn=clock3.sleep,
            )
            with tempfile.TemporaryDirectory() as td:
                res3 = wd3.wait_until_ready(
                    endpoint=srv.base_url,
                    task_id="t4",
                    rank0_node=self.node0,
                    log_dir=Path(td),
                    interval_s=10.0,
                    require_inference=True,
                )
            self.assertEqual(res3.verdict, "healthy")
            self.assertEqual(res3.surface, "embeddings")

    def _wait_for_inference(
        self, surfaces: dict[str, tuple[int, dict[str, Any]]], *, task_id: str
    ) -> tuple[Any, MockOpenAIState]:
        state = MockOpenAIState(model_id="d1-test", surfaces=surfaces)
        with MockOpenAIServer(state) as srv:
            ssh = FakeSSHTransport(self.fleet)

            def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
                if cmd == "docker ps --format '{{.Names}}'":
                    return SSHResult(node.host, cmd, 0, f"sparkrun_{task_id}_solo\n", "")
                if cmd.startswith("docker exec ") and " cat " in cmd:
                    return SSHResult(node.host, cmd, 1, "", "No such file")
                if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                    return SSHResult(
                        node.host,
                        cmd,
                        0,
                        _sample_out(pid=401, rchar=1000, logsize=100),
                        "",
                    )
                if cmd == "cat /proc/meminfo":
                    return SSHResult(
                        node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", ""
                    )
                if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                    return SSHResult(node.host, cmd, 0, "", "")
                return None

            ssh.add_handler(_handle)
            clock = FakeClock()
            wd = BootWatchdog(
                ssh,
                http_call=default_http_call,
                stop_fn=lambda _t: None,
                clock=clock.monotonic,
                wall_clock=clock.time,
                sleep_fn=clock.sleep,
            )
            with tempfile.TemporaryDirectory() as td:
                res = wd.wait_until_ready(
                    endpoint=srv.base_url,
                    task_id=task_id,
                    rank0_node=self.node0,
                    log_dir=Path(td),
                    interval_s=10.0,
                    require_inference=True,
                )
        return res, state

    def test_require_inference_probes_decision_surfaces_not_chat(self) -> None:
        """Decision serves answer /v1/systemone or /v1/score; chat is never tried."""
        cases = (
            (
                "decision",
                "/v1/systemone",
                {"answers": {"refund": {"type": "noul", "label": True}}},
            ),
            ("score", "/v1/score", {"data": [{"index": 0, "score": 0.5}]}),
        )
        for index, (surface, path, payload) in enumerate(cases):
            with self.subTest(surface=surface):
                res, state = self._wait_for_inference(
                    {path: (200, payload)}, task_id=f"t5{index}"
                )
                self.assertEqual(res.verdict, "healthy")
                self.assertEqual(res.surface, surface)
                paths = [p for p, _ in state.post_bodies]
                self.assertIn(path, paths)
                self.assertNotIn("/v1/chat/completions", paths)
                self.assertNotIn("/v1/completions", paths)
                body = next(body for p, body in state.post_bodies if p == path)
                self.assertEqual(body.get("model"), "d1-test")
                if surface == "decision":
                    self.assertTrue(body.get("state"))
                    self.assertIsInstance(body.get("questions"), dict)
                    self.assertTrue(body["questions"])
                else:
                    self.assertEqual(body.get("text_1"), "ping")
                    self.assertEqual(body.get("text_2"), ["ping"])

    def test_probe_inference_decision_metadata_never_chats(self) -> None:
        """Models declaring decision-only outputs never get chat/completion probes."""
        base = "http://198.51.100.9:8000"
        models = {
            "data": [
                {
                    "id": "omega-decision",
                    "architecture": {"output_modalities": ["decisions"]},
                }
            ]
        }

        def _answer(
            systemone: tuple[int, bytes],
        ) -> tuple[str, str | None]:
            calls: list[str] = []

            def http_call(
                url: str,
                payload: dict[str, Any] | None,
                headers: dict[str, str] | None,
                timeout: float,
            ) -> tuple[int, bytes]:
                calls.append(url)
                if url == base + "/v1/models":
                    return 200, json.dumps(models).encode()
                if url == base + "/v1/systemone":
                    return systemone
                if url in (base + "/v1/chat/completions", base + "/v1/completions"):
                    return 200, b'{"choices": [{"message": {"content": "pong"}}]}'
                return 404, b"{}"

            result = probe_inference(base, "", http_call=http_call)
            self.assertFalse(any("chat/completions" in url for url in calls))
            self.assertFalse(any(url.endswith("/v1/completions") for url in calls))
            return result

        self.assertEqual(
            _answer((200, b'{"answers": {"refund": {"type": "noul"}}}')),
            ("ok", "decision"),
        )
        self.assertEqual(_answer((503, b'{"error": "loading"}')), ("down", None))

    def test_group_scoped_multirank_stall_and_128mib_floor(self) -> None:
        """Peer >=128 MiB movement prevents stall; sub-128 MiB jitter stalls at 600s; no_probe blocks stall."""
        # Part A: Rank 0 flat, Rank 1 moves +200 MiB every 200s -> NEVER stalls across 700s.
        ssh_a = FakeSSHTransport(self.fleet)
        clock_a = FakeClock()
        step_a = {"n": 0}
        stops_a: list[str] = []

        def _handle_a(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                cname = "sparkrun_t5_node_0" if node.node_id == "node-31" else "sparkrun_t5_node_1"
                return SSHResult(node.host, cmd, 0, f"{cname}\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                if node.node_id == "node-31":
                    step_a["n"] += 1
                    return SSHResult(node.host, cmd, 0, _sample_out(pid=10, rchar=500, logsize=200, mem=1 << 30), "")
                # Rank 1 jumps +200 MiB every 2 ticks (every 200s)
                mem1 = (1 << 30) + (step_a["n"] // 2) * (200 << 20)
                return SSHResult(node.host, cmd, 0, _sample_out(pid=20, rchar=500, logsize=200, mem=mem1), "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh_a.add_handler(_handle_a)
        wd_a = BootWatchdog(
            ssh_a,
            http_call=lambda u, *_: (200, b"ok") if step_a["n"] >= 8 and u.endswith("/health") else None,
            stop_fn=stops_a.append,
            clock=clock_a.monotonic,
            wall_clock=clock_a.time,
            sleep_fn=clock_a.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res_a = wd_a.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t5",
                rank0_node=self.node0,
                peer_ranks=(RankTarget(self.node1, "sparkrun_t5_node_1"),),
                log_dir=Path(td),
                interval_s=100.0,
                stall_s=600.0,
            )
        self.assertEqual(res_a.verdict, "healthy")
        self.assertEqual(stops_a, [])

        # Part B: Sub-128 MiB jitter (+32 MiB) across both ranks stalls at 600s!
        ssh_b = FakeSSHTransport(self.fleet)
        clock_b = FakeClock()
        step_b = {"n": 0}
        stops_b: list[str] = []

        def _handle_b(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                cname = "sparkrun_t6_node_0" if node.node_id == "node-31" else "sparkrun_t6_node_1"
                return SSHResult(node.host, cmd, 0, f"{cname}\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                if node.node_id == "node-31":
                    step_b["n"] += 1
                # Alternate +32 MiB / -32 MiB (strictly below MEM_PROGRESS_FLOOR = 128 MiB)
                jitter = (32 << 20) if (step_b["n"] % 2 == 0) else 0
                assert jitter < MEM_PROGRESS_FLOOR
                return SSHResult(node.host, cmd, 0, _sample_out(pid=10, rchar=500, logsize=200, mem=(1 << 30) + jitter), "")
            if cmd.startswith("docker exec -i ") and stdin and "/tmp/sparkrun_serve.log" in stdin:
                return SSHResult(node.host, cmd, 0, "META 10 1764000010\nfrozen\n", "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh_b.add_handler(_handle_b)
        wd_b = BootWatchdog(
            ssh_b,
            http_call=lambda *_: None,
            stop_fn=stops_b.append,
            clock=clock_b.monotonic,
            wall_clock=clock_b.time,
            sleep_fn=clock_b.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res_b = wd_b.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t6",
                rank0_node=self.node0,
                peer_ranks=(RankTarget(self.node1, "sparkrun_t6_node_1"),),
                log_dir=Path(td),
                interval_s=100.0,
                stall_s=600.0,
            )
        self.assertEqual(res_b.verdict, "stalled")
        self.assertEqual(stops_b, ["t6"])
        self.assertEqual(len(res_b.harvested_logs), 2)

    def test_syslog_earlyoom_detection_and_kernel_oom_exclusion(self) -> None:
        """Syslog earlyoom SIGTERM stops immediately; kernel OOM line is NOT earlyoom."""
        # Pure parser negative control: kernel OOM != earlyoom.
        kernel_line = "2026-12-03T18:00:00Z node kernel: Out of memory: Killed process 4242 (vllm)"
        self.assertIsNone(parse_earlyoom_kill(kernel_line))

        # Stale earlyoom entry before boot start is ignored.
        old_line = '2026-12-03T10:00:00Z node earlyoom[900]: sending SIGTERM to process 4242 "VLLM::EngineCor"'
        self.assertIsNone(parse_earlyoom_kill(old_line, since_epoch=1_796_320_000.0))

        # Live earlyoom SIGTERM in /var/log/syslog stops immediately with earlyoom-terminated!
        ssh = FakeSSHTransport(self.fleet)
        clock = FakeClock(wall=1_764_000_000.0)
        stops: list[str] = []

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_t7_solo\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                return SSHResult(node.host, cmd, 0, _sample_out(pid=500, logsize=300), "")
            if cmd.startswith("docker exec -i ") and stdin and "/tmp/sparkrun_serve.log" in stdin:
                return SSHResult(node.host, cmd, 0, "META 20 1764000001\nSIGTERM received\n", "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 35 kB\n", "")
            if cmd == "sh -s" and stdin and "/var/log/syslog" in stdin:
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    '2025-11-24T16:00:05Z host earlyoom[412]: sending SIGTERM to process 4242 "VLLM::EngineCor"\n',
                    "",
                )
            return None

        ssh.add_handler(_handle)
        wd = BootWatchdog(
            ssh,
            http_call=lambda *_: None,
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t7",
                rank0_node=self.node0,
                log_dir=Path(td),
                interval_s=10.0,
            )
        self.assertEqual(res.verdict, "earlyoom")
        self.assertEqual(res.oom_verdict, "earlyoom-terminated")
        self.assertIn("VLLM::EngineCor", res.earlyoom_line)
        self.assertEqual(stops, ["t7"])
        self.assertEqual(len(res.harvested_logs), 1)

    def test_unprobeable_peer_rank_blocks_stall_verdict_negative_control(self) -> None:
        """Negative control: an unprobeable peer rank (no_probe) must block false stall verdicts."""
        ssh = FakeSSHTransport(self.fleet)
        clock = FakeClock()
        ticks = {"n": 0}
        stops: list[str] = []

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                cname = "sparkrun_t8_node_0" if node.node_id == "node-31" else "sparkrun_t8_node_1"
                return SSHResult(node.host, cmd, 0, f"{cname}\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                if node.node_id == "node-31":
                    ticks["n"] += 1
                    return SSHResult(node.host, cmd, 0, _sample_out(pid=10, rchar=100, logsize=200), "")
                # Peer rank unreachable during idle window -> no_probe MUST block stall!
                return SSHResult(node.host, cmd, 255, "", "ssh timeout", transport_error="ssh timeout")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        wd = BootWatchdog(
            ssh,
            http_call=lambda u, *_: (200, b"ok") if ticks["n"] >= 8 and u.endswith("/health") else None,
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t8",
                rank0_node=self.node0,
                peer_ranks=(RankTarget(self.node1, "sparkrun_t8_node_1"),),
                log_dir=Path(td),
                interval_s=100.0,
                stall_s=600.0,
            )
        self.assertEqual(res.verdict, "healthy")
        self.assertEqual(stops, [])

    def test_launcher_nonzero_exit_before_readiness_stops_and_harvests(self) -> None:
        """If sparkrun run exits non-zero while container is still up, harvest and stop immediately."""
        ssh = FakeSSHTransport(self.fleet)
        clock = FakeClock()
        stops: list[str] = []

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_t9_solo\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                return SSHResult(node.host, cmd, 0, _sample_out(pid=50, logsize=128), "")
            if cmd.startswith("docker exec -i ") and stdin and "/tmp/sparkrun_serve.log" in stdin:
                return SSHResult(node.host, cmd, 0, "META 12 1764000010\nrank0 init\n", "")
            if cmd == "cat /proc/meminfo":
                return SSHResult(node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", "")
            if cmd == "sh -s" and stdin and "earlyoom" in stdin:
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        wd = BootWatchdog(
            ssh,
            http_call=lambda *_: None,
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="t9",
                rank0_node=self.node0,
                log_dir=Path(td),
                interval_s=10.0,
                launcher_check=lambda: (False, 1, "rank-0 probe timed out"),
            )
        self.assertEqual(res.verdict, "launcher_exited")
        self.assertEqual(stops, ["t9"])
        self.assertEqual(len(res.harvested_logs), 1)


class ProcScanProbeTests(unittest.TestCase):
    """2026-12-11 decision lane: the image has no `pgrep`, so the pid probe read a healthy
    serve as gone and every leg burned its full 2250 s readiness ceiling. The probe now
    scans `/proc`; a scan that cannot run is unknown, never gone, and an answering
    endpoint is never overridden by a pid observation."""

    PATTERN = "dsgb10_rank|vllm"

    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()
        self.node0 = self.fleet.node_by_id("node-31")

    @staticmethod
    def _tree(cmdlines: dict[str, bytes]) -> Path:
        root = Path(tempfile.mkdtemp())
        for pid, cmd in cmdlines.items():
            (root / pid).mkdir()
            (root / pid / "cmdline").write_bytes(cmd)
        return root

    def _run(self, root: Path) -> str:
        res = subprocess.run(
            ["sh", "-s"],
            input=probe_script(self.PATTERN),
            capture_output=True,
            text=True,
            env={**os.environ, "PROC_ROOT": str(root)},
            timeout=30,
        )
        return res.stdout

    def test_a_matching_cmdline_is_found(self) -> None:
        out = self._run(
            self._tree({"7": b"sleep\x005\n", "4242": b"python3\x00-m\x00vllm\x00serve\x00"})
        )
        self.assertIn("PID 4242", out)
        self.assertNotIn("PID 7", out)
        self.assertIn("SCAN ok", out)

    def test_a_tree_with_no_match_reports_gone(self) -> None:
        out = self._run(self._tree({"7": b"sleep\x005\n"}))
        self.assertIn("SCAN ok", out)
        self.assertNotIn("PID ", out)

    def test_a_scan_that_cannot_run_reports_unknown(self) -> None:
        out = self._run(Path(tempfile.mkdtemp()) / "missing")
        self.assertIn("SCAN err", out)

    def test_scan_err_is_no_probe_and_never_a_death(self) -> None:
        """Unknown resets the dead count and never stops a boot the endpoint calls ready."""
        ssh = FakeSSHTransport(self.fleet)
        stops: list[str] = []
        clock = FakeClock()

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_p1_solo\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                return SSHResult(
                    node.host,
                    cmd,
                    0,
                    "SCAN err\nLOGSIZE 512\nMEM 1000\nFATAL \n",
                    "",
                )
            if cmd == "cat /proc/meminfo":
                return SSHResult(
                    node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", ""
                )
            return None

        ssh.add_handler(_handle)
        wd = BootWatchdog(
            ssh,
            http_call=lambda url, _payload, _headers, _timeout: (
                (200, b"ok") if url.endswith("/health") else None
            ),
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="p1",
                rank0_node=self.node0,
                log_dir=Path(td),
                interval_s=10.0,
            )
        self.assertEqual(res.verdict, "healthy")
        self.assertFalse(res.stopped)
        self.assertEqual(stops, [])
        self.assertTrue(
            any("serve_pid=unprobed" in line for line in res.log_lines),
            res.log_lines,
        )
        self.assertFalse(
            any("verdict=dead" in line for line in res.log_lines), res.log_lines
        )

    def test_endpoint_200_with_no_matching_pid_is_ready(self) -> None:
        """A completed scan that finds nothing is gone, but a 200 endpoint still wins."""
        ssh = FakeSSHTransport(self.fleet)
        stops: list[str] = []
        clock = FakeClock()

        def _handle(node: NodeConfig, cmd: str, stdin: str | None) -> SSHResult | None:
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_p2_solo\n", "")
            if cmd.startswith("docker exec -i ") and stdin and "LOGSIZE" in stdin:
                return SSHResult(
                    node.host, cmd, 0, "SCAN ok\nLOGSIZE 512\nMEM 1000\nFATAL \n", ""
                )
            if cmd == "cat /proc/meminfo":
                return SSHResult(
                    node.host, cmd, 0, "MemTotal: 1000 kB\nMemAvailable: 500 kB\n", ""
                )
            return None

        ssh.add_handler(_handle)
        wd = BootWatchdog(
            ssh,
            http_call=lambda url, _payload, _headers, _timeout: (
                (200, b"ok") if url.endswith("/health") else None
            ),
            stop_fn=stops.append,
            clock=clock.monotonic,
            wall_clock=clock.time,
            sleep_fn=clock.sleep,
        )
        with tempfile.TemporaryDirectory() as td:
            res = wd.wait_until_ready(
                endpoint="http://198.51.100.31:8000",
                task_id="p2",
                rank0_node=self.node0,
                log_dir=Path(td),
                interval_s=10.0,
            )
        self.assertEqual(res.verdict, "healthy")
        self.assertEqual(stops, [])
        self.assertEqual(res.checks, 1)
        self.assertTrue(
            any("serve_pid=gone" in line for line in res.log_lines), res.log_lines
        )


class FlareServePatternTests(unittest.TestCase):
    """2026-12-23: flare-glp boots run `flare run` and `flare-glp-proxy`, neither in the
    default pattern. Endpoint-down loading therefore read `serve_pid=gone` and classified
    `dead_candidate`, reaped at `--dead-grace` while still loading."""

    OLD = "dsgb10_rank|dsfront|tensorfold|llama-server|sglang|vllm|python3|python"
    SERVE_PIDS = {"268", "269"}
    CMDLINES = {
        "240": (
            b"bash\x00-c\x00set -euo pipefail\nflare-glp-supervisor\x00head\x0039\x00"
            b"flare\x00run\x00model.safetensors\x00flare-glp-proxy\x00--listen\x000.0.0.0:8000\x00"
        ),
        "268": (
            b"flare\x00run\x00/cache/huggingface/hub/models--littlecedar--"
            b"DeepSeek-V4.1-Flash-1214-FLARE-Weightless/flare-glp-materialized/"
            b"94496e4adea3256a4b9f873fb67c5539b202fe20/model.safetensors\x00"
            b"--gpus\x000\x00--tensor-parallel\x004\x00--host\x00127.0.0.1\x00--port\x0018000\x00"
        ),
        "269": (
            b"flare-glp-proxy\x00--listen\x000.0.0.0:8000\x00--upstream\x00"
            b"http://127.0.0.1:18000\x00--primary-model\x00deepseek-ai/DeepSeek-V4.1-Flash-1214\x00"
        ),
        "416": b"python3\x00/cache/runtime/mod/logprefix.py\x00flare\x00run\x00",
        "417": b"tail\x00-F\x00/cache/runtime/flare/logs/flare.log\x00",
        "501": b"python3\x00tools/boot-watchdog.py\x00--serve-pattern\x00flare run\x00",
    }
    IO = {
        "268": "rchar: 9000000000\nwchar: 10\n",
        "269": "rchar: 1000\nwchar: 200000\n",
    }

    def _tree(self) -> Path:
        root = Path(tempfile.mkdtemp())
        for pid, cmd in self.CMDLINES.items():
            (root / pid).mkdir()
            (root / pid / "cmdline").write_bytes(cmd)
            if pid in self.IO:
                (root / pid / "io").write_text(self.IO[pid], encoding="utf-8")
        return root

    def _run(self, pattern: str) -> str:
        res = subprocess.run(
            ["sh", "-s"],
            input=probe_script(pattern),
            capture_output=True,
            text=True,
            env={**os.environ, "PROC_ROOT": str(self._tree())},
            timeout=30,
        )
        return res.stdout

    @staticmethod
    def _pids(out: str) -> set[str]:
        return {line.split()[1] for line in out.splitlines() if line.startswith("PID ")}

    def test_the_default_pattern_finds_the_flare_engine_and_proxy(self) -> None:
        out = self._run(SERVE_PATTERN)
        self.assertEqual(self._pids(out), self.SERVE_PIDS, out)
        self.assertIn("SCAN ok", out)
        self.assertNotIn("PID 240", out, "the bash -c supervisor wrapper must stay skipped")
        self.assertNotIn("PID 416", out, "logprefix carries flare run in its argv")
        self.assertNotIn("PID 417", out, "a path containing 'flare' is not the serve")
        self.assertNotIn("PID 501", out, "the watchdog's own argv carries the pattern")

    def test_the_new_pattern_keeps_a_loading_flare_boot_loading(self) -> None:
        out = self._run(SERVE_PATTERN)
        alive, io = pick_busiest_io(out)
        self.assertTrue(alive)
        self.assertEqual(io, (9000000000, 10), "the engine must win the busiest-reader pick")
        self.assertEqual(decide_verdict(False, alive, 1), "loading")

    def test_control_the_old_pattern_missed_flare_and_read_dead_candidate(self) -> None:
        out = self._run(self.OLD)
        self.assertEqual(self._pids(out), set(), out)
        alive, _io = pick_busiest_io(out)
        self.assertFalse(alive)
        self.assertEqual(
            decide_verdict(False, alive, 1),
            "dead_candidate",
            "the old pattern reproduced the loading-boot reap",
        )


if __name__ == "__main__":
    unittest.main()
