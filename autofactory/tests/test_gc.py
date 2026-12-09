"""``gc-sweep``: dismissal, digest-before-delete, and every guard that must fail loudly.

Each test here is one control from the approved GC plan. The mutation that kills
each control is named in the test's docstring and was run against this tree; a
control without a killed mutation proves nothing about the guard it claims.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from autofactory import gc
from autofactory.api import FactoryAPI
from autofactory.config import GcConfig
from autofactory.db import FactoryDB
from autofactory.gc import GcStore, run_gc_sweep
from autofactory.models import GateType, ItemStatus, Stage, Track, utc_now_iso
from autofactory.scheduled import HandlerResult, ScheduledContext, ScheduledTaskRunner

NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)


def _iso(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env, check=False
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout


class GcTestCase(unittest.TestCase):
    """One file DB, one real local git origin, one fake ``gh``."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.receipts_root = self.state / "receipts"
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.repo = self._make_repo()
        self.gh = self._make_gh()

    # ---- fixtures ----

    def _make_repo(self) -> Path:
        origin = self.root / "origin.git"
        _git(self.root, "init", "--bare", str(origin))
        work = self.root / "work"
        _git(self.root, "init", "-b", "main", str(work))
        (work / "README.md").write_text("# fixture\n", encoding="utf-8")
        (work / "recipes" / "explore").mkdir(parents=True)
        (work / "recipes" / "explore" / "README.md").write_text("# explore\n", encoding="utf-8")
        _git(work, "add", ".")
        _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "fixture")
        _git(work, "remote", "add", "origin", str(origin))
        _git(work, "push", "-u", "origin", "main")
        return work

    def _make_gh(self) -> Path:
        self.pr_state = self.root / "pr-state.json"
        path = self.root / "gh"
        path.write_text(
            "#!/bin/sh\n"
            'case "$1 $2" in\n'
            '  "pr view") [ -f "' + str(self.pr_state) + '" ] && '
            'cat "' + str(self.pr_state) + '" && exit 0; exit 1 ;;\n'
            '  "pr create") echo "https://example.test/pr/1"; exit 0 ;;\n'
            '  "pr edit") exit 0 ;;\n'
            "esac\n"
            "exit 1\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def _set_pr(self, state: str, *, url: str = "https://example.test/pr/1") -> None:
        self.pr_state.write_text(
            json.dumps({"state": state, "url": url, "mergedAt": "", "closedAt": ""}),
            encoding="utf-8",
        )

    def _commit(self, rel: str, text: str) -> None:
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _git(self.repo, "add", rel)
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", f"add {rel}")
        _git(self.repo, "push", "origin", "main")

    def _age(self, item_id: str, seconds: float) -> None:
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?", (_iso(seconds), item_id)
        )
        self.db._conn().commit()

    def _item(
        self,
        *,
        stage: Stage = Stage.RETIRED,
        status: ItemStatus = ItemStatus.RETIRED,
        track: Track = Track.PRODUCTION,
        lane: str = "explore",
        recipe: str = "recipes/explore/arm.yaml",
        pr_url: str = "",
        spec: dict | None = None,
    ):
        return self.db.create_item(
            kind="model",
            title="gc fixture arm",
            track=track,
            stage=stage,
            status=status,
            target_lane=lane,
            recipe_path=recipe,
            pr_url=pr_url,
            spec=spec or {},
        )

    def _run(self, item_id: str, *, finished: bool = True) -> str:
        run = self.db.create_stage_run(
            item_id=item_id, stage=Stage.PERFORMANCE_ASSESSMENT, attempt=1,
            runner_kind="ssh_exec",
        )
        if finished:
            self.db.finish_stage_run(run.id, status="succeeded")
        return run.id

    def _receipt(self, item_id: str, *, run_id: str | None = None, dir_name: str = "run-1"):
        directory = self.receipts_root / item_id / dir_name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "receipt.json").write_text("{}", encoding="utf-8")
        return self.db.create_receipt(
            item_id=item_id,
            recipe_path="recipes/explore/arm.yaml",
            hosts=["node-30"],
            boot_verdict="ok",
            receipt_dir=str(directory),
            stage_run_id=run_id,
            measured=True,
            ttr_s=12.3,
            throughput={"decode_tok_s": 41.2},
        )

    def _open_digest(self, path: str, line: str, receipt_id: str, *, state: str = "MERGED") -> None:
        self._set_pr(state)
        digest = {
            "branch": gc.DIGEST_BRANCH,
            "base": "main",
            "remote": "origin",
            "created_at": utc_now_iso(),
            "files": {path: [{"receipt_id": receipt_id, "line": line, "sha256": gc._sha256(line)}]},
            "receipts": [receipt_id],
            "pr_url": "https://example.test/pr/1",
        }
        store = GcStore(self.state / gc.GC_STORE_FILE_NAME)
        doc = store.read()
        doc["open_digest"] = digest
        store.write(doc)

    def _sweep(self, *, dry_run: bool | None = False, cfg: GcConfig | None = None, now: float | None = None):
        return gc.sweep(
            self.db,
            state_dir=self.state,
            repo_dir=self.repo,
            receipts_root=self.receipts_root,
            gh_bin=str(self.gh),
            cfg=cfg or GcConfig(),
            dry_run=dry_run,
            clock=lambda: (NOW.timestamp() if now is None else now),
        )


