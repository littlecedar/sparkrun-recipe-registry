"""Unit tests and negative controls for autofactory.db."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request
from pathlib import Path

from autofactory.config import load_fleet_config
from autofactory.db import (
    GATE_PASS_CACHE_CAP,
    SCHEMA_VERSION,
    FactoryDB,
    _ITEMS_TABLE_DDL,
    parent_run_id,
)
from autofactory.gaps import GapValidationError
from autofactory.models import (
    GapState,
    ConflictError,
    CycleError,
    FenceAction,
    GateStatus,
    GateType,
    GateViolationError,
    InvalidTransitionError,
    ItemKind,
    ItemSource,
    ItemStatus,
    LeasePurpose,
    LicenseStatus,
    NodeRole,
    NotFoundError,
    RunnerKind,
    Stage,
    Track,
    fold_support_title,
)

# RFC 5737 TEST-NET-2 addresses only -- never RFC1918 cluster addresses.
_TEST_FLEET_TOML = """\
[cluster]
name = "WOPR"
ssh_user = "op"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"

[[nodes]]
node_id = "node-31"
host = "198.51.100.31"
role = "worker"

[[nodes]]
node_id = "node-32"
host = "198.51.100.32"
role = "worker"

[[nodes]]
node_id = "node-33"
host = "198.51.100.33"
role = "worker"
"""


class FactoryDBTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state" / "factory.db"
        self.db = FactoryDB(self.db_path)
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def _seed_nodes(self) -> None:
        fleet_path = self.root / "fleet.toml"
        fleet_path.write_text(_TEST_FLEET_TOML, encoding="utf-8")
        fleet = load_fleet_config(fleet_path)
        self.db.sync_nodes_from_fleet(fleet)


class StateStoreTests(FactoryDBTestBase):
    def test_file_backed_database_is_private(self) -> None:
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.db_path.parent.stat().st_mode), 0o700)

    def test_initialize_enables_wal_foreign_keys_and_is_idempotent(self) -> None:
        info = self.db.pragma_info()
        self.assertEqual(info["journal_mode"].lower(), "wal")
        self.assertEqual(info["foreign_keys"], 1)
        self.assertEqual(info["busy_timeout"], 5000)
        self.assertEqual(info["schema_version"], SCHEMA_VERSION)

        # Re-initializing must be a clean no-op.
        self.db.initialize()
        self.assertEqual(self.db.pragma_info()["schema_version"], SCHEMA_VERSION)

    def test_node_cost_domain_covers_one_through_six(self) -> None:
        item = self.db.create_item(
            item_id="three-node",
            kind=ItemKind.MODEL,
            title="Three-node shape",
            node_cost=3,
            tp=3,
        )
        self.assertEqual((item.node_cost, item.tp, item.pp), (3, 3, 1))
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_conn.execute(
                """
                INSERT INTO items (id, kind, title, node_cost, tp, pp, track, stage, status,
                                   created_at, updated_at)
                VALUES ('raw-five', 'model', 'raw five', 5, 5, 1, 'discovery',
                        'intake_new', 'queued',
                        '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')
                """
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

    def test_v2_items_table_migrates_to_widened_node_cost_check(self) -> None:
        item = self.db.create_item(
            item_id="legacy-row",
            kind=ItemKind.MODEL,
            title="Legacy row",
            node_cost=4,
            tp=4,
        )
        self.db.close()
        raw_conn = sqlite3.connect(str(self.db_path))
        raw_conn.execute("PRAGMA writable_schema = ON")
        raw_conn.execute(
            "UPDATE sqlite_master SET sql = replace(sql, "
            "'node_cost BETWEEN 1 AND 6', 'node_cost IN (1,2,4)') "
            "WHERE type = 'table' AND name = 'items'"
        )
        raw_conn.execute("PRAGMA schema_version = 99")
        raw_conn.commit()
        raw_conn.close()

        migrated = FactoryDB(self.db_path)
        migrated.initialize()
        try:
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            self.assertEqual(migrated.get_item(item.id).node_cost, 4)
            widened = migrated.create_item(
                item_id="widened",
                kind=ItemKind.MODEL,
                title="Widened",
                node_cost=3,
                tp=3,
            )
            self.assertEqual(widened.node_cost, 3)
        finally:
            migrated.close()

    def test_v3_items_table_migrates_to_tracked_v4(self) -> None:
        legacy_path = self.root / "legacy-v3" / "factory.db"
        legacy_path.parent.mkdir(parents=True)
        raw = sqlite3.connect(str(legacy_path))
        try:
            raw.executescript(
                """
