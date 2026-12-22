"""Structured merge-blocker classification, close eligibility and rerun oracles."""

from __future__ import annotations

import subprocess
import unittest
from unittest import mock

from autofactory.pipeline import merge as merge_mod
from autofactory.pipeline import merge_blockers as mb


class BlockerClassificationTests(unittest.TestCase):
    def test_conflict_requires_rebase_paths_or_live_conflict_view(self) -> None:
        rebase = mb.classify(
            "rebase onto the current base conflicted; paths: recipes/x.yaml, README.md",
            source="rebase",
        )
        self.assertEqual(rebase["class"], "conflict")
        self.assertEqual(rebase["paths"], ["README.md", "recipes/x.yaml"])
        self.assertTrue(rebase["signature"])
        no_paths = mb.classify("rebase onto the current base conflicted", source="rebase")
        self.assertNotEqual(no_paths["class"], "conflict")
        live = mb.classify(
            "rebase conflict",
            source="wait",
            live_view={"state": "OPEN", "mergeable": "CONFLICTING"},
        )
        self.assertEqual(live["class"], "conflict")
        clean = mb.classify(
            "rebase conflict",
            source="wait",
            live_view={"state": "OPEN", "mergeable": "MERGEABLE"},
        )
        self.assertNotEqual(clean["class"], "conflict")

    def test_infra_strings_win_over_other_classes(self) -> None:
        for text in (
            "No space left on device",
            "fatal: Input/output error",
            "storage_pool unavailable",
            "runner lost during job",
            "HTTP 503 service unavailable",
            "ENOSPC writing archive",
        ):
            with self.subTest(text=text):
                blocker = mb.classify(text, source="local_gate")
                self.assertEqual(blocker["class"], "infra")
                self.assertTrue(mb.is_infra_text(text))

    def test_policy_failures_are_gate_policy_not_conflicts(self) -> None:
        for text, marker in (
            ("push-gate: recipe conservation would be violated", "recipe conservation"),
            ("stale recipe-census: regenerate", "census"),
            ("commit subject exceeds 100 chars", "commit subject"),
            ("check-pr-body: PR body missing sections", "PR body"),
            ("ruff lint failed", "lint"),
            ("hygiene: tracked private address", "hygiene"),
        ):
            with self.subTest(text=text):
                blocker = mb.classify(text, source="ci")
                self.assertEqual(blocker["class"], "gate_policy")
                self.assertEqual(mb.policy_marker(text), marker)

    def test_flake_code_red_unknown_matrix(self) -> None:
        cancelled = mb.classify_ci_failure(
            "check cancelled",
            checks=[{"name": "tests", "conclusion": "CANCELLED"}],
        )
        self.assertEqual(cancelled["class"], "flake")
        rerun_green = mb.classify_ci_failure(
            "tests failed", rerun={"status": "green", "detail": "ok"}
        )
        self.assertEqual(rerun_green["class"], "flake")
        rerun_red = mb.classify_ci_failure(
            "tests failed", rerun={"status": "red", "detail": "tests/foo.py failed"}
        )
        self.assertEqual(rerun_red["class"], "code_red")
        hard = mb.classify_ci_failure(
            "tests failed",
            checks=[{"name": "tests", "conclusion": "FAILURE", "id": "9"}],
        )
        self.assertEqual(hard["class"], "code_red")
        self.assertEqual(hard["checks"][0]["id"], "9")
        api = mb.classify_ci_failure(
            "gh api failed", rerun={"status": "api_failure", "detail": "HTTP 500"}
        )
        self.assertEqual(api["class"], "infra")
        unknown = mb.classify_ci_failure(
            "gh api failed", rerun={"status": "api_failure", "detail": "rate limited"}
        )
        self.assertEqual(unknown["class"], "unknown")

    def test_output_extraction_and_ejection_mapping(self) -> None:
        detail = "FAIL: tests.test_a.TestA.test_one (1.2s)\nFAILED tests/test_b.py::test_two"
        tests = mb.tests_from_output(detail)
        self.assertIn("tests.test_a.TestA.test_one", tests)
        self.assertIn("tests/test_b.py::test_two", tests)
        self.assertEqual(
            mb.paths_from_reason("conflict paths: a.py, b.py"), ["a.py", "b.py"]
        )
        self.assertEqual(mb.paths_from_reason("conflict paths: unknown"), [])

        live = {"state": "OPEN", "mergeStateStatus": "DIRTY"}
        accepted = mb.map_ejection_evidence(
            {"class": "conflict", "reason": "merge group conflicted"}, live_view=live
        )
        self.assertEqual(accepted["class"], "conflict")
        refused = mb.map_ejection_evidence(
            {"class": "conflict", "reason": "merge group conflicted"},
            live_view={"state": "OPEN", "mergeable": "MERGEABLE"},
        )
        self.assertEqual(refused["class"], "unknown")
        policy = mb.map_ejection_evidence(
            {"class": "red", "reason": "push-gate recipe conservation failed"}
        )
        self.assertEqual(policy["class"], "gate_policy")
        infra = mb.map_ejection_evidence(
            {"class": "red", "reason": "No space left on device"}
        )
        self.assertEqual(infra["class"], "infra")


