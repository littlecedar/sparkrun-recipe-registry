"""Unit tests and negative controls for legacy_import.py."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.legacy_import import import_legacy_queue
from autofactory.models import ItemSource, ItemStatus, Stage, Track


class LegacyImportTests(unittest.TestCase):
    def test_imports_open_rows_and_dependencies_read_only_and_skips_ask_noise(self) -> None:
        sample = {
            "items": [
                {
                    "id": "open-blocker",
                    "title": "Author NVFP4 base",
                    "state": "authoring",
                    "model": "org/base-nvfp4",
                    "lane": "qwen4",
                    "tp": 1,
                    "estimate_h": 1.0,
                },
                {
                    "id": "open-downstream",
                    "title": "Benchmark NVFP4 arm",
                    "state": "queued",
                    "model": "org/base-nvfp4",
                    "lane": "qwen4",
                    "artifact": "recipes/qwen4/base-nvfp4.yaml",
                    "tp": 2,
                    "estimate_h": 2.0,
                    "blocked_by": ["open-blocker"],
                },
                {
                    "id": "ask-permit-park-ask-123",
                    "title": "Recursive ask noise",
                    "state": "ask",
                },
                {
                    "id": "already-done",
                    "title": "Old completed row",
                    "state": "done",
                },
            ]
        }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "queue.json"
            raw_before = json.dumps(sample, indent=2)
            src.write_text(raw_before, encoding="utf-8")
            db_path = root / "factory.db"

            # Dry run creates nothing.
            dry = import_legacy_queue(src, db_path, dry_run=True)
            self.assertEqual(dry["imported_count"], 2)
            self.assertEqual(dry["skipped_asks"], 1)
            self.assertEqual(dry["skipped_closed"], 1)
            self.assertFalse(db_path.exists())

            # Real import is read-only on source JSON and idempotent on re-run.
            res = import_legacy_queue(src, db_path, dry_run=False)
            self.assertEqual(res["imported_count"], 2)
            self.assertEqual(res["edges_added"], 1)
            self.assertEqual(src.read_text(encoding="utf-8"), raw_before)

            db = FactoryDB(db_path)
            db.initialize()
            try:
                it1 = db.get_item("open-blocker")
                it2 = db.get_item("open-downstream")
                assert it1 is not None and it2 is not None
                self.assertEqual((it1.track, it1.stage), (Track.SUPPORT, Stage.AUTHORING))
                self.assertEqual(
                    (it2.track, it2.stage),
                    (Track.PRODUCTION, Stage.PERFORMANCE_ASSESSMENT),
                )
                self.assertEqual(it2.node_cost, 2)
                self.assertIsNone(db.get_item("ask-permit-park-ask-123"))
                self.assertIsNone(db.get_item("already-done"))
                self.assertEqual([b.id for b in db.get_unresolved_blockers("open-downstream")], ["open-blocker"])
            finally:
                db.close()

            # Second run skips already-imported IDs cleanly.
            res2 = import_legacy_queue(src, db_path, dry_run=False)
            self.assertEqual(res2["imported_count"], 0)
            self.assertEqual(res2["skipped_existing"], 2)

    def test_retired_row_is_not_recreated_or_reopened_by_a_later_import(self) -> None:
        """The register import is one-shot and keyed by row id: retiring a row is final."""
        sample = {
            "items": [
                {
                    "id": "picom-census-end-early",
                    "title": "Picom: re-read DSGB10_END_EARLY at the next tag",
                    "state": "backlogged",
                    "estimate_h": 2.0,
                }
            ]
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "queue.json"
            src.write_text(json.dumps(sample), encoding="utf-8")
            db_path = root / "factory.db"
            self.assertEqual(import_legacy_queue(src, db_path)["imported_count"], 1)
            db = FactoryDB(db_path)
            db.initialize()
            try:
                db.transition_item(
                    "picom-census-end-early",
                    to_stage=Stage.RETIRED,
                    to_status=ItemStatus.RETIRED,
                    actor="test",
                )
                version = db.get_item("picom-census-end-early").version
            finally:
                db.close()
            # The register row stays open; the second import must leave it alone.
            res = import_legacy_queue(src, db_path)
            self.assertEqual(res["imported_count"], 0)
            self.assertEqual(res["skipped_existing"], 1)
            db = FactoryDB(db_path)
            db.initialize()
            try:
                rows = [
                    item
                    for item in db.list_items()
                    if item.id.startswith("picom-census-end-early")
                ]
                self.assertEqual(len(rows), 1)
                item = rows[0]
                self.assertIs(item.stage, Stage.RETIRED)
                self.assertIs(item.status, ItemStatus.RETIRED)
                self.assertEqual(item.version, version)
                created = [
                    event
                    for event in db.list_recent_events(
                        entity_type="item", entity_id=item.id
                    )
                    if event.event_type == "item.created"
                ]
                self.assertEqual(len(created), 1)
                reopened = [
                    event
                    for event in db.list_recent_events(
                        entity_type="item", entity_id=item.id
                    )
                    if event.event_type == "item.transitioned"
                    and str(event.payload.get("from_status") or "") == "retired"
                ]
                self.assertEqual(reopened, [])
            finally:
                db.close()

    def test_repin_and_pin_rows_import_as_maintenance_source(self) -> None:
        sample = {
            "items": [
                {
                    "id": "pin-cve-phase-z",
                    "title": "Pin move",
                    "state": "queued",
                    "artifact": "recipes/example/pin.yaml",
                    "kind": "repin",
                    "estimate_h": 1.0,
                },
                {
                    "id": "operator-request",
                    "title": "Operator request",
                    "state": "queued",
                    "artifact": "recipes/example/request.yaml",
                    "estimate_h": 1.0,
                },
            ]
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "queue.json"
            src.write_text(json.dumps(sample), encoding="utf-8")
            db_path = root / "factory.db"
            res = import_legacy_queue(src, db_path, dry_run=False)
            self.assertEqual(res["imported_count"], 2)
            db = FactoryDB(db_path)
            db.initialize()
            try:
                pin = db.get_item("pin-cve-phase-z")
                request = db.get_item("operator-request")
                assert pin is not None and request is not None
                self.assertIs(pin.source, ItemSource.MAINTENANCE)
                self.assertIs(request.source, ItemSource.OPERATOR)
            finally:
                db.close()

    def test_quartet_capacity_imports_as_four_nodes(self) -> None:
        # The register names capacities ("single"/"pair"/"quartet"); the old
        # int() fallback turned every quartet into a single-node item.
        sample = {
            "items": [
                {
                    "id": "ling-quartet-arm",
                    "title": "Ling quartet arm",
                    "state": "blocked",
                    "node_cost": "quartet",
                    "estimate_h": 2.0,
                },
            ]
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "queue.json"
            src.write_text(json.dumps(sample), encoding="utf-8")
            db_path = root / "factory.db"
            import_legacy_queue(src, db_path, dry_run=False)
            db = FactoryDB(db_path)
            try:
                item = db.get_item("ling-quartet-arm")
            finally:
                db.close()
            assert item is not None
            self.assertEqual((item.node_cost, item.tp, item.pp), (4, 4, 1))
            self.assertTrue(item.memory_risky)


if __name__ == "__main__":
    unittest.main()
