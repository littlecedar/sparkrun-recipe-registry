"""The pull-request record: publish, state, and orphan adoption.

The record is bookkeeping: a publish writes it, the reconcile pass follows
every open view's state, and a factory branch with no owning item is adopted
into a done card so no PR is permanently unowned. Nothing here calls gh.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.scheduler import reconcile_open_pull_requests

REPO = "example/repo"


def _view(number: int, branch: str, **overrides):
    view = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": branch,
        "url": f"https://github.com/{REPO}/pull/{number}",
        "headRefOid": "b" * 40,
        "baseRefName": "main",
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "statusCheckRollup": [
            {"name": "gate", "status": "COMPLETED", "conclusion": "SUCCESS"}
        ],
    }
    view.update(overrides)
    return view


def _owner(
    db: FactoryDB,
    pr: int,
    *,
    item_id: str | None = None,
    stage: str = "done",
    status: str = "done",
):
    item_id = item_id or f"owner-{pr}"
    return db.create_item(
        kind="model",
        title=f"Owner of PR #{pr}",
        item_id=item_id,
        track="support",
        stage=stage,
        status=status,
        pr_branch=f"autofactory/{item_id}",
        pr_url=f"https://github.com/{REPO}/pull/{pr}",
        actor="test",
    )


class PullRequestRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _events(self, number: int, event_type: str) -> list:
        return self.db.list_recent_events(
            entity_type="pr", entity_id=str(number), event_type=event_type, limit=200
        )

    def _pass(self, *views, **kwargs) -> dict:
        return reconcile_open_pull_requests(
            self.db,
            views=list(views),
            lane_cap=1,
            repo_dir=None,
            **kwargs,
        )

    def test_published_pr_writes_a_record_with_head_and_item(self) -> None:
        owner = _owner(self.db, 21)
        view = _view(21, owner.pr_branch)
        row = self.db.record_published_pr(
            owner.id,
            view["url"],
            branch=owner.pr_branch,
            commit_sha="d" * 40,
            base="main",
        )
        assert row is not None
        self.assertEqual((row["repo"], row["number"]), (REPO, 21))
        self.assertEqual(
            (row["item_id"], row["head_branch"], row["head_sha"], row["base_branch"]),
            (owner.id, owner.pr_branch, "d" * 40, "main"),
        )
        self.assertEqual((row["state"], row["factory"]), ("open", 1))
        self.assertTrue(row["first_seen_at"])

        # A re-publish without an item keeps the resolved owner and moves the head.
        again = self.db.record_published_pr(
            None, view["url"], branch=owner.pr_branch, commit_sha="e" * 40, base="main"
        )
        assert again is not None
        self.assertEqual(again["item_id"], owner.id)
        self.assertEqual(again["head_sha"], "e" * 40)

        # Text that is not a pull-request URL records nothing.
        self.assertIsNone(self.db.record_published_pr(None, "not a pull request"))

    def test_record_state_follows_conflict_green_and_terminal(self) -> None:
        owner = _owner(self.db, 22)
        view = _view(22, owner.pr_branch)
        self.db.record_published_pr(
            owner.id, view["url"], branch=owner.pr_branch, commit_sha="a" * 40
        )

        self._pass(
            dict(view, mergeable="CONFLICTING", mergeStateStatus="DIRTY")
        )
        record = self.db.pull_request(REPO, 22)
        assert record is not None
        self.assertEqual(record["state"], "conflicted")
        # A conflict admits no PR merge ref, so no verdict is claimed for it.
        self.assertEqual(record["gate_verdict"], "")

        self._pass(view)
        record = self.db.pull_request(REPO, 22)
        assert record is not None
        self.assertEqual((record["state"], record["gate_verdict"]), ("green", "green"))

        self._pass(dict(view, state="CLOSED"))
        closed = self.db.pull_request(REPO, 22)
        assert closed is not None
        self.assertEqual(closed["state"], "closed")
        self.assertTrue(closed["terminal_at"])
        terminal_at = closed["terminal_at"]

        # A later open view never resurrects a terminal record.
        self._pass(view)
        sticky = self.db.pull_request(REPO, 22)
        assert sticky is not None
        self.assertEqual((sticky["state"], sticky["terminal_at"]), ("closed", terminal_at))

    def test_orphan_factory_branch_is_adopted_into_a_done_item(self) -> None:
        view = _view(31, "autofactory/orphan-arm")
        report = self._pass(view)
        self.assertEqual(
            [entry["item_id"] for entry in report["adopted"]], ["item-pr-31"]
        )
        self.assertEqual(report["adoption_errors"], [])
        item = self.db.get_item("item-pr-31")
        assert item is not None
        self.assertEqual(
            (item.kind, item.track, item.stage, item.status),
            (ItemKind.MAINTENANCE, Track.SUPPORT, Stage.DONE, ItemStatus.DONE),
        )
        self.assertEqual(item.spec["adopted_pr"]["number"], 31)
        self.assertEqual(item.pr_url, view["url"])
        record = self.db.pull_request(REPO, 31)
        assert record is not None
        self.assertEqual(
            (record["item_id"], record["owner_basis"]), ("item-pr-31", "adopted_branch")
        )
        self.assertEqual(len(self._events(31, "pr.adopted")), 1)

        # Idempotent: the adoption card's pr_url links the PR on the next pass.
        again = self._pass(view)
        self.assertEqual(again["adopted"], [])
        self.assertEqual(again["adoption_errors"], [])
        self.assertEqual(len(self._events(31, "pr.adopted")), 1)
        self.assertIsNotNone(self.db.get_item("item-pr-31"))

    def test_branch_naming_an_existing_item_is_linked_not_duplicated(self) -> None:
        item = self.db.create_item(
            kind="model",
            title="Lane-named item",
            item_id="ling-air",
            track="production",
            stage="fit_assessment",
            status="queued",
            actor="test",
        )
        self.assertEqual((item.pr_url, item.pr_branch), ("", ""))
        view = _view(32, "autofactory/ling-air")
        report = self._pass(view)
        self.assertEqual(
            [entry["item_id"] for entry in report["adopted"]], ["ling-air"]
        )
        self.assertTrue(report["adopted"][0]["linked"])
        linked = self.db.get_item("ling-air")
        assert linked is not None
        self.assertEqual(
            (linked.pr_url, linked.pr_branch), (view["url"], "autofactory/ling-air")
        )
        self.assertIsNone(self.db.get_item("item-pr-32"))
        record = self.db.pull_request(REPO, 32)
        assert record is not None
        self.assertEqual((record["item_id"], record["owner_basis"]), ("ling-air", "branch_id"))

    def test_foreign_branch_is_recorded_and_never_adopted(self) -> None:
        view = _view(33, "agent/perf-evidence")
        report = self._pass(view)
        self.assertEqual(report["adopted"], [])
        self.assertEqual(report["adoption_errors"], [])
        self.assertIsNone(self.db.get_item("item-pr-33"))
        record = self.db.pull_request(REPO, 33)
        assert record is not None
        self.assertEqual((record["factory"], record["item_id"]), (0, None))
        self.assertEqual(record["state"], "green")
        self.assertEqual(len(self._events(33, "pr.adopted")), 0)

    def test_superseded_orphan_is_closed_not_adopted(self) -> None:
        view = _view(34, "autofactory/superseded-arm")
        closable = {
            34: {
                "reason": "head already contained in main",
                "comment": "Superseded: head is already contained in `main`.",
                "merged_by": 0,
                "repo": REPO,
            }
        }
        with mock.patch(
            "autofactory.scheduler._superseded_open_prs",
            return_value=(closable, []),
        ), mock.patch("autofactory.scheduler._close_pull_request") as closed:
            report = self._pass(view)
        closed.assert_called_once()
        self.assertEqual(report["adopted"], [])
        self.assertIsNone(self.db.get_item("item-pr-34"))
        self.assertEqual(len(self._events(34, "pr.adopted")), 0)
        record = self.db.pull_request(REPO, 34)
        assert record is not None
        self.assertEqual(record["state"], "closed")
        self.assertIn("head already contained", record["closed_reason"])
        self.assertTrue(record["terminal_at"])

    def test_adoption_failure_is_an_error_not_a_skip(self) -> None:
        view = _view(35, "autofactory/broken-arm")
        with mock.patch.object(
            FactoryDB, "create_item", side_effect=RuntimeError("card store is full")
        ):
            report = self._pass(view)
        self.assertEqual(report["adopted"], [])
        self.assertEqual(len(report["adoption_errors"]), 1)
        self.assertIn("PR #35 adoption", report["adoption_errors"][0])
        self.assertIn("card store is full", report["adoption_errors"][0])
        self.assertIn(report["adoption_errors"][0], report["errors"])
        self.assertIsNone(self.db.get_item("item-pr-35"))


if __name__ == "__main__":
    unittest.main()