class CitationGuardTests(GcTestCase):
    """Control 1: a cited receipt is never purged; the uncited control is."""

    def test_cited_receipt_is_kept_and_uncited_control_is_purged(self) -> None:
        """Mutation: drop ``citations.cites(...)`` from ``receipt_candidates`` -> this fails."""
        item = self._item()
        self._age(item.id, 25 * 3600)
        run_id = self._run(item.id)
        receipt = self._receipt(item.id, run_id=run_id)
        line = gc.receipt_line(receipt, self.db.get_item(item.id))
        self._commit("attic/explore/RECEIPTS.md", "# explore receipt digest\n\n## Arm\n\n" + line + "\n")
        self._commit("docs/CITE.md", f"Measured in `{receipt.id}` on .30.\n")
        self._open_digest("attic/explore/RECEIPTS.md", line, receipt.id)

        report = self._sweep()

        self.assertEqual(report["receipts"]["purged"], [])
        self.assertIsNotNone(self.db.get_receipt(receipt.id))
        self.assertTrue((self.receipts_root / item.id / "run-1").is_dir())
        self.assertTrue(any("cited" in r["reason"] for r in report["receipts"]["refused"]))
        self.assertTrue(
            self.db.list_recent_events(entity_type="gc", event_type="gc.refused")
        )

        # Control: remove the citation and the same fixture is purged.
        (self.repo / "docs/CITE.md").unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "drop cite")
        _git(self.repo, "push", "origin", "main")
        report = self._sweep()
        self.assertEqual(report["receipts"]["purged"], [receipt.id])
        self.assertIsNone(self.db.get_receipt(receipt.id))


