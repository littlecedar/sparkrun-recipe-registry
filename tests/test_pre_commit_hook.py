"""`.githooks/pre-commit` refuses a commit in the operator's shared clone, and only there.

Why: concurrent agent sessions share that one worktree and index, so a commit made in it
sweeps whatever a peer left staged. The rule belongs at the write, where the commit is
happening, not in a note. The hook compares the worktree root git reports with the shared
clone path, so every linked worktree (`tools/agent-worktree.py new <slug>`) exits 0 without
running git status; `CLONE_GUARD_SHARED_ROOT` lets a temp repo stand in for the shared path.

Each refusal has a control that differs only in the trigger: the operator's override, and a
repo that is not the shared path.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / ".githooks" / "pre-commit"


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.pop("ALLOW_SHARED_CLONE_COMMIT", None)
    env.pop("CLONE_GUARD_SHARED_ROOT", None)
    return env


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    ident = ["-c", "user.email=hook@example.invalid", "-c", "user.name=hook"]
    return subprocess.run(["git", *ident, *args], cwd=str(repo), env=clean_env(),
                          capture_output=True, text=True)


def run_hook(cwd: Path, **env_extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["sh", str(HOOK)], cwd=str(cwd), env={**clean_env(), **env_extra},
                          capture_output=True, text=True)


class PreCommitHook(unittest.TestCase):
    def setUp(self):
        if not HOOK.is_file():
            self.skipTest(f"{HOOK} is not in this checkout")
        if shutil.which("git") is None:
            self.skipTest("no git on this host")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "shared"
        self.repo.mkdir()
        init = git(self.repo, "init", "-q")
        if init.returncode != 0:
            self.skipTest(f"cannot create a scratch repository: {init.stderr.strip()}")

    def test_the_shared_clone_is_refused_and_the_fix_is_named(self):
        out = run_hook(self.repo, CLONE_GUARD_SHARED_ROOT=str(self.repo))
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("shared clone", out.stderr)
        self.assertIn("tools/agent-worktree.py new <slug>", out.stderr)
        self.assertIn("ALLOW_SHARED_CLONE_COMMIT=1", out.stderr)

    def test_the_operator_override_passes(self):
        out = run_hook(self.repo, CLONE_GUARD_SHARED_ROOT=str(self.repo),
                       ALLOW_SHARED_CLONE_COMMIT="1")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_any_other_checkout_is_left_alone(self):
        elsewhere = run_hook(self.repo, CLONE_GUARD_SHARED_ROOT=str(self.root / "other"))
        self.assertEqual(elsewhere.returncode, 0, elsewhere.stderr)
        # Control: the same repo, no stand-in, is not the operator's path either.
        self.assertEqual(run_hook(self.repo).returncode, 0)

    def test_a_linked_worktree_is_not_the_shared_clone(self):
        (self.repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        self.assertEqual(git(self.repo, "add", "seed.txt").returncode, 0)
        if git(self.repo, "commit", "-q", "-m", "seed").returncode != 0:
            self.skipTest("cannot commit in the scratch repository")
        worktree = self.root / "wt"
        added = git(self.repo, "worktree", "add", "-q", str(worktree))
        if added.returncode != 0:
            self.skipTest(f"cannot create a linked worktree: {added.stderr.strip()}")
        out = run_hook(worktree, CLONE_GUARD_SHARED_ROOT=str(self.repo))
        self.assertEqual(out.returncode, 0, out.stderr)


if __name__ == "__main__":
    unittest.main()
