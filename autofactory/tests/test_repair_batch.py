"""Batch mechanical merge repairs: one card per failure class, per-PR outcomes."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory.config import RepairBatchConfig
from autofactory.db import FactoryDB
from autofactory.models import Item, ItemStatus, Stage
from autofactory.pipeline import support as support_mod
from autofactory.pipeline.merge import (
    ensure_merge_fix_item,
    merge_fix,
    repair_batch_effectiveness,
    repair_batch_members,
    set_repair_member_outcome,
)


def _view(number: int, head: str, *, state: str = "OPEN", green: bool = True) -> dict:
    return {
        "number": number,
        "state": state,
        "headRefOid": head,
        "statusCheckRollup": [
            {
                "name": "gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS" if green else "FAILURE",
            }
        ],
    }


class RepairBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _job(self, number: int) -> Item:
        self.db.create_item(
            kind="model",
            title=f"Owner of PR #{number}",
            item_id=f"owner-{number}",
            track="support",
            stage="done",
            status="done",
            pr_branch=f"autofactory/item-{number}",
            pr_url=f"https://github.com/example/repo/pull/{number}",
            actor="test",
        )
        self.db.request_pr_merge(number, requester="test")
        job = self.db.get_item(f"item-merge-pr-{number}")
        self.assertIsNotNone(job)
        return job

    def _repair(
        self,
        number: int,
        *,
        reason: str,
        output: str = "",
        paths: tuple[str, ...] = (),
        batch: RepairBatchConfig | None = None,
    ) -> str:
        job = self._job(number)
        merge = {
            **job.spec["merge"],
            "head_branch": f"autofactory/item-{number}",
            "head_sha": "a" * 40,
        }
        return ensure_merge_fix_item(
            self.db,
            job,
            merge,
            title=f"Fix PR #{number}",
            paths=paths,
            output=output or reason,
            actor="test",
            reason=reason,
            batch=RepairBatchConfig() if batch is None else batch,
        )

    def _cards(self) -> list[Item]:
        return [
            item
            for item in self.db.list_items()
            if item.kind.value == "maintenance" and item.track.value == "support"
        ]

    def test_three_pr_body_failures_share_one_card(self) -> None:
        for number in (101, 102, 103):
            self._repair(number, reason="CI is not green: failed: pr-body")
        cards = self._cards()
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card.id, "item-merge-fix-pr-101")
        self.assertEqual(
            [m["pr_number"] for m in repair_batch_members(card)], [101, 102, 103]
        )
        self.assertIsNone(self.db.get_item("item-merge-fix-pr-102"))
        self.assertIsNone(self.db.get_item("item-merge-fix-pr-103"))

    def test_code_conflict_never_joins_a_batch(self) -> None:
        self._repair(201, reason="CI is not green: failed: pr-body")
        self._repair(
            202,
            reason="rebase onto the current base conflicted; paths: autofactory/x.py",
            paths=("autofactory/x.py",),
        )
        card = self.db.get_item("item-merge-fix-pr-202")
        self.assertIsNotNone(card)
        self.assertEqual(merge_fix(card).get("repair_class"), "other")
        self.assertFalse(repair_batch_members(card))
        self.assertFalse(repair_batch_members(self.db.get_item("item-merge-fix-pr-201")))

    def test_dropped_member_gets_its_own_card(self) -> None:
        self._repair(301, reason="CI is not green: failed: pr-body", output="pr-body")
        card_id = self._repair(302, reason="CI is not green: failed: pr-body", output="pr-body")
        card = self.db.get_item(card_id)
        item = self.db.transition_item(
            card.id, to_stage=Stage.AUTHORING, to_status=ItemStatus.QUEUED
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        result = support_mod._apply_authoring_batch(
            self.db,
            item,
            {
                "summary": "one fixed, one dropped",
                "reason": "batch turn",
                "paths": [],
                "members": [
                    {
                        "pr_number": 301,
                        "outcome": "fixed",
                        "evidence": "pr_body rewritten; head b" * 1,
                        "commit_sha": "b" * 40,
                    },
                    {
                        "pr_number": 302,
                        "outcome": "dropped",
                        "reason": "the body needs a semantic choice",
                    },
                ],
            },
            actor="test",
        )
        self.assertTrue(result.ok, result.error)
        updated = self.db.get_item(card.id)
        self.assertEqual(updated.stage, Stage.VERIFYING)
        members = {m["pr_number"]: m for m in repair_batch_members(updated)}
        self.assertEqual(members[301]["outcome"], "fixed")
        self.assertEqual(members[302]["outcome"], "dropped")
        dropped = self.db.get_item(members[302]["card_id"])
        self.assertIsNotNone(dropped)
        self.assertNotEqual(dropped.id, card.id)
        self.assertEqual(merge_fix(dropped)["pr_number"], 302)

    def test_partial_batch_closes_done(self) -> None:
        self._repair(401, reason="CI is not green: failed: pr-body", output="pr-body")
        self._repair(402, reason="CI is not green: failed: pr-body", output="pr-body")
        self._repair(403, reason="CI is not green: failed: pr-body", output="pr-body")
        card = self.db.get_item("item-merge-fix-pr-401")
        dropped = ensure_merge_fix_item(
            self.db,
            card,
            {"pr_number": 402, "head_branch": "autofactory/x", "head_sha": "a" * 40},
            title="Repair PR #402",
            actor="test",
            batch=None,
            force_new=True,
        )
        item = db_item = self.db.get_item(card.id)
        spec = set_repair_member_outcome(
            db_item.spec, 401, "fixed", evidence="pushed", commit_sha="b" * 40
        )
        spec = set_repair_member_outcome(
            spec, 402, "dropped", reason="judgement", card_id=dropped
        )
        spec = set_repair_member_outcome(
            spec, 403, "skipped", reason="already merged as c"
        )
        self.db.update_item(db_item.id, expected_version=db_item.version, spec=spec, actor="test")
        self.db.transition_item(
            item.id, to_stage=Stage.AUTHORING, to_status=ItemStatus.QUEUED
        )
        self.db.transition_item(
            item.id, to_stage=Stage.VERIFYING, to_status=ItemStatus.QUEUED
        )
        self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        cfg = mock.Mock()
        cfg.app.github.gh_binary = "gh"
        cfg.app.paths.repo_dir = Path(self._td.name)
        views = {401: _view(401, "b" * 40), 403: _view(403, "c" * 40, state="MERGED")}
        with mock.patch(
            "autofactory.pipeline.merge._gh_json",
            side_effect=lambda gh, args, cwd: views[int(args[2])],
        ):
            result = support_mod._apply_verifying(
                self.db,
                self.db.get_item(item.id),
                {
                    "verdict": "pass",
                    "checks": [{"name": "batch", "result": "pass", "evidence": "all members"}],
                    "reason": "fixed, dropped and skipped",
                },
                None,
                actor="test",
                cfg=cfg,
            )
        self.assertTrue(result.ok, result.error)
        done = self.db.get_item(item.id)
        self.assertEqual(
            (done.stage, done.status), (Stage.VERIFYING, ItemStatus.AWAITING_MERGE)
        )
        self.assertEqual(done.shipped_at, "")
        members = {m["pr_number"]: m for m in repair_batch_members(done)}
        self.assertEqual(
            {n: m["outcome"] for n, m in members.items()},
            {401: "fixed", 402: "dropped", 403: "skipped"},
        )

    def test_disabled_keeps_the_per_pr_cards(self) -> None:
        policy = RepairBatchConfig(enabled=False)
        for number in (501, 502, 503):
            self._repair(number, reason="CI is not green: failed: pr-body", batch=policy)
        ids = [card.id for card in self._cards()]
        self.assertEqual(
            ids, ["item-merge-fix-pr-501", "item-merge-fix-pr-502", "item-merge-fix-pr-503"]
        )
        for card in self._cards():
            self.assertFalse(repair_batch_members(card))

    def test_batch_size_cap_is_respected(self) -> None:
        policy = RepairBatchConfig(batch_size=2)
        for number in (601, 602, 603, 604, 605):
            self._repair(number, reason="CI is not green: failed: pr-body", batch=policy)
        cards = self._cards()
        self.assertEqual(len(cards), 3)
        sizes = sorted(
            [len(repair_batch_members(card)) or 1 for card in cards]
        )
        self.assertEqual(sizes, [1, 2, 2])

    def test_batch_effectiveness_names_a_short_member(self) -> None:
        self._repair(701, reason="CI is not green: failed: pr-body")
        self._repair(702, reason="CI is not green: failed: pr-body")
        card = self.db.get_item("item-merge-fix-pr-701")
        spec = set_repair_member_outcome(card.spec, 701, "fixed", evidence="pushed")
        spec = set_repair_member_outcome(spec, 702, "fixed", evidence="pushed")
        self.db.update_item(card.id, expected_version=card.version, spec=spec, actor="test")
        card = self.db.get_item(card.id)
        ok, reason, evidence = repair_batch_effectiveness(
            card, None, prober=lambda number: _view(number, "a" * 40)
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "repair_batch_member_head_unchanged")
        self.assertEqual(evidence["members"][0]["pr_number"], 701)


if __name__ == "__main__":
    unittest.main()
