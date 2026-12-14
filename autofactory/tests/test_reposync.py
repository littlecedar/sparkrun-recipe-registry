"""``repo_sync``: fast-forwards a real git clone, and refuses everything else.

Every case runs against a throwaway bare remote plus two clones on disk, so the
fetch/merge paths are exercised for real and no network is touched. Each refusal
asserts the worktree and HEAD are byte-for-byte what they were before the run.
"""

from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from autofactory.config import RepoSyncConfig, load_app_config
from autofactory.db import FactoryDB
from autofactory.models import ConfigError
from autofactory.reposync import run_repo_sync
from autofactory.scheduled import ScheduledContext, ScheduledTaskRunner

IDENTITY = {
    "GIT_AUTHOR_NAME": "repo-sync-test",
    "GIT_AUTHOR_EMAIL": "repo-sync@test.invalid",
    "GIT_COMMITTER_NAME": "repo-sync-test",
    "GIT_COMMITTER_EMAIL": "repo-sync@test.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **IDENTITY},
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


class RepoSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.root = root
        self.remote = root / "remote.git"
        self.remote.mkdir()
        git(self.remote, "init", "-q", "--bare", "-b", "main")

        self.seed = root / "seed"
        self.seed.mkdir()
        git(self.seed, "init", "-q", "-b", "main")
        (self.seed / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.seed, "add", "a.txt")
        git(self.seed, "commit", "-q", "-m", "one")
        git(self.seed, "remote", "add", "origin", str(self.remote))
        git(self.seed, "push", "-q", "-u", "origin", "main")

        self.work = root / "work"
        git(root, "clone", "-q", str(self.remote), str(self.work))
        self.ctx = self._ctx()

    def tearDown(self) -> None:
        self._td.cleanup()

    def _ctx(self, **kwargs: object) -> ScheduledContext:
        fields = {
            "db": None,
            "state_dir": self.root,
            "repo_dir": None,
            "remote": "origin",
            "base_branch": "main",
            "deployed_head": "",
            "origin_tip": lambda: "",
            "worktree": lambda: {},
            "repo_sync": RepoSyncConfig(path=self.work),
        }
        fields.update(kwargs)
        return ScheduledContext(**fields)  # type: ignore[arg-type]

    def _advance(self, text: str) -> str:
        (self.seed / "a.txt").write_text(text, encoding="utf-8")
        git(self.seed, "commit", "-q", "-am", f"seed: {text}")
        git(self.seed, "push", "-q", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def _advance_file(self, name: str, text: str) -> str:
        (self.seed / name).write_text(text, encoding="utf-8")
        git(self.seed, "add", name)
        git(self.seed, "commit", "-q", "-m", f"seed: add {name}")
        git(self.seed, "push", "-q", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def _head(self) -> str:
        return git(self.work, "rev-parse", "HEAD")

    def _status(self) -> str:
        return git(self.work, "status", "--porcelain")

    def test_clean_and_behind_fast_forwards(self) -> None:
        tip = self._advance("two\n")
        # Untracked peer scratch is expected in the shared clone and never blocks.
        (self.work / "scratch.txt").write_text("peer\n", encoding="utf-8")

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "ok")
        self.assertIn("fast-forwarded", result.detail)
        self.assertEqual(self._head(), tip)
        self.assertEqual((self.work / "a.txt").read_text(encoding="utf-8"), "two\n")
        self.assertTrue((self.work / "scratch.txt").exists())

    def test_already_current_is_in_sync(self) -> None:
        tip = self._advance("two\n")
        self.assertEqual(run_repo_sync(self.ctx).outcome, "ok")

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "in_sync")
        self.assertEqual(result.detail, f"at {tip[:12]}")
        self.assertEqual(self._head(), tip)

    def test_dirty_clone_refuses_and_changes_nothing(self) -> None:
        self._advance("two\n")
        (self.work / "a.txt").write_text("local edit\n", encoding="utf-8")
        before = (self._head(), self._status())

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "refused")
        self.assertTrue(result.detail.startswith("dirty:1 paths"), result.detail)
        self.assertIn("a.txt", result.detail)
        self.assertEqual((self._head(), self._status()), before)

    def test_clean_off_branch_is_restored_and_fast_forwarded(self) -> None:
        tip = self._advance("two\n")
        git(self.work, "checkout", "-q", "-b", "feature")

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "ok")
        self.assertTrue(result.detail.startswith("restored-from:feature;"), result.detail)
        self.assertIn("fast-forwarded", result.detail)
        self.assertEqual(git(self.work, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(self._head(), tip)

    def test_off_branch_with_only_untracked_is_restored(self) -> None:
        tip = self._head()
        git(self.work, "checkout", "-q", "-b", "feature")
        (self.work / "scratch.txt").write_text("peer\n", encoding="utf-8")

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "ok")
        self.assertEqual(result.detail, f"restored-from:feature; at {tip[:12]}")
        self.assertEqual(git(self.work, "symbolic-ref", "--short", "HEAD"), "main")
        self.assertEqual(self._head(), tip)
        self.assertTrue((self.work / "scratch.txt").exists())

    def test_off_branch_dirty_is_left_alone(self) -> None:
        self._advance("two\n")
        git(self.work, "checkout", "-q", "-b", "feature")
        (self.work / "a.txt").write_text("local edit\n", encoding="utf-8")
        before = (self._head(), self._status())

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "refused")
        self.assertEqual(result.detail, "off-branch:feature dirty:1 paths (a.txt)")
        self.assertEqual((self._head(), self._status()), before)
        self.assertEqual(git(self.work, "symbolic-ref", "--short", "HEAD"), "feature")

    def test_blocking_untracked_refuses_the_switch(self) -> None:
        self._advance_file("c.txt", "tracked\n")
        git(self.work, "fetch", "-q", "origin")
        git(self.work, "merge", "-q", "--ff-only", "origin/main")
        git(self.work, "checkout", "-q", "-b", "feature", "HEAD~1")
        (self.work / "c.txt").write_text("conflicting\n", encoding="utf-8")
        before = (self._head(), self._status())

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "refused")
        self.assertTrue(result.detail.startswith("switch-refused:"), result.detail)
        self.assertEqual((self._head(), self._status()), before)
        self.assertEqual(git(self.work, "symbolic-ref", "--short", "HEAD"), "feature")
        self.assertEqual((self.work / "c.txt").read_text(encoding="utf-8"), "conflicting\n")

    def test_diverged_clone_refuses_and_changes_nothing(self) -> None:
        self._advance("two\n")
        (self.work / "b.txt").write_text("local\n", encoding="utf-8")
        git(self.work, "add", "b.txt")
        git(self.work, "commit", "-q", "-m", "local commit")
        before = (self._head(), self._status())

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "refused")
        self.assertTrue(result.detail.startswith("diverged"), result.detail)
        self.assertEqual((self._head(), self._status()), before)

    def test_fetch_failure_refuses_and_changes_nothing(self) -> None:
        self._advance("two\n")
        git(self.work, "remote", "set-url", "origin", str(self.root / "missing.git"))
        before = (self._head(), self._status())

        result = run_repo_sync(self.ctx)

        self.assertEqual(result.outcome, "refused")
        self.assertTrue(result.detail.startswith("fetch-failed:"), result.detail)
        self.assertEqual((self._head(), self._status()), before)

    def test_unconfigured_path_refuses(self) -> None:
        result = run_repo_sync(self._ctx(repo_sync=RepoSyncConfig()))

        self.assertEqual(result.outcome, "refused")
        self.assertTrue(result.detail.startswith("no-path:"), result.detail)


