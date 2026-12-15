"""The bounded support-turn digest: what it carries, clips and refuses to grow."""

from __future__ import annotations

import json
import unittest

from autofactory import support_context
from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, RunnerKind, Stage, Track


class SupportContextTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self, *, stage: Stage = Stage.BACKLOG, status: ItemStatus = ItemStatus.RUNNING):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="digest arm",
            track=Track.SUPPORT,
            stage=stage,
            status=status,
        )

    def _run(
        self,
        item,
        n: int,
        *,
        stage: Stage = Stage.BACKLOG,
        error_class: str = "",
        error_detail: str = "",
        payload: dict | None = None,
        run_kind: str = "stage",
        status: str = "failed",
    ):
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=stage,
            attempt=n,
            runner_kind=RunnerKind.OMP,
            run_kind=run_kind,
            status="triage" if run_kind == "triage" else "running",
            log_path=f"/sessions/support/omp-{stage.value}-{item.id}-r{n}.jsonl",
        )
        if run_kind == "triage":
            return run
        self.db.finish_stage_run(
            run.id,
            status=status,
            error_class=error_class,
            error_detail=error_detail,
            output={"payload": payload or {}},
        )
        return run

    def test_first_turn_is_an_empty_marker(self) -> None:
        item = self._item()
        self.assertEqual(
            support_context.build_support_history(self.db, item, exclude_run_id=None),
            {"runs": [], "total": 0, "truncated": False, "first_turn": True},
        )

    def test_a_second_turn_sees_the_first_failure_and_action(self) -> None:
        item = self._item()
        first = self._run(
            item,
            1,
            error_class="repin_pin_not_applied",
            error_detail="recipes/x.yaml does not carry the pin\nsecond line",
            payload={"action": "dispatch", "next_stage": "authoring"},
        )
        block = support_context.build_support_history(self.db, item, exclude_run_id=None)
        self.assertFalse(block["first_turn"])
        self.assertEqual(block["total"], 1)
        turn = block["runs"][0]
        self.assertEqual(turn["run_id"], first.id)
        self.assertEqual(turn["failure_line"], "recipes/x.yaml does not carry the pin")
        self.assertEqual(turn["action"], "dispatch")
        self.assertEqual(turn["outcome"], "failed")
        self.assertEqual(turn["transcript"], first.log_path)
        # The current run is never part of its own digest.
        excluded = support_context.build_support_history(
            self.db, item, exclude_run_id=first.id
        )
        self.assertTrue(excluded["first_turn"])

    def test_triage_runs_are_not_primary_turns(self) -> None:
        item = self._item()
        self._run(item, 1, run_kind="triage", status="triage")
        block = support_context.build_support_history(self.db, item, exclude_run_id=None)
        self.assertTrue(block["first_turn"])

    def test_only_the_newest_four_keep_their_fields(self) -> None:
        item = self._item()
        for n in range(1, 7):
            self._run(item, n, error_detail=f"boom {n}")
        block = support_context.build_support_history(self.db, item, exclude_run_id=None)
        self.assertEqual([turn["attempt"] for turn in block["runs"][:4]], [6, 5, 4, 3])
        for turn in block["runs"][4:]:
            self.assertNotIn("attempt", turn)
            self.assertIn("backlog #", turn["line"])

    def test_a_ten_thousand_char_failure_line_still_yields_a_line(self) -> None:
        item = self._item()
        self._run(item, 1, error_detail="x" * 10_000, error_class="transport_error")
        block = support_context.build_support_history(self.db, item, exclude_run_id=None)
        self.assertEqual(len(block["runs"][0]["failure_line"]), 300)
        self.assertTrue(block["runs"][0]["failure_line"].endswith("..."))
        self.assertTrue(block["truncated"])

    def test_the_budget_truncates_deterministically(self) -> None:
        item = self._item()
        for n in range(1, 61):
            self._run(item, n, error_detail="e" * 400, error_class="transport_error")
        first = support_context.build_support_history(self.db, item, exclude_run_id=None)
        second = support_context.build_support_history(self.db, item, exclude_run_id=None)
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))
        self.assertLessEqual(
            len(json.dumps(first, sort_keys=True)), support_context.SUPPORT_CONTEXT_BUDGET_CHARS
        )
        self.assertTrue(first["truncated"])
        self.assertEqual(first["total"], 60)
        self.assertLess(len(first["runs"]), 60)
        # Truncation drops the oldest one-line turns, never the newest four fields.
        self.assertEqual(len([t for t in first["runs"] if "attempt" in t]), 4)
        self.assertEqual(first["runs"][0]["attempt"], 60)

    def test_related_stops_at_three_finished_items_and_skips_live_ones(self) -> None:
        failing = dict(
            stage=Stage.AUTHORING,
            error_class="repin_pin_not_applied",
            error_detail="recipes/x.yaml does not carry the pin",
        )
        mine = self._item()
        self._run(mine, 1, **failing)
        related_ids = []
        for n in range(4):
            other = self._item(stage=Stage.RETIRED, status=ItemStatus.RETIRED)
            self._run(other, 1, **failing)
            related_ids.append(other.id)
        live = self._item()
        self._run(live, 1, **failing)
        block = support_context.build_support_history(self.db, mine, exclude_run_id=None)
        self.assertEqual(len(block["related"]), support_context.SUPPORT_CONTEXT_RELATED)
        self.assertNotIn(live.id, [row["item_id"] for row in block["related"]])
        row = block["related"][0]
        self.assertEqual(row["error_class"], "repin_pin_not_applied")
        self.assertEqual(row["status"], "retired/retired")
        self.assertEqual(row["failure_line"], "recipes/x.yaml does not carry the pin")

    def test_unrelated_failures_are_not_related(self) -> None:
        mine = self._item()
        self._run(mine, 1, error_class="transport_error", error_detail="serve did not answer")
        other = self._item(stage=Stage.RETIRED, status=ItemStatus.RETIRED)
        self._run(other, 1, error_class="transport_error", error_detail="a different cause")
        block = support_context.build_support_history(self.db, mine, exclude_run_id=None)
        self.assertNotIn("related", block)
