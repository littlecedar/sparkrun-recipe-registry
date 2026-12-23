"""Live scheduler limits: config defaults, JSON overlay, enforcement, surfaces."""

from __future__ import annotations

import contextlib
import io
import json
import time
from pathlib import Path
import tempfile
import unittest
from typing import Any

from autofactory import health
from autofactory.api import FactoryAPI
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.budgets import BudgetStore
from autofactory.limits import (
    MAX_LIMIT,
    CapsView,
    LimitsError,
    SchedulerLimits,
    parse_limits,
)
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.scheduler import FactoryScheduler
from tests.support import FactoryTestServer, make_test_fleet_config


def _production_item(db: FactoryDB, title: str):
    return db.create_item(
        kind=ItemKind.MODEL,
        title=title,
        stage=Stage.FIT_ASSESSMENT,
        status=ItemStatus.QUEUED,
    )


def _support_item(db: FactoryDB, title: str):
    return db.create_item(kind=ItemKind.MODEL, title=title, track=Track.SUPPORT)


def _merge_job(db: FactoryDB, number: int):
    """A merge job requested through the board's own path (source item + job)."""
    db.create_item(
        kind=ItemKind.MODEL,
        title=f"PR source {number}",
        item_id=f"item-src-{number}",
        # Held on the discovery track: the source card is a stand-in, not work
        # this test wants the scheduler to dispatch.
        track=Track.DISCOVERY,
        source="discovery",
        pr_url=f"https://github.com/example/repo/pull/{number}",
        pr_branch=f"autofactory/item-src-{number}",
        actor="test",
    )
    item_id = db.request_pr_merge(number, requester="test")["item_id"]
    return db.get_item(item_id)


def _view(path: Path, **kwargs: Any) -> CapsView:
    """A caps view over the one live budget document at ``path``."""
    max_cap = int(kwargs.get("max_cap", MAX_LIMIT))
    return CapsView(BudgetStore(Path(path), max_cap=max_cap), **kwargs)


def _repair_card(db: FactoryDB, number: int, *, stage: Stage = Stage.BACKLOG):
    """The merge-fix maintenance card the merge code writes for one PR."""
    return db.create_item(
        kind=ItemKind.MAINTENANCE,
        title=f"Fix PR {number}",
        item_id=f"item-merge-fix-pr-{number}",
        track=Track.SUPPORT,
        source="maintenance",
        stage=stage,
        status=ItemStatus.QUEUED,
        spec={
            "merge_fix": {
                "pr_number": number,
                "merge_item_id": f"item-merge-{number}",
                "head_branch": f"branch-{number}",
            }
        },
    )


class CapsViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "budget.json"

    def tearDown(self) -> None:
        self._td.cleanup()

    def _store(self) -> CapsView:
        return _view(self.path, default_global_total=4, default_support_cap=2)

    def test_config_defaults_apply_with_one_track_lever_each(self) -> None:
        store = self._store()
        limits = store.resolve()
        self.assertEqual(limits.global_total, 4)
        self.assertEqual(store.source(), "config")
        self.assertEqual(limits.track_cap(Track.SUPPORT), 2)
        self.assertEqual(limits.track_cap(Track.PRODUCTION), 4)
        self.assertIsNone(limits.stage_cap("authoring"))
        self.assertIsNone(limits.merge_repair)
        self.assertIsNone(limits.merge_lane_cap)
        self.assertIsNone(store.file_error())

    def test_file_overlay_wins_and_normalizes_aliases(self) -> None:
        store = self._store()
        store.write(
            {
                "max_parallel_runs": 6,
                "stages": {"pre-production": 2, "inclusion": 3, "troubleshooting": 1},
                "tracks": {"support": 2},
            }
        )
        limits = store.resolve()
        self.assertEqual(limits.global_total, 6)
        self.assertEqual(limits.stage_cap("pre_production"), 2)
        self.assertEqual(limits.stage_cap("inclusion_assessment"), 3)
        self.assertEqual(limits.stage_cap("troubleshooting"), 1)
        self.assertEqual(limits.track_cap(Track.SUPPORT), 2)
        self.assertEqual(limits.track_cap(Track.PRODUCTION), 6)
        self.assertEqual(store.source(), "file")
        self.assertEqual(
            json.loads(self.path.read_text())["caps"]["max_parallel_runs"], 6
        )

    def test_malformed_file_keeps_last_good_values_and_surfaces_the_error(self) -> None:
        store = self._store()
        store.write({"max_parallel_runs": 6})
        self.assertEqual(store.resolve().global_total, 6)

        self.path.write_text('{"caps": {"max_parallel_runs": 6', encoding="utf-8")
        limits = store.resolve()
        self.assertEqual(limits.global_total, 6)
        self.assertIn("budget.json", store.file_error() or "")
        self.assertEqual(store.source(), "file")

        self.path.write_text('{"caps": {"max_parallel_runs": 3}}', encoding="utf-8")
        self.assertEqual(store.resolve().global_total, 3)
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
        store = self._store()
        store.write({"stages": {"authoring": 2}})
        self.path.write_text(
            '{"caps": {"stages": {"authoring": "two"}}}', encoding="utf-8"
        )
        self.assertEqual(store.resolve().stage_cap("authoring"), 2)
        self.assertIsNotNone(store.file_error())

    def test_resolved_limits_carry_both_tracks_with_zero_valid(self) -> None:
        limits = SchedulerLimits(
            global_total=4, tracks={"production": 4, "support": 0}
        )
        self.assertIsNone(limits.stage_cap("authoring"))
        self.assertEqual(limits.track_cap(Track.PRODUCTION), 4)
        self.assertEqual(limits.track_cap(Track.SUPPORT), 0)

    def test_merge_repair_is_a_top_level_lever(self) -> None:
        self.assertEqual(parse_limits({"merge_repair": 2}), {"merge_repair": 2})
        self.assertEqual(parse_limits({"merge_repair": 0}), {"merge_repair": 0})
        self.assertEqual(parse_limits({"merge_repair": None}), {"merge_repair": None})
        for bad in (-1, True, "two", MAX_LIMIT + 1):
            with self.assertRaises(LimitsError) as caught:
                parse_limits({"merge_repair": bad})
            self.assertIn("merge_repair", str(caught.exception))
        store = self._store()
        store.write({"merge_repair": 2})
        self.assertEqual(store.resolve().merge_repair, 2)
        store.write({"merge_repair": None})
        self.assertIsNone(store.resolve().merge_repair)
        # A bad value rejects the whole document and leaves the last good file.
        with self.assertRaises(LimitsError):
            store.write({"max_parallel_runs": 6, "merge_repair": -1})
        self.assertEqual(
            json.loads(self.path.read_text())["caps"], {"merge_repair": None}
        )

    def test_merge_lane_cap_is_an_optional_top_level_lever(self) -> None:
        self.assertEqual(parse_limits({"merge_lane_cap": 2}), {"merge_lane_cap": 2})
        self.assertEqual(parse_limits({"merge_lane_cap": None}), {"merge_lane_cap": None})
        # 0 has no stop meaning for merges; negatives and junk refuse by name.
        for bad in (0, -1, True, "two", MAX_LIMIT + 1):
            with self.assertRaises(LimitsError) as caught:
                parse_limits({"merge_lane_cap": bad})
            self.assertIn("merge_lane_cap", str(caught.exception))
        store = _view(
            self.path,
            default_global_total=4,
            default_support_cap=2,
            default_merge_lane_cap=3,
        )
        self.assertEqual(store.resolve().merge_lane_cap, 3)
        store.write({"merge_lane_cap": 2})
        self.assertEqual(store.resolve().merge_lane_cap, 2)
        store.write({"merge_lane_cap": None})
        self.assertIsNone(store.resolve().merge_lane_cap)


class SchedulerLimitEnforcementTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "budget.json"

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _scheduler(self, store: CapsView, **kwargs) -> FactoryScheduler:
        kwargs.setdefault("stage_handlers", {Stage.FIT_ASSESSMENT: lambda item: None})
        return FactoryScheduler(self.db, caps_view=store, **kwargs)

    def test_stage_cap_blocks_dispatch_and_default_is_unlimited(self) -> None:
        first, second = (_production_item(self.db, f"P{i}") for i in range(2))
        unlimited = self._scheduler(_view(self.path, default_global_total=4, default_support_cap=2))
        report = unlimited.tick(max_dispatches=4)
        self.assertEqual(set(report.dispatched), {first.id, second.id})
        for item in self.db.list_items(status=ItemStatus.RUNNING.value):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )

        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"stages": {"fit_assessment": 1}})
        report = self._scheduler(store).tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 1)
        blocked = second.id if report.dispatched[0] == first.id else first.id
        self.assertEqual(
            report.skipped_reasons[blocked], "at_stage_limit:fit_assessment"
        )

    def test_upward_change_dispatches_next_tick_and_counts_active_work(self) -> None:
        first, second = (_production_item(self.db, f"P{i}") for i in range(2))
        store = _view(self.path, default_global_total=4, default_support_cap=2)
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
        store = _view(self.path, default_global_total=4, default_support_cap=2)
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
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"tracks": {"production": 1}})
        report = self._scheduler(store).tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 1)
        blocked = second.id if report.dispatched[0] == first.id else first.id
        self.assertEqual(report.skipped_reasons[blocked], "at_track_limit:production")

    def test_support_track_cap_is_the_only_support_lever(self) -> None:
        first, second = (_support_item(self.db, f"S{i}") for i in range(2))
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"tracks": {"support": 1}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.support_dispatched), 1)
        blocked = second.id if report.support_dispatched[0] == first.id else first.id
        self.assertEqual(report.skipped_reasons[blocked], "at_track_limit:support")
        self.assertEqual(list(report.skipped_reasons), [blocked])

    def test_support_cap_three_dispatches_three(self) -> None:
        for idx in range(4):
            _support_item(self.db, f"S{idx}")
        store = _view(self.path, default_global_total=4, default_support_cap=3)
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.support_dispatched), 3)
        self.assertEqual(
            list(report.skipped_reasons.values()), ["at_track_limit:support"]
        )

    def test_legacy_support_pair_seeds_the_same_default_cap(self) -> None:
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
            support_max_runs=2,
            support_overflow_runs=1,
        )
        self.assertEqual(scheduler.limits_report()["tracks"]["support"], 3)

    def test_merge_lane_is_exempt_from_the_support_track_cap(self) -> None:
        _support_item(self.db, "S0")
        _support_item(self.db, "S1")
        store = _view(self.path, default_global_total=4, default_support_cap=1)
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        first = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(first.support_dispatched), 1, "the support cap is full")
        merge = _merge_job(self.db, 1)

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (merge.id,))
        self.assertIs(self.db.get_item(merge.id).status, ItemStatus.RUNNING)
        counts = scheduler.limits_report()["counts"]
        self.assertEqual(counts["tracks"]["support"], 1, "the merge is not support work")
        self.assertEqual(counts["stages"].get("backlog"), 1)
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["merge"], 1)

    def test_one_merge_runs_at_a_time_when_capped_to_one(self) -> None:
        first = _merge_job(self.db, 1)
        second = _merge_job(self.db, 2)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"merge_lane_cap": 1})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (first.id,))
        self.assertEqual(report.skipped_reasons[second.id], "at_merge_lane_limit")
        self.assertEqual(scheduler.limits_report()["binding"], "at_merge_lane_limit")
        self.assertEqual(scheduler.limits_report()["merge_lane"], "capped")

    def test_merge_lane_cap_two_still_dispatches_single_flight(self) -> None:
        jobs = [_merge_job(self.db, number) for number in (1, 2, 3)]
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"merge_lane_cap": 2})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (jobs[0].id,))
        for job in jobs[1:]:
            self.assertEqual(report.skipped_reasons[job.id], "merge_in_flight")
            self.assertIs(self.db.get_item(job.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_item(jobs[0].id).status, ItemStatus.RUNNING)

    def test_unlimited_merge_lane_dispatches_single_flight_not_ten(self) -> None:
        jobs = [_merge_job(self.db, number) for number in range(1, 11)]
        store = _view(self.path, default_global_total=16, default_support_cap=2)
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        # Absent key, then an explicit null: both are unlimited, but dispatch is
        # single-flight so the other nine queued jobs do not transition.
        for payload in ({}, {"merge_lane_cap": None}):
            store.write(payload)
            report = scheduler.tick(max_dispatches=20)
            self.assertEqual(len(report.support_dispatched), 1)
            winner = report.support_dispatched[0]
            self.assertNotIn("at_merge_lane_limit", report.skipped_reasons.values())
            for job in jobs:
                if job.id == winner:
                    self.assertIs(self.db.get_item(job.id).status, ItemStatus.RUNNING)
                else:
                    self.assertEqual(report.skipped_reasons[job.id], "merge_in_flight")
                    self.assertIs(self.db.get_item(job.id).status, ItemStatus.QUEUED)
            limits = scheduler.limits_report()
            self.assertEqual(limits["counts"]["merge"], 1)
            self.assertIsNone(limits["merge_lane_cap"])
            self.assertEqual(limits["merge_lane"], "unlimited")
            self.db.transition_item(
                winner,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )

    def test_a_full_global_cap_does_not_hold_the_merge_lane(self) -> None:
        for idx in range(2):
            _production_item(self.db, f"P{idx}")
        store = _view(self.path, default_global_total=2, default_support_cap=1)
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        self.assertEqual(len(scheduler.tick(max_dispatches=4).dispatched), 2)
        merge = _merge_job(self.db, 1)

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (merge.id,))
        self.assertIs(self.db.get_item(merge.id).status, ItemStatus.RUNNING)

    def test_merge_dispatches_with_the_support_track_zeroed(self) -> None:
        ordinary = _support_item(self.db, "S0")
        merge = _merge_job(self.db, 1)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"tracks": {"support": 0}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (merge.id,))
        self.assertEqual(report.skipped_reasons[ordinary.id], "at_track_limit:support")
        self.assertIs(self.db.get_item(merge.id).status, ItemStatus.RUNNING)

    def test_repair_dispatches_on_a_zeroed_support_track(self) -> None:
        # Negative control: HEAD answers at_track_limit:support for this card.
        repair = _repair_card(self.db, 1)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"tracks": {"support": 0}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (repair.id,))
        self.assertNotIn(repair.id, report.skipped_reasons)
        limits = scheduler.limits_report()
        self.assertIsNone(limits["merge_repair"])
        self.assertEqual(limits["repair_cap"], "unlimited")
        self.assertEqual(limits["counts"]["tracks"]["support"], 0)
        self.assertNotIn("backlog", limits["counts"]["stages"])
        self.assertEqual(limits["counts"]["total"], 1)
        self.assertEqual(limits["counts"]["repair"], 1)

    def test_repair_cap_admits_one_and_the_second_waits(self) -> None:
        first = _repair_card(self.db, 1)
        second = _repair_card(self.db, 2)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"merge_repair": 1})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (first.id,))
        self.assertEqual(report.skipped_reasons[second.id], "at_repair_limit")
        limits = scheduler.limits_report()
        self.assertEqual(limits["at_limit"], {"at_repair_limit": 1})
        self.assertEqual(limits["binding"], "at_repair_limit")
        self.db.transition_item(
            first.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, (second.id,))
        self.assertEqual(scheduler.limits_report()["counts"]["repair"], 1)

    def test_unlimited_repair_cap_never_refuses_ten_running(self) -> None:
        cards = [_repair_card(self.db, number) for number in range(1, 11)]
        store = _view(self.path, default_global_total=16, default_support_cap=2)
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        # Absent key, then an explicit null: both are unlimited.
        for payload in ({}, {"merge_repair": None}):
            store.write(payload)
            report = scheduler.tick(max_dispatches=20)
            self.assertEqual(set(report.support_dispatched), {card.id for card in cards})
            self.assertNotIn("at_repair_limit", report.skipped_reasons.values())
            self.assertEqual(scheduler.limits_report()["counts"]["repair"], 10)
            for card in cards:
                self.db.transition_item(
                    card.id,
                    to_status=ItemStatus.QUEUED,
                    expected_status=ItemStatus.RUNNING,
                    actor="test",
                )

    def test_repair_cap_two_dispatches_two_and_skips_a_third(self) -> None:
        cards = [_repair_card(self.db, number) for number in range(1, 4)]
        store = _view(self.path, default_global_total=16, default_support_cap=2)
        store.write({"merge_repair": 2})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=20)

        self.assertEqual(len(report.support_dispatched), 2)
        blocked = next(card for card in cards if card.id not in report.support_dispatched)
        self.assertEqual(report.skipped_reasons[blocked.id], "at_repair_limit")
        self.assertEqual(scheduler.limits_report()["repair_cap"], "capped")

    def test_zero_repair_cap_stops_repairs_but_not_merges(self) -> None:
        repair = _repair_card(self.db, 1)
        merge = _merge_job(self.db, 2)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"tracks": {"support": 0}, "merge_repair": 0})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (merge.id,))
        self.assertEqual(report.skipped_reasons[repair.id], "at_repair_limit")
        self.assertIn("merge_repair", scheduler.limits_report()["zero_caps"])
        self.assertIs(self.db.get_item(repair.id).status, ItemStatus.QUEUED)

    def test_overall_cap_binds_repairs(self) -> None:
        repair = _repair_card(self.db, 1)
        production = _production_item(self.db, "P0")
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"max_parallel_runs": 1, "tracks": {"support": 0}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.dispatched, (repair.id,))
        self.assertIs(self.db.get_item(production.id).status, ItemStatus.QUEUED)
        self.assertEqual(scheduler.limits_report()["binding"], "global")

    def test_one_repair_and_production_both_dispatch(self) -> None:
        repair = _repair_card(self.db, 1)
        production = _production_item(self.db, "P0")
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"max_parallel_runs": 2, "tracks": {"support": 0}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(set(report.dispatched), {repair.id, production.id})
        counts = scheduler.limits_report()["counts"]
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["repair"], 1)
        self.assertEqual(counts["tracks"]["production"], 1)
        self.assertEqual(counts["tracks"]["support"], 0)

    def test_support_off_keeps_only_merge_jobs_on_the_support_track(self) -> None:
        ordinary = _support_item(self.db, "S0")
        repair = _repair_card(self.db, 2)
        merge = _merge_job(self.db, 1)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        scheduler = self._scheduler(
            store,
            support_dispatch=False,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        self.assertEqual(scheduler.missing_support_handlers, ())

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, (merge.id,))
        self.assertNotIn(ordinary.id, report.skipped_reasons)
        self.assertNotIn(repair.id, report.skipped_reasons)
        self.assertIs(self.db.get_item(ordinary.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_item(repair.id).status, ItemStatus.QUEUED)

    def test_missing_backlog_handler_surfaces_when_support_is_off(self) -> None:
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        scheduler = self._scheduler(store, support_dispatch=False)
        self.assertEqual(scheduler.missing_support_handlers, ("backlog",))

    def test_tick_resolves_limits_once(self) -> None:
        class _CountingStore(CapsView):
            calls = 0

            def resolve(self):  # type: ignore[override]
                self.calls += 1
                return super().resolve()

        _production_item(self.db, "P0")
        store = _CountingStore(
            BudgetStore(self.path), default_global_total=4, default_support_cap=2
        )
        self._scheduler(store).tick(max_dispatches=4)
        self.assertEqual(store.calls, 1)

    def test_global_cap_is_enforced_with_a_negative_control(self) -> None:
        for idx in range(4):
            _production_item(self.db, f"P{idx}")
        unbounded = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=2), dispatch_slots_fn=lambda: 4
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
            _view(self.path, default_global_total=2, default_support_cap=2), dispatch_slots_fn=lambda: 4
        )
        self.assertEqual(len(capped.tick(max_dispatches=4).dispatched), 2)

    def test_global_cap_binds_total_with_no_double_counted_skip(self) -> None:
        for idx in range(3):
            _production_item(self.db, f"P{idx}")
        store = _view(self.path, default_global_total=2, default_support_cap=2)
        scheduler = self._scheduler(store)
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 2)
        self.assertEqual(report.skipped_reasons, {})
        limits = scheduler.limits_report()
        self.assertEqual(limits["counts"]["total"], 2)
        self.assertEqual(limits["binding"], "global")

    def test_zero_cap_fails_closed_and_is_surfaced(self) -> None:
        item = _production_item(self.db, "P0")
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"stages": {"fit_assessment": 0}})
        scheduler = self._scheduler(store)
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertEqual(
            report.skipped_reasons[item.id], "at_stage_limit:fit_assessment"
        )
        self.assertIn("stage.fit_assessment", scheduler.limits_report()["zero_caps"])

        global_store = _view(
            self.path.with_name("global-limits.json"),
            default_global_total=4,
            default_support_cap=2,
        )
        global_store.write({"max_parallel_runs": 0})
        global_scheduler = self._scheduler(global_store)
        report = global_scheduler.tick(max_dispatches=4)
        self.assertEqual(report.dispatched, ())
        self.assertIn(
            "max_parallel_runs", global_scheduler.limits_report()["zero_caps"]
        )

    def test_live_zero_stage_caps_block_ordinary_stage_dispatch(self) -> None:
        perf = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Perf",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Verify",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            status=ItemStatus.QUEUED,
        )
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"stages": {"performance_assessment": 0, "verifying": 0}})
        scheduler = FactoryScheduler(
            self.db,
            caps_view=store,
            support_dispatch=True,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: lambda item: None},
            support_handlers={Stage.VERIFYING: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.dispatched, ())
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(
            report.skipped_reasons[perf.id],
            "at_stage_limit:performance_assessment",
        )
        self.assertEqual(
            report.skipped_reasons[support.id],
            "at_stage_limit:verifying",
        )

    def test_zero_stage_cap_blocks_queued_no_run_forced_turn_dispatch(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Perf",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.update_item(
            item.id,
            expected_version=item.version,
            actor="test",
            spec={
                **(item.spec if isinstance(item.spec, dict) else {}),
                "wait_force_turn": {
                    "at": "2026-12-23T00:00:00Z",
                    "since": "2026-12-22T00:00:00Z",
                    "state": "queued_no_run",
                },
            },
        )
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"stages": {"performance_assessment": 0}})
        scheduler = self._scheduler(
            store,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.dispatched, ())
        self.assertEqual(
            report.skipped_reasons[item.id],
            "at_stage_limit:performance_assessment",
        )
        saved = self.db.get_item(item.id)
        self.assertIs(saved.status, ItemStatus.QUEUED)
        self.assertIn("wait_force_turn", saved.spec)

    def test_zero_stage_cap_blocks_merge_repair_exemption(self) -> None:
        backlog = _repair_card(self.db, 1, stage=Stage.BACKLOG)
        verifying = _repair_card(self.db, 2, stage=Stage.VERIFYING)
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"stages": {"backlog": 0, "verifying": 0}})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={
                Stage.BACKLOG: lambda item: None,
                Stage.VERIFYING: lambda item: None,
            },
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(
            report.skipped_reasons[backlog.id],
            "at_stage_limit:backlog",
        )
        self.assertEqual(
            report.skipped_reasons[verifying.id],
            "at_stage_limit:verifying",
        )
        self.assertIs(self.db.get_item(backlog.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_item(verifying.id).status, ItemStatus.QUEUED)

    def test_nonzero_stage_cap_keeps_forced_turn_and_repair_bypasses(self) -> None:
        first, forced = (
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Perf {index}",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            for index in range(2)
        )
        ordinary = _support_item(self.db, "S0")
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write(
            {"stages": {"performance_assessment": 1, "backlog": 1}}
        )
        scheduler = FactoryScheduler(
            self.db,
            caps_view=store,
            support_dispatch=True,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: lambda item: None},
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        first_tick = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(first_tick.dispatched), 2)
        self.assertIn(ordinary.id, first_tick.dispatched)
        self.assertEqual(
            set(first_tick.dispatched) & {first.id, forced.id},
            {first.id if first.id in first_tick.dispatched else forced.id},
        )
        waiting = forced if first.id in first_tick.dispatched else first
        self.db.update_item(
            waiting.id,
            expected_version=waiting.version,
            actor="test",
            spec={
                **(waiting.spec if isinstance(waiting.spec, dict) else {}),
                "wait_force_turn": {
                    "at": "2026-12-23T00:00:00Z",
                    "since": "2026-12-22T00:00:00Z",
                    "state": "queued_no_run",
                },
            },
        )
        repair = _repair_card(self.db, 3)

        second_tick = scheduler.tick(max_dispatches=4)

        self.assertEqual(
            set(second_tick.dispatched),
            {repair.id, waiting.id},
        )
        self.assertEqual(
            self.db.get_item(waiting.id).status,
            ItemStatus.RUNNING,
        )
        self.assertIs(self.db.get_item(repair.id).status, ItemStatus.RUNNING)

    def test_zero_repair_and_global_caps_block_forced_turns(self) -> None:
        repair = _repair_card(self.db, 1)
        self.db.update_item(
            repair.id,
            expected_version=repair.version,
            actor="test",
            spec={
                **(repair.spec if isinstance(repair.spec, dict) else {}),
                "wait_force_turn": {
                    "at": "2026-12-23T00:00:00Z",
                    "since": "2026-12-22T00:00:00Z",
                    "state": "queued_no_run",
                },
            },
        )
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"merge_repair": 0})
        scheduler = self._scheduler(
            store,
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )

        report = scheduler.tick(max_dispatches=4)

        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(report.skipped_reasons[repair.id], "at_repair_limit")

        item = _production_item(self.db, "P0")
        self.db.update_item(
            item.id,
            expected_version=item.version,
            actor="test",
            spec={
                **(item.spec if isinstance(item.spec, dict) else {}),
                "wait_force_turn": {
                    "at": "2026-12-23T00:00:00Z",
                    "since": "2026-12-22T00:00:00Z",
                    "state": "queued_no_run",
                },
            },
        )
        global_store = _view(
            self.path.with_name("global-zero-limits.json"),
            default_global_total=4,
            default_support_cap=2,
        )
        global_store.write({"max_parallel_runs": 0})
        global_scheduler = self._scheduler(global_store)

        self.assertEqual(global_scheduler.tick(max_dispatches=4).dispatched, ())

    def test_zero_cap_reports_source_actor_timestamp_on_health_and_wait(self) -> None:
        item = _production_item(self.db, "P0")
        store = _view(self.path, default_global_total=4, default_support_cap=2)
        store.write({"stages": {"fit_assessment": 0}}, actor="tui")
        scheduler = self._scheduler(store)
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.skipped_reasons[item.id], "at_stage_limit:fit_assessment")
        limits = scheduler.limits_report()
        disabled = limits["disabled_caps"]
        self.assertEqual(len(disabled), 1)
        row = disabled[0]
        self.assertEqual(row["key"], "stage.fit_assessment")
        self.assertEqual(row["stage"], "fit_assessment")
        self.assertEqual(row["value"], 0)
        self.assertEqual(row["source"], "budget")
        self.assertEqual(row["actor"], "tui")
        self.assertTrue(row["updated_at"])
        self.assertEqual(limits["cap_provenance"]["actor"], "tui")

        snap = health.snapshot(self.db, scheduler_limits=limits)
        self.assertIn("fit_assessment=0 source=budget actor=tui", snap["banner"])
        waits = {
            wait.item_id: wait
            for wait in health.queue_waits(
                self.db, skip_reasons=scheduler.skip_reasons, scheduler_limits=limits
            )
        }
        self.assertIn("fit_assessment stage disabled", waits[item.id].reason)
        self.assertIn("source budget, by tui", waits[item.id].reason)
        self.assertIn("at 20", waits[item.id].reason)

    def test_report_counts_match_live_db_state(self) -> None:
        _production_item(self.db, "P0")
        _production_item(self.db, "P1")
        store = _view(self.path, default_global_total=4, default_support_cap=2)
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
        self.assertEqual(limits["binding"], "at_stage_limit:fit_assessment")
        self.assertEqual(len(report.dispatched), 1)

    def test_health_banner_stays_clean_when_no_cap_is_holding_work(self) -> None:
        limits = _view(self.path, default_global_total=4, default_support_cap=2)
        report = self._scheduler(limits).limits_report()
        snap = health.snapshot(self.db, scheduler_limits=report)
        self.assertNotIn("scheduler cap", snap["banner"])


class PoolCeilingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "budget.json"

    def tearDown(self) -> None:
        self._td.cleanup()

    def _store(self) -> CapsView:
        return _view(
            self.path, default_global_total=4, default_support_cap=2, max_cap=64
        )

    def test_caps_at_the_configured_ceiling_are_accepted(self) -> None:
        store = self._store()
        self.assertEqual(store.max_cap, 64)
        store.write({"max_parallel_runs": 64, "stages": {"authoring": 64}})
        limits = store.resolve()
        self.assertEqual(limits.global_total, 64)
        self.assertEqual(limits.stage_cap("authoring"), 64)

    def test_one_above_the_ceiling_is_refused_naming_it(self) -> None:
        store = self._store()
        store.write({"max_parallel_runs": 60})
        with self.assertRaises(LimitsError) as ctx:
            store.write({"stages": {"authoring": 65}})
        self.assertIn("stages.authoring must be <= 64", str(ctx.exception))
        # A refused write never touches the last good file.
        self.assertEqual(
            json.loads(self.path.read_text())["caps"]["max_parallel_runs"], 60
        )

    def test_a_file_above_the_ceiling_is_not_applied(self) -> None:
        self.path.write_text('{"caps": {"max_parallel_runs": 65}}', encoding="utf-8")
        store = self._store()
        self.assertEqual(store.resolve().global_total, 4)
        self.assertIn("must be <= 64", store.file_error() or "")

    def test_parse_cap_defaults_to_the_legacy_ceiling(self) -> None:
        self.assertEqual(parse_limits({"max_parallel_runs": 64}, max_cap=64), {"max_parallel_runs": 64})
        with self.assertRaisesRegex(LimitsError, "must be <= 32"):
            parse_limits({"max_parallel_runs": 64})

    def test_report_and_api_carry_the_pool_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = FactoryDB(Path(tmp) / "factory.db")
            db.initialize()
            try:
                scheduler = FactoryScheduler(
                    db,
                    stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
                    caps_view=_view(
                        Path(tmp) / "budget.json",
                        default_global_total=4,
                        default_support_cap=2,
                        max_cap=64,
                    ),
                )
                self.assertEqual(scheduler.limits_report()["pool_ceiling"], 64)
                api = FactoryAPI(db, scheduler=scheduler)
                response = api.handle("GET", "/api/scheduler/limits")
                self.assertEqual(response.status, 200)
                self.assertEqual(response.body["pool_ceiling"], 64)
                bare = FactoryScheduler(db, stage_handlers={})
                self.assertEqual(bare.limits_report()["pool_ceiling"], MAX_LIMIT)
            finally:
                db.close()


class SchedulerLimitsAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "budget.json"
        self.store = _view(self.path, default_global_total=4, default_support_cap=2)
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
            caps_view=self.store,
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
                    "merge_repair": 2,
                    "stages": {"pre-production": 2},
                    "tracks": {"support": 1},
                },
            },
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["max_parallel_runs"], 6)
        self.assertEqual(response.body["merge_repair"], 2)
        self.assertEqual(response.body["stages"], {"pre_production": 2})
        self.assertEqual(
            response.body["tracks"],
            {"production": 6, "support": 1, "discovery": 6},
        )
        written = json.loads(self.path.read_text())["caps"]
        self.assertEqual(written["max_parallel_runs"], 6)
        self.assertEqual(written["merge_repair"], 2)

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

        response = self.api.handle(
            "PUT", "/api/scheduler/limits", {"limits": {"merge_repair": -1}}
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

    def test_limits_payload_carries_the_discovery_stages(self) -> None:
        response = self.api.handle("GET", "/api/scheduler/limits")
        self.assertEqual(response.status, 200)
        stages = response.body["discovery"]["stages"]
        self.assertEqual(
            [row["stage"] for row in stages], ["scout", "intake_new", "intake_repin"]
        )
        intake = stages[1]
        self.assertEqual(
            (
                intake["enabled"],
                intake["per_tick"],
                intake["per_day"],
                intake["max_in_flight"],
            ),
            (False, 1, 8, 8),
        )
        self.assertTrue(stages[2]["enabled"])


class SchedulerLimitsCLITests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.path = Path(self._td.name) / "budget.json"
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
            caps_view=_view(self.path, default_global_total=4, default_support_cap=2),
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
        self.assertEqual(
            json.loads(self.path.read_text())["caps"]["stages"], {"fit_assessment": 2}
        )

        rc, out = self._run_cli("scheduler", "limits", "--set", "track.support=2", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(out)["tracks"],
            {"production": 6, "support": 2, "discovery": 6},
        )

        rc, out = self._run_cli("scheduler", "limits", "--set", "merge_repair=2", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["merge_repair"], 2)
        self.assertEqual(
            json.loads(self.path.read_text())["caps"]["merge_repair"], 2
        )

    def test_bad_set_fails_with_a_usage_error(self) -> None:
        rc, _ = self._run_cli("scheduler", "limits", "--set", "stage.nope=2")
        self.assertEqual(rc, 1)
        rc, _ = self._run_cli("scheduler", "limits", "--set", "max_parallel")
        self.assertEqual(rc, 1)
        rc, _ = self._run_cli("scheduler", "limits", "--set", "merge_repair=two")
        self.assertEqual(rc, 1)


class DispatchHoldVisibilityTests(unittest.TestCase):
    """A capacity or cap hold reaches the item's health row with its numbers.

    The scheduler's own skip decision is surfaced, never re-derived; a hold is
    a deliberate wait and must never be classified as starvation.
    """

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        self.path = Path(self._td.name) / "budget.json"

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _scheduler(self, store: CapsView, **kwargs) -> FactoryScheduler:
        kwargs.setdefault("stage_handlers", {Stage.PERFORMANCE_ASSESSMENT: lambda item: None})
        return FactoryScheduler(self.db, caps_view=store, **kwargs)

    def _perf_item(self, title: str, *, cost: int):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            node_cost=cost,
        )

    def _waits_by_item(self, scheduler: FactoryScheduler) -> dict[str, Any]:
        waits = health.queue_waits(
            self.db,
            now=time.time() + 100000.0,
            skip_reasons=scheduler.skip_reasons,
            scheduler_limits=scheduler.limits_report(),
        )
        return {wait.item_id: wait for wait in waits}

    def test_node_cost_hold_reports_the_numbers_and_the_leases(self) -> None:
        item = self._perf_item("big arm", cost=4)
        self.db.create_lease(
            holder="bench:Mimo",
            purpose="benchmark",
            node_ids=["node-31", "node-32"],
            expires_at=time.time() + 3600,
            now=1.0,
        )
        self.db.create_lease(
            holder="kolibri",
            purpose="benchmark",
            node_ids=["node-35"],
            expires_at=time.time() + 3600,
            now=2.0,
        )
        scheduler = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=2),
            available_nodes_fn=lambda: 2,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(
            report.skipped_reasons[item.id], "insufficient_nodes:need=4,free=2"
        )
        wait = self._waits_by_item(scheduler)[item.id]
        self.assertEqual(
            wait.reason,
            "Waiting for 4 free nodes; 2 free "
            "(leases: node-31/32 bench:Mimo, node-35 kolibri).",
        )
        self.assertFalse(wait.starved)

    def test_node_cost_mutation_control_without_the_decision_reads_as_free_slot(self) -> None:
        item = self._perf_item("big arm", cost=4)
        scheduler = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=2),
            available_nodes_fn=lambda: 2,
        )
        scheduler.tick(max_dispatches=4)
        waits = health.queue_waits(self.db, now=time.time() + 100000.0)
        wait = next(row for row in waits if row.item_id == item.id)
        self.assertEqual(wait.reason, "waiting_for_free_slot")

    def test_track_cap_hold_names_the_track_and_its_live_numbers(self) -> None:
        first = _support_item(self.db, "S0")
        second = _support_item(self.db, "S1")
        scheduler = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=1),
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        report = scheduler.tick(max_dispatches=4)
        blocked = second if report.support_dispatched == (first.id,) else first
        self.assertEqual(report.skipped_reasons[blocked.id], "at_track_limit:support")
        wait = self._waits_by_item(scheduler)[blocked.id]
        self.assertEqual(wait.reason, "Waiting: support track at 1/1 running.")
        self.assertFalse(wait.starved)

    def test_track_cap_mutation_control_without_limits_reads_as_free_slot(self) -> None:
        first = _support_item(self.db, "S0")
        second = _support_item(self.db, "S1")
        scheduler = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=1),
            support_dispatch=True,
            support_handlers={Stage.BACKLOG: lambda item: None},
        )
        report = scheduler.tick(max_dispatches=4)
        blocked = second if report.support_dispatched == (first.id,) else first
        waits = health.queue_waits(self.db, skip_reasons=scheduler.skip_reasons)
        wait = next(row for row in waits if row.item_id == blocked.id)
        self.assertEqual(wait.reason, f"waiting_behind:{first.id}")

    def test_dispatchable_control_reports_no_hold(self) -> None:
        blocker = _support_item(self.db, "blocker")
        item = self._perf_item("fits but blocked", cost=2)
        self.db.add_dependency(blocker.id, item.id)
        scheduler = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=2),
            available_nodes_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(
            report.skipped_reasons.get(item.id), f"blocked_by:{blocker.id}"
        )
        wait = self._waits_by_item(scheduler)[item.id]
        self.assertEqual(wait.reason, f"blocked_by:{blocker.id}")

    def test_dispatchable_control_mutation_control_unblocked_it_dispatches(self) -> None:
        blocker = _support_item(self.db, "blocker")
        item = self._perf_item("fits and runnable", cost=2)
        self.db.add_dependency(blocker.id, item.id)
        self.db.transition_item(
            blocker.id, to_stage=Stage.RETIRED, to_status=ItemStatus.RETIRED, actor="test"
        )
        scheduler = self._scheduler(
            _view(self.path, default_global_total=4, default_support_cap=2),
            available_nodes_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertIn(item.id, report.dispatched)
        self.assertNotIn(item.id, scheduler.skip_reasons)


if __name__ == "__main__":
    unittest.main()