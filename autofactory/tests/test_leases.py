"""Unit tests and negative controls for leases.py (multi-rank leases, fences, .30 waiver, safe reap)."""

from __future__ import annotations

import unittest

from autofactory.db import FactoryDB
from autofactory.fleet import ReapResult
from autofactory.guardrails import CRITICAL_UNITS, GuardrailError
from autofactory.leases import LeaseManager, LeasePolicyError
from autofactory.models import (
    ConflictError,
    FenceAction,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    NotFoundError,
    Stage,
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


if __name__ == "__main__":
    unittest.main()
