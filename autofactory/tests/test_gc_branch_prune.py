"""Branch reclamation: a branch dies only with a terminal PR or with no PR.

The safety rule is the whole point: never ``main``, never an OPEN PR's branch,
never one a live item claims, and never the gc digest branch while its digest
is open. ``dry_run`` lists candidates and deletes nothing.
"""

from __future__ import annotations

from pathlib import Path
import os
import subprocess
import tempfile
import time
import unittest

from autofactory.db import FactoryDB
from autofactory.gc import GcStore, prune_terminal_branches

REPO = "example/repo"
GRACE = 86400.0
OLD_DATE = "2026-12-01T00:00:00Z"


def _git(
    cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True
) -> str:
    merged = dict(os.environ)
    merged.update(env or {})
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=merged, check=check
    )
    return proc.stdout.strip()


def _init_bare_and_source(root: Path) -> tuple[Path, Path]:
    bare = root / "origin.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-b", "main")
    src = root / "source"
    _git(root, "clone", str(bare), str(src))
    (src / "README.md").write_text("# Registry\n", encoding="utf-8")
    _git(src, "add", ".")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Initial commit")
    _git(src, "push", "-u", "origin", "main")
    return bare, src


class BranchPruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.bare, self.src = _init_bare_and_source(self.root)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.store = GcStore(self.root / "gc-sweep.json")
        self.other = self.root / "other"
        _git(self.root, "clone", str(self.bare), str(self.other))

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _branch(self, name: str, *, date: str = OLD_DATE) -> str:
        """Push one commit dated ``date`` to ``name``; returns the tip sha."""
        _git(self.other, "checkout", "-B", name, "origin/main")
        path = self.other / f"{name.replace('/', '-')}.txt"
        path.write_text("x\n", encoding="utf-8")
        _git(self.other, "add", ".")
        _git(
            self.other,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@local",
            "commit",
            "-m",
            f"Add {name}",
            env={"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date},
        )
        _git(self.other, "push", "origin", f"{name}:{name}")
        return _git(self.bare, "rev-parse", f"refs/heads/{name}")

    def _record(self, number: int, branch: str, *, state: str = "open", terminal_at: str = ""):
        row = self.db.record_published_pr(
            None, f"https://github.com/{REPO}/pull/{number}", branch=branch
        )
        assert row is not None
        if state in {"merged", "closed"}:
            self.db.close_pull_request(REPO, number, state=state, reason="test")
            if terminal_at:
                self.db._conn().execute(
                    "UPDATE pull_requests SET terminal_at = ? WHERE repo = ? AND number = ?",
                    (terminal_at, REPO, number),
                )
        elif state != "open":
            self.db.upsert_pull_request_state(REPO, number, state=state)

    def _prune(self, *, dry_run: bool = False) -> dict:
        return prune_terminal_branches(
            self.db,
            store=self.store,
            repo_dir=self.src,
            remote="origin",
            base_branch="main",
            grace_s=GRACE,
            now=time.time(),
            dry_run=dry_run,
            actor="gc-sweep",
        )

    def _ref(self, branch: str) -> str:
        return (
            _git(
                self.bare,
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
                check=False,
            )
            or ""
        )

    def test_terminal_pr_branch_is_pruned_after_the_grace(self) -> None:
        tip = self._branch("autofactory/old-arm")
        self._record(90, "autofactory/old-arm", state="merged", terminal_at="2026-12-01T00:00:00Z")
        report = self._prune()
        self.assertEqual(
            [(row["branch"], row["reason"]) for row in report["pruned"]],
            [("autofactory/old-arm", "pr_terminal")],
        )
        self.assertEqual(self._ref("autofactory/old-arm"), "")
        self.assertEqual(report["preserved"], [])
        self.assertFalse((self.root / "removed-branches").exists())
        events = self.db.list_recent_events(
            entity_type="pr", entity_id="90", event_type="pr.branch_pruned", limit=10
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["branch"], "autofactory/old-arm")
        self.assertEqual(events[0].payload["reason"], "pr_terminal")
        self.assertTrue(tip)

    def test_open_pr_branch_is_never_pruned(self) -> None:
        self._branch("autofactory/live-arm")
        self._record(91, "autofactory/live-arm", state="green")
        report = self._prune()
        self.assertEqual(report["pruned"], [])
        self.assertIn(
            {"branch": "autofactory/live-arm", "reason": "open_pr"}, report["kept"]
        )
        self.assertNotEqual(self._ref("autofactory/live-arm"), "")

    def test_branch_claimed_by_a_live_item_is_kept(self) -> None:
        self._branch("autofactory/claimed-arm")
        self._record(92, "autofactory/claimed-arm", state="merged", terminal_at="2026-12-01T00:00:00Z")
        self.db.create_item(
            kind="model",
            title="Authoring card on the branch",
            item_id="claimed",
            track="support",
            stage="authoring",
            status="queued",
            pr_branch="autofactory/claimed-arm",
            actor="test",
        )
        report = self._prune()
        self.assertEqual(report["pruned"], [])
        self.assertIn(
            {"branch": "autofactory/claimed-arm", "reason": "item_claims_branch"},
            report["kept"],
        )
        self.assertNotEqual(self._ref("autofactory/claimed-arm"), "")

    def test_no_pr_branch_is_pruned(self) -> None:
        self._branch("autofactory/branch-only")
        report = self._prune()
        self.assertEqual(
            [(row["branch"], row["reason"]) for row in report["pruned"]],
            [("autofactory/branch-only", "no_pr")],
        )
        self.assertEqual(self._ref("autofactory/branch-only"), "")
        events = self.db.list_recent_events(
            entity_type="branch",
            entity_id="autofactory/branch-only",
            event_type="pr.branch_pruned",
            limit=10,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "no_pr")

    def test_gc_digest_branch_is_kept_while_the_digest_is_open(self) -> None:
        self._branch("autofactory/gc-receipts")
        self.store.write({"open_digest": {"pr_url": "https://github.com/example/repo/pull/93"}})
        report = self._prune()
        self.assertEqual(report["pruned"], [])
        self.assertIn(
            {"branch": "autofactory/gc-receipts", "reason": "digest_open"},
            report["kept"],
        )
        self.assertNotEqual(self._ref("autofactory/gc-receipts"), "")

    def test_dry_run_deletes_nothing_and_lists_the_candidates(self) -> None:
        self._branch("autofactory/old-arm")
        self._record(94, "autofactory/old-arm", state="closed", terminal_at="2026-12-01T00:00:00Z")
        self._branch("autofactory/branch-only")
        report = self._prune(dry_run=True)
        self.assertEqual(
            sorted((row["branch"], row["reason"]) for row in report["pruned"]),
            [("autofactory/branch-only", "no_pr"), ("autofactory/old-arm", "pr_terminal")],
        )
        self.assertTrue(all(row.get("dry_run") for row in report["pruned"]))
        self.assertNotEqual(self._ref("autofactory/old-arm"), "")
        self.assertNotEqual(self._ref("autofactory/branch-only"), "")
        self.assertNotIn(
            "main", [row["branch"] for row in report["pruned"] + report["kept"]]
        )
        self.assertFalse((self.root / "removed-branches").exists())

    def test_closed_unmerged_branch_is_bundled_and_verified_before_delete(self) -> None:
        tip = self._branch("autofactory/closed-arm")
        self._record(
            95,
            "autofactory/closed-arm",
            state="closed",
            terminal_at="2026-12-01T00:00:00Z",
        )
        report = self._prune()
        self.assertEqual(
            [(row["branch"], row["reason"]) for row in report["pruned"]],
            [("autofactory/closed-arm", "pr_terminal")],
        )
        self.assertEqual(self._ref("autofactory/closed-arm"), "")
        self.assertEqual(len(report["preserved"]), 1)
        entry = report["preserved"][0]
        self.assertEqual(entry["number"], 95)
        self.assertEqual(entry["branch"], "autofactory/closed-arm")
        self.assertEqual(entry["head"], tip)
        bundle = Path(entry["bundle_path"])
        self.assertTrue(bundle.is_file())
        verified = subprocess.run(
            ["git", "-C", str(self.other), "bundle", "verify", str(bundle)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)
        manifest = (self.root / "removed-branches" / "manifest.jsonl").read_text(
            encoding="utf-8"
        )
        self.assertIn("autofactory/closed-arm", manifest)
        self.assertIn(str(bundle), manifest)
        events = self.db.list_recent_events(
            entity_type="pr",
            entity_id="95",
            event_type="pr.branch_preserved",
            limit=10,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["bundle_path"], str(bundle))
        pruned = self.db.list_recent_events(
            entity_type="pr", entity_id="95", event_type="pr.branch_pruned", limit=10
        )
        self.assertEqual(pruned[0].payload["bundle_path"], str(bundle))

    def test_awaiting_merge_branch_is_kept_even_when_pr_record_is_terminal(self) -> None:
        self._branch("autofactory/awaiting-arm")
        self._record(
            96,
            "autofactory/awaiting-arm",
            state="closed",
            terminal_at="2026-12-01T00:00:00Z",
        )
        self.db.create_item(
            kind="model",
            title="Awaiting merge arm",
            item_id="awaiting-owner",
            track="production",
            stage="inclusion_assessment",
            status="awaiting_merge",
            pr_branch="autofactory/awaiting-arm",
            actor="test",
        )
        report = self._prune()
        self.assertEqual(report["pruned"], [])
        self.assertIn(
            {"branch": "autofactory/awaiting-arm", "reason": "item_claims_branch"},
            report["kept"],
        )
        self.assertNotEqual(self._ref("autofactory/awaiting-arm"), "")
        self.assertFalse((self.root / "removed-branches").exists())


if __name__ == "__main__":
    unittest.main()
