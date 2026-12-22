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
            "benchmark_timeout": "ssh command timed out after 4800.0s",
            "quality_transport_error": "quality.axes.bfcl had 2 transport/HTTP error(s)",
            "bad_stored_ref": "bad stored ref: org/model@main",
            "rebase_conflict": "rebase conflict while applying the patch",
            "probe_in_attention_path": "probe in attention path instrumentation",
            "dependency_version": "dependency version conflict in the lock file",
            "loop_bound": "support episode bound reached",
            "storage_pool": "storage-refused: over-budget",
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

    def test_benchmark_timeout_matches_specific_timeout_and_unconfirmed_cleanup_text(self) -> None:
        for text in (
            "ssh command timed out after 4800.0s",
            "ssh transfer timed out after 120.0s",
            "benchmark timeout: did not exit normally",
            "remote cleanup alive (unconfirmed)",
            "remote cleanup unverified",
            "remote cleanup no_probe",
            "benchmark_timeout",
        ):
            with self.subTest(text=text):
                cls = failure_classes.classify(text)
                self.assertIsNotNone(cls)
                self.assertEqual(cls.name, "benchmark_timeout")
                self.assertIn("cleanup", cls.instruction.lower())

    def test_benchmark_timeout_negative_control_ordinary_stderr(self) -> None:
        for text in (
            "Error: Benchmark incomplete; schedule did not complete",
            "progress line: 42 tok/s",
            "connection refused to the endpoint",
            "the widget turned blue",
        ):
            with self.subTest(text=text):
                cls = failure_classes.classify(text)
                self.assertTrue(cls is None or cls.name != "benchmark_timeout", cls)

    def test_state_edits_match_the_class(self) -> None:
        truncated = failure_classes.by_name("truncated_finish_payload")
        self.assertTrue(truncated.reset_workspace)
        stale = failure_classes.by_name("stale_pr_head")
        self.assertTrue(stale.clear_merge_fix_head)
        sqlite = failure_classes.by_name("sqlite_write_lock")
        self.assertEqual(sqlite.backoff_s, 120.0)


class StoragePoolClassTests(unittest.TestCase):
    """A pool refusal is a known environment class, never an unknown resolver case."""

    REASONS = (
        "storage-refused",
        "over-budget",
        "unpaired-bytes",
        "unpaired-models",
        "size-unknown",
        "unmeasurable",
        "policy-invalid",
        "storage-blocked",
    )

    def test_every_pool_reason_classifies_as_storage_pool(self) -> None:
        for reason in self.REASONS:
            with self.subTest(reason=reason):
                cls = failure_classes.classify(f"storage-refused: {reason}")
                self.assertIsNotNone(cls)
                self.assertEqual(cls.name, "storage_pool")

    def test_the_preprod_error_string_matches(self) -> None:
        # The exact string PreProdStageResult.error carries for an over-budget refusal.
        cls = failure_classes.classify("storage-refused: over-budget")
        self.assertIsNotNone(cls)
        self.assertEqual(cls.name, "storage_pool")

    def test_the_class_name_and_over_cap_detail_match(self) -> None:
        for text in (
            "storage_pool",
            "the pool is over its 20000000000000-byte cap; free bytes and re-run the warden",
        ):
            with self.subTest(text=text):
                cls = failure_classes.classify(text)
                self.assertIsNotNone(cls)
                self.assertEqual(cls.name, "storage_pool")

    def test_the_class_carries_no_code_repair_or_escalation(self) -> None:
        cls = failure_classes.by_name("storage_pool")
        self.assertIsNotNone(cls)
        self.assertFalse(cls.reset_workspace)
        self.assertFalse(cls.clear_merge_fix_head)
        self.assertEqual(cls.backoff_s, 0.0)
        self.assertIn("autofactory storage status", cls.instruction)
        self.assertIn("storage-budget.json", cls.instruction)

    def test_an_unrelated_unknown_string_still_returns_none(self) -> None:
        self.assertIsNone(failure_classes.classify("the widget turned blue"))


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
