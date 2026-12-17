"""The recipe-updates census: dedupe at landing, and the scheduled task's controls.

Every guard here has a mutation control: removing the key test, the attic test,
the repin re-read, the deterministic-failure short circuit, or the detail
formatting makes one of these assertions fail.
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.models import ItemStatus, Stage, Track
from autofactory.pipeline.updates import (
    UpdatesSweepResult,
    collect_attic_models,
    fetch_pin_drift_issue,
    land_findings,
    open_update_keys,
    run_updates_sweep,
)
from autofactory.scheduled import (
    HandlerResult,
    ScheduledContext,
    ScheduledTaskRunner,
    handler_registry,
    run_recipe_updates,
)

OBSERVED = "sha256:" + "c" * 64
PIN = "b" * 40
PIN_DRIFT_BODY = "Sweep exit code: `1` (0 clean, 1 drift, 2 could not run)\n"
CLEAN_PIN_DRIFT_BODY = (
    "Sweep exit code: `0` (0 clean, 1 drift, 2 could not run)\n\n"
    "# Pin refresh sweep — 2026-12-16T17:17:47Z\n\n"
    "121 recipes, 131 model pins, 121 container pins, 41 build inputs; "
    "**0 drift row(s)**, 0 accepted hold(s), 0 report-only row(s), exit 0.\n"
)


def finding(key="k1", path="recipes/x/arm.yaml", kind="pin", severity="normal",
            observed=OBSERVED, finding_id=""):
    return {
        "finding_id": finding_id or key,
        "key": key,
        "check": "B",
        "check_class": "B:model-unresolvable",
        "recipe_path": path,
        "update_kind": kind,
        "severity": severity,
        "evidence": {"pinned": "old", "observed": observed, "as_of": "2026-12-09T00:00:00Z",
                     "pointer": path, "last_measured_at": "", "receipt_age_days": None},
        "proposed_change": {"field": "container", "from": "old", "to": observed},
        "reason": "a tag moved",
        "rank": 1,
    }


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class LandingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        write(self.root / "recipes/x/arm.yaml", "model: acme/thing\ncontainer: old\n")
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)

    def _land(self, findings, **kwargs):
        return land_findings(self.db, findings, report_run_id="run-1",
                             repo_dir=self.root, **kwargs)

    def test_a_repeated_key_lands_once(self):
        result = self._land([finding(), finding()])
        self.assertEqual(len(result.landed), 1)
        self.assertEqual(result.skip_reasons(), {"repeated key in this report": 1})

    def test_an_open_item_blocks_and_a_done_item_does_not(self):
        self.db.create_item(kind="repin", title="open", item_id="open-1",
                            track=Track.DISCOVERY, stage=Stage.INTAKE_REPIN,
                            status=ItemStatus.QUEUED,
                            spec={"updates": {"key": "k1"}})
        result = self._land([finding()])
        self.assertEqual(result.landed, ())
        self.assertEqual(result.skip_reasons(), {"open item carries this key": 1})
        self.assertEqual(open_update_keys(self.db), {"k1"})

        self.db.create_item(kind="repin", title="closed", item_id="done-1",
                            stage=Stage.DONE, status=ItemStatus.DONE,
                            spec={"updates": {"key": "k2"}})
        self.assertEqual(open_update_keys(self.db), {"k1"})
        result = self._land([finding(key="k2")])
        self.assertEqual(len(result.landed), 1)

    def test_a_refused_key_stays_known_to_the_scout(self):
        from autofactory.pipeline.discovery import collect_known_models

        self.db.record_discovery_refusal("org/refused", reason="low_confidence")

        self.assertIn("org/refused", collect_known_models(self.root, self.db))

    def test_an_attic_filename_skips(self):
        write(self.root / "attic/x/arm.yaml", "model: acme/thing\n")
        attic = collect_attic_models(self.root)
        self.assertIn("arm.yaml", attic["names"])
        result = self._land([finding()])
        self.assertEqual(result.skip_reasons(), {"the arm is in attic/": 1})

    def test_a_repin_after_the_report_skips(self):
        result = self._land([finding(observed="sha256:" + "e" * 64)])
        self.assertEqual(len(result.landed), 1)
        # A peer repin lands between the report and the next run's landing.
        write(self.root / "recipes/x/arm.yaml",
              f"model: acme/thing\ncontainer: {OBSERVED}\n")
        result = self._land([finding(key="k9", observed=OBSERVED)])
        self.assertEqual(result.skip_reasons(), {"the recipe already carries the observed pin "
                                                "(peer repin)": 1})
        self.assertEqual(len(result.landed), 0)

    def test_a_tracked_quant_child_skips(self):
        write(self.root / "attic/x/child.yaml",
              "model: acme/thing-NVFP4-awq\n")
        result = self._land([finding(kind="quant", path="recipes/x/arm.yaml",
                                     observed="acme/thing-NVFP4-awq")])
        self.assertEqual(result.skip_reasons(), {"the quant child is already tracked": 1})

    def test_a_declined_finding_lands_low_priority_with_the_reason(self):
        recos = {"k1": {"finding_id": "k1", "recommendation": "decline",
                        "rationale": "docs only", "decline_reason": "no weight moved"}}
        result = self._land([finding(severity="high")], recommendations=recos)
        self.assertEqual(len(result.landed), 1)
        item = self.db.get_item(result.landed[0])
        updates = item.spec["updates"]
        self.assertEqual(updates["recommendation"], "decline")
        self.assertEqual(updates["decline_reason"], "no weight moved")
        self.assertEqual(item.priority_tier, 30)
        self.assertEqual(item.estimate_h, 4.0)
        self.assertEqual(updates["expected_delta"], {"kind": "unknown"})

    def test_container_drift_and_docs_changes_land_no_item(self):
        drift = finding(key="k1")
        drift["check"], drift["check_class"] = "A", "A:container-newer-release"
        docs = finding(key="k2")
        docs["check"], docs["check_class"] = "B", "B:model-stale-docs"
        result = self._land([drift, docs])
        self.assertEqual(result.landed, ())
        self.assertEqual(
            result.skip_reasons(), {"no trigger": 2}
        )
        self.assertEqual(self.db.list_items(), [])

    def test_a_repair_finding_lands_a_triggered_repin(self):
        result = self._land([finding(key="k3")])
        item = self.db.get_item(result.landed[0])
        self.assertEqual(item.kind.value, "repin")
        self.assertEqual(item.spec["repin"]["trigger"]["kind"], "repair")
        self.assertEqual(item.spec["repin"]["trigger"]["ref"], "k3")

    def test_a_pin_finding_lands_in_the_repin_lane(self):
        # The lane that consumes a pin: intake_repin, where the promote pass runs.
        result = self._land([finding(key="k5")])
        item = self.db.get_item(result.landed[0])
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        self.assertEqual(item.status, ItemStatus.QUEUED)
        self.assertEqual(result.retired, ())

    def test_a_lint_finding_lands_at_support_backlog_as_kept_work(self):
        # The operator's t131 decision: a maintenance-source finding maintains a
        # shipped card's health, so it is kept work at support/backlog, never retired.
        lint = finding(key="k4", kind="lint", observed="")
        lint["check"], lint["check_class"] = "F", "F:non-american-spelling"
        result = self._land([lint])
        item = self.db.get_item(result.landed[0])
        self.assertEqual(item.kind.value, "maintenance")
        self.assertEqual(item.track, Track.SUPPORT)
        self.assertEqual(item.stage, Stage.BACKLOG)
        self.assertEqual(item.status, ItemStatus.QUEUED)
        routed = item.spec["updates"]["routed"]
        self.assertEqual(routed["to_track"], "support")
        self.assertEqual(routed["to_stage"], "backlog")
        self.assertTrue(routed["reason"].startswith("lint: "), routed["reason"])
        self.assertEqual(routed["by"], "recipe-updates")
        self.assertNotIn("verdict", item.spec["updates"])
        self.assertEqual(result.routed, (item.id,))
        self.assertEqual(result.retired, ())
        # The key counts as open: the census never re-reviews it.
        self.assertIn("k4", open_update_keys(self.db))

    def test_a_quant_finding_lands_at_support_backlog_as_kept_work(self):
        quant = finding(key="k6", kind="quant", observed="acme/thing-NVFP4-b")
        quant["check"], quant["check_class"] = "D", "D:newer-quantisation"
        result = self._land([quant])
        item = self.db.get_item(result.landed[0])
        self.assertEqual((item.track, item.stage, item.status),
                         (Track.SUPPORT, Stage.BACKLOG, ItemStatus.QUEUED))
        self.assertEqual(item.spec["updates"]["routed"]["to_stage"], "backlog")
        self.assertEqual(result.routed, (item.id,))

    def test_two_sweeps_land_one_support_card_not_two(self):
        # The queued support card carries the key, so the next census skips it
        # instead of carding the same finding again.
        lint = finding(key="k8", kind="lint", observed="")
        lint["check"], lint["check_class"] = "F", "F:non-american-spelling"
        first = self._land([lint])
        second = self._land([lint])
        self.assertEqual(len(first.landed), 1)
        self.assertEqual(first.routed, (first.landed[0],))
        self.assertEqual(second.landed, ())
        self.assertEqual(second.skip_reasons(), {"open item carries this key": 1})
        rows = [item for item in self.db.list_items()
                if item.spec["updates"]["key"] == "k8"]
        self.assertEqual(len(rows), 1)

    def test_a_pin_finding_without_a_resolved_pin_retires_with_needs_agent(self):
        # No dispatcher resolves an old -> new pin, so the card cannot wait for one.
        blind = finding(key="k7")
        blind.pop("proposed_change")
        result = self._land([blind])
        item = self.db.get_item(result.landed[0])
        self.assertEqual(item.kind.value, "repin")
        self.assertEqual(item.stage, Stage.RETIRED)
        self.assertEqual(item.spec["updates"]["verdict"]["code"], "needs_agent")
        self.assertEqual(result.retired, (item.id,))


class SweepTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.state = self.root / "state"
        write(self.root / "recipes/x/arm.yaml", "model: acme/thing\ncontainer: old\n")
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)

    class FakeOmp:
        def __init__(self):
            self.calls = []

        def run_stage(self, stage, **kwargs):
            self.calls.append((stage, kwargs))

            class Result:
                ok = True
                payload = {"recommendations": []}
                cost_usd = 0.01
                transcript_path = ""

            return Result()

    def test_a_deterministic_failure_spends_no_agent_turn(self):
        omp = self.FakeOmp()
        result = run_updates_sweep(
            self.db, omp, repo_dir=self.root, state_dir=self.state, run_id="r1",
            pin_drift_issue=PIN_DRIFT_BODY,
            tool_runner=lambda argv: (2, {}),
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_class, "deterministic")
        self.assertEqual(omp.calls, [])
        self.assertEqual(self.db.list_items(), [])

    def test_a_clean_census_with_no_findings_lands_nothing(self):
        omp = self.FakeOmp()
        result = run_updates_sweep(
            self.db, omp, repo_dir=self.root, state_dir=self.state, run_id="r2",
            pin_drift_issue=PIN_DRIFT_BODY,
            tool_runner=lambda argv: (0, {"findings": [], "totals": {}}),
        )
        self.assertTrue(result.ok)
        self.assertEqual((result.findings, result.landed), (0, 0))
        self.assertEqual(omp.calls, [], "an empty report must not spend an agent turn")

    def test_the_agent_review_only_sees_the_top_fifteen(self):
        omp = self.FakeOmp()
        findings = [finding(key=f"k{i}", observed=f"obs-{i}") for i in range(20)]
        result = run_updates_sweep(
            self.db, omp, repo_dir=self.root, state_dir=self.state, run_id="r3",
            pin_drift_issue=PIN_DRIFT_BODY,
            tool_runner=lambda argv: (1, {"findings": findings, "totals": {}}),
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(omp.calls), 1)
        payload = omp.calls[0][1]["context_block"]
        self.assertIn("remaining_findings", payload)
        self.assertEqual(result.unreviewed, 20)
        self.assertEqual(result.landed, 20)

    def test_the_pin_drift_issue_is_staged_and_passed_to_the_tool(self):
        seen = {}

        def runner(argv):
            index = argv.index("--pin-drift-issue")
            path = Path(argv[index + 1])
            seen["path"] = path
            seen["body"] = path.read_text(encoding="utf-8")
            return 0, {"findings": [], "totals": {}}

        result = run_updates_sweep(
            self.db, self.FakeOmp(), repo_dir=self.root, state_dir=self.state,
            run_id="r4", pin_drift_issue=PIN_DRIFT_BODY, tool_runner=runner,
        )
        self.assertTrue(result.ok)
        self.assertEqual(seen["body"], PIN_DRIFT_BODY)
        self.assertEqual(seen["path"], self.state / "updates" / "r4" /
                         "pin-drift-issue.md")

    def test_a_clean_pin_drift_issue_is_staged_and_passed_to_the_tool(self):
        seen = {}

        def runner(argv):
            index = argv.index("--pin-drift-issue")
            path = Path(argv[index + 1])
            seen["body"] = path.read_text(encoding="utf-8")
            return 0, {"findings": [], "totals": {}}

        result = run_updates_sweep(
            self.db, self.FakeOmp(), repo_dir=self.root, state_dir=self.state,
            run_id="r4c", pin_drift_issue=CLEAN_PIN_DRIFT_BODY, tool_runner=runner,
        )
        self.assertTrue(result.ok)
        self.assertEqual((result.findings, result.landed), (0, 0))
        self.assertEqual(seen["body"], CLEAN_PIN_DRIFT_BODY)

    def test_a_missing_pin_drift_issue_fails_without_an_agent_turn(self):
        omp = self.FakeOmp()
        with mock.patch(
            "autofactory.pipeline.updates.fetch_pin_drift_issue",
            side_effect=RuntimeError("no open issue labelled pin-drift"),
        ):
            result = run_updates_sweep(
                self.db, omp, repo_dir=self.root, state_dir=self.state, run_id="r5",
            )
        self.assertFalse(result.ok)
        self.assertEqual(result.error_class, "pin_drift_issue")
        self.assertIn("pin-drift issue unavailable", result.error)
        self.assertEqual(omp.calls, [])
        self.assertEqual(self.db.list_items(), [])

    def test_fetch_pin_drift_issue_reads_the_open_labelled_issue(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps([{
                    "number": 1, "title": "Pin drift found by refresh-sweep",
                    "state": "OPEN", "body": PIN_DRIFT_BODY,
                }]),
                stderr="",
            )

        self.assertEqual(
            fetch_pin_drift_issue(self.root, gh_bin="gh-test", runner=runner),
            PIN_DRIFT_BODY,
        )
        argv, kwargs = calls[0]
        self.assertEqual(argv[:4], ["gh-test", "issue", "list", "--label"])
        self.assertIn("pin-drift", argv)
        self.assertIn("--state", argv)
        self.assertEqual(kwargs["cwd"], str(self.root))
        for stdout, error in (
            ("[]", "no open issue"),
            ("not-json", "invalid JSON"),
            (json.dumps([{"number": 1, "state": "OPEN", "body": ""}]), "empty body"),
        ):
            with self.subTest(stdout=stdout):
                with self.assertRaisesRegex(RuntimeError, error):
                    fetch_pin_drift_issue(
                        self.root, gh_bin="gh-test",
                        runner=lambda argv, _out=stdout, **kw: subprocess.CompletedProcess(
                            argv, 0, stdout=_out, stderr=""),
                    )
        with self.assertRaisesRegex(RuntimeError, "rate limited"):
            fetch_pin_drift_issue(
                self.root, gh_bin="gh-test",
                runner=lambda argv, **kw: subprocess.CompletedProcess(
                    argv, 1, stdout="", stderr="rate limited"),
            )

    def test_repeated_issue_pin_drift_findings_land_once(self):
        # Real issue #1 B:model-unresolvable row values.
        issue_finding = finding(
            key="issue-k1",
            path="recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-sglang.yaml",
            observed="c7905098299b9db92f4fa6814759be6e609632f7",
        )
        issue_finding["evidence"]["pinned"] = "6c01ac378d22f6652c9f392c87700496eca8e5dc"
        issue_finding["proposed_change"] = {
            "field": "model",
            "from": "6c01ac378d22f6652c9f392c87700496eca8e5dc",
            "to": "c7905098299b9db92f4fa6814759be6e609632f7",
        }
        first = run_updates_sweep(
            self.db, None, repo_dir=self.root, state_dir=self.state, run_id="r6",
            pin_drift_issue=PIN_DRIFT_BODY,
            tool_runner=lambda argv: (1, {"findings": [issue_finding], "totals": {}}),
        )
        second = run_updates_sweep(
            self.db, None, repo_dir=self.root, state_dir=self.state, run_id="r7",
            pin_drift_issue=PIN_DRIFT_BODY,
            tool_runner=lambda argv: (1, {"findings": [issue_finding], "totals": {}}),
        )
        self.assertTrue(first.ok and second.ok)
        self.assertEqual((first.landed, first.skipped), (1, 0))
        self.assertEqual((second.landed, second.skipped), (0, 1))
        self.assertEqual(len(self.db.list_items()), 1)


class TaskTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.clock = lambda: 1000.0
        self.runners: list[ScheduledTaskRunner] = []

    def tearDown(self) -> None:
        for runner in self.runners:
            runner.stop()

    def _ctx(self, **kwargs) -> ScheduledContext:
        base = dict(
            db=self.db, state_dir=self.root / "state", repo_dir=self.root,
            remote="origin", base_branch="main", deployed_head="a" * 40,
            origin_tip=lambda: "b" * 40,
            worktree=lambda: {"state": "clean", "head": "abc1234", "dirty": False,
                              "count": 0},
            clock=self.clock, started_at=0.0,
        )
        base.update(kwargs)
        return ScheduledContext(**base)

    def _runner(self, ctx: ScheduledContext) -> ScheduledTaskRunner:
        runner = ScheduledTaskRunner(self.db, ctx, registry=handler_registry)
        self.runners.append(runner)
        return runner

    def test_the_daily_row_is_seeded_enabled_and_due_at_startup(self):
        self._runner(self._ctx()).ensure_seeded()
        task = self.db.get_scheduled_task("recipe-updates")
        self.assertIsNotNone(task)
        self.assertEqual((task.interval_s, task.timeout_s, task.enabled),
                         (86400, 3600, True))
        self.assertEqual(task.next_run_at, 0.0)

    def test_claim_overlap_is_refused(self):
        self.db.ensure_scheduled_task("recipe-updates", "daily", interval_s=86400,
                                      timeout_s=3600)
        self.assertTrue(self.db.claim_scheduled_task("recipe-updates", "a", now=1000.0))
        self.assertFalse(self.db.claim_scheduled_task("recipe-updates", "b", now=1000.0))

    def test_the_handler_records_the_counts_in_last_detail(self):
        result = UpdatesSweepResult(ok=True, findings=3, landed=2, skipped=1,
                                    suppressed=4, unreviewed=1, cost_usd=0.25)
        with mock.patch("autofactory.pipeline.updates.run_updates_sweep",
                        return_value=result) as sweep_run:
            handler = run_recipe_updates(self._ctx(omp=object()))
        self.assertEqual(handler.outcome, "ok")
        for token in ("findings 3", "landed 2", "skipped 1", "suppressed 4",
                      "unreviewed 1", "cost $0.25"):
            self.assertIn(token, handler.detail)
        sweep_run.assert_called_once()

    def test_a_failed_census_is_a_failed_task_row(self):
        failing = UpdatesSweepResult(ok=False, error_class="deterministic",
                                     error="deterministic census exited 2")
        with mock.patch("autofactory.pipeline.updates.run_updates_sweep",
                        return_value=failing):
            result = run_recipe_updates(self._ctx(omp=object()))
        self.assertEqual(result.outcome, "failed")
        self.assertIn("exited 2", result.detail)

    def test_no_omp_runner_is_a_failed_task_row(self):
        result = run_recipe_updates(self._ctx(omp=None))
        self.assertEqual(result.outcome, "failed")
        self.assertIn("omp", result.detail)


if __name__ == "__main__":
    unittest.main()
