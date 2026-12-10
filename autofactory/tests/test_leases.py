"""Unit tests and negative controls for leases.py (multi-rank leases, fences, .30 waiver, safe reap)."""

from __future__ import annotations

from pathlib import Path
import unittest

from autofactory.config import ClusterConfig, FleetConfig, NodeConfig
from autofactory.db import SCHEMA_VERSION, FactoryDB
from autofactory.fleet import ReapResult
from autofactory.guardrails import CRITICAL_UNITS, GuardrailError
from autofactory.leases import LeaseManager, LeasePolicyError, reservation_priority
from autofactory.models import (
    ConflictError,
    FenceAction,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    NodeRole,
    NotFoundError,
    Reservation,
    Stage,
    Track,
)
from autofactory.ssh import SSHResult
from tests.support import FakeClock, FakeSSHTransport, make_test_fleet_config, valid_guardrail_handler


class LeaseManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = make_test_fleet_config()
        self.clock = FakeClock(wall=1000.0)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.ssh = FakeSSHTransport(self.fleet)
        self.ssh.add_handler(valid_guardrail_handler())
        self.mgr = LeaseManager(
            self.db,
            self.fleet,
            transport=self.ssh,
            clock=self.clock.time,
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_lease_ignores_an_expired_gate_reservation(self) -> None:
        """An old approved hardware gate grants nothing and refuses nothing."""
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Expired window", stage=Stage.FIT_ASSESSMENT
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "May one node be reserved?",
            details={
                "question": "May one node be reserved?",
                "boundary": "hardware",
                "requires_owner_authority": True,
                "reservation": {"node_cost": 1, "tp": 1, "pp": 1},
                "reservation_hold": {
                    "lease_id": "lease-hold",
                    "node_ids": ["node-31"],
                    "expires_at": self.clock.time() - 1.0,
                },
                "duration_h": 1.0,
            },
            pause_item=False,
        )
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="owner")
        lease = self.mgr.acquire_for_shape(
            1,
            holder="support",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
            item_id=item.id,
        )
        self.assertEqual(len(lease.node_ids), 1)
        self.mgr.release(lease.id, actor="test", reason="done")

    def test_head_node_30_is_normal_worker_for_safe_shapes(self) -> None:
        """Safe 1-rank / 2-rank shapes may use node-30 normally without a waiver."""
        lease = self.mgr.acquire_nodes(
            ["node-30"],
            holder="worker-1",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
        )
        self.assertEqual(lease.node_ids, ("node-30",))
        self.assertEqual(lease.guardrail_proof, ())

    def test_unwaived_memory_risky_node30_placement_refusal_negative_control(self) -> None:
        """Negative control: 4-rank or memory_risky placement on node-30 refuses without waiver + proof."""
        # 1. Explicit 4-rank placement including node-30 without waiver refuses.
        with self.assertRaises(LeasePolicyError):
            self.mgr.acquire_nodes(
                ["node-30", "node-31", "node-32", "node-33"],
                holder="worker-4rank",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=600.0,
            )

        # 2. Explicit 2-rank memory_risky=True including node-30 without waiver refuses.
        with self.assertRaises(LeasePolicyError):
            self.mgr.acquire_nodes(
                ["node-30", "node-31"],
                holder="worker-risky",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=600.0,
                memory_risky=True,
            )

        # 3. Dynamic 4-rank placement skips node-30 automatically when 4 workers are free.
        auto_lease = self.mgr.acquire_for_shape(
            4,
            holder="worker-auto4",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
        )
        self.assertNotIn("node-30", auto_lease.node_ids)
        self.assertEqual(len(auto_lease.node_ids), 4)
        self.mgr.release(auto_lease.id, actor="system", reason="done")

        # 4. Waived 4-rank placement with valid window + live proof succeeds and persists proof.
        waived = self.mgr.acquire_nodes(
            ["node-30", "node-31", "node-32", "node-33"],
            holder="worker-waived",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
            window_name="tp4-20261203",
            waive_excluded_nodes=("node-30",),
        )
        self.assertIn("node-30", waived.node_ids)
        self.assertEqual(waived.window_name, "tp4-20261203")
        self.assertEqual(len(waived.guardrail_proof), 1 + len(CRITICAL_UNITS))

        # 5. Waived placement with dry-run earlyoom still refuses with GuardrailError.
        bad_ssh = FakeSSHTransport(self.fleet)
        bad_ssh.add_handler(
            valid_guardrail_handler(earlyoom_line="100 /usr/bin/earlyoom -n -m 4,1 -s 100,95")
        )
        bad_mgr = LeaseManager(self.db, self.fleet, transport=bad_ssh, clock=self.clock.time)
        self.mgr.release(waived.id, actor="system", reason="done")
        with self.assertRaises(GuardrailError):
            bad_mgr.acquire_nodes(
                ["node-30", "node-31", "node-32", "node-33"],
                holder="worker-bad-waiver",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=600.0,
                window_name="tp4-20261203",
                waive_excluded_nodes=("node-30",),
            )

    def test_production_fence_override_refusal_and_audit_log_negative_control(self) -> None:
        """Negative control: fenced nodes reject leases; production unfence requires force=True."""
        fence = self.mgr.fence(
            ["node-30", "node-35"],
            workload="production-agent-serve",
            reason="live operator production model",
            actor="operator",
        )
        self.assertTrue(fence.permanent)
        self.assertIsNone(fence.expires_at)

        # Cannot acquire fenced node explicitly or dynamically.
        with self.assertRaises(ConflictError):
            self.mgr.acquire_nodes(
                ["node-30"],
                holder="manual-override",
                purpose=LeasePurpose.MANUAL,
                ttl_s=300.0,
            )
        auto4 = self.mgr.acquire_for_shape(
            4,
            holder="worker-safe4",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=300.0,
        )
        self.assertEqual(set(auto4.node_ids), {"node-31", "node-32", "node-33", "node-34"})
        self.mgr.release(auto4.id, actor="system", reason="done")

        # Cannot release a fence through release().
        with self.assertRaises(LeasePolicyError):
            self.mgr.release(fence.id, actor="operator", reason="wrong path")

        # Partial node-set unfence refuses.
        with self.assertRaises(NotFoundError):
            self.mgr.unfence(node_ids=["node-30"], actor="operator", reason="partial", force=True)

        # Removing production fence without force=True refuses.
        with self.assertRaises(ConflictError):
            self.mgr.unfence(
                node_ids=["node-30", "node-35"],
                actor="operator",
                reason="maintenance",
                force=False,
            )
        self.assertEqual(len(self.mgr.list_fences()), 1)

        # Removing production fence WITH force=True succeeds and appends to audit log.
        removed = self.mgr.unfence(
            node_ids=["node-30", "node-35"],
            actor="operator",
            reason="scheduled cutover",
            force=True,
        )
        self.assertTrue(removed.is_released)
        self.assertEqual(len(self.mgr.list_fences()), 0)

        audit = self.db.list_fence_audit_log()
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0].action, FenceAction.FENCE)
        self.assertEqual(audit[1].action, FenceAction.UNFENCE)
        self.assertTrue(audit[1].forced)

    def test_heartbeat_and_verified_stale_lease_reap_without_blind_expiry(self) -> None:
        """Negative control: expired leases stay fail-closed until all-rank reap verifies 0 survivors."""
        reap_calls: list[tuple[str, ...]] = []
        allow_clean = {"flag": False}

        def _fake_reaper(nodes, lease):
            reap_calls.append(tuple(n.node_id for n in nodes))
            if allow_clean["flag"]:
                return ReapResult(
                    found=(("node-32", "sparkrun_old_node_1"),),
                    stopped_tasks=("old",),
                    removed=(("node-32", "sparkrun_old_node_1"),),
                    survivors=(),
                    unprobeable_nodes=(),
                )
            return ReapResult(
                found=(("node-32", "sparkrun_old_node_1"),),
                stopped_tasks=("old",),
                removed=(),
                survivors=(("node-32", "sparkrun_old_node_1"),),
                unprobeable_nodes=(),
            )

        mgr = LeaseManager(
            self.db,
            self.fleet,
            reaper=_fake_reaper,
            clock=self.clock.time,
        )
        fence = mgr.fence(["node-35"], workload="production-keep", reason="stay", actor="op")
        lease = mgr.acquire_nodes(
            ["node-31", "node-32"],
            holder="worker-1",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=100.0,
            launch_meta={
                "remote_recipe_path": "/home/op/.local/share/autofactory-stage/run-old/recipes/qwen4/test.yaml",
                "sparkrun_task_id": "old",
            },
        )

        # Heartbeat extends TTL while live.
        self.clock.advance(50.0)
        renewed = mgr.heartbeat(lease.id, ttl_s=100.0, expected_holder="worker-1")
        self.assertAlmostEqual(renewed.expires_at or 0.0, 1150.0)

        # Advance past expiry: hosts remain fail-closed!
        self.clock.advance(200.0)
        with self.assertRaises(ConflictError):
            mgr.acquire_nodes(
                ["node-31"],
                holder="worker-2",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=100.0,
            )

        # First reap finds a survivor on node-32 -> MUST NOT release lease!
        report1 = mgr.reap_and_expire_stale_leases(actor="reconciler")
        self.assertFalse(report1.all_clean)
        self.assertEqual(len(report1.released), 0)
        self.assertEqual(len(report1.failed), 1)
        self.assertEqual(reap_calls[-1], ("node-31", "node-32"))
        # Hosts STILL blocked because reap was not clean.
        with self.assertRaises(ConflictError):
            mgr.acquire_nodes(
                ["node-31"],
                holder="worker-2",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=100.0,
            )

        # Second reap succeeds cleanly -> releases expired lease, never touches permanent fence!
        allow_clean["flag"] = True
        report2 = mgr.reap_and_expire_stale_leases(actor="reconciler")
        self.assertTrue(report2.all_clean)
        self.assertEqual([l.id for l in report2.released], [lease.id])
        self.assertEqual([f.id for f in mgr.list_fences()], [fence.id])

        # Now node-31 and node-32 can be freshly leased.
        fresh = mgr.acquire_nodes(
            ["node-31", "node-32"],
            holder="worker-2",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=100.0,
        )
        self.assertEqual(fresh.node_ids, ("node-31", "node-32"))

    def test_reap_releases_a_lease_whose_item_left_running(self) -> None:
        """A lease ends when its item leaves running, not only when its TTL expires."""
        item = self.db.create_item(kind=ItemKind.MODEL, title="finished item")
        running = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        reap_calls: list[tuple[str, ...]] = []

        def _clean_reaper(nodes, lease):
            reap_calls.append(tuple(n.node_id for n in nodes))
            return ReapResult(
                found=(("node-31", "sparkrun_live_node_0"),),
                stopped_tasks=("live",),
                removed=(("node-31", "sparkrun_live_node_0"),),
                survivors=(),
                unprobeable_nodes=(),
            )

        mgr = LeaseManager(self.db, self.fleet, reaper=_clean_reaper, clock=self.clock.time)
        lease = mgr.acquire_nodes(
            ["node-31"],
            holder=f"perf:{running.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=7200.0,
            item_id=running.id,
            launch_meta={
                "remote_recipe_path": "/home/op/.local/share/autofactory-stage/run-x/recipes/qwen4/test.yaml",
                "sparkrun_task_id": "live",
            },
        )

        # While the item runs with time left on its TTL, the lease holds.
        self.assertEqual(mgr.reap_and_expire_stale_leases(actor="reconciler").released, ())
        self.assertFalse(reap_calls)

        # The item finishes/park: the hold has ended even though the TTL has not.
        self.db.transition_item(
            running.id,
            to_status=ItemStatus.PARKED,
            expected_status=ItemStatus.RUNNING,
        )
        self.clock.advance(60.0)
        report = mgr.reap_and_expire_stale_leases(actor="reconciler")
        self.assertTrue(report.all_clean)
        self.assertEqual([le.id for le in report.released], [lease.id])
        self.assertEqual(reap_calls[-1], ("node-31",))
        released = self.db.get_lease(lease.id)
        assert released is not None
        self.assertEqual(released.release_reason, "item-inactive-reaped")
        # The node is free for a fresh placement.
        fresh = mgr.acquire_nodes(
            ["node-31"],
            holder="worker-2",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=100.0,
        )
        self.assertEqual(fresh.node_ids, ("node-31",))

    def test_reap_keeps_an_item_inactive_lease_held_when_the_reap_is_dirty(self) -> None:
        """Fail closed: leaving running does not release until the sweep proves it clean."""
        item = self.db.create_item(kind=ItemKind.MODEL, title="crashed item")
        running = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        mgr = LeaseManager(
            self.db,
            self.fleet,
            reaper=lambda nodes, lease: ReapResult(
                found=(("node-32", "sparkrun_crash_node_0"),),
                stopped_tasks=(),
                removed=(),
                survivors=(("node-32", "sparkrun_crash_node_0"),),
                unprobeable_nodes=(),
            ),
            clock=self.clock.time,
        )
        lease = mgr.acquire_nodes(
            ["node-32"],
            holder=f"perf:{running.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=7200.0,
            item_id=running.id,
            launch_meta={"sparkrun_task_id": "crash"},
        )
        self.db.transition_item(
            running.id,
            to_status=ItemStatus.TROUBLESHOOTING,
            expected_status=ItemStatus.RUNNING,
        )
        self.clock.advance(60.0)

        report = mgr.reap_and_expire_stale_leases(actor="reconciler")
        self.assertEqual(report.released, ())
        self.assertEqual([f.lease.id for f in report.failed], [lease.id])
        still_held = self.db.get_lease(lease.id)
        assert still_held is not None
        self.assertFalse(still_held.is_released)
        with self.assertRaises(ConflictError):
            mgr.acquire_nodes(
                ["node-32"],
                holder="worker-2",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=100.0,
            )

    def test_acquire_nodes_refuses_live_running_containers(self) -> None:
        with self.assertRaises(ConflictError):
            self.mgr.acquire_nodes(
                ["node-31"],
                holder="worker-1",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=300.0,
                live_containers_by_node={"node-31": ["foreign_container"]},
            )

    def test_expired_manual_lease_never_reaps_foreign_container_negative_control(self) -> None:
        """Negative control: expired MANUAL lease never kills foreign containers and stays held."""
        ssh = FakeSSHTransport(self.fleet)
        stop_or_rm_calls: list[str] = []

        def _handle(node, cmd: str, _stdin: str | None) -> SSHResult | None:
            if "sparkrun stop" in cmd or "docker rm" in cmd:
                stop_or_rm_calls.append(cmd)
            if cmd == "docker ps --format '{{.Names}}'":
                return SSHResult(node.host, cmd, 0, "sparkrun_operatorjob_solo\n", "")
            return None

        ssh.add_handler(_handle)
        mgr = LeaseManager(self.db, self.fleet, transport=ssh, clock=self.clock.time)
        lease = mgr.acquire_nodes(
            ["node-31"],
            holder="operator-session",
            purpose=LeasePurpose.MANUAL,
            ttl_s=60.0,
        )
        self.clock.advance(120.0)

        report = mgr.reap_and_expire_stale_leases(actor="reconciler")
        self.assertFalse(report.all_clean)
        self.assertEqual(report.released, ())
        self.assertEqual(len(report.failed), 1)
        self.assertEqual(report.failed[0].lease.id, lease.id)
        self.assertEqual(
            report.failed[0].foreign_containers,
            (("node-31", "sparkrun_operatorjob_solo"),),
        )
        # Foreign container was NEVER stopped or removed.
        self.assertEqual(stop_or_rm_calls, [])
        still_held = self.db.get_lease(lease.id)
        assert still_held is not None
        self.assertFalse(still_held.is_released)

    def test_pin_nodes_restricts_placement_to_the_named_host(self) -> None:
        """A pin is the A/B rule: both legs boot on one host, or not at all."""
        lease = self.mgr.acquire_for_shape(
            1,
            holder="support:pair",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
            pin_nodes=("node-33",),
        )
        self.assertEqual(lease.node_ids, ("node-33",))
        self.mgr.release(lease.id, actor="test", reason="done")

    def test_pin_nodes_refuses_rather_than_splitting_to_another_host(self) -> None:
        """A held pin refuses with the reason; it never quietly lands elsewhere."""
        held = self.mgr.acquire_nodes(
            ["node-33"],
            holder="someone-else",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
        )
        with self.assertRaises(ConflictError) as caught:
            self.mgr.acquire_for_shape(
                1,
                holder="support:pair",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=600.0,
                pin_nodes=("node-33",),
            )
        self.assertIn("pinned host", str(caught.exception))
        self.assertIn("node-33", str(caught.exception))
        self.mgr.release(held.id, actor="test", reason="done")

    def test_pin_nodes_smaller_than_the_shape_is_a_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.mgr.acquire_for_shape(
                2,
                holder="support:pair",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=600.0,
                pin_nodes=("node-33",),
            )