class CloseEligibilityTests(unittest.TestCase):
    def _merge(self, **overrides):
        blocker = mb.make_blocker(
            cls="conflict",
            source="rebase",
            reason="conflict",
            paths=["recipes/x.yaml"],
            head_sha="a" * 40,
            base_sha="b" * 40,
        )
        return {"blocker": blocker, **overrides}

    def test_only_live_conflict_with_paths_and_no_active_progress_is_eligible(self) -> None:
        live = {"state": "OPEN", "mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}
        self.assertTrue(mb.is_close_eligible(self._merge(), live))
        self.assertFalse(mb.is_close_eligible(self._merge(), {"state": "OPEN", "mergeable": "MERGEABLE"}))
        self.assertFalse(mb.is_close_eligible(self._merge(), {"state": "CLOSED", "mergeable": "CONFLICTING"}))
        no_paths = self._merge()
        no_paths["blocker"] = {**no_paths["blocker"], "paths": []}
        self.assertFalse(mb.is_close_eligible(no_paths, live))
        non_conflict = self._merge()
        non_conflict["blocker"] = {**non_conflict["blocker"], "class": "code_red"}
        self.assertFalse(mb.is_close_eligible(non_conflict, live))
        for key in ("escalated", "repair_active", "owner_active", "queue_resolver_case"):
            self.assertFalse(mb.is_close_eligible(self._merge(**{key: True}), live))
        self.assertFalse(
            mb.is_close_eligible(self._merge(), live, active_repair=True, owner_active=True)
        )

    def test_unknown_probe_is_bounded(self) -> None:
        sleeps: list[float] = []
        views = iter(
            [
                {"mergeable": "UNKNOWN"},
                {"mergeable": "UNKNOWN"},
                {"mergeable": "MERGEABLE", "number": 7},
            ]
        )
        result = mb.probe_pr_mergeability(
            lambda: next(views), attempts=3, delay_s=2.0, sleep=sleeps.append
        )
        self.assertEqual(result, {"mergeable": "MERGEABLE", "number": 7})
        self.assertEqual(sleeps, [2.0, 2.0])

        constant_sleeps: list[float] = []
        attempts = {"n": 0}

        def always_unknown():
            attempts["n"] += 1
            return {"mergeable": "UNKNOWN"}

        end = mb.probe_pr_mergeability(
            always_unknown, attempts=3, delay_s=1.5, sleep=constant_sleeps.append
        )
        self.assertEqual(end["mergeable"], "UNKNOWN")
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(constant_sleeps, [1.5, 1.5])
        none_sleeps: list[float] = []
        self.assertIsNone(
            mb.probe_pr_mergeability(lambda: None, attempts=3, sleep=none_sleeps.append)
        )
        self.assertEqual(none_sleeps, [])


class CiRerunOracleTests(unittest.TestCase):
    def _run(self, *, proc=None, wait=("green", "", [])):
        merge = {"head_sha": "a" * 40, "base_sha": "b" * 40}
        item = mock.Mock()
        with mock.patch.object(merge_mod.subprocess, "run", return_value=proc), mock.patch.object(
            merge_mod, "_wait_for_checks", return_value=wait
        ):
            rerun, detail = merge_mod._rerun_failed_ci_once(
                mock.Mock(),
                item,
                merge,
                checks=[{"id": "123", "conclusion": "FAILURE"}],
                gh_bin="gh",
                repo_dir=__import__("pathlib").Path("/tmp"),
                pr_number=7,
                head_sha="a" * 40,
                actor="test",
                batch=None,
            )
        return rerun, detail, merge

    def test_rerun_oracle_green_red_infra_and_api_failure(self) -> None:
        ok = subprocess.CompletedProcess([], 0, "", "")
        failed = subprocess.CompletedProcess([], 1, "", "not found")
        green, detail, merge = self._run(proc=ok, wait=("green", "checks green", []))
        self.assertEqual(green["status"], "green")
        self.assertEqual(merge["ci_rerun_head"], "a" * 40)
        red, _, _ = self._run(proc=ok, wait=("red", "FAIL: tests.test_x", []))
        self.assertEqual(red["status"], "red")
        infra, _, _ = self._run(proc=ok, wait=("red", "No space left on device", []))
        self.assertEqual(infra["status"], "infra")
        api, _, _ = self._run(proc=failed)
        self.assertEqual(api["status"], "api_failure")
        _, _, repeated = self._run(proc=ok)
        self.assertEqual(repeated.get("ci_rerun_head"), "a" * 40)
        # Second call on the same head never triggers another rerun.
        with mock.patch.object(merge_mod.subprocess, "run") as run_mock:
            again, _ = merge_mod._rerun_failed_ci_once(
                mock.Mock(),
                mock.Mock(),
                repeated,
                checks=[{"id": "123"}],
                gh_bin="gh",
                repo_dir=__import__("pathlib").Path("/tmp"),
                pr_number=7,
                head_sha="a" * 40,
                actor="test",
                batch=None,
            )
        self.assertIsNone(again)
        run_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