class DigestBeforeDeleteTests(GcTestCase):
    """Control 2: no deletion before the merged bytes verify."""

    def test_open_digest_pr_deletes_nothing(self) -> None:
        """Mutation: accept any PR state -> the row disappears here."""
        item = self._item()
        self._age(item.id, 25 * 3600)
        receipt = self._receipt(item.id)
        line = gc.receipt_line(receipt, self.db.get_item(item.id))
        self._commit("attic/explore/RECEIPTS.md", "# explore receipt digest\n\n## Arm\n\n" + line + "\n")
        self._open_digest("attic/explore/RECEIPTS.md", line, receipt.id, state="OPEN")

        report = self._sweep()

        self.assertIsNotNone(self.db.get_receipt(receipt.id))
        self.assertTrue((self.receipts_root / item.id / "run-1").is_dir())
        self.assertEqual(report["pending_merges"][0]["state"], "OPEN")
        self.assertEqual(report["receipts"]["purged"], [])

    def test_merged_digest_with_the_expected_line_purges_row_and_dir(self) -> None:
        item = self._item()
        self._age(item.id, 25 * 3600)
        receipt = self._receipt(item.id)
        line = gc.receipt_line(receipt, self.db.get_item(item.id))
        self._commit("attic/explore/RECEIPTS.md", "# explore receipt digest\n\n## Arm\n\n" + line + "\n")
        self._open_digest("attic/explore/RECEIPTS.md", line, receipt.id)

        report = self._sweep()

        self.assertEqual(report["receipts"]["purged"], [receipt.id])
        self.assertIsNone(self.db.get_receipt(receipt.id))
        self.assertFalse((self.receipts_root / item.id).exists())
        self.assertIsNone(GcStore(self.state / gc.GC_STORE_FILE_NAME).open_digest())
        self.assertTrue(
            self.db.list_recent_events(entity_type="receipt", event_type="gc.receipt_purged")
        )

    def test_a_stripped_digest_line_refuses_with_zero_deletions(self) -> None:
        """Mutation: verify only the receipt id, not the line+sha256 -> the row goes."""
        item = self._item()
        self._age(item.id, 25 * 3600)
        receipt = self._receipt(item.id)
        line = gc.receipt_line(receipt, self.db.get_item(item.id))
        self._commit("attic/explore/RECEIPTS.md", "# explore receipt digest\n\n## Arm\n\n")
        self._open_digest("attic/explore/RECEIPTS.md", line, receipt.id)

        report = self._sweep()

        self.assertEqual(report["receipts"]["purged"], [])
        self.assertIsNotNone(self.db.get_receipt(receipt.id))
        self.assertTrue((self.receipts_root / item.id / "run-1").is_dir())
        refused = self.db.list_recent_events(entity_type="gc", event_type="gc.refused")
        self.assertIn("not in attic/explore/RECEIPTS.md", refused[-1].payload["reason"])


class PrTerminalGuardTests(GcTestCase):
    """Control 3: an OPEN PR blocks dismissal; a non-terminal item is never dismissed."""

    def test_pr_open_blocks_dismissal_even_past_the_window(self) -> None:
        """Mutation: drop the ``pr_state`` test -> the card is dismissed at 4 h."""
        item = self._item(
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            pr_url="https://example.test/pr/9",
            spec={"pr_state": "OPEN", "pr_merged_at": _iso(4 * 3600)},
        )
        candidates = gc.card_candidates(self.db, now=NOW.timestamp(), cfg=GcConfig())
        self.assertFalse(candidates[0].due)
        self.assertIn("PR state OPEN", candidates[0].reason)
        with self.assertRaises(Exception):
            self.db.dismiss_item(item.id)
        self.assertEqual(self.db.get_item(item.id).dismissed_at, "")

    def test_closed_pr_on_a_non_terminal_item_is_never_dismissed(self) -> None:
        item = self._item(
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            pr_url="https://example.test/pr/9",
            spec={"pr_state": "CLOSED", "pr_closed_at": _iso(4 * 3600)},
        )
        with self.assertRaises(Exception):
            self.db.dismiss_item(item.id)
        self.assertEqual(self.db.get_item(item.id).dismissed_at, "")


