# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""`bin/autofactory-deploy` against a throwaway origin: dry-run, refusals, apply guard.

The script's live paths are the pinned checkout and two user units; these fixtures
stand a bare origin and a clone in a temp dir and never touch systemd, uv, or the
real state dir (dry-run and every refusal exit before those steps).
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

    def head(self) -> str:
        return git(self.dest, "rev-parse", "HEAD")

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(
            os.environ,
            AUTOFACTORY_DEPLOY_DIR=str(self.dest),
            AUTOFACTORY_DEPLOY_STATE_DIR=str(self.state),
            AUTOFACTORY_DEPLOY_HEALTH_URL="http://127.0.0.1:9/api/health",
            AUTOFACTORY_DEPLOY_PORTS="9",
        )
        return subprocess.run(
            [str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=env,
        )


class DeployScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fx = DeployFixture(Path(self._tmp.name))

    def test_dry_run_reports_pending_fast_forward_and_changes_nothing(self) -> None:
        before = self.fx.head()
        self.fx.advance()
        proc = self.fx.run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("commits behind: 1", proc.stdout)
        self.assertIn("lock changed:   yes", proc.stdout)
        self.assertIn("dry-run: would fast-forward", proc.stdout)
        self.assertIn("uv sync --frozen", proc.stdout)
        self.assertEqual(self.fx.head(), before, "dry-run moved HEAD")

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

    def test_apply_refuses_live_stage_runs_without_force(self) -> None:
        db = sqlite3.connect(self.fx.state / "factory.db")
        db.execute("create table stage_runs (id text, status text)")
        db.execute("insert into stage_runs values ('run-1', 'running')")
        db.commit()
        db.close()
        before = self.fx.head()
        self.fx.advance()
        proc = self.fx.run("--apply")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("stage run(s) live", proc.stderr)
        self.assertIn("--force", proc.stderr)
        self.assertEqual(self.fx.head(), before, "refused apply still moved HEAD")


if __name__ == "__main__":
    unittest.main()
