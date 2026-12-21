"""Guards for the retirement batch consumer: selection -> durable card -> landed batch.

Why this file exists. The Lanes and Arms page wrote ``retirement_choices`` rows
and nothing ever consumed them: the page promised a retirement pull request per
batch and a selected batch sat in the table forever. These tests pin the
consumer seam -- one idempotent support card per batch, lane expansion, hold
vetoes, stale holds recorded as no-ops, card sync on later selections,
cancellation when a batch empties, and selection cleared only after the target
recipes actually leave ``recipes/`` -- plus the scheduled handler registration.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.models import ItemStatus, Stage, Track
from autofactory.retirement import (
    BATCH_SPEC_KEY,
    RetirementRankError,
    batch_items,
    ensure_batch_card,
    resolve_batch,
    run_retirement_sweep,
)
from autofactory.scheduled import TASK_SPECS, ScheduledContext, handler_registry


def _document() -> dict:
    return {
        "schema": 1,
        "now": "2026-12-15T00:00:00Z",
        "digest": "fixture-digest",
        "lanes": [
            {
                "lane": "qwen3",
                "arms": 3,
                "scored": 2,
                "score": 71.5,
                "retires": ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"],
                "skipped": ["recipes/qwen3/c.yaml"],
                "reclaimable_gb": 120.0,
                "whole": True,
                "partial": True,
            }
        ],
        "arms": [
            {
                "path": "recipes/qwen3/a.yaml",
                "lane": "qwen3",
                "score": 71.5,
                "model_gb": 60.0,
                "family": "Qwen3-8B",
                "verdict": "healthy",
                "evidence_at": "2026-12-01T00:00:00Z",
            },
            {
                "path": "recipes/qwen3/b.yaml",
                "lane": "qwen3",
                "score": 64.0,
                "model_gb": 50.0,
                "family": "Qwen3-8B",
                "verdict": "failed",
                "evidence_at": "2026-11-01T00:00:00Z",
            },
        ],
    }


class RetirementBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        self.repo = self.tmp / "repo"
        for lane in ("qwen3", "ds4"):
            (self.repo / "recipes" / lane).mkdir(parents=True)
        for name in ("a.yaml", "b.yaml", "c.yaml"):
            (self.repo / "recipes" / "qwen3" / name).write_text(
                "model: org/example\n", encoding="utf-8"
            )
        (self.repo / "recipes" / "ds4" / "flare.yaml").write_text(
            "model: org/flare\n", encoding="utf-8"
        )
        (self.repo / "attic" / "qwen3").mkdir(parents=True)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.doc = _document()

    def _ensure(self, **kwargs):
        return ensure_batch_card(
            self.db,
            repo_dir=self.repo,
            document=self.doc,
            **kwargs,
        )

    def _finish_card(self, item_id: str, pr_url: str) -> None:
        item = self.db.get_item(item_id)
        assert item is not None
        self.db.transition_item(
            item.id,
            to_stage=Stage.VERIFYING,
            to_status=ItemStatus.QUEUED,
            expected_stage=item.stage,
            expected_status=item.status,
            actor="test",
            reason="authored",
        )
        item = self.db.get_item(item_id)
        assert item is not None
        self.db.transition_item(
            item.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_stage=item.stage,
            expected_status=item.status,
            actor="test",
            reason="verified",
            updates={"pr_url": pr_url},
        )

    def test_selection_creates_one_durable_card_and_sweep_is_idempotent(self) -> None:
        self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        lane = self.db.select_retirement(
            "lane", "qwen3", True, note="Retiring qwen3 lane"
        )
        report = self._ensure()
        self.assertEqual(report["status"], "created")
        batch_id = lane["batch_id"]
        self.assertEqual(report["batch_id"], batch_id)
        self.assertEqual(
            report["targets"], ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"]
        )
        items = batch_items(self.db, batch_id)
        self.assertEqual(len(items), 1)
        card = items[0]
        self.assertEqual(card.id, report["card_id"])
        self.assertEqual(card.track, Track.SUPPORT)
        self.assertEqual(card.kind.value, "maintenance")
        self.assertEqual(card.stage, Stage.BACKLOG)
        self.assertEqual(card.status, ItemStatus.QUEUED)
        block = card.spec[BATCH_SPEC_KEY]
        self.assertEqual(block["batch_id"], batch_id)
        self.assertEqual(
            [row["path"] for row in block["targets"]],
            ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"],
        )
        instruction = card.spec["support"]["operator_instruction"]
        for needle in (
            batch_id,
            "recipes/qwen3/a.yaml",
            "recipes/qwen3/b.yaml",
            "attic/<lane>",
            "ARMS-MANIFEST.md",
            "tools/recipe-census.py --write",
            "qwen3 has no shipped arms",
            "Do not modify the held production arm",
            "Retiring qwen3 lane",
        ):
            self.assertIn(needle, instruction)

        again = self._ensure()
        self.assertEqual(again["status"], "pending")
        self.assertEqual(again["card_id"], card.id)
        self.assertFalse(again["synced"])
        self.assertEqual(len(batch_items(self.db, batch_id)), 1)
        events = self.db.list_recent_events(
            entity_type="retirement_batch", event_type="retirement.card_created"
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["item_id"], card.id)

    def test_hold_vetoes_target_and_stale_hold_is_a_recorded_noop(self) -> None:
        stale = "recipes/ds4/zz-flare.yaml"
        self.db.set_retirement_hold("arm", stale, True)
        self.db.set_retirement_hold("arm", "recipes/qwen3/c.yaml", True)
        self.db.select_retirement("arm", "recipes/qwen3/c.yaml", True)
        self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        report = self._ensure()
        self.assertEqual(report["status"], "created")
        self.assertEqual(report["targets"], ["recipes/qwen3/a.yaml"])
        self.assertEqual(report["stale_holds"][0]["target"], stale)
        skipped = {row["target"]: row["reason"] for row in report["skipped"]}
        self.assertEqual(skipped["recipes/qwen3/c.yaml"], "held (arm)")
        card = self.db.get_item(report["card_id"])
        assert card is not None
        instruction = card.spec["support"]["operator_instruction"]
        self.assertIn(stale, instruction)
        self.assertIn("no-op", instruction)
        events = self.db.list_recent_events(
            entity_type="retirement_batch", event_type="retirement.card_created"
        )
        self.assertEqual(
            [row["target"] for row in events[-1].payload["stale_holds"]], [stale]
        )
        # The stale hold row is untouched and the real shipped arm is not a target.
        self.assertEqual(
            self.db.retirement_choice("arm", stale)["hold"], 1
        )
        self.assertTrue((self.repo / "recipes/ds4/flare.yaml").is_file())

    def test_only_held_targets_queue_no_card(self) -> None:
        self.db.set_retirement_hold("arm", "recipes/qwen3/a.yaml", True)
        self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        report = self._ensure()
        self.assertEqual(report["status"], "held")
        self.assertEqual(report["targets"], [])
        self.assertEqual(
            self.db.list_items(include_dismissed=True), []
        )
        # The selection survives its hold.
        self.assertTrue(self.db.retirement_batch())

    def test_lane_selection_expands_through_ranking_and_lane_hold_vetoes(self) -> None:
        batch = self.db.select_retirement(
            "lane", "qwen3", True, note="retire the lane probes"
        )
        resolved = resolve_batch(self.db, repo_dir=self.repo, document=self.doc)
        self.assertEqual(
            [row["path"] for row in resolved["targets"]],
            ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"],
        )
        self.assertEqual(resolved["targets"][0]["note"], "retire the lane probes")
        self.assertEqual(resolved["targets"][0]["selected_as"], "lane")
        self.assertEqual(resolved["lanes"][0]["lane"], "qwen3")

        self.db.set_retirement_hold("lane", "qwen3", True)
        held = self._ensure()
        self.assertEqual(held["status"], "held")
        self.assertEqual(batch_items(self.db, batch["batch_id"]), [])

    def test_lane_selection_without_ranking_fails_closed(self) -> None:
        self.db.select_retirement("lane", "qwen3", True, note="retire the lane")
        with self.assertRaises(RetirementRankError):
            ensure_batch_card(
                self.db,
                repo_dir=self.repo,
                document_provider=lambda: (_ for _ in ()).throw(
                    RetirementRankError("probe failed")
                ),
            )
        self.assertEqual(self.db.list_items(include_dismissed=True), [])
        self.assertTrue(self.db.retirement_batch())

    def test_arm_only_selection_still_queues_when_ranking_is_unavailable(self) -> None:
        self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        report = ensure_batch_card(
            self.db,
            repo_dir=self.repo,
            document_provider=lambda: (_ for _ in ()).throw(
                RetirementRankError("probe failed")
            ),
        )
        self.assertEqual(report["status"], "created")
        self.assertEqual(report["targets"], ["recipes/qwen3/a.yaml"])

    def test_later_selection_syncs_the_open_card(self) -> None:
        first = self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        created = self._ensure()
        self.assertEqual(created["status"], "created")
        self.db.select_retirement("arm", "recipes/qwen3/b.yaml", True)
        synced = self._ensure()
        self.assertEqual(synced["status"], "pending")
        self.assertTrue(synced["synced"])
        card = self.db.get_item(created["card_id"])
        assert card is not None
        self.assertEqual(
            [row["path"] for row in card.spec[BATCH_SPEC_KEY]["targets"]],
            ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"],
        )
        self.assertEqual(len(batch_items(self.db, first["batch_id"])), 1)

    def test_emptying_the_batch_cancels_its_card(self) -> None:
        batch = self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        created = self._ensure()
        self.db.select_retirement("arm", "recipes/qwen3/a.yaml", False)
        report = self._ensure(batch_id=batch["batch_id"])
        self.assertEqual(report["status"], "cancelled")
        card = self.db.get_item(created["card_id"])
        assert card is not None
        self.assertEqual(card.status, ItemStatus.RETIRED)
        events = self.db.list_recent_events(
            entity_type="retirement_batch", event_type="retirement.card_cancelled"
        )
        self.assertEqual(events[-1].payload["item_id"], created["card_id"])

    def test_hold_after_card_created_syncs_the_targets_out(self) -> None:
        self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        created = self._ensure()
        self.db.set_retirement_hold("arm", "recipes/qwen3/a.yaml", True)
        report = self._ensure()
        self.assertEqual(report["status"], "cancelled")
        card = self.db.get_item(created["card_id"])
        assert card is not None
        self.assertEqual(card.status, ItemStatus.RETIRED)

    def test_batch_clears_only_after_targets_leave_the_shipped_tree(self) -> None:
        batch = self.db.select_retirement(
            "lane", "qwen3", True, note="Retiring qwen3 lane"
        )
        created = self._ensure()
        pr_url = "https://github.com/example/repo/pull/42"
        self._finish_card(created["card_id"], pr_url)
        self.db.record_published_pr(
            created["card_id"], pr_url, branch="autofactory/item-x", base="main"
        )
        pending = self._ensure()
        self.assertEqual(pending["status"], "pending")
        self.assertIn("awaiting merge", pending["detail"])
        self.assertEqual(len(self.db.retirement_batch()), 1)

        (self.repo / "recipes/qwen3/a.yaml").unlink()
        (self.repo / "recipes/qwen3/b.yaml").unlink()
        landed = self._ensure()
        self.assertEqual(landed["status"], "landed")
        self.assertEqual(landed["closed"], ["lane:qwen3"])
        self.assertEqual(self.db.retirement_batch(), [])
        # Hold/note survive selection clearing; the lane note stays on the row.
        lane_row = self.db.retirement_choice("lane", "qwen3")
        self.assertEqual(lane_row["selected_at"], "")
        self.assertEqual(lane_row["batch_id"], "")
        self.assertEqual(lane_row["note"], "Retiring qwen3 lane")
        events = self.db.list_recent_events(
            entity_type="retirement_batch", event_type="retirement.batch_closed"
        )
        self.assertEqual(events[-1].payload["outcome"], "landed")
        self.assertEqual(events[-1].payload["card_id"], created["card_id"])
        # A new selection after landing opens a fresh batch, not the landed one.
        fresh = self.db.select_retirement("arm", "recipes/qwen3/c.yaml", True)
        self.assertNotEqual(fresh["batch_id"], batch["batch_id"])

    def test_closed_pr_or_retired_card_closes_batch_with_selection_cleared(self) -> None:
        batch = self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        created = self._ensure()
        pr_url = "https://github.com/example/repo/pull/43"
        self._finish_card(created["card_id"], pr_url)
        self.db.record_published_pr(
            created["card_id"], pr_url, branch="autofactory/item-y", base="main"
        )
        self.db.close_pull_request(
            "example/repo", 43, state="closed", reason="test", actor="test"
        )
        failed = self._ensure()
        self.assertEqual(failed["status"], "failed")
        self.assertIn("closed without landing", failed["detail"])
        self.assertEqual(self.db.retirement_batch(), [])

        fresh = self.db.select_retirement("arm", "recipes/qwen3/a.yaml", True)
        created = self._ensure()
        card = self.db.get_item(created["card_id"])
        assert card is not None
        self.db.transition_item(
            card.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_stage=card.stage,
            expected_status=card.status,
            actor="test",
            reason="operator cancelled",
        )
        retired = self._ensure()
        self.assertEqual(retired["status"], "failed")
        self.assertIn("ended retired", retired["detail"])
        self.assertEqual(self.db.retirement_batch(), [])
        self.assertNotEqual(fresh["batch_id"], batch["batch_id"])

    def test_sweep_handler_creates_once_and_reports_pending(self) -> None:
        self.assertIn("retirement-sweep", TASK_SPECS)
        self.assertIn("retirement-sweep", handler_registry())
        self.assertIs(
            handler_registry()["retirement-sweep"], run_retirement_sweep
        )
        ctx = ScheduledContext(
            db=self.db,
            state_dir=self.tmp,
            repo_dir=self.repo,
            remote="origin",
            base_branch="main",
            deployed_head="a" * 40,
            origin_tip=lambda: "b" * 40,
            worktree=lambda: {"state": "clean"},
            retirement_provider=lambda: self.doc,
        )
        empty = run_retirement_sweep(ctx)
        self.assertEqual(empty.outcome, "ok")
        self.assertIn("no selected", empty.detail)

        batch = self.db.select_retirement(
            "lane", "qwen3", True, note="Retiring qwen3 lane"
        )
        first = run_retirement_sweep(ctx)
        self.assertEqual(first.outcome, "ok")
        self.assertIn("queued card", first.detail)
        self.assertEqual(len(batch_items(self.db, batch["batch_id"])), 1)
        second = run_retirement_sweep(ctx)
        self.assertEqual(second.outcome, "ok")
        self.assertIn("held by card", second.detail)
        self.assertEqual(len(batch_items(self.db, batch["batch_id"])), 1)


if __name__ == "__main__":
    unittest.main()
