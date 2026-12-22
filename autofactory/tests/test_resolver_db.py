"""The resolver's read-only snapshot tool: lookups, refusals and output caps."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from autofactory import resolver_db
from autofactory.db import FactoryDB
from autofactory.models import GateType, ItemKind, ItemSource, Stage, Track

TOOL_SOURCE = Path(resolver_db.__file__)


class ResolverDbToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.live = self.root / "state" / "factory.db"
        self.db = FactoryDB(self.live)
        self.db.initialize()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Affected work",
            model_repo="org/model",
            stage=Stage.FIT_ASSESSMENT,
            spec={"note": "original", "nested": {"x": 1}},
            actor="test",
        )
        self.gate = self.db.open_gate(
            self.item.id,
            GateType.POST_FIT,
            "Post-fit gate",
            details={"question": "proceed?", "boundary": "structural_change"},
            pause_item=False,
        )
        self.run = self.db.create_stage_run(
            item_id=self.item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
            run_id="run-fit-1",
            actor="test",
        )
        self.db.finish_stage_run(
            self.run.id, status="failed", error_class="ValueError", error_detail="boom",
            output={"detail": "structured"}, actor="test",
        )
        self.db.append_event(
            "item", self.item.id, "item.created", actor="test", payload={"note": "hello"}
        )
        self.db.append_event(
            "item", self.item.id, "item.failed", actor="test", payload={"sig": "boom"}
        )
        self.case_key = f"sig:fit:ValueError:{self.item.id}"
        self.case_item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Resolver case: fit failed",
            item_id="item-resolver-test",
            track=Track.SUPPORT,
            source=ItemSource.MAINTENANCE,
            stage=Stage.BACKLOG,
            spec={
                "resolver_case": {
                    "key": self.case_key,
                    "state": "iterating",
                    "affected": [self.item.id],
                }
            },
            actor="test",
        )
        self.clone = self.root / "clone"
        self.snapshot = self.clone / ".resolver" / "db-snapshot.db"
        self.db.snapshot_to(self.snapshot)
        self.tool = self.clone / ".resolver" / "bin" / "resolver-db"
        self.tool.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(TOOL_SOURCE, self.tool)
        self.tool.chmod(0o755)
        self.original_snapshot = hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        self.original_live = hashlib.sha256(self.live.read_bytes()).hexdigest()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _run(self, *args: str, cwd: Path | None = None, db_arg: str | None = None):
        argv = [sys.executable, str(self.tool)]
        if db_arg != "":
            argv.extend(["--db", db_arg or str(self.snapshot)])
        argv.extend(args)
        return subprocess.run(
            argv, cwd=str(cwd or self.clone), capture_output=True, text=True, check=False
        )

    def _ok(self, *args: str, cwd: Path | None = None, db_arg: str | None = None) -> dict:
        proc = self._run(*args, cwd=cwd, db_arg=db_arg)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout)

    def test_schema_and_convenience_lookups(self) -> None:
        tables = self._ok("tables")
        names = {row["name"]: row for row in tables["tables"]}
        self.assertIn("items", names)
        self.assertIn("events", names)
        self.assertIn("stage_runs", names)
        self.assertEqual(tables["schema_version"], 39)

        described = self._ok("describe", "items")
        columns = {col["name"] for col in described["columns"]}
        self.assertTrue({"id", "spec_json", "stage", "status"} <= columns)
        self.assertIn('CREATE TABLE items', described["sql"])
        events_desc = self._ok("describe", "events")
        self.assertIn("trg_events_no_update", {t["name"] for t in events_desc["triggers"]})

        item = self._ok("item", self.item.id)
        self.assertEqual(item["item"]["id"], self.item.id)
        self.assertEqual(item["item"]["spec"]["nested"], {"x": 1})
        self.assertNotIn("spec_json", item["item"])
        self.assertEqual([g["id"] for g in item["gates"]], [self.gate.id])
        self.assertEqual(item["gates"][0]["details"]["question"], "proceed?")
        self.assertEqual([r["id"] for r in item["stage_runs"]], [self.run.id])
        self.assertEqual(item["stage_runs"][0]["output"], {"detail": "structured"})

        gate = self._ok("gate", self.gate.id)
        self.assertEqual(gate["gate"]["id"], self.gate.id)
        self.assertEqual(gate["gate"]["details"]["boundary"], "structural_change")
        self.assertEqual(gate["item"]["id"], self.item.id)

        events = self._ok("events", self.item.id, "--limit", "1")
        self.assertTrue(events["truncated"])
        self.assertEqual(len(events["events"]), 1)
        self.assertEqual(events["events"][0]["event_type"], "item.failed")
        self.assertEqual(events["events"][0]["payload"], {"sig": "boom"})
        filtered = self._ok(
            "events", self.item.id, "--type", "item.failed", "--entity-type", "item"
        )
        self.assertEqual([e["event_type"] for e in filtered["events"]], ["item.failed"])
        self.assertEqual(filtered["events"][0]["payload"], {"sig": "boom"})
        self.assertFalse(filtered["truncated"])

        runs = self._ok("runs", self.item.id, "--limit", "5")
        self.assertEqual(runs["runs"][0]["id"], self.run.id)
        self.assertEqual(runs["runs"][0]["output"], {"detail": "structured"})

        case = self._ok("case", self.case_item.id)
        self.assertEqual(case["case"]["key"], self.case_key)
        self.assertEqual(case["case"]["state"], "iterating")
        self.assertNotIn("resolver_case", case["item"]["spec"])
        self.assertEqual([row["id"] for row in case["affected"]], [self.item.id])
        by_key = self._ok("case", self.case_key)
        self.assertEqual(by_key["item"]["id"], self.case_item.id)

        query = self._ok(
            "query",
            "SELECT id, stage, status FROM items WHERE id = ?",
            "--param", self.item.id,
        )
        self.assertEqual(query["columns"], ["id", "stage", "status"])
        self.assertEqual(query["rows"], [
            {"id": self.item.id, "stage": "fit_assessment", "status": "queued"}
        ])
        self.assertFalse(query["truncated"])
        plan = self._ok("query", "EXPLAIN QUERY PLAN SELECT * FROM items")
        self.assertIn("detail", plan["columns"])

    def test_default_snapshot_path_is_the_staged_snapshot(self) -> None:
        tables = self._ok("tables", db_arg="", cwd=self.root / "clone")
        self.assertEqual(tables["db"], ".resolver/db-snapshot.db")

    def test_writes_escapes_pragmas_and_malformed_sql_are_refused(self) -> None:
        refused = [
            "INSERT INTO items (id, kind, title, stage, created_at, updated_at) "
            "VALUES ('x', 'model', 'x', 'fit_assessment', 'now', 'now')",
            "UPDATE items SET title = 'changed'",
            "DELETE FROM items",
            "REPLACE INTO items (id, kind, title, stage, created_at, updated_at) "
            "VALUES ('x', 'model', 'x', 'fit_assessment', 'now', 'now')",
            "DROP TABLE items",
            "CREATE TABLE evil (x TEXT)",
            "ALTER TABLE items ADD COLUMN evil TEXT",
            "ATTACH DATABASE ':memory:' AS live",
            "DETACH DATABASE main",
            "PRAGMA query_only = OFF",
            "PRAGMA writable_schema = ON",
            "VACUUM",
            "BEGIN",
            "SELECT 1; SELECT 2",
            "SELECT 1; DROP TABLE items",
            "'unterminated",
            "SELECT FROM items",
            "SELECT * FROM missing_table",
            "SELECT load_extension('x')",
            "EXPLAIN ANALYZE SELECT * FROM items",
            "/* unterminated",
        ]
        for sql in refused:
            with self.subTest(sql=sql):
                proc = self._run("query", sql)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertTrue(proc.stderr.startswith("resolver-db:"), proc.stderr)
                self.assertEqual(proc.stdout, "")
        # SQLite accepts a trailing semicolon and a semicolon inside a string literal.
        self.assertEqual(
            self._ok("query", "SELECT ';' AS semi;")["rows"], [{"semi": ";"}]
        )
        self.assertEqual(
            hashlib.sha256(self.snapshot.read_bytes()).hexdigest(), self.original_snapshot
        )
        self.assertEqual(
            hashlib.sha256(self.live.read_bytes()).hexdigest(), self.original_live
        )
        self.assertEqual(
            sorted(path.name for path in self.snapshot.parent.iterdir()),
            ["bin", "db-snapshot.db"],
        )

    def test_only_the_snapshot_path_is_opened(self) -> None:
        for bad in (str(self.live), "state/factory.db", str(self.snapshot.with_name("x.db"))):
            with self.subTest(path=bad):
                proc = self._run("tables", db_arg=bad, cwd=self.root)
                self.assertEqual(proc.returncode, 2)
                self.assertIn("refused database path", proc.stderr)
                self.assertEqual(proc.stdout, "")
        # A symlink named like the snapshot still resolves to the live database.
        evil = self.root / "evil" / ".resolver"
        evil.mkdir(parents=True)
        (evil / "db-snapshot.db").symlink_to(self.live)
        proc = self._run("tables", db_arg=str(evil / "db-snapshot.db"))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("refused database path", proc.stderr)
        self.assertEqual(
            hashlib.sha256(self.live.read_bytes()).hexdigest(), self.original_live
        )
        missing = self.root / "missing" / ".resolver" / "db-snapshot.db"
        proc = self._run("tables", db_arg=str(missing))
        self.assertEqual(proc.returncode, 2)
        self.assertIn("snapshot not found", proc.stderr)

    def test_output_and_rows_are_bounded(self) -> None:
        huge = self._run("query", "SELECT hex(zeroblob(50000)) AS huge")
        self.assertEqual(huge.returncode, 0, huge.stderr)
        self.assertLessEqual(len(huge.stdout.encode("utf-8")), resolver_db.MAX_OUTPUT_BYTES)
        payload = json.loads(huge.stdout)
        self.assertIn("chars]", payload["rows"][0]["huge"])

        capped_rows = self._ok(
            "query",
            "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 600) "
            "SELECT x FROM n",
            "--limit", "5",
        )
        self.assertEqual(len(capped_rows["rows"]), 5)
        self.assertTrue(capped_rows["truncated"])
        self.assertEqual([row["x"] for row in capped_rows["rows"]], [1, 2, 3, 4, 5])

        many_big = self._run(
            "query",
            "SELECT hex(zeroblob(500)) AS blob FROM "
            "(WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 300) "
            "SELECT x FROM n)",
            "--limit", "300",
        )
        self.assertEqual(many_big.returncode, 0, many_big.stderr)
        self.assertLessEqual(len(many_big.stdout.encode("utf-8")), resolver_db.MAX_OUTPUT_BYTES)
        bounded = json.loads(many_big.stdout)
        self.assertTrue(bounded["truncated"])
        self.assertLess(len(bounded["rows"]), 300)

        events = self._run("events", "--limit", "501")
        self.assertEqual(events.returncode, 2)
        self.assertIn("limit must be between 1 and 500", events.stderr)

    def test_runaway_query_hits_the_execution_budget(self) -> None:
        proc = self._run(
            "query",
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
            "SELECT count(*) FROM c",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("execution budget", proc.stderr)

    def test_snapshot_bytes_and_directory_are_unchanged(self) -> None:
        self._ok("tables")
        self._ok("item", self.item.id)
        self.assertEqual(
            hashlib.sha256(self.snapshot.read_bytes()).hexdigest(), self.original_snapshot
        )
        self.assertEqual(
            sorted(path.name for path in self.snapshot.parent.iterdir()),
            ["bin", "db-snapshot.db"],
        )


if __name__ == "__main__":
    unittest.main()
