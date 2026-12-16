"""The serving worktree is visible in health/status: a dirty tree warns, never blocks startup."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from autofactory import health
from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)


class WorktreeStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _init_repo(self) -> None:
        _git(self.root, "init", "-q")
        (self.root / "tracked.txt").write_text("x\n", encoding="utf-8")
        _git(self.root, "add", "tracked.txt")
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "-m",
                "init",
            ],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_clean_repo_reports_clean(self) -> None:
        self._init_repo()
        wt = health.worktree_status(self.root)
        self.assertEqual(wt["state"], "clean")
        self.assertFalse(wt["dirty"])
        self.assertEqual(wt["count"], 0)
        self.assertTrue(wt["head"])

    def test_dirty_repo_reports_paths_and_banner(self) -> None:
        self._init_repo()
        (self.root / "tracked.txt").write_text("edited\n", encoding="utf-8")
        wt = health.worktree_status(self.root)
        self.assertEqual(wt["state"], "dirty")
        self.assertEqual(wt["count"], 1)
        self.assertIn("tracked.txt", wt["paths"])
        self.assertTrue(wt["tracked_dirty"])
        self.assertEqual(wt["tracked_count"], 1)

        db = FactoryDB(":memory:")
        db.initialize()
        try:
            api = FactoryAPI(db, repo_dir=self.root)
            snap = api.get_health()
            self.assertEqual(snap["worktree"]["state"], "dirty")
            self.assertIn("tracked uncommitted", snap["banner"])
            status = api.handle("GET", "/api/status").body
            self.assertEqual(status["worktree"]["state"], "dirty")
            self.assertIn("tracked uncommitted", status["health"]["banner"])
        finally:
            db.close()

    def test_untracked_only_reports_tracked_clean_and_names_untracked(self) -> None:
        self._init_repo()
        (self.root / "scratch").mkdir()
        (self.root / "scratch" / "note.txt").write_text("keep\n", encoding="utf-8")
        wt = health.worktree_status(self.root)
        self.assertTrue(wt["dirty"])
        self.assertFalse(wt["tracked_dirty"])
        self.assertEqual(wt["tracked_count"], 0)
        self.assertEqual(wt["untracked_count"], 1)
        self.assertIn("scratch/note.txt", wt["untracked_paths"])
        db = FactoryDB(":memory:")
        db.initialize()
        try:
            snap = FactoryAPI(db, repo_dir=self.root).get_health()
            self.assertEqual(snap["worktree"]["state"], "dirty")
            self.assertFalse(snap["worktree"]["tracked_dirty"])
            self.assertNotIn("uncommitted", snap["banner"])
            self.assertNotIn("half-landed", snap["banner"])
        finally:
            db.close()
        (self.root / "tracked.txt").write_text("edited\n", encoding="utf-8")
        wt = health.worktree_status(self.root)
        self.assertTrue(wt["tracked_dirty"])
        self.assertEqual(wt["tracked_count"], 1)

    def test_non_git_directory_is_unknown_and_banner_silent(self) -> None:
        wt = health.worktree_status(self.root)
        self.assertEqual(wt["state"], "unknown")
        self.assertFalse(wt["dirty"])
        self.assertTrue(wt["error"])

        db = FactoryDB(":memory:")
        db.initialize()
        try:
            snap = FactoryAPI(db, repo_dir=self.root).get_health()
            self.assertEqual(snap["worktree"]["state"], "unknown")
            self.assertNotIn("uncommitted", snap["banner"])
        finally:
            db.close()

    def test_hanging_git_is_bounded_and_never_raises(self) -> None:
        calls: list[dict[str, object]] = []

        def _hang(cmd: object, **kwargs: object) -> None:
            calls.append(kwargs)
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

        with mock.patch.object(health.subprocess, "run", side_effect=_hang):
            wt = health.worktree_status(self.root, timeout_s=0.25)
        self.assertEqual(wt["state"], "unknown")
        self.assertIn("timed out", wt["error"])
        self.assertTrue(calls)
        self.assertTrue(all(call["timeout"] == 0.25 for call in calls))


if __name__ == "__main__":
    unittest.main()
