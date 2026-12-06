"""Descriptor-budget regression: sync API plus SSE streams must not leak fds.

The probe runs in a subprocess with ``RLIMIT_NOFILE=256`` so the historical
per-request leak trips EMFILE instead of growing to the host limit. Control
mode disables connection closing and must still detect the leak.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

HAVE_DJANGO = importlib.util.find_spec("django") is not None
ROOT = Path(__file__).resolve().parents[1]


def _run_probe(*args: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    env = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "tests.fdprobe", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    payload = json.loads(lines[-1]) if lines else {}
    return proc, payload


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class FdBudgetTests(unittest.TestCase):
    def test_api_and_sse_load_keeps_fd_count_steady(self) -> None:
        proc, payload = _run_probe()
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        self.assertFalse(payload.get("emfile_seen"), payload)
        self.assertLessEqual(payload.get("delta", 10_000), 8, payload)
        self.assertLessEqual(
            payload.get("db_fds_after_sse", 10_000),
            payload.get("db_fds_before_sse", -1),
            payload,
        )

    def test_control_mode_still_detects_the_leak(self) -> None:
        proc, payload = _run_probe("--control")
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        self.assertTrue(payload.get("emfile_seen") or payload.get("delta", 0) > 40, payload)


if __name__ == "__main__":
    unittest.main()
