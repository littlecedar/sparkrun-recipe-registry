"""Gap lifecycle, unfence/cancel guards, and the watch detector.

The fake transport answers the recorded workload commands, so every test drives
the real state machine in ``gaprunner`` and the real SQLite store.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.gaprunner import (
    MAX_START_ATTEMPTS,
    MAX_TRANSPORT_RETRIES,
    cutover_now,
    _close,
    reconcile,
)
from autofactory.leases import LeaseManager
from autofactory.models import (
    ConflictError,
    Gap,
    GapAuditAction,
    GapState,
    Lease,
    LeasePurpose,
)
from autofactory.ssh import SSHResult
from autofactory.watch.detectors import gap_state
from tests.support import FakeSSHTransport, make_test_fleet_config

WORKLOAD: dict[str, Any] = {
    "kind": "container",
    "name": "spark-serve",
    "stop": "docker stop spark-serve",
    "gone_check": "docker ps -q -f name=spark-serve",
    "start": "docker start spark-serve",
    "healthy_check": "curl -fsS http://127.0.0.1:8000/healthz",
}

WINDOW = (1000.0, 1600.0)
NODE = "node-30"
OTHER = "node-31"
HOST = "198.51.100.30"


class WorkloadSim:
    """Answers the recorded workload commands against one in-memory container."""

    stop_cmd = WORKLOAD["stop"]
    gone_cmd = WORKLOAD["gone_check"]
    start_cmd = WORKLOAD["start"]
    health_cmd = WORKLOAD["healthy_check"]

    def __init__(self) -> None:
        self.running: dict[str, bool] = {}
        self.stops = 0
        self.starts = 0
        self.probes = 0
        self.stop_fails = False
        self.start_fails = False
        # Per-host probe mode: "healthy", "beegfs_bad", "docker_rc", "truncated"
        # or "no_probe"; an absent host answers healthy.
        self.probe_mode: dict[str, str] = {}

    def _probe(self, node, command: str):
        mode = self.probe_mode.get(node.host, "healthy")
        if mode == "no_probe":
            return SSHResult(
                node.host, command, 255, "", "",
                transport_error="ssh transport failure (exit 255)",
            )
        if mode == "docker_rc":
            body = (
                "__DOCKER_START__\n"
                "Cannot connect to the Docker daemon\n"
                "__DOCKER_RC__=1\n"
                "__MEM_START__\n"
                "MemTotal: 1000000 kB\n"
                "MemAvailable: 500000 kB\n"
                "__BEEGFS_START__\n"
                "BEEGFS=ok\n"
            )
            return SSHResult(node.host, command, 0, body, "")
        if mode == "truncated":
            return SSHResult(node.host, command, 0, "__DOCKER_START__\n", "")
        beegfs = "bad" if mode == "beegfs_bad" else "ok"
        body = (
            "__DOCKER_START__\n"
            "__DOCKER_RC__=0\n"
            "__MEM_START__\n"
            "MemTotal: 1000000 kB\n"
            "MemAvailable: 500000 kB\n"
            "__BEEGFS_START__\n"
            f"BEEGFS={beegfs}\n"
        )
        return SSHResult(node.host, command, 0, body, "")

    def __call__(self, node, command: str, stdin_text: str | None):
        if command == "sh -s" and stdin_text and "__DOCKER_START__" in stdin_text:
            self.probes += 1
            return self._probe(node, command)
        if command == self.stop_cmd:
            self.stops += 1
            if self.stop_fails:
                return SSHResult(node.host, command, 1, "", "cannot stop")
            self.running[node.host] = False
            return SSHResult(node.host, command, 0, "", "")
        if command == self.gone_cmd:
            held = self.running.get(node.host, False)
            return SSHResult(node.host, command, 0, "abc123\n" if held else "", "")
        if command == self.start_cmd:
            self.starts += 1
            if self.start_fails:
                return SSHResult(node.host, command, 1, "", "cannot start")
            self.running[node.host] = True
            return SSHResult(node.host, command, 0, "", "")
        if command == self.health_cmd:
            healthy = self.running.get(node.host, False)
            return SSHResult(node.host, command, 0 if healthy else 1, "", "" if healthy else "down")
        if command.startswith("docker inspect"):
            if self.running.get(node.host, False):
                return SSHResult(node.host, command, 0, "true\n", "")
            return SSHResult(
                node.host, command, 1, "", f"Error: No such object: {WORKLOAD['name']}"
            )
        return None


class GapRunnerTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.transport = FakeSSHTransport(self.fleet)
        self.sim = WorkloadSim()
        self.transport.add_handler(self.sim)
        self.leases = LeaseManager(self.db, self.fleet, transport=self.transport)
        self.fence = self.db.create_lease(
            lease_id="fence-30",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=[NODE],
            permanent=True,
            workload="production-serve",
            workload_spec=WORKLOAD,
            reason="keeps the serve",
            now=100.0,
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _gap(self, *, start: float = WINDOW[0], end: float = WINDOW[1]):
        return self.db.create_gap(
            fence_lease_id=self.fence.id,
            start_at=start,
            end_at=end,
            reason="nightly window",
            creator="operator",
        )

    def _snapshot(self, now: float) -> dict[str, Any]:
        return {
            "now": now,
            "gaps": [gap.to_dict() for gap in self.db.list_gaps()],
            "gap_audit_log": [entry.to_dict() for entry in self.db.list_gap_audit_log()],
            "leases": [lease.to_dict() for lease in self.db.list_leases()],
            "thresholds": {"gap_drain_alert_s": 21600.0},
        }

    def _loan(self, now: float, *, expires_at: float = 5000.0):
        return self.db.create_lease(
            holder="worker",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=[NODE],
            expires_at=expires_at,
            now=now,
        )


class OpeningTests(GapRunnerTestBase):
    def test_an_interrupted_open_retries_inside_the_window_and_opens(self) -> None:
        gap = self._gap()
        calls = {"stop": 0}

        def interrupt(node, command, stdin_text):
            if command == WORKLOAD["stop"]:
                calls["stop"] += 1
                if calls["stop"] == 1:
                    return SSHResult(
                        node.host, command, 255, "", "",
                        transport_error="ssh transport failure (exit 255)",
                    )
            return None

        self.transport.handlers.insert(0, interrupt)
        self.assertEqual(reconcile(self.db, self.transport, WINDOW[0]).failed, (gap.id,))
        failed = self.db.get_gap(gap.id)
        assert failed is not None
        self.assertIs(failed.state, GapState.FAILED)
        self.assertTrue(failed.last_retryable)
        self.assertEqual(failed.start_attempts, 1)

        # Backed off: the same sweep does not hammer the transport.
        reconcile(self.db, self.transport, WINDOW[0] + 30)
        still = self.db.get_gap(gap.id)
        assert still is not None
        self.assertIs(still.state, GapState.FAILED)
        self.assertEqual(still.start_attempts, 1)

        reconcile(self.db, self.transport, WINDOW[0] + 60)
        opened = self.db.get_gap(gap.id)
        assert opened is not None
        self.assertIs(opened.state, GapState.OPEN)
        failures = [
            e.detail for e in self.db.list_gap_audit_log(gap_id=gap.id)
            if e.action is GapAuditAction.FAILED
        ]
        self.assertEqual(len(failures), 1)
        self.assertIn("transport interruption", failures[0])

    def test_a_survivor_refusal_is_not_retried(self) -> None:
        gap = self._gap()

        def survivor(node, command, stdin_text):
            if command == WORKLOAD["stop"]:
                return SSHResult(node.host, command, 0, "", "")
            if command == WORKLOAD["gone_check"]:
                return SSHResult(node.host, command, 0, "abc123\n", "")
            return None

        self.transport.handlers.insert(0, survivor)
        self.assertEqual(reconcile(self.db, self.transport, WINDOW[0]).failed, (gap.id,))
        failed = self.db.get_gap(gap.id)
        assert failed is not None
        self.assertFalse(failed.last_retryable)
        reconcile(self.db, self.transport, WINDOW[0] + 61)
        still = self.db.get_gap(gap.id)
        assert still is not None
        self.assertIs(still.state, GapState.FAILED)
        self.assertEqual(still.start_attempts, 1)
        failures = [
            e for e in self.db.list_gap_audit_log(gap_id=gap.id)
            if e.action is GapAuditAction.FAILED
        ]
        self.assertEqual(len(failures), 1)
        self.assertIn("workload refusal", failures[0].detail)

    def test_the_transport_retry_cap_is_honoured(self) -> None:
        gap = self._gap(start=WINDOW[0], end=100000.0)

        def always_interrupted(node, command, stdin_text):
            if command == WORKLOAD["stop"]:
                return SSHResult(
                    node.host, command, 255, "", "",
                    transport_error="ssh transport failure (exit 255)",
                )
            return None

        self.transport.handlers.insert(0, always_interrupted)
        reconcile(self.db, self.transport, WINDOW[0])
        for tick in (60, 180, 360, 600, 900):
            reconcile(self.db, self.transport, WINDOW[0] + tick)
        capped = self.db.get_gap(gap.id)
        assert capped is not None
        self.assertIs(capped.state, GapState.FAILED)
        self.assertEqual(capped.start_attempts, MAX_TRANSPORT_RETRIES)
        failures = [
            e for e in self.db.list_gap_audit_log(gap_id=gap.id)
            if e.action is GapAuditAction.FAILED
        ]
        self.assertEqual(len(failures), MAX_TRANSPORT_RETRIES)
        self.assertTrue(any("transport interruption" in e.detail for e in failures))

    def test_a_failed_stop_keeps_the_fence_protecting(self) -> None:
        self.sim.running[HOST] = True
        self.sim.stop_fails = True
        gap = self._gap()

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.failed, (gap.id,))
        failed = self.db.get_gap(gap.id)
        assert failed is not None
        self.assertIs(failed.state, GapState.FAILED)
        self.assertIn(NODE, self.db.held_node_ids(WINDOW[0]))
        with self.assertRaisesRegex(ConflictError, "already held by fence"):
            self._loan(WINDOW[0] + 10)
        actions = [e.action for e in self.db.list_gap_audit_log(gap_id=gap.id)]
        self.assertIn(GapAuditAction.OPENING, actions)
        self.assertIn(GapAuditAction.FAILED, actions)
        self.assertNotIn(GapAuditAction.OPENED, actions)

    def _assert_probe_refused(self, mode: str, *, retryable: bool):
        self.sim.probe_mode[HOST] = mode
        gap = self._gap()

        with self.assertLogs("autofactory.gaprunner", level="WARNING") as logs:
            report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.failed, (gap.id,))
        failed = self.db.get_gap(gap.id)
        assert failed is not None
        self.assertIs(failed.state, GapState.FAILED)
        self.assertIn("fleet probe unreadable", failed.last_error)
        self.assertIn(NODE, failed.last_error)
        if retryable:
            self.assertTrue(failed.last_retryable)
        else:
            self.assertFalse(failed.last_retryable)
        self.assertEqual(failed.start_attempts, 1)
        self.assertEqual(self.sim.stops, 0, "the fence never steps aside for an unreadable node")
        self.assertIn(NODE, self.db.held_node_ids(WINDOW[0]))
        with self.assertRaisesRegex(ConflictError, "already held by fence"):
            self._loan(WINDOW[0] + 10)
        actions = [e.action for e in self.db.list_gap_audit_log(gap_id=gap.id)]
        self.assertIn(GapAuditAction.FAILED, actions)
        self.assertNotIn(GapAuditAction.OPENED, actions)
        self.assertTrue(
            any("fleet probe unreadable" in line and NODE in line for line in logs.output),
            logs.output,
        )
        findings = gap_state(self._snapshot(WINDOW[0] + 5))
        self.assertEqual([f.severity for f in findings], ["warn"])
        self.assertIn("fleet probe unreadable", findings[0].evidence["reason"])
        return gap

    def test_an_unreadable_probe_retries_inside_the_window_and_opens(self) -> None:
        gap = self._assert_probe_refused("no_probe", retryable=True)
        unreadable = self.db.get_node(NODE)
        assert unreadable is not None
        self.assertEqual(unreadable.health, "unreachable")

        # Backed off: the same sweep does not hammer the transport.
        reconcile(self.db, self.transport, WINDOW[0] + 30)
        self.assertEqual(self.db.get_gap(gap.id).start_attempts, 1)

        self.sim.probe_mode[HOST] = "healthy"
        reconcile(self.db, self.transport, WINDOW[0] + 60)
        opened = self.db.get_gap(gap.id)
        assert opened is not None
        self.assertIs(opened.state, GapState.OPEN)
        self.assertFalse(self.sim.running[HOST])
        self.assertEqual(self.sim.stops, 1)
        healthy = self.db.get_node(NODE)
        assert healthy is not None
        self.assertEqual(healthy.health, "healthy")

    def test_a_docker_error_probe_refuses_the_window(self) -> None:
        gap = self._assert_probe_refused("docker_rc", retryable=False)
        self.assertIn("docker ps failed", self.db.get_gap(gap.id).last_error)
        probes = self.sim.probes

        reconcile(self.db, self.transport, WINDOW[0] + 61)

        still = self.db.get_gap(gap.id)
        assert still is not None
        self.assertIs(still.state, GapState.FAILED)
        self.assertEqual(self.sim.probes, probes, "a refusal is not re-probed inside the window")
        self.assertEqual(self.sim.stops, 0)

    def test_a_truncated_probe_refuses_the_window(self) -> None:
        gap = self._assert_probe_refused("truncated", retryable=False)
        self.assertIn("incomplete probe output", self.db.get_gap(gap.id).last_error)
        probes = self.sim.probes

        reconcile(self.db, self.transport, WINDOW[0] + 61)

        still = self.db.get_gap(gap.id)
        assert still is not None
        self.assertIs(still.state, GapState.FAILED)
        self.assertEqual(self.sim.probes, probes, "a refusal is not re-probed inside the window")
        self.assertEqual(self.sim.stops, 0)

    def test_a_beegfs_bad_probe_still_opens(self) -> None:
        self.sim.probe_mode[HOST] = "beegfs_bad"
        gap = self._gap()

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.opened, (gap.id,))
        self.assertFalse(self.sim.running[HOST])
        node = self.db.get_node(NODE)
        assert node is not None
        self.assertEqual(node.health, "degraded")
        self.assertFalse(node.beegfs_ok)

    def test_a_successful_open_allows_placement(self) -> None:
        gap = self._gap()

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.opened, (gap.id,))
        opened = self.db.get_gap(gap.id)
        assert opened is not None
        self.assertIs(opened.state, GapState.OPEN)
        self.assertFalse(self.sim.running[HOST], "the workload must be stopped before opening")
        self.assertNotIn(NODE, self.db.held_node_ids(WINDOW[0]))
        loan = self._loan(WINDOW[0] + 10)
        self.assertEqual(loan.node_ids, (NODE,))
        loans = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.LOAN
        ]
        self.assertEqual([entry.lease_id for entry in loans], [loan.id])

    def test_opening_reconciles_to_open_while_inside_the_window(self) -> None:
        gap = self._gap()
        self.sim.running[HOST] = True
        self.db.set_gap_state(
            gap.id,
            GapState.OPENING,
            window_start_at=WINDOW[0],
            window_end_at=WINDOW[1],
        )

        reconcile(self.db, self.transport, WINDOW[0] + 100)

        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.OPEN)
        self.assertFalse(self.sim.running[HOST])

    def test_opening_reconciles_to_idle_when_the_window_elapsed(self) -> None:
        gap = self._gap()
        self.sim.running[HOST] = True
        self.db.set_gap_state(
            gap.id,
            GapState.OPENING,
            window_start_at=WINDOW[0],
            window_end_at=WINDOW[1],
        )

        reconcile(self.db, self.transport, WINDOW[1] + 100)

        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.IDLE)
        self.assertTrue(self.sim.running[HOST], "an elapsed window must not stop the serve")
        missed = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.MISSED
        ]
        self.assertEqual(len(missed), 1)
        # A second look does not record the same elapsed window again.
        reconcile(self.db, self.transport, WINDOW[1] + 200)
        missed = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.MISSED
        ]
        self.assertEqual(len(missed), 1)


class ClosingTests(GapRunnerTestBase):
    def _open(self, gap) -> None:
        reconcile(self.db, self.transport, WINDOW[0])
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.OPEN)

    def test_a_running_loan_keeps_it_closing_and_the_start_waits(self) -> None:
        gap = self._gap()
        self._open(gap)
        loan = self._loan(WINDOW[0] + 10)

        for tick in (WINDOW[1], WINDOW[1] + 60):
            report = reconcile(self.db, self.transport, tick)
            self.assertEqual(report.draining, (gap.id,))
            closing = self.db.get_gap(gap.id)
            assert closing is not None
            self.assertIs(closing.state, GapState.CLOSING)
        self.assertEqual(self.sim.starts, 0, "the start must wait for the loan")
        with self.assertRaisesRegex(ConflictError, "already held by fence"):
            self._loan(WINDOW[1] + 120)

        drain_records = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSING and entry.scheduled_start is None
        ]
        self.assertEqual(len(drain_records), 1)
        self.assertIn(f"draining 1 lease(s): {loan.id}", drain_records[0].detail)

        findings = gap_state(self._snapshot(WINDOW[1] + 120))
        self.assertEqual([f.severity for f in findings], ["info"])
        self.assertEqual(findings[0].evidence["drain_wait_s"], 120)
        self.assertEqual(findings[0].evidence["leases"], [loan.id])

        self.db.release_lease(loan.id, actor="worker", reason="job done")
        report = reconcile(self.db, self.transport, WINDOW[1] + 180)
        self.assertEqual(report.closed, (gap.id,))
        self.assertEqual(self.sim.starts, 1)
        self.assertTrue(self.sim.running[HOST])
        closed = self.db.get_gap(gap.id)
        assert closed is not None
        self.assertIs(closed.state, GapState.IDLE)

    def test_a_start_failure_exhausts_five_attempts_and_is_the_one_critical(self) -> None:
        gap = self._gap()
        self._open(gap)
        self.sim.start_fails = True

        for tick in range(MAX_START_ATTEMPTS):
            reconcile(self.db, self.transport, WINDOW[1] + tick)

        failed = self.db.get_gap(gap.id)
        assert failed is not None
        self.assertIs(failed.state, GapState.FAILED)
        self.assertEqual(failed.start_attempts, MAX_START_ATTEMPTS)
        self.assertEqual(self.sim.starts, MAX_START_ATTEMPTS)

        findings = gap_state(self._snapshot(WINDOW[1] + 60))
        critical = [f for f in findings if f.severity == "critical"]
        self.assertEqual(len(critical), 1)
        self.assertEqual(critical[0].detector, "gap_state")
        self.assertEqual(
            [f.severity for f in findings if f is not critical[0]], []
        )

    def test_restart_mid_window_restores_the_serve(self) -> None:
        gap = self._gap()
        self._open(gap)
        self.assertFalse(self.sim.running[HOST])

        # The daemon was down across the deadline; durable state alone closes it.
        report = reconcile(self.db, self.transport, WINDOW[1] + 3600)

        self.assertEqual(report.closed, (gap.id,))
        self.assertTrue(self.sim.running[HOST])
        closed = self.db.get_gap(gap.id)
        assert closed is not None
        self.assertIs(closed.state, GapState.IDLE)
        self.assertNotEqual(closed.window_closed_at, "")

    def test_cancelling_an_open_gap_makes_the_sweep_start_the_workload(self) -> None:
        gap = self._gap()
        self._open(gap)
        self.db.cancel_gap(gap.id, actor="operator", reason="urgent serve")

        self.assertIn(NODE, self.db.held_node_ids(WINDOW[0] + 100))
        report = reconcile(self.db, self.transport, WINDOW[0] + 100)

        self.assertEqual(report.closed, (gap.id,))
        self.assertTrue(self.sim.running[HOST])
        closed = self.db.get_gap(gap.id)
        assert closed is not None
        self.assertIs(closed.state, GapState.IDLE)


class GuardTests(GapRunnerTestBase):
    def test_unfence_is_refused_while_a_gap_is_open_even_with_force(self) -> None:
        gap = self._gap()
        reconcile(self.db, self.transport, WINDOW[0])

        with self.assertRaises(ConflictError) as caught:
            self.leases.unfence(
                lease_id=self.fence.id, actor="operator", reason="remove", force=True
            )
        message = str(caught.exception)
        self.assertIn(gap.id, message)
        self.assertIn("drain", message)
        self.assertIn("open", message)
        self.assertFalse(self.db.get_lease(self.fence.id).released_at)

    def test_unfence_cancels_an_idle_gap_in_the_same_transaction(self) -> None:
        gap = self._gap(start=5000.0, end=5600.0)

        released = self.leases.unfence(
            lease_id=self.fence.id, actor="operator", reason="remove", force=True
        )

        self.assertTrue(released.released_at)
        cancelled = self.db.get_gap(gap.id)
        assert cancelled is not None
        self.assertTrue(cancelled.is_cancelled)
        actions = [e.action for e in self.db.list_gap_audit_log(gap_id=gap.id)]
        self.assertIn(GapAuditAction.CANCELLED, actions)

    def test_a_completed_one_time_gap_does_not_block_the_next_booking(self) -> None:
        gap = self._gap()
        reconcile(self.db, self.transport, WINDOW[0])
        report = reconcile(self.db, self.transport, WINDOW[1] + 1)
        self.assertEqual(report.closed, (gap.id,))
        finished = self.db.get_gap(gap.id)
        assert finished is not None
        self.assertIs(finished.state, GapState.IDLE)

        replacement = self._gap(start=7000.0, end=7600.0)

        self.assertNotEqual(replacement.id, gap.id)

    def test_an_open_or_closing_gap_blocks_a_new_booking(self) -> None:
        gap = self._gap()
        reconcile(self.db, self.transport, WINDOW[0])

        with self.assertRaisesRegex(ConflictError, "still has gap"):
            self._gap(start=7000.0, end=7600.0)

        self.db.set_gap_state(gap.id, GapState.CLOSING)
        with self.assertRaisesRegex(ConflictError, "still has gap"):
            self._gap(start=7000.0, end=7600.0)

    def test_a_future_window_blocks_and_cancelling_releases_the_booking(self) -> None:
        import time

        soon = time.time() + 3600.0
        first = self._gap(start=soon, end=soon + 600.0)

        with self.assertRaisesRegex(ConflictError, "future window"):
            self._gap(start=soon + 1200.0, end=soon + 1800.0)

        self.db.cancel_gap(first.id, actor="operator", reason="changed plans")
        replacement = self._gap(start=soon + 1200.0, end=soon + 1800.0)
        self.assertNotEqual(replacement.id, first.id)

    def test_a_recurring_gaps_next_window_blocks_while_idle(self) -> None:
        from datetime import datetime, timedelta, timezone

        anchor = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
            hour=9, minute=0, second=0, microsecond=0
        )
        recurring = self.db.create_gap(
            fence_lease_id=self.fence.id,
            start_at=anchor.timestamp(),
            end_at=(anchor + timedelta(minutes=30)).timestamp(),
            weekdays=[anchor.weekday()],
            recur_start="09:00",
            recur_end="09:30",
            timezone="UTC",
            reason="nightly window",
            creator="operator",
        )

        with self.assertRaisesRegex(ConflictError, "future window"):
            self._gap(start=7000.0, end=7600.0)

        self.db.cancel_gap(recurring.id, actor="operator", reason="changed plans")
        replacement = self._gap(start=7000.0, end=7600.0)
        self.assertNotEqual(replacement.id, recurring.id)


class WorkloadRecordTests(GapRunnerTestBase):
    def test_fence_api_carries_the_validated_workload_record(self) -> None:
        api = FactoryAPI(self.db, lease_manager=self.leases)

        response = api.handle(
            "POST",
            "/api/fences",
            {
                "node_ids": [OTHER],
                "workload": "production-serve",
                "reason": "keeps it",
                "workload_spec": WORKLOAD,
            },
        )

        self.assertEqual(response.status, 201)
        payload = response.body["fence"]
        self.assertEqual(payload["workload_spec"], WORKLOAD)

    def test_a_workload_record_with_an_unknown_key_is_refused(self) -> None:
        api = FactoryAPI(self.db, lease_manager=self.leases)

        bad = dict(WORKLOAD, surprise="no")
        response = api.handle(
            "POST",
            "/api/fences",
            {
                "node_ids": [OTHER],
                "workload": "production-serve",
                "reason": "keeps it",
                "workload_spec": bad,
            },
        )

        self.assertEqual(response.status, 400)
        self.assertIn("unknown-key:surprise", response.body["detail"])
        self.assertEqual(
            [
                lease
                for lease in self.db.list_leases()
                if lease.purpose is LeasePurpose.FENCE and OTHER in lease.node_ids
            ],
            [],
        )

    def test_a_queued_fence_keeps_its_workload_record(self) -> None:
        holder = self.db.create_lease(
            holder="worker",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=[OTHER],
            expires_at=5000.0,
            now=100.0,
        )
        queued = self.leases.fence(
            [OTHER],
            workload="production-serve",
            workload_spec=WORKLOAD,
            reason="keeps it",
            actor="operator",
        )
        from autofactory.models import Reservation

        self.assertIsInstance(queued, Reservation)
        self.assertEqual(queued.workload_spec, WORKLOAD)

        self.leases.release(holder.id, actor="worker", reason="free")
        fence = [lease for lease in self.leases.list_fences() if OTHER in lease.node_ids]
        self.assertEqual(len(fence), 1)
        self.assertEqual(fence[0].workload_spec, WORKLOAD)


class DetectorTests(GapRunnerTestBase):
    def _gap_dict(self, **overrides: Any) -> dict[str, Any]:
        base = {
            "id": "gap-1",
            "fence_lease_id": "fence-30",
            "start_at": 1000.0,
            "end_at": 1600.0,
            "state": "idle",
            "cancelled_at": "",
            "window_start_at": 1000.0,
            "window_end_at": 1600.0,
            "start_attempts": 0,
            "last_error": "",
        }
        base.update(overrides)
        return base

    def _findings(self, gaps, *, now, audit=(), leases=(), bound=21600.0):
        return gap_state(
            {
                "now": now,
                "gaps": list(gaps),
                "gap_audit_log": list(audit),
                "leases": list(leases),
                "thresholds": {"gap_drain_alert_s": bound},
            }
        )

    def test_healthy_gaps_raise_nothing(self) -> None:
        idle = self._gap_dict(window_start_at=None, window_end_at=None)
        opening = self._gap_dict(id="gap-2", state="opening")
        first = self._findings([idle, opening], now=1100.0)
        self.assertEqual(first, [])
        self.assertEqual(
            self._findings([self._gap_dict(state="open")], now=1200.0), []
        )

    def test_stop_failure_warns_and_missed_window_informs(self) -> None:
        failed = self._gap_dict(state="failed", last_error="survivor node-30")
        missed = {
            "gap_id": "gap-9",
            "fence_lease_id": "fence-30",
            "action": "missed",
            "scheduled_start": 7000.0,
            "scheduled_end": 7600.0,
            "ts": "2026-12-11T05:00:00Z",
            "observed_at": "2026-12-11T05:00:00Z",
        }
        findings = self._findings([failed], now=1200.0, audit=[missed])
        by_severity = {f.severity for f in findings}
        self.assertEqual(by_severity, {"warn", "info"})
        self.assertEqual([f.detector for f in findings], ["gap_state", "gap_state"])

    def test_opening_stuck_and_stuck_open_warn(self) -> None:
        opening = self._gap_dict(state="opening")
        stuck = self._gap_dict(state="open")
        findings = self._findings([opening, stuck], now=2000.0)
        self.assertEqual([f.severity for f in findings], ["warn", "warn"])
        self.assertIn("opening-stuck", findings[0].signature)
        self.assertIn("stuck-open", findings[1].signature)

    def test_drain_info_becomes_a_warning_past_the_bound(self) -> None:
        closing = self._gap_dict(state="closing")
        loan = {"id": "lease-1", "released_at": ""}
        audit = [
            {
                "gap_id": "gap-1",
                "action": "loan",
                "lease_id": "lease-1",
                "scheduled_start": 1000.0,
            }
        ]
        info = self._findings([closing], now=2000.0, audit=audit, leases=[loan])
        self.assertEqual(len(info), 1)
        self.assertEqual(info[0].severity, "info")
        self.assertEqual(info[0].evidence["drain_wait_s"], 400)

        warned = self._findings(
            [closing], now=30000.0, audit=audit, leases=[loan], bound=21600.0
        )
        self.assertEqual(warned[0].severity, "warn")

        released = self._findings(
            [closing],
            now=2000.0,
            audit=audit,
            leases=[{"id": "lease-1", "released_at": "2026-12-11T01:00:00Z"}],
        )
        self.assertEqual(released, [], "a released loan is no longer draining")


KNAPCIO = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
STALE_NAME = "@littlecedar/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea"
KNAPCIO_STEM = "deepseek-v4.1-flash-knapcio-tp4-1m-sglang"


def sparkrun_spec(name: str = STALE_NAME) -> dict[str, Any]:
    """A sparkrun fence whose ``name`` is the stale aneda label but whose commands name knapcio."""
    return {
        "kind": "sparkrun",
        "name": name,
        "stop": f"sparkrun stop {KNAPCIO} -H host-a",
        "gone_check": "sparkrun status | grep -q littlecedar && false",
        "start": f"sparkrun run {KNAPCIO} -H host-a",
        "healthy_check": "sparkrun status | grep -q littlecedar",
    }


class SparkrunFenceTests(GapRunnerTestBase):
    """A registry-labelled sparkrun fence proves its workload stopped from evidence."""

    def _state(self) -> dict[str, Any]:
        return {"containers": {}, "solo": [], "unprobeable": set(), "stops": []}

    def _handler(self, state: dict[str, Any]):
        def handler(node, cmd: str, _stdin: str | None):
            if cmd.startswith("sparkrun stop "):
                state["stops"].append(cmd)
                return SSHResult(node.host, cmd, 0, "", "")
            if cmd.startswith("docker ps -a --format"):
                if node.node_id in state["unprobeable"]:
                    return SSHResult(
                        node.host, cmd, None, "", "", transport_error="ssh: connect timeout"
                    )
                return SSHResult(
                    node.host, cmd, 0, "\n".join(state["containers"].get(node.node_id, [])), ""
                )
            if "sparkrun status --json" in cmd:
                payload = {"groups": {}, "solo_entries": state["solo"]}
                return SSHResult(node.host, cmd, 0, json.dumps(payload), "")
            return None

        return handler

    def _sparkrun_gap(self, spec: dict[str, Any]):
        fence = self.db.create_lease(
            lease_id="fence-sparkrun",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-31", "node-32"],
            permanent=True,
            workload="production-serve",
            workload_spec=spec,
            reason="keeps the knapcio serve",
            now=100.0,
        )
        gap = self.db.create_gap(
            fence_lease_id=fence.id,
            start_at=WINDOW[0],
            end_at=WINDOW[1],
            reason="nightly window",
            creator="operator",
        )
        return fence, gap

    def _actions(self, gap_id: str) -> list[GapAuditAction]:
        return [entry.action for entry in self.db.list_gap_audit_log(gap_id=gap_id)]

    def test_a_recipe_fence_opens_when_no_container_or_status_job_matches(self) -> None:
        state = self._state()
        other = "/home/op/stage/run-1/recipes/qwen4/other-arm.yaml"
        state["containers"]["node-31"] = [f"sparkrun_elsewhere_node_0 :: {other}"]
        state["solo"] = [{"workload_id": "sparkrun_abc_def", "meta": {"recipe": other}}]
        self.transport.add_handler(self._handler(state))
        _, gap = self._sparkrun_gap(sparkrun_spec())

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.opened, (gap.id,))
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.OPEN)
        self.assertEqual(
            state["stops"], [f"sparkrun stop {KNAPCIO} -H host-a"], "the fence's own stop runs"
        )

    def test_a_recipe_fence_refuses_and_names_a_matching_container(self) -> None:
        state = self._state()
        survivor = "sparkrun_knapcio_node_1"
        state["containers"]["node-32"] = [
            f"{survivor} :: /home/op/stage/run-2/recipes/ds4/{KNAPCIO_STEM}.yaml"
        ]
        self.transport.add_handler(self._handler(state))
        _, gap = self._sparkrun_gap(sparkrun_spec())

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.failed, (gap.id,))
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.FAILED)
        self.assertIn(f"node-32:{survivor}", updated.last_error)
        self.assertNotIn(GapAuditAction.OPENED, self._actions(gap.id))

    def test_a_recipe_fence_refuses_when_a_fence_node_is_unprobeable(self) -> None:
        state = self._state()
        state["unprobeable"] = {"node-32"}
        self.transport.add_handler(self._handler(state))
        _, gap = self._sparkrun_gap(sparkrun_spec())

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.failed, (gap.id,))
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIn("unprobeable nodes node-32", updated.last_error)
        self.assertNotIn(GapAuditAction.OPENED, self._actions(gap.id))

    def test_a_recipe_fence_refuses_when_status_still_names_the_recipe(self) -> None:
        state = self._state()
        state["solo"] = [
            {
                "workload_id": "sparkrun_aa_bb",
                "meta": {"recipe": f"/home/op/stage/run-3/recipes/ds4/{KNAPCIO_STEM}.yaml"},
            }
        ]
        self.transport.add_handler(self._handler(state))
        _, gap = self._sparkrun_gap(sparkrun_spec())

        reconcile(self.db, self.transport, WINDOW[0])

        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.FAILED)
        self.assertIn("sparkrun task sparkrun_aa_bb still runs", updated.last_error)

    def test_a_bare_task_id_fence_keeps_the_exact_id_path(self) -> None:
        state = self._state()
        self.transport.add_handler(self._handler(state))
        spec = {
            "kind": "sparkrun",
            "name": "t42",
            "stop": "sparkrun stop t42",
            "gone_check": "sparkrun status | grep -q t42 && false",
            "start": "sparkrun run recipes/ds4/arm.yaml",
            "healthy_check": "sparkrun status | grep -q t42",
        }
        _, gap = self._sparkrun_gap(spec)

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.opened, (gap.id,))
        commands = [call.command for call in self.transport.calls]
        self.assertTrue(
            any("name=sparkrun_t42" in cmd for cmd in commands),
            "the exact task id must drive the container probe",
        )

    def test_a_bare_task_id_fence_refuses_while_the_status_row_remains(self) -> None:
        state = self._state()
        state["solo"] = [{"workload_id": "sparkrun_t42", "meta": {}}]
        self.transport.add_handler(self._handler(state))
        spec = {
            "kind": "sparkrun",
            "name": "t42",
            "stop": "sparkrun stop t42",
            "gone_check": "sparkrun status | grep -q t42 && false",
            "start": "sparkrun run recipes/ds4/arm.yaml",
            "healthy_check": "sparkrun status | grep -q t42",
        }
        _, gap = self._sparkrun_gap(spec)

        reconcile(self.db, self.transport, WINDOW[0])

        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.FAILED)
        self.assertIn("sparkrun task t42 is still present", updated.last_error)

    def test_a_raised_open_is_recorded_on_the_gap_and_stops_retrying(self) -> None:
        def handler(node, cmd: str, _stdin: str | None):
            if cmd.startswith("sparkrun stop "):
                raise RuntimeError("boom")
            return None

        self.transport.add_handler(handler)
        _, gap = self._sparkrun_gap(sparkrun_spec())

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.failed, (gap.id,))
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.FAILED)
        self.assertIn("RuntimeError: boom", updated.last_error)
        self.assertEqual(updated.start_attempts, 1)
        failed = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.FAILED
        ]
        self.assertEqual(len(failed), 1)
        self.assertIn("attempt 1: RuntimeError: boom", failed[0].detail)
        # A retried sweep of the same window is a recorded no-op, not the 60 s loop.
        reconcile(self.db, self.transport, WINDOW[0] + 60)
        again = self.db.get_gap(gap.id)
        assert again is not None
        self.assertEqual(again.start_attempts, 1)

    def test_an_unresolvable_label_fails_without_running_the_stop(self) -> None:
        state = self._state()
        self.transport.add_handler(self._handler(state))
        spec = sparkrun_spec(name="@littlecedar/")
        spec["stop"] = "sparkrun stop something"
        spec["start"] = "sparkrun run recipes/ds4/arm.yaml"
        fence, gap = self._sparkrun_gap(spec)

        report = reconcile(self.db, self.transport, WINDOW[0])

        self.assertEqual(report.failed, (gap.id,))
        self.assertEqual(state["stops"], [], "nothing is stopped on a name it cannot resolve")
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.FAILED)
        self.assertIn(fence.id, updated.last_error)
        self.assertIn("'@littlecedar/'", updated.last_error)


class SweepRegistrationTests(unittest.TestCase):
    def test_gap_sweep_is_a_minute_task_with_a_handler(self) -> None:
        from autofactory.scheduled import TASK_SPECS, handler_registry, run_gap_sweep

        spec = TASK_SPECS["gap-sweep"]
        self.assertEqual(spec["interval_s"], 60)
        self.assertIs(handler_registry()["gap-sweep"], run_gap_sweep)

    def test_fleet_fence_accepts_the_workload_flags(self) -> None:
        from autofactory.cli import build_parser

        args = build_parser().parse_args(
            [
                "fleet",
                "fence",
                "node-30",
                "--workload",
                "production-serve",
                "--reason",
                "keeps it",
                "--workload-kind",
                "container",
                "--workload-name",
                "spark-serve",
                "--workload-stop",
                "docker stop spark-serve",
                "--workload-gone-check",
                "docker ps -q -f name=spark-serve",
                "--workload-start",
                "docker start spark-serve",
                "--workload-healthy-check",
                "curl -fsS http://127.0.0.1:8000/healthz",
                "--workload-port",
                "8000",
            ]
        )
        self.assertEqual(args.workload_kind, "container")
        self.assertEqual(args.workload_name, "spark-serve")
        self.assertEqual(args.workload_port, 8000)



ARM = "recipes/lane/arm.yaml"
ARM2 = "recipes/lane/arm2.yaml"
ARM_REF = "@littlecedar/arm"
ARM2_REF = "@littlecedar/arm2"


def recipe_spec(path: str, revision: str) -> dict[str, Any]:
    stem = path.rsplit("/", 1)[-1][: -len(".yaml")]
    return {
        "kind": "sparkrun",
        "name": f"@littlecedar/{stem}",
        "recipe": path,
        "recipe_revision": revision,
        "cluster": "WOPR",
    }


class RecipeCutoverTests(GapRunnerTestBase):
    """A recipe fence resolves fresh, cuts over at the stop, and refuses on drift."""

    def setUp(self) -> None:
        super().setUp()
        # The base fixture fences NODE with a command workload; free it for the
        # recipe fence this class drives.
        self.db.release_lease(
            self.fence.id, actor="test", reason="cutover fixture", forced=True
        )
        (self.root / "recipes" / "lane").mkdir(parents=True)
        self.rev1 = self._write(ARM, b"name: arm\n# v1\n")
        self.rev2 = self._write(ARM2, b"name: arm2\n# v2\n")
        self.serving: set[str] = set()
        self.stops: list[str] = []
        self.starts: list[str] = []
        self.transport.add_handler(self._recipe_handler)

    def _write(self, rel: str, payload: bytes) -> str:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return hashlib.sha256(payload).hexdigest()

    def _recipe_handler(self, node, command: str, _stdin):
        # The carrying proof runs on the head before every recipe start: this
        # fixture's head clone carries whatever revision the fence records.
        if "__REGISTRY_SYNC__" in command:
            return SSHResult(
                node.host, command, 0,
                "__REGISTRY_SYNC__\nstate=present\n"
                "path=/home/op/.cache/sparkrun/registries/littlecedar\n"
                "sparkrun=yes\nbranch=main\nhead=" + "a" * 40 + "\ndirty=0\nfirst=\n",
                "",
            )
        if command.startswith("sparkrun list ") and "--json" in command:
            fence = self.db.get_lease("fence-recipe")
            spec = fence.workload_spec if fence is not None else {}
            ref = str(spec.get("name") or "")
            path = (
                "/home/op/.cache/sparkrun/registries/littlecedar/"
                f"{spec.get('recipe') or ''}"
            )
            return SSHResult(
                node.host, command, 0, json.dumps([{"name": ref, "path": path}]), ""
            )
        if command.startswith("sha256sum -- "):
            fence = self.db.get_lease("fence-recipe")
            spec = fence.workload_spec if fence is not None else {}
            return SSHResult(
                node.host, command, 0,
                f"{spec.get('recipe_revision') or ''}  x\n",
                "",
            )
        if command.startswith("sparkrun stop "):
            self.stops.append(command)
            self.serving.discard("serve")
            return SSHResult(node.host, command, 0, "", "")
        if command.startswith("sparkrun run "):
            self.starts.append(command)
            self.serving.add("serve")
            return SSHResult(node.host, command, 0, "", "")
        if "sparkrun status --json" in command:
            payload = {"groups": {}, "solo_entries": []}
            return SSHResult(node.host, command, 0, json.dumps(payload), "")
        if command.startswith("docker ps -a --format"):
            return SSHResult(node.host, command, 0, "", "")
        if "sparkrun status" in command and "grep -qF" in command:
            return SSHResult(node.host, command, 0 if "serve" in self.serving else 1, "", "")
        return None

    def _fence(self, spec: dict[str, Any]) -> Any:
        return self.db.create_lease(
            lease_id="fence-recipe",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=[NODE],
            permanent=True,
            workload=spec["name"],
            workload_spec=spec,
            reason="keeps the shipped serve",
            now=100.0,
        )

    def _gap(self, fence) -> Any:
        return self.db.create_gap(
            fence_lease_id=fence.id,
            start_at=WINDOW[0],
            end_at=WINDOW[1],
            reason="nightly window",
            creator="operator",
        )

    def test_next_gap_applies_after_the_stop_and_the_receipt_names_the_sha(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        gap = self._gap(fence)
        self.db.set_pending_cutover(
            fence.id,
            {
                "recipe": ARM2,
                "recipe_revision": self.rev2,
                "cluster": "WOPR",
                "apply": "next_gap",
            },
            actor="operator",
            reason="arm repinned",
        )

        report = reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)

        self.assertEqual(report.opened, (gap.id,))
        updated = self.db.get_lease(fence.id)
        assert updated is not None
        self.assertEqual(updated.workload_spec["recipe"], ARM2)
        self.assertEqual(updated.pending_cutover, {})
        self.assertEqual(
            self.stops, [f"sparkrun stop {ARM_REF} -H 198.51.100.30 --cluster WOPR"]
        )

        closed = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)
        self.assertEqual(closed.closed, (gap.id,))
        self.assertEqual(
            self.starts, [f"sparkrun run {ARM2_REF} -H 198.51.100.30 --cluster WOPR"]
        )
        detail = [
            entry.detail
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSED
        ][0]
        self.assertIn(f"recipe={ARM2}@{self.rev2}", detail)

    def test_drift_without_an_answer_refuses_the_next_start(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        gap = self._gap(fence)
        reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)
        self._write(ARM, b"name: arm\n# repinned\n")

        report = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)

        self.assertEqual(report.failed, (gap.id,))
        failed = self.db.get_gap(gap.id)
        assert failed is not None
        self.assertIn("cutover-pending", failed.last_error)
        self.assertIn(NODE, self.db.held_node_ids(WINDOW[1] + 1))
        self.assertNotIn("serve", self.serving, "the refused start never ran")
        actions = [e.action for e in self.db.list_gap_audit_log(gap_id=gap.id)]
        self.assertNotIn(GapAuditAction.CLOSED, actions)

    def test_now_rewrites_the_fence_and_leaves_no_pending_row(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        self.db.set_pending_cutover(
            fence.id,
            {
                "recipe": ARM2,
                "recipe_revision": self.rev2,
                "cluster": "WOPR",
                "apply": "now",
            },
            actor="operator",
            reason="arm repinned",
        )

        result = cutover_now(self.db, self.transport, fence.id, repo_dir=self.root)

        self.assertTrue(result["ok"], result)
        updated = self.db.get_lease(fence.id)
        assert updated is not None
        self.assertEqual(updated.workload_spec["recipe"], ARM2)
        self.assertEqual(updated.pending_cutover, {})
        self.assertEqual(
            self.starts, [f"sparkrun run {ARM2_REF} -H 198.51.100.30 --cluster WOPR"]
        )

    def _command_fence(self) -> Any:
        legacy = {
            "kind": "sparkrun",
            "name": "@littlecedar/legacy",
            "stop": "sparkrun stop @littlecedar/legacy -H 198.51.100.30 --cluster WOPR",
            "start": "sparkrun run @littlecedar/legacy -H 198.51.100.30 --cluster WOPR",
            "gone_check": "sparkrun status | grep -qF -- /legacy.yaml",
            "healthy_check": "sparkrun status | grep -qF -- /legacy.yaml",
        }
        return self.db.create_lease(
            lease_id="fence-recipe",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=[NODE],
            permanent=True,
            workload="@littlecedar/legacy",
            workload_spec=legacy,
            reason="legacy command record",
            now=100.0,
        )

    def test_a_pin_recorded_while_the_gap_is_open_boots_at_the_close(self) -> None:
        fence = self._command_fence()
        gap = self._gap(fence)
        reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)
        self.db.set_pending_cutover(
            fence.id,
            {
                "recipe": ARM,
                "recipe_revision": self.rev1,
                "cluster": "WOPR",
                "apply": "next_gap",
            },
            actor="operator",
            reason="pin while open",
        )
        # A drain (or a restart) leaves the gap CLOSING when the pin is already
        # recorded; the close itself must apply it before the start.
        self.db.set_gap_state(gap.id, GapState.CLOSING)

        report = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)

        self.assertEqual(report.closed, (gap.id,))
        updated = self.db.get_lease(fence.id)
        assert updated is not None
        self.assertEqual(updated.workload_spec["recipe"], ARM)
        self.assertEqual(updated.workload_spec["recipe_revision"], self.rev1)
        self.assertEqual(self.starts, [f"sparkrun run {ARM_REF} -H 198.51.100.30 --cluster WOPR"])
        detail = [
            entry.detail
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSED
        ][0]
        self.assertIn(f"recipe={ARM}@{self.rev1}", detail)
        self.assertIn(f"cut over to {ARM}", detail)

    def test_a_close_applies_a_replacement_recorded_while_the_gap_is_open(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        gap = self._gap(fence)
        reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)
        self.db.set_pending_cutover(
            fence.id,
            {
                "recipe": ARM2,
                "recipe_revision": self.rev2,
                "cluster": "WOPR",
                "apply": "next_gap",
            },
            actor="operator",
            reason="replacement while open",
        )
        self.db.set_gap_state(gap.id, GapState.CLOSING)

        report = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)

        self.assertEqual(report.closed, (gap.id,))
        updated = self.db.get_lease(fence.id)
        assert updated is not None
        self.assertEqual(updated.workload_spec["recipe"], ARM2)
        self.assertEqual(
            self.starts, [f"sparkrun run {ARM2_REF} -H 198.51.100.30 --cluster WOPR"]
        )
        detail = [
            entry.detail
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSED
        ][0]
        self.assertIn(f"recipe={ARM2}@{self.rev2}", detail)

    def test_a_close_without_a_pending_keeps_the_current_spec(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        gap = self._gap(fence)
        reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)

        report = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)

        self.assertEqual(report.closed, (gap.id,))
        updated = self.db.get_lease(fence.id)
        assert updated is not None
        self.assertEqual(updated.workload_spec["recipe"], ARM)
        self.assertEqual(self.starts, [f"sparkrun run {ARM_REF} -H 198.51.100.30 --cluster WOPR"])
        detail = [
            entry.detail
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSED
        ][0]
        self.assertIn(f"recipe={ARM}@{self.rev1}", detail)

    def test_the_pending_row_survives_a_database_reopen(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        self.db.set_pending_cutover(
            fence.id,
            {
                "recipe": ARM2,
                "recipe_revision": self.rev2,
                "cluster": "WOPR",
                "apply": "next_gap",
            },
            actor="operator",
            reason="arm repinned",
        )
        self.db.close()
        reopened = FactoryDB(self.root / "factory.db")
        reopened.initialize()
        try:
            lease = reopened.get_lease(fence.id)
            assert lease is not None
            self.assertEqual(lease.pending_cutover["recipe"], ARM2)
            self.assertEqual(lease.pending_cutover["recipe_revision"], self.rev2)
            self.assertEqual(lease.pending_cutover["cluster"], "WOPR")
        finally:
            reopened.close()

    def test_a_close_refused_on_a_dead_claim_releases_it_and_starts(self) -> None:
        """Attempt 1 reaches the health loop; attempt 2's dead claim is released, not fatal."""
        fence = self._fence(recipe_spec(ARM, self.rev1))
        gap = self._gap(fence)
        reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)

        claims: list[dict[str, Any]] = []
        state = {"health_failures": 5, "starts": 0}

        def dead_claim_and_failing_health(node, command: str, _stdin):
            if "daemon resources list" in command:
                return SSHResult(node.host, command, 0, json.dumps(claims), "")
            if "daemon resources reconcile" in command:
                claims.clear()
                return SSHResult(node.host, command, 0, "", "")
            if (
                "sparkrun status" in command
                and "grep -qF" in command
                and state["health_failures"] > 0
            ):
                state["health_failures"] -= 1
                return SSHResult(node.host, command, 1, "", "down")
            return None

        def refuse_the_second_start(node, command: str, _stdin):
            if command.startswith("sparkrun run "):
                state["starts"] += 1
                if state["starts"] == 2:
                    claims.append(
                        {
                            "owner": "dead-launch",
                            "resource": "*",
                            "process": {"pid": 4242, "boot": "boot-1", "created": "123"},
                            "alive": False,
                        }
                    )
                    return SSHResult(
                        node.host,
                        command,
                        1,
                        "",
                        "Error: Execution resources are busy:\n"
                        "  *: held by pid 4242, which has exited without releasing it.",
                    )
            return None

        self.transport.handlers.insert(0, refuse_the_second_start)
        self.transport.handlers.insert(0, dead_claim_and_failing_health)

        first = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)
        self.assertEqual(first.failed, (gap.id,))
        second = reconcile(self.db, self.transport, WINDOW[1] + 60, repo_dir=self.root)

        self.assertEqual(second.closed, (gap.id,))
        self.assertEqual(state["starts"], 3, "attempt 1, the refused attempt 2, and its retry")
        detail = [
            entry.detail
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSED
        ][0]
        self.assertIn("released dead claim dead-launch (pid 4242, *)", detail)

    def test_a_close_refused_on_a_live_claim_is_not_retried(self) -> None:
        fence = self._fence(recipe_spec(ARM, self.rev1))
        gap = self._gap(fence)
        reconcile(self.db, self.transport, WINDOW[0], repo_dir=self.root)

        claims = [
            {
                "owner": "live-launch",
                "resource": "*",
                "process": {"pid": 4242, "boot": "boot-1", "created": "123"},
                "alive": True,
            }
        ]
        state = {"starts": 0}

        def live_claim(node, command: str, _stdin):
            if "daemon resources list" in command:
                return SSHResult(node.host, command, 0, json.dumps(claims), "")
            if "daemon resources reconcile" in command:
                raise AssertionError("a live claim must never be reconciled")
            return None

        def refuse_the_start(node, command: str, _stdin):
            if command.startswith("sparkrun run "):
                state["starts"] += 1
                return SSHResult(
                    node.host,
                    command,
                    1,
                    "",
                    "Error: Execution resources are busy:\n"
                    "  *: held by pid 4242; retry when it finishes",
                )
            return None

        self.transport.handlers.insert(0, refuse_the_start)
        self.transport.handlers.insert(0, live_claim)

        report = reconcile(self.db, self.transport, WINDOW[1], repo_dir=self.root)

        self.assertEqual(report.failed, (gap.id,))
        self.assertEqual(state["starts"], 1, "a live claim is named, never retried")
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.CLOSING)
        self.assertIn(
            "claim still held by live-launch (pid 4242, *, alive)", updated.last_error
        )


