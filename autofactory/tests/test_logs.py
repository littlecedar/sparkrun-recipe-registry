"""Daemon log plumbing: bounded tail, incremental follower, file logging, and API/CLI transport."""

from __future__ import annotations

import contextlib
import io
import logging
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
import urllib.request

from autofactory.api import FactoryAPI
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.logs import LogFollower, configure_logging, read_tail
from autofactory.server import AutofactoryServer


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
        self.srv = AutofactoryServer(self.api, host="127.0.0.1", port=0).start(background=True)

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


class BackgroundLoopLoggingTests(unittest.TestCase):
    def test_scheduler_and_probe_loop_failures_are_logged(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        api = FactoryAPI(db)

        def boom_tick() -> None:
            raise RuntimeError("tick boom")

        def boom_probe() -> None:
            raise RuntimeError("probe boom")

        api.scheduler = SimpleNamespace(tick=boom_tick)
        api._fleet_prober = boom_probe

        def maintenance() -> None:
            raise RuntimeError("maintenance boom")

        srv = AutofactoryServer(
            api,
            host="127.0.0.1",
            port=0,
            scheduler_interval_s=0.05,
            probe_interval_s=0.05,
            maintenance_fn=maintenance,
        )
        try:
            with self.assertLogs("autofactory.server", "ERROR") as caught:
                srv.start(background=True)
                time.sleep(0.4)
                srv.stop()
        finally:
            srv.stop()
            db.close()
        output = "\n".join(caught.output)
        self.assertIn("scheduler tick failed", output)
        self.assertIn("scheduler maintenance failed", output)
        self.assertIn("fleet probe failed", output)


if __name__ == "__main__":
    unittest.main()