CREATE TABLE items (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  kind TEXT NOT NULL CHECK(kind IN ('model','runtime','combo','repin','maintenance')),
  title TEXT NOT NULL CHECK(length(trim(title)) > 0),
  model_repo TEXT NOT NULL DEFAULT '',
  model_revision TEXT NOT NULL DEFAULT '',
  runtime_name TEXT NOT NULL DEFAULT '',
  target_lane TEXT NOT NULL DEFAULT '',
  recipe_path TEXT NOT NULL DEFAULT '',
  node_cost INTEGER NOT NULL DEFAULT 1 CHECK(node_cost BETWEEN 1 AND 6),
  tp INTEGER NOT NULL DEFAULT 1 CHECK(tp >= 1),
  pp INTEGER NOT NULL DEFAULT 1 CHECK(pp >= 1),
  memory_risky INTEGER NOT NULL DEFAULT 0 CHECK(memory_risky IN (0,1)),
  license_status TEXT NOT NULL DEFAULT 'unknown'
    CHECK(license_status IN ('unknown','permissive','gated','non_commercial','restricted')),
  priority_tier INTEGER NOT NULL DEFAULT 10,
  estimate_h REAL NOT NULL DEFAULT 1.0 CHECK(estimate_h > 0),
  stage TEXT NOT NULL CHECK(stage IN (
    'discovery','fit_assessment','pre_production',
    'performance_assessment','inclusion_assessment','done','retired')),
  status TEXT NOT NULL CHECK(status IN (
    'queued','running','awaiting_approval','blocked','parked','done','retired')),
  retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
  last_error_sig TEXT NOT NULL DEFAULT '',
  next_retry_at REAL NOT NULL DEFAULT 0,
  pr_branch TEXT NOT NULL DEFAULT '',
  pr_url TEXT NOT NULL DEFAULT '',
  spec_json TEXT NOT NULL DEFAULT '{}',
  fit_json TEXT NOT NULL DEFAULT '{}',
  inclusion_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK(tp * pp = node_cost)
);
"""
            )
            raw.execute(
                """
                INSERT INTO items (id, kind, title, stage, status, created_at, updated_at)
                VALUES ('legacy-prod', 'model', 'Legacy production row', 'pre_production',
                        'queued', '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')
                """
            )
            raw.commit()
        finally:
            raw.close()

        migrated = FactoryDB(legacy_path)
        migrated.initialize()
        try:
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            legacy = migrated.get_item("legacy-prod")
            assert legacy is not None
            self.assertEqual(legacy.track, Track.PRODUCTION)
            self.assertEqual(legacy.stage, Stage.PRE_PRODUCTION)
            support = migrated.create_item(
                item_id="support-1",
                kind=ItemKind.MODEL,
                title="Support row",
                track=Track.SUPPORT,
                stage=Stage.RESEARCHING,
            )
            self.assertEqual((support.track, support.stage), (Track.SUPPORT, Stage.RESEARCHING))
        finally:
            migrated.close()

    def test_support_track_lifecycle_transitions(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Support research", track=Track.SUPPORT
        )
        self.assertEqual(
            (item.track, item.stage, item.status),
            (Track.SUPPORT, Stage.BACKLOG, ItemStatus.QUEUED),
        )
        for stage, status in (
            (Stage.RESEARCHING, ItemStatus.QUEUED),
            (Stage.AUTHORING, ItemStatus.QUEUED),
            (Stage.VERIFYING, ItemStatus.QUEUED),
            (Stage.DONE, ItemStatus.DONE),
        ):
            item = self.db.transition_item(
                item.id,
                to_stage=stage,
                to_status=status,
                updates=(
                    {"spec": {"no_pr_reason": "test lifecycle: no PR expected"}}
                    if stage is Stage.DONE
                    else None
                ),
            )
        self.assertEqual((item.stage, item.status), (Stage.DONE, ItemStatus.DONE))

    def test_track_boundaries_reject_cross_track_stages(self) -> None:
        support = self.db.create_item(
            kind=ItemKind.MODEL, title="Support item", track=Track.SUPPORT
        )
        with self.assertRaisesRegex(InvalidTransitionError, "not part of the support track"):
            self.db.transition_item(
                support.id, to_stage=Stage.FIT_ASSESSMENT, to_status=ItemStatus.QUEUED
            )

        production = self.db.create_item(kind=ItemKind.MODEL, title="Production item")
        with self.assertRaisesRegex(InvalidTransitionError, "not part of the production track"):
            self.db.transition_item(
                production.id, to_stage=Stage.RESEARCHING, to_status=ItemStatus.QUEUED
            )

        with self.assertRaisesRegex(InvalidTransitionError, "not part of the support track"):
            self.db.create_item(
                kind=ItemKind.MODEL,
                title="Bad pair",
                track=Track.SUPPORT,
                stage=Stage.FIT_ASSESSMENT,
            )

    def test_reassess_bypasses_gates_but_rejects_invalid_pairs_and_noops(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Gated item", stage=Stage.FIT_ASSESSMENT
        )
        self.db.open_gate(item.id, GateType.SHIP_OR_RETIRE, summary="hold for review")
        with self.assertRaises(GateViolationError):
            self.db.transition_item(
                item.id, to_stage=Stage.PRE_PRODUCTION, to_status=ItemStatus.QUEUED
            )

        before = self.db.get_item(item.id)
        assert before is not None
        moved = self.db.reassess_item(
            item.id,
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
            reason="operator reclassification",
        )
        self.assertEqual(
            (moved.track, moved.stage, moved.status, moved.version),
            (Track.SUPPORT, Stage.AUTHORING, ItemStatus.QUEUED, before.version + 1),
        )
        event = [
            e for e in self.db.list_events(entity_id=item.id)
            if e.event_type == "item.reassessed"
        ][-1]
        self.assertEqual(
            event.payload,
            {
                "from_track": "production",
                "to_track": "support",
                "from_stage": "fit_assessment",
                "to_stage": "authoring",
                "from_status": "awaiting_approval",
                "to_status": "queued",
                "from_source": "operator",
                "to_source": "operator",
                "reason": "operator reclassification",
            },
        )

        with self.assertRaisesRegex(InvalidTransitionError, "not part of the production track"):
            self.db.reassess_item(
                item.id,
                track=Track.PRODUCTION,
                stage=Stage.AUTHORING,
                status=ItemStatus.QUEUED,
            )
        with self.assertRaisesRegex(InvalidTransitionError, "already has track/stage/status"):
            self.db.reassess_item(
                item.id,
                track=Track.SUPPORT,
                stage=Stage.AUTHORING,
                status=ItemStatus.QUEUED,
            )
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.db.update_item(item.id, track=Track.PRODUCTION)

    def test_retired_blocker_no_longer_blocks_downstream(self) -> None:
        blocker = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocker", stage=Stage.FIT_ASSESSMENT
        )
        blocked = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocked", stage=Stage.PERFORMANCE_ASSESSMENT
        )
        self.db.add_dependency(blocker.id, blocked.id)
        self.assertEqual([b.id for b in self.db.get_unresolved_blockers(blocked.id)], [blocker.id])

        self.db.transition_item(
            blocker.id, to_stage=Stage.RETIRED, to_status=ItemStatus.RETIRED
        )
        self.assertEqual(self.db.get_unresolved_blockers(blocked.id), [])

    def test_item_crud_and_full_five_stage_lifecycle(self) -> None:
        item = self.db.create_item(
            item_id="qwen4-probe",
            kind=ItemKind.MODEL,
            title="Probe Qwen4 NVFP4",
            model_repo="org/qwen4-nvfp4",
            node_cost=2,
            estimate_h=1.5,
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            spec={"source": "hf-mcp"},
        )
        self.assertEqual(item.tp, 2)
        self.assertEqual(item.pp, 1)
        self.assertEqual(item.version, 1)

        updated = self.db.update_item(
            item.id,
            expected_version=1,
            model_revision="abcdef1234",
            license_status=LicenseStatus.PERMISSIVE,
            fit={"weights_gib": 36.2},
            actor="fit-worker",
        )
        self.assertEqual(updated.version, 2)
        self.assertEqual(updated.license_status, LicenseStatus.PERMISSIVE)
        self.assertEqual(updated.fit["weights_gib"], 36.2)

        # The one declared cross-track edge promotes the card into production.
        cur = self.db.transition_item(
            updated.id,
            to_track=Track.PRODUCTION,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_stage=updated.stage,
            expected_status=updated.status,
            expected_version=updated.version,
            actor="intake",
        )
        self.assertEqual((cur.track, cur.stage), (Track.PRODUCTION, Stage.FIT_ASSESSMENT))

        # Progress through every stage strictly in order.
        progression = [
            (Stage.PRE_PRODUCTION, ItemStatus.QUEUED),
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.RUNNING),
            (Stage.INCLUSION_ASSESSMENT, ItemStatus.QUEUED),
            (Stage.DONE, ItemStatus.DONE),
            # Operator-triggered retest from done -> performance_assessment.
            (Stage.PERFORMANCE_ASSESSMENT, ItemStatus.QUEUED),
        ]
        for next_stage, next_status in progression:
            cur = self.db.transition_item(
                cur.id,
                to_stage=next_stage,
                to_status=next_status,
                expected_stage=cur.stage,
                expected_status=cur.status,
                expected_version=cur.version,
                updates=(
                    {"spec": {"no_pr_reason": "test lifecycle: no PR expected"}}
                    if next_stage is Stage.DONE
                    else None
                ),
                actor="scheduler",
            )
            self.assertEqual(cur.stage, next_stage)
            self.assertEqual(cur.status, next_status)

        events = self.db.list_events(entity_type="item", entity_id=item.id)
        self.assertEqual(events[0].event_type, "item.created")
        self.assertEqual(events[1].event_type, "item.updated")
        self.assertEqual(
            sum(1 for e in events if e.event_type == "item.transitioned"),
            len(progression) + 1,
        )

    def test_dependency_dag_transitive_closure_and_cascade(self) -> None:
        for iid in ("A", "B", "C", "D"):
            self.db.create_item(item_id=iid, kind=ItemKind.COMBO, title=f"Item {iid}")

        # Diamond DAG: A -> B, A -> C, B -> D, C -> D
        self.db.add_dependency("A", "B")
        self.db.add_dependency("A", "C")
        self.db.add_dependency("B", "D")
        self.db.add_dependency("C", "D")

        self.assertEqual(self.db.get_blocked("A"), ["B", "C"])
        self.assertEqual(self.db.get_blockers("D"), ["B", "C"])
        self.assertEqual(self.db.get_transitively_blocked("A"), {"B", "C", "D"})
        self.assertEqual(self.db.get_transitively_blocked("B"), {"D"})
        self.assertEqual(self.db.get_transitively_blocked("D"), set())
        self.assertEqual([i.id for i in self.db.get_unresolved_blockers("D")], ["B", "C"])

        # Removing B cascades its edges cleanly.
        self.assertTrue(self.db.delete_item("B"))
        self.assertEqual(self.db.get_blockers("D"), ["C"])
        self.assertEqual(self.db.get_transitively_blocked("A"), {"C", "D"})

    def test_completed_dependency_remains_visible_without_blocking_downstream(self) -> None:
        census = self.db.create_item(
            item_id="picom-census-snapshot",
            kind=ItemKind.MAINTENANCE,
            title="Completed Picom upstream census snapshot",
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        follow_up = self.db.create_item(
            item_id="picom-census-follow-up",
            kind=ItemKind.MAINTENANCE,
            title="Picom follow-up",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.add_dependency(census.id, follow_up.id)

        self.assertEqual(
            [(dep.blocker_id, dep.blocked_id) for dep in self.db.list_dependencies()],
            [(census.id, follow_up.id)],
        )
        self.assertEqual(self.db.get_blockers(follow_up.id), [census.id])
        self.assertEqual(self.db.get_unresolved_blockers(follow_up.id), [])

    def test_nodes_sync_preserves_probe_state(self) -> None:
        self._seed_nodes()
        probed = self.db.update_node_probe(
            "node-31",
            health="ok",
            mem_avail_pct=84.5,
            beegfs_ok=True,
            running_containers=["sparkrun_abc"],
        )
        self.assertEqual(probed.health, "ok")
        self.assertEqual(probed.mem_avail_pct, 84.5)
        self.assertTrue(probed.beegfs_ok)
        self.assertEqual(probed.running_containers, ("sparkrun_abc",))

        # Re-syncing fleet config must keep live probe fields intact.
        self._seed_nodes()
        after = self.db.get_node("node-31")
        assert after is not None
        self.assertEqual(after.health, "ok")
        self.assertEqual(after.running_containers, ("sparkrun_abc",))

    def test_multi_rank_leases_expiry_and_permanent_fences(self) -> None:
        self._seed_nodes()
        item = self.db.create_item(
            item_id="arm-tp2", kind=ItemKind.COMBO, title="TP2 benchmark", node_cost=2
        )

        lease = self.db.create_lease(
            lease_id="lease-1",
            item_id=item.id,
            holder="worker-1",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-31", "node-32"],
            expires_at=1000.0,
            now=500.0,
        )
        self.assertEqual(lease.node_ids, ("node-31", "node-32"))
        self.assertTrue(lease.is_active(900.0))

        renewed = self.db.renew_lease(
            lease.id, new_expires_at=1500.0, expected_holder="worker-1", now=900.0
        )
        self.assertEqual(renewed.expires_at, 1500.0)

        fence = self.db.create_lease(
            lease_id="fence-prod",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-30"],
            permanent=True,
            workload="production-autoresearch",
            reason="Protected production service",
            now=900.0,
        )
        self.assertTrue(fence.permanent)
        self.assertIsNone(fence.expires_at)

        # Expiring leases at t=2000 expires lease-1 but NEVER touches fence-prod.
        expired = self.db.expire_leases(now=2000.0)
        self.assertEqual([l.id for l in expired], ["lease-1"])
        active = self.db.list_active_leases(now=2000.0)
        self.assertEqual([l.id for l in active], ["fence-prod"])

        # Forced unfence appends audit record.
        released = self.db.release_lease(
            fence.id, actor="operator", reason="Maintenance complete", forced=True
        )
        self.assertTrue(released.is_released)

        audit = self.db.list_fence_audit_log()
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0].action, FenceAction.FENCE)
        self.assertFalse(audit[0].forced)
        self.assertEqual(audit[1].action, FenceAction.UNFENCE)
        self.assertTrue(audit[1].forced)

    def test_reapable_leases_span_expiry_and_item_state(self) -> None:
        """A hold ends at the earlier of its TTL and its item leaving running."""
        self._seed_nodes()
        item = self.db.create_item(
            item_id="arm-reap", kind=ItemKind.MODEL, title="Arm reap"
        )
        other = self.db.create_item(
            item_id="arm-live", kind=ItemKind.MODEL, title="Arm live"
        )
        self.db.transition_item(
            other.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        expired = self.db.create_lease(
            lease_id="lease-expired",
            item_id=item.id,
            holder="perf",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-31"],
            expires_at=1000.0,
            now=500.0,
        )
        # Item parked while the TTL is still far away: the hold already ended.
        parked = self.db.create_lease(
            lease_id="lease-parked",
            item_id=item.id,
            holder="perf",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-32"],
            expires_at=9000.0,
            now=500.0,
        )
        # The same row for an item still running is a live reservation.
        running = self.db.create_lease(
            lease_id="lease-running",
            item_id=other.id,
            holder="perf",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-30"],
            expires_at=9000.0,
            now=500.0,
        )
        released = self.db.create_lease(
            lease_id="lease-released",
            item_id=item.id,
            holder="perf",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-33"],
            expires_at=9000.0,
            now=500.0,
        )
        self.db.release_lease(released.id, actor="test", reason="done")
        # A manual reservation has no item, so only its TTL ends it.
        manual = self.db.create_lease(
            lease_id="lease-manual",
            holder="t7",
            purpose=LeasePurpose.MANUAL,
            node_ids=["node-33"],
            expires_at=9000.0,
            now=500.0,
        )
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.PARKED,
            expected_status=ItemStatus.QUEUED,
        )

        ids = [l.id for l in self.db.list_reapable_leases(now=2000.0)]
        self.assertEqual(ids, ["lease-expired", "lease-parked"])
        self.assertNotIn(running.id, ids)
        self.assertNotIn(manual.id, ids)
        self.assertNotIn(released.id, ids)
        # Once past its TTL the manual reservation is reapable too.
        self.assertIn(
            manual.id, [l.id for l in self.db.list_reapable_leases(now=10_000.0)]
        )

    def test_stage_runs_and_receipts_roundtrip(self) -> None:
        item = self.db.create_item(item_id="arm-1", kind=ItemKind.MODEL, title="Arm 1")
        run = self.db.create_stage_run(
            run_id="run-1",
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
            log_path="/tmp/run-1.log",
        )
        finished = self.db.finish_stage_run(
            run.id,
            status="succeeded",
            cost_usd=0.0,
            output={"boot_verdict": "healthy"},
        )
        self.assertEqual(finished.status, "succeeded")
        self.assertTrue(bool(finished.finished_at))

        rcpt_unmeasured = self.db.create_receipt(
            receipt_id="rcpt-0",
            item_id=item.id,
            stage_run_id=run.id,
            recipe_path="recipes/explore/arm-1.yaml",
            hosts=["node-31"],
            boot_verdict="dead",
            oom_verdict="earlyoom-terminated",
            measured=False,
            receipt_dir="/tmp/rcpt-0",
        )
        rcpt_measured = self.db.create_receipt(
            receipt_id="rcpt-1",
            item_id=item.id,
            stage_run_id=run.id,
            recipe_path="recipes/explore/arm-1.yaml",
            hosts=["node-31"],
            sparkrun_task_id="abcd_1234",
            image_digest="sha256:deadbeef",
            model_revision="rev123",
            ttr_s=42.5,
            boot_verdict="healthy",
            oom_verdict="clean",
            measured=True,
            throughput={"c1_tg_ts": 55.2},
            quality={"contract": "pass"},
            metrics_status={"scraped": True},
            serve_logs=["node-31.serve.log"],
            receipt_dir="/tmp/rcpt-1",
        )
        self.assertFalse(rcpt_unmeasured.measured)
        self.assertTrue(rcpt_measured.measured)
        self.assertEqual(len(self.db.list_receipts(item_id=item.id)), 2)
        self.assertEqual(
            [r.id for r in self.db.list_receipts(item_id=item.id, measured_only=True)],
            ["rcpt-1"],
        )

    def test_replayed_stage_run_id_is_suffixed_while_active_duplicates_conflict(self) -> None:
        item = self.db.create_item(item_id="arm-replay", kind=ItemKind.MODEL, title="Replay")
        first = self.db.create_stage_run(
            run_id="arm-replay-i1",
            item_id=item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(first.id, status="succeeded")
        second = self.db.create_stage_run(
            run_id="arm-replay-i1",
            item_id=item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.assertEqual(second.id, "arm-replay-i1-2")
        self.assertEqual(self.db.latest_stage_run_id(item.id), second.id)
        self.db.finish_stage_run(second.id, status="paused")
        third = self.db.create_stage_run(
            run_id="arm-replay-i1",
            item_id=item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.assertEqual(third.id, "arm-replay-i1-3")

        self.db.create_stage_run(
            run_id="arm-replay-open",
            item_id=item.id,
            stage=Stage.BACKLOG,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        with self.assertRaises(ConflictError):
            self.db.create_stage_run(
                run_id="arm-replay-open",
                item_id=item.id,
                stage=Stage.BACKLOG,
                attempt=1,
                runner_kind=RunnerKind.OMP,
            )

        other = self.db.create_item(
            item_id="arm-replay-other", kind=ItemKind.MODEL, title="Other replay"
        )
        with self.assertRaises(ConflictError):
            self.db.create_stage_run(
                run_id="arm-replay-i1-2",
                item_id=other.id,
                stage=Stage.BACKLOG,
                attempt=1,
                runner_kind=RunnerKind.OMP,
            )

    def test_a_receipt_records_the_overrides_that_produced_it(self) -> None:
        """The knob belongs to the receipt: otherwise a leg's citation cannot prove it."""
        item = self.db.create_item(item_id="arm-ovr", kind=ItemKind.MODEL, title="Overrides")
        plain = self.db.create_receipt(
            receipt_id="rcpt-plain",
            item_id=item.id,
            recipe_path="recipes/explore/arm.yaml",
            hosts=["node-31"],
            boot_verdict="healthy",
            receipt_dir="/tmp/rcpt-plain",
        )
        self.assertEqual(plain.overrides, ())
        treated = self.db.create_receipt(
            receipt_id="rcpt-trt",
            item_id=item.id,
            recipe_path="recipes/explore/arm.yaml",
            hosts=["node-31"],
            boot_verdict="healthy",
            receipt_dir="/tmp/rcpt-leg-treated",
            overrides=["extra_args=--disable-cuda-graph", "--image ref@sha256:abc"],
        )
        self.assertEqual(
            treated.overrides,
            ("extra_args=--disable-cuda-graph", "--image ref@sha256:abc"),
        )
        self.assertEqual(
            self.db.get_receipt("rcpt-trt").overrides,
            ("extra_args=--disable-cuda-graph", "--image ref@sha256:abc"),
        )
        self.assertEqual(treated.to_dict()["overrides"][0], "extra_args=--disable-cuda-graph")
        columns = {
            str(row["name"]) for row in self.db._conn().execute("PRAGMA table_info(receipts)")
        }
        self.assertIn("overrides_json", columns)
        rows = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 17"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "add receipts.overrides_json for recipe-override legs")

    def test_concurrent_threads_serialize_cas_and_leases_atomically(self) -> None:
        self._seed_nodes()
        item = self.db.create_item(
            item_id="race-item",
            kind=ItemKind.MODEL,
            title="Concurrent CAS test",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

        barrier = threading.Barrier(4)
        cas_wins: list[int] = []
        cas_conflicts: list[int] = []
        lease_wins: list[int] = []
        lease_conflicts: list[int] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                try:
                    self.db.transition_item(
                        item.id,
                        to_status=ItemStatus.RUNNING,
                        expected_status=ItemStatus.QUEUED,
                        expected_version=1,
                        actor=f"worker-{idx}",
                    )
                    with lock:
                        cas_wins.append(idx)
                except ConflictError:
                    with lock:
                        cas_conflicts.append(idx)

                barrier.wait(timeout=5.0)
                try:
                    self.db.create_lease(
                        holder=f"worker-{idx}",
                        purpose=LeasePurpose.BENCHMARK,
                        node_ids=["node-31", "node-32"],
                        expires_at=9_999_999_999.0,
                        now=100.0,
                    )
                    with lock:
                        lease_wins.append(idx)
                except ConflictError:
                    with lock:
                        lease_conflicts.append(idx)
            except Exception as exc:  # pragma: no cover - surfaced by assertion below
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
            self.assertFalse(t.is_alive(), "worker thread timed out")

        self.assertEqual(errors, [])
        self.assertEqual(len(cas_wins), 1, f"expected 1 CAS winner, got {cas_wins}")
        self.assertEqual(len(cas_conflicts), 3)
        self.assertEqual(len(lease_wins), 1, f"expected 1 lease winner, got {lease_wins}")
        self.assertEqual(len(lease_conflicts), 3)


class NegativeControls(FactoryDBTestBase):
    def test_self_dependency_and_direct_cycle_rejected(self) -> None:
        self.db.create_item(item_id="A", kind=ItemKind.MODEL, title="A")
        self.db.create_item(item_id="B", kind=ItemKind.MODEL, title="B")

        with self.assertRaises(CycleError):
            self.db.add_dependency("A", "A")

        self.db.add_dependency("A", "B")
        with self.assertRaises(CycleError):
            self.db.add_dependency("B", "A")
        self.assertEqual(self.db.list_dependencies()[0].blocker_id, "A")
        self.assertEqual(len(self.db.list_dependencies()), 1)

    def test_transitive_cycle_rejected_at_api_and_raw_sql_trigger(self) -> None:
        for iid in ("A", "B", "C", "D"):
            self.db.create_item(item_id=iid, kind=ItemKind.MODEL, title=iid)
        self.db.add_dependency("A", "B")
        self.db.add_dependency("B", "C")
        self.db.add_dependency("C", "D")

        # API cycle check
        with self.assertRaises(CycleError):
            self.db.add_dependency("D", "A")

        # Defense in depth: raw SQL insert bypassing Python API must still fail at SQLite trigger.
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_conn.execute("PRAGMA foreign_keys = ON")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "dependency cycle detected"):
                raw_conn.execute(
                    "INSERT INTO dependencies (blocker_id, blocked_id, created_at) "
                    "VALUES ('D', 'A', '2026-12-03T00:00:00Z')"
                )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                raw_conn.execute(
                    "UPDATE dependencies SET blocked_id = 'A' "
                    "WHERE blocker_id = 'C' AND blocked_id = 'D'"
                )
        finally:
            raw_conn.close()

    def test_transaction_atomicity_rolls_back_all_writes_on_mid_failure(self) -> None:
        with self.assertRaises(CycleError):
            with self.db.transaction():
                a = self.db.create_item(item_id="tx-a", kind=ItemKind.MODEL, title="TX A")
                b = self.db.create_item(item_id="tx-b", kind=ItemKind.MODEL, title="TX B")
                self.db.open_gate(a.id, GateType.SHIP_OR_RETIRE, "Approve fit")
                self.db.add_dependency(a.id, b.id)
                # Forces rollback of the entire multi-step transaction.
                self.db.add_dependency(b.id, a.id)

        self.assertIsNone(self.db.get_item("tx-a"))
        self.assertIsNone(self.db.get_item("tx-b"))
        self.assertEqual(self.db.list_gates(), [])
        self.assertEqual(self.db.list_dependencies(), [])
        self.assertEqual(self.db.list_events(), [])

    def test_cas_rejects_stale_version_stage_and_status(self) -> None:
        item = self.db.create_item(
            item_id="cas-1",
            kind=ItemKind.MODEL,
            title="CAS Item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        v2 = self.db.update_item(item.id, expected_version=1, title="CAS Item v2")
        self.assertEqual(v2.version, 2)

        with self.assertRaises(ConflictError):
            self.db.update_item(item.id, expected_version=1, title="Stale write")

        with self.assertRaises(ConflictError):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.RUNNING,
                expected_version=1,
            )

        with self.assertRaises(ConflictError):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.RUNNING,
                expected_stage=Stage.PRE_PRODUCTION,
            )

        with self.assertRaises(ConflictError):
            self.db.transition_item(
                item.id,
                to_status=ItemStatus.RUNNING,
                expected_status=ItemStatus.PARKED,
            )

        with self.assertRaises(InvalidTransitionError):
            self.db.update_item(item.id, stage=Stage.DONE)

        # Row remains untouched at version 2.
        still = self.db.require_item(item.id)
        self.assertEqual(still.version, 2)
        self.assertEqual(still.title, "CAS Item v2")
        self.assertEqual(still.status, ItemStatus.QUEUED)

    def test_awaiting_approval_requires_a_pending_owner_gate(self) -> None:
        """Support cards wait blocked; production may wait on a delegated gate."""
        no_gate = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support card with no gate",
            track=Track.SUPPORT,
            status=ItemStatus.QUEUED,
        )
        blocked = self.db.transition_item(
            no_gate.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
        )
        self.assertEqual(blocked.status, ItemStatus.BLOCKED)
        reason = [
            event.payload.get("reason", "")
            for event in self.db.list_events(entity_type="item", entity_id=no_gate.id)
            if event.event_type == "item.transitioned"
        ][-1]
        self.assertIn("no actionable pending owner gate", reason)

        deferred = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support card with a deferred technical gate",
            track=Track.SUPPORT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(
            deferred.id,
            GateType.FAILURE_TRIAGE,
            "factory-handled technical card",
            details={"support_class": "technical"},
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="runtime",
        )
        blocked = self.db.transition_item(
            deferred.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
        )
        self.assertEqual(blocked.status, ItemStatus.BLOCKED)

        owner = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support card with a pending owner gate",
            track=Track.SUPPORT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(
            owner.id,
            GateType.LICENSE_UNLOCK,
            "license needs the owner",
            pause_item=False,
            actor="operator",
        )
        awaited = self.db.transition_item(
            owner.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
        )
        self.assertEqual(awaited.status, ItemStatus.AWAITING_APPROVAL)

    def test_production_awaiting_approval_waits_on_a_delegated_support_item(self) -> None:
        """Production work carried by a support item keeps its stage queued, never blocked."""
        delegated = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Production card delegated to a probe",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(
            delegated.id,
            GateType.SHIP_OR_RETIRE,
            "probe delegated to support",
            details={
                "agent_handling": {
                    "state": "active",
                    "support_item_id": "item-support-probe",
                }
            },
            initial_status=GateStatus.DEFERRED,
            pause_item=False,
            actor="operator",
        )
        moved = self.db.transition_item(
            delegated.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
        )
        self.assertEqual((moved.stage, moved.status), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED))
        reason = [
            event.payload.get("reason", "")
            for event in self.db.list_events(entity_type="item", entity_id=delegated.id)
            if event.event_type == "item.transitioned"
        ][-1]
        self.assertIn("waiting on delegated support item item-support-probe", reason)

        pending = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Production card with a pending owner gate",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(
            pending.id,
            GateType.SHIP_OR_RETIRE,
            "owner approves the fit",
            pause_item=False,
            actor="operator",
        )
        awaited = self.db.transition_item(
            pending.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
        )
        self.assertEqual(awaited.status, ItemStatus.AWAITING_APPROVAL)

        ungated = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Production card with no gate",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        with self.assertRaises(GateViolationError):
            self.db.transition_item(
                ungated.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="test"
            )
        self.assertIs(self.db.get_item(ungated.id).status, ItemStatus.QUEUED)

    def test_approving_a_reservation_never_leaves_an_ownerless_approval_wait(self) -> None:
        """A second unresolved gate must not skip the invariant after the decision."""
        from autofactory import gates as gates_mod
        from autofactory import health

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Quartet reservation beside a technical gate",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
        )
        self.db.open_gate(
            item.id,
            GateType.UNKNOWN_EXCEPTION,
            "factory handles the download",
            details={"support_class": "technical"},
            pause_item=False,
            actor="runtime",
        )
        reservation = gates_mod.open_gate(
            self.db,
            item.id,
            GateType.FAILURE_TRIAGE,
            "Reserve 4 nodes",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "May 4 nodes be reserved?",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1, "estimate_h": 2.0},
            },
            actor="support",
        )
        self.assertIs(self.db.require_item(item.id).status, ItemStatus.AWAITING_APPROVAL)

        self.db.resolve_gate(
            reservation.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_status=ItemStatus.QUEUED,
        )

        fresh = self.db.require_item(item.id)
        self.assertEqual((fresh.stage, fresh.status), (Stage.BACKLOG, ItemStatus.QUEUED))
        repaired = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.awaiting_approval_repaired"
        ]
        self.assertEqual(len(repaired), 1)
        self.assertIn("no pending owner gate", repaired[0].payload["reason"])
        self.assertEqual(health.awaiting_without_owner_gate(self.db), [])

    def test_resolving_a_reservation_keeps_a_genuinely_pending_owner_wait(self) -> None:
        from autofactory import gates as gates_mod

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Reservation with a license decision still open",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=4,
            tp=4,
        )
        gates_mod.open_gate(
            self.db,
            item.id,
            GateType.FAILURE_TRIAGE,
            "Reserve 4 nodes",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "May 4 nodes be reserved?",
                "reservation": {"node_cost": 4, "tp": 4, "pp": 1, "estimate_h": 2.0},
            },
            pause_item=False,
            actor="support",
        )
        licence = gates_mod.open_gate(
            self.db,
            item.id,
            GateType.LICENSE_UNLOCK,
            "Accept the license",
            pause_item=False,
            actor="operator",
        )
        awaiting = self.db.transition_item(
            item.id, to_status=ItemStatus.AWAITING_APPROVAL, actor="support"
        )
        self.assertIs(awaiting.status, ItemStatus.AWAITING_APPROVAL)

        reservation = next(
            gate
            for gate in self.db.list_gates(item_id=item.id)
            if gate.gate_type is GateType.FAILURE_TRIAGE
        )
        self.db.resolve_gate(
            reservation.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_status=ItemStatus.QUEUED,
        )

        fresh = self.db.require_item(item.id)
        self.assertIs(fresh.status, ItemStatus.AWAITING_APPROVAL)
        self.assertIs(self.db.get_gate(licence.id).status, GateStatus.PENDING)

    def test_startup_repair_is_idempotent_and_leaves_owner_gates_alone(self) -> None:
        from autofactory import gates as gates_mod

        stranded = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Stranded support wait",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
        )
        genuine = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support wait with a real owner gate",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
        )
        gates_mod.open_gate(
            self.db,
            genuine.id,
            GateType.LICENSE_UNLOCK,
            "Accept the license",
            pause_item=False,
            actor="operator",
        )
        production = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Production wait without a gate",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.AWAITING_APPROVAL,
        )

        repaired = self.db.repair_awaiting_without_owner_gate(actor="director")
        self.assertEqual(
            sorted(row["item_id"] for row in repaired),
            sorted([str(stranded.id), str(production.id)]),
        )
        self.assertEqual(
            (self.db.require_item(stranded.id).stage, self.db.require_item(stranded.id).status),
            (Stage.AUTHORING, ItemStatus.QUEUED),
        )
        self.assertEqual(
            (self.db.require_item(production.id).stage, self.db.require_item(production.id).status),
            (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED),
        )
        self.assertIs(self.db.require_item(genuine.id).status, ItemStatus.AWAITING_APPROVAL)

        self.assertEqual(self.db.repair_awaiting_without_owner_gate(actor="director"), [])
        events = [
            event
            for event in self.db.list_events(entity_type="item", entity_id=stranded.id)
            if event.event_type == "item.awaiting_approval_repaired"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "director")

    def test_opening_a_gate_voids_an_older_pending_gate_on_the_same_stage(self) -> None:
        from autofactory import gates as gates_mod

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="One live question per stage",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
        )
        older = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "factory still retrying",
            details={"stage": "backlog", "support_class": "technical"},
            pause_item=False,
            actor="runtime",
        )
        elsewhere = gates_mod.open_gate(
            self.db,
            item.id,
            GateType.LICENSE_UNLOCK,
            "license for the verifying stage",
            details={"stage": "verifying", "support_class": "owner"},
            pause_item=False,
            actor="operator",
        )
        newer = self.db.open_gate(
            item.id,
            GateType.UNKNOWN_EXCEPTION,
            "a different backlog failure",
            details={"stage": "backlog", "support_class": "technical"},
            pause_item=False,
            actor="runtime",
        )

        voided = self.db.get_gate(older.id)
        self.assertIs(voided.status, GateStatus.REJECTED)
        self.assertTrue(voided.details.get("voided"))
        self.assertEqual(voided.details.get("superseded_by"), newer.id)
        self.assertIn(f"superseded by {newer.id}", voided.decision_note)
        self.assertIs(self.db.get_gate(newer.id).status, GateStatus.PENDING)
        self.assertIs(self.db.get_gate(elsewhere.id).status, GateStatus.PENDING)
        events = [
            event
            for event in self.db.list_events(entity_type="gate", entity_id=older.id)
            if event.event_type == "gate.voided"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["superseded_by"], newer.id)
        self.assertIs(events[0].payload["counted_as_failure"], False)

    def test_dispatch_voids_a_stage_escalation_but_keeps_an_owner_gate(self) -> None:
        from autofactory import gates as gates_mod
        from autofactory import health

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Escalation parking lot",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.BLOCKED,
        )
        escalation = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "authoring failed three ways",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "escalated", "tier": 3},
            },
            pause_item=False,
            actor="support",
        )
        owner = gates_mod.open_gate(
            self.db,
            item.id,
            GateType.LICENSE_UNLOCK,
            "accept the license",
            details={"support_class": "owner", "boundary": "hardware"},
            pause_item=False,
            actor="operator",
        )
        # Stamped after opening: the two are a legacy duplicate pair of one stage.
        self.db.annotate_gate(escalation.id, "stage", "authoring", actor="test")
        self.db.annotate_gate(owner.id, "stage", "authoring", actor="test")
        self.assertEqual(
            [row["item_id"] for row in health.duplicate_pending_gates(self.db)], [item.id]
        )

        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.AUTHORING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            actor="scheduler",
        )

        voided = self.db.get_gate(escalation.id)
        self.assertIs(voided.status, GateStatus.REJECTED)
        self.assertTrue(voided.details.get("voided"))
        self.assertEqual(voided.decision_note, "superseded by dispatch of authoring")
        self.assertIs(self.db.get_gate(owner.id).status, GateStatus.PENDING)
        self.assertIs(self.db.require_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(health.duplicate_pending_gates(self.db), [])

    def test_requeue_voids_a_stage_escalation_idempotently(self) -> None:
        from autofactory import gates as gates_mod

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Requeue clears the escalation",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.BLOCKED,
        )
        escalation = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "authoring failed",
            details={"stage": "authoring", "support_class": "technical"},
            pause_item=False,
            actor="support",
        )

        requeued = self.db.transition_item(
            item.id, to_status=ItemStatus.QUEUED, actor="director"
        )
        self.assertIs(requeued.status, ItemStatus.QUEUED)
        voided = self.db.get_gate(escalation.id)
        self.assertIs(voided.status, GateStatus.REJECTED)
        self.assertEqual(voided.decision_note, "superseded by requeue of authoring")

        self.db.transition_item(item.id, to_status=ItemStatus.QUEUED, actor="director")
        events = [
            event
            for event in self.db.list_events(entity_type="gate", entity_id=escalation.id)
            if event.event_type == "gate.voided"
        ]
        self.assertEqual(len(events), 1)

    def test_supersede_pending_duplicates_is_idempotent_and_health_clears(self) -> None:
        from autofactory import gates as gates_mod
        from autofactory import health

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Legacy duplicate pair",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.BLOCKED,
        )
        older = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "older escalation",
            details={"support_class": "technical"},
            pause_item=False,
            actor="support",
        )
        newer = gates_mod.open_gate(
            self.db,
            item.id,
            GateType.LICENSE_UNLOCK,
            "newer question",
            details={"support_class": "owner"},
            pause_item=False,
            actor="operator",
        )
        self.db.annotate_gate(older.id, "stage", "backlog", actor="test")
        self.db.annotate_gate(newer.id, "stage", "backlog", actor="test")
        single = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Single gate negative control",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
        )
        gates_mod.open_gate(
            self.db,
            single.id,
            GateType.LICENSE_UNLOCK,
            "only one question",
            details={"stage": "backlog", "support_class": "owner"},
            pause_item=False,
            actor="operator",
        )

        listed = health.duplicate_pending_gates(self.db)
        self.assertEqual([row["item_id"] for row in listed], [item.id])
        self.assertEqual(listed[0]["kept_gate_id"], newer.id)
        self.assertEqual(listed[0]["superseded_gate_ids"], [older.id])

        voided = self.db.supersede_pending_duplicates(actor="director")
        self.assertEqual([row["gate_id"] for row in voided], [older.id])
        self.assertEqual(voided[0]["kept_gate_id"], newer.id)
        self.assertEqual(voided[0]["reason"], f"superseded by {newer.id}")
        self.assertIs(self.db.get_gate(older.id).status, GateStatus.REJECTED)
        self.assertIs(self.db.get_gate(newer.id).status, GateStatus.PENDING)
        self.assertEqual(self.db.supersede_pending_duplicates(actor="director"), [])
        self.assertEqual(health.duplicate_pending_gates(self.db), [])

    def test_gate_isolation_prevents_recursive_gates_and_dependency_mixing(self) -> None:
        item = self.db.create_item(
            item_id="item-1",
            kind=ItemKind.MODEL,
            title="Candidate",
            stage=Stage.FIT_ASSESSMENT,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Triaging repeated failure",
            gate_id="gate-1",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "question": "Approve the paid retry?",
            },
        )
        self.assertEqual(gate.status, GateStatus.PENDING)
        # A pending owner gate is the owner's queue on every track.
        self.assertEqual(self.db.require_item(item.id).status, ItemStatus.AWAITING_APPROVAL)

        # Cannot open a gate targeting another gate (prevents ask-permit-park-ask-*).
        with self.assertRaises(GateViolationError):
            self.db.open_gate(gate.id, GateType.FAILURE_TRIAGE, "Gate on a gate")

        # Cannot create an item whose id collides with a gate id, or vice versa.
        with self.assertRaises(GateViolationError):
            self.db.create_item(item_id=gate.id, kind=ItemKind.MAINTENANCE, title="Disguised gate")
        with self.assertRaises(GateViolationError):
            self.db.open_gate(item.id, GateType.SHIP_OR_RETIRE, "Colliding gate id", gate_id=item.id)

        # Cannot add a gate to the dependencies table.
        with self.assertRaises(GateViolationError):
            self.db.add_dependency(gate.id, item.id)

        # Cannot open a duplicate unresolved gate of the same type on the same item.
        with self.assertRaises(ConflictError):
            self.db.open_gate(item.id, GateType.FAILURE_TRIAGE, "Duplicate triage gate")

        # Raw SQL recursive gate insert is rejected by SQLite trigger/FK.
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_conn.execute("PRAGMA foreign_keys = ON")
            with self.assertRaises(sqlite3.IntegrityError):
                raw_conn.execute(
                    """
                    INSERT INTO gates (
                      id, item_id, gate_type, status, summary, requested_at
                    ) VALUES ('gate-2', 'gate-1', 'failure_triage', 'pending', 'Nested', '2026-12-03T00:00:00Z')
                    """
                )
        finally:
            raw_conn.close()

        # Resolving a gate twice is refused by CAS.
        self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator", note="Retry once")
        with self.assertRaises(ConflictError):
            self.db.resolve_gate(gate.id, GateStatus.REJECTED, actor="operator", note="Too late")

    def test_deferred_open_annotation_escalation_and_agent_resolution(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Deferred gate item",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "deferred technical gate",
            details={"question": "why?", "origin": "runtime"},
            initial_status=GateStatus.DEFERRED,
        )
        self.assertEqual(gate.status, GateStatus.DEFERRED)
        self.assertEqual(gate.details["question"], "why?")
        self.assertEqual(self.db.require_item(item.id).status, ItemStatus.BLOCKED)

        other = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Invalid status item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        with self.assertRaises(ValueError):
            self.db.open_gate(
                other.id,
                GateType.SHIP_OR_RETIRE,
                "bad status",
                initial_status=GateStatus.APPROVED,
            )

        for idx in range(7):
            self.db.annotate_gate(
                gate.id, "agent_updates", {"n": idx, "text": "x" * 3000}, actor="agent"
            )
        updated = self.db.annotate_gate(
            gate.id, "agent_handling", {"state": "active", "tier": 2}, actor="agent"
        )
        self.assertEqual(len(updated.details["agent_updates"]), 5)
        self.assertEqual(updated.details["agent_updates"][-1]["n"], 6)
        self.assertEqual(len(updated.details["agent_updates"][-1]["text"]), 2000)
        self.assertEqual(updated.details["agent_handling"]["state"], "active")
        self.assertEqual(updated.details["agent_handling"]["tier"], 2)

        escalated = self.db.escalate_gate(
            gate.id,
            kind="spend",
            question="approve the build?",
            options=["approve", "decline"],
            reason="a paid build is required",
            tiers_tried=[1, 2],
            actor="agent",
        )
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(escalated.details["support_class"], "owner")
        self.assertEqual(escalated.details["boundary"], "spend")
        self.assertTrue(escalated.details["requires_owner_authority"])
        self.assertEqual(escalated.details["agent_handling"]["state"], "escalated")
        self.assertEqual(escalated.details["agent_handling"]["tier"], 3)
        self.assertEqual(escalated.details["agent_options"], ["approve", "decline"])
        events = [
            event
            for event in self.db.list_events(limit=1000)
            if event.event_type == "gate.escalated"
        ]
        self.assertEqual(len(events), 1)

        resolved = self.db.resolve_from_agent(
            gate.id, GateStatus.APPROVED, actor="agent", note="done", outcome="approve"
        )
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        self.assertEqual(resolved.details["agent_outcome"], "approve")
        self.assertEqual(resolved.details["agent_handling"]["state"], "resolved")
        self.assertEqual(self.db.require_item(item.id).status, ItemStatus.QUEUED)

    def test_download_build_escalation_is_technical_not_an_owner_gate(self) -> None:
        """Requirement kinds still derive asset acquisition; a download/build is technical."""
        from autofactory import gates as gates_mod

        requirements = [
            {"kind": "download", "summary": "hf download Org/Model@abc123"},
            {"kind": "build", "summary": "build and push ghcr.io/org/image:tag"},
        ]
        # The requirement-driven derivation keeps its intent: not a spend boundary.
        decision = gates_mod.requirement_decision(requirements, requested_kind="spend")
        self.assertIs(decision.gate_type, GateType.ASSET_ACQUISITION)
        self.assertEqual(decision.decision_kind, "build")
        self.assertEqual(decision.boundary, "")
        self.assertFalse(
            gates_mod.escalation_is_owner(requirements, requested_kind="spend")
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Asset escalation",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "deferred technical gate",
            details={"question": "why?", "origin": "runtime"},
            initial_status=GateStatus.DEFERRED,
        )
        self.db.annotate_gate(
            gate.id, "agent_handling", {"state": "active", "tier": 2}, actor="agent"
        )
        with self.assertRaises(ValueError):
            self.db.escalate_gate(
                gate.id,
                kind="spend",
                question="Approve the asset steps",
                options=["approve"],
                reason="a download and a build are required",
                tiers_tried=[1, 2],
                actor="agent",
                extra={"requirements": requirements},
            )
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)
        # Mutation control: with the classifier forced open, the same escalation
        # writes an owner-pending row, proving the classifier is the guard.
        with mock.patch.object(gates_mod, "escalation_is_owner", return_value=True):
            escalated = self.db.escalate_gate(
                gate.id,
                kind="spend",
                question="Approve the asset steps",
                options=["approve"],
                reason="a download and a build are required",
                actor="agent",
                extra={"requirements": requirements},
            )
        self.assertIs(escalated.status, GateStatus.PENDING)

    def test_defer_gate_is_one_way_and_marks_the_gate_technical(self) -> None:
        pending = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Backfill target",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        backfill = self.db.open_gate(
            pending.id, GateType.ASSET_ACQUISITION, "legacy pending"
        )
        deferred = self.db.defer_gate(
            backfill.id,
            actor="startup",
            details={"support_class": "technical"},
            event_payload={"class": "technical"},
        )
        self.assertEqual(deferred.status, GateStatus.DEFERRED)
        self.assertEqual(deferred.details["support_class"], "technical")
        with self.assertRaises(ConflictError):
            self.db.defer_gate(backfill.id, actor="startup")

    def test_approved_failure_triage_returns_a_perf_item_to_preproduction(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Perf re-author",
            model_repo="org/model",
            model_revision="d" * 40,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "performance assessment failed",
            details={"origin": "runtime", "support_class": "technical"},
            initial_status=GateStatus.DEFERRED,
        )
        self.assertEqual(self.db.require_item(item.id).status, ItemStatus.BLOCKED)
        resolved = self.db.resolve_from_agent(
            gate.id, GateStatus.APPROVED, actor="support", note="re-author and verify"
        )
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        after = self.db.require_item(item.id)
        self.assertEqual(after.stage, Stage.PRE_PRODUCTION)
        self.assertEqual(after.status, ItemStatus.QUEUED)

    def test_approved_failure_triage_elsewhere_keeps_the_stage(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Fit re-author",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "fit assessment failed",
            details={"origin": "runtime", "support_class": "technical"},
            initial_status=GateStatus.DEFERRED,
        )
        self.db.resolve_from_agent(gate.id, GateStatus.APPROVED, actor="support", note="retry")
        after = self.db.require_item(item.id)
        self.assertEqual(after.stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(after.status, ItemStatus.QUEUED)

    def test_unresolved_pending_or_deferred_gate_blocks_item_progress(self) -> None:
        item = self.db.create_item(
            item_id="gated-item",
            kind=ItemKind.MODEL,
            title="Gated model",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(item.id, GateType.SHIP_OR_RETIRE, "Approve pre-production")

        # Pending gate blocks advancing or resuming.
        with self.assertRaises(GateViolationError):
            self.db.transition_item(
                item.id, to_stage=Stage.PRE_PRODUCTION, to_status=ItemStatus.QUEUED
            )
        with self.assertRaises(GateViolationError):
            self.db.transition_item(item.id, to_status=ItemStatus.RUNNING)

        # Deferred gate STILL blocks advancing or resuming.
        self.db.resolve_gate(gate.id, GateStatus.DEFERRED, actor="operator", note="Later")
        with self.assertRaises(GateViolationError):
            self.db.transition_item(
                item.id, to_stage=Stage.PRE_PRODUCTION, to_status=ItemStatus.QUEUED
            )

        # Approving the gate atomically unlocks transition to pre_production/queued.
        resolved = self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="operator",
            note="Proceed",
            next_item_stage=Stage.PRE_PRODUCTION,
            next_item_status=ItemStatus.QUEUED,
        )
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        after = self.db.require_item(item.id)
        self.assertEqual(after.stage, Stage.PRE_PRODUCTION)
        self.assertEqual(after.status, ItemStatus.QUEUED)

    def test_open_gate_attaches_model_identity(self) -> None:
        item = self.db.create_item(
            item_id="gate-identity-item",
            kind=ItemKind.MODEL,
            title="Gated Identity",
            model_repo="org/licensed",
            model_revision="b" * 40,
            license_status=LicenseStatus.GATED,
            spec={
                "source_urls": [
                    "https://example.com/model",
                    "ftp://example.com/model",
                    "https://example.com/model",
                    "https://huggingface.co/org/licensed",
                ]
            },
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.LICENSE_UNLOCK,
            "License",
            details={"license_name": "custom-gated"},
        )
        self.assertEqual(gate.details["model_title"], "Gated Identity")
        self.assertEqual(gate.details["model_repo"], "org/licensed")
        self.assertEqual(gate.details["model_revision"], "b" * 40)
        self.assertEqual(gate.details["license_status"], "gated")
        self.assertEqual(
            gate.details["source_urls"],
            ["https://example.com/model", "https://huggingface.co/org/licensed"],
        )
        self.assertEqual(
            gate.details["model_card_url"], "https://huggingface.co/org/licensed"
        )
        self.assertEqual(gate.details["license_name"], "custom-gated")

        repo_less = self.db.create_item(
            item_id="gate-identity-empty",
            kind=ItemKind.MODEL,
            title="No Repo",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        empty_gate = self.db.open_gate(repo_less.id, GateType.LICENSE_UNLOCK, "License")
        self.assertEqual(empty_gate.details["model_repo"], "")
        self.assertEqual(empty_gate.details["model_card_url"], "")
        self.assertEqual(empty_gate.details["source_urls"], [])

    def test_two_pending_gates_resolve_without_deadlock(self) -> None:
        item = self.db.create_item(
            item_id="two-gate-item",
            kind=ItemKind.MODEL,
            title="Two gates",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        lic = self.db.open_gate(item.id, GateType.LICENSE_UNLOCK, "License", gate_id="gate-lic")
        fit = self.db.open_gate(item.id, GateType.SHIP_OR_RETIRE, "Fit", gate_id="gate-fit")

        # Approving one of two gates resolves it but leaves the item parked.
        resolved = self.db.resolve_gate(
            lic.id,
            GateStatus.APPROVED,
            actor="operator",
            note="Licensed",
            next_item_stage=Stage.PRE_PRODUCTION,
            next_item_status=ItemStatus.QUEUED,
        )
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        parked = self.db.require_item(item.id)
        self.assertEqual(parked.stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(parked.status, ItemStatus.AWAITING_APPROVAL)
        remaining = self.db.get_gate(fit.id)
        assert remaining is not None
        self.assertEqual(remaining.status, GateStatus.PENDING)

        # Approving the last gate advances per the requested transition.
        self.db.resolve_gate(
            fit.id,
            GateStatus.APPROVED,
            actor="operator",
            note="Fit approved",
            next_item_stage=Stage.PRE_PRODUCTION,
            next_item_status=ItemStatus.QUEUED,
        )
        after = self.db.require_item(item.id)
        self.assertEqual(after.stage, Stage.PRE_PRODUCTION)
        self.assertEqual(after.status, ItemStatus.QUEUED)

    def test_illegal_stage_skip_and_terminal_mismatch_rejected(self) -> None:
        item = self.db.create_item(
            item_id="skip-1",
            kind=ItemKind.MODEL,
            title="Skip test",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
        )
        with self.assertRaises(InvalidTransitionError):
            self.db.transition_item(
                item.id, to_stage=Stage.PERFORMANCE_ASSESSMENT, to_status=ItemStatus.QUEUED
            )
        with self.assertRaises(InvalidTransitionError):
            self.db.transition_item(item.id, to_stage=Stage.RETIRED, to_status=ItemStatus.QUEUED)

        retired = self.db.transition_item(
            item.id, to_stage=Stage.RETIRED, to_status=ItemStatus.RETIRED
        )
        with self.assertRaises(InvalidTransitionError):
            self.db.transition_item(
                retired.id, to_stage=Stage.DISCOVERY, to_status=ItemStatus.QUEUED
            )

    def test_overlapping_lease_expired_unreaped_and_production_fence_protection(self) -> None:
        self._seed_nodes()
        # Acquire expired-but-unreaped lease on node-31.
        self.db.create_lease(
            lease_id="stale-1",
            holder="dead-worker",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-31"],
            expires_at=500.0,
            now=100.0,
        )
        # Fail closed: even at t=600, node-31 cannot be leased until stale-1 is reaped/expired.
        with self.assertRaisesRegex(ConflictError, "expired-unreaped"):
            self.db.create_lease(
                holder="worker-2",
                purpose=LeasePurpose.BENCHMARK,
                node_ids=["node-31", "node-32"],
                expires_at=1200.0,
                now=600.0,
            )
        # Verify atomic failure did NOT grab node-32 either.
        self.assertEqual(len(self.db.list_leases(include_released=False)), 1)
        self.assertEqual(
            [l.id for l in self.db.list_expired_unreleased_leases(now=600.0)], ["stale-1"]
        )

        # A fence with a booked gap window; non-forced removal must fail.
        fence = self.db.create_lease(
            lease_id="prod-fence",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-30"],
            permanent=True,
            workload="production-gateway",
            workload_spec={
                "kind": "container",
                "name": "gateway",
                "stop": "docker stop gateway",
                "gone_check": "docker ps -q -f name=gateway",
                "start": "docker start gateway",
                "healthy_check": "curl -fsS http://127.0.0.1:8000/healthz",
            },
            reason="Serving live traffic",
            now=600.0,
        )
        self.db.create_gap(
            fence_lease_id=fence.id,
            start_at=4102444800.0,
            end_at=4102448400.0,
            reason="nightly window",
            creator="operator",
        )
        with self.assertRaisesRegex(ConflictError, "already held by fence"):
            self.db.create_lease(
                holder="worker-3",
                purpose=LeasePurpose.MANUAL,
                node_ids=["node-30"],
                expires_at=1200.0,
                now=600.0,
            )
        with self.assertRaisesRegex(ConflictError, "--force"):
            self.db.release_lease(
                fence.id, actor="operator", reason="Accidental unfence", forced=False
            )
        self.assertEqual(len(self.db.list_fence_audit_log()), 1)

        # Unknown node lease refused.
        with self.assertRaises(NotFoundError):
            self.db.create_lease(
                holder="worker-3",
                purpose=LeasePurpose.MANUAL,
                node_ids=["node-99"],
                expires_at=1200.0,
                now=600.0,
            )

    def test_a_legacy_fence_audit_log_migrates_to_edit_rows(self) -> None:
        legacy_path = self.root / "legacy-audit" / "factory.db"
        legacy_path.parent.mkdir(parents=True)
        raw = sqlite3.connect(str(legacy_path))
        try:
            raw.executescript(
                """
CREATE TABLE fence_audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  action TEXT NOT NULL CHECK(action IN ('fence','unfence')),
  actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
  node_ids_json TEXT NOT NULL,
  workload TEXT NOT NULL,
  reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
  forced INTEGER NOT NULL DEFAULT 0 CHECK(forced IN (0,1))
);
INSERT INTO fence_audit_log
  (id, ts, action, actor, node_ids_json, workload, reason, forced)
VALUES (1, '2026-12-01T00:00:00Z', 'fence', 'operator', '["node-30"]',
        'production', 'old fence', 0);
"""
            )
            raw.commit()
        finally:
            raw.close()

        migrated = FactoryDB(legacy_path)
        migrated.initialize()
        try:
            entries = migrated.list_fence_audit_log()
            self.assertEqual([entry.action.value for entry in entries], ["fence"])
            self.assertEqual(entries[0].lease_id, "")
            self.assertEqual(entries[0].detail, {})
            # The widened CHECK admits the edit action the rebuild introduced.
            migrated._conn().execute(
                "INSERT INTO fence_audit_log "
                "(ts, action, actor, node_ids_json, workload, reason, forced, lease_id) "
                "VALUES ('2026-12-12T00:00:00Z', 'edit', 'operator', '[]', "
                "'production', 'amend', 0, 'fence-1')"
            )
        finally:
            migrated.close()
        raw = sqlite3.connect(str(legacy_path))
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw.execute("UPDATE fence_audit_log SET reason = 'rewritten'")
        finally:
            raw.close()

    def test_append_only_triggers_block_audit_tampering(self) -> None:
        self._seed_nodes()
        self.db.create_lease(
            lease_id="fence-1",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-30"],
            permanent=True,
            workload="production",
            reason="Do not touch",
            now=100.0,
        )

        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw_conn.execute("UPDATE fence_audit_log SET reason = 'rewritten'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw_conn.execute("DELETE FROM fence_audit_log")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw_conn.execute("UPDATE events SET actor = 'spoofed'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw_conn.execute("DELETE FROM events")
        finally:
            raw_conn.close()

    def test_invalid_rank_shape_and_lease_invariants_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.db.create_item(
                item_id="bad-shape",
                kind=ItemKind.MODEL,
                title="Bad shape",
                node_cost=4,
                tp=1,
                pp=1,
            )
        with self.assertRaises(ValueError):
            self.db.create_item(
                item_id="bad-cost",
                kind=ItemKind.MODEL,
                title="Bad cost",
                node_cost=7,
            )

        self._seed_nodes()
        with self.assertRaises(ValueError):
            self.db.create_lease(
                holder="op",
                purpose=LeasePurpose.BENCHMARK,
                node_ids=["node-31"],
                permanent=False,
                expires_at=None,
            )

        # Raw SQL CHECK constraint verification.
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                raw_conn.execute(
                    """
                    INSERT INTO leases (
                      id, holder, purpose, node_ids_json, permanent, acquired_at, expires_at
                    ) VALUES ('bad-raw', 'op', 'benchmark', '["node-31"]', 0, '2026-12-03T00:00:00Z', NULL)
                    """
                )
        finally:
            raw_conn.close()


_V4_ITEMS_DDL = """
CREATE TABLE items (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  track TEXT NOT NULL DEFAULT 'production' CHECK(track IN ('production','support')),
  kind TEXT NOT NULL CHECK(kind IN ('model','runtime','combo','repin','maintenance')),
  title TEXT NOT NULL CHECK(length(trim(title)) > 0),
  model_repo TEXT NOT NULL DEFAULT '',
  model_revision TEXT NOT NULL DEFAULT '',
  runtime_name TEXT NOT NULL DEFAULT '',
  target_lane TEXT NOT NULL DEFAULT '',
  recipe_path TEXT NOT NULL DEFAULT '',
  node_cost INTEGER NOT NULL DEFAULT 1 CHECK(node_cost BETWEEN 1 AND 6),
  tp INTEGER NOT NULL DEFAULT 1 CHECK(tp >= 1),
  pp INTEGER NOT NULL DEFAULT 1 CHECK(pp >= 1),
  memory_risky INTEGER NOT NULL DEFAULT 0 CHECK(memory_risky IN (0,1)),
  license_status TEXT NOT NULL DEFAULT 'unknown'
    CHECK(license_status IN ('unknown','permissive','gated','non_commercial','restricted')),
  priority_tier INTEGER NOT NULL DEFAULT 10,
  estimate_h REAL NOT NULL DEFAULT 1.0 CHECK(estimate_h > 0),
  stage TEXT NOT NULL CHECK(stage IN (
    'discovery','fit_assessment','pre_production',
    'performance_assessment','inclusion_assessment',
    'backlog','researching','authoring','verifying','done','retired')),
  status TEXT NOT NULL CHECK(status IN (
    'queued','running','awaiting_approval','blocked','parked','done','retired')),
  retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
  last_error_sig TEXT NOT NULL DEFAULT '',
  next_retry_at REAL NOT NULL DEFAULT 0,
  pr_branch TEXT NOT NULL DEFAULT '',
  pr_url TEXT NOT NULL DEFAULT '',
  spec_json TEXT NOT NULL DEFAULT '{}',
  fit_json TEXT NOT NULL DEFAULT '{}',
  inclusion_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  CHECK(tp * pp = node_cost),
  CHECK (
    (track = 'production' AND stage IN (
      'discovery','fit_assessment','pre_production','performance_assessment',
      'inclusion_assessment','done','retired'))
    OR
    (track = 'support' AND stage IN (
      'backlog','researching','authoring','verifying','done','retired'))
  )
)
"""


class TerminalItemGateSweepTests(FactoryDBTestBase):
    def test_gate_left_on_a_terminal_item_is_voided_once(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Legacy retired card",
            stage=Stage.RETIRED,
            status=ItemStatus.RETIRED,
        )
        # A row retired before the void contract existed: inserted raw so the
        # retirement path cannot clean it up first.
        raw = sqlite3.connect(str(self.db_path))
        try:
            raw.execute(
                """
                INSERT INTO gates (id, item_id, gate_type, status, summary, requested_at)
                VALUES ('gate-legacy', ?, 'failure_triage', 'pending', 'stale', '2026-12-08T00:00:00Z')
                """,
                (item.id,),
            )
            raw.commit()
        finally:
            raw.close()
        voided = self.db.void_gates_on_terminal_items(actor="startup")
        self.assertEqual(
            [row["gate_id"] for row in voided], ["gate-legacy"]
        )
        self.assertEqual(
            self.db.get_gate("gate-legacy").status, GateStatus.REJECTED
        )
        self.assertEqual(self.db.void_gates_on_terminal_items(actor="startup"), [])

    def test_live_item_gate_is_left_pending(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Live card",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )
        self.db.open_gate(
            item.id, GateType.FAILURE_TRIAGE, "live", details={"support_class": "technical"}
        )
        self.assertEqual(self.db.void_gates_on_terminal_items(actor="startup"), [])
        self.assertEqual(len(self.db.list_gates(status=GateStatus.PENDING)), 1)


class SourceAndShippedTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db_path = Path(self._td.name) / "factory.db"
        self.db = FactoryDB(self.db_path)
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_v4_database_migrates_source_and_backfills_shipped_at(self) -> None:
        path = Path(self._td.name) / "v4.db"
        raw = sqlite3.connect(str(path))
        try:
            raw.execute(_V4_ITEMS_DDL)
            raw.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, created_at, updated_at) "
                "VALUES ('active', 'production', 'model', 'Active', 'fit_assessment', 'queued', "
                "'2026-12-01T00:00:00.000000Z', '2026-12-01T00:00:00.000000Z')"
            )
            raw.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, created_at, updated_at) "
                "VALUES ('shipped', 'support', 'model', 'Shipped', 'done', 'done', "
                "'2026-12-02T00:00:00.000000Z', '2026-12-02T03:00:00.000000Z')"
            )
            raw.commit()
        finally:
            raw.close()

        migrated = FactoryDB(path)
        migrated.initialize()
        try:
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            active = migrated.get_item("active")
            shipped = migrated.get_item("shipped")
            assert active is not None and shipped is not None
            self.assertIs(active.source, ItemSource.OPERATOR)
            self.assertEqual(active.shipped_at, "")
            self.assertIs(shipped.source, ItemSource.OPERATOR)
            self.assertEqual(shipped.shipped_at, "2026-12-02T03:00:00.000000Z")
        finally:
            migrated.close()

    def test_done_requires_a_pr_or_a_recorded_reason(self) -> None:
        def ready_item(title: str):
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title=title,
                track=Track.SUPPORT,
                stage=Stage.VERIFYING,
                status=ItemStatus.QUEUED,
            )
            return self.db.transition_item(
                item.id,
                to_stage=Stage.VERIFYING,
                to_status=ItemStatus.RUNNING,
                expected_stage=Stage.VERIFYING,
                expected_status=ItemStatus.QUEUED,
            )

        blank = ready_item("No PR and no reason")
        with self.assertRaisesRegex(InvalidTransitionError, "no_pr_reason"):
            self.db.transition_item(blank.id, to_stage=Stage.DONE, to_status=ItemStatus.DONE)
        self.assertIs(self.db.get_item(blank.id).stage, Stage.VERIFYING)

        reasoned = ready_item("Measurement only")
        done = self.db.transition_item(
            reasoned.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            updates={"spec": {"no_pr_reason": "measurement-only: receipt rcpt-test"}},
        )
        self.assertEqual(done.spec["no_pr_reason"], "measurement-only: receipt rcpt-test")

        published = ready_item("Published change")
        done = self.db.transition_item(
            published.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            updates={"pr_url": "https://github.com/example/repo/pull/7"},
        )
        self.assertEqual(done.pr_url, "https://github.com/example/repo/pull/7")

    def test_done_stamps_and_reopen_clears_shipped_at(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Maintenance flow",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
        )
        cur = item
        for stage in (Stage.RESEARCHING, Stage.AUTHORING, Stage.VERIFYING):
            cur = self.db.transition_item(cur.id, to_stage=stage, to_status=ItemStatus.QUEUED)
        done = self.db.transition_item(
            cur.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            updates={"spec": {"no_pr_reason": "test lifecycle: no PR expected"}},
        )
        self.assertTrue(done.shipped_at)
        reopened = self.db.transition_item(
            done.id, to_stage=Stage.VERIFYING, to_status=ItemStatus.QUEUED
        )
        self.assertEqual(reopened.shipped_at, "")
        reshipped = self.db.reassess_item(
            reopened.id, stage=Stage.DONE, status=ItemStatus.DONE, reason="reship"
        )
        self.assertTrue(reshipped.shipped_at)
        reopened_again = self.db.reassess_item(
            reshipped.id, stage=Stage.VERIFYING, status=ItemStatus.QUEUED, reason="reopen"
        )
        self.assertEqual(reopened_again.shipped_at, "")

    def test_source_only_reassess_and_invalid_source(self) -> None:
        item = self.db.create_item(kind=ItemKind.MODEL, title="Source item")
        updated = self.db.reassess_item(item.id, source=ItemSource.MAINTENANCE, reason="operator correction")
        self.assertIs(updated.source, ItemSource.MAINTENANCE)
        self.assertIs(updated.stage, item.stage)
        self.assertIs(updated.status, item.status)
        event = self.db.list_events(entity_type="item", entity_id=item.id)[-1]
        self.assertEqual(event.event_type, "item.reassessed")
        self.assertEqual(event.payload["from_source"], "operator")
        self.assertEqual(event.payload["to_source"], "maintenance")
        with self.assertRaises(ValueError):
            self.db.create_item(kind=ItemKind.MODEL, title="Bad source", source="bogus")
        with self.assertRaises(ValueError):
            self.db.reassess_item(item.id, source="bogus")

    def test_list_shipped_window_and_descending_order(self) -> None:
        ids = []
        for title in ("Shipped Old", "Shipped Mid", "Shipped New"):
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title=title,
                track=Track.SUPPORT,
                stage=Stage.DONE,
                status=ItemStatus.DONE,
            )
            ids.append(item.id)
        now = datetime.now(timezone.utc)
        stamps = [
            (now - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        ]
        raw = sqlite3.connect(str(self.db_path))
        try:
            for item_id, stamp in zip(ids, stamps):
                raw.execute("UPDATE items SET shipped_at = ? WHERE id = ?", (stamp, item_id))
            raw.commit()
        finally:
            raw.close()
        shipped = self.db.list_shipped()
        self.assertEqual([it.id for it in shipped], [ids[2], ids[1]])
        self.assertNotIn(ids[0], [it.id for it in shipped])


# The v32 items/stage_runs shapes: the last schema before migration 33 moved the
# holding stage onto the discovery track.
_V32_ITEMS_DDL = """
CREATE TABLE items (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  track TEXT NOT NULL DEFAULT 'production' CHECK(track IN ('production','support')),
  source TEXT NOT NULL DEFAULT 'operator'
    CHECK(source IN ('discovery','operator','maintenance')),
  kind TEXT NOT NULL CHECK(kind IN ('model','runtime','combo','repin','maintenance','merge_pr')),
  title TEXT NOT NULL CHECK(length(trim(title)) > 0),
  model_repo TEXT NOT NULL DEFAULT '',
  model_revision TEXT NOT NULL DEFAULT '',
  runtime_name TEXT NOT NULL DEFAULT '',
  target_lane TEXT NOT NULL DEFAULT '',
  recipe_path TEXT NOT NULL DEFAULT '',
  node_cost INTEGER NOT NULL DEFAULT 1 CHECK(node_cost BETWEEN 1 AND 6),
  tp INTEGER NOT NULL DEFAULT 1 CHECK(tp >= 1),
  pp INTEGER NOT NULL DEFAULT 1 CHECK(pp >= 1),
  memory_risky INTEGER NOT NULL DEFAULT 0 CHECK(memory_risky IN (0,1)),
  license_status TEXT NOT NULL DEFAULT 'unknown'
    CHECK(license_status IN ('unknown','permissive','gated','non_commercial','restricted')),
  priority_tier INTEGER NOT NULL DEFAULT 10,
  estimate_h REAL NOT NULL DEFAULT 1.0 CHECK(estimate_h > 0),
  stage TEXT NOT NULL CHECK(stage IN (
    'discovery','fit_assessment','pre_production',
    'performance_assessment','inclusion_assessment',
    'backlog','researching','authoring','verifying','done','retired')),
  status TEXT NOT NULL CHECK(status IN (
    'queued','running','troubleshooting','awaiting_approval','blocked','parked','done','retired')),
  retry_count INTEGER NOT NULL DEFAULT 0 CHECK(retry_count >= 0),
  last_error_sig TEXT NOT NULL DEFAULT '',
  next_retry_at REAL NOT NULL DEFAULT 0,
  pr_branch TEXT NOT NULL DEFAULT '',
  pr_url TEXT NOT NULL DEFAULT '',
  spec_json TEXT NOT NULL DEFAULT '{}',
  fit_json TEXT NOT NULL DEFAULT '{}',
  inclusion_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1 CHECK(version >= 1),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  shipped_at TEXT NOT NULL DEFAULT '',
  dismissed_at TEXT NOT NULL DEFAULT '',
  CHECK(tp * pp = node_cost),
  CHECK (
    (track = 'production' AND stage IN (
      'discovery','fit_assessment','pre_production','performance_assessment',
      'inclusion_assessment','done','retired'))
    OR
    (track = 'support' AND stage IN (
      'backlog','researching','authoring','verifying','done','retired'))
  )
)
"""

_V32_STAGE_RUNS_DDL = """
CREATE TABLE stage_runs (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  stage TEXT NOT NULL CHECK(stage IN (
    'discovery','fit_assessment','pre_production',
    'performance_assessment','inclusion_assessment',
    'backlog','researching','authoring','verifying','done','retired','watch')),
  attempt INTEGER NOT NULL CHECK(attempt >= 1),
  runner_kind TEXT NOT NULL CHECK(runner_kind IN ('omp','ssh_exec','git_pr')),
  run_kind TEXT NOT NULL DEFAULT 'stage' CHECK(run_kind IN ('stage','triage','watch')),
  status TEXT NOT NULL CHECK(length(trim(status)) > 0),
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL DEFAULT '',
  cost_usd REAL NOT NULL DEFAULT 0.0 CHECK(cost_usd >= 0.0),
  tokens_in INTEGER NOT NULL DEFAULT 0 CHECK(tokens_in >= 0),
  tokens_out INTEGER NOT NULL DEFAULT 0 CHECK(tokens_out >= 0),
  model TEXT NOT NULL DEFAULT '',
  provider TEXT NOT NULL DEFAULT '',
  output_json TEXT NOT NULL DEFAULT '{}',
  log_path TEXT NOT NULL DEFAULT '',
  error_class TEXT NOT NULL DEFAULT '',
  error_detail TEXT NOT NULL DEFAULT ''
)
"""


class DiscoveryTrackMigrationTests(unittest.TestCase):
    """v33 moves the single discovery holding stage onto the discovery track."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "v32.db"
        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute(_V32_ITEMS_DDL)
            raw.execute(_V32_STAGE_RUNS_DDL)
            raw.executemany(
                "INSERT INTO items (id, kind, title, source, stage, status, spec_json, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, 'discovery', 'queued', ?, "
                "'2026-12-13T00:00:00.000000Z', '2026-12-13T00:00:00.000000Z')",
                [
                    ("disc-model", "model", "Model candidate", "discovery", "{}"),
                    (
                        "disc-repin",
                        "repin",
                        "Re-pin candidate",
                        "operator",
                        json.dumps(
                            {
                                "repin": {
                                    "trigger": {
                                        "kind": "improvement",
                                        "ref": "receipt-1",
                                        "reason": "measured win",
                                    }
                                }
                            }
                        ),
                    ),
                    ("disc-runtime", "runtime", "Runtime candidate", "discovery", "{}"),
                    ("disc-combo", "combo", "Combo candidate", "discovery", "{}"),
                    (
                        "disc-no-trigger-repin",
                        "repin",
                        "Triggerless re-pin",
                        "operator",
                        "{}",
                    ),
                    (
                        "maint-model",
                        "model",
                        "Maintenance model",
                        "maintenance",
                        "{}",
                    ),
                    ("op-model", "model", "Operator model", "operator", "{}"),
                    (
                        "merge-pr",
                        "merge_pr",
                        "Merge job",
                        "maintenance",
                        "{}",
                    ),
                ],
            )
            raw.execute(
                "INSERT INTO items (id, kind, title, stage, status, created_at, updated_at) "
                "VALUES ('prod-fit', 'model', 'Fit card', 'fit_assessment', 'queued', "
                "'2026-12-13T00:00:00.000000Z', '2026-12-13T00:00:00.000000Z')"
            )
            raw.execute(
                "INSERT INTO stage_runs (id, item_id, stage, attempt, runner_kind, status, "
                "started_at) VALUES ('run-legacy', 'disc-model', 'discovery', 1, 'omp', "
                "'succeeded', '2026-12-01T00:00:00.000000Z')"
            )
            raw.commit()
        finally:
            raw.close()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_v33_maps_the_holding_stage_by_kind_and_leaves_other_rows(self) -> None:
        db = FactoryDB(self.path)
        db.initialize()
        try:
            self.assertEqual(db.pragma_info()["schema_version"], SCHEMA_VERSION)
            model = db.get_item("disc-model")
            repin = db.get_item("disc-repin")
            fit = db.get_item("prod-fit")
            runtime = db.get_item("disc-runtime")
            combo = db.get_item("disc-combo")
            self.assertEqual((model.track, model.stage), (Track.DISCOVERY, Stage.INTAKE_NEW))
            self.assertEqual((runtime.track, runtime.stage), (Track.DISCOVERY, Stage.INTAKE_NEW))
            self.assertEqual((combo.track, combo.stage), (Track.DISCOVERY, Stage.INTAKE_NEW))
            self.assertEqual(
                (repin.track, repin.stage), (Track.DISCOVERY, Stage.INTAKE_REPIN)
            )
            self.assertEqual((fit.track, fit.stage), (Track.PRODUCTION, Stage.FIT_ASSESSMENT))
            for item_id in ("maint-model", "op-model", "merge-pr"):
                routed = db.get_item(item_id)
                self.assertEqual(
                    (routed.track, routed.stage, routed.status),
                    (Track.SUPPORT, Stage.BACKLOG, ItemStatus.QUEUED),
                    item_id,
                )
            retired = db.get_item("disc-no-trigger-repin")
            self.assertEqual((retired.stage, retired.status), (Stage.RETIRED, ItemStatus.RETIRED))
            self.assertEqual(db.assert_stage_consumers(), [])
            rows = db._conn().execute(
                "SELECT description FROM schema_migrations WHERE version = 33"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            v36 = db._conn().execute(
                "SELECT description FROM schema_migrations WHERE version = 36"
            ).fetchall()
            self.assertEqual(len(v36), 1)
        finally:
            db.close()

    def test_v33_stage_runs_accept_the_intake_stages_and_keep_history(self) -> None:
        db = FactoryDB(self.path)
        db.initialize()
        try:
            legacy = db.list_stage_runs(item_id="disc-model")
            self.assertEqual([run.stage for run in legacy], [Stage.DISCOVERY])
            new = db.create_stage_run(
                item_id="disc-model",
                stage=Stage.INTAKE_NEW,
                attempt=1,
                runner_kind=RunnerKind.OMP,
            )
            repin = db.create_stage_run(
                item_id="disc-repin",
                stage=Stage.INTAKE_REPIN,
                attempt=1,
                runner_kind=RunnerKind.OMP,
            )
            self.assertEqual((new.stage, repin.stage), (Stage.INTAKE_NEW, Stage.INTAKE_REPIN))
            # scout is run-only: a stage run never records it.
            with self.assertRaises(sqlite3.IntegrityError):
                db._conn().execute(
                    "INSERT INTO stage_runs (id, item_id, stage, attempt, runner_kind, "
                    "status, started_at) VALUES ('run-scout', 'disc-model', 'scout', 1, "
                    "'omp', 'running', '2026-12-13T00:00:00.000000Z')"
                )
        finally:
            db.close()


    def test_removing_a_stage_consumer_makes_startup_refuse(self) -> None:
        from unittest import mock

        from autofactory.models import STAGE_CONSUMERS

        db = FactoryDB(self.path)
        db.initialize()
        try:
            with mock.patch.dict(STAGE_CONSUMERS, {}, clear=False):
                del STAGE_CONSUMERS[(Track.PRODUCTION, Stage.FIT_ASSESSMENT)]
                rows = db.assert_stage_consumers()
                self.assertEqual(
                    [(r["item_id"], r["stage"], r["kind"], r["source"]) for r in rows],
                    [("prod-fit", "fit_assessment", "model", "operator")],
                )
        finally:
            db.close()


    def test_v36_routes_live_orphans_and_records_old_stage_and_reason(self) -> None:
        db = FactoryDB(self.path)
        db.initialize()
        db.close()
        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute(
                "DELETE FROM schema_migrations WHERE version = 36"
            )
            raw.executemany(
                "INSERT INTO items (id, kind, title, track, source, stage, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'queued', "
                "'2026-12-14T00:00:00.000000Z', '2026-12-14T00:00:00.000000Z')",
                [
                    (
                        "live-maint-model",
                        "model",
                        "Live orphan",
                        "discovery",
                        "maintenance",
                        "intake_new",
                    ),
                    (
                        "live-triggerless-repin",
                        "repin",
                        "Live triggerless repin",
                        "discovery",
                        "operator",
                        "intake_repin",
                    ),
                ],
            )
            raw.commit()
        finally:
            raw.close()
        migrated = FactoryDB(self.path)
        migrated.initialize()
        try:
            moved = migrated.get_item("live-maint-model")
            self.assertEqual(
                (moved.track, moved.stage, moved.status),
                (Track.SUPPORT, Stage.BACKLOG, ItemStatus.QUEUED),
            )
            events = [
                event
                for event in migrated.list_recent_events(entity_id="live-maint-model")
                if event.event_type == "item.migrated"
            ]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["old_stage"], "intake_new")
            self.assertEqual(events[0].payload["reason"], "source_not_selected")
            retired = migrated.get_item("live-triggerless-repin")
            self.assertEqual(
                (retired.stage, retired.status), (Stage.RETIRED, ItemStatus.RETIRED)
            )
            self.assertEqual(migrated.assert_stage_consumers(), [])
        finally:
            migrated.close()


class PullRequestsMigrationTests(unittest.TestCase):
    """v34 adds the pull_requests record table to an existing v33 database."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "v33.db"
        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute(_ITEMS_TABLE_DDL.replace("{table}", "items"))
            raw.execute(
                "CREATE TABLE schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL, "
                "description TEXT NOT NULL)"
            )
            raw.executemany(
                "INSERT INTO schema_migrations (version, applied_at, description) "
                "VALUES (?, '2026-12-13T00:00:00.000000Z', 'v33 fixture')",
                [(version,) for version in range(1, 34)],
            )
            raw.execute(
                "INSERT INTO items (id, kind, title, stage, status, created_at, updated_at) "
                "VALUES ('kept', 'model', 'Kept item', 'fit_assessment', 'queued', "
                "'2026-12-13T00:00:00.000000Z', '2026-12-13T00:00:00.000000Z')"
            )
            raw.commit()
        finally:
            raw.close()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_migration_34_creates_pull_requests_on_a_v33_database(self) -> None:
        db = FactoryDB(self.path)
        db.initialize()
        try:
            self.assertEqual(db.pragma_info()["schema_version"], SCHEMA_VERSION)
            self.assertEqual(SCHEMA_VERSION, 41)
            row = db._conn().execute(
                "SELECT description FROM schema_migrations WHERE version = 34"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], "add the pull_requests record table")
            columns = {
                str(r["name"])
                for r in db._conn().execute("PRAGMA table_info(pull_requests)")
            }
            for column in (
                "repo",
                "number",
                "item_id",
                "head_branch",
                "base_branch",
                "head_sha",
                "state",
                "gate_verdict",
                "factory",
                "last_checked_at",
                "first_seen_at",
                "repair_attempts",
                "merge_item_id",
                "owner_basis",
                "escalation_gate_id",
                "closed_reason",
                "terminal_at",
                "conflict_signature",
            ):
                self.assertIn(column, columns)
            kept = db.get_item("kept")
            assert kept is not None
            self.assertEqual((kept.stage, kept.status), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED))
        finally:
            db.close()


