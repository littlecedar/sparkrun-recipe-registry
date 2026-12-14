"""The shared failure-class table: match order, instructions, owner-story text."""

from __future__ import annotations

import unittest

from autofactory import failure_classes


class ClassifyTests(unittest.TestCase):
    def test_every_class_matches_its_representative_text(self) -> None:
        cases = {
            "truncated_finish_payload": "finish payload was truncated",
            "stale_pr_head": "stale PR head expected aaa but got bbb",
            "sqlite_write_lock": "sqlite3.OperationalError: database is locked",
            "benchmark_instrument_mismatch": "benchmark instrument mismatch for the recipe",
            "quality_transport_error": "quality.axes.bfcl had 2 transport/HTTP error(s)",
            "bad_stored_ref": "bad stored ref: org/model@main",
            "rebase_conflict": "rebase conflict while applying the patch",
            "probe_in_attention_path": "probe in attention path instrumentation",
            "dependency_version": "dependency version conflict in the lock file",
            "loop_bound": "support episode bound reached",
        }
        for name, text in cases.items():
            with self.subTest(name=name):
                cls = failure_classes.classify(text)
                self.assertIsNotNone(cls)
                self.assertEqual(cls.name, name)
                self.assertTrue(cls.instruction)

    def test_unknown_text_returns_none(self) -> None:
        self.assertIsNone(failure_classes.classify("everything is fine"))
        self.assertIsNone(failure_classes.classify(""))
        self.assertEqual(failure_classes.instruction_for("everything is fine"), "")

    def test_truncated_wins_over_rebase(self) -> None:
        cls = failure_classes.classify(
            "rebase conflict while the truncated finish payload was re-emitted"
        )
        self.assertEqual(cls.name, "truncated_finish_payload")

    def test_quality_transport_error_names_the_client_flag_cause(self) -> None:
        cls = failure_classes.classify(
            'BFCL tools leg: HTTP 400: "auto" tool choice requires '
            "--enable-auto-tool-choice and --tool-call-parser to be set"
        )
        self.assertIsNotNone(cls)
        self.assertEqual(cls.name, "quality_transport_error")
        self.assertIn("--enable-auto-tool-choice", cls.instruction)
        self.assertIn("--tool-call-parser", cls.instruction)

    def test_state_edits_match_the_class(self) -> None:
        truncated = failure_classes.by_name("truncated_finish_payload")
        self.assertTrue(truncated.reset_workspace)
        stale = failure_classes.by_name("stale_pr_head")
        self.assertTrue(stale.clear_merge_fix_head)
        sqlite = failure_classes.by_name("sqlite_write_lock")
        self.assertEqual(sqlite.backoff_s, 120.0)


class OwnerStoryTests(unittest.TestCase):
    def test_story_has_no_json_traceback_or_sqlite(self) -> None:
        story = failure_classes.owner_story(
            what='gate {"error": "boom"} for the arm',
            tried="sqlite3 locked; Traceback (most recent call last): boom",
            decide="Approve the extension or decline.",
        )
        self.assertNotIn("{", story)
        self.assertNotIn("}", story)
        self.assertNotIn("Traceback", story)
        self.assertNotIn("sqlite3", story)
        self.assertIn("the database", story)

    def test_story_is_three_sentences(self) -> None:
        story = failure_classes.owner_story(
            what="The arm used more budget than allowed",
            tried="Two turns ran without finishing",
            decide="Approve the extension or decline",
        )
        self.assertEqual(story.count("."), 3)
        self.assertTrue(story.endswith("."))


if __name__ == "__main__":
    unittest.main()