class RepoSyncConfigTests(unittest.TestCase):
    def _load(self, repo_sync: str) -> RepoSyncConfig:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        repo = root / "repo"
        repo.mkdir()
        path = root / "config.toml"
        path.write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\n'
            f'state_dir = "{(root / "state").as_posix()}"\n{repo_sync}',
            encoding="utf-8",
        )
        return load_app_config(path).repo_sync

    def test_section_parses_and_defaults_disabled(self) -> None:
        cfg = self._load(f'[repo_sync]\npath = "{self._repo_path()}"\nbranch = "trunk"\n')

        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.remote, "origin")
        self.assertEqual(cfg.branch, "trunk")
        self.assertIsNotNone(cfg.path)
        assert cfg.path is not None
        self.assertTrue(cfg.path.is_dir())

    def test_enabled_requires_a_path(self) -> None:
        with self.assertRaisesRegex(ConfigError, "requires repo_sync.path"):
            self._load("[repo_sync]\nenabled = true\n")

    def test_unknown_key_refused(self) -> None:
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            self._load("[repo_sync]\nremote = 'origin'\ntypo = 1\n")

    def _repo_path(self) -> str:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        repo = Path(td.name) / "clone"
        repo.mkdir()
        return repo.as_posix()


class RepoSyncSeedingTests(unittest.TestCase):
    """``[repo_sync] enabled`` is the opt-in: the seeded row follows the config."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        root = Path(self._td.name)
        self.db = FactoryDB(str(root / "factory.db"))
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=root,
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head="",
            origin_tip=lambda: "",
            worktree=lambda: {},
        )

    def _seed(self, enabled: bool) -> list[str]:
        ctx = replace(self.ctx, repo_sync=RepoSyncConfig(enabled=enabled))
        runner = ScheduledTaskRunner(
            self.db, ctx, registry=lambda: {"repo_sync": run_repo_sync}
        )
        self.addCleanup(runner.stop)
        return runner.ensure_seeded()

    def _enabled(self) -> bool:
        return bool(self.db.require_scheduled_task("repo_sync").enabled)

    def test_row_is_seeded_disabled_then_follows_the_config(self) -> None:
        self.assertEqual(self._seed(enabled=False), ["repo_sync"])
        self.assertFalse(self._enabled())
        self.assertEqual(self.db.require_scheduled_task("repo_sync").interval_s, 600)

        self.assertEqual(self._seed(enabled=True), [])
        self.assertTrue(self._enabled())

        self.assertEqual(self._seed(enabled=False), [])
        self.assertFalse(self._enabled())