class PullRequestRecordSchemaTests(FactoryDBTestBase):
    """The record's item FK: an item delete clears the owner, never the row."""

    def test_record_item_id_clears_on_item_delete(self) -> None:
        self.db.create_item(
            kind="model",
            title="Owner of the record",
            item_id="owned",
            stage="done",
            status="done",
            actor="test",
        )
        self.db.record_published_pr(
            "owned",
            "https://github.com/example/repo/pull/9",
            branch="autofactory/owned",
            commit_sha="a" * 40,
        )
        record = self.db.pull_request("example/repo", 9)
        assert record is not None
        self.assertEqual(record["item_id"], "owned")
        self.db._conn().execute("DELETE FROM items WHERE id = 'owned'")
        cleared = self.db.pull_request("example/repo", 9)
        assert cleared is not None
        self.assertIsNone(cleared["item_id"])
        self.assertEqual(cleared["state"], "open")

    def test_update_pull_request_writes_only_named_fields(self) -> None:
        self.db.record_published_pr(
            None,
            "https://github.com/example/repo/pull/11",
            branch="autofactory/eleven",
        )
        first = self.db.update_pull_request(
            "example/repo", 11, conflict_signature="sig-1"
        )
        assert first is not None
        self.assertEqual(
            (first["conflict_signature"], first["escalation_gate_id"], first["closed_reason"]),
            ("sig-1", "", ""),
        )
        second = self.db.update_pull_request(
            "example/repo", 11, escalation_gate_id="gate-1"
        )
        assert second is not None
        self.assertEqual(
            (second["conflict_signature"], second["escalation_gate_id"]),
            ("sig-1", "gate-1"),
        )
        third = self.db.note_pr_conflict(
            "https://github.com/example/repo/pull/11", "sig-2"
        )
        assert third is not None
        self.assertEqual(
            (third["conflict_signature"], third["escalation_gate_id"]),
            ("sig-2", "gate-1"),
        )
        self.assertIsNone(
            self.db.update_pull_request("example/repo", 999, closed_reason="owner_declined")
        )
        self.assertIsNone(self.db.note_pr_conflict("not a pull request", "sig-3"))


