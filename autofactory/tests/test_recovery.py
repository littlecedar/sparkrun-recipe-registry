"""Audit and explicit recovery of PRs closed by a merge-wait clock."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.models import ItemStatus, Stage
from autofactory.recovery import audit_closed_merges, recover_closed_pr
from tests.test_workspace import _git, _init_bare_and_source


def _init_repo(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    return _init_bare_and_source(root)


def _owner(db: FactoryDB, pr: int, *, branch: str = ""):
    return db.create_item(
        kind="maintenance",
        title=f"Owner of PR #{pr}",
        item_id=f"owner-{pr}",
        track="support",
        stage="done",
        status="done",
        pr_branch=branch or f"autofactory/owner-{pr}",
        pr_url=f"https://github.com/example/repo/pull/{pr}",
        actor="test",
    )


def _closed_pr(db: FactoryDB, pr: int, owner, *, head: str = "") -> None:
    db.upsert_pull_request_state(
        "example/repo",
        pr,
        state="closed",
        head_branch=f"autofactory/owner-{pr}",
        head_sha=head or "a" * 40,
        item_id=owner.id,
    )


def _clock_event(
    db: FactoryDB,
    pr: int,
    owner,
    *,
    reason: str = "local gate is red",
    conditions: list | None = None,
    verified: bool = False,
    blocker: dict | None = None,
) -> None:
    payload = {
        "pr_number": pr,
        "owner_item_id": owner.id,
        "merge_item_id": f"item-merge-pr-{pr}",
        "conditions": conditions or ["wait_deadline"],
        "blocked_reason": reason,
        "verified_conflict": verified,
        "paths": [],
    }
    if blocker is not None:
        payload["blocker"] = blocker
    db.append_event("pr", str(pr), "pr.conflict_verdict", actor="test", payload=payload)


class RecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _recover_ok(self, pr: int, state_dir: Path | None = None):
        opened: list[tuple[str, int, str]] = []

        def open_pr(branch: str, clone: Path, number: int, body: str):
            opened.append((branch, number, body))
            return f"https://github.com/example/repo/pull/{number + 90}", ""

        result = recover_closed_pr(
            self.db,
            pr,
            repo_dir=self.bare,
            state_dir=state_dir,
            base_branch="main",
            remote="origin",
            gh_bin="gh",
            actor="test",
            gate=lambda _tree: (True, "gate ok"),
            open_pr=open_pr,
        )
        return result, opened

    def test_audit_finds_clock_closures_but_not_verified_conflict_or_merged(self) -> None:
        owner1 = _owner(self.db, 1)
        _closed_pr(self.db, 1, owner1)
        _clock_event(self.db, 1, owner1, reason="local gate is red")
        owner2 = _owner(self.db, 2)
        _closed_pr(self.db, 2, owner2)
        _clock_event(
            self.db,
            2,
            owner2,
            reason="rebase conflicted; paths: recipes/x.yaml",
            conditions=["C3_retry_bound_head_unchanged"],
            verified=True,
            blocker={
                "class": "conflict",
                "source": "rebase",
                "reason": "rebase conflicted",
                "paths": ["recipes/x.yaml"],
            },
        )
        owner3 = _owner(self.db, 3)
        self.db.upsert_pull_request_state(
            "example/repo",
            3,
            state="merged",
            head_branch=owner3.pr_branch,
            head_sha="a" * 40,
            item_id=owner3.id,
        )
        _clock_event(self.db, 3, owner3, reason="No space left on device")
        before_items = {item.id: item for item in self.db.list_items()}
        report = audit_closed_merges(self.db)
        self.assertTrue(report["read_only"])
        numbers = {row["pr_number"]: row for row in report["records"]}
        self.assertNotIn(2, numbers)
        self.assertIn(1, numbers)
        self.assertEqual(numbers[1]["blocker_class"], "code_red")
        self.assertTrue(numbers[1]["closed_unlanded"])
        self.assertTrue(numbers[1]["needs_recovery"])
        self.assertFalse(numbers[1]["recoverable"])
        self.assertTrue(numbers[3]["merged"])
        self.assertFalse(numbers[3]["needs_recovery"])
        after_items = {item.id: item for item in self.db.list_items()}
        self.assertEqual(
            {k: v.status for k, v in before_items.items()},
            {k: v.status for k, v in after_items.items()},
        )

    def test_recover_from_refs_pull_head_links_owner_and_merges_job(self) -> None:
        self.bare, src = _init_repo(self.root / "ref")
        _git(src, "checkout", "-b", "old-pr-branch")
        (src / "old.txt").write_text("old work\n", encoding="utf-8")
        _git(src, "add", "old.txt")
        _git(
            src,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "old pr work",
        )
        old_sha = _git(src, "rev-parse", "HEAD")
        _git(src, "push", "-u", "origin", "old-pr-branch")
        _git(self.bare, "update-ref", "refs/pull/7/head", old_sha)
        _git(src, "checkout", "main")
        (src / "main.txt").write_text("new main\n", encoding="utf-8")
        _git(src, "add", "main.txt")
        _git(
            src,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "main advances",
        )
        _git(src, "push", "origin", "main")
        owner = _owner(self.db, 7, branch="old-pr-branch")
        _closed_pr(self.db, 7, owner, head=old_sha)
        _clock_event(self.db, 7, owner, reason="local gate is red")
        result, opened = self._recover_ok(7)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["source"], "refs/pull/head")
        self.assertEqual(result["new_pr_number"], 97)
        self.assertEqual(len(opened), 1)
        branch, number, body = opened[0]
        self.assertEqual(number, 7)
        self.assertIn("Recovered from closed PR #7", body)
        self.assertIn(result["head_sha"][:12], body)
        self.assertEqual(
            _git(self.bare, "rev-parse", f"refs/heads/{branch}"),
            result["head_sha"],
        )
        updated = self.db.get_item(owner.id)
        assert updated is not None
        self.assertIs(updated.status, ItemStatus.AWAITING_MERGE)
        self.assertEqual(updated.spec["landing"]["state"], "awaiting_merge")
        self.assertEqual(updated.spec["landing"]["pr_number"], 97)
        self.assertEqual(updated.spec["landing"]["recovered_from_pr"], 7)
        job = self.db.get_item("item-merge-pr-97")
        self.assertIsNotNone(job)
        self.assertEqual(job.spec["merge"]["source_item_id"], owner.id)
        events = self.db.list_recent_events(
            entity_type="pr",
            entity_id="7",
            event_type="pr.recovered_from_closed",
            limit=10,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["new_pr_number"], 97)

    def test_recover_from_verified_bundle_fallback(self) -> None:
        self.bare, src = _init_repo(self.root / "bundle")
        _git(src, "checkout", "-b", "old-bundle-branch")
        (src / "old.txt").write_text("bundle work\n", encoding="utf-8")
        _git(src, "add", "old.txt")
        _git(
            src,
            "-c", "user.name=t", "-c", "user.email=t@local",
            "commit", "-m", "old bundle work",
        )
        old_sha = _git(src, "rev-parse", "HEAD")
        _git(src, "push", "-u", "origin", "old-bundle-branch")
        state = self.root / "state-bundle"
        folder = state / "removed-branches"
        folder.mkdir(parents=True)
        bundle = folder / f"8-old-bundle-branch-{old_sha[:12]}.bundle"
        subprocess.run(
            [
                "git", "--git-dir", str(self.bare), "bundle", "create",
                str(bundle), "refs/heads/old-bundle-branch",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        (folder / "manifest.jsonl").write_text(
            json.dumps(
                {
                    "number": 8,
                    "branch": "old-bundle-branch",
                    "head": old_sha,
                    "bundle_path": str(bundle),
                    "reason": "pr_terminal",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        owner = _owner(self.db, 8, branch="old-bundle-branch")
        _closed_pr(self.db, 8, owner, head=old_sha)
        _clock_event(self.db, 8, owner, reason="No space left on device")
        result, opened = self._recover_ok(8, state_dir=state)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["source"].startswith("bundle:"))
        self.assertEqual(result["new_pr_number"], 98)
        self.assertEqual(len(opened), 1)
        updated = self.db.get_item(owner.id)
        assert updated is not None
        self.assertIs(updated.status, ItemStatus.AWAITING_MERGE)

    def test_unrecoverable_leaves_state_unlanded_and_merged_is_untouched(self) -> None:
        bare, _src = _init_repo(self.root / "missing")
        self.bare = bare
        owner = _owner(self.db, 9)
        _closed_pr(self.db, 9, owner)
        _clock_event(self.db, 9, owner, reason="local gate is red")
        result = recover_closed_pr(
            self.db,
            9,
            repo_dir=bare,
            state_dir=None,
            gate=lambda _tree: (True, "ok"),
            open_pr=lambda *args: self.fail("must not open a PR"),
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["blocker"], "commits_unavailable")
        unchanged = self.db.get_item(owner.id)
        assert unchanged is not None
        self.assertIs(unchanged.status, ItemStatus.DONE)
        self.assertNotIn("landing", unchanged.spec or {})
        merged_owner = _owner(self.db, 10)
        self.db.upsert_pull_request_state(
            "example/repo",
            10,
            state="merged",
            head_branch=merged_owner.pr_branch,
            head_sha="a" * 40,
            item_id=merged_owner.id,
        )
        _clock_event(self.db, 10, merged_owner, reason="local gate is red")
        merged = recover_closed_pr(
            self.db,
            10,
            repo_dir=bare,
            state_dir=None,
            gate=lambda _tree: (True, "ok"),
            open_pr=lambda *args: self.fail("must not open a PR"),
        )
        self.assertEqual(merged["action"], "already_merged")
        self.assertIs(self.db.get_item(merged_owner.id).status, ItemStatus.DONE)


if __name__ == "__main__":
    unittest.main()
