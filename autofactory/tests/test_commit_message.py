"""Factory-composed commit messages and PR bodies must pass the human rules.

Why: the hook (`githooks/commit-msg`) and the CI body check only catch what a human wrote
unless the factory's own text passes them too -- and the factory writes every autofactory PR.
The builders in `autofactory/commit_message.py` are exercised here against the shipped hook
and the shipped checker, so a template edit that the factory stops satisfying fails here
rather than on a red CI run after the PR exists.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from autofactory.commit_message import (
    authoring_commit,
    pin_commit,
    checklist,
    inclusion_commit,
    inclusion_pr_body,
    subject_line,
    support_commit,
    support_pr_body,
    validate_message,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK = REPO_ROOT / ".githooks" / "commit-msg"
CHECKER = REPO_ROOT / "tools" / "check-pr-body.py"


def load_checker():
    spec = importlib.util.spec_from_file_location("check_pr_body", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_pr_body"] = module
    spec.loader.exec_module(module)
    return module


def commit_messages() -> dict[str, str]:
    return {
        "authoring": authoring_commit(
            item_id="item-4a8da1e5facb",
            recipe_path="recipes/explore/example.yaml",
            title="An example arm",
            validation="`validate_artifacts` passed on the authored tree (0 warnings).",
            mod_paths=("recipes/explore/mods/example/run.sh",),
            dockerfile_path="recipes/explore/Dockerfile.example",
        ),
        "ship": inclusion_commit(
            decision="ship",
            artifact="recipes/explore/example.yaml",
            lane="explore",
            item_id="item-4a8da1e5facb",
            summary="an arm that boots on two nodes.",
        ),
        "retire": inclusion_commit(
            decision="retire",
            artifact="recipes/explore/example.yaml",
            lane="explore",
            item_id="item-1",
            summary="a superseded arm.",
        ),
        "ship-supersede": inclusion_commit(
            decision="ship",
            artifact="recipes/explore/example.yaml",
            lane="explore",
            item_id="item-1",
            summary="a faster build of the same served id.",
            supersedes={
                "recipe_path": "recipes/explore/older-example.yaml",
                "served_model_name": "example-served",
                "why": "same served id, faster decode",
            },
        ),
        "pin": pin_commit(
            recipe_path="recipes/explore/example.yaml",
            package="ghcr.io/littlecedar/littlecedar-llamacpp",
            tag="kolibri1-0.4.0-68fa28b-cu135",
            digest="sha256:" + "a" * 64,
            base="nvidia/cuda:13.5.0-devel-ubuntu24.04",
        ),
        "support": support_commit(
            item_id="item-4a8da1e5facb",
            summary="add the example arm.",
            paths=["recipes/explore/example.yaml"],
            validation="`validate_artifacts` passed (0 warnings).",
        ),
    }


class CommitMessages(unittest.TestCase):
    def setUp(self):
        if not HOOK.is_file():
            self.skipTest(f"{HOOK} is not in this checkout")

    def test_every_composed_message_passes_the_hook(self):
        for name, message in commit_messages().items():
            with self.subTest(builder=name):
                self.assertEqual(validate_message(message, HOOK), "", message.splitlines()[0])

    def test_long_and_punctuated_input_still_obeys_the_subject_limits(self):
        message = support_commit(
            item_id="item-4a8da1e5facb",
            summary="fix the fp8 arm's kv cache on the second rank, which wedged after two "
                    "hours of decode at 128k context.",
            paths=["recipes/explore/example.yaml"],
            validation="validation passed.",
        )
        subject = message.splitlines()[0]
        self.assertLessEqual(len(subject), 100)
        self.assertFalse(subject.endswith("."))
        self.assertEqual(validate_message(message, HOOK), "")

    def test_a_unicode_body_stays_under_the_byte_wrap(self):
        message = inclusion_commit(
            decision="ship",
            artifact="recipes/explore/example.yaml",
            lane="explore",
            item_id="item-1",
            summary="a summary with an em dash -- and one more — in the prose, twice — here.",
        )
        self.assertEqual(validate_message(message, HOOK), "")

    def test_validate_message_reports_the_hook_reason(self):
        self.assertIn("floor is 20", validate_message("wip", HOOK))
        # Control: a missing hook means nothing to enforce, never a false rejection.
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(validate_message("wip", Path(tmp) / "commit-msg"), "")

    def test_an_optional_supersede_paragraph_names_the_replaced_recipe(self) -> None:
        message = " ".join(commit_messages()["ship-supersede"].split())
        self.assertIn(
            "Supersedes `recipes/explore/older-example.yaml` "
            "(served `example-served`): same served id, faster decode.",
            message,
        )
        # The plain ship keeps no such paragraph.
        self.assertNotIn("Supersedes", commit_messages()["ship"])
        body = " ".join(
            inclusion_pr_body(
                item_id="item-1",
                decision="ship",
                lane="explore",
                summary="a faster build.",
                touched=["README.md"],
                supersedes={
                    "recipe_path": "recipes/explore/older.yaml",
                    "served_model_name": "example-served",
                    "why": "same served id, faster decode",
                },
            ).split()
        )
        self.assertIn("It supersedes `recipes/explore/older.yaml`", body)

    def test_a_token_longer_than_the_body_still_obeys_the_column_rule(self) -> None:
        token = "-".join(["segment"] * 12)  # 95 columns as one hyphenated word
        message = support_commit(
            item_id="item-4a8da1e5facb",
            summary="fix the example arm.",
            paths=["recipes/explore/example.yaml"],
            validation=f"`validate_artifacts` passed for {token}.",
        )
        self.assertEqual(validate_message(message, HOOK), "")
        self.assertTrue(all(len(line) <= 72 for line in message.splitlines()))

    def test_subject_line_never_ends_with_punctuation(self):
        self.assertEqual(subject_line("add the arm."), "add the arm")
        self.assertEqual(subject_line("  spaced   out.  "), "spaced out")


class PullRequestBodies(unittest.TestCase):
    def setUp(self):
        self.checker = load_checker()

    def bodies(self) -> dict[str, str]:
        return {
            "inclusion": inclusion_pr_body(
                item_id="item-4a8da1e5facb",
                decision="ship",
                lane="explore",
                summary="an arm that boots on two nodes.",
                touched=["README.md", "recipes/explore/README.md"],
                evidence="PR head `abc1234`",
            ),
            "inclusion-supersede": inclusion_pr_body(
                item_id="item-4a8da1e5facb",
                decision="ship",
                lane="explore",
                summary="a faster build of the same served id.",
                touched=["README.md", "recipes/explore/README.md", "attic/explore/older.yaml"],
                evidence="PR head `abc1234`",
                supersedes={
                    "recipe_path": "recipes/explore/older.yaml",
                    "served_model_name": "example-served",
                    "why": "same served id, faster decode",
                },
            ),
            "support": support_pr_body(
                item_id="item-4a8da1e5facb",
                summary="add the example arm.",
                paths=["recipes/explore/example.yaml"],
                validation="`validate_artifacts` passed (0 warnings).",
            ),
        }

    def test_every_composed_body_passes_the_ci_checker(self):
        for name, body in self.bodies().items():
            with self.subTest(builder=name):
                self.assertEqual(self.checker.findings(body), [])

    def test_the_checker_actually_runs_on_them(self):
        # Negative control: the same builder output with its Verification emptied is refused.
        body = self.bodies()["support"]
        start = body.index("## Verification")
        end = body.index("## Risk and rollback")
        broken = body[:start] + "## Verification\n\n" + body[end:]
        self.assertIn("## Verification is empty", self.checker.findings(broken))

    def test_the_checklist_ticks_only_what_the_factory_did(self):
        ticked = checklist(tests=False, push_gate=True, docs=True)
        self.assertIn("- [ ] I ran the tests", ticked)
        self.assertIn("- [x] `uv run python -B tools/push-gate.py`", ticked)
        self.assertIn("- [x] docs updated", ticked)


if __name__ == "__main__":
    unittest.main()
