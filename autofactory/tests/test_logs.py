"""Daemon log plumbing: bounded tail, incremental follower, file logging, and API/CLI transport."""

from __future__ import annotations

import contextlib
import io
import logging
from pathlib import Path
import tempfile
import unittest
import urllib.request

from autofactory.api import FactoryAPI
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.logs import LogFollower, configure_logging, read_tail
from tests.support import FactoryTestServer


class LogTailTests(unittest.TestCase):
    def test_read_tail_returns_last_lines_and_empty_for_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "d.log"
            path.write_text("one\ntwo\nthree\n", encoding="utf-8")
            self.assertEqual(read_tail(path, 2), ["two", "three"])
            self.assertEqual(read_tail(Path(td) / "missing.log", 5), [])

    def test_follower_tails_then_appends_and_handles_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "d.log"
            path.write_text("a\nb\nc\n", encoding="utf-8")
            follower = LogFollower(path)
            self.assertEqual(follower.start(10), ["a", "b", "c"])
            self.assertEqual(follower.poll(), [])

            with path.open("a", encoding="utf-8") as fh:
                fh.write("d\n")
            self.assertEqual(follower.poll(), ["d"])

            path.write_text("x\n", encoding="utf-8")
            self.assertEqual(follower.poll(), ["x"])


class ConfigureLoggingTests(unittest.TestCase):
    def test_writes_formatted_line_to_file(self) -> None:
        logger = logging.getLogger("autofactory")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "d.log"
            logger.handlers.clear()
            try:
                configure_logging(path)
                logging.getLogger("autofactory").info("hello-log-line")
            finally:
                for handler in logger.handlers:
                    handler.close()
                logger.handlers.clear()
            self.assertIn("hello-log-line", path.read_text(encoding="utf-8"))


class LogTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.log_path = Path(self._td.name) / "d.log"
        self.log_path.write_text("first\nsecond\nthird\n", encoding="utf-8")
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.api = FactoryAPI(self.db, log_path=self.log_path)
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    def test_log_stream_once_returns_tail(self) -> None:
        url = f"{self.srv.base_url}/api/logs/stream?lines=2&once=1"
        with urllib.request.urlopen(url, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
        self.assertIn("event: log", body)
        self.assertIn("second", body)
        self.assertIn("third", body)
        self.assertNotIn("first", body)

    def test_cli_logs_prints_tail(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.srv.base_url, "logs", "--lines", "2"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("second", out)
        self.assertIn("third", out)


if __name__ == "__main__":
    unittest.main()
