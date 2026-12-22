"""`tools/agent-worktree.py` and `tools/shared-clone-guard.py` against a real clone.

Why.  The shared clone must never be branched by a worker again: that is what let
42 other sessions' uncommitted paths sit on a feature branch for a day.  This test
runs the tool end to end against a throwaway `git clone --no-hardlinks` of a tiny
fixture repository and hashes the clone's `.git/config` and `.git/index` before
and after a create/remove cycle -- if the tool ever opened the shared clone for
write, those bytes would move and this fails.

The fixture clone is forced onto `main` and given an unreachable `origin`, so the
run is deterministic and offline: the mirror takes its network-fetch-failed
fallback to the shared path and still bases `agent/<slug>` on `main`.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "agent-worktree.py"
GUARD = ROOT / "tools" / "shared-clone-guard.py"


def clean_env(**extra: str) -> dict[str, str]:
    """A caller's GIT_* would answer for another repository; keep the fixture sealed."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(extra)
    return env


def make_fixture_repo(path: Path, env: dict[str, str]) -> None:
    """A minimal committed repo: the tools only need a clone with a tracked README.

    Cloning this repository would copy ~125 MB of recipes and benchmark results
    into every test's temp dir, exhausting a busy runner's /tmp for no coverage.
    """
    path.mkdir()
    subprocess.run(["git", "init", "--quiet", str(path)], check=True,
                   capture_output=True, text=True, env=env)
    subprocess.run(["git", "-C", str(path), "symbolic-ref", "HEAD", "refs/heads/main"],
                   check=True, capture_output=True, text=True, env=env)
    (path / "README.md").write_text("fixture\n", encoding="utf-8")
    (path / "peer.py").write_text("print('fixture')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md", "peer.py"], check=True,
                   capture_output=True, text=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=test",
         "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "fixture"],
        check=True, capture_output=True, text=True, env=env)


class WorktreeCase(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not on PATH")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.shared = self.tmp / "shared"
        self.cache = self.tmp / "cache"
        self.env = clean_env(XDG_CACHE_HOME=str(self.cache))
        self.fixture = self.tmp / "fixture"
        make_fixture_repo(self.fixture, self.env)
        clone = subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(self.fixture), str(self.shared)],
            capture_output=True, text=True, env=self.env)
        self.assertEqual(clone.returncode, 0, clone.stderr)
        # Deterministic base: a local `main` at the cloned commit, whatever the fixture's HEAD is.
        self.git(self.shared, "checkout", "-q", "-B", "main", "HEAD")
        self.git(self.shared, "remote", "set-url", "origin", str(self.tmp / "no-such-upstream"))

    def git(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, env=self.env)

    def tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(TOOL), *args, "--shared", str(self.shared)],
                              capture_output=True, text=True, env=self.env)

    def stdout(self, repo: Path, *args: str) -> str:
        return self.git(repo, *args).stdout.strip()

    def shared_hashes(self) -> dict[str, str]:
        return {name: hashlib.sha256((self.shared / ".git" / name).read_bytes()).hexdigest()
                for name in ("config", "index")}


class AgentWorktree(WorktreeCase):
    def test_lifecycle_leaves_shared_clone_byte_identical(self) -> None:
        before = self.shared_hashes()
        worktree = self.cache / "omp" / "worktrees" / "demo"

        created = self.tool("new", "demo")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertTrue(worktree.is_dir(), created.stdout)
        self.assertEqual(self.stdout(worktree, "rev-parse", "--abbrev-ref", "HEAD"), "agent/demo")
        # Basing on main means the branch points at main's tip, no rebase, no drift.
        self.assertEqual(self.stdout(worktree, "rev-parse", "HEAD"),
                         self.stdout(self.shared, "rev-parse", "main"))

        listed = self.tool("list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("demo", listed.stdout)

        resolved = self.tool("path", "demo")
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        self.assertEqual(resolved.stdout.strip(), str(worktree))

        again = self.tool("new", "demo")
        self.assertNotEqual(again.returncode, 0, "a second create with the same slug must refuse")
        self.assertIn("already exists", again.stderr)

        (worktree / "README.md").write_text("dirty\n", encoding="utf-8")
        refused = self.tool("rm", "demo")
        self.assertNotEqual(refused.returncode, 0, "rm must refuse a dirty worktree")
        self.assertIn("uncommitted changes", refused.stderr)

        removed = self.tool("rm", "demo", "--force")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertFalse(worktree.exists())
        self.assertNotIn("demo", self.tool("list").stdout)

        self.assertEqual(before, self.shared_hashes())


class SharedCloneGuard(WorktreeCase):
    def guard(self, repo: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(GUARD), str(repo)],
            capture_output=True,
            text=True,
            env=self.env,
        )

    def test_clean_main_with_untracked_files_is_ok_and_reports_the_count(self) -> None:
        (self.shared / "peer-a.txt").write_text("peer evidence\n", encoding="utf-8")
        (self.shared / "peer-b.txt").write_text("peer recipe\n", encoding="utf-8")
        result = self.guard(self.shared)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.shared), result.stdout)
        self.assertIn("untracked: 2", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_tracked_modification_refuses_and_names_the_path(self) -> None:
        (self.shared / "README.md").write_text("peer edit\n", encoding="utf-8")
        result = self.guard(self.shared)
        self.assertEqual(result.returncode, 1)
        self.assertIn(str(self.shared), result.stderr)
        self.assertIn("README.md", result.stderr)
        self.assertIn("1 tracked modification(s)", result.stderr)

    def test_off_branch_refuses(self) -> None:
        self.assertEqual(self.git(self.shared, "checkout", "-q", "-b", "feature/x").returncode, 0)
        result = self.guard(self.shared)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.strip(),
                         f"{self.shared} is on feature/x, not main")

    def test_each_path_names_itself(self) -> None:
        """The bug: a guard pointed at a second path still said "shared clone"."""
        other = self.tmp / "other-clone"
        clone = subprocess.run(
            ["git", "clone", "--quiet", "--no-hardlinks", str(self.fixture), str(other)],
            capture_output=True, text=True, env=self.env)
        self.assertEqual(clone.returncode, 0, clone.stderr)
        for repo in (self.shared, other):
            self.assertEqual(self.git(repo, "checkout", "-q", "-B", "main", "HEAD").returncode, 0)
            (repo / "README.md").write_text("dirty\n", encoding="utf-8")
        first = self.guard(self.shared)
        second = self.guard(other)
        self.assertEqual(
            first.stderr.strip(),
            f"{self.shared} is dirty: 1 tracked modification(s) in README.md",
        )
        self.assertEqual(
            second.stderr.strip(),
            f"{other} is dirty: 1 tracked modification(s) in README.md",
        )
        self.assertNotIn(str(other), first.stderr)
        self.assertNotIn(str(self.shared), second.stderr)


if __name__ == "__main__":
    unittest.main()
