"""Guards for the retirement store: ``receipt_history`` and ``retirement_choices``.

Why this file exists. ``tools/retire-select.py`` ranks arms from two stores the
page and the CLI also read: the backfilled evidence (``receipt_history``) and
the operator's intent (``retirement_choices``). Both are idempotent upserts, so
the failure modes are silent: a repeated backfill that double-counts a tree, a
hold that a later select overwrites, a "newest receipt" reduction that hides a
failed boot because it only looks at measured rows. The tests pin the triple
uniqueness, the one-row-per-target rule, the every-verdict newest reduction,
and the note a lane selection carries.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from autofactory.db import (
    RECEIPT_HISTORY_VERDICTS,
    RETIREMENT_TARGET_KINDS,
    SCHEMA_VERSION,
    FactoryDB,
)
from autofactory.models import ItemKind


class RetirementStoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = FactoryDB(self.root / "state" / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()


class ReceiptHistorySchemaTests(RetirementStoreTestBase):
    def test_the_tables_and_migration_row_exist(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 38)
        self.assertEqual(self.db.pragma_info()["schema_version"], SCHEMA_VERSION)
        row = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 35"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertIn("receipt_history", str(row["description"]))
        self.assertIn("retirement_choices", str(row["description"]))
        columns = {
            str(r["name"])
            for r in self.db._conn().execute("PRAGMA table_info(receipt_history)").fetchall()
        }
        self.assertEqual(
            columns,
            {"recipe_path", "observed_at", "verdict", "source", "pool_used_gb", "backfilled"},
        )
        choice_columns = {
            str(r["name"])
            for r in self.db._conn().execute("PRAGMA table_info(retirement_choices)").fetchall()
        }
        self.assertEqual(
            choice_columns,
            {"target_kind", "target", "hold", "selected_at", "batch_id", "note", "updated_at"},
        )

    def test_the_check_constraints_reject_unknown_values(self) -> None:
        self.assertEqual(RECEIPT_HISTORY_VERDICTS, frozenset({"healthy", "failed", "unknown"}))
        self.assertEqual(RETIREMENT_TARGET_KINDS, frozenset({"lane", "arm"}))
        with self.assertRaises(Exception):
            self.db._conn().execute(
                "INSERT INTO receipt_history (recipe_path, observed_at, verdict) "
                "VALUES ('recipes/x/a.yaml', '2026-12-01T00:00:00Z', 'maybe')"
            )
        with self.assertRaises(Exception):
            self.db._conn().execute(
                "INSERT INTO retirement_choices (target_kind, target, updated_at) "
                "VALUES ('recipe', 'recipes/x/a.yaml', '2026-12-01T00:00:00Z')"
            )


class ReceiptHistoryTests(RetirementStoreTestBase):
    def test_insert_is_idempotent_on_the_triple(self) -> None:
        first = self.db.add_receipt_history(
            recipe_path="recipes/qwen3/a.yaml",
            observed_at="2026-12-01T00:00:00Z",
            verdict="healthy",
            source="house.json",
        )
        again = self.db.add_receipt_history(
            recipe_path="recipes/qwen3/a.yaml",
            observed_at="2026-12-01T00:00:00Z",
            verdict="healthy",
            source="house.json",
        )
        self.assertTrue(first)
        self.assertFalse(again)
        self.assertEqual(len(self.db.list_receipt_history()), 1)

    def test_the_triple_not_the_pair_decides_identity(self) -> None:
        # One tree can show a boot log and a completed house.json; both are evidence.
        self.db.add_receipt_history(
            recipe_path="recipes/qwen3/a.yaml",
            observed_at="2026-12-01T00:00:00Z",
            verdict="failed",
            source="boot.log",
        )
        self.assertTrue(
            self.db.add_receipt_history(
                recipe_path="recipes/qwen3/a.yaml",
                observed_at="2026-12-01T00:00:00Z",
                verdict="healthy",
                source="house.json",
            )
        )
        self.assertEqual(len(self.db.list_receipt_history()), 2)

    def test_rows_round_trip_and_list_oldest_first(self) -> None:
        self.db.add_receipt_history(
            recipe_path="recipes/qwen3/b.yaml",
            observed_at="2026-12-02T00:00:00Z",
            verdict="unknown",
            source="serve.log",
            pool_used_gb=12.5,
        )
        self.db.add_receipt_history(
            recipe_path="recipes/qwen3/a.yaml",
            observed_at="2026-12-01T00:00:00Z",
            verdict="failed",
            source="boot.log",
            backfilled=False,
        )
        rows = self.db.list_receipt_history()
        self.assertEqual([r["recipe_path"] for r in rows], ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"])
        self.assertEqual(rows[1]["pool_used_gb"], 12.5)
        self.assertEqual(rows[1]["backfilled"], 1)
        self.assertEqual(rows[0]["backfilled"], 0)
        filtered = self.db.list_receipt_history(recipe_path="recipes/qwen3/b.yaml")
        self.assertEqual([r["verdict"] for r in filtered], ["unknown"])

    def test_validation_refuses_empty_or_negative_inputs(self) -> None:
        for kwargs in (
            {"recipe_path": "", "observed_at": "2026-12-01T00:00:00Z", "verdict": "healthy"},
            {"recipe_path": "recipes/x/a.yaml", "observed_at": " ", "verdict": "healthy"},
            {"recipe_path": "recipes/x/a.yaml", "observed_at": "2026-12-01T00:00:00Z", "verdict": "ok"},
            {
                "recipe_path": "recipes/x/a.yaml",
                "observed_at": "2026-12-01T00:00:00Z",
                "verdict": "healthy",
                "pool_used_gb": -1.0,
            },
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.db.add_receipt_history(**kwargs)


class LatestReceiptTests(RetirementStoreTestBase):
    def _item(self) -> str:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="fixture arm",
            recipe_path="recipes/qwen3/a.yaml",
        )
        return item.id

    def _receipt(self, item_id: str, *, receipt_id: str, verdict: str, measured: bool) -> None:
        self.db.create_receipt(
            item_id=item_id,
            recipe_path="recipes/qwen3/a.yaml",
            hosts=("node-30",),
            boot_verdict=verdict,
            receipt_dir=f"~/benchmarks/x/{receipt_id}",
            receipt_id=receipt_id,
            measured=measured,
        )

    def test_the_newest_row_wins_even_when_it_is_unmeasured_and_failed(self) -> None:
        # ``latest_measured_receipts`` would answer the old healthy row here and
        # hide the failed boot that is the actual latest evidence.
        item_id = self._item()
        self._receipt(item_id, receipt_id="rcpt-old", verdict="healthy", measured=True)
        self._receipt(item_id, receipt_id="rcpt-new", verdict="boot_failed", measured=False)
        conn = self.db._conn()
        conn.execute("UPDATE receipts SET created_at = ? WHERE id = ?", ("2026-12-01T00:00:00Z", "rcpt-old"))
        conn.execute("UPDATE receipts SET created_at = ? WHERE id = ?", ("2026-12-02T00:00:00Z", "rcpt-new"))
        conn.commit()
        latest = self.db.latest_receipts()
        self.assertEqual(list(latest), ["recipes/qwen3/a.yaml"])
        self.assertEqual(latest["recipes/qwen3/a.yaml"].id, "rcpt-new")
        self.assertFalse(latest["recipes/qwen3/a.yaml"].measured)
        self.assertEqual(latest["recipes/qwen3/a.yaml"].boot_verdict, "boot_failed")
        measured_only = self.db.latest_measured_receipts()
        self.assertEqual(measured_only["recipes/qwen3/a.yaml"].id, "rcpt-old")


class RetirementChoiceTests(RetirementStoreTestBase):
    ARM = "recipes/qwen3/a.yaml"

    def test_hold_upsert_is_idempotent_and_a_selection_survives(self) -> None:
        self.db.select_retirement("arm", self.ARM, True)
        held = self.db.set_retirement_hold("arm", self.ARM, True)
        again = self.db.set_retirement_hold("arm", self.ARM, True)
        self.assertEqual(held["hold"], 1)
        self.assertEqual(again["hold"], 1)
        self.assertTrue(again["selected_at"])
        rows = self.db.list_retirement_choices()
        self.assertEqual(len(rows), 1)
        released = self.db.set_retirement_hold("arm", self.ARM, False)
        self.assertEqual(released["hold"], 0)
        self.assertTrue(released["selected_at"])

    def test_select_joins_one_batch_and_the_batch_lists_its_rows(self) -> None:
        self.db.select_retirement("arm", self.ARM, True)
        self.db.select_retirement("lane", "qwen3", True, note="two probes, no receipts")
        batch = self.db.retirement_batch()
        self.assertEqual([r["target"] for r in batch], [self.ARM, "qwen3"])
        batch_id = batch[0]["batch_id"]
        self.assertTrue(batch_id.startswith("retire-"))
        self.assertEqual(self.db.retirement_batch(batch_id), batch)
        self.assertEqual(batch[1]["note"], "two probes, no receipts")

    def test_deselect_clears_the_row_but_keeps_the_hold(self) -> None:
        self.db.set_retirement_hold("arm", self.ARM, True)
        self.db.select_retirement("arm", self.ARM, True)
        cleared = self.db.select_retirement("arm", self.ARM, False)
        self.assertEqual(cleared["selected_at"], "")
        self.assertEqual(cleared["batch_id"], "")
        self.assertEqual(cleared["hold"], 1)
        self.assertEqual(self.db.retirement_batch(), [])

    def test_a_lane_selection_requires_a_note(self) -> None:
        with self.assertRaises(ValueError):
            self.db.select_retirement("lane", "qwen3", True)
        with self.assertRaises(ValueError):
            self.db.select_retirement("lane", "qwen3", True, note="   ")
        row = self.db.select_retirement("lane", "qwen3", True, note="retire the probes")
        self.assertEqual(row["note"], "retire the probes")
        # Deselecting a lane is a release, not a move: no note required.
        self.assertEqual(self.db.select_retirement("lane", "qwen3", False)["selected_at"], "")

    def test_target_kind_and_target_are_validated(self) -> None:
        with self.assertRaises(ValueError):
            self.db.set_retirement_hold("recipe", self.ARM, True)
        with self.assertRaises(ValueError):
            self.db.set_retirement_hold("arm", "  ", True)
        self.assertIsNone(self.db.retirement_choice("arm", self.ARM))
        self.db.set_retirement_hold("lane", "qwen3", True)
        self.assertEqual(self.db.list_retirement_choices(kind="lane")[0]["target"], "qwen3")


if __name__ == "__main__":
    unittest.main()