class RegistryGateTests(GapRunnerTestBase):
    """A sparkrun start is gated on the head's clone carrying the recorded recipe."""

    REF = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
    CLONE = "/home/red/.cache/sparkrun/registries/littlecedar"
    RECIPE = f"{CLONE}/recipes/ds4/deepseek-v4.1-flash-knapcio-tp4-1m-sglang.yaml"
    SHA = "1" * 64
    OTHER = "2" * 64

    def _lease(self, revision: str | None) -> Lease:
        spec: dict[str, Any] = {
            "kind": "sparkrun",
            "name": self.REF,
            "stop": f"sparkrun stop {self.REF}",
            "gone_check": f"sparkrun status | grep -qF -- {self.REF} && exit 1; exit 0",
            "start": f"sparkrun run {self.REF}",
            "healthy_check": f"sparkrun status | grep -qF -- {self.REF}",
        }
        if revision is not None:
            spec["recipe_revision"] = revision
        return Lease(
            id="fence-recipe",
            item_id=None,
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=(NODE,),
            permanent=True,
            workload="production-serve",
            workload_spec=spec,
            reason="keeps the serve",
        )

    def _gap_closing(self) -> Gap:
        gap = self._gap()
        self.db.set_gap_state(gap.id, GapState.CLOSING)
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        return updated

    def _head(self, *, listing: str = "[]", sha: str = "", probe: str = "") -> None:
        def handler(node, command, stdin_text):
            if "__REGISTRY_SYNC__" in command:
                return SSHResult(
                    node.host, command, 0,
                    probe
                    or "__REGISTRY_SYNC__\nstate=present\n"
                    f"path={self.CLONE}\nsparkrun=yes\nbranch=main\n"
                    f"head={'a' * 40}\ndirty=0\nfirst=\n",
                    "",
                )
            if "sparkrun list" in command:
                return SSHResult(node.host, command, 0, listing, "")
            if "sha256sum" in command:
                return SSHResult(node.host, command, 0, sha, "")
            return None

        self.transport.handlers.insert(0, handler)

    def _close(self, gap: Gap, lease: Lease) -> str:
        return _close(
            self.db, self.transport, gap, lease, WINDOW[1] + 100,
            sleep_fn=lambda _s: None,
        )

    def _started(self) -> bool:
        return any(
            f"sparkrun run {self.REF}" in command
            for command in self.transport.all_commands()
        )

    def test_a_mismatched_revision_refuses_before_the_start_with_both_shas(self) -> None:
        self._head(
            listing=json.dumps([{"name": self.REF, "path": self.RECIPE}]),
            sha=f"{self.OTHER}  {self.RECIPE}\n",
        )
        gap = self._gap_closing()

        outcome = self._close(gap, self._lease(self.SHA))

        self.assertEqual(outcome, "failed")
        self.assertFalse(self._started())
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIs(updated.state, GapState.CLOSING)
        self.assertEqual(updated.start_attempts, 1)
        self.assertIn(f"recorded=sha256:{self.SHA[:16]}", updated.last_error)
        self.assertIn(f"found=sha256:{self.OTHER[:16]}", updated.last_error)
        self.assertIn(self.RECIPE, updated.last_error)
        failed = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action is GapAuditAction.CLOSE_FAILED
        ]
        self.assertEqual(len(failed), 1)
        self.assertIn("recipe-revision-mismatch", failed[0].detail)
        self.assertIn(f"attempt 1/{MAX_START_ATTEMPTS}", failed[0].detail)

    def test_a_missing_revision_refuses_without_touching_the_head(self) -> None:
        gap = self._gap_closing()

        outcome = self._close(gap, self._lease(None))

        self.assertEqual(outcome, "failed")
        self.assertFalse(self._started())
        self.assertFalse(
            any("__REGISTRY_SYNC__" in command for command in self.transport.all_commands())
        )
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIn("recipe-revision-missing", updated.last_error)

    def test_an_unreadable_head_refuses_the_start(self) -> None:
        def unreachable(node, command, stdin_text):
            if "__REGISTRY_SYNC__" in command:
                return SSHResult(
                    node.host, command, None, "", "",
                    transport_error="ssh: connect to host timed out",
                )
            return None

        self.transport.handlers.insert(0, unreachable)
        gap = self._gap_closing()

        outcome = self._close(gap, self._lease(self.SHA))

        self.assertEqual(outcome, "failed")
        self.assertFalse(self._started())
        updated = self.db.get_gap(gap.id)
        assert updated is not None
        self.assertIn("registry-clone-unreadable", updated.last_error)

    def test_a_carried_recipe_lets_the_start_proceed(self) -> None:
        self._head(
            listing=json.dumps([{"name": self.REF, "path": self.RECIPE}]),
            sha=f"{self.SHA}  {self.RECIPE}\n",
        )
        gap = self._gap_closing()

        outcome = self._close(gap, self._lease(self.SHA))

        self.assertEqual(outcome, "closed")
        self.assertTrue(self._started())
        closed = self.db.get_gap(gap.id)
        assert closed is not None
        self.assertIs(closed.state, GapState.IDLE)


if __name__ == "__main__":
    unittest.main()
