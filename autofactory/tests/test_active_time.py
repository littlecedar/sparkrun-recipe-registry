"""Active-time accounting: factory downtime and blocks never age waits/TTLs/budgets."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time as time_mod
import unittest
from unittest import mock

from autofactory import active_time, estimates, health, waits
from autofactory.budgets import BudgetStore
from autofactory.config import OmpConfig, OmpStageBudget, SchedulerConfig
from autofactory.db import FactoryDB
from autofactory.limits import CapsView
from autofactory.leases import LeaseManager
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.runtime import FactoryRuntime
from autofactory.scheduler import (
    REQUIRED_PIPELINE_STAGES,
    SUPPORT_DISPATCH_STAGES,
    FactoryScheduler,
)
from autofactory.watch.detectors import stalled_item
from tests.support import FakeClock, make_test_fleet_config


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _stamp(db: FactoryDB, item_id: str, ts: float) -> None:
    with db.transaction() as conn:
        conn.execute(
            "UPDATE items SET updated_at = ?, created_at = ? WHERE id = ?",
            (_iso(ts), _iso(ts), item_id),
        )


def _stamp_gate(db: FactoryDB, gate_id: str, ts: float) -> None:
    with db.transaction() as conn:
        conn.execute("UPDATE gates SET requested_at = ? WHERE id = ?", (_iso(ts), gate_id))


def _wait_events(db: FactoryDB, item_id: str) -> list:
    return [
        event
        for event in db.list_events(entity_type="item", entity_id=item_id, limit=100)
        if event.event_type == "wait.resolved"
    ]


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db = FactoryDB(self.tmp / "factory.db")
        self.db.initialize()
        self.now = {"ts": time_mod.time()}
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _scheduler(
        self,
        *,
        clock=None,
        caps_store: BudgetStore | None = None,
        spend_store: BudgetStore | None = None,
        available_nodes_fn=None,
        dispatch_slots_fn=None,
        initially_paused: bool = False,
        deploy_pending_path: Path | None = None,
        lease_manager: LeaseManager | None = None,
        support_dispatch: bool = True,
        default_global_total: int = 4,
    ) -> FactoryScheduler:
        caps = None
        if caps_store is not None:
            caps = CapsView(
                caps_store,
                default_global_total=default_global_total,
                default_support_cap=2,
                max_cap=16,
            )
        return FactoryScheduler(
            self.db,
            stage_handlers={
                stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES
            },
            support_handlers={
                stage: (lambda _it: None) for stage in SUPPORT_DISPATCH_STAGES
            },
            support_dispatch=support_dispatch,
            clock=clock or (lambda: self.now["ts"]),
            caps_view=caps,
            spend_store=spend_store,
            available_nodes_fn=available_nodes_fn,
            dispatch_slots_fn=dispatch_slots_fn,
            initially_paused=initially_paused,
            deploy_pending_path=deploy_pending_path,
            lease_manager=lease_manager,
        )

    def _queued(self, *, stage: Stage = Stage.FIT_ASSESSMENT, track: Track = Track.PRODUCTION):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="active wait card",
            stage=stage,
            status=ItemStatus.QUEUED,
            track=track,
        )
        _stamp(self.db, item.id, self.now["ts"])
        return item


class WaitStateActiveTimeTests(_Base):
    def test_wait_without_clock_or_online_metadata_charges_no_historical_time(self) -> None:
        item = self._queued()
        _stamp(self.db, item.id, self.now["ts"] - 50 * 3600.0)
        sched = self._scheduler(dispatch_slots_fn=lambda: 0)
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])
        with self.db.transaction() as conn:
            accrued = conn.execute(
                "SELECT COALESCE(SUM(accrued_s), 0.0) FROM active_clocks "
                "WHERE scope = 'wait' AND clock_key LIKE ?",
                (f"%{item.id}%",),
            ).fetchone()[0]
        self.assertEqual(accrued, 0.0)
        self.now["ts"] += 25 * 3600.0
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, item.id)), 1)

    def _make_wait(self, state: str):
        t0 = self.now["ts"]
        if state == "queued_no_run":
            return self._queued()
        if state == "blocked":
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="blocked card",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.BLOCKED,
            )
            blocker = self._queued()
            self.db.add_dependency(blocker.id, item.id)
            _stamp(self.db, item.id, t0)
            return item
        if state == "parked":
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="parked card",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.PARKED,
            )
            _stamp(self.db, item.id, t0)
            return item
        if state == "owner_question":
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="owner card",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.AWAITING_APPROVAL,
            )
            gate = self.db.open_gate(
                item.id,
                GateType.LICENSE_UNLOCK,
                "Accept license",
                details={
                    "support_class": "owner",
                    "boundary": "license",
                    "decision_kind": "license",
                    "question": "Accept?",
                },
                pause_item=False,
                actor="operator",
            )
            _stamp(self.db, item.id, t0)
            _stamp_gate(self.db, gate.id, t0)
            return item
        if state == "technical_wait":
            item = self._queued()
            gate = self.db.open_gate(
                item.id,
                GateType.FAILURE_TRIAGE,
                "technical wait",
                details={
                    "support_class": "technical",
                    "agent_handling": {
                        "state": "waiting",
                        "started_at": _iso(t0),
                        "waiting_reason": "delegated",
                    },
                },
                initial_status=GateStatus.DEFERRED,
                pause_item=False,
                actor="support",
            )
            _stamp(self.db, item.id, t0)
            _stamp_gate(self.db, gate.id, t0)
            return item
        if state == "discovery_transient":
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="intake transient",
                stage=Stage.INTAKE_REPIN,
                track=Track.DISCOVERY,
                status=ItemStatus.QUEUED,
                spec={
                    "intake": {
                        "decision": "refused",
                        "reason": "daily_cap",
                        "history": [
                            {"at": _iso(t0), "decision": "refused", "reason": "daily_cap"}
                        ],
                    }
                },
            )
            _stamp(self.db, item.id, t0)
            return item
        if state == "merge_blocked":
            url = "https://github.com/example/repo/pull/51"
            job = self.db.create_item(
                kind=ItemKind.MERGE_PR,
                title="Merge PR #51",
                item_id="item-merge-pr-51",
                track=Track.SUPPORT,
                stage=Stage.BACKLOG,
                status=ItemStatus.QUEUED,
                pr_url=url,
                pr_branch="autofactory/owner-51",
                spec={
                    "merge": {
                        "pr_number": 51,
                        "pr_url": url,
                        "blocked_reason": "ci red",
                        "state": "blocked",
                        "block_seq": 1,
                        "blocked_at": _iso(t0),
                        "wait_started_at": _iso(t0),
                    }
                },
            )
            blocked = self.db.transition_item(
                job.id, to_status=ItemStatus.BLOCKED, actor="test"
            )
            _stamp(self.db, blocked.id, t0)
            return blocked
        raise AssertionError(state)

    def test_every_wait_state_freezes_while_paused_and_expires_on_active_time(self) -> None:
        states = (
            "queued_no_run",
            "blocked",
            "technical_wait",
            "owner_question",
            "merge_blocked",
            "parked",
            "discovery_transient",
        )
        for state in states:
            with self.subTest(state=state):
                db = FactoryDB(self.tmp / f"{state}.db")
                db.initialize()
                db2 = None
                old_db, old_now = self.db, self.now
                self.db, self.now = db, {"ts": time_mod.time()}
                try:
                    item = self._make_wait(state)
                    paused = self._scheduler(initially_paused=True, dispatch_slots_fn=lambda: 0)
                    paused.tick()
                    self.now["ts"] += 30 * 24 * 3600
                    paused.tick()
                    self.assertEqual(
                        _wait_events(db, item.id),
                        [],
                        f"{state} resolved while paused",
                    )

                    db2 = FactoryDB(self.tmp / f"{state}-active.db")
                    db2.initialize()
                    self.db = db2
                    self.now = {"ts": old_now["ts"] + 1000.0}
                    item2 = self._make_wait(state)
                    active = self._scheduler(dispatch_slots_fn=lambda: 0)
                    active.tick()
                    self.now["ts"] += 30 * 24 * 3600
                    active.tick()
                    self.assertEqual(
                        len(_wait_events(db2, item2.id)),
                        1,
                        f"{state} did not resolve on active time",
                    )
                finally:
                    db.close()
                    if db2 is not None:
                        db2.close()
                    self.db, self.now = old_db, old_now

    def test_offline_restart_gap_credits_zero_and_active_time_resumes(self) -> None:
        item = self._queued()
        sched = self._scheduler(dispatch_slots_fn=lambda: 0)
        t0 = self.now["ts"]
        sched.tick()
        self.now["ts"] = t0 + 3 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])

        # Process down for 100h: mark_process_start cuts the gap at restart.
        restart = t0 + 103 * 3600
        active_time.ActiveClock(self.db).mark_process_start(restart)
        self.now["ts"] = restart
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])
        self.now["ts"] = restart + 3 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, item.id)), 1)

    def test_paused_and_deploy_fence_intervals_credit_zero(self) -> None:
        item = self._queued()
        pending = self.tmp / "deploy-pending.json"
        sched = self._scheduler(dispatch_slots_fn=lambda: 0, deploy_pending_path=pending)
        t0 = self.now["ts"]
        sched.tick()
        sched.pause(actor="worker-test", reason="hold", source="test")
        self.now["ts"] = t0 + 20 * 3600
        sched.tick()
        with mock.patch.object(sched, "_resolve_gates_pass"):
            sched.resume(actor="worker-test", reason="hold", source="test")
        self.now["ts"] += 3 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])

        pending.write_text(
            '{"deployed_head":"a","main_head":"b","detected_at":"2026-12-08T00:00:00Z"}',
            encoding="utf-8",
        )
        t1 = self.now["ts"]
        sched.tick()
        self.now["ts"] = t1 + 20 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])
        pending.unlink()
        sched.tick()
        self.now["ts"] += 4 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, item.id)), 1)

    def test_zero_and_saturated_caps_and_no_capacity_freeze_wait(self) -> None:
        cases = [
            (
                "zero_stage_verifying",
                {"stages": {"verifying": 0}},
                Stage.VERIFYING,
                None,
                Track.SUPPORT,
            ),
            (
                "zero_stage_performance",
                {"stages": {"performance_assessment": 0}},
                Stage.PERFORMANCE_ASSESSMENT,
                None,
                Track.PRODUCTION,
            ),
            (
                "zero_global",
                {"max_parallel_runs": 0},
                Stage.FIT_ASSESSMENT,
                None,
                Track.PRODUCTION,
            ),
            (
                "zero_track",
                {"tracks": {"production": 0}},
                Stage.FIT_ASSESSMENT,
                None,
                Track.PRODUCTION,
            ),
        ]
        for name, caps, stage, nodes, track in cases:
            with self.subTest(case=name):
                db = FactoryDB(self.tmp / f"{name}.db")
                db.initialize()
                old_db = self.db
                self.db = db
                try:
                    item = self._queued(stage=stage, track=track)
                    store_path = self.tmp / f"{name}.json"
                    store = BudgetStore(store_path)
                    store.update({"caps": caps}, actor="operator")
                    sched = self._scheduler(
                        caps_store=store,
                        available_nodes_fn=(lambda: 1) if nodes else None,
                        dispatch_slots_fn=lambda: 0,
                    )
                    t0 = self.now["ts"]
                    sched.tick()
                    self.now["ts"] = t0 + 20 * 3600
                    sched.tick()
                    self.assertEqual(
                        _wait_events(db, item.id),
                        [],
                        f"{name} expired during cap block",
                    )
                    store.update({"caps": {}}, actor="operator")
                    sched.tick()
                    self.now["ts"] += 7 * 3600
                    sched.tick()
                    self.assertEqual(len(_wait_events(db, item.id)), 1)
                finally:
                    db.close()
                    self.db = old_db

        # Positive saturated stage cap: a running card holds the single slot.
        stage_case = BudgetStore(self.tmp / "sat.json")
        stage_case.update(
            {"caps": {"max_parallel_runs": 4, "stages": {"fit_assessment": 1}}},
            actor="operator",
        )
        running = self.db.create_item(
            kind=ItemKind.MODEL,
            title="slot holder",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        waiting = self._queued()
        sched = self._scheduler(caps_store=stage_case, dispatch_slots_fn=lambda: 0)
        t0 = self.now["ts"]
        sched.tick()
        self.now["ts"] = t0 + 20 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, waiting.id), [])
        self.db.transition_item(
            running.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        sched.tick()
        self.now["ts"] += 7 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, waiting.id)), 1)

        # Positive saturated track and global caps freeze identically.
        for cap_name, cap_store in (
            (
                "sat_track",
                {"max_parallel_runs": 4, "tracks": {"production": 1}},
            ),
            ("sat_global", {"max_parallel_runs": 1}),
        ):
            with self.subTest(case=cap_name):
                db = FactoryDB(self.tmp / f"{cap_name}.db")
                db.initialize()
                old_db, old_now = self.db, self.now
                self.db, self.now = db, {"ts": old_now["ts"]}
                try:
                    holder = db.create_item(
                        kind=ItemKind.MODEL,
                        title="cap holder",
                        stage=Stage.FIT_ASSESSMENT,
                        status=ItemStatus.RUNNING,
                    )
                    waiting = self._queued()
                    store = BudgetStore(self.tmp / f"{cap_name}.json")
                    store.update({"caps": cap_store}, actor="operator")
                    sched = self._scheduler(caps_store=store, dispatch_slots_fn=lambda: 0)
                    t0 = self.now["ts"]
                    sched.tick()
                    self.now["ts"] = t0 + 20 * 3600
                    sched.tick()
                    self.assertEqual(_wait_events(db, waiting.id), [])
                    db.transition_item(
                        holder.id,
                        to_status=ItemStatus.QUEUED,
                        expected_status=ItemStatus.RUNNING,
                        actor="test",
                    )
                    sched.tick()
                    self.now["ts"] += 7 * 3600
                    sched.tick()
                    self.assertEqual(len(_wait_events(db, waiting.id)), 1)
                finally:
                    db.close()
                    self.db, self.now = old_db, old_now

        # No available nodes freezes a capacity-needing card.
        db = FactoryDB(self.tmp / "no-capacity.db")
        db.initialize()
        old_db = self.db
        self.db = db
        try:
            self.now["ts"] = time_mod.time()
            item = self._queued(stage=Stage.PERFORMANCE_ASSESSMENT)
            free = {"n": 0}
            sched = self._scheduler(
                available_nodes_fn=lambda: free["n"], dispatch_slots_fn=lambda: 0
            )
            t0 = self.now["ts"]
            sched.tick()
            self.now["ts"] = t0 + 20 * 3600
            sched.tick()
            self.assertEqual(_wait_events(db, item.id), [])
            free["n"] = 1
            sched.tick()
            self.now["ts"] += 7 * 3600
            sched.tick()
            self.assertEqual(len(_wait_events(db, item.id)), 1)
        finally:
            db.close()
            self.db = old_db

    def test_spend_stop_freezes_wait_and_raising_budget_resumes_active_time(self) -> None:
        item = self._queued()
        store = BudgetStore(self.tmp / "spend.json")
        store.update({"total_usd": 1.0}, actor="operator")
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=2.0)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE stage_runs SET started_at = ?, finished_at = ? WHERE id = ?",
                (_iso(self.now["ts"] - 10), _iso(self.now["ts"] - 5), run.id),
            )
        sched = self._scheduler(spend_store=store, dispatch_slots_fn=lambda: 0)
        self.assertEqual(sched.budget_state().get("status"), "stop")
        t0 = self.now["ts"]
        sched.tick()
        self.now["ts"] = t0 + 20 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])
        store.update({"total_usd": 1000.0}, actor="operator")
        sched.tick()
        self.now["ts"] += 7 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, item.id)), 1)


    def test_exclusive_pending_reservation_and_retry_hold_freeze_wait(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="exclusive boot",
            stage=Stage.VERIFYING,
            track=Track.SUPPORT,
            status=ItemStatus.QUEUED,
            node_cost=1,
            spec={
                "support": {
                    "verification_boot": {
                        "exclusive": True,
                        "node_cost": 1,
                        "recipe_path": "recipes/x.yaml",
                    }
                }
            },
        )
        _stamp(self.db, item.id, self.now["ts"])
        clock = FakeClock(wall=self.now["ts"])
        mgr = LeaseManager(self.db, self.fleet, clock=clock.time)
        holder = mgr.acquire_nodes(
            ["node-31"], holder="other", purpose=LeasePurpose.MANUAL, ttl_s=1e9
        )
        reservation = mgr.reserve(
            ["node-31"],
            holder=f"item:{item.id}",
            ttl_s=100.0,
            purpose=LeasePurpose.BENCHMARK,
            item_id=item.id,
            holder_item_id=item.id,
        )
        sched = self._scheduler(
            clock=clock.time,
            lease_manager=mgr,
            dispatch_slots_fn=lambda: 0,
        )
        t0 = clock.time()
        sched.tick()
        clock.advance(20000.0)
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])
        # Freeing the node fulfills the exclusive window; only active time
        # afterwards can cross the queued deadline.
        mgr.release(holder.id, actor="test", reason="free")
        sched.tick()
        clock.advance(7 * 3600.0)
        sched.tick()
        events = _wait_events(self.db, item.id)
        self.assertEqual(len(events), 1)

        # Retry hold: next_retry_at freezes the queued wait until it expires.
        self.now["ts"] = time_mod.time()
        retry_item = self._queued()
        retry_at = self.now["ts"] + 100 * 3600
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE items SET next_retry_at = ? WHERE id = ?",
                (retry_at, retry_item.id),
            )
        rsched = self._scheduler(dispatch_slots_fn=lambda: 0)
        rsched.tick()
        self.now["ts"] = retry_at - 50 * 3600
        rsched.tick()
        self.assertEqual(_wait_events(self.db, retry_item.id), [])
        self.now["ts"] = retry_at + 1 * 3600
        rsched.tick()
        self.assertEqual(_wait_events(self.db, retry_item.id), [])
        self.now["ts"] += 7 * 3600
        rsched.tick()
        self.assertEqual(len(_wait_events(self.db, retry_item.id)), 1)


class DelegatedWaitActiveTimeTests(_Base):
    def test_referenced_lookup_errors_freeze_blocked_wait(self) -> None:
        t0 = self.now["ts"]
        parent = self.db.create_item(
            kind=ItemKind.MODEL,
            title="parent with lookup fault",
            stage=Stage.PRE_PRODUCTION,
            track=Track.PRODUCTION,
            status=ItemStatus.BLOCKED,
        )
        gate = self.db.open_gate(
            parent.id,
            GateType.FAILURE_TRIAGE,
            "delegated without support id",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "waiting"},
            },
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="support",
        )
        _stamp(self.db, parent.id, t0)
        _stamp_gate(self.db, gate.id, t0)
        sched = self._scheduler(dispatch_slots_fn=lambda: 0)
        gate_fn = sched._build_active_gate(
            t0, budget=None, fence=sched.deploy_fence()
        )
        with mock.patch.object(
            self.db, "get_unresolved_blockers", side_effect=RuntimeError("boom")
        ):
            self.assertEqual(
                gate_fn(parent, "blocked", t0),
                (False, "referenced_lookup_error"),
            )
        with mock.patch.object(
            self.db,
            "find_delegated_support_item",
            side_effect=RuntimeError("boom"),
        ):
            sched.tick()
            self.now["ts"] = t0 + 20 * 3600
            sched.tick()
            self.assertEqual(_wait_events(self.db, parent.id), [])
        sched.tick()
        self.now["ts"] += 7 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, parent.id)), 1)

    def _support_verifying(self, t0: float):
        support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="support verifying child",
            stage=Stage.VERIFYING,
            track=Track.SUPPORT,
            status=ItemStatus.QUEUED,
            node_cost=1,
        )
        _stamp(self.db, support.id, t0)
        return support

    def _blocked_parent_on_gate(self, support_id: str, t0: float):
        parent = self.db.create_item(
            kind=ItemKind.MODEL,
            title="blocked parent",
            stage=Stage.PRE_PRODUCTION,
            track=Track.PRODUCTION,
            status=ItemStatus.BLOCKED,
        )
        gate = self.db.open_gate(
            parent.id,
            GateType.FAILURE_TRIAGE,
            "parent waiting on support",
            details={
                "support_class": "technical",
                "support_item_id": support_id,
                "agent_handling": {
                    "state": "waiting",
                    "started_at": _iso(t0),
                    "support_item_id": support_id,
                },
            },
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="support",
        )
        _stamp(self.db, parent.id, t0)
        _stamp_gate(self.db, gate.id, t0)
        return parent

    def test_blocked_parent_on_verifying_child_freezes_on_stage_cap(self) -> None:
        t0 = self.now["ts"]
        support = self._support_verifying(t0)
        parent = self._blocked_parent_on_gate(support.id, t0)
        store = BudgetStore(self.tmp / "delegated-verifying-cap.json")
        store.update({"caps": {"stages": {"verifying": 0}}}, actor="operator")
        sched = self._scheduler(
            caps_store=store,
            available_nodes_fn=lambda: 2,
            dispatch_slots_fn=lambda: 0,
        )
        sched.tick()
        self.now["ts"] = t0 + 20 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, parent.id), [])
        store.update({"caps": {}}, actor="operator")
        sched.tick()
        self.now["ts"] += 7 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, parent.id)), 1)

    def test_technical_wait_child_freezes_when_no_nodes_are_free(self) -> None:
        t0 = self.now["ts"]
        support = self._support_verifying(t0)
        parent = self._queued(stage=Stage.PRE_PRODUCTION)
        gate = self.db.open_gate(
            parent.id,
            GateType.FAILURE_TRIAGE,
            "technical wait",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": "waiting",
                    "started_at": _iso(t0),
                    "waiting_reason": "delegated",
                    "support_item_id": support.id,
                },
            },
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="support",
        )
        _stamp(self.db, parent.id, t0)
        _stamp_gate(self.db, gate.id, t0)
        free = {"n": 0}
        sched = self._scheduler(
            available_nodes_fn=lambda: free["n"],
            dispatch_slots_fn=lambda: 0,
        )
        sched.tick()
        self.now["ts"] = t0 + 20 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, parent.id), [])
        free["n"] = 1
        sched.tick()
        self.now["ts"] += 13 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, parent.id)), 1)

    def test_blocked_parent_with_support_blocker_freezes_with_support_dispatch_off(self) -> None:
        t0 = self.now["ts"]
        support = self._support_verifying(t0)
        parent = self.db.create_item(
            kind=ItemKind.MODEL,
            title="blocked on support dependency",
            stage=Stage.PRE_PRODUCTION,
            track=Track.PRODUCTION,
            status=ItemStatus.BLOCKED,
        )
        self.db.add_dependency(support.id, parent.id)
        _stamp(self.db, parent.id, t0)
        off = self._scheduler(
            support_dispatch=False,
            available_nodes_fn=lambda: 2,
            dispatch_slots_fn=lambda: 0,
        )
        off.tick()
        self.now["ts"] = t0 + 20 * 3600
        off.tick()
        self.assertEqual(_wait_events(self.db, parent.id), [])
        on = self._scheduler(
            support_dispatch=True,
            available_nodes_fn=lambda: 2,
            dispatch_slots_fn=lambda: 0,
        )
        on.tick()
        self.now["ts"] += 7 * 3600
        on.tick()
        self.assertEqual(len(_wait_events(self.db, parent.id)), 1)


class StartupAndLeaseBudgetTests(_Base):
    def test_startup_sweep_while_paused_and_after_downtime_credits_zero(self) -> None:
        item = self._queued()
        # First daemon instance: active for 3h.
        sched = self._scheduler(dispatch_slots_fn=lambda: 0)
        t0 = self.now["ts"]
        sched.tick()
        self.now["ts"] = t0 + 3 * 3600
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])

        # Restart after 100h down, staying paused: zero gap and zero expiry.
        restart = t0 + 103 * 3600
        active_time.ActiveClock(self.db).mark_process_start(restart)
        self.now["ts"] = restart
        paused = self._scheduler(initially_paused=True, dispatch_slots_fn=lambda: 0)
        paused.wait_deadline_pass()
        self.assertEqual(_wait_events(self.db, item.id), [])

        # Resume and accrue the remaining 3h: only then does the 6h deadline fire.
        paused.resume(actor="operator", reason="test")
        self.now["ts"] = restart + 3 * 3600
        paused.tick()
        self.assertEqual(len(_wait_events(self.db, item.id)), 1)

    def test_new_wait_after_downtime_does_not_credit_pre_restart_wall_age(self) -> None:
        t0 = self.now["ts"]
        active_time.ActiveClock(self.db).mark_process_start(t0)
        item = self._queued()
        _stamp(self.db, item.id, t0 - 30 * 3600)
        sched = self._scheduler(dispatch_slots_fn=lambda: 0)
        sched.tick()
        self.assertEqual(_wait_events(self.db, item.id), [])
        self.now["ts"] = t0 + 7 * 3600
        sched.tick()
        self.assertEqual(len(_wait_events(self.db, item.id)), 1)

    def test_lease_ttl_freezes_paused_and_offline_and_expires_on_active_time(self) -> None:
        item = self._queued()
        clock = FakeClock(wall=1000.0)
        mgr = LeaseManager(self.db, self.fleet, clock=clock.time)
        sched = self._scheduler(
            clock=clock.time, lease_manager=mgr, dispatch_slots_fn=lambda: 0
        )
        lease = mgr.acquire_nodes(
            ["node-31"],
            holder=f"item:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=100.0,
            item_id=item.id,
        )
        clock.advance(40.0)
        mgr.maintain_ttls()
        sched.pause(actor="worker-test", reason="hold", source="test")
        clock.advance(500.0)
        mgr.maintain_ttls()
        self.assertEqual(self.db.list_reapable_leases(now=clock.time()), [])
        with mock.patch.object(sched, "_resolve_gates_pass"):
            sched.resume(actor="worker-test", reason="hold", source="test")
        mgr.maintain_ttls()
        clock.advance(61.0)
        mgr.maintain_ttls()
        reapable = [row.id for row in self.db.list_reapable_leases(now=clock.time())]
        self.assertIn(lease.id, reapable)

        # Offline gap between observations credits zero too.
        lease2 = mgr.acquire_nodes(
            ["node-32"],
            holder="offline-check",
            purpose=LeasePurpose.MANUAL,
            ttl_s=100.0,
        )
        clock.advance(30.0)
        mgr.maintain_ttls()
        restart = clock.time() + 1000.0
        active_time.ActiveClock(self.db).mark_process_start(restart)
        clock.advance(1000.0)
        mgr.maintain_ttls()
        self.assertNotIn(
            lease2.id, [row.id for row in self.db.list_reapable_leases(now=clock.time())]
        )

    def test_lease_renewal_resets_active_clock_and_grants_full_fresh_ttl(self) -> None:
        clock = FakeClock(wall=1_764_000_000.0)
        mgr = LeaseManager(self.db, self.fleet, clock=clock.time)
        lease = mgr.acquire_nodes(
            ["node-31"],
            holder="renewal-check",
            purpose=LeasePurpose.MANUAL,
            ttl_s=100.0,
        )
        clock.advance(90.0)
        mgr.maintain_ttls()
        self.assertEqual(self.db.list_reapable_leases(now=clock.time()), [])

        renewed = mgr.heartbeat(lease.id, ttl_s=100.0)
        self.assertAlmostEqual(renewed.expires_at, clock.time() + 100.0, places=6)
        clock.advance(90.0)
        mgr.maintain_ttls()
        self.assertNotIn(
            lease.id, [row.id for row in self.db.list_reapable_leases(now=clock.time())]
        )
        clock.advance(10.0)
        mgr.maintain_ttls()
        self.assertIn(
            lease.id, [row.id for row in self.db.list_reapable_leases(now=clock.time())]
        )

    def test_legacy_unseeded_lease_and_reservation_get_fresh_ttl(self) -> None:
        clock = FakeClock(wall=1_764_000_000.0)
        mgr = LeaseManager(self.db, self.fleet, clock=clock.time)
        lease = mgr.acquire_nodes(
            ["node-31"],
            holder="legacy-lease",
            purpose=LeasePurpose.MANUAL,
            ttl_s=1000.0,
        )
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM active_clocks")
            conn.execute("DELETE FROM active_meta")
            conn.execute(
                "UPDATE leases SET acquired_at = ?, expires_at = ? WHERE id = ?",
                (_iso(clock.time() - 1100.0), clock.time() - 100.0, lease.id),
            )
        mgr.maintain_ttls()
        self.assertAlmostEqual(
            self.db.get_lease(lease.id).expires_at, clock.time() + 1000.0, places=6
        )
        self.assertEqual(self.db.list_reapable_leases(now=clock.time()), [])
        clock.advance(999.0)
        mgr.maintain_ttls()
        self.assertEqual(self.db.list_reapable_leases(now=clock.time()), [])
        clock.advance(1.0)
        mgr.maintain_ttls()
        self.assertIn(
            lease.id, [row.id for row in self.db.list_reapable_leases(now=clock.time())]
        )
        mgr.release(lease.id, actor="test", reason="done")

        reservation = mgr.reserve(
            ["node-31"], holder="legacy-reservation", ttl_s=1000.0, count=1
        )
        self.assertEqual(len(self.db.list_leases(include_released=False)), 1)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM active_clocks")
            conn.execute("DELETE FROM active_meta")
            conn.execute(
                "UPDATE reservations SET requested_at = ?, expires_at = ? WHERE id = ?",
                (_iso(clock.time() - 1100.0), clock.time() - 100.0, reservation.id),
            )
            conn.execute(
                "UPDATE leases SET acquired_at = ?, expires_at = ? WHERE released_at = ''",
                (_iso(clock.time() - 1100.0), clock.time() - 100.0),
            )
        self.assertEqual(mgr.expire_reservations(), [])
        self.assertAlmostEqual(
            self.db.get_reservation(reservation.id).expires_at,
            clock.time() + 1000.0,
            places=6,
        )
        clock.advance(999.0)
        self.assertEqual(mgr.expire_reservations(), [])
        clock.advance(1.0)
        self.assertEqual(mgr.expire_reservations(), [reservation.id])

    def test_open_run_without_clock_counts_zero_not_downtime(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="open run before sync",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 10.0}},
        )
        base = time_mod.time()
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE stage_runs SET started_at = ?, finished_at = '' WHERE id = ?",
                (_iso(base - 10 * 3600.0), run.id),
            )
        run = self.db.list_stage_runs(item_id=item.id)[0]
        self.assertEqual(estimates.item_totals(self.db, item)["recorded_h"], 0.0)
        self.assertIsNone(estimates.item_budget_overrun(self.db, item))

        clock = {"ts": base}
        sched = self._scheduler(clock=lambda: clock["ts"], dispatch_slots_fn=lambda: 0)
        active_time.ActiveClock(self.db).mark_process_start(base)
        sched.tick()
        self.assertEqual(estimates.item_totals(self.db, item)["recorded_h"], 0.0)
        clock["ts"] += 1800.0
        sched.tick()
        totals = estimates.item_totals(self.db, item)
        self.assertAlmostEqual(totals["recorded_h"], 0.5, delta=0.01)
        self.assertIsNone(estimates.item_budget_overrun(self.db, item))

    def test_pending_reservation_stays_frozen_until_fulfilled(self) -> None:
        clock = FakeClock(wall=1_764_000_000.0)
        mgr = LeaseManager(self.db, self.fleet, clock=clock.time)
        holder = mgr.acquire_nodes(
            ["node-31"],
            holder="occupier",
            purpose=LeasePurpose.MANUAL,
            ttl_s=100000.0,
        )
        pending = mgr.reserve(
            ["node-31"],
            holder="waiter",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=1000.0,
        )
        self.assertEqual(mgr.expire_reservations(), [])
        clock.advance(5000.0)
        self.assertEqual(mgr.expire_reservations(), [])
        reservation = self.db.get_reservation(pending.id)
        self.assertEqual(reservation.released_at, "")
        self.assertAlmostEqual(reservation.expires_at, clock.time() + 1000.0, places=6)
        clock.advance(1000.0)
        self.assertEqual(mgr.expire_reservations(), [])
        mgr.release(holder.id, actor="test", reason="free")
        fulfilled = self.db.get_reservation(pending.id)
        self.assertTrue(fulfilled.lease_ids)
        self.assertAlmostEqual(fulfilled.expires_at, clock.time() + 1000.0, places=6)
        clock.advance(999.0)
        self.assertEqual(mgr.expire_reservations(), [])
        clock.advance(1.0)
        self.assertEqual(mgr.expire_reservations(), [pending.id])

    def test_open_run_budget_excludes_downtime_and_pause(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="open run card",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={"budget": {"allowed_h": 0.6, "allowed_usd": 10.0}},
        )
        base = time_mod.time()
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE stage_runs SET started_at = ?, finished_at = '' WHERE id = ?",
                (_iso(base - 1800.0), run.id),
            )
        run = self.db.list_stage_runs(item_id=item.id)[0]
        active_time.ActiveClock(self.db).mark_process_start(base - 7200.0)
        active_time.sync_open_runs(
            self.db, now=base, eligible=True, reason=""
        )
        # 30 active minutes accrued; 10h offline then a long pause must not add.
        active_time.ActiveClock(self.db).mark_process_start(base + 36000.0)
        active_time.sync_open_runs(
            self.db, now=base + 36000.0, eligible=False, reason="scheduler_paused"
        )
        active_time.sync_open_runs(
            self.db, now=base + 72000.0, eligible=False, reason="scheduler_paused"
        )
        moment = datetime.fromtimestamp(base + 72000.0, timezone.utc)
        seconds = estimates.run_effective_seconds(self.db, run, now=moment)
        self.assertAlmostEqual(seconds, 1800.0, delta=2.0)
        totals = estimates.item_totals(self.db, item)
        self.assertLess(totals["recorded_h"], 0.6)
        self.assertGreater(estimates.run_seconds(run, now=moment), 10000.0)


class WatchResolverTroubleshootingTests(_Base):
    def _watch_snapshot(self, **overrides):
        base = {
            "now": self.now["ts"],
            "items": [
                {
                    "id": "item-1",
                    "title": "stalled",
                    "stage": "fit_assessment",
                    "status": "queued",
                    "updated_at": _iso(self.now["ts"] - 7200.0),
                }
            ],
            "runs": [],
            "open_runs": [],
            "gates": [],
            "scheduler": {"paused": False},
            "deploy": {"pending": False},
            "queue": {"depth": 1},
        }
        base.update(overrides)
        return base

    def test_watch_stalled_item_suppressed_for_every_factory_block(self) -> None:
        self.assertEqual(len(stalled_item(self._watch_snapshot())), 1)
        for overrides in (
            {"scheduler": {"paused": True}},
            {"deploy": {"pending": True}},
            {"budget_stopped": True},
            {"factory_blocked": "at_spend_budget"},
            {"scheduler_limits": {"zero_caps": ["stage.verifying"]}},
            {"scheduler_limits": {"at_limit": {"at_stage_limit:verifying": 1}}},
            {"free_nodes": 0},
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(
                    stalled_item(self._watch_snapshot(**overrides)), []
                )

        # Active age is the trigger: wall age across an offline gap is zero active.
        wall_only = self._watch_snapshot()
        self.assertEqual(len(stalled_item(wall_only)), 1)
        offline = self._watch_snapshot()
        offline["items"][0]["active_age_s"] = 0.0
        self.assertEqual(stalled_item(offline), [])
        active = self._watch_snapshot()
        active["items"][0]["active_age_s"] = 7200.0
        self.assertEqual(len(stalled_item(active)), 1)

    def test_health_snapshot_items_carry_active_age_across_pause_resume(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="paused item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        t0 = self.now["ts"]
        _stamp(self.db, item.id, t0 - 5 * 3600.0)
        clock = {"ts": t0}
        sched = self._scheduler(clock=lambda: clock["ts"], dispatch_slots_fn=lambda: 0)
        sched.pause(actor="test", reason="maintenance")
        clock["ts"] = t0 + 6 * 3600.0
        sched.resume(actor="test", reason="maintenance")
        snap = health.snapshot(self.db, now=clock["ts"] + 60.0, free_nodes=2)
        row = next(entry for entry in snap["items"] if entry["id"] == item.id)
        self.assertIn("active_age_s", row)
        self.assertLess(row["active_age_s"], 1.0)
        self.assertEqual(stalled_item(snap), [])
        later = health.snapshot(
            self.db, now=clock["ts"] + 60.0 + 1500.0, free_nodes=2
        )
        self.assertTrue(any(f.detector == "stalled_item" for f in stalled_item(later)))

    def test_resolver_tier3_and_stuck_triggers_use_active_age(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="stuck card",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )
        t0 = self.now["ts"]
        _stamp(self.db, item.id, t0 - 10 * 3600)
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "tier three",
            details={
                "support_class": "technical",
                "stage": "fit_assessment",
                "error_class": "tool_error",
                "agent_handling": {"tier": 3, "state": "escalated"},
            },
            pause_item=False,
            actor="test",
        )
        _stamp_gate(self.db, gate.id, t0 - 10 * 3600)
        stuck_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="gate-free stuck card",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )
        _stamp(self.db, stuck_item.id, t0 - 10 * 3600)
        # Wall age is 10h, but downtime cut makes active age zero.
        active_time.ActiveClock(self.db).mark_process_start(t0)
        candidates = health.resolver_candidates(
            self.db, now=t0, grace_s=900.0, stuck_s=3600.0
        )
        self.assertEqual(candidates, [])

        # Active time after restart re-arms both time-based triggers.
        later = t0 + 2 * 3600
        candidates = health.resolver_candidates(
            self.db, now=later, grace_s=900.0, stuck_s=3600.0
        )
        kinds = {row["kind"] for row in candidates}
        self.assertIn("tier3", kinds)
        self.assertIn("stuck", kinds)

        # Factory block suppresses them regardless of elapsed active time.
        self.assertEqual(
            health.resolver_candidates(
                self.db,
                now=later + 10 * 3600,
                grace_s=900.0,
                stuck_s=3600.0,
                blocked_reason="scheduler_paused",
            ),
            [],
        )

    def test_troubleshooting_episode_deadline_ignores_downtime_and_pause(self) -> None:
        cfg = _runtime_cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.fleet)
        rt = FactoryRuntime(
            cfg=cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        try:
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="triage card",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.RUNNING,
            )
            event = self.db.append_event(
                "item", item.id, "troubleshooting.started", actor="triage", payload={}
            )
            rt.scheduler.resume(actor="operator", reason="test")
            t0 = time_mod.time()
            active_time.ActiveClock(self.db).mark_process_start(t0)
            self.assertFalse(
                rt._troubleshooting_episode_expired(item, event, 7200.0, now=t0)
            )
            # Pause freezes the episode clock across 20h of wall time.
            rt.scheduler.pause(actor="worker-test", reason="hold", source="test")
            self.assertFalse(
                rt._troubleshooting_episode_expired(
                    item, event, 7200.0, now=t0 + 20 * 3600
                )
            )
            self.assertTrue(
                rt.scheduler.resume(
                    actor="worker-test", reason="hold", source="test"
                )
            )
            self.assertFalse(
                rt._troubleshooting_episode_expired(
                    item, event, 7200.0, now=t0 + 20 * 3600
                )
            )
            # Downtime credits zero; only active time after restart counts.
            restart = t0 + 50 * 3600
            active_time.ActiveClock(self.db).mark_process_start(restart)
            self.assertFalse(
                rt._troubleshooting_episode_expired(item, event, 7200.0, now=restart)
            )
            self.assertTrue(
                rt._troubleshooting_episode_expired(
                    item, event, 7200.0, now=restart + 3 * 3600
                )
            )
        finally:
            rt.shutdown()


def _runtime_cfg(tmp: Path) -> SimpleNamespace:
    paths = SimpleNamespace(
        repo_dir=tmp / "repo",
        state_dir=tmp / "state",
        sessions_dir=tmp / "state" / "sessions",
        workspaces_dir=tmp / "state" / "workspaces",
        receipts_dir=tmp / "state" / "receipts",
    )
    omp = OmpConfig(
        binary="omp",
        default_model="@task",
        stages={"fit": OmpStageBudget(model="@task", max_cost_usd=0.25, max_time_s=42)},
    )
    app = SimpleNamespace(
        paths=paths,
        omp=omp,
        scheduler=SchedulerConfig(max_parallel_runs=2, discovery_interval_s=0.0),
        sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
        github=SimpleNamespace(gh_binary="gh"),
        source_path=tmp / "config.toml",
    )
    return SimpleNamespace(app=app, fleet=make_test_fleet_config())


if __name__ == "__main__":
    unittest.main()