class DiscoveryTrackSchemaTests(FactoryDBTestBase):
    """The items CHECK: scout is refused and a stage must belong to its track."""

    def _raw_insert(self, track: str, stage: str) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, "
                "created_at, updated_at) VALUES (?, ?, 'model', 'raw', ?, 'queued', "
                "'2026-12-13T00:00:00.000000Z', '2026-12-13T00:00:00.000000Z')",
                (f"{track}-{stage}", track, stage),
            )
            conn.commit()
        finally:
            conn.close()

    def test_items_check_refuses_scout_and_mismatched_tracks(self) -> None:
        for track, stage in (
            ("discovery", "scout"),
            ("production", "intake_new"),
            ("discovery", "fit_assessment"),
            ("production", "discovery"),
        ):
            with self.assertRaises(sqlite3.IntegrityError, msg=f"{track}/{stage}"):
                self._raw_insert(track, stage)
        # Control: a legal discovery holding row inserts.
        self._raw_insert("discovery", "intake_repin")
        self.assertEqual(self.db.get_item("discovery-intake_repin").stage, Stage.INTAKE_REPIN)


class CrossTrackTransitionTests(FactoryDBTestBase):
    """Only the declared edges (two promotions, one support route) may change a track."""

    def test_undeclared_edges_are_refused_and_the_declared_edges_work(self) -> None:
        card = self.db.create_item(
            kind=ItemKind.MODEL, title="Candidate", track=Track.DISCOVERY,
            source=ItemSource.DISCOVERY,
        )
        self.assertEqual((card.track, card.stage), (Track.DISCOVERY, Stage.INTAKE_NEW))
        routed = self.db.create_item(
            kind=ItemKind.MODEL, title="Maintenance card", track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW, source="maintenance",
        )
        support = self.db.transition_item(
            routed.id,
            to_track=Track.SUPPORT,
            to_stage=Stage.BACKLOG,
            to_status=ItemStatus.QUEUED,
        )
        self.assertEqual((support.track, support.stage), (Track.SUPPORT, Stage.BACKLOG))
        with self.assertRaises(InvalidTransitionError):
            self.db.transition_item(
                card.id,
                to_track=Track.SUPPORT,
                to_stage=Stage.RESEARCHING,
                to_status=ItemStatus.QUEUED,
            )
        with self.assertRaises(InvalidTransitionError):
            self.db.transition_item(
                card.id,
                to_track=Track.PRODUCTION,
                to_stage=Stage.PRE_PRODUCTION,
                to_status=ItemStatus.QUEUED,
            )
        promoted = self.db.transition_item(
            card.id,
            to_track=Track.PRODUCTION,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
        )
        self.assertEqual(
            (promoted.track, promoted.stage), (Track.PRODUCTION, Stage.FIT_ASSESSMENT)
        )
        with self.assertRaises(InvalidTransitionError):
            self.db.transition_item(
                promoted.id,
                to_track=Track.DISCOVERY,
                to_stage=Stage.INTAKE_NEW,
                to_status=ItemStatus.QUEUED,
            )

        repin = self.db.create_item(
            kind=ItemKind.REPIN, title="Re-pin candidate", track=Track.DISCOVERY
        )
        self.assertEqual(repin.stage, Stage.INTAKE_REPIN)
        promoted_repin = self.db.transition_item(
            repin.id,
            to_track=Track.PRODUCTION,
            to_stage=Stage.FIT_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
        )
        self.assertEqual(promoted_repin.track, Track.PRODUCTION)