class ShippedRetentionTests(GcTestCase):
    """Control 4: a still-shipped arm keeps its receipts; moving it out flips that."""

    def test_shipped_arm_keeps_receipts_until_the_recipe_leaves_the_tree(self) -> None:
        """Mutation: drop ``_arm_still_shipped`` -> the 30-day receipt is purged."""
        self._commit("recipes/explore/arm.yaml", "name: arm\n")
        item = self._item(recipe="recipes/explore/arm.yaml")
        self._age(item.id, 30 * 86400)
        receipt = self._receipt(item.id)
        line = gc.receipt_line(receipt, self.db.get_item(item.id))
        self._commit("attic/explore/RECEIPTS.md", "# explore receipt digest\n\n## Arm\n\n" + line + "\n")
        self._open_digest("attic/explore/RECEIPTS.md", line, receipt.id)

        report = self._sweep()
        self.assertIsNotNone(self.db.get_receipt(receipt.id))
        self.assertTrue(any("still ships" in r["reason"] for r in report["receipts"]["refused"]))

        # Control: the arm is retired into the attic, so shipped-ness (the tree) flips.
        (self.repo / "recipes/explore/arm.yaml").unlink()
        (self.repo / "attic/explore/arms").mkdir(parents=True, exist_ok=True)
        (self.repo / "attic/explore/arms/arm.yaml").write_text("name: arm\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "retire arm")
        _git(self.repo, "push", "origin", "main")
        report = self._sweep()
        self.assertEqual(report["receipts"]["purged"], [receipt.id])


class LiveWorkGuardTests(GcTestCase):
    """Control 5: an unfinished run or an unresolved gate blocks both levers."""

    def test_unfinished_stage_run_blocks_dismissal_and_purge(self) -> None:
        """Mutation: drop ``_unfinished_runs`` from either candidate list -> this fails."""
        done = self._item(stage=Stage.DONE, status=ItemStatus.DONE)
        self.db._conn().execute(
            "UPDATE items SET shipped_at = ? WHERE id = ?", (_iso(4 * 3600), done.id)
        )
        self.db._conn().commit()
        self._run(done.id, finished=False)
        cards = gc.card_candidates(self.db, now=NOW.timestamp(), cfg=GcConfig())
        self.assertFalse(cards[0].due)
        self.assertIn("unfinished", cards[0].reason)

        retired = self._item()
        self._age(retired.id, 25 * 3600)
        self._run(retired.id, finished=False)
        receipt = self._receipt(retired.id)
        receipts = gc.receipt_candidates(
            self.db,
            now=NOW.timestamp(),
            cfg=GcConfig(),
            repo_dir=self.repo,
            receipts_root=self.receipts_root,
            citations=gc.CitationIndex(self.repo),
        )
        self.assertFalse(receipts[0].due)
        self.assertIn("unfinished", receipts[0].reason)
        self.assertIsNotNone(self.db.get_receipt(receipt.id))

    def test_pending_gate_blocks_dismissal(self) -> None:
        item = self._item(stage=Stage.DONE, status=ItemStatus.DONE)
        self.db._conn().execute(
            "UPDATE items SET shipped_at = ? WHERE id = ?", (_iso(4 * 3600), item.id)
        )
        self.db._conn().commit()
        self.db.open_gate(item.id, GateType.FAILURE_TRIAGE, "blocked")
        cards = gc.card_candidates(self.db, now=NOW.timestamp(), cfg=GcConfig())
        self.assertFalse(cards[0].due)
        self.assertIn("gate", cards[0].reason)


class WindowTests(GcTestCase):
    """Control 6: each rule's window pair (just before / just after)."""

    def _card_at(self, seconds_after_merge: float):
        self._item(
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            pr_url="https://example.test/pr/9",
            spec={"pr_state": "MERGED", "pr_merged_at": _iso(seconds_after_merge)},
        )
        return gc.card_candidates(self.db, now=NOW.timestamp(), cfg=GcConfig())[0]

    def test_pr_card_window_is_one_hour(self) -> None:
        self.assertFalse(self._card_at(3599).due)
        self.db._conn().execute("DELETE FROM items")
        self.db._conn().commit()
        self.assertTrue(self._card_at(3601).due)

    def test_shipped_window_is_three_hours(self) -> None:
        for seconds, due in ((2 * 3600 + 59 * 60, False), (3 * 3600 + 60, True)):
            self.db._conn().execute("DELETE FROM items")
            self.db._conn().commit()
            item = self._item(stage=Stage.DONE, status=ItemStatus.DONE)
            self.db._conn().execute(
                "UPDATE items SET shipped_at = ? WHERE id = ?", (_iso(seconds), item.id)
            )
            self.db._conn().commit()
            cand = gc.card_candidates(self.db, now=NOW.timestamp(), cfg=GcConfig())[0]
            self.assertEqual(cand.due, due, f"{seconds}s after ship")

    def test_receipt_window_is_twenty_four_hours(self) -> None:
        for seconds, due in ((23 * 3600 + 59 * 60, False), (24 * 3600 + 60, True)):
            self.db._conn().execute("DELETE FROM receipts")
            self.db._conn().execute("DELETE FROM items")
            self.db._conn().commit()
            item = self._item()
            self._age(item.id, seconds)
            self._receipt(item.id)
            cand = gc.receipt_candidates(
                self.db,
                now=NOW.timestamp(),
                cfg=GcConfig(),
                repo_dir=self.repo,
                receipts_root=self.receipts_root,
                citations=gc.CitationIndex(self.repo),
            )[0]
            self.assertEqual(cand.due, due, f"{seconds}s after retirement")


class FilterTests(GcTestCase):
    """Control 7: a dismissed card leaves every board surface and returns on request."""

    def test_board_surfaces_omit_a_dismissed_card(self) -> None:
        """Mutation: remove ``dismissed_at = ''`` from ``list_items`` -> this fails."""
        item = self._item(stage=Stage.DONE, status=ItemStatus.DONE)
        self.db._conn().execute(
            "UPDATE items SET shipped_at = ? WHERE id = ?", (_iso(600), item.id)
        )
        self.db._conn().commit()
        self.db.dismiss_item(item.id, rule="test", basis=_iso(600), window_s=0.0)
        api = FactoryAPI(self.db)

        listed = api.handle("GET", "/api/items").body["items"]
        self.assertEqual([i["id"] for i in listed], [])
        self.assertEqual(api.handle("GET", "/api/shipped").body["items"], [])
        graph = api.handle("GET", "/api/graph").body
        self.assertNotIn(item.id, [n["id"] for n in graph["nodes"]])
        exported = api.handle("GET", "/api/export?format=json").body
        self.assertIn(item.id, [i["id"] for i in exported["items"]])
        self.assertEqual(
            exported["items"][0]["dismissed_at"], self.db.get_item(item.id).dismissed_at
        )

        opted = api.handle("GET", "/api/items?dismissed=1").body["items"]
        self.assertEqual([i["id"] for i in opted], [item.id])

        restored = api.handle("POST", f"/api/items/{item.id}/undismiss", {}).body["item"]
        self.assertEqual(restored["dismissed_at"], "")
        self.assertEqual([i["id"] for i in api.handle("GET", "/api/items").body["items"]], [item.id])


class IdempotenceAndDryRunTests(GcTestCase):
    """Control 8: a second sweep is quiet, and a dry run writes nothing."""

    def test_second_sweep_reports_zero_and_dry_run_changes_nothing(self) -> None:
        """Mutation: drop the ``dismissed_at`` early return in ``dismiss_item`` -> counts grow."""
        item = self._item(stage=Stage.DONE, status=ItemStatus.DONE)
        self.db._conn().execute(
            "UPDATE items SET shipped_at = ? WHERE id = ?", (_iso(4 * 3600), item.id)
        )
        self.db._conn().commit()
        first = self._sweep()
        self.assertEqual(first["cards"]["dismissed"], [item.id])
        second = self._sweep()
        self.assertEqual(second["cards"]["dismissed"], [])

        # A dry run over a fresh eligible receipt leaves rows, dirs and branch alone.
        retired = self._item()
        self._age(retired.id, 25 * 3600)
        receipt = self._receipt(retired.id)
        before_rows = len(self.db.list_receipts())
        before_events = self.db.latest_event_id()
        before_store = (self.state / gc.GC_STORE_FILE_NAME).read_text(encoding="utf-8")
        dry = self._sweep(dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertIn(receipt.id, [r["receipt_id"] for r in dry["receipts"]["refused"]])
        self.assertEqual(len(self.db.list_receipts()), before_rows)
        self.assertEqual(self.db.latest_event_id(), before_events)
        self.assertEqual(
            (self.state / gc.GC_STORE_FILE_NAME).read_text(encoding="utf-8"), before_store
        )
        self.assertTrue((self.receipts_root / retired.id / "run-1").is_dir())
        branches = _git(self.repo, "ls-remote", "--heads", "origin", gc.DIGEST_BRANCH)
        self.assertEqual(branches.strip(), "")


class CrashWindowTests(GcTestCase):
    """Control 9: an orphan dir is reaped, and an escaping receipt dir is refused."""

    def test_orphan_dir_with_no_row_is_reaped_on_the_next_sweep(self) -> None:
        """Mutation: drop ``_reap_orphans`` -> the orphan survives every sweep."""
        item = self._item()
        self._age(item.id, 30 * 86400)
        orphan = self.receipts_root / item.id / "run-crashed"
        orphan.mkdir(parents=True)
        (orphan / "receipt.json").write_text("{}", encoding="utf-8")
        os.utime(orphan, (NOW.timestamp() - 30 * 86400, NOW.timestamp() - 30 * 86400))

        report = self._sweep()

        self.assertIn(str(orphan), report["receipts"]["orphans_reaped"])
        self.assertFalse(orphan.exists())

    def test_receipt_dir_outside_the_root_is_refused(self) -> None:
        """Mutation: drop the ``_inside`` check -> the outside dir is unlinked."""
        item = self._item()
        self._age(item.id, 25 * 3600)
        outside = self.root / "outside" / item.id / "run-1"
        outside.mkdir(parents=True)
        self.db.create_receipt(
            item_id=item.id,
            recipe_path="recipes/explore/arm.yaml",
            hosts=["node-30"],
            boot_verdict="ok",
            receipt_dir=str(outside),
        )
        cands = gc.receipt_candidates(
            self.db,
            now=NOW.timestamp(),
            cfg=GcConfig(),
            repo_dir=self.repo,
            receipts_root=self.receipts_root,
            citations=gc.CitationIndex(self.repo),
        )
        self.assertFalse(cands[0].due)
        self.assertIn("escapes", cands[0].reason)
        self.assertTrue(outside.is_dir())


class AuditSurvivalTests(GcTestCase):
    """Control 10: ``gc.*`` events survive the harshest evidence prune."""

    def test_gc_events_survive_evidence_pruning(self) -> None:
        """Mutation: drop ``gc.%`` from ``_PROTECTED_EVENT_SQL`` -> evidence_deleted > 0."""
        item = self._item()
        self.db.dismiss_item(item.id, rule="t")
        self.db.append_event("gc", "sweep", "gc.sweep_finished", payload={"cards_dismissed": 1})
        cutoff = self.db.latest_event_id()
        report = self.db.prune_events(
            progress_before_id=cutoff + 1, evidence_before_id=cutoff + 1, include_evidence=True
        )
        self.assertEqual(report["evidence_deleted"], 0)
        self.assertEqual(len(self.db.list_recent_events(entity_type="gc")), 1)
        self.assertEqual(
            len(self.db.list_recent_events(entity_type="item", event_type="gc.item_dismissed")), 1
        )


class TaskIntegrationTests(GcTestCase):
    """Control 11: the row is seeded, due, claim-protected, and reports its outcome."""

    def test_a_failed_leg_records_failed_and_names_the_leg(self) -> None:
        """Mutation: make ``run_gc_sweep`` ignore leg failures (always ``ok``) ->
        the stored outcome stays ``ok`` here."""
        import dataclasses

        calls: list[str] = []

        def first() -> None:
            calls.append("first")

        def second() -> None:
            calls.append("second")
            raise RuntimeError("digest leg exploded")

        runner = ScheduledTaskRunner(
            self.db,
            dataclasses.replace(self._ctx(), gc_legs={"cards": first, "digest": second}),
            registry=lambda: {"gc-sweep": run_gc_sweep},
        )
        self.addCleanup(runner.stop)
        runner.ensure_seeded()
        self.assertEqual(runner.pass_due(), ["gc-sweep"])
        self._wait(lambda: self.db.get_scheduled_task("gc-sweep").claim_holder == "")
        task = self.db.get_scheduled_task("gc-sweep")
        self.assertEqual(calls, ["first", "second"], "every leg runs, the failure last")
        self.assertEqual(task.last_outcome, "failed")
        self.assertIn("digest leg failed", task.last_detail)
        self.assertIn("RuntimeError: digest leg exploded", task.last_detail)
        self.assertIn("dismissed 0 card(s)", task.last_detail, "counts still report")

    def test_two_succeeding_legs_report_ok_with_their_counts(self) -> None:
        import dataclasses

        ok = lambda: None  # noqa: E731 - a leg with nothing to do
        runner = ScheduledTaskRunner(
            self.db,
            dataclasses.replace(self._ctx(), gc_legs={"cards": ok, "digest": ok}),
            registry=lambda: {"gc-sweep": run_gc_sweep},
        )
        self.addCleanup(runner.stop)
        runner.ensure_seeded()
        runner.pass_due()
        self._wait(lambda: self.db.get_scheduled_task("gc-sweep").claim_holder == "")
        task = self.db.get_scheduled_task("gc-sweep")
        self.assertEqual(task.last_outcome, "ok")
        self.assertIn("dismissed 0 card(s)", task.last_detail)
        self.assertNotIn("leg failed", task.last_detail)

    def _ctx(self, registry=None) -> ScheduledContext:
        return ScheduledContext(
            db=self.db,
            state_dir=self.state,
            repo_dir=self.repo,
            remote="origin",
            base_branch="main",
            deployed_head="a" * 40,
            origin_tip=lambda: "b" * 40,
            worktree=lambda: {"state": "clean"},
            clock=lambda: NOW.timestamp(),
            gc=GcConfig(interval_s=1800.0),
            gh_bin=str(self.gh),
        )

    def test_row_is_seeded_due_and_claim_protected(self) -> None:
        """Mutation: drop the ``gc-sweep`` TASK_SPECS entry -> nothing is seeded."""
        runner = ScheduledTaskRunner(
            self.db,
            self._ctx(),
            registry=lambda: {"gc-sweep": run_gc_sweep},
        )
        self.addCleanup(runner.stop)
        self.assertEqual(runner.ensure_seeded(), ["gc-sweep"])
        task = self.db.get_scheduled_task("gc-sweep")
        self.assertTrue(task.enabled)
        self.assertEqual(task.interval_s, 1800)
        self.assertEqual(task.next_run_at, 0.0)
        self.assertTrue(self.db.claim_scheduled_task("gc-sweep", "scheduler", now=NOW.timestamp()))
        self.assertFalse(self.db.claim_scheduled_task("gc-sweep", "other", now=NOW.timestamp()))

    def test_handler_reports_its_counts_and_a_failure_records_failed(self) -> None:
        runner = ScheduledTaskRunner(
            self.db,
            self._ctx(),
            registry=lambda: {"gc-sweep": run_gc_sweep},
        )
        self.addCleanup(runner.stop)
        runner.ensure_seeded()
        item = self._item(stage=Stage.DONE, status=ItemStatus.DONE)
        self.db._conn().execute(
            "UPDATE items SET shipped_at = ? WHERE id = ?", (_iso(4 * 3600), item.id)
        )
        self.db._conn().commit()
        started = runner.pass_due()
        self.assertEqual(started, ["gc-sweep"])
        self._wait(lambda: self.db.get_scheduled_task("gc-sweep").claim_holder == "")
        task = self.db.get_scheduled_task("gc-sweep")
        self.assertEqual(task.last_outcome, "ok")
        self.assertIn("dismissed 1 card(s)", task.last_detail)
        self.assertEqual(self.db.get_item(item.id).dismissed_at != "", True)

        # A handler failure is a recorded ``failed`` row, and the next run is scheduled.
        def _boom(_ctx):
            raise RuntimeError("boom")

        runner._registry = lambda: {"gc-sweep": _boom}  # type: ignore[assignment]
        # The runner reads the ctx clock, so the request must use it too: with the
        # wall clock the row lands in the future once NOW is in the past.
        self.db.request_scheduled_run("gc-sweep", actor="test", now=NOW.timestamp())
        runner.pass_due()
        self._wait(lambda: self.db.get_scheduled_task("gc-sweep").claim_holder == "")
        failed = self.db.get_scheduled_task("gc-sweep")
        self.assertEqual(failed.last_outcome, "failed")
        self.assertIn("boom", failed.last_detail)
        self.assertEqual(failed.failures, 1)
        self.assertGreater(failed.next_run_at, NOW.timestamp())

    def _wait(self, predicate) -> None:
        import time

        deadline = time.time() + 6.0
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("scheduled run did not finish")


class DigestPhaseTests(GcTestCase):
    """The digest phase opens one PR, appends without rewriting, and refuses a second."""

    def test_digest_phase_writes_the_line_and_opens_one_pr(self) -> None:
        item = self._item()
        self._age(item.id, 25 * 3600)
        receipt = self._receipt(item.id)

        report = self._sweep()

        self.assertEqual(report["receipts"]["digested"], [receipt.id])
        self.assertEqual(report["digest_pr"]["branch"], gc.DIGEST_BRANCH)
        self.assertEqual(report["receipts"]["purged"], [])
        _git(self.repo, "fetch", "origin", gc.DIGEST_BRANCH)
        shown = _git(self.repo, "show", "FETCH_HEAD:attic/explore/RECEIPTS.md")
        self.assertIn(receipt.id, shown)
        self.assertIn("## Arm", shown)
        stored = GcStore(self.state / gc.GC_STORE_FILE_NAME).open_digest()
        self.assertEqual(stored["receipts"], [receipt.id])
        self.assertEqual(stored["files"]["attic/explore/RECEIPTS.md"][0]["sha256"],
                         gc._sha256(stored["files"]["attic/explore/RECEIPTS.md"][0]["line"]))

        # A second sweep does not open a second digest while one is open.
        again = self._sweep()
        self.assertEqual(again["receipts"]["digested"], [])
        self.assertEqual(again["pending_merges"][0]["branch"], gc.DIGEST_BRANCH)

    def test_digest_text_never_rewrites_an_existing_line(self) -> None:
        existing = "# explore receipt digest\n\n## Arm\n\n- old line\n"
        text = gc.digest_text(
            existing, lane="explore", sections={gc.DIGEST_SECTION_ARM: ["- new line"]}
        )
        self.assertIn("- old line", text)
        self.assertIn("- new line", text)
        self.assertLess(text.index("- old line"), text.index("- new line"))
        support = gc.digest_text(
            text, lane="explore", sections={gc.DIGEST_SECTION_SUPPORT: ["- support line"]}
        )
        self.assertIn("## Support items", support)
        self.assertLess(support.index("- new line"), support.index("- support line"))


if __name__ == "__main__":
    unittest.main()
