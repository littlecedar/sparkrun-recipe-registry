"""Streaming SSH transport: line delivery, typed errors, timeouts, cancellation."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from autofactory.ssh import SSHClient, SSHStreamError, SSHStream
from tests.support import make_test_fleet_config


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


if __name__ == "__main__":
    unittest.main()
