"""Unit tests and negative controls for scheduler.py (priority weights, dynamic slots, gates, exceptions)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
from unittest import mock
import unittest

from autofactory.db import FactoryDB
from autofactory.intake import IntakePolicy
from autofactory.trackpolicy import RepinPolicy, TrackPolicies
from autofactory.health import reservation_states
from autofactory.leases import LeaseManager
from autofactory.models import (
    SUPPORT_DISPATCH_STAGES,
    ConflictError,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    Stage,
    Track,
)
from autofactory.scheduler import (
    REQUIRED_PIPELINE_STAGES,
    DispatchPaused,
    FactoryScheduler,
    RankedItem,
    ResumeRefusedError,
    SchedulerNotReadyError,
    rank_queued_items,
    rank_support_items,
)
from tests.support import make_test_fleet_config


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def test_daemon_startup_pause_and_missing_stage_handlers_fail_closed(self) -> None:
        """Negative control: an unconfigured scheduler cannot resume or dispatch work."""
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Must remain queued",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        sched = FactoryScheduler(self.db, initially_paused=True)
        self.assertTrue(sched.paused)
        self.assertFalse(sched.pipeline_ready)
        self.assertEqual(sched.missing_stage_handlers, tuple(s.value for s in REQUIRED_PIPELINE_STAGES))
        self.assertTrue(sched.tick().paused)
        with self.assertRaises(SchedulerNotReadyError):
            sched.resume(actor="operator")
        self.assertTrue(sched.paused)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_paused_scheduler_starts_no_support_item_and_resume_dispatches(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support turn",
            track=Track.SUPPORT,
            stage=Stage.RESEARCHING,
            status=ItemStatus.QUEUED,
        )
        calls: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
            initially_paused=True,
            support_dispatch=True,
            support_handlers={
                stage: (lambda it: calls.append(it.id)) for stage in SUPPORT_DISPATCH_STAGES
            },
            support_max_runs=1,
        )
        self.assertTrue(sched.tick().paused)
        self.assertEqual(calls, [])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

        sched.resume(actor="operator", reason="in-flight work drained")
        report = sched.tick()
        self.assertFalse(report.paused)
        self.assertEqual(calls, [item.id])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)

    def test_pause_and_resume_persist_actor_and_reason(self) -> None:
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state" / "scheduler-state.json"
            sched = FactoryScheduler(
                self.db,
                stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
                state_path=state,
            )
            self.assertIsNone(sched.persisted_state())

            sched.pause(actor="operator", reason="holding the fleet")
            record = json.loads(state.read_text())
            self.assertTrue(record["paused"])
            self.assertEqual(record["actor"], "operator")
            self.assertEqual(record["source"], "unspecified")
            self.assertEqual(record["reason"], "holding the fleet")
            self.assertTrue(record["at"])

            intent = sched.mint_resume_intent(actor="operator", source="tui")["token"]
            sched.resume(intent=intent, reason="gate resolved")
            record = json.loads(state.read_text())
            self.assertFalse(record["paused"])
            self.assertEqual(record["actor"], "operator")
            self.assertEqual(record["source"], "tui")
            self.assertEqual(record["reason"], "gate resolved")

            # A refused resume must not persist a running state.
            not_ready = FactoryScheduler(self.db, initially_paused=True, state_path=state)
            with self.assertRaises(SchedulerNotReadyError):
                not_ready.resume(actor="operator")
            self.assertFalse(json.loads(state.read_text())["paused"])
            self.assertTrue(not_ready.paused)

    def _wired(self, **kwargs) -> FactoryScheduler:
        return FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
            **kwargs,
        )

    def _scheduler_events(self, event_type: str) -> list:
        return self.db.list_recent_events(
            entity_type="scheduler", entity_id="scheduler", event_type=event_type, limit=50
        )

    def test_pause_and_resume_report_change_and_identity(self) -> None:
        sched = self._wired(initially_paused=False)
        self.assertTrue(sched.pause(actor="tui", reason="hold", source="tui"))
        self.assertFalse(sched.pause(actor="operator", source="web"))
        paused = self._scheduler_events("scheduler.paused")
        self.assertEqual([e.actor for e in paused], ["tui", "operator"])
        self.assertEqual([e.payload["source"] for e in paused], ["tui", "web"])
        self.assertEqual([e.payload["changed"] for e in paused], [True, False])
        self.assertTrue(
            sched.resume(
                intent=sched.mint_resume_intent(actor="operator", source="tui")["token"],
                reason="go",
            )
        )
        self.assertFalse(
            sched.resume(
                intent=sched.mint_resume_intent(actor="tui", source="tui")["token"],
                reason="noop",
            )
        )
        resumed = self._scheduler_events("scheduler.resumed")
        self.assertEqual([e.payload["changed"] for e in resumed], [True, False])

    def test_omitted_actor_is_unknown_never_operator(self) -> None:
        sched = self._wired(initially_paused=False)
        sched.pause(reason="someone asked")
        paused = self._scheduler_events("scheduler.paused")
        self.assertEqual(paused[-1].actor, "unknown")
        self.assertEqual(paused[-1].payload["source"], "unspecified")

    def test_worker_actors_cannot_lift_a_pause(self) -> None:
        sched = self._wired(initially_paused=False)
        sched.pause(actor="tui", reason="holding the fleet", source="tui")
        for actor in ("cli", "agent", "omp", "stage", "cli:mimo", "", "unknown"):
            with self.subTest(actor=actor):
                with self.assertRaises(ResumeRefusedError) as ctx:
                    sched.resume(actor=actor, reason="worker wants to run", source="cli")
                self.assertIn("only a human may resume", str(ctx.exception))
                self.assertTrue(sched.paused)
        refused = self._scheduler_events("scheduler.resume_refused")
        self.assertEqual(len(refused), 7)
        self.assertTrue(all(e.payload["pause_actor"] == "tui" for e in refused))
        self.assertTrue(all(e.payload["source"] == "cli" for e in refused))
        self.assertTrue(
            sched.resume(
                intent=sched.mint_resume_intent(actor="operator", source="tui")["token"],
                reason="human",
            )
        )
        self.assertFalse(sched.paused)

    def test_grant_records_consuming_agent_and_is_single_use(self) -> None:
        sched = self._wired(initially_paused=False)
        sched.pause(actor="tui", reason="queue viewer", source="tui")
        grant = sched.mint_resume_intent(
            actor="operator",
            source="cli",
            instruction="resume after the roles/fleet batch",
        )
        self.assertTrue(grant["grant_id"])
        self.assertEqual(grant["instruction"], "resume after the roles/fleet batch")
        self.assertTrue(
            sched.resume(
                intent=grant["token"],
                actor="agent",
                source="cli",
                reason="delegated",
            )
        )
        resumed = self._scheduler_events("scheduler.resumed")[-1]
        self.assertEqual(resumed.payload["consuming_actor"], "agent")
        self.assertEqual(resumed.payload["grant_actor"], "operator")
        self.assertEqual(resumed.payload["grant_id"], grant["grant_id"])
        self.assertEqual(
            resumed.payload["instruction"], "resume after the roles/fleet batch"
        )
        self.assertNotIn("token", resumed.payload)
        sched.pause(actor="tui", reason="queue viewer", source="tui")
        with self.assertRaises(ResumeRefusedError) as ctx:
            sched.resume(intent=grant["token"], actor="agent", source="cli")
        self.assertEqual(ctx.exception.code, "scheduler.resume_refused_intent_used")
        self.assertTrue(sched.paused)

    def test_deploy_resumes_only_the_pause_it_wrote(self) -> None:
        sched = self._wired(initially_paused=False)
        self.assertTrue(
            sched.pause(
                actor="autofactory-deploy", reason="drain before restart", source="api"
            )
        )
        self.assertTrue(
            sched.resume(
                actor="autofactory-deploy", reason="activation complete", source="api"
            )
        )
        self.assertFalse(sched.paused)
        self.assertEqual(self._scheduler_events("scheduler.resume_refused"), [])

    def test_deploy_cannot_lift_a_human_pause(self) -> None:
        for human in ("operator", "tui"):
            with self.subTest(human=human):
                sched = self._wired(initially_paused=False)
                sched.pause(actor=human, reason="human hold", source=human)
                with self.assertRaises(ResumeRefusedError) as ctx:
                    sched.resume(
                        actor="autofactory-deploy", reason="deploy resume", source="api"
                    )
                self.assertIn("only a human may resume", str(ctx.exception))
                self.assertTrue(sched.paused)

    def test_deploy_self_resume_survives_a_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "scheduler-state.json"
            handlers = {
                stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES
            }
            before = FactoryScheduler(self.db, stage_handlers=handlers, state_path=state)
            before.pause(
                actor="autofactory-deploy", reason="drain before restart", source="api"
            )
            after = FactoryScheduler(
                self.db,
                stage_handlers=handlers,
                state_path=state,
                initially_paused=True,
            )
            self.assertTrue(after.paused)
            self.assertTrue(
                after.resume(
                    actor="autofactory-deploy", reason="activation complete", source="api"
                )
            )
            self.assertFalse(after.paused)

    def test_worker_self_release_requires_its_own_actor_and_reason(self) -> None:
        sched = self._wired(initially_paused=False)
        self.assertTrue(
            sched.pause(actor="agent-session", reason="agent stampede", source="api")
        )
        self.assertTrue(
            sched.resume(actor="agent-session", reason="agent stampede", source="api")
        )
        self.assertFalse(sched.paused)
        resumed = self._scheduler_events("scheduler.resumed")[-1]
        self.assertTrue(resumed.payload["self_release"])
        self.assertEqual(resumed.payload["pause_actor"], "agent-session")
        self.assertEqual(resumed.payload["pause_reason"], "agent stampede")

        self.assertTrue(
            sched.pause(actor="agent-session", reason="agent stampede", source="api")
        )
        for actor, reason in (
            ("agent-session", "a different reason"),
            ("agent-guard", "agent stampede"),
            ("operator", "agent stampede"),
        ):
            with self.subTest(actor=actor, reason=reason):
                with self.assertRaises(ResumeRefusedError) as ctx:
                    sched.resume(actor=actor, reason=reason, source="api")
                self.assertIn("only a pause it set itself", str(ctx.exception))
                self.assertTrue(sched.paused)
        refused = self._scheduler_events("scheduler.resume_refused")
        self.assertEqual(len(refused), 3)
        self.assertTrue(
            all(e.payload["pause_reason"] == "agent stampede" for e in refused)
        )

        # A reason-less worker pause self-releases for the same actor only.
        bare = self._wired(initially_paused=False)
        self.assertTrue(bare.pause(actor="agent-session"))
        self.assertTrue(bare.resume(actor="agent-session"))
        self.assertFalse(bare.paused)
        self.assertTrue(bare.pause(actor="agent-session"))
        with self.assertRaises(ResumeRefusedError):
            bare.resume(actor="agent-guard")
        self.assertTrue(bare.paused)

    def test_second_pause_cannot_overwrite_human_attribution(self) -> None:
        sched = self._wired(initially_paused=False)
        self.assertTrue(sched.pause(actor="tui", reason="human hold", source="tui"))
        self.assertFalse(
            sched.pause(actor="agent-session", reason="agent stampede", source="api")
        )
        self.assertEqual(sched.last_change["actor"], "tui")
        self.assertEqual(sched.last_change["reason"], "human hold")
        with self.assertRaises(ResumeRefusedError):
            sched.resume(actor="agent-session", reason="agent stampede", source="api")
        self.assertTrue(sched.paused)
        self.assertEqual(
            self._scheduler_events("scheduler.resume_refused")[-1].payload[
                "pause_actor"
            ],
            "tui",
        )

    def test_worker_self_release_survives_a_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "scheduler-state.json"
            handlers = {
                stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES
            }
            before = FactoryScheduler(self.db, stage_handlers=handlers, state_path=state)
            before.pause(actor="agent-session", reason="agent stampede", source="api")
            after = FactoryScheduler(
                self.db,
                stage_handlers=handlers,
                state_path=state,
                initially_paused=True,
            )
            self.assertTrue(after.paused)
            self.assertTrue(
                after.resume(
                    actor="agent-session", reason="agent stampede", source="api"
                )
            )
            self.assertFalse(after.paused)

    def test_paused_tick_runs_the_resolver_and_dispatches_nothing(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="held",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        sched = self._wired(initially_paused=True)
        with mock.patch.object(sched, "_resolve_gates_pass") as resolve:
            self.assertTrue(sched.tick().paused)
        resolve.assert_called_once()
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        sched.resume(actor="operator", reason="test")
        with mock.patch.object(sched, "_resolve_gates_pass") as resolve:
            report = sched.tick()
        resolve.assert_called_once()
        self.assertFalse(report.paused)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)

    def test_paused_tick_sweeps_wait_deadlines_without_dispatching(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="old blocked card",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7 * 3600))
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE items SET updated_at = ? WHERE id = ?", (old, item.id)
            )
        now = {"ts": time.time()}
        sched = self._wired(clock=lambda: now["ts"], initially_paused=True)
        with mock.patch.object(sched, "_resolve_gates_pass"):
            report = sched.tick()
        self.assertTrue(report.paused)
        # A paused tick freezes the wait clock: wall age never expires it.
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        events = [
            event
            for event in self.db.list_events(
                entity_type="item", entity_id=item.id, limit=20
            )
            if event.event_type == "wait.resolved"
        ]
        self.assertEqual(events, [])

        # Only active time after resume crosses the 6h blocked deadline.
        sched.resume(actor="operator", reason="test")
        now["ts"] += 7 * 3600
        with mock.patch.object(sched, "_resolve_gates_pass"):
            report = sched.tick()
        self.assertFalse(report.paused)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)
        events = [
            event
            for event in self.db.list_events(
                entity_type="item", entity_id=item.id, limit=20
            )
            if event.event_type == "wait.resolved"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["outcome"], "proceed")

    def test_dispatch_one_refuses_when_the_pause_lands_mid_tick(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="held mid tick",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        calls: list[str] = []
        sched = self._wired()
        sched.register_handler(Stage.FIT_ASSESSMENT, lambda it: calls.append(it.id))
        sched.pause(actor="tui", source="tui", reason="hold")
        skipped: dict[str, str] = {}
        self.assertFalse(
            sched._dispatch_one(
                Track.PRODUCTION,
                RankedItem(item, 1.0, (), 0.0),
                skipped=skipped,
                errors=[],
                dispatched=[],
                support_dispatched=[],
            )
        )
        self.assertEqual(skipped[item.id], "scheduler_paused")
        self.assertEqual(calls, [])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_inline_handler_raising_dispatch_paused_is_requeued(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="inline pause",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        sched = self._wired()

        def paused_handler(_it) -> None:
            raise DispatchPaused("pause landed after the tick check")

        sched.register_handler(Stage.FIT_ASSESSMENT, paused_handler)
        skipped: dict[str, str] = {}
        self.assertTrue(
            sched._dispatch_one(
                Track.PRODUCTION,
                RankedItem(item, 1.0, (), 0.0),
                skipped=skipped,
                errors=[],
                dispatched=[],
                support_dispatched=[],
            )
        )
        self.assertEqual(skipped[item.id], "dispatch_refused:scheduler_paused")
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        reasons = [
            e.payload.get("reason", "")
            for e in self.db.list_recent_events(
                entity_type="item", entity_id=item.id, event_type="item.transitioned", limit=10
            )
        ]
        self.assertIn("scheduler paused", " ".join(reasons))

    def test_priority_weighting_floats_unblocking_work_above_lighter_independent_work(self) -> None:
        # Item A takes 2.0h but transitively blocks B (3.0h) and C (4.0h) -> weight = 2 - 7 = -5.0
        a = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Blocker A",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=2.0,
        )
        b = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Downstream B",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=3.0,
        )
        c = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Downstream C",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=4.0,
        )
        # Independent item D takes only 0.5h -> weight = +0.5
        d = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Light D",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=0.5,
        )
        # Priority tier 1 item E always ranks first regardless of weight!
        e = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Priority Tier 1 E",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            priority_tier=1,
            estimate_h=5.0,
        )
        self.db.add_dependency(a.id, b.id)
        self.db.add_dependency(b.id, c.id)

        ranked, skipped = rank_queued_items(self.db)
        self.assertEqual([r.item.id for r in ranked], [e.id, a.id, d.id])
        self.assertAlmostEqual(ranked[1].weight, -5.0)
        self.assertIn(b.id, skipped)
        self.assertIn(c.id, skipped)

    def test_completed_census_edges_are_visible_but_live_blockers_still_hold_work(self) -> None:
        census = self.db.create_item(
            item_id="picom-census-snapshot",
            kind=ItemKind.MAINTENANCE,
            title="Completed Picom upstream census snapshot",
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        follow_up = self.db.create_item(
            item_id="picom-follow-up",
            kind=ItemKind.MAINTENANCE,
            title="Picom follow-up after the completed census",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        live_blocker = self.db.create_item(
            item_id="picom-live-blocker",
            kind=ItemKind.MAINTENANCE,
            title="Outstanding Picom prerequisite",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        held_follow_up = self.db.create_item(
            item_id="picom-held-follow-up",
            kind=ItemKind.MAINTENANCE,
            title="Picom follow-up with a live blocker",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.add_dependency(census.id, follow_up.id)
        self.db.add_dependency(live_blocker.id, held_follow_up.id)

        ranked, skipped = rank_queued_items(self.db)

        self.assertIn((census.id, follow_up.id), {
            (dep.blocker_id, dep.blocked_id) for dep in self.db.list_dependencies()
        })
        self.assertIn(follow_up.id, [entry.item.id for entry in ranked])
        self.assertNotIn(follow_up.id, skipped)
        self.assertEqual(skipped[held_follow_up.id], f"blocked_by:{live_blocker.id}")
        self.assertNotIn(held_follow_up.id, [entry.item.id for entry in ranked])

    def test_support_track_items_are_never_ranked_as_production(self) -> None:
        support = self.db.create_item(
            kind=ItemKind.MODEL, title="Support backlog", track=Track.SUPPORT
        )
        production = self.db.create_item(
            kind=ItemKind.MODEL, title="Production fit", stage=Stage.FIT_ASSESSMENT
        )
        ranked, _ = rank_queued_items(self.db)
        ranked_ids = [r.item.id for r in ranked]
        self.assertIn(production.id, ranked_ids)
        self.assertNotIn(support.id, ranked_ids)

        support_ranked, _ = rank_support_items(self.db)
        self.assertEqual([r.item.id for r in support_ranked], [support.id])

    def test_support_ranking_honours_gates_blockers_and_backoff(self) -> None:
        gated = self.db.create_item(
            kind=ItemKind.MODEL, title="Gated support", track=Track.SUPPORT
        )
        blocker = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocking support", track=Track.SUPPORT
        )
        blocked = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocked support", track=Track.SUPPORT
        )
        backed_off = self.db.create_item(
            kind=ItemKind.MODEL, title="Backed-off support", track=Track.SUPPORT
        )
        ready = self.db.create_item(
            kind=ItemKind.MODEL, title="Ready support", track=Track.SUPPORT
        )
        self.db.open_gate(
            gated.id,
            GateType.FAILURE_TRIAGE,
            summary="needs a decision",
            actor="operator",
            pause_item=False,
        )
        self.db.add_dependency(blocker.id, blocked.id)
        self.db.update_item(backed_off.id, next_retry_at=time.time() + 300.0)

        ranked, skipped = rank_support_items(self.db)
        ids = [r.item.id for r in ranked]
        self.assertEqual(ids, [blocker.id, ready.id])
        self.assertEqual(skipped[gated.id], "unresolved_gate")
        self.assertEqual(skipped[blocked.id], f"blocked_by:{blocker.id}")
        self.assertTrue(skipped[backed_off.id].startswith("retry_backoff:"))

    def test_support_dispatch_is_capped_and_kill_switch_works(self) -> None:
        for idx in range(3):
            self.db.create_item(
                kind=ItemKind.MODEL, title=f"Support {idx}", track=Track.SUPPORT
            )
        handlers = {stage: mock.Mock() for stage in (Stage.BACKLOG,)}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=True,
            support_max_runs=1,
            support_overflow_runs=0,
            dispatch_slots_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(len(report.support_dispatched), 1)
        self.assertEqual(len(report.dispatched), 1)
        self.assertEqual(handlers[Stage.BACKLOG].call_count, 1)

        for item in self.db.list_items(status=ItemStatus.RUNNING.value):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.QUEUED,
                expected_status=ItemStatus.RUNNING,
                actor="test",
            )
        off = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=False,
            support_max_runs=1,
            dispatch_slots_fn=lambda: 4,
        )
        report = off.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(handlers[Stage.BACKLOG].call_count, 1)

    def test_merge_lane_dispatches_single_flight_without_queued_version_churn(self) -> None:
        first = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #1",
            item_id="item-merge-pr-1",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/1",
            spec={"merge": {"pr_number": 1, "state": "queued"}},
            actor="test",
        )
        second = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #2",
            item_id="item-merge-pr-2",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            pr_url="https://github.com/example/repo/pull/2",
            spec={"merge": {"pr_number": 2, "state": "queued"}},
            actor="test",
        )
        calls: list[str] = []
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers={Stage.BACKLOG: lambda it: calls.append(it.id)},
            support_dispatch=True,
            support_max_runs=1,
            merge_lane_cap=32,
            dispatch_slots_fn=lambda: 8,
            clock=lambda: time.time() + 10.0,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, (first.id,))
        self.assertEqual(calls, [first.id])
        self.assertEqual(self.db.get_item(first.id).status, ItemStatus.RUNNING)
        waiting = self.db.get_item(second.id)
        self.assertEqual(waiting.status, ItemStatus.QUEUED)
        self.assertEqual(waiting.version, second.version)
        self.assertEqual(report.skipped_reasons[second.id], "merge_in_flight")

        again = scheduler.tick(max_dispatches=4)
        self.assertEqual(again.support_dispatched, ())
        self.assertEqual(calls, [first.id])
        self.assertEqual(self.db.get_item(second.id).version, second.version)
        self.assertEqual(again.skipped_reasons[second.id], "merge_in_flight")

        self.db.transition_item(
            first.id,
            to_stage=Stage.VERIFYING,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        self.db.transition_item(
            first.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        next_report = scheduler.tick(max_dispatches=4)
        self.assertEqual(next_report.support_dispatched, (second.id,))
        self.assertEqual(calls, [first.id, second.id])

    def test_support_cap_is_one_lever_with_production_priority(self) -> None:
        for idx in range(2):
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Production {idx}",
                stage=Stage.FIT_ASSESSMENT,
            )
        for idx in range(3):
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Support {idx}",
                track=Track.SUPPORT,
            )
        prod = {stage: mock.Mock() for stage in (Stage.FIT_ASSESSMENT,)}
        support = {stage: mock.Mock() for stage in (Stage.BACKLOG,)}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers=prod,
            support_handlers=support,
            support_dispatch=True,
            support_max_runs=2,
            support_overflow_runs=0,
            clock=lambda: time.time() + 10.0,
            dispatch_slots_fn=lambda: 5,
        )
        report = scheduler.tick(max_dispatches=5)
        self.assertEqual(len(report.dispatched), 4)
        self.assertEqual(len(report.support_dispatched), 2)
        self.assertEqual(
            list(report.skipped_reasons.values()), ["at_track_limit:support"]
        )

    def test_support_done_unblocks_a_production_fit_row(self) -> None:
        blocker = self.db.create_item(
            kind=ItemKind.MODEL, title="Support blocker", track=Track.SUPPORT
        )
        production = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Blocked production fit",
            stage=Stage.FIT_ASSESSMENT,
        )
        self.db.add_dependency(blocker.id, production.id)
        ranked, skipped = rank_queued_items(self.db)
        self.assertNotIn(production.id, [entry.item.id for entry in ranked])
        self.assertEqual(skipped[production.id], f"blocked_by:{blocker.id}")

        self.db.reassess_item(
            blocker.id,
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            actor="test",
            reason="support work complete",
        )
        ranked, skipped = rank_queued_items(self.db)
        self.assertIn(production.id, [entry.item.id for entry in ranked])
        self.assertNotIn(production.id, skipped)

    def test_support_boot_needs_free_nodes_but_other_support_work_does_not(self) -> None:
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Boot support",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            node_cost=2,
            tp=2,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 2,
                    }
                }
            },
        )
        research = self.db.create_item(
            kind=ItemKind.MODEL, title="Research support", track=Track.SUPPORT
        )
        handlers = {
            Stage.VERIFYING: mock.Mock(),
            Stage.BACKLOG: mock.Mock(),
        }
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=True,
            support_max_runs=2,
            available_nodes_fn=lambda: 1,
            dispatch_slots_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, (research.id,))
        self.assertEqual(
            report.skipped_reasons[boot.id],
            "insufficient_nodes:need=2,free=1",
        )

    def test_support_boot_capacity_gate_uses_the_recorded_boot_shape(self) -> None:
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Boot support",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            node_cost=1,
            tp=1,
            pp=1,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/explore/example.yaml",
                        "node_cost": 4,
                    }
                }
            },
        )
        handlers = {Stage.VERIFYING: mock.Mock()}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=True,
            available_nodes_fn=lambda: 2,
            dispatch_slots_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(
            report.skipped_reasons[boot.id],
            "insufficient_nodes:need=4,free=2",
        )
        handlers[Stage.VERIFYING].assert_not_called()

    def test_pair_boot_legs_require_nodes_without_a_top_level_recipe_path(self) -> None:
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Pair boot support",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            node_cost=2,
            tp=2,
            pp=1,
            spec={
                "support": {
                    "verification_boot": {
                        "legs": [
                            {"label": "control", "recipe_path": "recipes/explore/a.yaml"},
                            {"label": "treated", "recipe_path": "recipes/explore/b.yaml"},
                        ]
                    }
                }
            },
        )
        handlers = {Stage.VERIFYING: mock.Mock()}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers=handlers,
            support_dispatch=True,
            available_nodes_fn=lambda: 1,
            dispatch_slots_fn=lambda: 4,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(
            report.skipped_reasons[boot.id],
            "insufficient_nodes:need=2,free=1",
        )
        handlers[Stage.VERIFYING].assert_not_called()

    def test_production_keeps_priority_while_support_has_a_free_slot(self) -> None:
        for idx in range(2):
            self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Production {idx}",
                stage=Stage.FIT_ASSESSMENT,
            )
        self.db.create_item(kind=ItemKind.MODEL, title="Support", track=Track.SUPPORT)
        prod = {Stage.FIT_ASSESSMENT: mock.Mock()}
        support = {Stage.BACKLOG: mock.Mock()}
        scheduler = FactoryScheduler(
            self.db,
            stage_handlers=prod,
            support_handlers=support,
            support_dispatch=True,
            support_max_runs=1,
            clock=lambda: time.time() + 10.0,
            dispatch_slots_fn=lambda: 2,
        )
        report = scheduler.tick(max_dispatches=2)
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(set(report.dispatched), {i.id for i in self.db.list_items(status="running")})

    def test_dynamic_pull_prevents_static_slice_node_stranding_negative_control(self) -> None:
        """Negative control: a 4-node item waiting for nodes MUST NOT strand a 1-node item when 2 nodes are free."""
        big = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Big 4-node arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            priority_tier=1,
            node_cost=4,
            tp=4,
            pp=1,
        )
        small = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Small 1-node arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            priority_tier=10,
            node_cost=1,
            tp=1,
            pp=1,
        )
        ran: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: lambda it: ran.append(it.id)},
            available_nodes_fn=lambda: 2,
        )
        report = sched.tick()
        self.assertEqual(report.dispatched, (small.id,))
        self.assertEqual(ran, [small.id])
        self.assertIn("insufficient_nodes", report.skipped_reasons[big.id])

    def test_unapproved_gate_bypass_refusal_and_unhandled_exception_pause_control(self) -> None:
        """Negative controls: unresolved gate blocks dispatch; unhandled exception opens unknown_exception gate."""
        gated = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Gated Item",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(gated.id, GateType.POST_FIT, summary="wait for approval", pause_item=False)

        boomer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Boomer Item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

        def _boom(_it):
            raise RuntimeError("unexpected transport meltdown")

        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                Stage.PRE_PRODUCTION: lambda _it: self.fail("gated item MUST NOT be dispatched"),
                Stage.FIT_ASSESSMENT: _boom,
            },
        )
        report = sched.tick()
        self.assertEqual(report.dispatched, (boomer.id,))
        self.assertEqual(report.skipped_reasons.get(gated.id), "unresolved_gate")
        self.assertEqual(len(report.errors), 1)

        paused_boomer = self.db.get_item(boomer.id)
        assert paused_boomer is not None
        self.assertEqual(paused_boomer.status, ItemStatus.BLOCKED)
        gates = self.db.list_gates(item_id=boomer.id, gate_type=GateType.UNKNOWN_EXCEPTION)
        self.assertEqual(len(gates), 1)
        self.assertIn("unexpected transport meltdown", gates[0].summary)

        # Pausing scheduler stops all dispatches.
        sched.pause(actor="operator")
        r_paused = sched.tick()
        self.assertTrue(r_paused.paused)
        self.assertEqual(r_paused.dispatched, ())

    def test_a_pending_deploy_fence_refuses_dispatch_without_pausing(self) -> None:
        """Mutation control: drop the fence branch and the queued item dispatches."""
        with tempfile.TemporaryDirectory() as td:
            pending = Path(td) / "deploy-pending.json"
            pending.write_text(
                json.dumps(
                    {
                        "deployed_head": "a" * 40,
                        "main_head": "b" * 40,
                        "detected_at": "2026-12-08T00:00:00.000000Z",
                    }
                ),
                encoding="utf-8",
            )
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="Fenced arm",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            ran: list[str] = []
            sched = FactoryScheduler(
                self.db,
                stage_handlers={Stage.FIT_ASSESSMENT: lambda it: ran.append(it.id)},
                deploy_pending_path=pending,
            )
            report = sched.tick()
            self.assertEqual(report.fenced, "deploy_pending")
            self.assertFalse(report.paused, "a fence is not a pause")
            self.assertEqual(ran, [])
            self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
            self.assertEqual(report.skipped_reasons.get(item.id), "deploy_pending")

            pending.unlink()
            cleared = sched.tick()
            self.assertEqual(cleared.fenced, "")
            self.assertEqual(ran, [item.id], "clearing the marker resumes dispatch")

    def test_exclusive_boot_reserves_its_node_before_a_higher_weight_production_item(self) -> None:
        """The 05:24 failure: weight 5.00 production took the pinned node the pair needed."""
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        lm = LeaseManager(self.db, make_test_fleet_config())
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="exclusive pair boot",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            estimate_h=0.35,
            spec={
                "budget": {"allowed_h": 12.0, "allowed_usd": 3.0},
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/example",
                        "pin_hosts": ["node-30"],
                        "exclusive": True,
                    }
                },
            },
        )
        production = self.db.create_item(
            kind=ItemKind.MODEL,
            title="production perf",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            estimate_h=5.0,
        )
        booted: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers={Stage.VERIFYING: lambda item: booted.append(item.id)},
            support_dispatch=True,
            lease_manager=lm,
            dispatch_slots_fn=lambda: 4,
        )
        report = sched.tick()
        self.assertEqual(booted, [boot.id])
        reservation = self.db.list_reservations()[0]
        self.assertEqual(reservation.holder_item_id, boot.id)
        self.assertGreater(
            reservation.expires_at - time.time(),
            11.9 * 3600.0,
            "the window lives for the item's 12 h budget, not its short estimate",
        )
        holds = [
            self.db.get_lease(lease_id)
            for lease_id in reservation.lease_ids
            if not self.db.get_lease(lease_id).released_at
        ]
        self.assertEqual([lease.node_ids for lease in holds], [("node-30",)])
        self.assertNotIn(boot.id, report.skipped_reasons)
        # The production item cannot take the pinned node while the window lives.
        with self.assertRaises(ConflictError) as caught:
            lm.acquire_nodes(
                ["node-30"],
                holder="production",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=600.0,
                item_id=production.id,
            )
        self.assertIn(boot.id, str(caught.exception))
        # Completion releases the window without anyone touching it.
        self.db.update_item(boot.id, spec={"no_pr_reason": "test"}, actor="test")
        self.db.transition_item(
            boot.id,
            to_status=ItemStatus.DONE,
            to_stage=Stage.DONE,
            expected_status=ItemStatus.RUNNING,
            actor="test",
        )
        sched.tick()
        self.assertTrue(self.db.get_reservation(reservation.id).released_at)
        lease = lm.acquire_nodes(
            ["node-30"], holder="next", purpose=LeasePurpose.MANUAL, ttl_s=60.0
        )
        self.assertEqual(lease.node_ids, ("node-30",))

    def test_exclusive_boot_waits_queued_with_its_reason_when_the_node_never_frees(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        lm = LeaseManager(self.db, make_test_fleet_config())
        lm.acquire_nodes(
            ["node-30"],
            holder="manual",
            purpose=LeasePurpose.MANUAL,
            ttl_s=6000.0,
        )
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="exclusive pair boot",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            spec={
                "support": {
                    "verification_boot": {
                        "recipe_path": "recipes/example",
                        "pin_hosts": ["node-30"],
                        "exclusive": True,
                    }
                }
            },
        )
        booted: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers={Stage.VERIFYING: lambda item: booted.append(item.id)},
            support_dispatch=True,
            lease_manager=lm,
            dispatch_slots_fn=lambda: 4,
        )
        first = sched.tick()
        self.assertEqual(booted, [])
        self.assertEqual(self.db.get_item(boot.id).status, ItemStatus.QUEUED)
        self.assertTrue(first.skipped_reasons[boot.id].startswith("exclusive_waiting:"))
        reservations = self.db.list_reservations()
        self.assertEqual(len(reservations), 1)
        self.assertIn("node-30", reservations[0].node_ids)
        state = self.db.get_item(boot.id).spec["support"]["reservation"]
        self.assertEqual(state["id"], reservations[0].id)
        self.assertIn("node-30", state["waiting_on"])
        second = sched.tick()
        self.assertEqual(len(self.db.list_reservations()), 1)
        self.assertEqual(second.skipped_reasons[boot.id], first.skipped_reasons[boot.id])


    def test_expire_unused_leases_releases_only_unlaunched_leases(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        sched = FactoryScheduler(
            self.db, lease_manager=LeaseManager(self.db, make_test_fleet_config())
        )
        now = time.time()
        stale = self.db.create_lease(
            holder="support:item",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34"),
            expires_at=now - 10,
        )
        launched = self.db.create_lease(
            holder="support:item2",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-35",),
            expires_at=now - 10,
            launch_meta={"sparkrun_task_id": "sparkrun_live"},
        )
        self.assertEqual(sched.expire_unused_leases(now), [stale.id])
        self.assertTrue(self.db.get_lease(stale.id).released_at)
        # A launched lease is left to the verified container reaper.
        self.assertFalse(self.db.get_lease(launched.id).released_at)

    def test_expire_unused_leases_releases_an_ended_hold_before_its_ttl(self) -> None:
        """An unlaunched reservation for an item that stopped running frees its nodes."""
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        sched = FactoryScheduler(
            self.db, lease_manager=LeaseManager(self.db, make_test_fleet_config())
        )
        parked = self.db.create_item(
            kind=ItemKind.MODEL, title="parked", track=Track.SUPPORT
        )
        self.db.transition_item(
            parked.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        live = self.db.create_item(
            kind=ItemKind.MODEL, title="live", track=Track.SUPPORT
        )
        self.db.transition_item(
            live.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        now = time.time()
        ended = self.db.create_lease(
            holder=f"support:{parked.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-31",),
            item_id=parked.id,
            expires_at=now + 7200.0,
        )
        held = self.db.create_lease(
            holder=f"support:{live.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=("node-32",),
            item_id=live.id,
            expires_at=now + 7200.0,
        )
        self.db.transition_item(
            parked.id,
            to_status=ItemStatus.AWAITING_APPROVAL,
            expected_status=ItemStatus.RUNNING,
        )

        self.assertEqual(sched.expire_unused_leases(now), [ended.id])
        self.assertTrue(self.db.get_lease(ended.id).released_at)
        # A running item's live reservation keeps its nodes.
        self.assertFalse(self.db.get_lease(held.id).released_at)


import json
import tempfile
from pathlib import Path

from autofactory.db import FactoryDB
from autofactory.intake import IntakePolicy
from autofactory.trackpolicy import RepinPolicy, TrackPolicies
from autofactory.scheduler import FactoryScheduler, ResumeRefusedError


class SchedulerAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.state = Path(self._td.name) / "scheduler.json"
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_client_normalizer_is_strict(self) -> None:
        from autofactory.scheduler import normalize_client

        self.assertEqual(normalize_client(None), {})
        self.assertEqual(normalize_client("192.0.2.1"), {})
        record = normalize_client(
            {
                "remote_addr": " 192.0.2.1 ",
                "user_agent": "a" * 400,
                "user": None,
                "extra": "x",
            }
        )
        self.assertEqual(record["remote_addr"], "192.0.2.1")
        self.assertEqual(record["user_agent"], "a" * 300)
        self.assertEqual(record["user"], "")
        self.assertNotIn("extra", record)

    def test_last_change_persists_and_restores_when_not_paused(self) -> None:
        client = {
            "remote_addr": "198.51.100.7",
            "user_agent": "audit-test-agent/1.0",
            "user": "alice",
        }
        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES
            },
            state_path=self.state,
        )
        sched.pause(actor="web-ui", reason="audit pause", source="web", client=client)
        change = sched.last_change
        self.assertEqual(change["action"], "pause")
        self.assertEqual(change["client"], client)
        change["client"]["user"] = "tampered"
        self.assertEqual(sched.last_change["client"]["user"], "alice")
        persisted = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(persisted["last_change"]["action"], "pause")
        self.assertEqual(persisted["client"], client)
        sched.resume(
            intent=sched.mint_resume_intent(actor="web-ui", source="web")["token"],
            reason="audit resume",
            client=client,
        )
        restored = FactoryScheduler(
            self.db,
            stage_handlers={
                stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES
            },
            state_path=self.state,
        )
        self.assertFalse(restored.paused)
        self.assertEqual(restored.last_change["action"], "resume")
        self.assertEqual(restored.last_change["reason"], "audit resume")

    def test_resume_refused_payload_carries_client_and_refusal_holds(self) -> None:
        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES
            },
            state_path=self.state,
        )
        sched.pause(actor="web-ui", reason="hold", source="web")
        client = {"remote_addr": "198.51.100.7", "user_agent": "worker/1.0", "user": ""}
        with self.assertRaises(ResumeRefusedError):
            sched.resume(actor="cli", reason="worker", source="cli", client=client)
        events = self.db.list_events(
            entity_type="scheduler", entity_id="scheduler", limit=10
        )
        refused = [event for event in events if "pause_actor" in event.payload]
        self.assertTrue(refused)
        self.assertEqual(refused[0].payload["client"], client)
        self.assertTrue(sched.paused)


if __name__ == "__main__":
    unittest.main()


class DiscoveryTrackPassTests(unittest.TestCase):
    """The two tick-driven discovery passes: cadence, switches and their state."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "recipes").mkdir()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.now = [time.time() + 10.0]

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _card(self, title: str) -> object:
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source="discovery",
            model_repo=f"org/{title}",
            spec={"source": "discovery"},
        )

    def _scheduler(self, policies, **kwargs) -> FactoryScheduler:
        return FactoryScheduler(
            self.db,
            clock=lambda: self.now[0],
            intake_repo_dir=self.root,
            track_policies=policies,
            **kwargs,
        )

    def test_a_second_tick_inside_the_cadence_promotes_nothing(self) -> None:
        first = self._card("a")
        second = self._card("b")
        policy = IntakePolicy(enabled=True, min_age_s=0.0, per_tick=1, min_interval_s=300.0)
        sched = self._scheduler(TrackPolicies(intake_new=policy))

        self.assertEqual(sched.tick().intake["promoted"], [first.id])
        self.assertEqual(sched.tick().intake["promoted"], [])
        self.assertEqual(self.db.get_item(second.id).stage, Stage.INTAKE_NEW)

        self.now[0] += 301.0
        self.assertEqual(sched.tick().intake["promoted"], [second.id])

    def test_a_disabled_policy_leaves_the_queue_identical(self) -> None:
        card = self._card("a")
        sched = self._scheduler(
            TrackPolicies(
                intake_new=IntakePolicy(enabled=False),
                intake_repin=RepinPolicy(enabled=False),
            )
        )
        before = self.db.get_item(card.id)

        report = sched.tick()

        after = self.db.get_item(card.id)
        self.assertFalse(report.intake["enabled"])
        self.assertEqual(
            (after.stage, after.status, after.version),
            (before.stage, before.status, before.version),
        )
        self.assertEqual(self.db.list_stage_state(), [])

    def test_a_pass_records_stage_state_and_an_audit_event(self) -> None:
        self._card("a")
        sched = self._scheduler(
            TrackPolicies(intake_new=IntakePolicy(enabled=True, min_age_s=0.0))
        )

        sched.tick()

        state = self.db.get_stage_state(Stage.INTAKE_NEW)
        self.assertIsNotNone(state)
        self.assertEqual(state["last_outcome"], "ok")
        self.assertIn("promoted 1", state["last_detail"])
        events = [
            event
            for event in self.db.list_events(entity_type="scheduler")
            if event.event_type == "scheduler.intake_new_pass"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["outcome"], "ok")

    def test_the_pass_runs_while_dispatch_is_paused(self) -> None:
        card = self._card("a")
        sched = self._scheduler(
            TrackPolicies(intake_new=IntakePolicy(enabled=True, min_age_s=0.0)),
            initially_paused=True,
        )

        report = sched.tick()

        self.assertTrue(report.paused)
        self.assertEqual(report.intake["promoted"], [card.id])
        self.assertEqual(self.db.get_item(card.id).stage, Stage.FIT_ASSESSMENT)

    def test_the_tick_reads_the_live_policy_each_tick(self) -> None:
        card = self._card("a")
        live = {"enabled": False}
        sched = self._scheduler(
            lambda: TrackPolicies(
                intake_new=IntakePolicy(enabled=live["enabled"], min_age_s=0.0)
            )
        )

        sched.tick()
        self.assertEqual(self.db.get_item(card.id).stage, Stage.INTAKE_NEW)
        live["enabled"] = True
        sched.tick()
        self.assertEqual(self.db.get_item(card.id).stage, Stage.FIT_ASSESSMENT)