def _wide_fleet(count: int = 8) -> FleetConfig:
    """A fleet large enough for multi-reservation queue tests; no protected nodes."""
    nodes = tuple(
        NodeConfig(
            f"node-{30 + index}",
            f"198.51.100.{30 + index}",
            NodeRole.HEAD if index == 0 else NodeRole.WORKER,
        )
        for index in range(count)
    )
    return FleetConfig(
        cluster=ClusterConfig(
            name="WIDE",
            ssh_user="op",
            head_node_id="node-30",
            remote_stage_dir="~/.local/share/autofactory-stage",
            beegfs_mount="/mnt/beegfs",
            beegfs_hf_hub="/mnt/beegfs/huggingface/hub",
        ),
        nodes=nodes,
        source_path=Path("/tmp/test-wide-fleet.toml"),
    )


class ReservationQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fleet = _wide_fleet(8)
        self.clock = FakeClock(wall=1000.0)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.mgr = LeaseManager(self.db, self.fleet, clock=self.clock.time)

    def tearDown(self) -> None:
        self.db.close()

    def _hold(self, node_id: str, *, holder: str = "other", ttl_s: float = 6000.0):
        return self.mgr.acquire_nodes(
            [node_id],
            holder=holder,
            purpose=LeasePurpose.MANUAL,
            ttl_s=ttl_s,
        )

    def _held(self, reservation: Reservation) -> list[str]:
        nodes: list[str] = []
        for lease_id in reservation.lease_ids:
            lease = self.db.get_lease(lease_id)
            if lease is not None and not lease.released_at:
                nodes.extend(lease.node_ids)
        return nodes

    def test_pending_reservation_blocks_a_smaller_allocation_and_names_it(self) -> None:
        for node_id in ("node-30", "node-31", "node-32", "node-33"):
            self._hold(node_id)
        reservation = self.mgr.reserve(
            holder="alice", reason="wide batch", ttl_s=600.0, node_cost=6
        )
        self.assertEqual(sorted(self._held(reservation)), ["node-34", "node-35", "node-36", "node-37"])
        self.assertLess(len(self._held(reservation)), 6)
        with self.assertRaises(ConflictError) as caught:
            self.mgr.acquire_nodes(
                ["node-34"],
                holder="trickle",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=60.0,
            )
        message = str(caught.exception)
        self.assertIn(reservation.id, message)
        self.assertIn("node-34", message)
        self.assertIn("waiting on", message)
        with self.assertRaises(ConflictError) as caught:
            self.mgr.acquire_for_shape(
                1, holder="trickle", purpose=LeasePurpose.BENCHMARK, ttl_s=60.0
            )
        self.assertIn(reservation.id, str(caught.exception))

    def test_reservation_accumulates_nodes_until_complete(self) -> None:
        held = {
            node_id: self._hold(node_id)
            for node_id in ("node-30", "node-31", "node-32", "node-33", "node-34", "node-35")
        }
        reservation = self.mgr.reserve(
            holder="alice", reason="four-node batch", ttl_s=600.0, node_cost=4, tp=4
        )
        self.assertEqual(sorted(self._held(reservation)), ["node-36", "node-37"])
        self.assertFalse(self.db.get_reservation(reservation.id).released_at)
        self.mgr.release(held["node-34"].id, actor="test", reason="free one")
        self.mgr.fulfill_reservations()
        self.assertEqual(
            sorted(self._held(self.db.get_reservation(reservation.id))),
            ["node-34", "node-36", "node-37"],
        )
        self.mgr.release(held["node-35"].id, actor="test", reason="free one")
        self.mgr.fulfill_reservations()
        done = self.db.get_reservation(reservation.id)
        self.assertEqual(len(self._held(done)), 4)
        self.assertFalse(done.released_at)
        self.assertNotIn(done.id, [row.id for row in self.mgr.pending_reservations()])

    def test_larger_reservation_outranks_an_older_smaller_one(self) -> None:
        for node_id in self.fleet.node_ids:
            self._hold(node_id)
        small = self.mgr.reserve(holder="small", ttl_s=600.0, node_cost=1)
        big = self.mgr.reserve(holder="big", ttl_s=600.0, node_cost=6)
        self.assertEqual(
            [row.id for row in self.mgr.pending_reservations()], [big.id, small.id]
        )
        first = next(
            lease
            for lease in self.db.list_leases(include_released=False)
            if "node-30" in lease.node_ids
        )
        self.mgr.release(first.id, actor="test", reason="free one node")
        self.mgr.fulfill_reservations()
        self.assertEqual(len(self._held(self.db.get_reservation(big.id))), 1)
        self.assertEqual(self._held(self.db.get_reservation(small.id)), [])
        for node_id in ("node-31", "node-32", "node-33", "node-34", "node-35"):
            lease = next(
                row
                for row in self.db.list_leases(include_released=False)
                if node_id in row.node_ids
            )
            self.mgr.release(lease.id, actor="test", reason="free one node")
            self.mgr.fulfill_reservations()
        self.assertEqual(len(self._held(self.db.get_reservation(big.id))), 6)
        self.assertEqual(self._held(self.db.get_reservation(small.id)), [])
        last = next(
            row for row in self.db.list_leases(include_released=False) if "node-36" in row.node_ids
        )
        self.mgr.release(last.id, actor="test", reason="free one node")
        self.mgr.fulfill_reservations()
        self.assertEqual(len(self._held(self.db.get_reservation(small.id))), 1)

    def test_equal_size_reservations_go_strictly_by_age(self) -> None:
        for node_id in self.fleet.node_ids:
            self._hold(node_id)
        older = self.mgr.reserve(holder="older", ttl_s=600.0, node_cost=3)
        newer = self.mgr.reserve(holder="newer", ttl_s=600.0, node_cost=3)
        self.assertEqual(
            [row.id for row in self.mgr.pending_reservations()], [older.id, newer.id]
        )
        for node_id in ("node-30", "node-31", "node-32"):
            lease = next(
                row for row in self.db.list_leases(include_released=False) if node_id in row.node_ids
            )
            self.mgr.release(lease.id, actor="test", reason="free one node")
        self.mgr.fulfill_reservations()
        self.assertEqual(len(self._held(self.db.get_reservation(older.id))), 3)
        self.assertEqual(self._held(self.db.get_reservation(newer.id)), [])

    def test_reservation_never_preempts_a_live_lease(self) -> None:
        for node_id in self.fleet.node_ids:
            lease = self._hold(node_id)
            if node_id == "node-30":
                self.mgr.record_launch(
                    lease.id, {"sparkrun_task_id": "live"}, actor="executor"
                )
        reservation = self.mgr.reserve(holder="alice", ttl_s=600.0, node_cost=2)
        self.assertEqual(self._held(reservation), [])
        live = next(
            row for row in self.db.list_leases(include_released=False) if "node-30" in row.node_ids
        )
        self.assertFalse(live.released_at)
        self.assertEqual(live.node_ids, ("node-30",))

    def test_expiry_releases_a_pending_hold_with_one_log_line(self) -> None:
        for node_id in self.fleet.node_ids:
            self._hold(node_id)
        reservation = self.mgr.reserve(holder="alice", ttl_s=60.0, node_cost=2)
        with self.assertLogs("autofactory.leases", level="INFO") as logs:
            expired = self.mgr.expire_reservations(now=self.clock.time() + 61.0)
        self.assertEqual(expired, [reservation.id])
        self.assertTrue(self.db.get_reservation(reservation.id).released_at)
        self.assertEqual(len(logs.records), 1)
        self.assertIn(reservation.id, logs.records[0].getMessage())

    def test_expiry_releases_an_unlaunched_lease(self) -> None:
        reservation = self.mgr.reserve(holder="alice", ttl_s=60.0, node_cost=1)
        lease_id = reservation.lease_ids[0]
        self.mgr.expire_reservations(now=self.clock.time() + 61.0)
        self.assertTrue(self.db.get_lease(lease_id).released_at)

    def test_expiry_keeps_a_boot_held_lease(self) -> None:
        reservation = self.mgr.reserve(holder="alice", ttl_s=60.0, node_cost=1)
        lease_id = reservation.lease_ids[0]
        self.mgr.record_launch(
            lease_id, {"sparkrun_task_id": "live"}, actor="executor"
        )
        with self.assertLogs("autofactory.leases", level="INFO") as logs:
            self.mgr.expire_reservations(now=self.clock.time() + 61.0)
        self.assertFalse(self.db.get_lease(lease_id).released_at)
        self.assertTrue(self.db.get_reservation(reservation.id).released_at)
        self.assertIn("kept 1 boot-held", logs.records[0].getMessage())

    def test_two_pending_reservations_progress_without_deadlock(self) -> None:
        target_first = ["node-30", "node-31", "node-32"]
        target_second = ["node-33", "node-34", "node-35"]
        held = {
            node_id: self._hold(node_id)
            for node_id in target_first + target_second
        }
        first = self.mgr.reserve(target_first, holder="first", ttl_s=600.0)
        second = self.mgr.reserve(target_second, holder="second", ttl_s=600.0)
        self.assertEqual(self._held(first), [])
        self.assertEqual(self._held(second), [])
        for index, node_id in enumerate(target_first):
            self.mgr.release(held[node_id].id, actor="test", reason="free")
            self.mgr.fulfill_reservations()
            self.assertEqual(
                len(self._held(self.db.get_reservation(first.id))), index + 1
            )
        self.assertEqual(self._held(self.db.get_reservation(second.id)), [])
        for node_id in target_second:
            self.mgr.release(held[node_id].id, actor="test", reason="free")
            self.mgr.fulfill_reservations()
        self.assertEqual(len(self._held(self.db.get_reservation(first.id))), 3)
        self.assertEqual(len(self._held(self.db.get_reservation(second.id))), 3)
        self.assertFalse(self.db.get_reservation(first.id).released_at)
        self.assertFalse(self.db.get_reservation(second.id).released_at)

    def test_a_risky_reservation_does_not_claim_the_protected_head_node(self) -> None:
        fleet = make_test_fleet_config()
        db = FactoryDB(":memory:")
        db.initialize()
        db.sync_nodes_from_fleet(fleet)
        mgr = LeaseManager(db, fleet, clock=self.clock.time)
        try:
            for node_id in ("node-31", "node-32", "node-33", "node-34"):
                mgr.acquire_nodes(
                    [node_id],
                    holder="other",
                    purpose=LeasePurpose.MANUAL,
                    ttl_s=6000.0,
                )
            reservation = mgr.reserve(holder="alice", ttl_s=600.0, node_cost=6)
            held = [
                nid
                for lease_id in reservation.lease_ids
                for nid in (db.get_lease(lease_id).node_ids if db.get_lease(lease_id) else ())
            ]
            self.assertEqual(held, ["node-35"])
            # node-30 is free and the risky reservation cannot use it: a safe
            # one-node shape may still take it.
            lease = mgr.acquire_for_shape(
                1, holder="safe", purpose=LeasePurpose.BENCHMARK, ttl_s=60.0
            )
            self.assertEqual(lease.node_ids, ("node-30",))
        finally:
            db.close()

    def test_the_reservations_table_and_schema_row_exist(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 20)
        row = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 18"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "add the fleet reservations table")
        columns = {
            str(r["name"])
            for r in self.db._conn().execute("PRAGMA table_info(reservations)")
        }
        self.assertIn("holder_item_id", columns)

    def _item(
        self,
        title: str,
        *,
        track: Track = Track.SUPPORT,
        stage: Stage = Stage.VERIFYING,
        node_cost: int = 1,
        estimate_h: float = 1.0,
    ):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=track,
            stage=stage,
            node_cost=node_cost,
            estimate_h=estimate_h,
        )

    def test_holder_reservation_refuses_other_items_and_names_the_owner(self) -> None:
        owner = self._item("exclusive boot", node_cost=2)
        other = self._item("production", track=Track.PRODUCTION, stage=Stage.PERFORMANCE_ASSESSMENT)
        reservation = self.mgr.reserve(
            ("node-30", "node-31"),
            holder=f"item:{owner.id}",
            ttl_s=600.0,
            purpose=LeasePurpose.BENCHMARK,
            item_id=owner.id,
            holder_item_id=owner.id,
        )
        self.assertEqual(sorted(self._held(reservation)), ["node-30", "node-31"])
        with self.assertRaises(ConflictError) as caught:
            self.mgr.acquire_nodes(
                ["node-30"],
                holder="production",
                purpose=LeasePurpose.MANUAL,
                ttl_s=60.0,
                item_id=other.id,
            )
        self.assertIn(owner.id, str(caught.exception))
        with self.assertRaises(ConflictError):
            self.mgr.acquire_for_shape(
                1,
                holder="production",
                purpose=LeasePurpose.BENCHMARK,
                ttl_s=60.0,
                pin_nodes=("node-30",),
                item_id=other.id,
            )

    def test_holder_reservation_admits_the_owner_and_survives_to_the_second_leg(self) -> None:
        owner = self._item("exclusive pair boot", node_cost=2)
        reservation = self.mgr.reserve(
            node_cost=2,
            holder=f"item:{owner.id}",
            ttl_s=600.0,
            purpose=LeasePurpose.BENCHMARK,
            item_id=owner.id,
            holder_item_id=owner.id,
        )
        self.assertEqual(len(self._held(reservation)), 2)
        first = self.mgr.acquire_nodes(
            ["node-30"],
            holder=f"support:{owner.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
            item_id=owner.id,
        )
        self.assertEqual(first.node_ids, ("node-30",))
        self.mgr.release(first.id, actor="test", reason="leg one done")
        # The reservation re-holds what the owner released, then yields it again.
        self.mgr.fulfill_reservations()
        self.assertIn("node-30", self._held(self.db.get_reservation(reservation.id)))
        second = self.mgr.acquire_nodes(
            ["node-30"],
            holder=f"support:{owner.id}",
            purpose=LeasePurpose.BENCHMARK,
            ttl_s=600.0,
            item_id=owner.id,
        )
        self.assertEqual(second.node_ids, ("node-30",))

    def test_holder_reservation_releases_when_its_item_finishes(self) -> None:
        owner = self._item("exclusive boot")
        reservation = self.mgr.reserve(
            node_cost=1,
            holder=f"item:{owner.id}",
            ttl_s=600.0,
            purpose=LeasePurpose.BENCHMARK,
            item_id=owner.id,
            holder_item_id=owner.id,
        )
        held = self._held(reservation)
        self.assertEqual(len(held), 1)
        self.db.update_item(owner.id, spec={"no_pr_reason": "test"}, actor="test")
        self.db.transition_item(
            owner.id,
            to_status=ItemStatus.DONE,
            to_stage=Stage.DONE,
            expected_stage=Stage.VERIFYING,
            actor="test",
        )
        expired = self.mgr.expire_reservations(now=self.clock.time() + 1)
        self.assertIn(reservation.id, expired)
        self.assertTrue(self.db.get_reservation(reservation.id).released_at)
        self.assertEqual(self._held(self.db.get_reservation(reservation.id)), [])
        lease = self.mgr.acquire_nodes(
            held, holder="next", purpose=LeasePurpose.MANUAL, ttl_s=60.0
        )
        self.assertEqual(lease.node_ids, tuple(held))

    def test_holder_reservation_expires_and_frees_its_nodes(self) -> None:
        owner = self._item("exclusive boot")
        reservation = self.mgr.reserve(
            node_cost=1,
            holder=f"item:{owner.id}",
            ttl_s=600.0,
            purpose=LeasePurpose.BENCHMARK,
            item_id=owner.id,
            holder_item_id=owner.id,
        )
        held = self._held(reservation)
        expired = self.mgr.expire_reservations(now=self.clock.time() + 601)
        self.assertIn(reservation.id, expired)
        self.assertEqual(self._held(self.db.get_reservation(reservation.id)), [])
        lease = self.mgr.acquire_nodes(
            held, holder="next", purpose=LeasePurpose.MANUAL, ttl_s=60.0
        )
        self.assertEqual(lease.node_ids, tuple(held))

    def test_priority_expression_never_ranks_a_small_reservation_first(self) -> None:
        stamp = "2026-12-09T00:00:00.000000Z"
        one = Reservation(id="res-one", holder="a", reason="", node_cost=1, requested_at=stamp)
        six = Reservation(
            id="res-six",
            holder="b",
            reason="",
            node_cost=6,
            requested_at="2026-12-09T00:00:01.000000Z",
        )
        self.assertLess(reservation_priority(six), reservation_priority(one))
        self.assertFalse(reservation_priority(one) < reservation_priority(six))
        same_size_older = Reservation(
            id="res-old", holder="c", reason="", node_cost=6, requested_at=stamp
        )
        self.assertLess(reservation_priority(same_size_older), reservation_priority(six))
        tie_a = Reservation(id="res-a", holder="d", reason="", node_cost=6, requested_at=stamp)
        tie_b = Reservation(id="res-b", holder="e", reason="", node_cost=6, requested_at=stamp)
        self.assertLess(reservation_priority(tie_a), reservation_priority(tie_b))


if __name__ == "__main__":
    unittest.main()