_V5_ITEMS_DDL = _V4_ITEMS_DDL.replace(
    "  created_at TEXT NOT NULL,",
    "  source TEXT NOT NULL DEFAULT 'operator'\n"
    "    CHECK(source IN ('discovery','operator','maintenance')),\n"
    "  shipped_at TEXT NOT NULL DEFAULT '',\n"
    "  created_at TEXT NOT NULL,",
)


class TroubleshootingStatusMigrationTests(unittest.TestCase):
    """v6 adds the daemon-owned ``troubleshooting`` status to the items CHECK domain."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "v5.db"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_v5_rejects_troubleshooting_then_v6_migrates_rows_and_status(self) -> None:
        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute(_V5_ITEMS_DDL)
            raw.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, version, created_at, updated_at) "
                "VALUES ('active', 'production', 'model', 'Active', 'fit_assessment', 'queued', 4, "
                "'2026-12-01T00:00:00.000000Z', '2026-12-01T00:00:00.000000Z')"
            )
            raw.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, version, created_at, updated_at) "
                "VALUES ('support', 'support', 'model', 'Support', 'researching', 'queued', 7, "
                "'2026-12-02T00:00:00.000000Z', '2026-12-02T00:00:00.000000Z')"
            )
            raw.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                raw.execute(
                    "INSERT INTO items (id, track, kind, title, stage, status, created_at, updated_at) "
                    "VALUES ('bad', 'production', 'model', 'Bad', 'fit_assessment', "
                    "'troubleshooting', '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z')"
                )
            raw.rollback()
        finally:
            raw.close()

        migrated = FactoryDB(self.path)
        migrated.initialize()
        try:
            self.assertEqual(SCHEMA_VERSION, 41)
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            rows = migrated._conn().execute(
                "SELECT description FROM schema_migrations WHERE version = 6"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "add troubleshooting item status")
            active = migrated.get_item("active")
            support = migrated.get_item("support")
            assert active is not None and support is not None
            self.assertEqual((active.stage, active.status, active.version), (Stage.FIT_ASSESSMENT, ItemStatus.QUEUED, 4))
            self.assertEqual((support.track, support.stage, support.version), (Track.SUPPORT, Stage.RESEARCHING, 7))
            running = migrated.transition_item(
                "active", to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
            )
            self.assertEqual(running.status, ItemStatus.RUNNING)
            triaging = migrated.transition_item(
                "active", to_status=ItemStatus.TROUBLESHOOTING, expected_status=ItemStatus.RUNNING
            )
            self.assertEqual(triaging.status, ItemStatus.TROUBLESHOOTING)
            with self.assertRaises(InvalidTransitionError):
                migrated.transition_item("support", to_status=ItemStatus.TROUBLESHOOTING)
            back = migrated.transition_item(
                "active", to_status=ItemStatus.QUEUED, expected_status=ItemStatus.TROUBLESHOOTING
            )
            self.assertEqual(back.status, ItemStatus.QUEUED)
        finally:
            migrated.close()


class EventRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.item = self.db.create_item(
            kind="model", title="retention item", item_id="ret-item", model_repo="org/ret"
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_recent_events_filters_and_literal_search(self) -> None:
        self.db.append_event("item", "ret-item", "item.updated", payload={"note": "100% done"})
        self.db.append_event("item", "ret-item", "item.updated", payload={"note": "100x done"})
        rows = self.db.list_recent_events(limit=10, entity_type="item", search="100%")
        self.assertEqual(len(rows), 1)
        self.assertIn("100%", rows[0].payload["note"])
        self.assertEqual(
            len(self.db.list_recent_events(limit=10, event_type="item.updated")), 2
        )
        self.assertEqual(len(self.db.list_recent_events(limit=10, search="100_")), 0)

    def test_prune_volume_only_keeps_protected_evidence(self) -> None:
        self.db.append_event("discovery", "d1", "discovery.progress", payload={"line": "a"})
        self.db.append_event("gate", "g1", "gate.opened", payload={"gate_type": "post_fit"})
        self.db.append_event("item", "ret-item", "item.transitioned", payload={"to_stage": "fit"})
        self.db.append_event("stage_run", "r1", "stage_run.finished", payload={"status": "ok"})
        self.db.append_event("discovery", "d1", "discovery.progress", payload={"line": "b"})
        cutoff = self.db.latest_event_id() + 1
        dry = self.db.prune_events(progress_before_id=cutoff, dry_run=True)
        self.assertEqual(dry["progress_deleted"], 2)
        self.assertEqual(self.db.latest_event_id() < cutoff, True)
        result = self.db.prune_events(progress_before_id=cutoff, actor="operator")
        self.assertEqual(result["progress_deleted"], 2)
        remaining = {event.event_type for event in self.db.list_events(limit=100)}
        self.assertIn("gate.opened", remaining)
        self.assertIn("item.transitioned", remaining)
        self.assertIn("stage_run.finished", remaining)
        self.assertIn("event.pruned", remaining)
        self.assertNotIn("discovery.progress", remaining)
        raw = sqlite3.connect(":memory:")
        # The live connection still enforces append-only after prune.
        with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
            self.db._conn().execute("DELETE FROM events")

    def test_run_kind_triage_roundtrip(self) -> None:
        run = self.db.create_stage_run(
            item_id="ret-item",
            stage="fit_assessment",
            attempt=2,
            runner_kind="omp",
            run_kind="triage",
            status="triage",
            log_path="/tmp/triage.jsonl",
        )
        self.assertEqual(run.run_kind, "triage")
        fetched = self.db.get_stage_run(run.id)
        self.assertEqual(fetched.run_kind, "triage")
        default = self.db.create_stage_run(
            item_id="ret-item", stage="fit_assessment", attempt=1, runner_kind="omp"
        )
        self.assertEqual(default.run_kind, "stage")


class SupportStageRunMigrationTests(unittest.TestCase):
    """v8 widens stage_runs.stage to support stages without breaking receipt FKs."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "v7.db"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_v7_to_v8_preserves_rows_and_receipt_fk(self) -> None:
        db = FactoryDB(self.path)
        db.initialize()
        item = db.create_item(
            item_id="support-row",
            kind=ItemKind.MODEL,
            title="Support row",
            track=Track.SUPPORT,
            stage=Stage.RESEARCHING,
        )
        run = db.create_stage_run(
            item_id=item.id,
            stage=Stage.RESEARCHING,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        receipt = db.create_receipt(
            item_id=item.id,
            stage_run_id=run.id,
            recipe_path="recipes/explore/example.yaml",
            hosts=["node-31"],
            boot_verdict="healthy",
            receipt_dir="/tmp/receipt",
        )
        db.close()

        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute("PRAGMA writable_schema = ON")
            raw.execute(
                "UPDATE sqlite_master SET sql = replace(sql, "
                "\"'backlog','researching','authoring','verifying',\", '') "
                "WHERE type = 'table' AND name = 'stage_runs'"
            )
            raw.execute("DELETE FROM schema_migrations WHERE version = 8")
            raw.execute("PRAGMA schema_version = 99")
            raw.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                raw.execute(
                    "INSERT INTO stage_runs "
                    "(id, item_id, stage, attempt, runner_kind, status, started_at) "
                    "VALUES ('old-support', ?, 'researching', 1, 'omp', 'running', 'x')",
                    (item.id,),
                )
            raw.rollback()
        finally:
            raw.close()

        migrated = FactoryDB(self.path)
        migrated.initialize()
        try:
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            still_run = migrated.get_stage_run(run.id)
            still_receipt = migrated.get_receipt(receipt.id)
            self.assertIsNotNone(still_run)
            self.assertIsNotNone(still_receipt)
            self.assertEqual(still_receipt.stage_run_id, run.id)
            self.assertEqual(migrated._conn().execute("PRAGMA foreign_key_check").fetchall(), [])
            support_run = migrated.create_stage_run(
                item_id=item.id,
                stage=Stage.AUTHORING,
                attempt=2,
                runner_kind=RunnerKind.OMP,
            )
            self.assertEqual(support_run.stage, Stage.AUTHORING)
        finally:
            migrated.close()


class WatchStageRunTests(unittest.TestCase):
    """The watch decision run kind: fresh schema, and no card ever holds the stage."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "watch.db"
        self.db = FactoryDB(self.path)
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.addCleanup(self._td.cleanup)

    def _item(self):
        return self.db.create_item(
            item_id="watch-card",
            kind=ItemKind.MODEL,
            title="Watch card",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )

    def test_fresh_schema_accepts_a_watch_run(self) -> None:
        item = self._item()
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.WATCH,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_kind="watch",
        )
        self.assertEqual((run.stage, run.run_kind), (Stage.WATCH, "watch"))
        finished = self.db.finish_stage_run(
            run.id,
            status="succeeded",
            cost_usd=0.2,
            model="@task",
            provider="fake",
            output={"decision": {"action": "decline"}},
        )
        self.assertEqual((finished.status, finished.model, finished.provider), ("succeeded", "@task", "fake"))
        self.assertAlmostEqual(finished.cost_usd, 0.2)
        # A watch run never counts as the card's own stage run.
        self.assertEqual(self.db.latest_stage_run_id(item.id), "")

    def test_a_card_can_never_enter_the_watch_stage(self) -> None:
        item = self._item()
        with self.assertRaises(InvalidTransitionError):
            self.db.create_item(
                item_id="watch-only",
                kind=ItemKind.MODEL,
                title="Watch only",
                stage=Stage.WATCH,
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db._conn().execute(
                "UPDATE items SET stage = 'watch' WHERE id = ?", (item.id,)
            )

    def test_v8_table_without_watch_rebuilds_and_preserves_rows(self) -> None:
        item = self._item()
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.close()

        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute("PRAGMA writable_schema = ON")
            raw.execute(
                "UPDATE sqlite_master SET sql = replace(sql, ?, '') "
                "WHERE type = 'table' AND name = 'stage_runs'",
                (",'watch'",),
            )
            raw.execute("DELETE FROM schema_migrations WHERE version = 8")
            raw.execute("PRAGMA schema_version = 99")
            raw.commit()
            with self.assertRaises(sqlite3.IntegrityError):
                raw.execute(
                    "INSERT INTO stage_runs "
                    "(id, item_id, stage, attempt, runner_kind, status, started_at) "
                    "VALUES ('pre-watch', ?, 'watch', 1, 'omp', 'running', 'x')",
                    (item.id,),
                )
            raw.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                raw.execute(
                    "INSERT INTO stage_runs "
                    "(id, item_id, stage, attempt, runner_kind, run_kind, status, started_at) "
                    "VALUES ('bad-kind', ?, 'fit_assessment', 1, 'omp', 'watch', 'running', 'x')",
                    (item.id,),
                )
            raw.rollback()
        finally:
            raw.close()

        migrated = FactoryDB(self.path)
        migrated.initialize()
        try:
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            self.assertEqual(migrated.get_stage_run(run.id).stage, Stage.FIT_ASSESSMENT)
            watch = migrated.create_stage_run(
                item_id=item.id,
                stage=Stage.WATCH,
                attempt=1,
                runner_kind=RunnerKind.OMP,
                run_kind="watch",
            )
            self.assertEqual(watch.run_kind, "watch")
            self.assertEqual(
                migrated._conn().execute("PRAGMA foreign_key_check").fetchall(), []
            )
        finally:
            migrated.close()


class SupportTitleTests(FactoryDBTestBase):
    def test_fold_collapses_stacked_prefix_to_one(self) -> None:
        doubled = "Delegated support: Delegated support: Arm"
        tripled = "Delegated support: Delegated support: Delegated support: Arm"
        self.assertEqual(fold_support_title(doubled), "Delegated support: Arm")
        self.assertEqual(fold_support_title(tripled), "Delegated support: Arm")
        self.assertEqual(fold_support_title("Delegated support: Arm"), "Delegated support: Arm")

    def test_creation_and_update_store_a_single_prefix(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated support: Delegated support: Arm",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
        )
        self.assertEqual(item.title, "Delegated support: Arm")
        updated = self.db.update_item(
            item.id, actor="test", title="Delegated support: Delegated support: Arm again"
        )
        self.assertEqual(updated.title, "Delegated support: Arm again")

    def test_legacy_doubled_row_folds_on_read(self) -> None:
        raw = sqlite3.connect(str(self.db_path))
        try:
            raw.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, created_at, updated_at) "
                "VALUES ('legacy', 'support', 'maintenance', ?, 'retired', 'retired', ?, ?)",
                (
                    "Delegated support: Delegated support: Legacy arm",
                    "2026-12-07T00:00:00.000000Z",
                    "2026-12-07T00:00:00.000000Z",
                ),
            )
            raw.commit()
        finally:
            raw.close()
        self.assertEqual(
            self.db.get_item("legacy").to_dict()["title"], "Delegated support: Legacy arm"
        )


class DelegatedSupportLookupTests(FactoryDBTestBase):
    def test_finds_the_support_item_delegated_from_a_gate(self) -> None:
        wanted = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated support: arm",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            spec={"delegation": {"source_gate_id": "gate-1"}},
        )
        self.db.create_item(
            kind=ItemKind.MODEL,
            title="Delegated support: other",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            spec={"delegation": {"source_gate_id": "gate-2"}},
        )
        self.assertEqual(self.db.find_delegated_support_item("gate-1").id, wanted.id)
        self.assertIsNone(self.db.find_delegated_support_item("gate-missing"))


class GatePassCacheTests(FactoryDBTestBase):
    """Local-gate pass cache: exact-key hits, passes only, count-capped retention."""

    def _count(self) -> int:
        row = self.db._conn().execute("SELECT COUNT(*) FROM gate_pass_cache").fetchone()
        return int(row[0])

    def test_the_table_and_migration_row_exist(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 41)
        rows = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 11"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "add the gate_pass_cache for local-gate passes")

    def test_key_must_match_exactly(self) -> None:
        self.db.record_gate_pass("tree", "base", "epoch1:test", pr_number=1)
        self.assertTrue(self.db.gate_pass_cached("tree", "base", "epoch1:test"))
        self.assertFalse(self.db.gate_pass_cached("other-tree", "base", "epoch1:test"))
        self.assertFalse(self.db.gate_pass_cached("tree", "other-base", "epoch1:test"))
        self.assertFalse(self.db.gate_pass_cached("tree", "base", "epoch2:test"))

    def test_rewriting_one_key_keeps_one_row(self) -> None:
        self.db.record_gate_pass("tree", "base", "epoch1:test", pr_number=1)
        self.db.record_gate_pass("tree", "base", "epoch1:test", pr_number=2)
        self.assertEqual(self._count(), 1)
        row = self.db._conn().execute("SELECT pr_number FROM gate_pass_cache").fetchone()
        self.assertEqual(int(row[0]), 2, "the newest writer owns the fact")

    def test_two_hundred_and_one_writes_prune_the_oldest(self) -> None:
        for index in range(GATE_PASS_CACHE_CAP + 1):
            self.db.record_gate_pass(
                f"tree-{index}", "base", "epoch1:test", pr_number=index
            )
        self.assertEqual(self._count(), GATE_PASS_CACHE_CAP)
        self.assertFalse(self.db.gate_pass_cached("tree-0", "base", "epoch1:test"))
        self.assertTrue(self.db.gate_pass_cached("tree-1", "base", "epoch1:test"))
        self.assertTrue(
            self.db.gate_pass_cached(
                f"tree-{GATE_PASS_CACHE_CAP}", "base", "epoch1:test"
            )
        )

    def test_concurrent_writes_of_one_key_leave_one_row(self) -> None:
        errors: list[BaseException] = []

        def write() -> None:
            try:
                self.db.record_gate_pass("tree", "base", "epoch1:test", pr_number=1)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)
            finally:
                self.db.close_thread_connection()

        threads = [threading.Thread(target=write) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self._count(), 1)


class ScheduledTaskV13PredecessorTests(unittest.TestCase):
    """v14 lands on top of 121's v13; the 13 row is kept, never renumbered."""

    def test_a_v13_database_migrates_to_the_current_schema_with_its_values_intact(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "factory.db"
        seed = FactoryDB(path)
        seed.initialize()
        item = seed.create_item(
            kind=ItemKind.MODEL, title="Kept across v14", stage=Stage.FIT_ASSESSMENT
        )
        seed.append_event("item", item.id, "item.kept", payload={"n": 1})
        run = seed.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        seed.finish_stage_run(
            run.id, status="ok", cost_usd=1.25, tokens_in=7, tokens_out=9
        )
        seed.close()

        raw = sqlite3.connect(str(path))
        try:
            raw.execute("DROP TABLE scheduled_tasks")
            raw.execute("DELETE FROM schema_migrations WHERE version >= 13")
            raw.execute(
                "INSERT INTO schema_migrations (version, applied_at, description) "
                "VALUES (13, '2026-12-08T00:00:00Z', "
                "'capture stage_runs model/provider and index started_at')"
            )
            raw.commit()
        finally:
            raw.close()

        migrated = FactoryDB(path)
        migrated.initialize()
        try:
            self.assertEqual(SCHEMA_VERSION, 41)
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            rows = {
                int(row["version"]): str(row["description"])
                for row in migrated._conn().execute(
                    "SELECT version, description FROM schema_migrations "
                    "WHERE version IN (13, 14, 15)"
                ).fetchall()
            }
            self.assertEqual(
                rows[13], "capture stage_runs model/provider and index started_at",
                "121's 13 must not be renamed to this feature",
            )
            self.assertEqual(rows[14], "add scheduled_tasks for in-daemon periodic work")

            kept_item = migrated.get_item(item.id)
            assert kept_item is not None
            self.assertEqual(kept_item.title, "Kept across v14")
            events = migrated.list_recent_events(
                entity_type="item", event_type="item.kept"
            )
            self.assertEqual(events[-1].payload, {"n": 1})
            runs = migrated.list_stage_runs(item_id=item.id)
            self.assertEqual(len(runs), 1)
            self.assertEqual(
                (runs[0].status, runs[0].cost_usd, runs[0].tokens_in, runs[0].tokens_out),
                ("ok", 1.25, 7, 9),
            )
            columns = {
                str(row["name"])
                for row in migrated._conn().execute(
                    "PRAGMA table_info(scheduled_tasks)"
                ).fetchall()
            }
            self.assertIn("claim_proc", columns)
            # A second initialize is a no-op.
            migrated.initialize()
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
        finally:
            migrated.close()


class DismissedColumnUpgradeTests(unittest.TestCase):
    """v15 must upgrade a genuine v14 database that lacks ``items.dismissed_at``.

    ``_SCHEMA_SQL`` runs before the additive migrations, so any statement in it
    that names ``dismissed_at`` on an existing (v14) items table fails
    ``initialize()`` with "no such column" and the daemon cannot start. The
    fixture is a real database whose only difference from v14 is the column, the
    index over it and the migration row.
    """

    def test_a_v14_database_without_the_column_upgrades_cleanly(self) -> None:
        """Mutation: put ``CREATE INDEX ... dismissed_at`` back in ``_SCHEMA_SQL``
        -> ``initialize()`` raises ``no such column: dismissed_at`` here."""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        path = Path(td.name) / "v14.db"
        seed = FactoryDB(path)
        seed.initialize()
        item = seed.create_item(
            kind="model", title="Kept across v15", stage="fit_assessment"
        )
        seed.close()

        raw = sqlite3.connect(str(path))
        try:
            raw.execute("DROP INDEX idx_items_board_order")
            raw.execute("ALTER TABLE items DROP COLUMN dismissed_at")
            raw.execute("DELETE FROM schema_migrations WHERE version >= 15")
            raw.commit()
            columns = {str(row[1]) for row in raw.execute("PRAGMA table_info(items)")}
            self.assertNotIn("dismissed_at", columns, "the fixture must be true v14 shape")
        finally:
            raw.close()

        migrated = FactoryDB(path)
        try:
            migrated.initialize()
            self.assertEqual(SCHEMA_VERSION, 41)
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            columns = {
                str(row["name"])
                for row in migrated._conn().execute("PRAGMA table_info(items)").fetchall()
            }
            self.assertIn("dismissed_at", columns)
            indexes = {
                str(row["name"])
                for row in migrated._conn().execute("PRAGMA index_list(items)").fetchall()
            }
            self.assertIn("idx_items_board_order", indexes)
            kept = migrated.get_item(item.id)
            assert kept is not None
            self.assertEqual((kept.title, kept.dismissed_at), ("Kept across v15", ""))
            # The index is over a real column: a predicate on it must plan, not raise.
            migrated._conn().execute(
                "SELECT id FROM items WHERE dismissed_at = ''"
            ).fetchall()
            # v15 -> v15 stays idempotent and keeps the index.
            migrated.initialize()
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            self.assertIn(
                "idx_items_board_order",
                {
                    str(row["name"])
                    for row in migrated._conn().execute("PRAGMA index_list(items)").fetchall()
                },
            )
        finally:
            migrated.close()


class BoardOrderIndexTests(FactoryDBTestBase):
    """v31 indexes the board's two hot orderings; neither plan may sort in a temp tree."""

    def test_the_indexes_exist(self) -> None:
        items = {
            str(row["name"])
            for row in self.db._conn().execute("PRAGMA index_list(items)").fetchall()
        }
        self.assertIn("idx_items_board_order", items)
        # The single-column index is a prefix of the composite, so it is gone.
        self.assertNotIn("idx_items_dismissed", items)
        gate_indexes = {
            str(row["name"])
            for row in self.db._conn().execute("PRAGMA index_list(gates)").fetchall()
        }
        self.assertIn("idx_gates_requested", gate_indexes)
        row = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 31"
        ).fetchone()
        self.assertIsNotNone(row)

    def test_the_board_queries_plan_from_the_indexes(self) -> None:
        plans = {
            "items": self._plan(
                "SELECT * FROM items WHERE dismissed_at = '' "
                "ORDER BY priority_tier ASC, created_at ASC, id ASC"
            ),
            "gates": self._plan("SELECT * FROM gates ORDER BY requested_at ASC, id ASC"),
        }
        self.assertIn("idx_items_board_order", plans["items"])
        self.assertIn("idx_gates_requested", plans["gates"])
        for label, plan in plans.items():
            self.assertNotIn("TEMP B-TREE", plan, label)

    def _plan(self, sql: str) -> str:
        return "\n".join(
            str(row["detail"])
            for row in self.db._conn().execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        )


class ScheduledTaskSchemaTests(FactoryDBTestBase):
    """v13 adds ``scheduled_tasks``; the claim columns are part of the contract."""

    def test_the_table_and_migration_row_exist(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 41)
        columns = {
            str(row["name"])
            for row in self.db._conn().execute("PRAGMA table_info(scheduled_tasks)").fetchall()
        }
        for name in (
            "name",
            "interval_s",
            "timeout_s",
            "next_run_at",
            "claim_holder",
            "claim_proc",
            "failures",
        ):
            self.assertIn(name, columns)
        rows = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 14"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0][0], "add scheduled_tasks for in-daemon periodic work"
        )


