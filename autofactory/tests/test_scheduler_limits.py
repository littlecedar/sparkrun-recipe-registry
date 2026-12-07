"""Live scheduler limits: config defaults, JSON overlay, enforcement, surfaces."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from autofactory import health
from autofactory.api import FactoryAPI
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.limits import (
    MAX_LIMIT,
    EffectiveLimits,
    LimitsError,
    LimitsStore,
    parse_limits,
)
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.scheduler import FactoryScheduler
from tests.support import FactoryTestServer


def _production_item(db: FactoryDB, title: str):
    return db.create_item(
        kind=ItemKind.MODEL,
        title=title,
        stage=Stage.FIT_ASSESSMENT,
        status=ItemStatus.QUEUED,
    )


def _support_item(db: FactoryDB, title: str):
    return db.create_item(kind=ItemKind.MODEL, title=title, track=Track.SUPPORT)


class LimitsStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "scheduler-limits.json"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_config_defaults_apply_with_unset_caps_unlimited(self) -> None:
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        effective = store.refresh()
        self.assertEqual(effective.max_parallel_runs, 4)
        self.assertEqual(store.source(), "config")
        self.assertIsNone(effective.track_cap(Track.SUPPORT))
        self.assertIsNone(effective.stage_cap("authoring"))
        self.assertIsNone(store.file_error())

    def test_file_overlay_wins_and_normalizes_aliases(self) -> None:
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write(
            {
                "max_parallel_runs": 6,
                "stages": {"pre-production": 2, "inclusion": 3, "troubleshooting": 1},
                "tracks": {"support": 2},
            }
        )
        effective = store.refresh()
        self.assertEqual(effective.max_parallel_runs, 6)
        self.assertEqual(effective.stage_cap("pre_production"), 2)
        self.assertEqual(effective.stage_cap("inclusion_assessment"), 3)
        self.assertEqual(effective.stage_cap("troubleshooting"), 1)
        self.assertEqual(effective.track_cap(Track.SUPPORT), 2)
        self.assertEqual(store.source(), "file")
        self.assertEqual(json.loads(self.path.read_text())["max_parallel_runs"], 6)

    def test_malformed_file_keeps_last_good_values_and_surfaces_the_error(self) -> None:
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"max_parallel_runs": 6})
        self.assertEqual(store.refresh().max_parallel_runs, 6)

        self.path.write_text('{"max_parallel_runs": 6', encoding="utf-8")
        effective = store.refresh()
        self.assertEqual(effective.max_parallel_runs, 6)
        self.assertIn("scheduler-limits.json", store.file_error() or "")
        self.assertEqual(store.source(), "file")

        self.path.write_text('{"max_parallel_runs": 3}', encoding="utf-8")
        self.assertEqual(store.refresh().max_parallel_runs, 3)
        self.assertIsNone(store.file_error())

    def test_invalid_documents_are_rejected_whole(self) -> None:
        with self.assertRaises(LimitsError):
            parse_limits({"stages": {"nope": 1}})
        with self.assertRaises(LimitsError):
            parse_limits({"stages": {"authoring": -1}})
        with self.assertRaises(LimitsError):
            parse_limits({"max_parallel_runs": True})
        with self.assertRaises(LimitsError):
            parse_limits({"max_parallel_runs": MAX_LIMIT + 1})
        with self.assertRaises(LimitsError):
            parse_limits({"tracks": {"bogus": 1}})
        # A bad file never replaces the last good overlay.
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"stages": {"authoring": 2}})
        self.path.write_text('{"stages": {"authoring": "two"}}', encoding="utf-8")
        self.assertEqual(store.refresh().stage_cap("authoring"), 2)
        self.assertIsNotNone(store.file_error())

    def test_effective_limits_dataclass_defaults(self) -> None:
        self.assertIsNone(EffectiveLimits(4).stage_cap("authoring"))
        self.assertIsNone(EffectiveLimits(4).track_cap(Track.PRODUCTION))


class SchedulerLimitEnforcementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "scheduler-limits.json"

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _scheduler(self, store: LimitsStore, **kwargs) -> FactoryScheduler:
        kwargs.setdefault("stage_handlers", {Stage.FIT_ASSESSMENT: lambda item: None})
        return FactoryScheduler(self.db, limits_store=store, **kwargs)

    def test_stage_cap_blocks_dispatch_and_default_is_unlimited(self) -> None:
        first, second = (_production_item(self.db, f"P{i}") for i in range(2))
        unlimited = self._scheduler(LimitsStore(self.path, default_max_parallel_runs=4))
        report = unlimited.tick(max_dispatches=4)
        self.assertEqual(set(report.dispatched), {first.id, second.id})
        for item in self.db.list_items(status=ItemStatus.RUNNING.value):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )

        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"stages": {"fit_assessment": 1}})
        report = self._scheduler(store).tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 1)
        blocked = second.id if report.dispatched[0] == first.id else first.id
        self.assertEqual(
            report.skipped_reasons[blocked], "at_stage_limit:fit_assessment"
        )

    def test_upward_change_dispatches_next_tick_and_counts_active_work(self) -> None:
        first, second = (_production_item(self.db, f"P{i}") for i in range(2))
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"stages": {"fit_assessment": 1}})
        scheduler = self._scheduler(store)
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 1)
        remaining = second if report.dispatched == (first.id,) else first

        store.write({"stages": {"fit_assessment": 2}})
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, (remaining.id,))

    def test_downward_change_stops_new_starts_without_killing_running_work(self) -> None:
        items = [_production_item(self.db, f"P{i}") for i in range(3)]
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"stages": {"fit_assessment": 2}})
        scheduler = self._scheduler(store)
        first_tick = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(first_tick.dispatched), 2)
        waiting = [item for item in items if item.id not in first_tick.dispatched]

        store.write({"stages": {"fit_assessment": 1}})
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertEqual(
            report.skipped_reasons[waiting[0].id], "at_stage_limit:fit_assessment"
        )
        running = {item.id for item in self.db.list_items(status=ItemStatus.RUNNING.value)}
        self.assertEqual(len(running), 2)

    def test_production_track_cap_is_enforced(self) -> None:
        first, second = (_production_item(self.db, f"P{i}") for i in range(2))
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"tracks": {"production": 1}})
        report = self._scheduler(store).tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 1)
        blocked = second.id if report.dispatched[0] == first.id else first.id
        self.assertEqual(report.skipped_reasons[blocked], "at_track_limit:production")

    def test_support_track_cap_layers_over_the_slot_budget(self) -> None:
        first, second = (_support_item(self.db, f"S{i}") for i in range(2))
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"tracks": {"support": 1}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
            support_max_runs=2,
            support_starvation_s=0.0,
            support_overflow_runs=0,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.support_dispatched), 1)
        blocked = second.id if report.support_dispatched[0] == first.id else first.id
        self.assertEqual(report.skipped_reasons[blocked], "at_track_limit:support")

    def test_global_cap_is_enforced_with_a_negative_control(self) -> None:
        for idx in range(4):
            _production_item(self.db, f"P{idx}")
        unbounded = self._scheduler(
            LimitsStore(self.path, default_max_parallel_runs=4), dispatch_slots_fn=lambda: 4
        )
        self.assertEqual(len(unbounded.tick(max_dispatches=4).dispatched), 4)
        for item in self.db.list_items(status=ItemStatus.RUNNING.value):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )

        capped = self._scheduler(
            LimitsStore(self.path, default_max_parallel_runs=2), dispatch_slots_fn=lambda: 4
        )
        self.assertEqual(len(capped.tick(max_dispatches=4).dispatched), 2)

    def test_zero_cap_fails_closed_and_is_surfaced(self) -> None:
        item = _production_item(self.db, "P0")
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"stages": {"fit_assessment": 0}})
        scheduler = self._scheduler(store)
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertEqual(
            report.skipped_reasons[item.id], "at_stage_limit:fit_assessment"
        )
        self.assertIn("stage.fit_assessment", scheduler.limits_report()["zero_caps"])

        global_store = LimitsStore(
            self.path.with_name("global-limits.json"), default_max_parallel_runs=4
        )
        global_store.write({"max_parallel_runs": 0})
        global_scheduler = self._scheduler(global_store)
        report = global_scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertIn(
            "max_parallel_runs", global_scheduler.limits_report()["zero_caps"]
        )

    def test_report_counts_match_live_db_state(self) -> None:
        _production_item(self.db, "P0")
        _production_item(self.db, "P1")
        store = LimitsStore(self.path, default_max_parallel_runs=4)
        store.write({"stages": {"fit_assessment": 1}})
        scheduler = self._scheduler(store)
        report = scheduler.tick(max_dispatches=4)
        limits = scheduler.limits_report()
        self.assertEqual(limits["counts"]["stages"].get("fit_assessment"), 1)
        self.assertEqual(limits["counts"]["tracks"].get("production"), 1)
        self.assertEqual(limits["counts"]["total"], 1)
        self.assertEqual(limits["stages"], {"fit_assessment": 1})
        self.assertEqual(limits["source"], "file")

        snap = health.snapshot(self.db, scheduler_limits=limits)
        self.assertEqual(snap["scheduler_limits"]["counts"], limits["counts"])
        self.assertIn("held by scheduler cap", snap["banner"])
        self.assertEqual(limits["at_limit"], {"at_stage_limit:fit_assessment": 1})
        self.assertEqual(len(report.dispatched), 1)

    def test_health_banner_stays_clean_when_no_cap_is_holding_work(self) -> None:
        limits = LimitsStore(self.path, default_max_parallel_runs=4)
        report = self._scheduler(limits).limits_report()
        snap = health.snapshot(self.db, scheduler_limits=report)
        self.assertNotIn("scheduler cap", snap["banner"])


class SchedulerLimitsAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "scheduler-limits.json"
        self.store = LimitsStore(self.path, default_max_parallel_runs=4)
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
            limits_store=self.store,
        )
        self.api = FactoryAPI(self.db, scheduler=self.scheduler)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_get_and_put_limits_with_validation_and_audit(self) -> None:
        response = self.api.handle("GET", "/api/scheduler/limits")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["max_parallel_runs"], 4)
        self.assertEqual(response.body["source"], "config")

        response = self.api.handle(
            "PUT",
            "/api/scheduler/limits",
            {
                "actor": "tester",
                "limits": {
                    "max_parallel_runs": 6,
                    "stages": {"pre-production": 2},
                    "tracks": {"support": 1},
                },
            },
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["max_parallel_runs"], 6)
        self.assertEqual(response.body["stages"], {"pre_production": 2})
        self.assertEqual(response.body["tracks"], {"support": 1})
        written = json.loads(self.path.read_text())
        self.assertEqual(written["max_parallel_runs"], 6)

        events = self.db.list_recent_events(
            entity_type="scheduler", entity_id="scheduler", limit=10
        )
        audit = [e for e in events if e.event_type == "scheduler.limits_updated"]
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0].actor, "tester")
        self.assertEqual(audit[0].payload["limits"]["max_parallel_runs"], 6)

        before = self.path.read_text()
        response = self.api.handle(
            "PUT", "/api/scheduler/limits", {"limits": {"stages": {"bogus": 2}}}
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(self.path.read_text(), before)

        response = self.api.handle("PUT", "/api/scheduler/limits", {"limits": -1})
        self.assertEqual(response.status, 400)

    def test_limits_endpoints_refuse_without_a_scheduler(self) -> None:
        bare = FactoryAPI(self.db)
        self.assertEqual(bare.handle("GET", "/api/scheduler/limits").status, 409)
        self.assertEqual(
            bare.handle("PUT", "/api/scheduler/limits", {"limits": {}}).status, 409
        )


class SchedulerLimitsCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "scheduler-limits.json"
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
            limits_store=LimitsStore(self.path, default_max_parallel_runs=4),
        )
        self.api = FactoryAPI(self.db, scheduler=self.scheduler)
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    def _run_cli(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.srv.base_url, *args])
        return rc, buf.getvalue()

    def test_get_then_set_via_cli(self) -> None:
        rc, out = self._run_cli("scheduler", "limits", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["max_parallel_runs"], 4)

        rc, out = self._run_cli(
            "scheduler",
            "limits",
            "--set",
            "stage.fit_assessment=2",
            "--set",
            "max_parallel=6",
            "--json",
        )
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertEqual(payload["max_parallel_runs"], 6)
        self.assertEqual(payload["stages"], {"fit_assessment": 2})
        self.assertEqual(json.loads(self.path.read_text())["stages"], {"fit_assessment": 2})

        rc, out = self._run_cli("scheduler", "limits", "--set", "track.support=2", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["tracks"], {"support": 2})

    def test_bad_set_fails_with_a_usage_error(self) -> None:
        rc, _ = self._run_cli("scheduler", "limits", "--set", "stage.nope=2")
        self.assertEqual(rc, 1)
        rc, _ = self._run_cli("scheduler", "limits", "--set", "max_parallel")
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()