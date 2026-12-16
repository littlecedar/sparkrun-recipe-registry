"""Spend budget: document validation, window money, enforcement composition, UI data."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from autofactory import spend
from autofactory.api import FactoryAPI
from autofactory.autonomy import DECISION_CLASSES, AutonomyStore, default_decision_classes
from autofactory.db import SCHEMA_VERSION, FactoryDB
from autofactory.health import queue_waits, snapshot
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    Stage,
    Track,
)
from autofactory.scheduler import FactoryScheduler


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _item(db: FactoryDB, title: str, *, stage: Stage = Stage.FIT_ASSESSMENT, track: Track = Track.PRODUCTION):
    return db.create_item(kind=ItemKind.MODEL, title=title, stage=stage, status=ItemStatus.QUEUED, track=track)


_RUN_SEQ = 0


def _run(db: FactoryDB, item, *, started: str, finished: str, cost: float = 1.0, model: str = "", provider: str = ""):
    """Seed a finished run at an exact time: the public create path stamps ``now``."""
    global _RUN_SEQ
    _RUN_SEQ += 1
    run_id = f"seed-{_RUN_SEQ}"
    db._conn().execute(
        "INSERT INTO stage_runs (id, item_id, stage, attempt, runner_kind, run_kind, "
        "status, started_at, finished_at, cost_usd, model, provider) "
        "VALUES (?, ?, ?, 1, 'omp', 'stage', 'succeeded', ?, ?, ?, ?, ?)",
        (run_id, item.id, item.stage.value, started, finished, cost, model, provider),
    )
    return db.get_stage_run(run_id)


class SpendStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / spend.SPEND_BUDGET_FILE_NAME

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_missing_file_is_unconfigured_and_a_noop(self) -> None:
        store = spend.SpendBudgetStore(self.path)
        self.assertIsNone(store.document()["total_usd"])
        self.assertIsNone(store.file_error())
        db = FactoryDB(":memory:")
        db.initialize()
        state = spend.spend_report(db, store)
        self.assertFalse(state["configured"])
        self.assertEqual(state["status"], "unconfigured")
        self.assertFalse(state["pause_approvals"])

    def test_unknown_version_and_scope_and_negative_are_rejected(self) -> None:
        with self.assertRaises(spend.SpendBudgetError):
            spend.parse_budget({"version": 99})
        with self.assertRaises(spend.SpendBudgetError):
            spend.parse_budget({"limits": {"stage:fit": 5}})
        with self.assertRaises(spend.SpendBudgetError):
            spend.parse_budget({"limits": {"class:post_fit": -1}})
        with self.assertRaises(spend.SpendBudgetError):
            spend.parse_budget({"total_usd": -0.01})
        with self.assertRaises(spend.SpendBudgetError):
            spend.parse_budget({"pause_classes": ["licence"]})
        with self.assertRaises(spend.SpendBudgetError):
            spend.parse_budget({"window": "yearly"})

    def test_item_default_budget_round_trips_and_names_a_bad_field(self) -> None:
        self.assertIsNone(spend.parse_budget({})["item_default_budget"])
        parsed = spend.parse_budget(
            {"item_default_budget": {"allowed_h": 8, "allowed_usd": 5}}
        )
        self.assertEqual(
            parsed["item_default_budget"], {"allowed_h": 8.0, "allowed_usd": 5.0}
        )
        self.assertEqual(spend.item_default_budget(parsed), {"allowed_h": 8.0, "allowed_usd": 5.0})
        self.assertIsNone(spend.item_default_budget({}))
        for payload, field in (
            ({"allowed_h": 0, "allowed_usd": 1}, "item_default_budget.allowed_h"),
            ({"allowed_h": 1, "allowed_usd": -0.01}, "item_default_budget.allowed_usd"),
            ({"allowed_h": "8", "allowed_usd": 1}, "item_default_budget.allowed_h"),
            ({"allowed_h": True, "allowed_usd": 1}, "item_default_budget.allowed_h"),
            ({"allowed_h": 8}, "item_default_budget.allowed_usd is required"),
        ):
            with self.assertRaises(spend.SpendBudgetError) as ctx:
                spend.parse_budget({"item_default_budget": payload})
            self.assertIn(field, str(ctx.exception))
        with self.assertRaises(spend.SpendBudgetError) as ctx:
            spend.parse_budget({"item_default_budget": ["8", "5"]})
        self.assertIn("item_default_budget", str(ctx.exception))

    def test_item_default_budget_unset_from_the_store(self) -> None:
        store = spend.SpendBudgetStore(self.path)
        store.update(
            {"item_default_budget": {"allowed_h": 8.0, "allowed_usd": 5.0}},
            actor="operator",
        )
        self.assertEqual(
            spend.item_default_budget(store.document()),
            {"allowed_h": 8.0, "allowed_usd": 5.0},
        )
        store.update({"item_default_budget": None}, actor="operator")
        self.assertIsNone(spend.item_default_budget(store.document()))

    def test_update_bumps_revision_and_round_trips(self) -> None:
        store = spend.SpendBudgetStore(self.path)
        first = store.update({"window": "daily", "total_usd": 5.0}, actor="operator")
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["window"], "daily")
        second = store.update({"total_usd": None}, actor="operator")
        self.assertEqual(second["revision"], 2)
        self.assertIsNone(second["total_usd"])
        self.assertEqual(second["window"], "daily")
        reloaded = spend.SpendBudgetStore(self.path).document()
        self.assertEqual(reloaded["revision"], 2)

    def test_malformed_file_keeps_last_good_and_refuses_writes(self) -> None:
        store = spend.SpendBudgetStore(self.path)
        store.update({"total_usd": 10.0}, actor="operator")
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(store.document()["total_usd"], 10.0)
        self.assertIsNotNone(store.file_error())
        with self.assertRaises(spend.SpendBudgetError):
            store.update({"total_usd": 20.0}, actor="operator")


class WindowAndMoneyTests(unittest.TestCase):
    def test_window_bounds_are_half_open_utc(self) -> None:
        self.assertEqual(
            spend.window_bounds("daily", "2026-12-08T12:34:56Z"),
            ("2026-12-08T00:00:00.000000Z", "2026-12-09T00:00:00.000000Z"),
        )
        self.assertEqual(
            spend.window_bounds("weekly", "2026-12-08T12:00:00Z"),
            ("2026-12-07T00:00:00.000000Z", "2026-12-14T00:00:00.000000Z"),
        )
        self.assertEqual(
            spend.window_bounds("monthly", "2026-12-31T23:59:59Z"),
            ("2026-12-01T00:00:00.000000Z", "2027-01-01T00:00:00.000000Z"),
        )

    def test_spend_is_exact_and_boundary_excludes_outside_runs(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        item = _item(db, "money")
        _run(db, item, started="2026-12-07T00:00:00.000000Z", finished="2026-12-07T01:00:00.000000Z", cost=0.1)
        _run(db, item, started="2026-12-07T23:59:59.000000Z", finished="2026-12-08T00:30:00.000000Z", cost=0.2)
        _run(db, item, started="2026-12-14T00:00:00.000000Z", finished="2026-12-14T00:01:00.000000Z", cost=9.0)
        doc = spend.default_document()
        doc["window"] = "weekly"
        doc["total_usd"] = 30.0
        state = spend.budget_state(db, doc, "2026-12-07T12:00:00Z")
        self.assertEqual(state["window_start"], "2026-12-07T00:00:00.000000Z")
        self.assertEqual(state["spent_usd"], 0.3)
        self.assertEqual(state["pct"], 1.0)
        self.assertIsNone(state["projected_usd"])  # under 10% of the window elapsed
        self.assertEqual(state["attribution"]["tracks"]["production"], 0.3)
        db.close()

    def test_node_hours_are_clamped_and_priced(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        item = _item(db, "fleet")
        now = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)  # Wednesday
        # Seed a historical lease: create_lease always stamps acquired_at=now.
        db._conn().execute(
            "INSERT INTO leases (id, item_id, holder, purpose, node_ids_json, permanent, "
            "workload, reason, window_name, guardrail_proof_json, launch_meta_json, "
            "acquired_at, expires_at, released_at, release_reason) "
            "VALUES ('lease-old', ?, 'test', 'benchmark', '[\"node-30\",\"node-31\"]', 0, "
            "'', '', '', '[]', '{}', ?, ?, ?, '')",
            (
                item.id,
                (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                now.timestamp() + 7200,
                (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            ),
        )
        since = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        until = now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        hours = spend.node_hours(db, since, until)
        self.assertAlmostEqual(hours, 2.0, places=6)
        doc = spend.default_document()
        doc["window"] = "weekly"
        doc["total_usd"] = 100.0
        doc["node_hour_usd"] = 2.0
        state = spend.budget_state(db, doc, now)
        self.assertAlmostEqual(state["node_hours"], 2.0, places=6)
        self.assertEqual(state["fleet_usd"], 4.0)
        self.assertEqual(state["spent_usd"], 4.0)
        db.close()


def _fleet():
    from autofactory.config import load_fleet_config

    root = Path(tempfile.mkdtemp())
    path = root / "fleet.toml"
    path.write_text(
        '[cluster]\nname = "T"\nssh_user = "op"\nhead_node_id = "node-30"\nbeegfs_mount = "/mnt/beegfs"\n'
        '[[nodes]]\nnode_id = "node-30"\nhost = "198.51.100.30"\nrole = "head"\n'
        '[[nodes]]\nnode_id = "node-31"\nhost = "198.51.100.31"\nrole = "worker"\n',
        encoding="utf-8",
    )
    return load_fleet_config(path)


class EnforcementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.path = Path(self._td.name) / spend.SPEND_BUDGET_FILE_NAME
        self.store = spend.SpendBudgetStore(self.path)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _post_fit_item(self):
        item = _item(self.db, "fit")
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship?",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship?",
                "stage": "fit_assessment",
            },
        )
        return item, gate

    def _spend_gate(self, cost: float = 4.0):
        item = _item(self.db, f"spend-{cost}", stage=Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "download",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "stage": "pre_production",
                "cost_usd": cost,
                "items": [{"kind": "download", "summary": "hf"}],
            },
        )
        return item, gate

    def _scheduler(self) -> FactoryScheduler:
        autonomy = AutonomyStore(Path(self._td.name) / "gate-autonomy.json")
        return FactoryScheduler(self.db, autonomy_store=autonomy, spend_store=self.store)

    def test_pause_selectivity_keeps_the_spend_gate_and_resolves_post_fit(self) -> None:
        _, spend_gate = self._spend_gate()
        _, fit_gate = self._post_fit_item()
        self.store.update({"total_usd": 0.01, "thresholds": {"pause_pct": 0.0}}, actor="test")
        scheduler = self._scheduler()
        report = scheduler.resolve_policy_gates()
        self.assertIs(self.db.get_gate(spend_gate.id).status, GateStatus.PENDING)
        self.assertIs(self.db.get_gate(fit_gate.id).status, GateStatus.APPROVED)
        self.assertTrue(any(row.get("class") == "model_download" for row in report["skipped"]))
        state = scheduler.budget_state()
        self.assertTrue(state["pause_approvals"])
        # The skip reason is stable and recorded once.
        events = self.db.list_recent_events(entity_type="gate", entity_id=spend_gate.id)
        reasons = [e.payload.get("reason") for e in events if e.event_type == "gate.auto_resolve_skipped"]
        self.assertEqual(len(reasons), 1)

    def test_class_limit_blocks_declared_spend_and_clears_without_latch(self) -> None:
        _, gate = self._spend_gate(cost=4.0)
        self.store.update(
            {"total_usd": 100.0, "limits": {"class:model_download": 3.0}}, actor="test"
        )
        scheduler = self._scheduler()
        scheduler.resolve_policy_gates()
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.store.update({"limits": {}}, actor="test")
        scheduler.resolve_policy_gates()
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)

    def test_hard_stop_skips_dispatch_but_not_the_merge_lane(self) -> None:
        queued = _item(self.db, "queued work")
        merge = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="merge",
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            track=Track.SUPPORT,
        )
        self.store.update({"total_usd": 0.01, "thresholds": {"stop_pct": 0.0}}, actor="test")
        dispatched: list[str] = []
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: dispatched.append(item.id)},
            support_handlers={Stage.BACKLOG: lambda item: dispatched.append(item.id)},
            support_dispatch=True,
            autonomy_store=AutonomyStore(Path(self._td.name) / "gate-autonomy.json"),
            spend_store=self.store,
        )
        report = scheduler.tick()
        self.assertEqual(report.skipped_reasons.get(queued.id), "at_spend_budget")
        self.assertIn(merge.id, report.dispatched)
        self.assertNotIn(queued.id, dispatched)

    def test_health_reads_budget_stop_not_starvation(self) -> None:
        _item(self.db, "waiting")
        waits = queue_waits(self.db, now=10_000_000_000.0, budget_stopped=True)
        self.assertEqual([w.reason for w in waits], ["spend_budget_reached"])
        self.assertFalse(waits[0].starved)
        snap = snapshot(self.db, budget_stopped=True)
        self.assertIn("Spend budget reached", snap["banner"])


    def test_exact_pause_threshold_is_inclusive(self) -> None:
        item = _item(self.db, "exact")
        db_run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="omp", status="running"
        )
        self.db.finish_stage_run(db_run.id, status="succeeded", cost_usd=1.0, actor="test")
        doc = spend.default_document()
        doc["total_usd"] = 1.0
        doc["thresholds"] = {"warn_pct": 50.0, "pause_pct": 100.0, "stop_pct": 150.0}
        state = spend.budget_state(self.db, doc, datetime.now(timezone.utc))
        self.assertEqual(state["pct"], 100.0)
        self.assertTrue(state["pause_approvals"])
        doc["thresholds"] = {"warn_pct": 50.0, "pause_pct": 100.01, "stop_pct": 150.0}
        self.assertFalse(spend.budget_state(self.db, doc, datetime.now(timezone.utc))["pause_approvals"])

    def test_class_limit_is_strictly_greater_than(self) -> None:
        _, gate = self._spend_gate(cost=4.0)
        self.store.update(
            {"total_usd": 100.0, "limits": {"class:model_download": 4.0}}, actor="test"
        )
        self._scheduler().resolve_policy_gates()
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)

    def test_class_switch_off_with_budget_on_stays_pending_and_resumes(self) -> None:
        from autofactory.autonomy import AutonomyStore as Store

        item = _item(self.db, "compose", stage=Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "download",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "stage": "pre_production",
                "items": [{"kind": "download", "summary": "hf"}],
            },
        )
        policy = Path(self._td.name) / "gate-autonomy.json"
        store = Store(policy)
        store.update_class("model_download", False)
        self.store.update(
            {"total_usd": 10.0, "thresholds": {"pause_pct": 0.0}, "pause_classes": ["model_download"]},
            actor="test",
        )
        scheduler = FactoryScheduler(
            self.db, autonomy_store=store, spend_store=self.store
        )
        scheduler.resolve_policy_gates()
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        store.update_class("model_download", True)
        with mock.patch.object(scheduler, "budget_state", return_value={}):
            scheduler.resolve_policy_gates()
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)


    def test_api_budget_write_emits_before_and_after(self) -> None:
        from autofactory.api import FactoryAPI
        from autofactory.budgets import BudgetStore

        store = BudgetStore(Path(self._td.name) / "budget.json")
        api = FactoryAPI(self.db, budget_store=store)
        response = api.handle(
            "PUT", "/api/budget", {"total_usd": 5.0, "actor": "operator"}
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["document"]["total_usd"], 5.0)
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="budget", entity_id="document"
            )
            if event.event_type == "budget.updated"
        ]
        self.assertEqual(len(events), 1)
        payload = events[0].payload
        self.assertIsNone(payload["before"]["total_usd"])
        self.assertEqual(payload["after"]["total_usd"], 5.0)
        report = api.handle("GET", "/api/spend")
        self.assertEqual(report.status, 200)
        self.assertTrue(report.body["configured"])

    def test_report_carries_a_data_live_graph(self) -> None:
        report = spend.spend_report(self.db, self.store, "2026-12-08T12:00:00Z")
        self.assertFalse(report["configured"])
        self.assertTrue(report["graph"]["path"].startswith("M0.0,"))
        self.store.update({"total_usd": 5.0}, actor="test")
        report = spend.spend_report(self.db, self.store, "2026-12-08T12:00:00Z")
        self.assertTrue(report["configured"])
        self.assertIn("M0,", report["graph"]["budget_path"])
        self.assertEqual(report["graph"]["labels"][0]["kind"], "budget")


class SchemaMigrationTests(unittest.TestCase):
    def test_a_v12_db_opens_as_v13_with_unchanged_cost_sums(self) -> None:
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "factory.db"
            db = FactoryDB(path)
            db.initialize()
            item = _item(db, "v12")
            _run(db, item, started="2026-12-07T00:00:00.000000Z", finished="2026-12-07T01:00:00.000000Z", cost=1.25)
            db.close()
            raw = sqlite3.connect(str(path))
            try:
                raw.execute("ALTER TABLE stage_runs DROP COLUMN model")
                raw.execute("ALTER TABLE stage_runs DROP COLUMN provider")
                raw.execute("DELETE FROM schema_migrations WHERE version = 13")
                raw.commit()
            finally:
                raw.close()
            migrated = FactoryDB(path)
            migrated.initialize()
            try:
                columns = {
                    str(row["name"])
                    for row in migrated._conn().execute("PRAGMA table_info(stage_runs)").fetchall()
                }
                self.assertIn("model", columns)
                self.assertIn("provider", columns)
                self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
                runs = migrated.list_stage_runs()
                self.assertEqual(round(sum(run.cost_usd for run in runs), 6), 1.25)
                self.assertEqual(runs[0].model, "")
            finally:
                migrated.close()


class AttributionTests(unittest.TestCase):
    def test_first_message_start_and_empty_stream(self) -> None:
        from autofactory.omp_runner import parse_omp_json_stream

        stream = "\n".join(
            [
                '{"type":"message_start","message":{"role":"user","content":[{"type":"text","text":"hi"}]}}',
                '{"type":"message_start","message":{"role":"assistant","provider":"gateway",'
                '"model":"openrouter/deepseek/deepseek-v4.1-flash-1017"}}',
                '{"type":"message_start","message":{"role":"assistant","provider":"other","model":"other/model"}}',
                '{"type":"message_end","message":{"role":"assistant","content":[{"type":"text","text":"{\\"ok\\":true}"}],'
                '"usage":{"input":10,"output":5,"cost":{"total":0.01}}}}',
            ]
        )
        text, cost, tokens_in, tokens_out, model, provider = parse_omp_json_stream(stream)
        self.assertEqual((model, provider), ("openrouter/deepseek/deepseek-v4.1-flash-1017", "gateway"))
        self.assertEqual((tokens_in, tokens_out), (10, 5))
        self.assertAlmostEqual(cost, 0.01)
        self.assertEqual(text, '{"ok":true}')
        self.assertEqual(parse_omp_json_stream("")[4:], ("", ""))

    def test_finish_persists_attribution(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        item = _item(db, "attr")
        run = db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="omp", status="running"
        )
        done = db.finish_stage_run(
            run.id, status="succeeded", cost_usd=0.5, model="m", provider="p", actor="test"
        )
        self.assertEqual((done.model, done.provider), ("m", "p"))
        self.assertEqual(db.get_stage_run(run.id).to_dict()["model"], "m")
        db.close()


class SpendRollupTests(unittest.TestCase):
    """Derived daily/weekly/monthly history: backfill, tick, and the range API."""

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        # initialize() rolls up at wall-clock now; drop those rows for a fixed clock.
        self.db._conn().execute("DELETE FROM spend_rollups")
        self.item = _item(self.db, "rollup")

    def tearDown(self) -> None:
        self.db.close()

    def _rollups(self, bucket: str) -> dict[str, dict]:
        return {
            row["bucket_start"]: row
            for row in self.db.list_spend_rollups(bucket)
        }

    def _approved_gate(self, gate_id: str, *, kind: str, cost: float, resolved: str) -> None:
        self.db._conn().execute(
            "INSERT INTO gates (id, item_id, gate_type, status, summary, details_json, "
            "requested_at, resolved_at, resolved_by) "
            "VALUES (?, ?, ?, 'approved', 'seeded', ?, ?, ?, 'operator')",
            (
                gate_id,
                self.item.id,
                kind,
                json.dumps({
                    "support_class": "owner" if kind == "asset_acquisition" else "technical",
                    "boundary": "spend" if kind == "asset_acquisition" else "",
                    "decision_kind": "spend" if kind == "asset_acquisition" else "",
                    "cost_usd": cost,
                }),
                resolved,
                resolved,
            ),
        )

    def test_backfill_recomputes_every_bucket_and_is_idempotent(self) -> None:
        _run(self.db, self.item, started="2026-12-07T03:00:00.000000Z",
             finished="2026-12-07T04:00:00.000000Z", cost=1.5)
        _run(self.db, self.item, started="2026-12-07T05:00:00.000000Z",
             finished="2026-12-07T06:00:00.000000Z", cost=0.5)
        _run(self.db, self.item, started="2026-12-08T09:00:00.000000Z",
             finished="2026-12-08T09:05:00.000000Z", cost=0.25)
        self._approved_gate("g-owner", kind="asset_acquisition", cost=4.0,
                            resolved="2026-12-07T12:00:00.000000Z")
        self._approved_gate("g-technical", kind="failure_triage", cost=9.0,
                            resolved="2026-12-07T13:00:00.000000Z")

        spend.backfill_rollups(self.db, now="2026-12-08T12:00:00Z")

        day = self._rollups("day")
        self.assertEqual(day["2026-12-07T00:00:00.000000Z"]["spend_usd"], 2.0)
        self.assertEqual(day["2026-12-07T00:00:00.000000Z"]["reserved_usd"], 4.0)
        self.assertEqual(day["2026-12-07T00:00:00.000000Z"]["turn_count"], 2)
        self.assertEqual(day["2026-12-07T00:00:00.000000Z"]["item_count"], 1)
        self.assertEqual(day["2026-12-08T00:00:00.000000Z"]["spend_usd"], 0.25)
        week = self._rollups("week")
        self.assertEqual(week["2026-12-07T00:00:00.000000Z"]["spend_usd"], 2.25)
        self.assertEqual(week["2026-12-07T00:00:00.000000Z"]["turn_count"], 3)
        month = self._rollups("month")
        self.assertEqual(month["2026-12-01T00:00:00.000000Z"]["spend_usd"], 2.25)

        def values(bucket: str) -> dict[str, tuple]:
            return {
                start: (row["spend_usd"], row["reserved_usd"],
                        row["turn_count"], row["item_count"])
                for start, row in self._rollups(bucket).items()
            }

        before = {bucket: values(bucket) for bucket in spend.ROLLUP_BUCKETS}
        spend.backfill_rollups(self.db, now="2026-12-08T12:00:00Z")
        after = {bucket: values(bucket) for bucket in spend.ROLLUP_BUCKETS}
        self.assertEqual(before, after, "a second backfill must converge on the same rows")

    def test_a_tick_refreshes_the_open_bucket(self) -> None:
        _run(self.db, self.item, started="2026-12-08T09:00:00.000000Z",
             finished="2026-12-08T09:05:00.000000Z", cost=0.25)
        spend.backfill_rollups(self.db, now="2026-12-08T09:10:00Z")
        open_row = self._rollups("day")["2026-12-08T00:00:00.000000Z"]
        self.assertEqual(open_row["spend_usd"], 0.25)
        _run(self.db, self.item, started="2026-12-08T11:00:00.000000Z",
             finished="2026-12-08T11:05:00.000000Z", cost=0.5)
        spend.rollup_tick(self.db, now="2026-12-08T12:00:00Z")
        open_row = self._rollups("day")["2026-12-08T00:00:00.000000Z"]
        self.assertEqual((open_row["spend_usd"], open_row["turn_count"]), (0.75, 2))

    def test_two_racing_rollup_passes_converge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = FactoryDB(Path(td) / "factory.db")
            db.initialize()
            db._conn().execute("DELETE FROM spend_rollups")
            try:
                item = _item(db, "race")
                _run(db, item, started="2026-12-07T03:00:00.000000Z",
                     finished="2026-12-07T04:00:00.000000Z", cost=1.0)
                barrier = threading.Barrier(2)
                errors: list[BaseException] = []

                def pass_once() -> None:
                    try:
                        barrier.wait(timeout=5)
                        spend.backfill_rollups(db, now="2026-12-08T12:00:00Z")
                    except BaseException as exc:  # noqa: BLE001 - surfaced below
                        errors.append(exc)

                threads = [threading.Thread(target=pass_once) for _ in range(2)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                self.assertEqual(errors, [])
                rows = {
                    row["bucket_start"]: row for row in db.list_spend_rollups("day")
                }
                self.assertEqual(rows["2026-12-07T00:00:00.000000Z"]["spend_usd"], 1.0)
            finally:
                db.close()

    def test_history_ranges_are_dense_with_the_right_points_and_total(self) -> None:
        _run(self.db, self.item, started="2026-12-08T09:30:00.000000Z",
             finished="2026-12-08T09:35:00.000000Z", cost=0.25)
        _run(self.db, self.item, started="2026-11-20T10:00:00.000000Z",
             finished="2026-11-20T10:05:00.000000Z", cost=1.0)
        _run(self.db, self.item, started="2026-10-05T10:00:00.000000Z",
             finished="2026-10-05T10:05:00.000000Z", cost=4.0)
        spend.backfill_rollups(self.db, now="2026-12-08T12:00:00Z")
        now = "2026-12-08T12:00:00Z"
        expected = {
            "hour": (24, 0.25),
            "day": (30, 1.25),
            "week": (12, 5.25),
            "month": (12, 5.25),
            "quarter": (8, 5.25),
            "year": (5, 5.25),
        }
        for range_name, (points, total) in expected.items():
            with self.subTest(range=range_name):
                body = spend.history(self.db, range_name, now=now)
                self.assertEqual(len(body["points"]), points)
                self.assertEqual(body["bucket"], range_name)
                self.assertAlmostEqual(body["total_usd"], total, places=6)
                self.assertEqual(
                    round(sum(point["spend_usd"] for point in body["points"]), 6), total
                )
                self.assertLess(body["start"], body["end"])
        with self.assertRaises(spend.SpendBudgetError):
            spend.history(self.db, "decade", now=now)

    def test_history_plot_draws_dollar_bars(self) -> None:
        _run(self.db, self.item, started="2026-12-08T09:30:00.000000Z",
             finished="2026-12-08T09:35:00.000000Z", cost=0.25)
        body = spend.history(self.db, "day", now="2026-12-08T12:00:00Z")
        plot = spend.history_plot(body["points"])
        self.assertEqual(len(plot["bars"]), 30)
        self.assertGreater(max(bar["height"] for bar in plot["bars"]), 0.0)
        self.assertEqual(plot["labels"][0]["text"], "$0.25")
        self.assertEqual(plot["labels"][1]["text"], "$0")

    def test_history_falls_back_to_raw_when_a_closed_bucket_is_missing(self) -> None:
        _run(self.db, self.item, started="2026-12-07T03:00:00.000000Z",
             finished="2026-12-07T04:00:00.000000Z", cost=2.0)
        spend.backfill_rollups(self.db, now="2026-12-08T12:00:00Z")
        self.db._conn().execute(
            "DELETE FROM spend_rollups WHERE bucket = 'day' "
            "AND bucket_start = '2026-12-07T00:00:00.000000Z'"
        )
        body = spend.history(self.db, "day", now="2026-12-08T12:00:00Z")
        self.assertAlmostEqual(body["total_usd"], 2.0, places=6)

    def test_an_empty_range_is_all_zeros(self) -> None:
        body = spend.history(self.db, "day", now="2026-12-08T12:00:00Z")
        self.assertEqual(body["total_usd"], 0.0)
        self.assertEqual(len(body["points"]), 30)
        self.assertTrue(all(point["spend_usd"] == 0.0 for point in body["points"]))
        plot = spend.history_plot(body["points"])
        self.assertTrue(all(bar["height"] == 0.0 for bar in plot["bars"]))

    def test_history_api_returns_the_payload_and_rejects_unknown_ranges(self) -> None:
        _run(self.db, self.item, started="2026-12-09T09:30:00.000000Z",
             finished="2026-12-09T09:35:00.000000Z", cost=0.25)
        api = FactoryAPI(self.db)
        body = api.handle("GET", "/api/spend/history?range=quarter").body
        self.assertEqual(body["bucket"], "quarter")
        self.assertEqual(len(body["points"]), 8)
        self.assertEqual(body["source_bucket"], "month")
        default = api.handle("GET", "/api/spend/history").body
        self.assertEqual(default["range"], "day")
        self.assertEqual(len(default["points"]), 30)
        bad = api.handle("GET", "/api/spend/history?range=decade")
        self.assertEqual(bad.status, 400)


if __name__ == "__main__":
    unittest.main()
