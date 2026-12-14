"""`tools/install-shared-hooks.py` against real temporary clones.

Why.  The operator's copy of this repo was left on a feature branch by agents, and a
commit or push is the write that makes that damage permanent.  The guard reports it
when somebody runs the guard; these hooks refuse the write itself, so each rule is
exercised through an actual `git commit` and `git push` in a throwaway clone, not by
calling the hook script directly.

The fixture clone is sealed: its own `HOME`, no system/global git config, and every
`GIT_*` variable stripped, so nothing here can read or write the operator's clone.
Two behaviours are pinned beyond the refusal: the sanctioned escape hatch (a linked
worktree on `agent/<slug>` still commits), and that a foreign hook is neither
overwritten nor removed.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "install-shared-hooks.py"
GUARD = REPO / "tools" / "shared-clone-guard.py"
REFUSAL = "shared-clone-hooks: refusing to"


def clean_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / "config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="Hook Test",
        GIT_AUTHOR_EMAIL="hook@example.invalid",
        GIT_COMMITTER_NAME="Hook Test",
        GIT_COMMITTER_EMAIL="hook@example.invalid",
    )
    return env


class HooksCase(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("git"):
            self.skipTest("git not on PATH")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = clean_env(self.home)

        self.repo = self.tmp / "clone"
        self.repo.mkdir()
        self.sh(["git", "init", "-q", "-b", "main", str(self.repo)])
        tools = self.repo / "tools"
        tools.mkdir()
        shutil.copy2(GUARD, tools / GUARD.name)
        (self.repo / "a.txt").write_text("seed\n", encoding="utf-8")
        self.git("add", "-A")
        self.commit("Seed the fixture clone")
        self.hooks = self.repo / ".git" / "hooks"

    def sh(self, argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, cwd=str(cwd or self.tmp), capture_output=True,
                              text=True, env=self.env)

    def git(self, *args: str, repo: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.sh(["git", "-C", str(repo or self.repo), *args])

    def commit(self, subject: str, repo: Path | None = None) -> subprocess.CompletedProcess[str]:
        return self.git("commit", "-q", "-m", subject, repo=repo)

    def installer(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.sh([sys.executable, str(TOOL), str(self.repo), *args])

    def head(self, repo: Path | None = None) -> str:
        return self.git("rev-parse", "HEAD", repo=repo).stdout.strip()

    def install(self) -> None:
        out = self.installer()
        self.assertEqual(out.returncode, 0, out.stderr)

    def bare_remote(self) -> Path:
        remote = self.tmp / "remote.git"
        self.sh(["git", "init", "--bare", "-q", "-b", "main", str(remote)])
        self.assertEqual(self.git("remote", "add", "origin", str(remote)).returncode, 0)
        return remote


class PreCommit(HooksCase):
    def test_a_staged_change_commits_on_main(self):
        self.install()
        before = self.head()
        (self.repo / "a.txt").write_text("changed\n", encoding="utf-8")
        self.assertEqual(self.git("add", "a.txt").returncode, 0)
        out = self.commit("Change the tracked file on main")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotEqual(self.head(), before)

    def test_a_commit_off_main_is_refused_with_the_branch_and_remedy(self):
        self.install()
        before = self.head()
        self.assertEqual(self.git("switch", "-q", "-c", "feature/x").returncode, 0)
        (self.repo / "a.txt").write_text("branch work\n", encoding="utf-8")
        self.git("add", "a.txt")

        out = self.commit("Change the tracked file on a branch")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(REFUSAL, out.stderr)
        self.assertIn("branch: feature/x", out.stderr)
        self.assertIn("reason: off-branch:feature/x", out.stderr)
        self.assertIn("remedy: git switch main, or move the work to "
                      "tools/agent-worktree.py new <slug>", out.stderr)
        self.assertEqual(self.head(), before, "the refused commit must not exist")

        # Control: the same staged change commits once the clone is back on main.
        self.assertEqual(self.git("switch", "-q", "main").returncode, 0)
        out = self.commit("Change the tracked file on main")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_tracked_edit_outside_the_index_is_refused(self):
        self.install()
        (self.repo / "a.txt").write_text("peer edit\n", encoding="utf-8")
        (self.repo / "b.txt").write_text("mine\n", encoding="utf-8")
        self.git("add", "b.txt")

        out = self.commit("Add b while a is edited")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("reason: dirty:1 tracked paths", out.stderr)
        self.assertIn("branch: main", out.stderr)

        # Control: clearing the unstaged edit lets the same commit through.
        self.assertEqual(self.git("checkout", "--", "a.txt").returncode, 0)
        out = self.commit("Add b with a clean worktree")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_a_linked_worktree_still_commits_on_its_branch(self):
        self.install()
        worktree = self.tmp / "wt"
        out = self.git("worktree", "add", "-q", "-b", "agent/demo", str(worktree))
        self.assertEqual(out.returncode, 0, out.stderr)
        (worktree / "c.txt").write_text("worktree\n", encoding="utf-8")
        self.assertEqual(self.git("add", "c.txt", repo=worktree).returncode, 0)
        out = self.commit("Commit in the agent worktree", repo=worktree)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.git("rev-parse", "--abbrev-ref", "HEAD", repo=worktree).stdout.strip(),
                         "agent/demo")


class PrePush(HooksCase):
    def test_push_from_main_is_allowed_and_from_a_branch_refused(self):
        self.bare_remote()
        self.install()
        out = self.git("push", "-q", "-u", "origin", "main")
        self.assertEqual(out.returncode, 0, out.stderr)

        self.git("switch", "-q", "-c", "feature/x")
        out = self.git("push", "-q", "origin", "feature/x")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn(REFUSAL + " push", out.stderr)
        self.assertIn("reason: off-branch:feature/x", out.stderr)

    def test_a_dirty_tracked_file_refuses_the_push(self):
        self.bare_remote()
        self.install()
        self.assertEqual(self.git("push", "-q", "-u", "origin", "main").returncode, 0)

        (self.repo / "a.txt").write_text("uncommitted\n", encoding="utf-8")
        out = self.git("push", "-q", "origin", "main")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("reason: dirty:1 tracked paths", out.stderr)

        self.assertEqual(self.git("checkout", "--", "a.txt").returncode, 0)
        out = self.git("push", "-q", "origin", "main")
        self.assertEqual(out.returncode, 0, out.stderr)


class Installer(HooksCase):
    def test_install_and_remove_restore_the_prior_state(self):
        self.install()
        for name in ("pre-commit", "pre-push"):
            hook = self.hooks / name
            self.assertTrue(hook.is_file(), hook)
            self.assertTrue(stat.S_IMODE(hook.stat().st_mode) & 0o100, "hook must be executable")
            self.assertIn("install-shared-hooks.py", hook.read_text(encoding="utf-8"))
        self.assertEqual(self.installer("--check").returncode, 0)

        out = self.installer("--remove")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse((self.hooks / "pre-commit").exists())
        self.assertFalse((self.hooks / "pre-push").exists())
        self.assertEqual(self.installer("--check").returncode, 1)

    def test_remove_leaves_a_foreign_hook_in_place(self):
        self.install()
        foreign = self.hooks / "pre-push"
        foreign.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        out = self.installer("--remove")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertFalse((self.hooks / "pre-commit").exists())
        self.assertEqual(foreign.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")
        self.assertIn(str(foreign), out.stderr)

    def test_a_foreign_hook_refuses_the_install_without_writing(self):
        foreign = self.hooks / "pre-push"
        foreign.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        foreign.chmod(0o755)

        out = self.installer()
        self.assertEqual(out.returncode, 1)
        self.assertIn("refusing:", out.stderr)
        self.assertIn(str(foreign), out.stderr)
        self.assertFalse((self.hooks / "pre-commit").exists(),
                         "nothing is installed when one hook is foreign")
        self.assertEqual(foreign.read_text(encoding="utf-8"), "#!/bin/sh\nexit 0\n")

    def test_reinstall_is_idempotent_and_preserves_the_hook_mode(self):
        self.install()
        hook = self.hooks / "pre-push"
        first = hook.read_text(encoding="utf-8")

        again = self.installer()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(hook.read_text(encoding="utf-8"), first)
        self.assertIn("unchanged", again.stdout)

        # A marked but stale hook keeps its mode through the rewrite.
        hook.chmod(0o700)
        marker = next(line for line in first.splitlines()
                      if line.startswith("# install-shared-hooks:"))
        hook.write_text(marker + "\n# stale body\n", encoding="utf-8")
        out = self.installer()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("updated", out.stdout)
        self.assertEqual(stat.S_IMODE(hook.stat().st_mode), 0o700)
        self.assertEqual([p.name for p in self.hooks.iterdir() if ".tmp" in p.name], [])

    def test_check_reports_missing_installed_and_foreign(self):
        missing = self.installer("--check")
        self.assertEqual(missing.returncode, 1)
        self.assertIn(f"pre-commit: missing {self.hooks / 'pre-commit'}", missing.stdout)

        foreign = self.hooks / "pre-commit"
        foreign.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        mixed = self.installer("--check")
        self.assertEqual(mixed.returncode, 1)
        self.assertIn("pre-commit: foreign", mixed.stdout)
        foreign.unlink()

        self.install()
        self.assertEqual(self.installer("--check").returncode, 0)


if __name__ == "__main__":
    unittest.main()
