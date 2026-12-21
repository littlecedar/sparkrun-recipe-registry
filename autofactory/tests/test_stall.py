"""Stall supervision, queue fairness, and the health surface."""

from __future__ import annotations

import time
from pathlib import Path
import json
import shlex
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory import health
from autofactory.api import FactoryAPI
from types import SimpleNamespace

from autofactory import dag
from autofactory.config import SchedulerConfig
from autofactory.db import FactoryDB
from autofactory.fleet import ReapResult
from autofactory.leases import LeaseManager
from autofactory.models import (
    TRACK_STAGES,
    GateStatus,
    GateType,
    LeasePurpose,
    GateViolationError,
    ItemKind,
    ItemStatus,
    InvalidTransitionError,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.runtime import FactoryRuntime
from autofactory.scheduler import FactoryScheduler, rank_support_items
from autofactory.ssh import SSHResult
from tests.support import FakeSSHTransport, make_test_fleet_config
from tests.test_runtime import _cfg


class HealthDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL, title="support", track=Track.SUPPORT
        )
        self.db.transition_item(
            self.item.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        self.transcript = self.tmp / "omp-backlog-run-test.jsonl"
        self.transcript.write_text("{}\n", encoding="utf-8")
        self.run = self.db.create_stage_run(
            item_id=self.item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-test",
            log_path=str(self.transcript),
        )

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _pid_file(self, pid: int) -> None:
        self.transcript.with_suffix(".pid").write_text(str(pid), encoding="utf-8")

    def test_silent_run_with_dead_process_is_stalled_with_evidence(self) -> None:
        self._pid_file(424242)
        verdicts = health.inspect_runs(
            self.db, now=time.time() + 2000.0, silence_s=900.0, alive=lambda _pid: False
        )
        self.assertEqual(len(verdicts), 1)
        self.assertTrue(verdicts[0].stalled)
        self.assertEqual(verdicts[0].pid, 424242)
        self.assertFalse(verdicts[0].pid_alive)
        self.assertIn("is gone", verdicts[0].reason)

    def test_live_process_is_never_reaped_even_when_silent(self) -> None:
        self._pid_file(424242)
        verdicts = health.inspect_runs(
            self.db, now=time.time() + 2000.0, silence_s=900.0, alive=lambda _pid: True
        )
        self.assertFalse(verdicts[0].stalled)
        self.assertIn("alive", verdicts[0].reason)

    def test_recent_progress_keeps_a_run_alive(self) -> None:
        self._pid_file(424242)
        self.db.append_event(
            "stage_run", "run-test", "stage_run.progress", payload={"line": "tool: bash"}
        )
        verdicts = health.inspect_runs(
            self.db, now=time.time() + 10.0, silence_s=900.0, alive=lambda _pid: False
        )
        self.assertFalse(verdicts[0].stalled)

    def test_missing_pid_is_unverified_never_stalled(self) -> None:
        verdicts = health.inspect_runs(
            self.db, now=time.time() + 2000.0, silence_s=900.0, alive=lambda _pid: False
        )
        self.assertFalse(verdicts[0].stalled)
        self.assertIn("unverified", verdicts[0].reason)


class QueueFairnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _support(self, title: str) -> str:
        item = self.db.create_item(kind=ItemKind.MODEL, title=title, track=Track.SUPPORT)
        return item.id

    def test_requeued_old_item_no_longer_jumps_a_long_waiting_item(self) -> None:
        long_waiter = self._support("long waiting")
        requeued = self._support("old but just requeued")
        self.db._conn().execute(
            "UPDATE items SET created_at = ?, updated_at = ? WHERE id = ?",
            ("2026-12-01T00:00:00.000000Z", "2026-12-06T10:00:00.000000Z", long_waiter),
        )
        self.db._conn().execute(
            "UPDATE items SET created_at = ?, updated_at = ? WHERE id = ?",
            ("2026-11-01T00:00:00.000000Z", "2026-12-06T12:00:00.000000Z", requeued),
        )
        ranked, _ = rank_support_items(self.db)
        self.assertEqual([r.item.id for r in ranked], [long_waiter, requeued])

    def test_held_lease_beats_an_older_queued_item(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        older = self._support("older")
        reserved = self._support("reserved")
        now = time.time()
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?",
            (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600)),
                older,
            ),
        )
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?",
            (
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60)),
                reserved,
            ),
        )
        self.db.create_lease(
            holder=f"support:{reserved}",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34"),
            item_id=reserved,
            expires_at=time.time() + 3600,
            actor="scheduler",
        )
        # The held lease lifts the retry bound: the capacity is already committed.
        self.db.transition_item(
            reserved,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        self.db.transition_item(
            reserved,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            updates={"retry_count": 3},
            actor="test",
        )
        ranked, _ = rank_support_items(self.db, max_attempts=3)
        self.assertEqual([entry.item.id for entry in ranked], [reserved, older])
        handler = mock.Mock()
        sched = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers={Stage.BACKLOG: handler},
            support_dispatch=True,
            support_max_runs=1,
            support_overflow_runs=0,
            dispatch_slots_fn=lambda: 4,
        )
        report = sched.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, (reserved,))

    def test_health_names_a_held_reservation_that_is_not_dispatched(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        item = self._support("reserved")
        self.db.create_lease(
            holder=f"support:{item}",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34"),
            item_id=item,
            expires_at=time.time() + 3600,
            actor="scheduler",
        )
        snap = health.snapshot(self.db)
        row = {r["item_id"]: r for r in snap["reservations"]}[item]
        self.assertTrue(row["leased"])
        self.assertFalse(row["dispatched"])
        self.assertIn("not dispatched", row["reason"])
        self.assertTrue(snap["unhealthy"])

    def test_health_accepts_a_reservation_whose_item_is_running(self) -> None:
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        item = self._support("reserved")
        self.db.create_lease(
            holder=f"support:{item}",
            purpose=LeasePurpose.MANUAL,
            node_ids=("node-31", "node-32", "node-33", "node-34"),
            item_id=item,
            expires_at=time.time() + 3600,
            actor="scheduler",
        )
        self.db.transition_item(
            item, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        snap = health.snapshot(self.db)
        row = {r["item_id"]: r for r in snap["reservations"]}[item]
        self.assertTrue(row["dispatched"])
        self.assertEqual(row["reason"], "")
        self.assertFalse(snap["unhealthy"])

    def test_health_lists_awaiting_items_without_a_pending_owner_gate(self) -> None:
        # Seed the invalid legacy state directly: awaiting_approval, no owner gate.
        item = self._support("stuck awaiting")
        self.db._conn().execute(
            "UPDATE items SET status = 'awaiting_approval', version = version + 1 WHERE id = ?",
            (item,),
        )
        gate = self.db.open_gate(
            item,
            GateType.FAILURE_TRIAGE,
            summary="deferred technical card",
            details={"support_class": "technical"},
            actor="runtime",
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )
        snap = health.snapshot(self.db)
        rows = {row["item_id"]: row for row in snap["awaiting_without_owner_gate"]}
        self.assertIn(item, rows)
        self.assertEqual(rows[item]["gates"][0]["id"], gate.id)
        self.assertEqual(rows[item]["gates"][0]["status"], "deferred")
        self.assertTrue(snap["unhealthy"])

    def test_health_reports_production_delegation_without_flagging_it(self) -> None:
        support = self._support("carrying the probe")
        prod = self.db.create_item(
            kind=ItemKind.MODEL,
            title="production waiting on the probe",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(
            prod.id,
            GateType.SHIP_OR_RETIRE,
            summary="probe delegated to support",
            details={"agent_handling": {"state": "active", "support_item_id": support}},
            actor="operator",
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )
        snap = health.snapshot(self.db)
        self.assertEqual(snap["awaiting_without_owner_gate"], [])
        rows = {row["item_id"]: row for row in snap["production_waiting_on_delegation"]}
        self.assertIn(prod.id, rows)
        self.assertEqual(rows[prod.id]["support_item_id"], support)
        self.assertEqual(rows[prod.id]["status"], "queued")
        self.assertEqual(
            rows[prod.id]["sentence"],
            f"waiting on delegated support item {support}",
        )
        self.assertNotIn("waiting on delegated support item", snap["banner"])
        self.assertFalse(snap["unhealthy"])

        # A legacy row still parked in awaiting_approval with only a deferred
        # owner gate has no pending owner gate: it is an invisible approval now.
        self.db._conn().execute(
            "UPDATE items SET status = 'awaiting_approval', version = version + 1 WHERE id = ?",
            (prod.id,),
        )
        snap = health.snapshot(self.db)
        self.assertEqual(
            [row["item_id"] for row in snap["awaiting_without_owner_gate"]], [prod.id]
        )
        rows = {row["item_id"]: row for row in snap["production_waiting_on_delegation"]}
        self.assertEqual(rows[prod.id]["status"], "awaiting_approval")
        self.assertTrue(snap["unhealthy"])

    def test_health_lists_support_items_waiting_on_a_deploy(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="waits on the daemon build",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
            spec={
                "support": {
                    "deploy_required": {
                        "summary": "restart autofactory.service",
                        "stage": "verifying",
                        "requested_at": "2026-12-01T00:00:00.000000Z",
                        "deploy_head": "head-a",
                    }
                }
            },
        )
        with mock.patch("autofactory.identity.code_identity", return_value="head-a"):
            snap = health.snapshot(self.db)
        rows = {row["item_id"]: row for row in snap["waiting_on_deploy"]}
        self.assertIn(item.id, rows)
        self.assertEqual(rows[item.id]["waited_head"], "head-a")
        self.assertFalse(rows[item.id]["satisfied"])
        self.assertEqual(rows[item.id]["status"], "queued")
        self.assertFalse(snap["unhealthy"])
        with mock.patch("autofactory.identity.code_identity", return_value="head-b"):
            rows = {
                row["item_id"]: row for row in health.snapshot(self.db)["waiting_on_deploy"]
            }
        self.assertTrue(rows[item.id]["satisfied"])

class SupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.cfg = _cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.cfg.fleet)
        self.rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="support", track=Track.SUPPORT
        )
        self.item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        self.transcript = self.tmp / "omp-backlog-run-dead.jsonl"
        self.transcript.write_text("{}\n", encoding="utf-8")
        self.transcript.with_suffix(".pid").write_text("424242", encoding="utf-8")
        self.db.create_stage_run(
            item_id=self.item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-dead",
            log_path=str(self.transcript),
        )
        # A real daemon runs with the scheduler resumed; starvation only exists then.
        self.rt.scheduler.resume(actor="operator", reason="test")

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def test_wedged_run_is_failed_and_retried_with_evidence(self) -> None:
        with mock.patch.object(health, "pid_alive", return_value=False):
            snap = self.rt.supervise_stalls(now=time.time() + 2000.0)
        self.assertEqual(len(snap["stalled_runs"]), 1)
        run = self.db.get_stage_run("run-dead")
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_class, "stalled")
        updated = self.db.get_item(self.item.id)
        self.assertEqual(updated.status, ItemStatus.QUEUED)
        self.assertEqual(updated.retry_count, 1)
        stalls = [
            e
            for e in self.db.list_events(entity_type="run", entity_id="run-dead")
            if e.event_type == "factory.stall"
        ]
        self.assertEqual(len(stalls), 1)
        self.assertEqual(stalls[0].payload["action"], "retried")
        self.assertFalse(stalls[0].payload["pid_alive"])

    def test_genuinely_working_run_is_left_untouched(self) -> None:
        with mock.patch.object(health, "pid_alive", return_value=True):
            snap = self.rt.supervise_stalls(now=time.time() + 2000.0)
        self.assertEqual(snap["stalled_runs"], [])
        self.assertEqual(self.db.get_stage_run("run-dead").status, "running")
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.RUNNING)

    def test_a_live_discovery_review_run_is_left_open(self) -> None:
        card = self.db.create_item(
            kind=ItemKind.MODEL,
            title="card under review",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source="discovery",
        )
        self.db.create_stage_run(
            item_id=card.id,
            stage=Stage.INTAKE_NEW,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-review",
        )
        legacy = self.db.create_item(
            kind=ItemKind.MODEL,
            title="pre-migration review",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
        )
        self.db.create_stage_run(
            item_id=legacy.id,
            stage=Stage.DISCOVERY,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-legacy",
        )
        left = self.db.create_item(
            kind=ItemKind.MODEL,
            title="left running",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        watch = self.db.create_item(
            kind=ItemKind.MODEL,
            title="watch decision on a queued card",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.create_stage_run(
            item_id=watch.id,
            stage=Stage.WATCH,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-watch",
            run_kind="watch",
        )
        left = self.db.create_item(
            kind=ItemKind.MODEL,
            title="left running",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.create_stage_run(
            item_id=left.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-left",
        )
        self.rt.supervise_stalls(now=time.time() + 120.0)
        # A review or watch decision runs while its card stays queued; only a
        # dispatching stage's open run is a phantom.
        self.assertEqual(self.db.get_stage_run("run-review").status, "running")
        self.assertEqual(self.db.get_stage_run("run-legacy").status, "running")
        self.assertEqual(self.db.get_stage_run("run-watch").status, "running")
        closed = self.db.get_stage_run("run-left")
        self.assertEqual(closed.status, "interrupted")
        self.assertEqual(closed.error_class, "item_left_running")

    def test_second_stall_escalates_instead_of_retrying_forever(self) -> None:
        self.db.append_event("item", self.item.id, "factory.stall", payload={"attempt": 1})
        self.db.append_event("item", self.item.id, "factory.stall", payload={"attempt": 2})
        with mock.patch.object(health, "pid_alive", return_value=False), mock.patch.object(
            self.rt, "_run_triage_turn"
        ), mock.patch.object(self.rt, "_async", return_value=mock.Mock()):
            self.rt.supervise_stalls(now=time.time() + 2000.0)
        stalls = [
            e
            for e in self.db.list_events(entity_type="run", entity_id="run-dead")
            if e.event_type == "factory.stall"
        ]
        self.assertEqual(stalls[-1].payload["action"], "escalated")

    def test_starved_queue_item_records_why_it_waits(self) -> None:
        waiting = self.db.create_item(
            kind=ItemKind.MODEL, title="waiting", track=Track.SUPPORT
        )
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?",
            ("2026-12-06T10:00:00.000000Z", waiting.id),
        )
        snap = self.rt.supervise_stalls(now=time.time() + 100000.0)
        starved = [w for w in snap["starved_items"] if w["item_id"] == waiting.id]
        self.assertEqual(len(starved), 1)
        self.assertEqual(starved[0]["blocking_item_id"], self.item.id)
        events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=waiting.id)
            if e.event_type == "factory.starve"
        ]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].payload["reason"].startswith("waiting_behind:"))
        # A second sweep does not duplicate the same wait episode.
        self.rt.supervise_stalls(now=time.time() + 100000.0)
        self.assertEqual(
            len(
                [
                    e
                    for e in self.db.list_events(entity_type="item", entity_id=waiting.id)
                    if e.event_type == "factory.starve"
                ]
            ),
            1,
        )

    def test_discovery_holding_stage_is_not_starved(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        try:
            waiting = db.create_item(
                kind=ItemKind.MODEL,
                title="discovery hold",
                track=Track.DISCOVERY,
                stage=Stage.INTAKE_NEW,
                source="discovery",
            )
            db._conn().execute(
                "UPDATE items SET updated_at = ? WHERE id = ?",
                ("2026-12-06T10:00:00.000000Z", waiting.id),
            )
            snap = health.snapshot(db, now=time.time() + 100000.0, queue_starve_s=900.0)
            self.assertFalse(snap["unhealthy"])
            self.assertEqual(snap["starved_items"], [])
            held = {w["item_id"]: w for w in snap["not_yet_admitted_items"]}
            self.assertIn(waiting.id, held)
            self.assertFalse(held[waiting.id]["admitted"])
            self.assertEqual(snap["queue"]["not_yet_admitted_depth"], 1)
            row = {w["item_id"]: w for w in snap["waiting_items"]}[waiting.id]
            self.assertEqual(row["reason"], "not_yet_admitted:intake_new")
        finally:
            db.close()

    def test_admitted_stage_item_behind_capacity_still_starves(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        try:
            waiting = db.create_item(
                kind=ItemKind.MODEL,
                title="fit backlog",
                track=Track.PRODUCTION,
                stage=Stage.FIT_ASSESSMENT,
            )
            db._conn().execute(
                "UPDATE items SET updated_at = ? WHERE id = ?",
                ("2026-12-06T10:00:00.000000Z", waiting.id),
            )
            snap = health.snapshot(db, now=time.time() + 100000.0, queue_starve_s=900.0)
            self.assertTrue(snap["unhealthy"])
            starved = {w["item_id"]: w for w in snap["starved_items"]}
            self.assertIn(waiting.id, starved)
            self.assertTrue(starved[waiting.id]["admitted"])
            self.assertEqual(snap["not_yet_admitted_items"], [])
        finally:
            db.close()

    def test_discovery_holding_stage_writes_no_starve_event(self) -> None:
        waiting = self.db.create_item(
            kind=ItemKind.MODEL,
            title="discovery hold",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            source="discovery",
        )
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?",
            ("2026-12-06T10:00:00.000000Z", waiting.id),
        )
        snap = self.rt.supervise_stalls(now=time.time() + 100000.0)
        self.assertNotIn(waiting.id, [w["item_id"] for w in snap["starved_items"]])
        events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=waiting.id)
            if e.event_type == "factory.starve"
        ]
        self.assertEqual(events, [])
        row = {w["item_id"]: w for w in snap["waiting_items"]}[waiting.id]
        self.assertEqual(row["reason"], "not_yet_admitted:intake_new")


