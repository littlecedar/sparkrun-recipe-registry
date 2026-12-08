# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""`bin/autofactory-deploy`: dry-run report, refusals, and the self-check ordering.

The live paths are the pinned checkout and two user units; these fixtures stand a
bare origin and a clone in a temp dir. Every mode exercised here exits before it
would pause, restart, or sync a real service.
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "bin" / "autofactory-deploy"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "deploy-test",
    "GIT_AUTHOR_EMAIL": "deploy-test@example.invalid",
    "GIT_COMMITTER_NAME": "deploy-test",
    "GIT_COMMITTER_EMAIL": "deploy-test@example.invalid",
}


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
        env=dict(os.environ, **GIT_ENV),
    )
    return proc.stdout.strip()


class DeployFixture:
    """A bare origin plus a deployed clone of it, on branch main."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.seed = root / "seed"
        self.origin = root / "origin.git"
        self.dest = root / "dest"
        self.state = root / "state"
        self.state.mkdir()
        self.seed.mkdir()
        git(self.seed, "init", "--quiet", "-b", "main")
        (self.seed / "autofactory" / "autofactory").mkdir(parents=True)
        (self.seed / "autofactory" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (self.seed / "autofactory" / "autofactory" / "db.py").write_text(
            "SCHEMA_VERSION = 12\n", encoding="utf-8"
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed")
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.origin)],
                       check=True, capture_output=True)
        git(self.seed, "remote", "add", "origin", str(self.origin))
        git(self.seed, "push", "--quiet", "origin", "main")
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.dest)],
                       check=True, capture_output=True, env=dict(os.environ, **GIT_ENV))
        git(self.dest, "checkout", "--quiet", "main")

    def advance(self, lock: str = "version = 2\n") -> None:
        (self.seed / "autofactory" / "uv.lock").write_text(lock, encoding="utf-8")
        git(self.seed, "commit", "--quiet", "-am", "bump lock")
        git(self.seed, "push", "--quiet", "origin", "main")

    def live_runs(self, count: int) -> None:
        db = sqlite3.connect(self.state / "factory.db")
        db.execute("create table if not exists stage_runs (id text, status text)")
        db.execute("delete from stage_runs")
        for i in range(count):
            db.execute("insert into stage_runs values (?, 'running')", (f"run-{i}",))
        db.commit()
        db.close()

    def head(self) -> str:
        return git(self.dest, "rev-parse", "HEAD")

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(
            os.environ,
            AUTOFACTORY_DEPLOY_DIR=str(self.dest),
            AUTOFACTORY_DEPLOY_STATE_DIR=str(self.state),
            AUTOFACTORY_DEPLOY_HEALTH_URL="http://127.0.0.1:9/api/health",
            AUTOFACTORY_DEPLOY_API="http://127.0.0.1:9/api",
            AUTOFACTORY_DEPLOY_PORTS="9",
            AUTOFACTORY_DEPLOY_DRAIN_SECONDS="5",
        )
        return subprocess.run(
            [str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=env,
        )


class DeployScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fx = DeployFixture(Path(self._tmp.name))

    def test_dry_run_reports_pause_drain_forward_restart_resume(self) -> None:
        before = self.fx.head()
        self.fx.advance()
        self.fx.live_runs(3)
        proc = self.fx.run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("commits behind: 1", proc.stdout)
        self.assertIn("lock changed:   yes", proc.stdout)
        self.assertIn("live stage runs: 3", proc.stdout)
        self.assertIn("dry-run: would pause, drain 3 live stage run(s)", proc.stdout)
        self.assertIn("fast-forward", proc.stdout)
        self.assertIn("uv sync --frozen", proc.stdout)
        self.assertIn("restart both units, verify, resume the scheduler", proc.stdout)
        self.assertEqual(self.fx.head(), before, "dry-run moved HEAD")

    def test_dry_run_no_resume_flag_keeps_scheduler_paused(self) -> None:
        self.fx.advance()
        proc = self.fx.run("--dry-run", "--no-resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("leave the scheduler paused", proc.stdout)

    def test_dry_run_is_up_to_date(self) -> None:
        proc = self.fx.run("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already at origin/main", proc.stdout)
        self.assertNotIn("dry-run: would", proc.stdout)

    def test_refuses_dirty_deployed_tree(self) -> None:
        before = self.fx.head()
        self.fx.advance()
        (self.fx.dest / "autofactory" / "uv.lock").write_text("local edit\n", encoding="utf-8")
        proc = self.fx.run("--apply")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("dirty", proc.stderr)
        self.assertEqual(self.fx.head(), before)

    def test_refuses_off_main_checkout(self) -> None:
        git(self.fx.dest, "checkout", "--quiet", "-b", "side")
        proc = self.fx.run("--apply")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("branch main", proc.stderr)

    def test_self_check_proves_the_ordered_steps(self) -> None:
        proc = self.fx.run("--self-check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "PASS: self-check resume-after-verify: "
            "pause drain fast-forward restart verify resume", proc.stdout,
        )
        self.assertIn(
            "PASS: self-check prior-paused-stays-paused: "
            "pause drain fast-forward restart verify", proc.stdout,
        )
        self.assertIn(
            "PASS: self-check no-resume-flag: "
            "pause drain fast-forward restart verify", proc.stdout,
        )
        self.assertIn(
            "PASS: self-check lock-change-sync-order: "
            "pause drain fast-forward sync restart verify resume", proc.stdout,
        )


if __name__ == "__main__":
    unittest.main()