class MergeLockSignatureMigrationTests(unittest.TestCase):
    """v12 adds ``merge_lock.holder_proc``; an old four-column row survives."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "v11.db"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_an_old_four_column_lock_table_migrates_in_place(self) -> None:
        raw = sqlite3.connect(str(self.path))
        try:
            raw.execute(
                "CREATE TABLE merge_lock ("
                "id INTEGER PRIMARY KEY CHECK(id = 1),"
                "holder TEXT NOT NULL CHECK(length(trim(holder)) > 0),"
                "acquired_at TEXT NOT NULL,"
                "expires_at REAL NOT NULL)"
            )
            raw.execute(
                "INSERT INTO merge_lock (id, holder, acquired_at, expires_at) "
                "VALUES (1, 'merge:legacy', '2026-12-01T00:00:00.000000Z', 1.0)"
            )
            raw.commit()
        finally:
            raw.close()

        migrated = FactoryDB(self.path)
        migrated.initialize()
        try:
            self.assertEqual(SCHEMA_VERSION, 41)
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            row = migrated._conn().execute(
                "SELECT holder, holder_proc, expires_at FROM merge_lock WHERE id = 1"
            ).fetchone()
            self.assertEqual(row["holder"], "merge:legacy")
            self.assertEqual(row["holder_proc"], "", "old rows default to empty")
            self.assertEqual(float(row["expires_at"]), 1.0)
            rows = migrated._conn().execute(
                "SELECT description FROM schema_migrations WHERE version = 12"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                rows[0][0], "add merge_lock.holder_proc for dead-holder takeover"
            )
            # A second initialize must not try the addition again.
            migrated.initialize()
            columns = {
                str(r["name"])
                for r in migrated._conn().execute("PRAGMA table_info(merge_lock)").fetchall()
            }
            self.assertIn("holder_proc", columns)
        finally:
            migrated.close()


class FenceGapSchemaTests(FactoryDBTestBase):
    """Schema 23 adds fence gaps, their append-only audit, and the workload record."""

    _WORKLOAD = {
        "kind": "container",
        "name": "spark-serve",
        "stop": "docker stop spark-serve",
        "gone_check": "docker ps -q -f name=spark-serve",
        "start": "docker start spark-serve",
        "healthy_check": "curl -fsS http://127.0.0.1:8000/healthz",
    }

    def _fence(self, *, workload_spec: dict[str, object] | None = None):
        self._seed_nodes()
        return self.db.create_lease(
            lease_id="fence-30",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-30"],
            permanent=True,
            workload="production-serve",
            workload_spec=self._WORKLOAD if workload_spec is None else workload_spec,
            reason="keeps the serve",
            now=100.0,
        )

    def _gap(self, *, start_at: float = 600.0, end_at: float = 1200.0):
        return self.db.create_gap(
            fence_lease_id="fence-30",
            start_at=start_at,
            end_at=end_at,
            reason="nightly window",
            creator="operator",
        )

    def test_a_fresh_schema_has_both_tables_the_column_and_the_triggers(self) -> None:
        tables = {
            str(row["name"])
            for row in self.db._conn().execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        self.assertIn("fence_gaps", tables)
        self.assertIn("fence_gap_audit", tables)
        lease_columns = {
            str(row["name"])
            for row in self.db._conn().execute("PRAGMA table_info(leases)").fetchall()
        }
        self.assertIn("workload_json", lease_columns)
        gap_columns = {
            str(row["name"])
            for row in self.db._conn().execute("PRAGMA table_info(fence_gaps)").fetchall()
        }
        for name in (
            "fence_lease_id",
            "start_at",
            "end_at",
            "weekdays_json",
            "recur_start",
            "recur_end",
            "timezone",
            "recur_until",
            "cancelled_at",
            "state",
            "window_start_at",
            "window_end_at",
            "window_opened_at",
            "window_closed_at",
            "last_error",
        ):
            self.assertIn(name, gap_columns)
        triggers = {
            str(row["name"])
            for row in self.db._conn().execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            ).fetchall()
        }
        for name in (
            "trg_fence_gap_audit_no_update",
            "trg_fence_gap_audit_no_delete",
        ):
            self.assertIn(name, triggers)

    def test_the_migration_row_is_written_once(self) -> None:
        self.db.initialize()
        rows = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 23"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0][0], "add fence gaps and the fence workload record"
        )

    def test_a_v22_database_gains_the_column_and_the_tables(self) -> None:
        seed_path = self.root / "v22.db"
        seed = FactoryDB(seed_path)
        seed.initialize()
        seed.close()

        raw = sqlite3.connect(str(seed_path))
        try:
            raw.execute("DROP TABLE fence_gap_audit")
            raw.execute("DROP TABLE fence_gaps")
            raw.execute("ALTER TABLE leases DROP COLUMN workload_json")
            raw.execute("ALTER TABLE reservations DROP COLUMN workload_json")
            raw.execute("DELETE FROM schema_migrations WHERE version >= 23")
            raw.commit()
            columns = {
                str(row[1]) for row in raw.execute("PRAGMA table_info(leases)")
            }
            self.assertNotIn("workload_json", columns, "the fixture must be true v22 shape")
            reservation_columns = {
                str(row[1]) for row in raw.execute("PRAGMA table_info(reservations)")
            }
            self.assertNotIn("workload_json", reservation_columns)
        finally:
            raw.close()

        migrated = FactoryDB(seed_path)
        try:
            migrated.initialize()
            self.assertEqual(migrated.pragma_info()["schema_version"], SCHEMA_VERSION)
            columns = {
                str(row["name"])
                for row in migrated._conn().execute("PRAGMA table_info(leases)").fetchall()
            }
            self.assertIn("workload_json", columns)
            reservation_columns = {
                str(row["name"])
                for row in migrated._conn().execute(
                    "PRAGMA table_info(reservations)"
                ).fetchall()
            }
            self.assertIn("workload_json", reservation_columns)
            tables = {
                str(row["name"])
                for row in migrated._conn().execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            self.assertIn("fence_gaps", tables)
            self.assertIn("fence_gap_audit", tables)
            rows = migrated._conn().execute(
                "SELECT description FROM schema_migrations WHERE version = 23"
            ).fetchall()
            self.assertEqual(len(rows), 1)
        finally:
            migrated.close()

    def test_gap_audit_triggers_abort_update_and_delete(self) -> None:
        self._fence()
        self._gap()
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw_conn.execute("UPDATE fence_gap_audit SET detail = 'rewritten'")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                raw_conn.execute("DELETE FROM fence_gap_audit")
        finally:
            raw_conn.close()

    def test_a_gap_is_refused_with_no_workload(self) -> None:
        self._fence(workload_spec={})
        with self.assertRaises(GapValidationError) as caught:
            self._gap()
        self.assertEqual(caught.exception.reason, "no-workload")

    def test_creating_a_lease_under_an_open_gap_writes_the_loan_row(self) -> None:
        self._fence()
        gap = self._gap()
        self.db.set_gap_state(
            gap.id,
            GapState.OPEN,
            window_start_at=gap.start_at,
            window_end_at=gap.end_at,
        )
        lease = self.db.create_lease(
            lease_id="loan-1",
            holder="worker",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-30"],
            expires_at=1500.0,
            now=700.0,
            actor="executor",
        )
        audit = self.db.list_gap_audit_log(gap_id=gap.id)
        loans = [entry for entry in audit if entry.action.value == "loan"]
        self.assertEqual(len(loans), 1)
        self.assertEqual(loans[0].lease_id, lease.id)
        self.assertEqual(loans[0].node_ids, ("node-30",))
        self.assertEqual(loans[0].scheduled_start, gap.start_at)
        # A replayed sweep step is a no-op thanks to the partial unique index.
        self.db.append_gap_audit(gap.id, "opening", scheduled_start=gap.start_at)
        self.db.append_gap_audit(gap.id, "opening", scheduled_start=gap.start_at)
        openings = [
            entry
            for entry in self.db.list_gap_audit_log(gap_id=gap.id)
            if entry.action.value == "opening"
        ]
        self.assertEqual(len(openings), 1)

    def test_a_lease_on_a_fenced_node_is_refused_without_an_open_gap(self) -> None:
        self._fence()
        with self.assertRaisesRegex(ConflictError, "already held by fence"):
            self.db.create_lease(
                holder="worker",
                purpose=LeasePurpose.BENCHMARK,
                node_ids=["node-30"],
                expires_at=1500.0,
                now=700.0,
            )


    def test_v29_backfills_a_transport_interrupted_failed_gap_and_counts_it(
        self,
    ) -> None:
        self._fence()
        transport = self._gap()
        with self.db.transaction() as c:
            c.execute(
                "UPDATE fence_gaps SET state = 'failed', last_retryable = 0, "
                "start_attempts = 0, last_error = ? WHERE id = ?",
                (
                    "sparkrun stop unreadable: ssh transport failure (exit 255)",
                    transport.id,
                ),
            )
            c.execute(
                "INSERT INTO fence_gaps (id, fence_lease_id, start_at, end_at, "
                "reason, creator, created_at, state, last_error, last_retryable, "
                "start_attempts) "
                "SELECT ?, fence_lease_id, ?, ?, reason, creator, created_at, "
                "'failed', ?, 0, 0 FROM fence_gaps WHERE id = ?",
                (
                    "gap-refusal",
                    1800.0,
                    2400.0,
                    "node-30: gone check still reports a holder: abc123",
                    transport.id,
                ),
            )
            c.execute("DELETE FROM schema_migrations WHERE version = 29")

        self.db.close()
        self.db = FactoryDB(self.db_path)
        self.db.initialize()
        rows = {
            str(row["id"]): row
            for row in self.db._conn().execute(
                "SELECT id, last_retryable, start_attempts FROM fence_gaps"
            ).fetchall()
        }
        self.assertEqual(rows[transport.id]["last_retryable"], 1)
        self.assertEqual(rows[transport.id]["start_attempts"], 0)
        self.assertEqual(rows["gap-refusal"]["last_retryable"], 0)
        description = str(
            self.db._conn()
            .execute("SELECT description FROM schema_migrations WHERE version = 29")
            .fetchone()["description"]
        )
        self.assertIn("1 transport-interrupted", description)

        self.db.initialize()
        again = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 29"
        ).fetchall()
        self.assertEqual(len(again), 1)
        self.assertEqual(str(again[0]["description"]), description)
        self.assertEqual(
            self.db._conn()
            .execute(
                "SELECT last_retryable FROM fence_gaps WHERE id = ?",
                (transport.id,),
            )
            .fetchone()["last_retryable"],
            1,
        )


class StageRunLifecycleTests(FactoryDBTestBase):
    """Finalizing marker, terminal immutability, and atomic requeue gates."""

    def _item_run(self, item_id="item-life"):
        item = self.db.create_item(
            item_id=item_id, kind=ItemKind.MODEL, title="Lifecycle",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        return item, run

    def test_finalizing_marker_only_touches_open_runs_and_is_idempotent(self) -> None:
        item, run = self._item_run()
        marked = self.db.set_stage_run_finalizing(run.id, True, actor="perf")
        self.assertTrue(marked.finalizing_at)
        events = self.db.list_recent_events(
            entity_type="stage_run", entity_id=run.id,
            event_type="stage_run.finalizing", limit=10,
        )
        self.assertEqual(len(events), 1)
        again = self.db.set_stage_run_finalizing(run.id, True, actor="perf")
        self.assertEqual(again.finalizing_at, marked.finalizing_at)
        self.assertEqual(
            len(self.db.list_recent_events(
                entity_type="stage_run", entity_id=run.id,
                event_type="stage_run.finalizing", limit=10,
            )),
            1,
        )
        cleared = self.db.set_stage_run_finalizing(run.id, False, actor="perf")
        self.assertEqual(cleared.finalizing_at, "")
        self.db.finish_stage_run(run.id, status="succeeded", actor="perf")
        terminal = self.db.set_stage_run_finalizing(run.id, True, actor="perf")
        self.assertEqual(terminal.finalizing_at, "")

    def test_finish_stage_run_refuses_to_overwrite_a_different_terminal_status(self) -> None:
        item, run = self._item_run()
        finished = self.db.finish_stage_run(
            run.id, status="succeeded", output={"measured": True}, actor="operator"
        )
        self.assertEqual(finished.status, "succeeded")
        before = len(self.db.list_recent_events(
            entity_type="stage_run", entity_id=run.id,
            event_type="stage_run.finished", limit=10,
        ))
        with self.assertRaises(ConflictError):
            self.db.finish_stage_run(
                run.id, status="failed", error_class="watch_dead_run", actor="watch"
            )
        self.assertEqual(self.db.get_stage_run(run.id).status, "succeeded")
        self.assertEqual(
            len(self.db.list_recent_events(
                entity_type="stage_run", entity_id=run.id,
                event_type="stage_run.finished", limit=10,
            )),
            before,
        )
        # Same-status replay is idempotent and writes no extra event.
        replay = self.db.finish_stage_run(run.id, status="succeeded", actor="operator")
        self.assertEqual(replay.status, "succeeded")
        self.assertEqual(
            len(self.db.list_recent_events(
                entity_type="stage_run", entity_id=run.id,
                event_type="stage_run.finished", limit=10,
            )),
            before,
        )

    def test_transition_item_refused_cas_does_not_void_gates(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="CAS gate requeue", track=Track.SUPPORT,
            stage=Stage.AUTHORING, status=ItemStatus.BLOCKED,
        )
        gate = self.db.open_gate(
            item.id, GateType.FAILURE_TRIAGE, "authoring failed",
            details={"stage": "authoring", "support_class": "technical"},
            pause_item=False, actor="support",
        )
        with self.assertRaises(ConflictError):
            self.db.transition_item(
                item.id, to_status=ItemStatus.QUEUED, expected_version=item.version + 5,
                actor="director",
            )
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        requeued = self.db.transition_item(
            item.id, to_status=ItemStatus.QUEUED, expected_version=item.version,
            actor="director",
        )
        self.assertIs(requeued.status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.REJECTED)

    def test_reclassify_stage_run_changes_only_the_expected_terminal_status(self) -> None:
        _item, run = self._item_run()
        with self.assertRaises(ConflictError):
            self.db.reclassify_stage_run(
                run.id, expected_status="failed", status="interrupted"
            )
        self.db.finish_stage_run(run.id, status="succeeded", actor="perf")
        with self.assertRaises(ConflictError):
            self.db.reclassify_stage_run(
                run.id, expected_status="failed", status="interrupted"
            )
        self.assertEqual(self.db.get_stage_run(run.id).status, "succeeded")
        failed_item, failed = self._item_run("item-reclass")
        self.db.finish_stage_run(failed.id, status="failed", error_class="nonzero_exit")
        finished_at = self.db.get_stage_run(failed.id).finished_at
        fixed = self.db.reclassify_stage_run(
            failed.id,
            expected_status="failed",
            status="interrupted",
            error_class="daemon_shutdown",
            error_detail="daemon shutdown interrupted the turn",
            actor="runtime",
            reason="test",
        )
        self.assertEqual((fixed.status, fixed.error_class), ("interrupted", "daemon_shutdown"))
        self.assertEqual(fixed.finished_at, finished_at)
        events = self.db.list_recent_events(
            entity_type="stage_run", entity_id=failed.id,
            event_type="stage_run.reclassified", limit=10,
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["prior_status"], "failed")
        self.assertEqual(events[0].payload["status"], "interrupted")

    def test_migration_38_adds_finalizing_at(self) -> None:
        columns = {
            str(row["name"])
            for row in self.db._conn().execute("PRAGMA table_info(stage_runs)").fetchall()
        }
        self.assertIn("finalizing_at", columns)
        row = self.db._conn().execute(
            "SELECT description FROM schema_migrations WHERE version = 38"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(
            row["description"], "add stage_runs.finalizing_at for watch finalization grace"
        )


class AwaitingMergeStatusTests(unittest.TestCase):
    def test_v38_items_migrate_to_accept_awaiting_merge_with_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v38.db"
            old_ddl = _ITEMS_TABLE_DDL.replace("{table}", "items").replace(
                "'awaiting_merge',", ""
            )
            self.assertNotIn("awaiting_merge", old_ddl)
            raw = sqlite3.connect(str(path))
            try:
                raw.execute(old_ddl)
                raw.execute(
                    "INSERT INTO items (id, track, kind, title, stage, status, version, "
                    "pr_url, shipped_at, created_at, updated_at) VALUES "
                    "('legacy', 'support', 'maintenance', 'Legacy', 'verifying', 'queued', 5, "
                    "'https://github.com/example/repo/pull/9', '', "
                    "'2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
                )
                raw.commit()
                with self.assertRaises(sqlite3.IntegrityError):
                    raw.execute(
                        "INSERT INTO items (id, track, kind, title, stage, status, "
                        "created_at, updated_at) VALUES "
                        "('bad', 'support', 'maintenance', 'Bad', 'verifying', "
                        "'awaiting_merge', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z')"
                    )
                raw.rollback()
            finally:
                raw.close()
            db = FactoryDB(path)
            db.initialize()
            try:
                self.assertTrue(Path(str(path) + ".pre-v39.bak").is_file())
                row = db._conn().execute(
                    "SELECT description FROM schema_migrations WHERE version = 39"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertIn("awaiting_merge", row["description"])
                legacy = db.get_item("legacy")
                assert legacy is not None
                self.assertEqual((legacy.stage, legacy.status, legacy.version), (
                    Stage.VERIFYING, ItemStatus.QUEUED, 5
                ))
                running = db.transition_item(
                    legacy.id,
                    to_status=ItemStatus.RUNNING,
                    expected_status=ItemStatus.QUEUED,
                )
                waiting = db.transition_item(
                    running.id,
                    to_status=ItemStatus.AWAITING_MERGE,
                    expected_status=ItemStatus.RUNNING,
                )
                self.assertIs(waiting.status, ItemStatus.AWAITING_MERGE)
                self.assertIs(waiting.stage, Stage.VERIFYING)
            finally:
                db.close()

    def test_awaiting_merge_clears_shipped_at_and_is_stage_scoped(self) -> None:
        db = FactoryDB(":memory:")
        db.initialize()
        try:
            item = db.create_item(
                kind=ItemKind.MAINTENANCE,
                title="Published PR waits for merge",
                track=Track.SUPPORT,
                stage=Stage.VERIFYING,
                status=ItemStatus.RUNNING,
                pr_url="https://github.com/example/repo/pull/11",
            )
            done = db.transition_item(
                item.id,
                to_stage=Stage.DONE,
                to_status=ItemStatus.DONE,
                expected_status=ItemStatus.RUNNING,
            )
            self.assertTrue(done.shipped_at)
            awaiting = db.reassess_item(
                done.id,
                stage=Stage.VERIFYING,
                status=ItemStatus.AWAITING_MERGE,
                reason="PR #11 is not merged yet",
            )
            self.assertIs(awaiting.status, ItemStatus.AWAITING_MERGE)
            self.assertIs(awaiting.stage, Stage.VERIFYING)
            self.assertEqual(awaiting.shipped_at, "")
            bad = db.create_item(
                kind=ItemKind.MODEL,
                title="Too early to wait for merge",
                track=Track.PRODUCTION,
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            with self.assertRaises(InvalidTransitionError):
                db.reassess_item(
                    bad.id,
                    stage=Stage.FIT_ASSESSMENT,
                    status=ItemStatus.AWAITING_MERGE,
                    reason="invalid stage",
                )
            production = db.create_item(
                kind=ItemKind.MODEL,
                title="Inclusion wait",
                track=Track.PRODUCTION,
                stage=Stage.INCLUSION_ASSESSMENT,
                status=ItemStatus.RUNNING,
                pr_url="https://github.com/example/repo/pull/12",
            )
            shipped = db.transition_item(
                production.id,
                to_stage=Stage.DONE,
                to_status=ItemStatus.DONE,
                expected_status=ItemStatus.RUNNING,
            )
            self.assertTrue(shipped.shipped_at)
            production_wait = db.transition_item(
                shipped.id,
                to_stage=Stage.INCLUSION_ASSESSMENT,
                to_status=ItemStatus.AWAITING_MERGE,
                expected_status=ItemStatus.DONE,
            )
            self.assertEqual(production_wait.shipped_at, "")
            self.assertIs(production_wait.status, ItemStatus.AWAITING_MERGE)
        finally:
            db.close()


class ParentRunIdTests(unittest.TestCase):
    def test_strips_every_leg_shape_the_factory_mints(self) -> None:
        cases = {
            "run-8fcae2b1f3e1": "run-8fcae2b1f3e1",
            "run-8fcae2b1f3e1-a1": "run-8fcae2b1f3e1",
            "run-8fcae2b1f3e1-a2": "run-8fcae2b1f3e1",
            "run-8fcae2b1f3e1-b1": "run-8fcae2b1f3e1",
            "run-8fcae2b1f3e1-b2": "run-8fcae2b1f3e1",
            # support retries append -r<turn> to the stage run
            "run-8fcae2b1f3e1-r2": "run-8fcae2b1f3e1",
            # resolver turns: -i<iteration>, and a re-run of the re-run item -r<turn>-i<iteration>
            "item-d2a9cecb2247-i1": "item-d2a9cecb2247",
            "item-d2a9cecb2247-r2-i1": "item-d2a9cecb2247",
            "item-d2a9cecb2247-review-3-a1": "item-d2a9cecb2247-review-3",
            # a hex suffix can read as a leg on its own; it is still an id
            "run-a61979965754": "run-a61979965754",
            "run-b12345678901": "run-b12345678901",
            "item-a61979965754": "item-a61979965754",
            "run-a61979965754-a1": "run-a61979965754",
            "": "",
        }
        for value, parent in cases.items():
            with self.subTest(value=value):
                self.assertEqual(parent_run_id(value), parent)


class TestServerThreadConnectionTests(unittest.TestCase):
    def test_requests_close_their_handler_thread_db_connection(self) -> None:
        from autofactory.api import FactoryAPI
        from tests.support import FactoryTestServer

        with tempfile.TemporaryDirectory() as td:
            db = FactoryDB(Path(td) / "factory.db")
            db.initialize()
            db.close_thread_connection()
            server = FactoryTestServer(FactoryAPI(db)).start(background=True)
            try:
                for path in ("/api/status", "/api/events?once=1"):
                    with self.subTest(path=path):
                        with urllib.request.urlopen(f"{server.base_url}{path}", timeout=5) as resp:
                            resp.read()
                        deadline = time.monotonic() + 2.0
                        while db._connections and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertFalse(
                            db._connections,
                            f"{path}: handler thread leaked its FactoryDB connection",
                        )
            finally:
                server.stop()
                db.close()


if __name__ == "__main__":
    unittest.main()