class RunTeardownSweepTests(unittest.TestCase):
    """A run a sweep finishes has its boot stopped and its lease released."""

    TASK_ID = "cf2fa46ce6ce7ddd_61b0e8575d41"
    CONTAINER = f"sparkrun_{TASK_ID}_node_0"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.cfg = _cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.cfg.fleet)
        self.containers = {"node-35": [self.CONTAINER]}
        self.ssh = self._transport()
        self.rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=self.ssh,
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def _transport(self) -> FakeSSHTransport:
        ssh = FakeSSHTransport(self.cfg.fleet)

        def _handle(node, cmd, _stdin):
            if "STATE=no_stage_dir" in cmd:
                return SSHResult(node.host, cmd, 0, "STATE=no_stage_dir\n", "")
            if "daemon resources list" in cmd:
                return SSHResult(node.host, cmd, 0, "[]", "")
            if "sparkrun status --json" in cmd:
                return SSHResult(
                    node.host, cmd, 0, json.dumps({"groups": {}, "solo_entries": []}), ""
                )
            if "sparkrun stop" in cmd:
                tid = shlex.split(cmd)[-1]
                self.containers[node.node_id] = [
                    c for c in self.containers.get(node.node_id, []) if tid not in c
                ]
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd.startswith("docker ps -a "):
                return SSHResult(
                    node.host, cmd, 0, "\n".join(self.containers.get(node.node_id, [])), ""
                )
            if cmd.startswith("docker rm -f "):
                name = shlex.split(cmd)[-1]
                self.containers[node.node_id] = [
                    c for c in self.containers.get(node.node_id, []) if c != name
                ]
                return SSHResult(node.host, cmd, 0, name + "\n", "")
            return None

        ssh.add_handler(_handle)
        return ssh

    def _leased_run(
        self,
        *,
        run_id: str = "run-stall",
        lease_id: str = "lease-stall",
        stage_dir: str | None = "/home/op/.local/share/autofactory-stage/run-stall-b1",
    ):
        item = self.db.create_item(
            item_id=f"item-{run_id}",
            kind=ItemKind.MODEL,
            title="stalled boot",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        transcript = self.tmp / f"omp-perf-{run_id}.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        transcript.with_suffix(".pid").write_text("424242", encoding="utf-8")
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=item.stage,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id=run_id,
            log_path=str(transcript),
        )
        self.db.create_lease(
            lease_id=lease_id,
            item_id=item.id,
            holder=f"perf:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-35"],
            expires_at=time.time() + 7200,
            launch_meta={
                "run_id": run_id,
                "node_ids": ["node-35"],
                "remote_recipe_path": f"/home/op/stage/{run_id}-b1/recipes/x/arm.yaml",
                "remote_stage_dir": stage_dir or "",
                "sparkrun_task_id": self.TASK_ID,
            },
        )
        return item, run

    def _stops(self) -> list[str]:
        return [
            call.command
            for call in self.ssh.calls
            if "sparkrun stop " + self.TASK_ID in call.command
        ]

    def test_a_stalled_run_stops_its_task_and_releases_the_lease(self) -> None:
        self._leased_run()
        with mock.patch.object(health, "pid_alive", return_value=False):
            snap = self.rt.supervise_stalls(now=time.time() + 2000.0)
        self.assertEqual([r["run_id"] for r in snap["stalled_runs"]], ["run-stall"])
        self.assertTrue(self._stops())
        lease = self.db.get_lease("lease-stall")
        self.assertTrue(lease.released_at)
        self.assertIn("supervisor: stalled run run-stall", lease.release_reason)
        failed = self.db.get_stage_run("run-stall")
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.error_class, "stalled")
        self.assertTrue(failed.output["teardown"]["clean"])
        self.assertIn("lease lease-stall released", failed.error_detail)
        self.assertNotIn(self.CONTAINER, self.containers["node-35"])

    def test_a_failed_stop_keeps_the_lease_and_records_the_failure(self) -> None:
        self._leased_run(stage_dir="")
        dirty = ReapResult(
            found=(("node-35", self.CONTAINER),),
            stopped_tasks=(),
            removed=(),
            survivors=(("node-35", self.CONTAINER),),
            unprobeable_nodes=(),
        )
        with mock.patch.object(health, "pid_alive", return_value=False), mock.patch(
            "autofactory.watch.repairs.reap_and_verify", return_value=dirty
        ):
            self.rt.supervise_stalls(now=time.time() + 2000.0)
        self.assertEqual(self.db.get_lease("lease-stall").released_at, "")
        failed = self.db.get_stage_run("run-stall")
        self.assertEqual(failed.status, "failed")
        self.assertFalse(failed.output["teardown"]["clean"])
        self.assertEqual(failed.output["teardown"]["left_to"], "orphan_lease")
        self.assertIn(self.CONTAINER, failed.output["teardown"]["detail"])
        self.assertIn("boot not stopped", failed.error_detail)

    def test_a_second_pass_is_a_no_op(self) -> None:
        self._leased_run()
        with mock.patch.object(health, "pid_alive", return_value=False):
            self.rt.supervise_stalls(now=time.time() + 2000.0)
        before = len(self.ssh.calls)
        with mock.patch.object(health, "pid_alive", return_value=False):
            snap = self.rt.supervise_stalls(now=time.time() + 4000.0)
        self.assertEqual(snap["stalled_runs"], [])
        self.assertEqual(len(self.ssh.calls), before)
        self.assertTrue(self.db.get_lease("lease-stall").released_at)

    def test_an_orphan_run_stops_its_task_and_releases_the_lease(self) -> None:
        item, _run = self._leased_run(run_id="run-orphan", lease_id="lease-orphan")
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="test",
            reason="gate approved and requeued",
        )
        self.rt.supervise_stalls(now=time.time() + 120.0)
        self.assertTrue(self._stops())
        lease = self.db.get_lease("lease-orphan")
        self.assertTrue(lease.released_at)
        self.assertIn("supervisor: orphan run run-orphan", lease.release_reason)
        closed = self.db.get_stage_run("run-orphan")
        self.assertEqual(closed.status, "interrupted")
        self.assertEqual(closed.error_class, "item_left_running")
        self.assertTrue(closed.output["teardown"]["clean"])

    def test_the_startup_orphan_sweep_stops_the_boot_and_releases_the_lease(self) -> None:
        item, _run = self._leased_run(run_id="run-left", lease_id="lease-left")
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="test",
            reason="gate approved and requeued",
        )
        self.assertEqual(self.rt.finish_orphan_stage_runs(min_age_s=0.0), ["run-left"])
        self.assertTrue(self._stops())
        lease = self.db.get_lease("lease-left")
        self.assertTrue(lease.released_at)
        self.assertIn("runtime: orphan run at startup run-left", lease.release_reason)
        closed = self.db.get_stage_run("run-left")
        self.assertEqual(closed.status, "interrupted")
        self.assertEqual(closed.error_class, "daemon_restart")
        self.assertTrue(closed.output["teardown"]["clean"])


class EndedLeaseSweepTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.cfg = _cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.cfg.fleet)
        self.reap_calls: list[tuple[str, ...]] = []
        self.lm = LeaseManager(
            self.db,
            self.cfg.fleet,
            reaper=self._clean_reaper,
        )
        self.rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=self.lm,
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="perf crashed", track=Track.SUPPORT
        )
        self.item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def _clean_reaper(self, nodes, lease):
        self.reap_calls.append(tuple(n.node_id for n in nodes))
        return ReapResult(
            found=(),
            stopped_tasks=(),
            removed=(),
            survivors=(),
            unprobeable_nodes=(),
        )

    def test_supervision_reaps_a_lease_whose_item_left_running(self) -> None:
        """A crash that keeps its lease no longer pins the node until the daemon restarts."""
        lease = self.lm.acquire_nodes(
            ["node-31"],
            holder=f"perf:{self.item.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=7200.0,
            item_id=self.item.id,
            launch_meta={"sparkrun_task_id": "crashed"},
        )
        self.db.transition_item(
            self.item.id,
            to_status=ItemStatus.BLOCKED,
            expected_status=ItemStatus.RUNNING,
        )

        self.rt.supervise_stalls()
        self.assertEqual(self.reap_calls, [("node-31",)])
        released = self.db.get_lease(lease.id)
        assert released is not None
        self.assertEqual(released.release_reason, "item-inactive-reaped")
        # The node is free for the next reservation.
        fresh = self.lm.acquire_nodes(
            ["node-31"],
            holder="worker-2",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=100.0,
        )
        self.assertEqual(fresh.node_ids, ("node-31",))
        # The verified sweep is throttled, not repeated on the next supervision pass.
        self.assertIsNone(self.rt.sweep_stale_leases())
        self.assertEqual(self.reap_calls, [("node-31",)])


class AttemptBoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.cfg = _cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.cfg.fleet)
        self.rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="timeout loop", track=Track.SUPPORT
        )
        self.item_id = item.id

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def _fail_with_timeout(self) -> None:
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        item = self.db.get_item(self.item_id)
        self.rt._run_guarded(
            lambda _it: SimpleNamespace(
                ok=False,
                error="omp timed out after 1800s",
                error_class="timeout",
                detail="omp timed out after 1800s",
            ),
            item,
        )

    def test_three_timeouts_park_the_item_without_a_fourth_dispatch(self) -> None:
        for _ in range(3):
            self._fail_with_timeout()
        parked = self.db.get_item(self.item_id)
        self.assertEqual(parked.status, ItemStatus.PARKED)
        self.assertEqual(parked.retry_count, 3)
        events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=self.item_id)
            if e.event_type == "factory.parked"
        ]
        self.assertEqual(len(events), 1)
        self.assertIn("attempt bound exhausted (3/3)", events[0].payload["reason"])
        self.assertEqual(events[0].payload["error_class"], "timeout")

        ranked, _ = rank_support_items(self.db, max_attempts=3)
        self.assertNotIn(self.item_id, [entry.item.id for entry in ranked])
        handler = mock.Mock()
        sched = FactoryScheduler(
            self.db,
            stage_handlers={},
            support_handlers={Stage.BACKLOG: handler},
            support_dispatch=True,
            support_max_runs=1,
            support_max_attempts=3,
            dispatch_slots_fn=lambda: 4,
        )
        report = sched.tick(max_dispatches=4)
        self.assertEqual(report.support_dispatched, ())
        handler.assert_not_called()

    def test_two_timeouts_still_retry(self) -> None:
        for _ in range(2):
            self._fail_with_timeout()
        item = self.db.get_item(self.item_id)
        self.assertEqual(item.status, ItemStatus.QUEUED)
        self.assertEqual(item.retry_count, 2)

    def test_dispatch_refuses_a_queued_row_past_the_bound(self) -> None:
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            updates={"retry_count": 3},
            actor="test",
        )
        ranked, skipped = rank_support_items(self.db, max_attempts=3)
        self.assertNotIn(self.item_id, [entry.item.id for entry in ranked])
        self.assertEqual(skipped[self.item_id], "attempts_exhausted:3/3")

    def test_supervisor_parks_an_exhausted_legacy_queued_row(self) -> None:
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            updates={"retry_count": 3, "last_error_sig": "abc"},
            actor="test",
        )
        self.rt.supervise_stalls()
        item = self.db.get_item(self.item_id)
        self.assertEqual(item.status, ItemStatus.PARKED)
        self.assertEqual(self.rt.health_snapshot()["parked_items"][0]["item_id"], self.item_id)

    def test_supervisor_closes_a_run_whose_item_left_running(self) -> None:
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        transcript = self.tmp / "omp-backlog-run-orphan.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        self.db.create_stage_run(
            item_id=self.item_id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-orphan",
            log_path=str(transcript),
        )
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.RUNNING,
            actor="test",
            reason="gate approved and requeued",
        )
        self.rt.supervise_stalls(now=time.time() + 120.0)
        run = self.db.get_stage_run("run-orphan")
        self.assertEqual(run.status, "interrupted")
        self.assertEqual(run.error_class, "item_left_running")
        events = [
            e
            for e in self.db.list_events(entity_type="run", entity_id="run-orphan")
            if e.event_type == "factory.orphan_run"
        ]
        self.assertEqual(len(events), 1)

    def test_health_names_the_boot_work_a_running_item_blocks(self) -> None:
        self.db.transition_item(
            self.item_id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        boot = self.db.create_item(
            kind=ItemKind.MODEL,
            title="boot proof",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
        )
        snap = self.rt.health_snapshot()
        row = {r["item_id"]: r for r in snap["blocking"]}[self.item_id]
        self.assertEqual(row["blocking_boot_items"], 1)
        self.assertEqual(row["blocked_item_ids"], [boot.id])


class GateBlockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.parent = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="parent authoring",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )
        self.delegated = self.db.create_item(
            kind=ItemKind.MODEL,
            title="delegated support",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.RUNNING,
        )
        self.gate = self.db.open_gate(
            self.parent.id,
            GateType.FAILURE_TRIAGE,
            summary="authoring failed",
            details={"agent_handling": {"support_item_id": self.delegated.id}},
            actor="support",
            pause_item=False,
            initial_status=GateStatus.DEFERRED,
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_block_names_the_delegated_support_item_state_and_age(self) -> None:
        with self.assertRaises(GateViolationError) as ctx:
            self.db.transition_item(
                self.parent.id,
                to_status=ItemStatus.RUNNING,
                expected_status=ItemStatus.QUEUED,
            )
        blocked = ctx.exception.blocked
        self.assertEqual(blocked["gate_id"], self.gate.id)
        self.assertEqual(blocked["gate_status"], "deferred")
        self.assertEqual(blocked["support_item"]["id"], self.delegated.id)
        self.assertEqual(blocked["support_item"]["stage"], "backlog")
        self.assertEqual(blocked["support_item"]["status"], "running")
        self.assertGreaterEqual(blocked["support_item"]["waiting_s"], 0)
        self.assertIn(self.delegated.id, blocked["reason"])

    def test_api_returns_the_structured_block(self) -> None:
        response = FactoryAPI(self.db).handle(
            "POST", f"/api/items/{self.parent.id}/advance"
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(response.body["blocked"]["support_item"]["id"], self.delegated.id)
        self.assertIn("deferred", response.body["detail"])

    def test_parent_advances_once_the_support_turn_resolves_the_gate(self) -> None:
        self.db.resolve_gate(
            self.gate.id,
            GateStatus.APPROVED,
            actor="support",
            next_item_status=ItemStatus.QUEUED,
        )
        advanced = self.db.transition_item(
            self.parent.id,
            to_stage=Stage.VERIFYING,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.QUEUED,
            actor="scheduler",
            reason="gate resolved by the delegated support turn",
        )
        self.assertEqual(advanced.stage, Stage.VERIFYING)


class DagCompletenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _seed_stage_status_matrix(self) -> dict[str, set[str]]:
        covered: dict[str, set[str]] = {}
        for track in Track:
            for stage in TRACK_STAGES[track]:
                if stage is Stage.SCOUT:
                    continue  # run-only: the items CHECK refuses it
                for status in ItemStatus:
                    try:
                        item = self.db.create_item(
                            kind=ItemKind.MODEL,
                            title=f"{track.value} {stage.value} {status.value}",
                            track=track,
                            stage=stage,
                            status=status,
                        )
                    except InvalidTransitionError:
                        continue
                    covered.setdefault(track.value, set()).add(item.stage.value)
        return covered

    def test_every_item_is_on_the_dag_and_has_a_next_action(self) -> None:
        covered = self._seed_stage_status_matrix()
        for track in Track:
            self.assertEqual(
                covered.get(track.value, set()),
                {stage.value for stage in TRACK_STAGES[track] if stage is not Stage.SCOUT},
                f"no legal status seeded for a {track.value} stage",
            )
        items = self.db.list_items()
        live_ids = {
            item.id
            for item in items
            if item.stage not in {Stage.DONE, Stage.RETIRED}
        }
        graph = FactoryAPI(self.db).handle("GET", "/api/graph").body
        graph_ids = {node["id"] for node in graph["nodes"] if node["kind"] == "item"}
        self.assertEqual(graph_ids, live_ids)
        self.assertEqual(graph["item_count"], len(items))
        self.assertEqual(graph["omitted_terminal"], len(items) - len(live_ids))
        self.assertEqual(graph["unreachable"], [])
        for item in items:
            self.assertTrue(dag.next_actions(item), f"no next action for {item.id}")
        snap = FactoryAPI(self.db).get_health()
        self.assertEqual(snap["dag_unreachable"], [])
        self.assertEqual(snap["dag_dead_ends"], [])

    def test_terminal_items_are_omitted_and_live_placements_still_required(self) -> None:
        for i in range(2):
            self.db.create_item(
                item_id=f"done-{i}",
                kind=ItemKind.MODEL,
                title=f"done {i}",
                stage=Stage.DONE,
                status=ItemStatus.DONE,
            )
        self.db.create_item(
            item_id="retired-0",
            kind=ItemKind.MODEL,
            title="retired 0",
            stage=Stage.RETIRED,
            status=ItemStatus.RETIRED,
        )
        live = [
            self.db.create_item(
                item_id=f"live-{i}",
                kind=ItemKind.MODEL,
                title=f"live {i}",
                stage=Stage.FIT_ASSESSMENT,
            )
            for i in range(3)
        ]
        self.db.add_dependency(live[0].id, live[1].id)

        graph = FactoryAPI(self.db).handle("GET", "/api/graph").body
        item_nodes = {node["id"] for node in graph["nodes"] if node["kind"] == "item"}
        self.assertEqual(item_nodes, {item.id for item in live})
        self.assertEqual(graph["omitted_terminal"], 3)
        self.assertEqual(graph["unreachable"], [])
        edges = {(edge["blocker_id"], edge["blocked_id"]) for edge in graph["edges"]}
        self.assertIn(("source:operator", live[0].id), edges)
        self.assertIn((live[0].id, live[1].id), edges)
        self.assertIn((live[1].id, "drain:shipped"), edges)
        snap = FactoryAPI(self.db).get_health()
        self.assertEqual(snap["dag_unreachable"], [])
        self.assertEqual(snap["dag_dead_ends"], [])

        # Negative control: a live item without a source/drain path is still a hard error.
        stray = dag.placement(
            [{"id": "live-stray", "kind": "item", "title": "stray", "stage": "fit_assessment"}],
            [],
        )
        self.assertEqual([row["item_id"] for row in stray], ["live-stray"])
        # Terminal items need no path and their absence is not a placement error.
        self.assertEqual(
            dag.placement(
                [{"id": "done-stray", "kind": "item", "title": "stray", "stage": "done"}], []
            ),
            [],
        )

    def test_edgeless_item_is_flagged_not_omitted(self) -> None:
        nodes = [
            {"id": "item-stray", "kind": "item", "title": "stray"},
            {"id": "source:lane", "kind": "source"},
            {"id": "drain:shipped", "kind": "drain"},
        ]
        edges = [{"blocker_id": "source:lane", "blocked_id": "drain:shipped"}]
        rows = dag.placement(nodes, edges)
        self.assertIn("item-stray", [node["id"] for node in nodes])
        self.assertEqual([row["item_id"] for row in rows], ["item-stray"])
        self.assertIn("no path from a source", rows[0]["reason"])
        self.assertIn("no path to the drain", rows[0]["reason"])
        repaired_nodes, repaired_edges, errors = dag.place(nodes, edges)
        self.assertEqual(errors, [])
        repaired_ids = {node["id"] for node in repaired_nodes}
        self.assertIn("item-stray", repaired_ids)
        self.assertIn("source:unknown", repaired_ids)
        self.assertTrue(
            any(
                edge["blocker_id"] == "item-stray"
                and edge["blocked_id"] == "drain:shipped"
                for edge in repaired_edges
            )
        )

    def test_malformed_item_is_an_error_only_when_it_cannot_be_a_node(self) -> None:
        repaired_nodes, repaired_edges, errors = dag.place(
            [{"id": "item-malformed", "kind": "item", "title": "malformed"}],
            [],
        )
        self.assertEqual(errors, [])
        self.assertIn("item-malformed", {node["id"] for node in repaired_nodes})
        self.assertTrue(
            any(edge["blocker_id"] == "item-malformed" for edge in repaired_edges)
        )
        _, _, broken = dag.place([{"id": None, "kind": "item", "title": "no id"}], [])
        self.assertEqual(len(broken), 1)
        self.assertEqual(broken[0]["item_id"], "")
        self.assertIn("action", broken[0])

    def test_item_without_a_legal_transition_is_a_dead_end(self) -> None:
        stray = SimpleNamespace(
            id="item-stray", track=Track.SUPPORT, stage="bogus", status=ItemStatus.QUEUED
        )
        self.assertEqual(dag.next_actions(stray), [])
        unset = SimpleNamespace(
            id="item-unset", track=Track.SUPPORT, stage=Stage.AUTHORING, status=None
        )
        self.assertEqual(dag.next_actions(unset), [])


class HealthApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="queued support", track=Track.SUPPORT
        )
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?",
            ("2026-12-06T10:00:00.000000Z", item.id),
        )
        self.item_id = item.id
        self.api = FactoryAPI(self.db)

    def tearDown(self) -> None:
        self.db.close()

    def test_health_endpoint_lists_the_queue_with_waiting_reason(self) -> None:
        response = self.api.handle("GET", "/api/health")
        self.assertEqual(response.status, 200)
        self.assertIn("stalled_runs", response.body)
        rows = {w["item_id"]: w for w in response.body["waiting_items"]}
        self.assertIn(self.item_id, rows)
        self.assertEqual(rows[self.item_id]["wait_s"] > 0, True)

    def test_status_carries_the_banner_and_items_carry_the_wait(self) -> None:
        status = self.api.handle("GET", "/api/status").body
        self.assertIn("health", status)
        self.assertIn("banner", status["health"])
        items = {it["id"]: it for it in self.api.handle("GET", "/api/items").body["items"]}
        self.assertIn("waiting_reason", items[self.item_id])
        self.assertIn("queued_s", items[self.item_id])

    def test_status_carries_the_repin_policy_and_remaining_budget(self) -> None:
        from autofactory.repin import RepinLimits

        self.api.scheduler = FactoryScheduler(
            self.db,
            repin_limits=RepinLimits(per_day=6, sources={"per_day": "file"}),
        )
        limits = self.api.handle("GET", "/api/status").body["repin_limits"]
        self.assertEqual(limits["per_day"], {"value": 6, "source": "file"})
        # An unset ceiling renders as budget-driven, never as a fixed number.
        self.assertEqual(limits["per_tick"], {"value": None, "source": "default"})
        self.assertFalse(limits["budget_driven"])
        self.assertIn("remaining_usd", limits["budget"])

    def test_status_renders_unbounded_repin_ceilings_as_budget_driven(self) -> None:
        self.api.scheduler = FactoryScheduler(self.db)
        limits = self.api.handle("GET", "/api/status").body["repin_limits"]
        self.assertTrue(limits["budget_driven"])
        self.assertIsNone(limits["max_in_flight"]["value"])
        self.assertIsNone(limits["budget"]["remaining_usd"])

    def test_gate_blocked_item_is_explained_not_called_starved(self) -> None:
        self.db.open_gate(
            self.item_id,
            GateType.FAILURE_TRIAGE,
            summary="needs a decision",
            actor="operator",
            pause_item=False,
        )
        snap = health.snapshot(self.db, now=time.time() + 100000.0, queue_starve_s=900.0)
        row = {w["item_id"]: w for w in snap["waiting_items"]}[self.item_id]
        self.assertTrue(row["reason"].startswith("unresolved_gate:"))
        self.assertFalse(row["starved"])


if __name__ == "__main__":
    unittest.main()
