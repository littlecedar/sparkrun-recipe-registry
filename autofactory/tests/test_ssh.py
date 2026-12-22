"""Streaming SSH transport: line delivery, typed errors, timeouts, cancellation."""

from __future__ import annotations

import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from autofactory.ssh import (
    SSHClient,
    SSHResult,
    SSHStream,
    SSHStreamError,
    build_stop_pgid_script,
    cleanup_confirmed,
    parse_pgid_stop_output,
    run_head_owned,
)
from tests.support import FakeSSHTransport, make_test_fleet_config


def _fake_ssh(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class SSHStreamTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_lines_and_byte_counts_then_clean_eof(self) -> None:
        binary = _fake_ssh(
            self.root / "ssh",
            "printf 'alpha\\n'; sleep 0.05; printf 'beta\\n'; exit 0",
        )
        client = SSHClient(self.fleet, ssh_binary=binary)
        stream = client.stream_lines("node-31", "tail -F x", idle_timeout_s=5.0)
        try:
            first = next(stream)
            second = next(stream)
            self.assertEqual((first.text, first.nbytes), ("alpha", 6))
            self.assertEqual((second.text, second.nbytes), ("beta", 5))
            with self.assertRaises(StopIteration):
                next(stream)
        finally:
            stream.close()

    def test_unreachable_is_typed_and_no_probe(self) -> None:
        binary = _fake_ssh(self.root / "ssh", "echo 'connect: refused' >&2; exit 255")
        client = SSHClient(self.fleet, ssh_binary=binary)
        stream = client.stream_lines("node-31", "tail -F x", idle_timeout_s=5.0)
        try:
            with self.assertRaises(SSHStreamError) as caught:
                next(stream)
            self.assertEqual(caught.exception.kind, "unreachable")
            self.assertTrue(caught.exception.no_probe)
            self.assertIn("refused", caught.exception.detail)
        finally:
            stream.close()

    def test_unreachable_detail_survives_a_slow_stderr_reader(self) -> None:
        """The typed detail must not depend on which reader thread wins the exit.

        The stderr drain is a separate thread; the exit sentinel can be queued
        first, and the old code then reported "ssh exit 255" with no reason. A
        deliberately slow reader is the load condition, made deterministic.
        """
        binary = _fake_ssh(self.root / "ssh", "echo 'connect: refused' >&2; exit 255")
        client = SSHClient(self.fleet, ssh_binary=binary)
        original = SSHStream._read_stderr

        def slow_reader(stream) -> None:
            time.sleep(0.3)
            original(stream)

        with mock.patch.object(SSHStream, "_read_stderr", slow_reader):
            stream = client.stream_lines("node-31", "tail -F x", idle_timeout_s=5.0)
            try:
                with self.assertRaises(SSHStreamError) as caught:
                    next(stream)
                self.assertEqual(caught.exception.kind, "unreachable")
                self.assertIn("refused", caught.exception.detail)
            finally:
                stream.close()

    def test_idle_timeout_kills_the_group(self) -> None:
        binary = _fake_ssh(self.root / "ssh", "sleep 30")
        client = SSHClient(self.fleet, ssh_binary=binary)
        stream = client.stream_lines("node-31", "tail -F x", idle_timeout_s=0.4)
        started = time.monotonic()
        try:
            with self.assertRaises(SSHStreamError) as caught:
                next(stream)
            self.assertEqual(caught.exception.kind, "idle_timeout")
            self.assertLess(time.monotonic() - started, 5.0)
        finally:
            stream.close()

    def test_close_cancels_a_long_lived_stream(self) -> None:
        binary = _fake_ssh(self.root / "ssh", "while true; do echo tick; sleep 0.1; done")
        client = SSHClient(self.fleet, ssh_binary=binary)
        stream = client.stream_lines("node-31", "tail -F x", idle_timeout_s=30.0)
        self.assertEqual(next(stream).text, "tick")
        stream.close()
        with self.assertRaises(SSHStreamError):
            next(stream)
        self.assertIsNotNone(stream.returncode)


class _BashHeadTransport:
    """Runs head commands locally through bash with SSH-like timeout semantics."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def run_head(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        stdin_text: str | None = None,
    ) -> SSHResult:
        self.commands.append(command)
        started = time.monotonic()
        # File-backed output so a killed outer shell's orphaned setsid child
        # cannot hold local pipes open the way a killed ssh client cannot.
        with tempfile.TemporaryFile("w+b") as out_f, tempfile.TemporaryFile("w+b") as err_f:
            proc = subprocess.Popen(
                ["bash", "-c", command],
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
            )
            timed_out = False
            try:
                proc.communicate(
                    input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                proc.wait(timeout=2.0)
            out_f.seek(0)
            err_f.seek(0)
            out = out_f.read().decode("utf-8", "replace")
            err = err_f.read().decode("utf-8", "replace")
        return SSHResult(
            host="local",
            command=command,
            returncode=None if timed_out else proc.returncode,
            stdout=out,
            stderr=err,
            transport_error=f"ssh command timed out after {timeout:.1f}s" if timed_out else "",
            timed_out=timed_out,
            duration_s=time.monotonic() - started,
        )


class _TimeoutThenBashTransport(_BashHeadTransport):
    """Returns a timeout for the owned command, then runs cleanup locally."""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def run_head(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        stdin_text: str | None = None,
    ) -> SSHResult:
        self.calls += 1
        if self.calls == 1:
            return SSHResult(
                host="local",
                command=command,
                returncode=None,
                stdout="",
                stderr="progress: still running\n",
                transport_error=f"ssh command timed out after {timeout:.1f}s",
                timed_out=True,
            )
        return super().run_head(command, timeout=timeout, stdin_text=stdin_text)


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _wait_int(path: Path, deadline_s: float = 3.0) -> int:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        value = _read_int(path)
        if value is not None:
            return value
        time.sleep(0.05)
    raise AssertionError(f"pid file did not appear: {path}")


def _assert_pid_gone(pid: int, deadline_s: float = 5.0) -> None:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    raise AssertionError(f"process {pid} survived owned group cleanup")


class OwnedRunPgidTests(unittest.TestCase):
    def test_owned_run_normal_exit_keeps_rc_and_removes_markers(self) -> None:
        transport = _BashHeadTransport()
        with tempfile.TemporaryDirectory() as td:
            marker_dir = Path(td) / "marker"
            res = run_head_owned(
                transport,
                "echo hello-owned; exit 0",
                timeout=10.0,
                marker_dir=str(marker_dir),
            )
            self.assertTrue(res.ok, res)
            self.assertEqual(res.returncode, 0)
            self.assertIn("hello-owned", res.stdout)
            self.assertEqual((marker_dir / "launch.rc").read_text(encoding="utf-8").strip(), "0")
            self.assertFalse((marker_dir / "launch.pgid").exists())
            self.assertFalse((marker_dir / "launch.boot").exists())
            self.assertFalse((marker_dir / "launch.start").exists())
            self.assertEqual(res.remote_cleanup_state, "")

    def test_owned_run_timeout_kills_child_and_grandchild_and_confirms_cleanup(self) -> None:
        transport = _BashHeadTransport()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            marker_dir = root / "marker"
            child_file = root / "child.pid"
            grand_file = root / "grandchild.pid"
            command = (
                f"(sleep 120 & echo $! > {shlex.quote(str(grand_file))}; wait) & "
                f"echo $! > {shlex.quote(str(child_file))}; wait"
            )
            res = run_head_owned(
                transport,
                command,
                timeout=1.0,
                marker_dir=str(marker_dir),
                cleanup_timeout=10.0,
            )
            self.assertTrue(res.timed_out)
            self.assertIsNone(res.returncode)
            self.assertIn("ssh command timed out after 1.0s", res.transport_error)
            self.assertTrue(cleanup_confirmed(res.remote_cleanup_state), res.remote_cleanup_state)
            self.assertIn(res.remote_cleanup_state, {"terminated", "killed"})
            child = _wait_int(child_file)
            grand = _wait_int(grand_file)
            _assert_pid_gone(child)
            _assert_pid_gone(grand)
            self.assertFalse(marker_dir.exists(), "confirmed stop must remove marker dir")
            self.assertIn("STATE=", transport.commands[1])

    def test_cleanup_transport_failure_is_unverified_not_success(self) -> None:
        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        with tempfile.TemporaryDirectory() as td:
            marker_dir = Path(td) / "marker"
            marker_dir.mkdir()
            (marker_dir / "launch.pgid").write_text("4242\n", encoding="utf-8")

            def _handle(node, cmd, _stdin):
                if "STATE=" in cmd:
                    return SSHResult(
                        node.host,
                        cmd,
                        None,
                        "",
                        "",
                        transport_error="ssh exec error: connection lost",
                        timed_out=False,
                    )
                return SSHResult(
                    node.host,
                    cmd,
                    None,
                    "State directory: /tmp/state\n",
                    "progress line\n",
                    transport_error="ssh command timed out after 4800.0s",
                    timed_out=True,
                )

            ssh.add_handler(_handle)
            res = run_head_owned(
                ssh,
                "sparkrun benchmark performance",
                timeout=4800.0,
                marker_dir=str(marker_dir),
                cleanup_timeout=20.0,
            )
            self.assertTrue(res.timed_out)
            self.assertIsNone(res.returncode)
            self.assertEqual(res.transport_error, "ssh command timed out after 4800.0s")
            self.assertFalse(cleanup_confirmed(res.remote_cleanup_state))
            self.assertEqual(res.remote_cleanup_state, "no_probe")
            self.assertIn("connection lost", res.remote_cleanup_detail)
            self.assertTrue(marker_dir.exists(), "unconfirmed stop must preserve markers")

    def test_cleanup_exception_is_unverified_not_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            marker_dir = Path(td) / "marker"
            marker_dir.mkdir()

            class _ExplodingTransport:
                calls = 0

                def run_head(self, command, *, timeout=60.0, stdin_text=None):
                    self.calls += 1
                    if self.calls == 1:
                        return SSHResult(
                            "local", command, None, "", "",
                            transport_error="ssh command timed out after 1.0s",
                            timed_out=True,
                        )
                    raise RuntimeError("ssh binary vanished")

            res = run_head_owned(
                _ExplodingTransport(),
                "sleep 60",
                timeout=1.0,
                marker_dir=str(marker_dir),
                cleanup_timeout=5.0,
            )
            self.assertTrue(res.timed_out)
            self.assertFalse(cleanup_confirmed(res.remote_cleanup_state))
            self.assertEqual(res.remote_cleanup_state, "no_probe")
            self.assertIn("ssh binary vanished", res.remote_cleanup_detail)
            self.assertTrue(marker_dir.exists())

    def test_boot_and_start_mismatch_never_signal_a_live_unrelated_process(self) -> None:
        unrelated = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (unrelated.poll() is None and unrelated.kill(), unrelated.wait()))
        try:
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
            stat = Path(f"/proc/{unrelated.pid}/stat").read_text(encoding="utf-8")
            starttime = stat[stat.rfind(")") + 2 :].split()[19]
            for state, boot, start in (
                ("boot_mismatch", "00000000-0000-0000-0000-000000000000", starttime),
                ("pid_reused", boot_id, str(int(starttime) + 123456)),
            ):
                with self.subTest(state=state), tempfile.TemporaryDirectory() as td:
                    marker_dir = Path(td) / "marker"
                    marker_dir.mkdir()
                    (marker_dir / "launch.pgid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
                    (marker_dir / "launch.boot").write_text(boot + "\n", encoding="utf-8")
                    (marker_dir / "launch.start").write_text(start + "\n", encoding="utf-8")
                    transport = _TimeoutThenBashTransport()
                    res = run_head_owned(
                        transport,
                        "sleep 60",
                        timeout=1.0,
                        marker_dir=str(marker_dir),
                        cleanup_timeout=5.0,
                    )
                    self.assertEqual(res.remote_cleanup_state, state)
                    self.assertTrue(cleanup_confirmed(res.remote_cleanup_state))
                    self.assertIsNone(unrelated.poll(), "unrelated process was signalled")
        finally:
            if unrelated.poll() is None:
                unrelated.kill()
                unrelated.wait()

    def test_legacy_stop_parser_keeps_no_stage_dir_confirmed(self) -> None:
        parsed = parse_pgid_stop_output(
            SSHResult("local", "stop", 0, "STATE=no_stage_dir\n", ""),
        )
        self.assertFalse(parsed.stopped)
        self.assertFalse(cleanup_confirmed("no_stage_dir"))
        # Fleet's launcher wrapper opts into the legacy state.
        from autofactory.fleet import parse_launcher_stop_output

        legacy = parse_launcher_stop_output(
            SSHResult("local", "stop", 0, "STATE=no_stage_dir\n", "")
        )
        self.assertTrue(legacy.stopped)
        self.assertEqual(legacy.state, "no_stage_dir")
        self.assertTrue(build_stop_pgid_script("/nonexistent", missing_state="no_marker"))


if __name__ == "__main__":
    unittest.main()
