"""`.githooks/commit-msg` must reject the subjects AGENTS.md §Git refuses, and only those.

Why: the subject is the only part of a commit most readers see, so a message that describes a
different change is how a correct tree reads as an incorrect explanation. The hook is also the
single implementation three callers share -- a human's clone, `tools/push-gate.py` on the
commits being pushed, and autofactory's `commit_and_push` -- so every rule here is exercised
against the script itself, not a Python re-implementation.

Each rule has a failing case and a control that differs only in that rule's trigger: drop the
trailing period, restore the blank separator, re-wrap the line, and the same message passes.
Without the control, a test that only sees "bad rejected" cannot tell which check fired.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK = REPO_ROOT / ".githooks" / "commit-msg"

GOOD_SUBJECT = "Add a commit-msg hook for the subject rule"
GOOD_BODY = "\n\nA paragraph that ends well before the seventy-two column ceiling."


def run_hook(message: str | None) -> subprocess.CompletedProcess[str]:
    """Run the hook on a temp file, the way git invokes it (or with no argument at all)."""
    with tempfile.TemporaryDirectory() as tmp:
        argv = ["sh", str(HOOK)]
        if message is not None:
            path = Path(tmp) / "COMMIT_EDITMSG"
            path.write_text(message, encoding="utf-8")
            argv.append(str(path))
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(argv, capture_output=True, text=True, env=env)


class CommitMsgHook(unittest.TestCase):
    def setUp(self):
        if not HOOK.is_file():
            self.skipTest(f"{HOOK} is not in this checkout")

    def assertAccepted(self, message: str) -> None:
        out = run_hook(message)
        self.assertEqual(out.returncode, 0, out.stderr or out.stdout)

    def assertRejected(self, message: str, needle: str) -> None:
        out = run_hook(message)
        self.assertEqual(out.returncode, 1, out.stderr or out.stdout)
        self.assertIn(needle, out.stderr)

    def test_a_good_message_passes(self):
        self.assertAccepted(GOOD_SUBJECT + GOOD_BODY)

    def test_generated_merge_and_revert_subjects_pass(self):
        # Both are git-generated and can be long, lower-case and period-bearing.
        self.assertAccepted('Merge branch \'main\' into feature')
        self.assertAccepted('Revert "' + GOOD_SUBJECT + '."')
        self.assertAccepted('Merge remote-tracking branch \'origin/main\'')

    def test_no_file_argument_is_not_a_failure(self):
        # git can invoke the hook with nothing to judge; it must not break the commit.
        self.assertAccepted(None)

    def test_empty_subject_is_rejected(self):
        self.assertRejected("", "empty subject")
        self.assertRejected("\n\n   \n", "empty subject")
        self.assertRejected("# just comments\n# and nothing kept\n", "empty subject")

    def test_subject_length_floor_is_20(self):
        self.assertRejected("Fix it now", "floor is 20")
        self.assertRejected("A" * 19, "floor is 20")
        # Control: 20 characters is accepted, so the boundary is not off by one.
        self.assertAccepted("A" * 20)
        self.assertAccepted("Fix it now, properly")

    def test_subject_length_ceiling_is_100(self):
        self.assertRejected("A" * 101, "ceiling is 100")
        # Control: 100 characters is accepted.
        self.assertAccepted("A" * 100)

    def test_a_trailing_period_is_rejected(self):
        self.assertRejected(GOOD_SUBJECT + ".", "ends with a period")
        # Control: the same chars without the final period pass.
        self.assertAccepted(GOOD_SUBJECT + ",")

    def test_conventional_commits_prefixes_are_rejected(self):
        for subject in (
            "feat: add a commit-msg hook for subjects",
            "fix(hooks): reject the trailing period",
            "chore: tidy the hooks directory",
            "revert: undo the hook for a moment",
        ):
            self.assertRejected(subject, "Conventional Commits prefix")
        # Control: a plain imperative subject with a colon later in it is fine.
        self.assertAccepted("Reject subjects that open with a type: prefix")

    def test_work_in_progress_subjects_are_rejected(self):
        for subject in (
            "WIP: add a commit-msg hook for subjects",
            "wip: add a commit-msg hook for subjects",
            "fixup! Add a commit-msg hook for subjects",
            "squash! Add a commit-msg hook for subjects",
            "amend! Add a commit-msg hook for subjects",
        ):
            self.assertRejected(subject, "work-in-progress subject")
        # Control: the same words after the prefix are a normal subject.
        self.assertAccepted("Fix up the commit-msg hook for subjects")

    def test_a_body_needs_its_blank_separator(self):
        self.assertRejected(GOOD_SUBJECT + "\nThe body starts on line two.", "blank line")
        # Control: one empty line between subject and the same body passes.
        self.assertAccepted(GOOD_SUBJECT + "\n\nThe body starts on line two.")

    def test_body_lines_over_72_columns_are_rejected(self):
        long_line = "word " * 15  # 75 columns
        self.assertRejected(GOOD_SUBJECT + "\n\n" + long_line, "over 72 columns")
        # Control: re-wrapped to 72 columns, the same words pass.
        self.assertAccepted(GOOD_SUBJECT + "\n\n" + "x" * 72)

    def test_comment_lines_are_not_body(self):
        # The template and `git commit -v` both write comments; they are not subject or body.
        self.assertAccepted(
            GOOD_SUBJECT + "\n#\n# a template comment longer than seventy-two columns, "
            "which would otherwise fail the wrap rule and must not\n")
        self.assertAccepted(
            GOOD_SUBJECT + "\n# ------------------------ >8 ------------------------\n"
            + "diff --git a/x b/x\n" + "plus line " * 10 + "\n")

    def test_a_long_body_preview_does_not_count_as_the_body(self):
        # `git commit -v` appends the diff after the scissors; it is not message text.
        self.assertAccepted(
            GOOD_SUBJECT + "\n\nA short real body.\n"
            "# ------------------------ >8 ------------------------\n" + "diff line\n" * 30)


if __name__ == "__main__":
    unittest.main()
