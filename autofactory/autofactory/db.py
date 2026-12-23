"""ACID SQLite WAL state store for autofactory.

All mutable operational state lives outside the git repository worktree in a
single SQLite WAL database (``~/.local/share/autofactory/factory.db``).
Writers acquire ``BEGIN IMMEDIATE`` locks with nested savepoint support,
optimistic CAS checks on item versions, DB-enforced DAG acyclicity, strict gate
isolation (making recursive ``ask-permit-park-ask-*`` rows structurally
impossible), and append-only audit logs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import secrets
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from .config import FleetConfig
from . import repin
from .gaps import (
    fence_removal_needs_confirmation,
    gap_has_future_window,
    gap_lifts,
    recipe_ref,
    validate_gap,
    validate_workload,
    window_at,
)
from .models import (
    ORIGINS,
    RESOLVED_GATE_STATUSES,
    TERMINAL_STAGES,
    TRACK_STAGES,
    TRACK_TRANSITIONS,
    CROSS_TRACK_TRANSITIONS,
    VALID_NODE_COSTS,
    ConflictError,
    CycleError,
    DatabaseError,
    Dependency,
    Event,
    FenceAction,
    FenceAuditEntry,
    Gap,
    GapAuditAction,
    GapAuditEntry,
    GapState,
    Gate,
    GateStatus,
    GateType,
    GateViolationError,
    InvalidTransitionError,
    StageConsumerError,
    Item,
    ItemDeferral,
    ItemKind,
    ItemSource,
    ItemStatus,
    Lease,
    LeasePurpose,
    LicenseStatus,
    Node,
    NodeRole,
    NotFoundError,
    Reclaim,
    Receipt,
    Reservation,
    RunnerKind,
    ScheduledTask,
    Stage,
    StageRun,
    StorageEntry,
    Track,
    TROUBLESHOOTING_ENTRY_STATUSES,
    TROUBLESHOOTING_EXIT_STATUSES,
    WatchFinding,
    WATCH_SEVERITIES,
    WATCH_STATES,
    fold_support_title,
    holding_route_for,
    holding_stage_for,
    http_urls,
    stage_consumer_for,
    normalize_item_budget,
    model_card_url,
    pr_slug,
    utc_now_iso,
)

SCHEMA_VERSION = 41
# A pull request's record state: the reconcile pass's last observation of it.
# ``merged``/``closed`` are terminal and never regress to a live state.
PR_STATES: frozenset[str] = frozenset({"open", "conflicted", "green", "merged", "closed"})
PR_TERMINAL_STATES: frozenset[str] = frozenset({"merged", "closed"})
# A retirement target is a lane name or an arm recipe path.
RETIREMENT_TARGET_KINDS: frozenset[str] = frozenset({"lane", "arm"})
# Backfilled evidence carries the three verdicts a benchmark tree can show.
RECEIPT_HISTORY_VERDICTS: frozenset[str] = frozenset({"healthy", "failed", "unknown"})
# A resume intent is a one-time token a human mints in an interactive surface;
# it is valid for two minutes and exactly one consume.
RESUME_INTENT_TTL_S = 120.0
# An operator-intent token proves a human asked for operator lease priority.
OPERATOR_TOKEN_TTL_S = RESUME_INTENT_TTL_S
# A delegation grant an operator mints for a later agent consume (12 h default).
RESUME_GRANT_TTL_S = 43200.0
MAX_GATE_TIER = 3
# A live merge renews the queue lock once a minute, so a ten-minute lease is
# ten beats of slack and only bounds a row nobody is renewing (a legacy row, or
# one whose holder the platform cannot identify). Where no process signature can
# be read there is no heartbeat guarantee to lean on either, so such a holder
# keeps a lease above the local gate and CI timeouts (about 62 minutes).
MERGE_LOCK_TTL_S = 10 * 60.0
MERGE_LOCK_FALLBACK_TTL_S = 2 * 60 * 60.0
# Local-gate passes are immutable facts with no TTL; a count cap keeps the table
# small, pruned on every write.
GATE_PASS_CACHE_CAP = 200


def _stat_starttime(stat: str) -> str:
    """Field 22 of ``/proc/<pid>/stat``; the comm field may hold spaces/parens."""
    tail = stat.rpartition(")")[2].split()
    return tail[19] if len(tail) > 19 else ""


def _process_signature(pid: int | None = None) -> str:
    """``pid:boot_id:starttime`` for a process, ``""`` where /proc cannot tell."""
    target = os.getpid() if pid is None else int(pid)
    try:
        boot_id = (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        )
        stat = Path(f"/proc/{target}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return ""
    starttime = _stat_starttime(stat)
    if not boot_id or not starttime:
        return ""
    return f"{target}:{boot_id}:{starttime}"


def process_signature() -> str:
    """This process's ``pid:boot_id:starttime``, or ``""`` where /proc cannot tell."""
    return _process_signature()


def _signature_is_live(signature: str) -> bool | None:
    """True live, False dead, None unknown (empty or unreadable: TTL fallback).

    Boot id plus process start time pin the incarnation, so a zombie (state
    ``Z``) or a reused pid after a restart reads dead, not as the old holder.
    """
    text = str(signature or "").strip()
    if not text:
        return None
    parts = text.rsplit(":", 2)
    if len(parts) != 3:
        return None
    pid_text, boot_id, starttime = parts
    try:
        pid = int(pid_text)
        live_boot = (
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        )
    except (OSError, ValueError):
        return None
    if not live_boot:
        return None
    if boot_id.strip() != live_boot:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return False
    tail = stat.rpartition(")")[2].split()
    if len(tail) <= 19:
        return False
    return tail[0] != "Z" and tail[19] == starttime

# Single DDL source for the items table: the v3/v4 migrations rebuild it under a
# temporary name before `_SCHEMA_SQL` runs on an already-created database.
_ITEMS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  track TEXT NOT NULL DEFAULT 'production'
    CHECK(track IN ('production','support','discovery')),
  source TEXT NOT NULL DEFAULT 'operator' CHECK(source IN ('discovery','operator','maintenance')),
  kind TEXT NOT NULL CHECK(kind IN ('model','runtime','combo','repin','maintenance','merge_pr','asset')),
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
    'intake_new','intake_repin','fit_assessment','pre_production',
    'performance_assessment','inclusion_assessment','asset_acquisition',
    'backlog','researching','authoring','verifying','done','retired')),
  status TEXT NOT NULL CHECK(status IN (
    'queued','running','troubleshooting','awaiting_approval','blocked','parked',
    'awaiting_merge','done','retired')),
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
      'fit_assessment','pre_production','performance_assessment',
      'inclusion_assessment','asset_acquisition','done','retired'))
    OR
    (track = 'support' AND stage IN (
      'backlog','researching','authoring','verifying','done','retired'))
    OR
    (track = 'discovery' AND stage IN ('intake_new','intake_repin','retired'))
  )
)
"""

# Single DDL source for the stage_runs table: the v8 migration rebuilds it under
# a temporary name to widen the stage CHECK to support stages, and the same
# rebuild carries the ``watch`` decision stage, the discovery intake stages and
# run kind on an older table. ``discovery`` stays only for historical rows: the
# scout turn never records a stage run, and no item holds that stage any more.
_STAGE_RUNS_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  stage TEXT NOT NULL CHECK(stage IN (
    'discovery','intake_new','intake_repin','fit_assessment','pre_production',
    'performance_assessment','inclusion_assessment','asset_acquisition',
    'backlog','researching','authoring','verifying','done','retired','watch')),
  attempt INTEGER NOT NULL CHECK(attempt >= 1),
  runner_kind TEXT NOT NULL CHECK(runner_kind IN ('omp','ssh_exec','git_pr')),
  run_kind TEXT NOT NULL DEFAULT 'stage' CHECK(run_kind IN ('stage','triage','watch')),
  status TEXT NOT NULL CHECK(length(trim(status)) > 0),
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL DEFAULT '',
  finalizing_at TEXT NOT NULL DEFAULT '',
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

# Migration 33 moved the holding stage onto the discovery track. Every items
# rebuild (each pre-v33 helper and the migration itself) copies rows through
# this mapping, or a legacy row at stage 'discovery' violates the new CHECK.
_LEGACY_DISCOVERY_STAGE_SQL = (
    "CASE WHEN stage = 'discovery' THEN "
    "CASE WHEN kind = 'repin' THEN 'intake_repin' "
    "WHEN source = 'discovery' AND kind IN ('model','runtime','combo') THEN 'intake_new' "
    "ELSE 'backlog' END "
    "ELSE stage END"
)
_LEGACY_DISCOVERY_TRACK_SQL = (
    "CASE WHEN stage = 'discovery' THEN "
    "CASE WHEN kind = 'repin' THEN 'discovery' "
    "WHEN source = 'discovery' AND kind IN ('model','runtime','combo') THEN 'discovery' "
    "ELSE 'support' END "
    "ELSE track END"
)


def _items_copy_sql(
    new_table: str, old_columns: Iterable[str], new_columns: Iterable[str]
) -> str:
    """``INSERT INTO <new_table> SELECT ... FROM items`` with the discovery mapping.

    Columns missing from either table are dropped; a pre-track table gains the
    mapped ``track`` column, and stage/track always come from the mapping.
    """
    new_set = set(new_columns)
    shared = [col for col in old_columns if col in new_set]
    stage_sql = _LEGACY_DISCOVERY_STAGE_SQL
    track_sql = _LEGACY_DISCOVERY_TRACK_SQL
    if "source" not in shared:
        # Pre-v5 tables have no source column; the added default is 'operator'.
        stage_sql = stage_sql.replace("source = 'discovery'", "0 = 1")
        track_sql = track_sql.replace("source = 'discovery'", "0 = 1")
    select = [
        stage_sql
        if col == "stage"
        else track_sql
        if col == "track"
        else col
        for col in shared
    ]
    if "track" not in shared:
        shared.append("track")
        select.append("CASE WHEN stage = 'discovery' THEN 'discovery' ELSE 'production' END")
    return f"INSERT INTO {new_table} ({', '.join(shared)}) SELECT {', '.join(select)} FROM items"

_SCHEMA_SQL = (
    """
CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY,
  applied_at TEXT NOT NULL,
  description TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS active_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS active_clocks (
  scope TEXT NOT NULL,
  clock_key TEXT NOT NULL,
  budget_s REAL,
  accrued_s REAL NOT NULL DEFAULT 0.0 CHECK(accrued_s >= 0.0),
  last_obs REAL NOT NULL,
  running INTEGER NOT NULL DEFAULT 0 CHECK(running IN (0,1)),
  reason TEXT NOT NULL DEFAULT '',
  proc TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (scope, clock_key)
);

CREATE INDEX IF NOT EXISTS idx_active_clocks_scope ON active_clocks(scope, last_obs);
"""
    + _ITEMS_TABLE_DDL.replace("{table}", "items")
    + """;
CREATE INDEX IF NOT EXISTS idx_items_stage_status ON items(stage, status);
CREATE INDEX IF NOT EXISTS idx_items_model_repo ON items(model_repo);
CREATE INDEX IF NOT EXISTS idx_items_delegated_gate
  ON items(json_extract(spec_json, '$.delegation.source_gate_id'));
CREATE UNIQUE INDEX IF NOT EXISTS idx_items_live_asset_key
  ON items(json_extract(spec_json, '$.asset.key'))
  WHERE kind = 'asset' AND stage NOT IN ('done','retired');
CREATE UNIQUE INDEX IF NOT EXISTS idx_items_live_asset_requirement_key
  ON items(json_extract(spec_json, '$.asset.requirement_key'))
  WHERE kind = 'asset' AND stage NOT IN ('done','retired');

CREATE TABLE IF NOT EXISTS dependencies (
  blocker_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  blocked_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  PRIMARY KEY (blocker_id, blocked_id),
  CHECK(blocker_id != blocked_id)
);

CREATE INDEX IF NOT EXISTS idx_dependencies_blocked ON dependencies(blocked_id);

CREATE TRIGGER IF NOT EXISTS trg_dependencies_no_cycle_insert
BEFORE INSERT ON dependencies
BEGIN
  SELECT RAISE(ABORT, 'dependency cycle detected')
  WHERE EXISTS (
    WITH RECURSIVE reachable(node_id) AS (
      SELECT NEW.blocked_id
      UNION
      SELECT d.blocked_id
      FROM dependencies d
      JOIN reachable r ON d.blocker_id = r.node_id
    )
    SELECT 1 FROM reachable WHERE node_id = NEW.blocker_id
  );
END;

CREATE TRIGGER IF NOT EXISTS trg_dependencies_no_update
BEFORE UPDATE ON dependencies
BEGIN
  SELECT RAISE(ABORT, 'dependencies rows are immutable; delete and re-insert');
END;

CREATE TABLE IF NOT EXISTS gates (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  gate_type TEXT NOT NULL CHECK(gate_type IN (
    'post_fit','asset_acquisition','license_unlock',
    'failure_triage','ship_or_retire','unknown_exception')),
  status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','deferred')),
  summary TEXT NOT NULL CHECK(length(trim(summary)) > 0),
  details_json TEXT NOT NULL DEFAULT '{}',
  requested_at TEXT NOT NULL,
  resolved_at TEXT NOT NULL DEFAULT '',
  resolved_by TEXT NOT NULL DEFAULT '',
  decision_note TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_gates_item_status ON gates(item_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_gates_unique_unresolved
  ON gates(item_id, gate_type) WHERE status IN ('pending', 'deferred');

CREATE TRIGGER IF NOT EXISTS trg_gates_no_id_collision_with_items
BEFORE INSERT ON gates
BEGIN
  SELECT RAISE(ABORT, 'gate id must not collide with an item id')
  WHERE EXISTS (SELECT 1 FROM items WHERE id = NEW.id);
  SELECT RAISE(ABORT, 'recursive gate rejected: item_id refers to a gate')
  WHERE EXISTS (SELECT 1 FROM gates WHERE id = NEW.item_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_items_no_id_collision_with_gates
BEFORE INSERT ON items
BEGIN
  SELECT RAISE(ABORT, 'item id must not collide with a gate id')
  WHERE EXISTS (SELECT 1 FROM gates WHERE id = NEW.id);
END;

CREATE TABLE IF NOT EXISTS nodes (
  node_id TEXT PRIMARY KEY CHECK(length(trim(node_id)) > 0),
  role TEXT NOT NULL CHECK(role IN ('head','worker')),
  memory_gib REAL NOT NULL DEFAULT 128.0 CHECK(memory_gib > 0),
  health TEXT NOT NULL DEFAULT 'unknown',
  mem_avail_pct REAL CHECK(mem_avail_pct IS NULL OR (mem_avail_pct >= 0.0 AND mem_avail_pct <= 100.0)),
  beegfs_ok INTEGER CHECK(beegfs_ok IS NULL OR beegfs_ok IN (0,1)),
  running_containers_json TEXT NOT NULL DEFAULT '[]',
  last_probed_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS leases (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
  holder TEXT NOT NULL CHECK(length(trim(holder)) > 0),
  purpose TEXT NOT NULL CHECK(purpose IN ('benchmark','build','manual','fence')),
  node_ids_json TEXT NOT NULL,
  permanent INTEGER NOT NULL DEFAULT 0 CHECK(permanent IN (0,1)),
  workload TEXT NOT NULL DEFAULT '',
  workload_json TEXT NOT NULL DEFAULT '',
  pending_cutover_json TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  window_name TEXT NOT NULL DEFAULT '',
  guardrail_proof_json TEXT NOT NULL DEFAULT '[]',
  launch_meta_json TEXT NOT NULL DEFAULT '{}',
  acquired_at TEXT NOT NULL,
  expires_at REAL,
  released_at TEXT NOT NULL DEFAULT '',
  release_reason TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT 'agent' CHECK(origin IN ('operator','agent')),
  CHECK(
    (purpose = 'fence' AND permanent = 1 AND expires_at IS NULL)
    OR (purpose != 'fence' AND permanent = 0 AND expires_at IS NOT NULL)
  )
);

CREATE INDEX IF NOT EXISTS idx_leases_active ON leases(released_at, permanent, expires_at);

CREATE TABLE IF NOT EXISTS reservations (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  holder TEXT NOT NULL CHECK(length(trim(holder)) > 0),
  reason TEXT NOT NULL DEFAULT '',
  node_ids_json TEXT NOT NULL DEFAULT '[]',
  tp INTEGER NOT NULL DEFAULT 1 CHECK(tp >= 1),
  node_cost INTEGER NOT NULL DEFAULT 1 CHECK(node_cost BETWEEN 1 AND 6),
  count INTEGER NOT NULL DEFAULT 1 CHECK(count >= 1),
  memory_risky INTEGER NOT NULL DEFAULT 0 CHECK(memory_risky IN (0,1)),
  window_name TEXT NOT NULL DEFAULT '',
  purpose TEXT NOT NULL DEFAULT 'manual' CHECK(purpose IN ('benchmark','build','manual')),
  item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
  holder_item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
  lease_ids_json TEXT NOT NULL DEFAULT '[]',
  requested_at TEXT NOT NULL,
  expires_at REAL NOT NULL,
  released_at TEXT NOT NULL DEFAULT '',
  release_reason TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT 'agent' CHECK(origin IN ('operator','agent')),
  fence INTEGER NOT NULL DEFAULT 0 CHECK(fence IN (0,1)),
  workload TEXT NOT NULL DEFAULT '',
  workload_json TEXT NOT NULL DEFAULT '',
  blocked_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_reservations_pending
  ON reservations(released_at, expires_at);

CREATE TABLE IF NOT EXISTS fence_audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  action TEXT NOT NULL CHECK(action IN ('fence','unfence','edit')),
  actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
  node_ids_json TEXT NOT NULL,
  workload TEXT NOT NULL,
  reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
  forced INTEGER NOT NULL DEFAULT 0 CHECK(forced IN (0,1)),
  lease_id TEXT NOT NULL DEFAULT '',
  detail_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TRIGGER IF NOT EXISTS trg_fence_audit_log_no_update
BEFORE UPDATE ON fence_audit_log
BEGIN
  SELECT RAISE(ABORT, 'fence_audit_log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_fence_audit_log_no_delete
BEFORE DELETE ON fence_audit_log
BEGIN
  SELECT RAISE(ABORT, 'fence_audit_log is append-only');
END;

CREATE TABLE IF NOT EXISTS fence_gaps (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  fence_lease_id TEXT NOT NULL REFERENCES leases(id),
  start_at REAL NOT NULL,
  end_at REAL NOT NULL,
  weekdays_json TEXT NOT NULL DEFAULT '[]',
  recur_start TEXT NOT NULL DEFAULT '',
  recur_end TEXT NOT NULL DEFAULT '',
  timezone TEXT NOT NULL DEFAULT '',
  recur_until REAL,
  reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
  creator TEXT NOT NULL CHECK(length(trim(creator)) > 0),
  created_at TEXT NOT NULL,
  cancelled_at TEXT NOT NULL DEFAULT '',
  cancel_reason TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'idle'
    CHECK(state IN ('idle','opening','open','closing','failed')),
  window_start_at REAL,
  window_end_at REAL,
  window_opened_at TEXT NOT NULL DEFAULT '',
  window_closed_at TEXT NOT NULL DEFAULT '',
  last_error TEXT NOT NULL DEFAULT '',
  start_attempts INTEGER NOT NULL DEFAULT 0,
  last_retryable INTEGER NOT NULL DEFAULT 0 CHECK(last_retryable IN (0,1)),
  last_attempt_at REAL NOT NULL DEFAULT 0
);

-- At most one in-flight window per fence. A finished or cancelled gap is
-- history and must not block the next booking; create_gap also refuses a
-- second uncancelled future window (which a static index cannot express).
CREATE UNIQUE INDEX IF NOT EXISTS idx_fence_gaps_active_fence
  ON fence_gaps(fence_lease_id)
  WHERE state IN ('opening','open','closing');
CREATE INDEX IF NOT EXISTS idx_fence_gaps_state ON fence_gaps(state, cancelled_at);

CREATE TABLE IF NOT EXISTS fence_gap_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  gap_id TEXT NOT NULL,
  fence_lease_id TEXT NOT NULL,
  action TEXT NOT NULL CHECK(
    action IN ('created','cancelled','opening','opened','failed',
               'closing','closed','close_failed','loan','missed')
  ),
  scheduled_start REAL,
  scheduled_end REAL,
  observed_at TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT '',
  lease_id TEXT NOT NULL DEFAULT '',
  node_ids_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TRIGGER IF NOT EXISTS trg_fence_gap_audit_no_update
BEFORE UPDATE ON fence_gap_audit
BEGIN
  SELECT RAISE(ABORT, 'fence_gap_audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_fence_gap_audit_no_delete
BEFORE DELETE ON fence_gap_audit
BEGIN
  SELECT RAISE(ABORT, 'fence_gap_audit is append-only');
END;

-- One record per lifecycle step per window makes a retried sweep idempotent.
-- Loan rows are exempt because one window may lend the node to several jobs;
-- failed rows too, because a transport retry is a new attested attempt.
CREATE UNIQUE INDEX IF NOT EXISTS idx_fence_gap_audit_once
  ON fence_gap_audit(gap_id, action, scheduled_start)
  WHERE scheduled_start IS NOT NULL AND action NOT IN ('loan', 'failed');

"""
    + _STAGE_RUNS_TABLE_DDL.replace("{table}", "stage_runs")
    + """;

CREATE INDEX IF NOT EXISTS idx_stage_runs_item ON stage_runs(item_id, started_at);
CREATE INDEX IF NOT EXISTS idx_stage_runs_started ON stage_runs(started_at);

-- A candidate the intake screen refused: terminal, deleted from the queue, and
-- read back by the scout's dedupe so an identical card is never re-offered.
CREATE TABLE IF NOT EXISTS discovery_refusals (
  key TEXT PRIMARY KEY CHECK(length(trim(key)) > 0),
  kind TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  model_repo TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
  detail TEXT NOT NULL DEFAULT '',
  item_id TEXT NOT NULL DEFAULT '',
  at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_discovery_refusals_at ON discovery_refusals(at);

-- One row per tick-driven stage: the pass's cadence guard and its last verdict.
CREATE TABLE IF NOT EXISTS stage_state (
  stage TEXT PRIMARY KEY CHECK(length(trim(stage)) > 0),
  last_started_at TEXT NOT NULL DEFAULT '',
  last_finished_at TEXT NOT NULL DEFAULT '',
  last_outcome TEXT NOT NULL DEFAULT '',
  last_detail TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);

-- Derived spend history: one row per day/week/month bucket. stage_runs stays
-- the raw source of truth; these rows are recomputed from it (absolute values,
-- never increments) so a retried or racing rollup converges on the same number.
CREATE TABLE IF NOT EXISTS spend_rollups (
  bucket TEXT NOT NULL CHECK(bucket IN ('day','week','month')),
  bucket_start TEXT NOT NULL,
  spend_usd REAL NOT NULL DEFAULT 0.0 CHECK(spend_usd >= 0.0),
  reserved_usd REAL NOT NULL DEFAULT 0.0 CHECK(reserved_usd >= 0.0),
  turn_count INTEGER NOT NULL DEFAULT 0 CHECK(turn_count >= 0),
  item_count INTEGER NOT NULL DEFAULT 0 CHECK(item_count >= 0),
  updated_at TEXT NOT NULL,
  PRIMARY KEY (bucket, bucket_start)
);

CREATE INDEX IF NOT EXISTS idx_spend_rollups_start ON spend_rollups(bucket, bucket_start);

CREATE TABLE IF NOT EXISTS receipts (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  stage_run_id TEXT REFERENCES stage_runs(id) ON DELETE SET NULL,
  recipe_path TEXT NOT NULL CHECK(length(trim(recipe_path)) > 0),
  hosts_json TEXT NOT NULL,
  sparkrun_task_id TEXT NOT NULL DEFAULT '',
  image_digest TEXT NOT NULL DEFAULT '',
  model_revision TEXT NOT NULL DEFAULT '',
  ttr_s REAL CHECK(ttr_s IS NULL OR ttr_s >= 0.0),
  boot_verdict TEXT NOT NULL CHECK(length(trim(boot_verdict)) > 0),
  oom_verdict TEXT NOT NULL DEFAULT 'unknown',
  measured INTEGER NOT NULL DEFAULT 0 CHECK(measured IN (0,1)),
  throughput_json TEXT NOT NULL DEFAULT '{}',
  quality_json TEXT NOT NULL DEFAULT '{}',
  metrics_status_json TEXT NOT NULL DEFAULT '{}',
  serve_logs_json TEXT NOT NULL DEFAULT '[]',
  overrides_json TEXT NOT NULL DEFAULT '[]',
  receipt_dir TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_receipts_item ON receipts(item_id, created_at);

-- Evidence the receipt rows never captured: one row per observed benchmark
-- tree (the ``~/benchmarks/<dir>/<stem>`` backfill). Idempotent on the triple,
-- so a second backfill writes nothing.
CREATE TABLE IF NOT EXISTS receipt_history (
  recipe_path TEXT NOT NULL CHECK(length(trim(recipe_path)) > 0),
  observed_at TEXT NOT NULL CHECK(length(trim(observed_at)) > 0),
  verdict TEXT NOT NULL CHECK(verdict IN ('healthy','failed','unknown')),
  source TEXT NOT NULL DEFAULT '',
  pool_used_gb REAL CHECK(pool_used_gb IS NULL OR pool_used_gb >= 0.0),
  backfilled INTEGER NOT NULL DEFAULT 1 CHECK(backfilled IN (0,1)),
  UNIQUE(recipe_path, observed_at, verdict)
);

CREATE INDEX IF NOT EXISTS idx_receipt_history_recipe
  ON receipt_history(recipe_path, observed_at);

CREATE TABLE IF NOT EXISTS reclaims (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
  gate_id TEXT NOT NULL DEFAULT '',
  recipe_path TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL CHECK(kind IN ('container','hf')),
  old_value TEXT NOT NULL CHECK(length(trim(old_value)) > 0),
  old_ref TEXT NOT NULL CHECK(length(trim(old_ref)) > 0),
  new_value TEXT NOT NULL DEFAULT '',
  ship_at TEXT NOT NULL,
  reclaim_state TEXT NOT NULL DEFAULT 'pending'
    CHECK(reclaim_state IN ('pending','reclaimed','failed')),
  node_id TEXT NOT NULL DEFAULT '',
  freed_bytes INTEGER NOT NULL DEFAULT 0 CHECK(freed_bytes >= 0),
  command TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(item_id, gate_id, old_value)
);

CREATE INDEX IF NOT EXISTS idx_reclaims_state ON reclaims(reclaim_state, ship_at);

-- The pool ledger: one append-only row per admitted checkpoint (kind='admit')
-- and per measured free (kind='free'). A free row grants credit only until an
-- admit stamps its paired_id; the unique triple makes a replay write nothing.
CREATE TABLE IF NOT EXISTS storage_ledger (
  id TEXT PRIMARY KEY CHECK(length(trim(id)) > 0),
  created_at TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('admit','free')),
  bytes INTEGER NOT NULL CHECK(bytes >= 0),
  models INTEGER NOT NULL DEFAULT 0 CHECK(models >= 0),
  subject TEXT NOT NULL CHECK(length(trim(subject)) > 0),
  item_id TEXT NOT NULL DEFAULT '',
  paired_id TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  receipt TEXT NOT NULL CHECK(length(trim(receipt)) > 0),
  UNIQUE (kind, subject, receipt)
);

CREATE INDEX IF NOT EXISTS idx_storage_ledger_paired ON storage_ledger(kind, paired_id);

CREATE TABLE IF NOT EXISTS lanes (
  name TEXT PRIMARY KEY CHECK(length(trim(name)) > 0),
  created_at TEXT NOT NULL
);

-- The operator's retirement intent. A hold is a veto on the arm (or lane) row;
-- a selection stamps the batch the next PR carries. One row per target, so both
-- mutations are idempotent upserts.
CREATE TABLE IF NOT EXISTS retirement_choices (
  target_kind TEXT NOT NULL CHECK(target_kind IN ('lane','arm')),
  target TEXT NOT NULL CHECK(length(trim(target)) > 0),
  hold INTEGER NOT NULL DEFAULT 0 CHECK(hold IN (0,1)),
  selected_at TEXT NOT NULL DEFAULT '',
  batch_id TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (target_kind, target)
);

-- One row per pull request the factory published, adopted or saw terminal.
-- state is the reconcile pass's last observation; the merge job stays the drain
-- node, and this record is bookkeeping (owner, head, repair bound, escalation).
-- merged/closed are sticky: terminal_at is stamped once and never cleared.
CREATE TABLE IF NOT EXISTS pull_requests (
  repo TEXT NOT NULL CHECK(length(trim(repo)) > 0),
  number INTEGER NOT NULL CHECK(number > 0),
  item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
  head_branch TEXT NOT NULL DEFAULT '',
  base_branch TEXT NOT NULL DEFAULT 'main',
  head_sha TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'open'
    CHECK(state IN ('open','conflicted','green','merged','closed')),
  gate_verdict TEXT NOT NULL DEFAULT '',
  factory INTEGER NOT NULL DEFAULT 0 CHECK(factory IN (0,1)),
  last_checked_at TEXT NOT NULL DEFAULT '',
  first_seen_at TEXT NOT NULL,
  repair_attempts INTEGER NOT NULL DEFAULT 0 CHECK(repair_attempts >= 0),
  merge_item_id TEXT NOT NULL DEFAULT '',
  owner_basis TEXT NOT NULL DEFAULT '',
  escalation_gate_id TEXT NOT NULL DEFAULT '',
  closed_reason TEXT NOT NULL DEFAULT '',
  terminal_at TEXT NOT NULL DEFAULT '',
  conflict_signature TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (repo, number)
);

CREATE INDEX IF NOT EXISTS idx_pull_requests_item ON pull_requests(item_id);
CREATE INDEX IF NOT EXISTS idx_pull_requests_state
  ON pull_requests(state, last_checked_at);

-- One row: the single-merge-queue lock. A merge job holds it from the rebase
-- through the merge call so two merges can never interleave rebases.
-- holder_proc is pid:boot_id:starttime of the acquiring process: a live holder
-- is never displaced, a dead one (or an empty legacy signature past its TTL) is
-- taken over, and a renewal from the same holder is quiet.
CREATE TABLE IF NOT EXISTS merge_lock (
  id INTEGER PRIMARY KEY CHECK(id = 1),
  holder TEXT NOT NULL CHECK(length(trim(holder)) > 0),
  acquired_at TEXT NOT NULL,
  expires_at REAL NOT NULL,
  holder_proc TEXT NOT NULL DEFAULT ''
);

-- Local-gate passes keyed by the exact tree the gate saw, the base commit it
-- was gated against and the gate-version string. Only passes are stored (a red
-- gate always re-runs); rows are immutable facts, pruned to a count cap on
-- write. An older daemon ignores the table.
CREATE TABLE IF NOT EXISTS gate_pass_cache (
  tree_sha TEXT NOT NULL,
  base_sha TEXT NOT NULL,
  gate_version TEXT NOT NULL,
  pr_number INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (tree_sha, base_sha, gate_version)
);

-- The last repeated dispatch deferral per item. A deferral that repeats with
-- the same reason and blocker set is a wait, not item history: it bumps count
-- and last_seen_at here and the item keeps its version. last_attempt_at gates
-- the dispatch cooldown; a changed fingerprint replaces the row.
CREATE TABLE IF NOT EXISTS item_deferrals (
  item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
  stage TEXT NOT NULL,
  reason TEXT NOT NULL,
  blockers TEXT NOT NULL DEFAULT '',
  count INTEGER NOT NULL DEFAULT 1 CHECK(count >= 1),
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  last_attempt_at REAL NOT NULL DEFAULT 0
);

-- In-daemon periodic work. `name` is the handler key; the row carries the
-- schedule and the last outcome, and `events` carries the history. A run holds
-- claim_holder/claim_proc from claim until finish: a live process signature is
-- never displaced, a dead one is recovered at startup with next_run_at reset.
CREATE TABLE IF NOT EXISTS scheduled_tasks (
  name TEXT PRIMARY KEY CHECK(length(trim(name)) > 0),
  title TEXT NOT NULL CHECK(length(trim(title)) > 0),
  owner TEXT NOT NULL DEFAULT 'operator' CHECK(length(trim(owner)) > 0),
  interval_s INTEGER NOT NULL CHECK(interval_s >= 60),
  -- A fixed-hour task runs once a day at this local ``HH:MM``; '' is an interval task.
  at_hour TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
  timeout_s INTEGER NOT NULL CHECK(timeout_s > 0),
  next_run_at REAL NOT NULL DEFAULT 0,
  last_started_at TEXT NOT NULL DEFAULT '',
  last_finished_at TEXT NOT NULL DEFAULT '',
  last_outcome TEXT NOT NULL DEFAULT '',
  last_detail TEXT NOT NULL DEFAULT '',
  last_duration_s REAL NOT NULL DEFAULT 0,
  failures INTEGER NOT NULL DEFAULT 0 CHECK(failures >= 0),
  claim_holder TEXT NOT NULL DEFAULT '',
  claim_proc TEXT NOT NULL DEFAULT '',
  claim_started_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_due ON scheduled_tasks(enabled, next_run_at);

-- One-time tokens a human mints from an interactive surface (TUI pause screen,
-- board resume button, or a terminal `scheduler resume`) to lift a scheduler
-- pause. The resume endpoint records the actor stored here, never the request's;
-- a token is valid for two minutes and is consumed once. No API mints one.
CREATE TABLE IF NOT EXISTS resume_intents (
  token TEXT PRIMARY KEY CHECK(length(trim(token)) > 0),
  actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
  source TEXT NOT NULL DEFAULT '',
  minted_at TEXT NOT NULL,
  expires_at REAL NOT NULL,
  used_at TEXT NOT NULL DEFAULT '',
  grant_id TEXT NOT NULL DEFAULT '',
  instruction TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_resume_intents_expiry ON resume_intents(expires_at);

-- One-time operator-intent tokens: the only way a request earns operator
-- priority on a lease. A human at a terminal or board mints one from this
-- store; the API's own loopback origin never grants it, so any same-user
-- process that merely posts to /api/leases gets an agent hold and an audited
-- refusal. Valid for two minutes, consumed once.
CREATE TABLE IF NOT EXISTS operator_tokens (
  token TEXT PRIMARY KEY CHECK(length(trim(token)) > 0),
  actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
  source TEXT NOT NULL DEFAULT '',
  minted_at TEXT NOT NULL,
  expires_at REAL NOT NULL,
  used_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_operator_tokens_expiry ON operator_tokens(expires_at);

-- Findings raised by the headless watch pass. ``key`` is a content signature, so
-- a repeat sighting updates one row and a changed signature opens a new key; the
-- daemon is the only writer, and a row closes when its detector stops firing.
CREATE TABLE IF NOT EXISTS watch_findings (
  key TEXT PRIMARY KEY CHECK(length(trim(key)) > 0),
  detector TEXT NOT NULL CHECK(length(trim(detector)) > 0),
  severity TEXT NOT NULL CHECK(severity IN ('info','warn','critical')),
  subject TEXT NOT NULL CHECK(length(trim(subject)) > 0),
  evidence_json TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL CHECK(state IN ('open','quiet','repaired','escalated','stale','closed')),
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  action TEXT NOT NULL DEFAULT '',
  action_at TEXT NOT NULL DEFAULT '',
  agent_run_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_watch_findings_state ON watch_findings(state, last_seen);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  entity_type TEXT NOT NULL CHECK(length(trim(entity_type)) > 0),
  entity_id TEXT NOT NULL CHECK(length(trim(entity_id)) > 0),
  event_type TEXT NOT NULL CHECK(length(trim(event_type)) > 0),
  actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
  payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_events_entity ON events(entity_type, entity_id, id);

CREATE TRIGGER IF NOT EXISTS trg_events_no_update
BEFORE UPDATE ON events
BEGIN
  SELECT RAISE(ABORT, 'events is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_events_no_delete
BEFORE DELETE ON events
BEGIN
  SELECT RAISE(ABORT, 'events is append-only');
END;
"""
)

_UPDATABLE_ITEM_FIELDS = frozenset(
    {
        "title",
        "model_repo",
        "model_revision",
        "runtime_name",
        "target_lane",
        "recipe_path",
        "node_cost",
        "tp",
        "pp",
        "memory_risky",
        "license_status",
        "priority_tier",
        "estimate_h",
        "retry_count",
        "last_error_sig",
        "next_retry_at",
        "pr_branch",
        "pr_url",
        "spec",
        "fit",
        "inclusion",
    }
)


def validate_lane_name(name: str) -> str:
    """Lane names become a ``recipes/<lane>/`` directory, so they are a strict path component."""
    clean = name.strip()
    if len(clean) > 64 or re.fullmatch(r"[a-z0-9][a-z0-9._-]*", clean) is None:
        raise ValueError("lane name must be 1-64 chars matching ^[a-z0-9][a-z0-9._-]*$")
    return clean


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _retirement_kind(target_kind: str) -> str:
    kind = str(target_kind or "").strip()
    if kind not in RETIREMENT_TARGET_KINDS:
        raise ValueError(f"target_kind must be one of {sorted(RETIREMENT_TARGET_KINDS)}")
    return kind


def _retirement_target(target_kind: str, target: str) -> tuple[str, str]:
    kind = _retirement_kind(target_kind)
    clean = str(target or "").strip()
    if not clean:
        raise ValueError("retirement target must be non-empty")
    return kind, clean


# A run id's legs: perf boots append -a1/-b2, support retries -r2, and a
# resolver turn -r2-i1 (the -r suffix belongs to the item it re-ran).
_LEG_SUFFIX = re.compile(r"-(?:[abri])\d+$")
# Every minted id is "<prefix>-<12 hex>". A hex suffix can read as a leg on its
# own ("run-a61979965754"), so a strip is only real if an id survives it.
_MINTED_ID = re.compile(r"(?:run|item)-[0-9a-f]{12}")


def parent_run_id(value: str) -> str:
    """The stage run that owns an item, with any boot/turn leg suffix stripped.

    ``run-abc-a1``, ``run-abc-r2`` and ``item-abc-r2-i1`` all name children of
    the run (or item) that owns the item, so every run-id comparison uses this.
    """
    clean = str(value or "")
    while True:
        stripped = _LEG_SUFFIX.sub("", clean)
        if stripped == clean or _MINTED_ID.match(stripped) is None:
            return clean
        clean = stripped


def _dump_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _load_json_dict(raw: str) -> dict[str, Any]:
    parsed = json.loads(raw) if raw else {}
    if not isinstance(parsed, dict):
        raise DatabaseError(f"expected JSON object, got {type(parsed).__name__}")
    return parsed


def _load_json_list(raw: str) -> list[Any]:
    parsed = json.loads(raw) if raw else []
    if not isinstance(parsed, list):
        raise DatabaseError(f"expected JSON array, got {type(parsed).__name__}")
    return parsed


def _row_to_item(row: sqlite3.Row) -> Item:
    return Item(
        id=row["id"],
        kind=ItemKind(row["kind"]),
        title=row["title"],
        track=Track(row["track"]),
        model_repo=row["model_repo"],
        model_revision=row["model_revision"],
        runtime_name=row["runtime_name"],
        target_lane=row["target_lane"],
        recipe_path=row["recipe_path"],
        node_cost=int(row["node_cost"]),
        tp=int(row["tp"]),
        pp=int(row["pp"]),
        memory_risky=bool(row["memory_risky"]),
        license_status=LicenseStatus(row["license_status"]),
        priority_tier=int(row["priority_tier"]),
        estimate_h=float(row["estimate_h"]),
        stage=Stage(row["stage"]),
        status=ItemStatus(row["status"]),
        retry_count=int(row["retry_count"]),
        last_error_sig=row["last_error_sig"],
        next_retry_at=float(row["next_retry_at"]),
        pr_branch=row["pr_branch"],
        pr_url=row["pr_url"],
        spec=_load_json_dict(row["spec_json"]),
        fit=_load_json_dict(row["fit_json"]),
        inclusion=_load_json_dict(row["inclusion_json"]),
        version=int(row["version"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        source=ItemSource(row["source"]),
        shipped_at=row["shipped_at"],
        dismissed_at=row["dismissed_at"],
    )


def _row_to_dependency(row: sqlite3.Row) -> Dependency:
    return Dependency(
        blocker_id=row["blocker_id"],
        blocked_id=row["blocked_id"],
        created_at=row["created_at"],
    )


def _row_to_gate(row: sqlite3.Row) -> Gate:
    return Gate(
        id=row["id"],
        item_id=row["item_id"],
        gate_type=GateType(row["gate_type"]),
        status=GateStatus(row["status"]),
        summary=row["summary"],
        details=_load_json_dict(row["details_json"]),
        requested_at=row["requested_at"],
        resolved_at=row["resolved_at"],
        resolved_by=row["resolved_by"],
        decision_note=row["decision_note"],
    )


def _row_to_node(row: sqlite3.Row) -> Node:
    beegfs_raw = row["beegfs_ok"]
    return Node(
        node_id=row["node_id"],
        role=NodeRole(row["role"]),
        memory_gib=float(row["memory_gib"]),
        health=row["health"],
        mem_avail_pct=None if row["mem_avail_pct"] is None else float(row["mem_avail_pct"]),
        beegfs_ok=None if beegfs_raw is None else bool(beegfs_raw),
        running_containers=tuple(str(c) for c in _load_json_list(row["running_containers_json"])),
        last_probed_at=row["last_probed_at"],
    )


def _row_to_lease(row: sqlite3.Row) -> Lease:
    return Lease(
        id=row["id"],
        item_id=row["item_id"],
        holder=row["holder"],
        purpose=LeasePurpose(row["purpose"]),
        node_ids=tuple(str(n) for n in _load_json_list(row["node_ids_json"])),
        permanent=bool(row["permanent"]),
        workload=row["workload"],
        workload_spec=_load_json_dict(row["workload_json"]),
        pending_cutover=(
            _load_json_dict(row["pending_cutover_json"])
            if "pending_cutover_json" in row.keys()
            else {}
        ),
        reason=row["reason"],
        window_name=row["window_name"],
        guardrail_proof=tuple(_load_json_list(row["guardrail_proof_json"])),
        launch_meta=_load_json_dict(row["launch_meta_json"]),
        acquired_at=row["acquired_at"],
        expires_at=None if row["expires_at"] is None else float(row["expires_at"]),
        released_at=row["released_at"],
        release_reason=row["release_reason"],
        origin=row["origin"],
    )


def _row_to_deferral(row: sqlite3.Row) -> ItemDeferral:
    return ItemDeferral(
        item_id=row["item_id"],
        stage=row["stage"],
        reason=row["reason"],
        blockers=row["blockers"],
        count=int(row["count"]),
        first_seen_at=row["first_seen_at"],
        last_seen_at=row["last_seen_at"],
        last_attempt_at=float(row["last_attempt_at"] or 0.0),
    )


def _row_to_reservation(row: sqlite3.Row) -> Reservation:
    return Reservation(
        id=row["id"],
        holder=row["holder"],
        reason=row["reason"],
        node_ids=tuple(str(n) for n in _load_json_list(row["node_ids_json"])),
        tp=int(row["tp"]),
        node_cost=int(row["node_cost"]),
        count=int(row["count"]),
        memory_risky=bool(row["memory_risky"]),
        window_name=row["window_name"],
        purpose=LeasePurpose(row["purpose"]),
        item_id=row["item_id"],
        holder_item_id=row["holder_item_id"],
        lease_ids=tuple(str(lease_id) for lease_id in _load_json_list(row["lease_ids_json"])),
        requested_at=row["requested_at"],
        expires_at=float(row["expires_at"]),
        released_at=row["released_at"],
        release_reason=row["release_reason"],
        actor=row["actor"],
        origin=row["origin"],
        fence=bool(row["fence"]),
        workload=row["workload"],
        workload_spec=_load_json_dict(row["workload_json"]),
        blocked_reason=row["blocked_reason"],
    )


def _row_to_fence_audit(row: sqlite3.Row) -> FenceAuditEntry:
    return FenceAuditEntry(
        id=int(row["id"]),
        ts=row["ts"],
        action=FenceAction(row["action"]),
        actor=row["actor"],
        node_ids=tuple(str(n) for n in _load_json_list(row["node_ids_json"])),
        workload=row["workload"],
        reason=row["reason"],
        forced=bool(row["forced"]),
        lease_id=row["lease_id"],
        detail=_load_json_dict(row["detail_json"]),
    )


def _row_to_gap(row: sqlite3.Row) -> Gap:
    return Gap(
        id=row["id"],
        fence_lease_id=row["fence_lease_id"],
        start_at=float(row["start_at"]),
        end_at=float(row["end_at"]),
        reason=row["reason"],
        creator=row["creator"],
        created_at=row["created_at"],
        weekdays=tuple(int(day) for day in _load_json_list(row["weekdays_json"])),
        recur_start=row["recur_start"],
        recur_end=row["recur_end"],
        timezone=row["timezone"],
        recur_until=None if row["recur_until"] is None else float(row["recur_until"]),
        cancelled_at=row["cancelled_at"],
        cancel_reason=row["cancel_reason"],
        state=GapState(row["state"]),
        window_start_at=None
        if row["window_start_at"] is None
        else float(row["window_start_at"]),
        window_end_at=None if row["window_end_at"] is None else float(row["window_end_at"]),
        window_opened_at=row["window_opened_at"],
        window_closed_at=row["window_closed_at"],
        last_error=row["last_error"],
        start_attempts=int(row["start_attempts"]),
        last_retryable=bool(row["last_retryable"]),
        last_attempt_at=float(row["last_attempt_at"]),
    )


def _row_to_gap_audit(row: sqlite3.Row) -> GapAuditEntry:
    return GapAuditEntry(
        id=int(row["id"]),
        gap_id=row["gap_id"],
        fence_lease_id=row["fence_lease_id"],
        ts=row["ts"],
        action=GapAuditAction(row["action"]),
        scheduled_start=None
        if row["scheduled_start"] is None
        else float(row["scheduled_start"]),
        scheduled_end=None if row["scheduled_end"] is None else float(row["scheduled_end"]),
        observed_at=row["observed_at"],
        detail=row["detail"],
        actor=row["actor"],
        lease_id=row["lease_id"],
        node_ids=tuple(str(n) for n in _load_json_list(row["node_ids_json"])),
    )


def _row_to_stage_run(row: sqlite3.Row) -> StageRun:
    return StageRun(
        id=row["id"],
        item_id=row["item_id"],
        stage=Stage(row["stage"]),
        attempt=int(row["attempt"]),
        runner_kind=RunnerKind(row["runner_kind"]),
        run_kind=str(row["run_kind"] if "run_kind" in row.keys() else "stage"),
        status=row["status"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        finalizing_at=str(
            row["finalizing_at"] if "finalizing_at" in row.keys() else ""
        ),
        cost_usd=float(row["cost_usd"]),
        tokens_in=int(row["tokens_in"]),
        tokens_out=int(row["tokens_out"]),
        model=str(row["model"] if "model" in row.keys() else ""),
        provider=str(row["provider"] if "provider" in row.keys() else ""),
        output=_load_json_dict(row["output_json"]),
        log_path=row["log_path"],
        error_class=row["error_class"],
        error_detail=row["error_detail"],
    )


def _row_to_receipt(row: sqlite3.Row) -> Receipt:
    return Receipt(
        id=row["id"],
        item_id=row["item_id"],
        stage_run_id=row["stage_run_id"],
        recipe_path=row["recipe_path"],
        hosts=tuple(str(h) for h in _load_json_list(row["hosts_json"])),
        sparkrun_task_id=row["sparkrun_task_id"],
        image_digest=row["image_digest"],
        model_revision=row["model_revision"],
        ttr_s=None if row["ttr_s"] is None else float(row["ttr_s"]),
        boot_verdict=row["boot_verdict"],
        oom_verdict=row["oom_verdict"],
        measured=bool(row["measured"]),
        throughput=_load_json_dict(row["throughput_json"]),
        quality=_load_json_dict(row["quality_json"]),
        metrics_status=_load_json_dict(row["metrics_status_json"]),
        serve_logs=tuple(str(p) for p in _load_json_list(row["serve_logs_json"])),
        overrides=tuple(
            str(o) for o in _load_json_list(row["overrides_json"] if "overrides_json" in row.keys() else "[]")
        ),
        receipt_dir=row["receipt_dir"],
        created_at=row["created_at"],
    )


def _row_to_reclaim(row: sqlite3.Row) -> Reclaim:
    return Reclaim(
        id=row["id"],
        item_id=row["item_id"],
        gate_id=row["gate_id"],
        recipe_path=row["recipe_path"],
        kind=row["kind"],
        old_value=row["old_value"],
        old_ref=row["old_ref"],
        new_value=row["new_value"],
        ship_at=row["ship_at"],
        reclaim_state=row["reclaim_state"],
        node_id=row["node_id"],
        freed_bytes=int(row["freed_bytes"]),
        command=row["command"],
        error=row["error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        id=int(row["id"]),
        ts=row["ts"],
        entity_type=row["entity_type"],
        entity_id=row["entity_id"],
        event_type=row["event_type"],
        actor=row["actor"],
        payload=_load_json_dict(row["payload_json"]),
    )


def _row_to_scheduled_task(row: sqlite3.Row) -> ScheduledTask:
    return ScheduledTask(
        name=row["name"],
        title=row["title"],
        owner=row["owner"],
        interval_s=int(row["interval_s"]),
        at_hour=str(row["at_hour"] or ""),
        enabled=bool(row["enabled"]),
        timeout_s=int(row["timeout_s"]),
        next_run_at=float(row["next_run_at"]),
        last_started_at=row["last_started_at"],
        last_finished_at=row["last_finished_at"],
        last_outcome=row["last_outcome"],
        last_detail=row["last_detail"],
        last_duration_s=float(row["last_duration_s"]),
        failures=int(row["failures"]),
        claim_holder=row["claim_holder"],
        claim_proc=row["claim_proc"],
        claim_started_at=row["claim_started_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_watch_finding(row: sqlite3.Row) -> WatchFinding:
    return WatchFinding(
        key=row["key"],
        detector=row["detector"],
        severity=row["severity"],
        subject=row["subject"],
        evidence=_load_json_dict(row["evidence_json"]),
        state=row["state"],
        first_seen=row["first_seen"],
        last_seen=row["last_seen"],
        action=row["action"],
        action_at=row["action_at"],
        agent_run_id=row["agent_run_id"],
    )


def _row_to_storage_entry(row: sqlite3.Row) -> StorageEntry:
    return StorageEntry(
        id=row["id"],
        created_at=row["created_at"],
        kind=row["kind"],
        bytes=int(row["bytes"]),
        models=int(row["models"]),
        subject=row["subject"],
        item_id=row["item_id"],
        paired_id=row["paired_id"],
        note=row["note"],
        receipt=row["receipt"],
    )


def _validate_track_stage(track: Track, stage: Stage) -> None:
    if stage not in TRACK_STAGES[track]:
        raise InvalidTransitionError(
            f"stage '{stage.value}' is not part of the {track.value} track"
        )


def _gate_block_payload(
    conn: sqlite3.Connection,
    item_id: str,
    gate_row: sqlite3.Row,
    target_stage: Stage,
    target_status: ItemStatus,
) -> dict[str, Any]:
    """Why an unresolved gate blocks this transition, naming the delegated support work."""
    details = _load_json_dict(gate_row["details_json"]) if gate_row["details_json"] else {}
    handling = details.get("agent_handling") if isinstance(details, dict) else None
    support_id = str(handling.get("support_item_id") or "") if isinstance(handling, dict) else ""
    support = None
    if support_id:
        support = conn.execute(
            "SELECT id, stage, status, retry_count, updated_at FROM items WHERE id = ?",
            (support_id,),
        ).fetchone()
    if support is None:
        support = conn.execute(
            "SELECT id, stage, status, retry_count, updated_at FROM items "
            "WHERE track = 'support' AND stage NOT IN ('done', 'retired') "
            "AND json_extract(spec_json, '$.delegation.source_gate_id') = ? "
            "ORDER BY created_at DESC LIMIT 1",
            (gate_row["id"],),
        ).fetchone()

    def _age_s(ts: str) -> int:
        try:
            then = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return 0
        return max(0, int((datetime.now(timezone.utc) - then).total_seconds()))

    payload: dict[str, Any] = {
        "item_id": item_id,
        "gate_id": gate_row["id"],
        "gate_type": gate_row["gate_type"],
        "gate_status": gate_row["status"],
        "gate_age_s": _age_s(gate_row["requested_at"]),
        "target": f"{target_stage.value}/{target_status.value}",
    }
    if support is not None:
        payload["support_item"] = {
            "id": support["id"],
            "stage": support["stage"],
            "status": support["status"],
            "retry_count": int(support["retry_count"]),
            "waiting_s": _age_s(support["updated_at"]),
        }
        payload["reason"] = (
            f"the factory is handling this gate through support item {support['id']} "
            f"({support['stage']}/{support['status']}, "
            f"{payload['support_item']['waiting_s']}s in state)"
        )
    else:
        payload["reason"] = (
            f"the {gate_row['gate_type']} gate needs a decision before this work can run"
        )
    return payload


def _validate_stage_status_pair(stage: Stage, status: ItemStatus) -> None:
    if stage is Stage.DONE and status is not ItemStatus.DONE:
        raise InvalidTransitionError("stage 'done' requires status 'done'")
    if status is ItemStatus.DONE and stage is not Stage.DONE:
        raise InvalidTransitionError("status 'done' requires stage 'done'")
    if stage is Stage.RETIRED and status is not ItemStatus.RETIRED:
        raise InvalidTransitionError("stage 'retired' requires status 'retired'")
    if status is ItemStatus.RETIRED and stage is not Stage.RETIRED:
        raise InvalidTransitionError("status 'retired' requires stage 'retired'")
    if status is ItemStatus.AWAITING_MERGE and stage not in {
        Stage.INCLUSION_ASSESSMENT,
        Stage.VERIFYING,
    }:
        raise InvalidTransitionError(
            "status 'awaiting_merge' requires inclusion_assessment or verifying"
        )


def _pull_request_number(url: str) -> int | None:
    """The number in a GitHub pull-request URL, or ``None`` for any other text."""
    match = re.search(r"/pull/(\d+)", str(url or ""))
    return int(match.group(1)) if match else None


def _recorded_pr_number(item: Item) -> int | None:
    """The PR number the item's own records carry, if any."""
    top = _pull_request_number(item.pr_url)
    if top is not None:
        return top
    spec = item.spec if isinstance(item.spec, dict) else {}
    support = spec.get("support") if isinstance(spec.get("support"), dict) else {}
    artifacts = support.get("artifacts") if isinstance(support.get("artifacts"), dict) else {}
    return _pull_request_number(str(artifacts.get("pr_url") or ""))


def _item_claims_pr(item: Item, number: int) -> bool:
    """True when the item's records own this PR.

    A support item keeps its PR in ``spec.support.artifacts.pr_url`` even when a
    later turn forgot the top-level ``pr_url``; both are authoritative. An item
    with no recorded URL at all is accepted so a branch/body link can queue it.
    """
    recorded = _recorded_pr_number(item)
    return recorded == number or recorded is None


def _repin_retire_outcome(item: Item) -> dict[str, Any] | None:
    """The retire verdict a delegated re-pin card carries, when it has one."""
    spec = item.spec if isinstance(item.spec, Mapping) else {}
    block = spec.get("repin")
    outcome = block.get("outcome") if isinstance(block, Mapping) else None
    if not isinstance(outcome, Mapping):
        return None
    if str(outcome.get("verdict") or "") != "retire":
        return None
    return dict(outcome)


class FactoryDB:
    """Thread-safe SQLite WAL state store for autofactory."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        item_budget_defaults: Mapping[str, Any] | None = None,
        item_budget_provider: Any = None,
        read_only: bool = False,
    ) -> None:
        self._raw_path = str(db_path)
        self._is_memory = self._raw_path == ":memory:"
        self._read_only = bool(read_only) and not self._is_memory
        self.db_path = Path(self._raw_path) if not self._is_memory else Path(":memory:")
        self.item_budget_defaults = normalize_item_budget(fallback=item_budget_defaults)
        # Read live so a Budget-tab edit applies to the next item creation.
        self.item_budget_provider = item_budget_provider
        # The live gate autonomy policy, read when a gate is about to be written
        # (see autonomy.creation_decision). None keeps today's pending-gate path.
        self.gate_creation_policy: Any = None
        # Technical self-repair policy; FactoryRuntime.from_config overrides these
        # from [gates], and a bare FactoryDB keeps the documented defaults.
        self.technical_self_resolve = True
        self.self_repair_limit = 3
        self.technical_park_on_exhaustion = True
        self._local = threading.local()
        self._conn_lock = threading.Lock()
        self._connections: set[sqlite3.Connection] = set()

    def _provider_budget(self, track: str) -> Mapping[str, Any]:
        """The live budget document's answer for one new card, if any.

        The provider may return the pair alone or with an ``origin`` level name.
        """
        provider = self.item_budget_provider
        if provider is None:
            return {}
        try:
            provided = provider(track)
        except TypeError:
            # shortcut: 0-arg providers (api.py/cli.py) until the surfaces PR moves them
            try:
                provided = provider()
            except Exception:  # noqa: BLE001 - a broken provider falls back to config
                provided = None
        except Exception:  # noqa: BLE001 - a broken provider falls back to config
            provided = None
        return provided if isinstance(provided, Mapping) else {}

    def _resolved_item_budget_defaults(self, track: str = "") -> tuple[dict[str, float], str]:
        """Creation's pair and origin: the live document, else the config default."""
        provided = self._provider_budget(track)
        if provided:
            try:
                return (
                    normalize_item_budget(fallback=provided),
                    str(provided.get("origin") or "factory"),
                )
            except ValueError:
                pass
        return dict(self.item_budget_defaults), "factory"

    def _open_connection(self) -> sqlite3.Connection:
        if self._read_only:
            conn = sqlite3.connect(
                f"file:{self._raw_path}?mode=ro",
                uri=True,
                timeout=5.0,
                isolation_level=None,
                check_same_thread=True,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            with self._conn_lock:
                self._connections.add(conn)
            return conn
        if not self._is_memory:
            parent = self.db_path.parent
            parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        conn = sqlite3.connect(
            self._raw_path,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=True,
        )
        if not self._is_memory:
            try:
                os.chmod(self.db_path, 0o600)
            except OSError as exc:
                conn.close()
                raise DatabaseError(f"cannot secure SQLite database file {self.db_path}: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = FULL")
        if not self._is_memory:
            mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                conn.close()
                raise DatabaseError(f"failed to enable SQLite WAL mode, got {mode!r}")
        with self._conn_lock:
            self._connections.add(conn)
        return conn

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._open_connection()
            self._local.conn = conn
            self._local.tx_depth = 0
        return conn

    def _migrate_items_node_cost_domain(self, conn: sqlite3.Connection) -> None:
        """Rebuild items to widen its node_cost CHECK on a pre-v3 database."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()
        if row is None or "node_cost IN (1,2,4)" not in str(row["sql"]):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        f"items node_cost migration left {len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_items_tracks(self, conn: sqlite3.Connection) -> None:
        """Rebuild a pre-v4 items table with the track column and per-track stage CHECK."""
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns or "track" in old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        f"items track migration left {len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_items_source_shipped(self, conn: sqlite3.Connection) -> None:
        """Add source/shipped_at to a pre-v5 items table and backfill shipped timestamps."""
        columns = {str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()}
        if not columns:
            return
        with self.transaction() as c:
            if "source" not in columns:
                c.execute(
                    "ALTER TABLE items ADD COLUMN source TEXT NOT NULL DEFAULT 'operator' "
                    "CHECK(source IN ('discovery','operator','maintenance'))"
                )
            if "shipped_at" not in columns:
                c.execute("ALTER TABLE items ADD COLUMN shipped_at TEXT NOT NULL DEFAULT ''")
            c.execute(
                "UPDATE items SET shipped_at = updated_at WHERE stage = 'done' AND shipped_at = ''"
            )

    def _migrate_items_status_domain(self, conn: sqlite3.Connection) -> None:
        """Rebuild an items table whose status CHECK predates ``troubleshooting``."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()
        if row is None or "troubleshooting" in str(row["sql"]):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        f"items status migration left {len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_items_kind_merge_pr(self, conn: sqlite3.Connection) -> None:
        """Rebuild an items table whose kind CHECK omits the merge job kind."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()
        if row is None or "merge_pr" in str(row["sql"]):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        f"items kind migration left {len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_items_discovery_track(self, conn: sqlite3.Connection) -> None:
        """Rebuild items onto the discovery track (migration 33).

        A production card at the old single holding stage ``discovery`` becomes a
        discovery-track card at ``intake_repin`` (kind repin) or ``intake_new``;
        everything else keeps its track and stage.
        """
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()
        if row is None or "intake_new" in str(row["sql"]):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        "items discovery-track migration left "
                        f"{len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_items_asset_acquisition(self, conn: sqlite3.Connection) -> None:
        """Rebuild items to admit the asset kind and asset_acquisition stage (migration 37)."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()
        sql = str(row["sql"]) if row is not None else ""
        if row is None or ("'asset'" in sql and "'asset_acquisition'" in sql):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        "items asset-acquisition migration left "
                        f"{len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _needs_awaiting_merge_status(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()
        return row is not None and "awaiting_merge" not in str(row["sql"])

    def _backup_before_v39(self, conn: sqlite3.Connection) -> Path | None:
        """Write a consistent pre-migration copy beside the database file."""
        if self._is_memory:
            return None
        backup = self.db_path.with_name(self.db_path.name + ".pre-v39.bak")
        if backup.exists():
            return backup
        try:
            dest = sqlite3.connect(str(backup))
            try:
                conn.backup(dest)
            finally:
                dest.close()
        except sqlite3.Error:
            # A backup that cannot be proven stops the migration; restore is
            # the rollback path named in the change plan.
            raise DatabaseError(
                f"cannot write pre-v39 migration backup {backup}"
            )
        return backup

    def _migrate_items_awaiting_merge_status(self, conn: sqlite3.Connection) -> None:
        """Rebuild items to admit the ``awaiting_merge`` status (migration 39)."""
        if not self._needs_awaiting_merge_status(conn):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(items)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute("DROP TRIGGER IF EXISTS trg_gates_no_id_collision_with_items")
                c.execute(_ITEMS_TABLE_DDL.replace("{table}", "items_new"))
                new_columns = [
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(items_new)").fetchall()
                ]
                c.execute(_items_copy_sql("items_new", old_columns, new_columns))
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        "items awaiting-merge status migration left "
                        f"{len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_orphaned_intake_cards(self, conn: sqlite3.Connection) -> int:
        """Route every non-terminal card with no stage consumer (migration 36)."""
        rows = conn.execute(
            """
            SELECT id, track, stage, kind, source, status, spec_json
            FROM items
            WHERE stage NOT IN ('done','retired')
            ORDER BY created_at, id
            """
        ).fetchall()
        migrated = 0
        for row in rows:
            item_id = str(row["id"])
            track = str(row["track"])
            stage = str(row["stage"])
            kind = str(row["kind"])
            source = str(row["source"])
            status = str(row["status"])
            if status in {"done", "retired"}:
                continue
            spec = json.loads(str(row["spec_json"] or "{}") or "{}")
            if kind == "repin":
                code = repin.trigger_error(spec)
                if code in {repin.NO_TRIGGER, repin.INVALID_TRIGGER}:
                    current = self.get_item(item_id)
                    if current is not None:
                        from . import repin_ingest

                        repin_ingest.retire_repin_card(
                            self,
                            current,
                            code=code,
                            detail=repin.trigger_detail(code),
                            note=f"migration 36: {repin.trigger_detail(code)}",
                            trigger=repin.trigger_of(spec),
                            actor="migration36",
                        )
                    self._insert_event(
                        conn,
                        "item",
                        item_id,
                        "item.migrated",
                        "migration36",
                        {
                            "old_track": track,
                            "old_stage": stage,
                            "to_track": "discovery",
                            "to_stage": "retired",
                            "reason": code,
                        },
                    )
                    migrated += 1
                    continue
            if stage_consumer_for(track, stage, kind, source):
                continue
            if kind == "repin":
                to_track, to_stage, reason = "discovery", "intake_repin", "repin_route"
            elif source == "discovery" and kind in {"model", "runtime", "combo"}:
                to_track, to_stage, reason = "discovery", "intake_new", "holding_route"
            else:
                to_track, to_stage = "support", "backlog"
                if source != "discovery":
                    reason = "source_not_selected"
                elif kind == "merge_pr":
                    reason = "merge_lane"
                else:
                    reason = "kind_not_supported"
            now = utc_now_iso()
            conn.execute(
                """
                UPDATE items
                SET track = ?, stage = ?, status = 'queued',
                    next_retry_at = 0, updated_at = ?, version = version + 1
                WHERE id = ?
                """,
                (to_track, to_stage, now, item_id),
            )
            self._insert_event(
                conn,
                "item",
                item_id,
                "item.migrated",
                "migration36",
                {
                    "old_track": track,
                    "old_stage": stage,
                    "to_track": to_track,
                    "to_stage": to_stage,
                    "reason": reason,
                },
            )
            migrated += 1
        return migrated

    def _migrate_stage_runs_support_stages(self, conn: sqlite3.Connection) -> None:
        """Rebuild a stage_runs table whose CHECK omits support, watch or intake stages."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'stage_runs'"
        ).fetchone()
        sql = str(row["sql"]) if row is not None else ""
        # Every widened value must be present: a v8 table already carries the
        # support stages, and migration 33 adds the discovery intake stages
        # while keeping ``discovery`` for historical rows.
        if row is None or (
            "'backlog'" in sql
            and "'watch'" in sql
            and "'intake_new'" in sql
            and "'asset_acquisition'" in sql
        ):
            return
        old_columns = [
            str(r["name"]) for r in conn.execute("PRAGMA table_info(stage_runs)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                c.execute(_STAGE_RUNS_TABLE_DDL.replace("{table}", "stage_runs_new"))
                new_columns = {
                    str(r["name"])
                    for r in c.execute("PRAGMA table_info(stage_runs_new)").fetchall()
                }
                shared = [col for col in old_columns if col in new_columns]
                column_list = ", ".join(shared)
                c.execute(
                    f"INSERT INTO stage_runs_new ({column_list}) "
                    f"SELECT {column_list} FROM stage_runs"
                )
                c.execute("DROP TABLE stage_runs")
                c.execute("ALTER TABLE stage_runs_new RENAME TO stage_runs")
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_stage_runs_item "
                    "ON stage_runs(item_id, started_at)"
                )
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        "stage_runs support-stage migration left "
                        f"{len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_fence_audit_edits(self, conn: sqlite3.Connection) -> None:
        """Rebuild fence_audit_log to admit an ``edit`` action with lease id and detail."""
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'fence_audit_log'"
        ).fetchone()
        sql = str(row["sql"]) if row is not None else ""
        if row is None or ("'edit'" in sql and "'detail_json'" in sql):
            return
        old_columns = [
            str(r["name"])
            for r in conn.execute("PRAGMA table_info(fence_audit_log)").fetchall()
        ]
        if not old_columns:
            return
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with self.transaction() as c:
                # _SCHEMA_SQL recreates both append-only triggers after this runs.
                c.execute("DROP TRIGGER IF EXISTS trg_fence_audit_log_no_update")
                c.execute("DROP TRIGGER IF EXISTS trg_fence_audit_log_no_delete")
                c.execute(
                    """
                    CREATE TABLE fence_audit_log_new (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      ts TEXT NOT NULL,
                      action TEXT NOT NULL CHECK(action IN ('fence','unfence','edit')),
                      actor TEXT NOT NULL CHECK(length(trim(actor)) > 0),
                      node_ids_json TEXT NOT NULL,
                      workload TEXT NOT NULL,
                      reason TEXT NOT NULL CHECK(length(trim(reason)) > 0),
                      forced INTEGER NOT NULL DEFAULT 0 CHECK(forced IN (0,1)),
                      lease_id TEXT NOT NULL DEFAULT '',
                      detail_json TEXT NOT NULL DEFAULT '{}'
                    )
                    """
                )
                column_list = ", ".join(old_columns)
                c.execute(
                    f"INSERT INTO fence_audit_log_new ({column_list}) "
                    f"SELECT {column_list} FROM fence_audit_log"
                )
                c.execute("DROP TABLE fence_audit_log")
                c.execute("ALTER TABLE fence_audit_log_new RENAME TO fence_audit_log")
                violations = c.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise DatabaseError(
                        "fence_audit_log edit migration left "
                        f"{len(violations)} foreign-key violation(s)"
                    )
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def assert_stage_consumers(self) -> list[dict[str, str]]:
        """Return every non-terminal card whose stage has no accepted consumer."""
        rows = self._conn().execute(
            """
            SELECT id, track, stage, kind, source
            FROM items
            WHERE stage NOT IN ('done','retired')
            ORDER BY created_at, id
            """
        ).fetchall()
        return [
            {
                "item_id": str(row["id"]),
                "track": str(row["track"]),
                "stage": str(row["stage"]),
                "kind": str(row["kind"]),
                "source": str(row["source"]),
            }
            for row in rows
            if not stage_consumer_for(
                row["track"], row["stage"], row["kind"], row["source"]
            )
        ]

    def initialize(self) -> None:
        """Create schema, triggers, and migration record idempotently."""
        conn = self._conn()
        # executescript commits any pending tx; run only outside an active transaction.
        if getattr(self._local, "tx_depth", 0) != 0:
            raise DatabaseError("initialize() cannot be called inside an open transaction")
        if self._needs_awaiting_merge_status(conn):
            self._backup_before_v39(conn)
        self._migrate_items_node_cost_domain(conn)
        self._migrate_items_tracks(conn)
        self._migrate_items_source_shipped(conn)
        self._migrate_items_status_domain(conn)
        self._migrate_items_kind_merge_pr(conn)
        self._migrate_items_discovery_track(conn)
        self._migrate_items_asset_acquisition(conn)
        self._migrate_items_awaiting_merge_status(conn)
        self._migrate_stage_runs_support_stages(conn)
        self._migrate_fence_audit_edits(conn)
        conn.executescript(_SCHEMA_SQL)
        conn.execute("PRAGMA foreign_keys = ON")
        with self.transaction() as c:
            lease_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(leases)").fetchall()
            }
            if "launch_meta_json" not in lease_cols:
                c.execute(
                    "ALTER TABLE leases ADD COLUMN launch_meta_json TEXT NOT NULL DEFAULT '{}'"
                )
            if "origin" not in lease_cols:
                c.execute(
                    "ALTER TABLE leases ADD COLUMN origin TEXT NOT NULL DEFAULT 'agent'"
                )
                c.execute(
                    "UPDATE leases SET origin = 'operator' "
                    "WHERE purpose = 'fence' AND holder = 'operator'"
                )
            if "workload_json" not in lease_cols:
                c.execute(
                    "ALTER TABLE leases ADD COLUMN workload_json TEXT NOT NULL DEFAULT ''"
                )
            if "pending_cutover_json" not in lease_cols:
                c.execute(
                    "ALTER TABLE leases ADD COLUMN pending_cutover_json TEXT NOT NULL DEFAULT ''"
                )
            stage_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(stage_runs)").fetchall()
            }
            if "run_kind" not in stage_cols:
                c.execute(
                    "ALTER TABLE stage_runs ADD COLUMN run_kind TEXT NOT NULL DEFAULT 'stage' "
                    "CHECK(run_kind IN ('stage','triage','watch'))"
                )
            if "model" not in stage_cols:
                c.execute(
                    "ALTER TABLE stage_runs ADD COLUMN model TEXT NOT NULL DEFAULT ''"
                )
            if "provider" not in stage_cols:
                c.execute(
                    "ALTER TABLE stage_runs ADD COLUMN provider TEXT NOT NULL DEFAULT ''"
                )
            if "finalizing_at" not in stage_cols:
                c.execute(
                    "ALTER TABLE stage_runs ADD COLUMN finalizing_at TEXT NOT NULL DEFAULT ''"
                )
            lock_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(merge_lock)").fetchall()
            }
            if "holder_proc" not in lock_cols:
                c.execute(
                    "ALTER TABLE merge_lock ADD COLUMN holder_proc TEXT NOT NULL DEFAULT ''"
                )
            scheduled_cols = {
                str(r["name"])
                for r in c.execute("PRAGMA table_info(scheduled_tasks)").fetchall()
            }
            if "at_hour" not in scheduled_cols:
                c.execute(
                    "ALTER TABLE scheduled_tasks ADD COLUMN at_hour TEXT NOT NULL DEFAULT ''"
                )
            reservation_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(reservations)").fetchall()
            }
            if "holder_item_id" not in reservation_cols:
                c.execute(
                    "ALTER TABLE reservations ADD COLUMN holder_item_id TEXT "
                    "REFERENCES items(id) ON DELETE SET NULL"
                )
            if "origin" not in reservation_cols:
                c.execute(
                    "ALTER TABLE reservations ADD COLUMN origin TEXT NOT NULL DEFAULT 'agent'"
                )
                c.execute(
                    "UPDATE reservations SET origin = 'operator' WHERE actor = 'operator'"
                )
            if "fence" not in reservation_cols:
                c.execute(
                    "ALTER TABLE reservations ADD COLUMN fence INTEGER NOT NULL DEFAULT 0"
                )
            if "workload" not in reservation_cols:
                c.execute(
                    "ALTER TABLE reservations ADD COLUMN workload TEXT NOT NULL DEFAULT ''"
                )
            if "blocked_reason" not in reservation_cols:
                c.execute(
                    "ALTER TABLE reservations ADD COLUMN blocked_reason TEXT NOT NULL DEFAULT ''"
                )
            if "workload_json" not in reservation_cols:
                c.execute(
                    "ALTER TABLE reservations ADD COLUMN workload_json TEXT NOT NULL DEFAULT ''"
                )
            gap_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(fence_gaps)").fetchall()
            }
            if "start_attempts" not in gap_cols:
                c.execute(
                    "ALTER TABLE fence_gaps ADD COLUMN start_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "last_retryable" not in gap_cols:
                c.execute(
                    "ALTER TABLE fence_gaps ADD COLUMN last_retryable INTEGER NOT NULL DEFAULT 0"
                )
            if "last_attempt_at" not in gap_cols:
                c.execute(
                    "ALTER TABLE fence_gaps ADD COLUMN last_attempt_at REAL NOT NULL DEFAULT 0"
                )
            # A database created by the first schema-23 definition still carries
            # the "one non-cancelled gap" index; replace it with the in-flight one.
            c.execute("DROP INDEX IF EXISTS idx_fence_gap_audit_once")
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_fence_gap_audit_once "
                "ON fence_gap_audit(gap_id, action, scheduled_start) "
                "WHERE scheduled_start IS NOT NULL "
                "AND action NOT IN ('loan', 'failed')"
            )
            c.execute("DROP INDEX IF EXISTS idx_fence_gaps_live_fence")
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_fence_gaps_active_fence "
                "ON fence_gaps(fence_lease_id) "
                "WHERE state IN ('opening','open','closing')"
            )
            item_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(items)").fetchall()
            }
            if "dismissed_at" not in item_cols:
                c.execute(
                    "ALTER TABLE items ADD COLUMN dismissed_at TEXT NOT NULL DEFAULT ''"
                )
            # An existing items table gains the column just above, so this index
            # is created here: _SCHEMA_SQL runs before these migrations.
            # The composite subsumes the old (dismissed_at) index and serves the
            # board's ORDER BY without a temp B-tree; gates order by
            # (requested_at, id) for the same reason.
            c.execute("DROP INDEX IF EXISTS idx_items_dismissed")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_board_order "
                "ON items(dismissed_at, priority_tier, created_at, id)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_gates_requested ON gates(requested_at, id)"
            )
            receipt_cols = {
                str(r["name"]) for r in c.execute("PRAGMA table_info(receipts)").fetchall()
            }
            if "overrides_json" not in receipt_cols:
                c.execute(
                    "ALTER TABLE receipts ADD COLUMN overrides_json TEXT NOT NULL DEFAULT '[]'"
                )
            resume_cols = {
                str(r["name"])
                for r in c.execute("PRAGMA table_info(resume_intents)").fetchall()
            }
            if "grant_id" not in resume_cols:
                c.execute(
                    "ALTER TABLE resume_intents ADD COLUMN grant_id TEXT NOT NULL DEFAULT ''"
                )
            if "instruction" not in resume_cols:
                c.execute(
                    "ALTER TABLE resume_intents ADD COLUMN instruction TEXT NOT NULL DEFAULT ''"
                )
            now_iso = utc_now_iso()
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (1, now_iso, "initial autofactory schema"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (2, now_iso, "add launch_meta_json to leases for scoped reaping"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (3, now_iso, "widen items.node_cost domain to 1..6"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (4, now_iso, "split production/support tracks and add support stages"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (5, now_iso, "add item source and shipped_at"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (6, now_iso, "add troubleshooting item status"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (7, now_iso, "add stage_runs.run_kind for triage turns"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (8, now_iso, "widen stage_runs.stage to support stages"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (9, now_iso, "add the merge_pr item kind for queued PR merges"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (10, now_iso, "add the single-row merge_lock for the serialized merge queue"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (11, now_iso, "add the gate_pass_cache for local-gate passes"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (12, now_iso, "add merge_lock.holder_proc for dead-holder takeover"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (13, now_iso, "capture stage_runs model/provider and index started_at"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (14, now_iso, "add scheduled_tasks for in-daemon periodic work"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (15, now_iso, "add items.dismissed_at for reversible board dismissal"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (16, now_iso, "add watch_findings for the headless watch pass"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (17, now_iso, "add receipts.overrides_json for recipe-override legs"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (18, now_iso, "add the fleet reservations table"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (19, now_iso, "add reclaims for pins a shipped re-pin superseded"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (20, now_iso, "add resume_intents for one-time human resume tokens"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (21, now_iso, "add item_deferrals for repeated-dispatch dedupe"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (22, now_iso, "add origin to fleet holds and queued fence requests"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (23, now_iso, "add fence gaps and the fence workload record"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (24, now_iso, "add grant id and instruction to resume intents"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (25, now_iso, "add operator_tokens for one-time operator lease priority"),
            )
            if c.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 26"
            ).fetchone() is None:
                # First sight of v26: rebuild the derived history from the raw
                # stage_runs and approved owner gates already on disk.
                from autofactory import spend as spend_module

                spend_module.backfill_rollups(self)
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (26, now_iso, "add spend_rollups for bounded spend history"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (27, now_iso, "record fence command edits in the fence audit log"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (28, now_iso, "retry a transport-interrupted gap open within its window"),
            )
            if c.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 29"
            ).fetchone() is None:
                # v28 added the flag but left every pre-existing failure at 0, which
                # silently stranded the rows whose stored last_error is exactly the
                # transport interruption the retry rule exists for. The three
                # prefixes are the only retryable _fail sites in gaprunner; every
                # workload refusal matches none of them and keeps 0.
                backfilled = c.execute(
                    "UPDATE fence_gaps SET last_retryable = 1 "
                    "WHERE state = 'failed' AND last_retryable = 0 AND ("
                    "last_error LIKE 'sparkrun stop unreadable:%' OR "
                    "last_error LIKE '%: stop unreadable (%' OR "
                    "last_error LIKE '%: start unreadable (%')"
                ).rowcount
                c.execute(
                    """
                    INSERT INTO schema_migrations (version, applied_at, description)
                    VALUES (?, ?, ?)
                    """,
                    (
                        29,
                        now_iso,
                        "backfill last_retryable for "
                        f"{backfilled} transport-interrupted failed gap(s)",
                    ),
                )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (30, now_iso, "add leases.pending_cutover_json for fence recipe cutovers"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (31, now_iso, "index the board's item and gate orderings"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (32, now_iso, "add scheduled_tasks.at_hour for fixed-hour schedules"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    33,
                    now_iso,
                    "move the discovery holding stage onto its own track "
                    "(intake_new/intake_repin), add discovery_refusals and stage_state",
                ),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (34, now_iso, "add the pull_requests record table"),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    35,
                    now_iso,
                    "add receipt_history and retirement_choices "
                    "for retirement selection",
                ),
            )
            if c.execute(
                "SELECT 1 FROM schema_migrations WHERE version = 36"
            ).fetchone() is None:
                self._migrate_orphaned_intake_cards(c)
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    36,
                    now_iso,
                    "route orphaned intake cards to their stage consumer",
                ),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    37,
                    now_iso,
                    "add asset acquisition items, stage and live-key index",
                ),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    38,
                    now_iso,
                    "add stage_runs.finalizing_at for watch finalization grace",
                ),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    39,
                    now_iso,
                    "add awaiting_merge item status and landing truth",
                ),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    40,
                    now_iso,
                    "content-address live asset requirement keys across consumers",
                ),
            )
            c.execute(
                """
                INSERT OR IGNORE INTO schema_migrations (version, applied_at, description)
                VALUES (?, ?, ?)
                """,
                (
                    41,
                    now_iso,
                    "add durable active-time clocks for waits, TTLs, runs and watches",
                ),
            )

    def close_thread_connection(self) -> None:
        """Close only the current thread's cached connection (request threads)."""
        if self._is_memory:
            # A :memory: database lives in its connection; closing it destroys the
            # schema. Test stores keep it, and it consumes no descriptor.
            return
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            with self._conn_lock:
                self._connections.discard(conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    def close(self) -> None:
        """Close tracked connections; only their owning thread can actually close them."""
        with self._conn_lock:
            conns = list(self._connections)
            self._connections.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.ProgrammingError:
                logging.getLogger(__name__).debug(
                    "cross-thread SQLite close ignored; the owning thread must close"
                )
            except sqlite3.Error:
                pass
        self._local.conn = None
        self._local.tx_depth = 0

    def pragma_info(self) -> dict[str, Any]:
        """Return active SQLite journal_mode, foreign_keys, busy_timeout, schema_version."""
        conn = self._conn()
        journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
        foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
        busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        version = int(row[0]) if row and row[0] is not None else 0
        return {
            "journal_mode": journal_mode,
            "foreign_keys": foreign_keys,
            "busy_timeout": busy_timeout,
            "schema_version": version,
        }

    def snapshot_to(self, path: Path | str) -> Path:
        """Write a consistent read-only copy of the state store for a resolver turn."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        dest = sqlite3.connect(str(target))
        try:
            if self._is_memory:
                self._conn().backup(dest)
            else:
                source = sqlite3.connect(
                    f"file:{self._raw_path}?mode=ro", uri=True, timeout=5.0
                )
                try:
                    source.backup(dest)
                finally:
                    source.close()
        finally:
            dest.close()
        try:
            os.chmod(target, 0o444)
        except OSError:
            pass
        return target

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a ``BEGIN IMMEDIATE`` transaction with nested savepoint support."""
        conn = self._conn()
        depth: int = getattr(self._local, "tx_depth", 0)
        if depth == 0:
            conn.execute("BEGIN IMMEDIATE")
            self._local.tx_depth = 1
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                finally:
                    self._local.tx_depth = 0
                raise
            else:
                try:
                    conn.execute("COMMIT")
                finally:
                    self._local.tx_depth = 0
        else:
            sp = f"sp_{depth}"
            conn.execute(f"SAVEPOINT {sp}")
            self._local.tx_depth = depth + 1
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                finally:
                    self._local.tx_depth = depth
                raise
            else:
                try:
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                finally:
                    self._local.tx_depth = depth

    # ------------------------------------------------------------------
    # Events (append-only)
    # ------------------------------------------------------------------

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        entity_type: str,
        entity_id: str,
        event_type: str,
        actor: str,
        payload: dict[str, Any] | None = None,
    ) -> Event:
        ts = utc_now_iso()
        payload_dict = dict(payload) if payload else {}
        cur = conn.execute(
            """
            INSERT INTO events (ts, entity_type, entity_id, event_type, actor, payload_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ts, entity_type, entity_id, event_type, actor, _dump_json(payload_dict)),
        )
        event_id = int(cur.lastrowid)
        return Event(
            id=event_id,
            ts=ts,
            entity_type=entity_type,
            entity_id=entity_id,
            event_type=event_type,
            actor=actor,
            payload=payload_dict,
        )

    def append_event(
        self,
        entity_type: str,
        entity_id: str,
        event_type: str,
        *,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
    ) -> Event:
        with self.transaction() as conn:
            return self._insert_event(conn, entity_type, entity_id, event_type, actor, payload)

    def list_events(
        self,
        *,
        after_id: int = 0,
        entity_type: str | None = None,
        entity_id: str | None = None,
        limit: int = 200,
    ) -> list[Event]:
        clauses = ["id > ?"]
        params: list[Any] = [after_id]
        if entity_type is not None:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if entity_id is not None:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        params.append(limit)
        sql = f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY id ASC LIMIT ?"
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]


    def list_recent_events(
        self,
        *,
        limit: int = 200,
        entity_type: str | None = None,
        entity_id: str | None = None,
        event_type: str | None = None,
        search: str | None = None,
    ) -> list[Event]:
        """Return the newest events (ascending id), with optional exact/substring filters."""
        limit = max(1, min(int(limit), 1000))
        clauses: list[str] = []
        params: list[Any] = []
        if entity_type is not None:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if entity_id is not None:
            clauses.append("entity_id = ?")
            params.append(entity_id)
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if search:
            escaped = str(search).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            clauses.append(
                "(event_type LIKE ? ESCAPE '\\' OR entity_id LIKE ? ESCAPE '\\' "
                "OR payload_json LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern, pattern, pattern])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        rows = self._conn().execute(
            f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", params
        ).fetchall()
        return [_row_to_event(r) for r in reversed(rows)]

    # ------------------------------------------------------------------
    # Resume intents (one-time human tokens)
    # ------------------------------------------------------------------

    def mint_resume_intent(
        self,
        *,
        actor: str,
        source: str = "",
        ttl_s: float = RESUME_INTENT_TTL_S,
        instruction: str = "",
    ) -> dict[str, Any]:
        """Store a single-use resume token; the caller is an interactive surface.

        Minting is never exposed over the API: the TUI, the board view and the
        terminal CLI write the row themselves, so a worker's HTTP request has no
        way to ask for one.
        """
        name = str(actor or "").strip()
        if not name:
            raise DatabaseError("a resume intent needs the minting surface's actor")
        # Tokens ride argv after --intent; argparse eats a leading dash.
        token = secrets.token_urlsafe(32).lstrip("-_")
        grant_id = secrets.token_hex(8)
        origin = str(source or "").strip()
        note = str(instruction or "").strip()
        now = utc_now_iso()
        moment = time.time()
        expires = moment + float(ttl_s)
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM resume_intents WHERE expires_at < ?", (moment - 3600.0,)
            )
            conn.execute(
                "INSERT INTO resume_intents "
                "(token, actor, source, minted_at, expires_at, used_at, grant_id, instruction) "
                "VALUES (?, ?, ?, ?, ?, '', ?, ?)",
                (token, name, origin, now, expires, grant_id, note),
            )
        return {
            "token": token,
            "actor": name,
            "source": origin,
            "minted_at": now,
            "expires_at": expires,
            "grant_id": grant_id,
            "instruction": note,
        }

    def consume_resume_intent(
        self, token: str, *, now: float | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """Consume a token once: ``(record, "ok")`` or ``(None, refusal)``.

        The refusal is one of ``missing`` (no token sent), ``unknown``,
        ``expired`` or ``used``; the read-check-write runs inside one immediate
        transaction so two resumes cannot both spend the same token.
        """
        clean = str(token or "").strip()
        if not clean:
            return None, "missing"
        moment = time.time() if now is None else float(now)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT token, actor, source, minted_at, expires_at, used_at, "
                "grant_id, instruction FROM resume_intents WHERE token = ?",
                (clean,),
            ).fetchone()
            if row is None:
                return None, "unknown"
            record = {key: row[key] for key in row.keys()}
            if record["used_at"]:
                return None, "used"
            if float(record["expires_at"]) <= moment:
                return None, "expired"
            record["used_at"] = utc_now_iso()
            conn.execute(
                "UPDATE resume_intents SET used_at = ? WHERE token = ? AND used_at = ''",
                (record["used_at"], clean),
            )
        return record, "ok"

    def mint_operator_token(
        self,
        *,
        actor: str,
        source: str = "",
        ttl_s: float = OPERATOR_TOKEN_TTL_S,
    ) -> dict[str, Any]:
        """Store a single-use operator-intent token; the caller is a human surface.

        Deliberately separate from ``resume_intents``: spending one on a lease
        must not consume a resume, and vice versa. No API route mints one.
        """
        name = str(actor or "").strip()
        if not name:
            raise DatabaseError("an operator token needs the minting surface's actor")
        token = secrets.token_urlsafe(32)
        now = utc_now_iso()
        moment = time.time()
        expires = moment + float(ttl_s)
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM operator_tokens WHERE expires_at < ?", (moment - 3600.0,)
            )
            conn.execute(
                "INSERT INTO operator_tokens "
                "(token, actor, source, minted_at, expires_at, used_at) "
                "VALUES (?, ?, ?, ?, ?, '')",
                (token, name, str(source or "").strip(), now, expires),
            )
        return {
            "token": token,
            "actor": name,
            "source": str(source or "").strip(),
            "minted_at": now,
            "expires_at": expires,
        }

    def consume_operator_token(
        self, token: str, *, now: float | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        """Consume an operator token once: ``(record, "ok")`` or ``(None, refusal)``.

        The refusal is one of ``missing`` (no token sent), ``unknown``,
        ``expired`` or ``used``; the read-check-write runs inside one immediate
        transaction so two requests cannot both spend the same token.
        """
        clean = str(token or "").strip()
        if not clean:
            return None, "missing"
        moment = time.time() if now is None else float(now)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT token, actor, source, minted_at, expires_at, used_at "
                "FROM operator_tokens WHERE token = ?",
                (clean,),
            ).fetchone()
            if row is None:
                return None, "unknown"
            record = {key: row[key] for key in row.keys()}
            if record["used_at"]:
                return None, "used"
            if float(record["expires_at"]) <= moment:
                return None, "expired"
            record["used_at"] = utc_now_iso()
            conn.execute(
                "UPDATE operator_tokens SET used_at = ? WHERE token = ? AND used_at = ''",
                (record["used_at"], clean),
            )
        return record, "ok"

    def event_id_cutoff(self, before_ts: str) -> int:
        """Return the highest event id whose ts is strictly older than ``before_ts``."""
        row = self._conn().execute(
            "SELECT COALESCE(MAX(id), 0) FROM events WHERE ts < ?", (before_ts,)
        ).fetchone()
        return int(row[0])

    _PROTECTED_EVENT_SQL = (
        "(event_type LIKE 'gate.%' OR event_type LIKE 'lease.%' "
        "OR event_type LIKE 'fence.%' OR event_type LIKE 'deploy.%' "
        "OR event_type LIKE 'scheduled_task.%' OR event_type LIKE 'gc.%' OR event_type IN ("
        "'item.created','item.transitioned','item.reassessed','item.deleted',"
        "'stage_run.finished','receipt.recorded',"
        "'troubleshooting.started','troubleshooting.action','troubleshooting.escalated',"
        "'discovery.started','discovery.finished','discovery.failed',"
        "'event.pruned','schema.migrated'))"
    )

    def prune_events(
        self,
        *,
        progress_before_id: int,
        evidence_before_id: int | None = None,
        include_evidence: bool = False,
        dry_run: bool = False,
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Delete volume events (``%.progress``) and optionally older non-protected rows.

        The append-only delete trigger is dropped and recreated from its own
        ``sqlite_master`` text inside the same transaction, so a crash rolls the
        whole thing back and the invariant cannot drift.
        """
        clean_actor = actor.strip()
        if not clean_actor:
            raise ValueError("prune_events requires an actor")
        before = max(0, int(progress_before_id))
        with self.transaction() as conn:
            trigger = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_events_no_delete'"
            ).fetchone()
            if trigger is None or not trigger["sql"]:
                raise DatabaseError("events delete trigger is missing; refusing to prune")
            trigger_sql = str(trigger["sql"])
            progress_sql = "SELECT COUNT(*) FROM events WHERE id < ? AND event_type LIKE '%.progress'"
            progress_count = int(conn.execute(progress_sql, (before,)).fetchone()[0])
            evidence_count = 0
            ev_before = max(0, int(evidence_before_id)) if evidence_before_id is not None else 0
            evidence_where = (
                f"id < ? AND event_type NOT LIKE '%.progress' AND NOT {self._PROTECTED_EVENT_SQL}"
            )
            if include_evidence and ev_before:
                evidence_count = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM events WHERE {evidence_where}", (ev_before,)
                    ).fetchone()[0]
                )
            if dry_run:
                return {
                    "dry_run": True,
                    "progress_deleted": progress_count,
                    "evidence_deleted": evidence_count,
                    "cutoff_progress_id": before,
                    "cutoff_evidence_id": ev_before,
                }
            conn.execute("DROP TRIGGER trg_events_no_delete")
            conn.execute(
                "DELETE FROM events WHERE id < ? AND event_type LIKE '%.progress'", (before,)
            )
            if include_evidence and ev_before:
                conn.execute(f"DELETE FROM events WHERE {evidence_where}", (ev_before,))
            conn.execute(trigger_sql)
            self._insert_event(
                conn,
                "events",
                "retention",
                "event.pruned",
                clean_actor,
                {
                    "progress_deleted": progress_count,
                    "evidence_deleted": evidence_count,
                    "cutoff_progress_id": before,
                    "cutoff_evidence_id": ev_before,
                    "include_evidence": bool(include_evidence),
                },
            )
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
        return {
            "dry_run": False,
            "progress_deleted": progress_count,
            "evidence_deleted": evidence_count,
            "cutoff_progress_id": before,
            "cutoff_evidence_id": ev_before,
            "page_count": int(pages),
            "freelist_count": int(freelist),
        }

    def latest_event_id(self) -> int:
        row = self._conn().execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()
        return int(row[0])

    # ------------------------------------------------------------------
    # Items
    # ------------------------------------------------------------------

    def create_item(
        self,
        *,
        kind: ItemKind | str,
        title: str,
        item_id: str | None = None,
        model_repo: str = "",
        model_revision: str = "",
        runtime_name: str = "",
        target_lane: str = "",
        recipe_path: str = "",
        node_cost: int = 1,
        tp: int | None = None,
        pp: int | None = None,
        memory_risky: bool = False,
        license_status: LicenseStatus | str = LicenseStatus.UNKNOWN,
        priority_tier: int = 10,
        estimate_h: float = 1.0,
        track: Track | str = Track.PRODUCTION,
        source: ItemSource | str = ItemSource.OPERATOR,
        stage: Stage | str | None = None,
        status: ItemStatus | str = ItemStatus.QUEUED,
        pr_branch: str = "",
        pr_url: str = "",
        spec: dict[str, Any] | None = None,
        fit: dict[str, Any] | None = None,
        inclusion: dict[str, Any] | None = None,
        actor: str = "system",
    ) -> Item:
        kind_enum = ItemKind(kind)
        license_enum = LicenseStatus(license_status)
        track_enum = Track(track)
        source_enum = ItemSource(source)
        stage_enum = (
            Stage(stage)
            if stage is not None
            else Stage.ASSET_ACQUISITION
            if kind_enum is ItemKind.ASSET
            else Stage.BACKLOG
            if track_enum is Track.SUPPORT
            else Stage.FIT_ASSESSMENT
        )
        if stage is None and track_enum is Track.DISCOVERY:
            track_enum, stage_enum = holding_route_for(kind_enum, source_enum)
        status_enum = ItemStatus(status)
        _validate_track_stage(track_enum, stage_enum)
        _validate_stage_status_pair(stage_enum, status_enum)

        clean_title = fold_support_title(title)
        if not clean_title:
            raise ValueError("item title must be non-empty")
        if isinstance(node_cost, bool) or node_cost not in VALID_NODE_COSTS:
            raise ValueError(f"node_cost must be one of {sorted(VALID_NODE_COSTS)}, got {node_cost}")
        if tp is None and pp is None:
            resolved_tp, resolved_pp = node_cost, 1
        else:
            resolved_tp = 1 if tp is None else tp
            resolved_pp = 1 if pp is None else pp
        if (
            isinstance(resolved_tp, bool)
            or isinstance(resolved_pp, bool)
            or resolved_tp < 1
            or resolved_pp < 1
            or resolved_tp * resolved_pp != node_cost
        ):
            raise ValueError(
                f"invalid rank shape tp={resolved_tp}, pp={resolved_pp} for node_cost={node_cost}"
            )
        if isinstance(estimate_h, bool) or estimate_h <= 0.0:
            raise ValueError(f"estimate_h must be > 0, got {estimate_h}")

        resolved_id = (item_id.strip() if item_id is not None else _new_id("item"))
        if not resolved_id:
            raise ValueError("item_id must be non-empty")

        # Every card carries its own allowance: an explicit spec budget wins,
        # then the live Budget-tab default, then the configured fallback. The
        # origin says which level supplied it, so a later level change can
        # re-materialise inherited cards and leave operator edits alone.
        spec_doc = dict(spec) if isinstance(spec, dict) else {}
        raw_budget = spec_doc.get("budget")
        budget_doc = dict(raw_budget) if isinstance(raw_budget, dict) else {}
        explicit = any(
            budget_doc.get(key) is not None for key in ("allowed_h", "allowed_usd")
        )
        fallback, fallback_origin = self._resolved_item_budget_defaults(track_enum.value)
        budget_doc = {
            **budget_doc,
            **normalize_item_budget(
                budget_doc.get("allowed_h"),
                budget_doc.get("allowed_usd"),
                fallback=fallback,
            ),
        }
        budget_doc["origin"] = str(
            budget_doc.get("origin") or ("card" if explicit else fallback_origin)
        )
        spec_doc["budget"] = budget_doc

        now = utc_now_iso()
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM gates WHERE id = ?", (resolved_id,)).fetchone():
                raise GateViolationError(f"item id {resolved_id!r} collides with a gate id")
            try:
                conn.execute(
                    """
                    INSERT INTO items (
                      id, track, source, kind, title, model_repo, model_revision, runtime_name,
                      target_lane, recipe_path, node_cost, tp, pp, memory_risky,
                      license_status, priority_tier, estimate_h, stage, status,
                      retry_count, last_error_sig, next_retry_at, pr_branch, pr_url,
                      spec_json, fit_json, inclusion_json, version, created_at, updated_at
                    ) VALUES (
                      ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      0, '', 0.0, ?, ?, ?, ?, ?, 1, ?, ?
                    )
                    """,
                    (
                        resolved_id,
                        track_enum.value,
                        source_enum.value,
                        kind_enum.value,
                        clean_title,
                        model_repo,
                        model_revision,
                        runtime_name,
                        target_lane,
                        recipe_path,
                        node_cost,
                        resolved_tp,
                        resolved_pp,
                        1 if memory_risky else 0,
                        license_enum.value,
                        priority_tier,
                        float(estimate_h),
                        stage_enum.value,
                        status_enum.value,
                        pr_branch,
                        pr_url,
                        _dump_json(spec_doc),
                        _dump_json(fit or {}),
                        _dump_json(inclusion or {}),
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot create item {resolved_id!r}: {exc}") from exc

            self._insert_event(
                conn,
                "item",
                resolved_id,
                "item.created",
                actor,
                {
                    "kind": kind_enum.value,
                    "track": track_enum.value,
                    "source": source_enum.value,
                    "stage": stage_enum.value,
                    "status": status_enum.value,
                    "node_cost": node_cost,
                },
            )
            row = conn.execute("SELECT * FROM items WHERE id = ?", (resolved_id,)).fetchone()
            return _row_to_item(row)

    def set_item_budget(
        self,
        item_id: str,
        *,
        allowed_h: Any = None,
        allowed_usd: Any = None,
        h_extension: Any = None,
        usd_extension: Any = None,
        origin: str = "card",
        actor: str = "operator",
        note: str = "",
    ) -> Item:
        """Write the card's authoritative allowance (and optionally its extensions).

        The pair is validated here; an extension overrides the stored value only
        when the caller supplies one (the one-off backfill repairs a directive
        that replaced it). ``origin`` names the level that supplied the pair
        (``card``, ``factory``, ``stream:<track>``). ``item.budget_set`` carries
        before/after and the note.
        """
        item = self.require_item(item_id)
        pair = normalize_item_budget(allowed_h, allowed_usd)
        spec = dict(item.spec)
        budget = dict(spec.get("budget")) if isinstance(spec.get("budget"), dict) else {}
        before = {
            "allowed_h": budget.get("allowed_h"),
            "allowed_usd": budget.get("allowed_usd"),
            "h_extension": float(budget.get("h_extension") or 0.0),
            "usd_extension": float(budget.get("usd_extension") or 0.0),
        }
        if h_extension is not None:
            value = float(h_extension)
            if isinstance(h_extension, bool) or value < 0.0 or value != value:
                raise ValueError("h_extension must be a number >= 0")
            budget["h_extension"] = value
        if usd_extension is not None:
            value = float(usd_extension)
            if isinstance(usd_extension, bool) or value < 0.0 or value != value:
                raise ValueError("usd_extension must be a number >= 0")
            budget["usd_extension"] = value
        history = list(budget.get("history") or [])[-9:]
        history.append(
            {
                "actor": actor,
                "at": utc_now_iso(),
                "origin": str(origin or "card"),
                "allowed_h": pair["allowed_h"],
                "allowed_usd": pair["allowed_usd"],
                "new_allowed_h": pair["allowed_h"],
                "new_allowed_usd": pair["allowed_usd"],
                "prior_allowed_h": before["allowed_h"],
                "prior_allowed_usd": before["allowed_usd"],
                "prior_h_extension": before["h_extension"],
                "prior_usd_extension": before["usd_extension"],
                "new_h_extension": float(budget.get("h_extension") or 0.0),
                "new_usd_extension": float(budget.get("usd_extension") or 0.0),
                "note": str(note or "")[:500],
            }
        )
        budget.update(pair)
        budget["origin"] = str(origin or "card")
        budget["history"] = history
        spec["budget"] = budget
        updated = self.update_item(
            item_id, expected_version=item.version, actor=actor, spec=spec
        )
        after = {
            "allowed_h": pair["allowed_h"],
            "allowed_usd": pair["allowed_usd"],
            "h_extension": float(budget.get("h_extension") or 0.0),
            "usd_extension": float(budget.get("usd_extension") or 0.0),
            "origin": budget["origin"],
        }
        self.append_event(
            "item",
            item_id,
            "item.budget_set",
            actor=actor,
            payload={"before": before, "after": after, "note": str(note or "")[:500]},
        )
        return updated

    def extend_item_budget(
        self,
        item_id: str,
        *,
        usd: float,
        hours: float,
        measured_usd: float = 0.0,
        measured_h: float = 0.0,
        ceiling_usd: float = 0.0,
        ceiling_h: float = 0.0,
        stage: str = "",
        actor: str = "runtime",
    ) -> Item:
        """Grant an automatic allowance extension in one write, with its event.

        The base pair never moves; the grant lands in ``usd_extension`` /
        ``h_extension`` with a history entry, exactly as an answered overage
        card used to, so every budget surface reads it unchanged.
        """
        grant_usd = float(usd)
        grant_h = float(hours)
        if grant_usd < 0.0 or grant_h < 0.0:
            raise ValueError("a budget extension cannot be negative")
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"item not found: {item_id!r}")
            spec = _load_json_dict(row["spec_json"])
            budget = dict(spec.get("budget")) if isinstance(spec.get("budget"), dict) else {}
            before = {
                "usd_extension": float(budget.get("usd_extension") or 0.0),
                "h_extension": float(budget.get("h_extension") or 0.0),
            }
            budget["usd_extension"] = round(before["usd_extension"] + grant_usd, 6)
            budget["h_extension"] = round(before["h_extension"] + grant_h, 3)
            history = list(budget.get("history") or [])[-9:]
            now = utc_now_iso()
            history.append(
                {
                    "at": now,
                    "actor": actor,
                    "automatic": True,
                    "usd": round(grant_usd, 6),
                    "h": round(grant_h, 3),
                    "measured_usd": round(float(measured_usd), 6),
                    "measured_h": round(float(measured_h), 3),
                    "ceiling_usd": round(float(ceiling_usd), 6),
                    "ceiling_h": round(float(ceiling_h), 3),
                    "stage": str(stage or ""),
                }
            )
            budget["history"] = history
            spec["budget"] = budget
            cur = conn.execute(
                "UPDATE items SET spec_json = ?, version = version + 1, updated_at = ? "
                "WHERE id = ? AND version = ?",
                (_dump_json(spec), now, item_id, int(row["version"])),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent change on item {item_id!r}")
            self._insert_event(
                conn,
                "item",
                item_id,
                "item.budget_extended",
                actor,
                {
                    "automatic": True,
                    "stage": str(stage or ""),
                    "extension_usd": round(grant_usd, 6),
                    "extension_h": round(grant_h, 3),
                    "measured_usd": round(float(measured_usd), 6),
                    "measured_h": round(float(measured_h), 3),
                    "ceiling_usd": round(float(ceiling_usd), 6),
                    "ceiling_h": round(float(ceiling_h), 3),
                },
            )
            updated = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            return _row_to_item(updated)

    # Notes the one-off default writes carry; a card whose history is only these
    # has never been edited by a person and can become an inherited card.
    INHERITED_BUDGET_NOTES = frozenset(
        {"one-off item default budget", "budget backfill"}
    )

    def migrate_item_budgets(
        self,
        resolve: "Callable[[str], Mapping[str, Any]]",
        *,
        actor: str = "runtime",
    ) -> dict[str, int]:
        """One pass: copied-in defaults become inherited cards, edits stay pinned.

        ``resolve(track)`` returns ``{"origin", "allowed_h", "allowed_usd"}`` for
        the level that should supply a card of that stream. A non-terminal card
        with no recorded origin and no operator history entry is re-materialised
        from that level (``origin: factory`` or ``origin: stream:<track>``); any
        other card keeps its pair pinned as ``origin: card``. Idempotent: a card
        that already carries an origin is skipped.
        """
        changed = pinned = skipped = 0
        for item in self.list_items(include_dismissed=True):
            if item.status in {ItemStatus.DONE, ItemStatus.RETIRED}:
                skipped += 1
                continue
            spec = dict(item.spec) if isinstance(item.spec, dict) else {}
            budget = dict(spec.get("budget")) if isinstance(spec.get("budget"), dict) else {}
            if budget.get("origin"):
                skipped += 1
                continue
            history = [
                entry for entry in budget.get("history") or [] if isinstance(entry, dict)
            ]
            inherited = all(
                str(entry.get("note") or "") in self.INHERITED_BUDGET_NOTES
                for entry in history
            )
            level = (resolve(item.track.value) if inherited else {}) or {}
            origin = str(level.get("origin") or "card")
            before = {
                "allowed_h": budget.get("allowed_h"),
                "allowed_usd": budget.get("allowed_usd"),
                "origin": "",
            }
            if inherited and origin != "card":
                pair = {
                    "allowed_h": float(level["allowed_h"]),
                    "allowed_usd": float(level["allowed_usd"]),
                }
                try:
                    self.set_item_budget(
                        item.id,
                        **pair,
                        origin=origin,
                        actor=actor,
                        note=f"inherited from {origin}",
                    )
                except (ConflictError, NotFoundError):
                    skipped += 1
                    continue
                changed += 1
            else:
                # An operator edit (or an unclassifiable history) keeps its pair.
                budget["origin"] = "card"
                spec["budget"] = budget
                try:
                    self.update_item(
                        item.id, expected_version=item.version, actor=actor, spec=spec
                    )
                except (ConflictError, NotFoundError):
                    skipped += 1
                    continue
                pinned += 1
            self.append_event(
                "item",
                item.id,
                "item.budget_inherited",
                actor=actor,
                payload={
                    "before": before,
                    "after": {
                        "origin": "card" if not inherited else origin,
                        "allowed_h": (
                            budget.get("allowed_h") if not inherited else level["allowed_h"]
                        ),
                        "allowed_usd": (
                            budget.get("allowed_usd") if not inherited else level["allowed_usd"]
                        ),
                    },
                },
            )
        return {"changed": changed, "pinned": pinned, "skipped": skipped}

    def get_item(self, item_id: str) -> Item | None:
        row = self._conn().execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return None if row is None else _row_to_item(row)

    def get_items_by_id(self, item_ids: Iterable[str]) -> dict[str, Item]:
        """One read for a batch of ids; board pages resolve every gate's item.

        A per-id read behind a gate list is the same query N times, so callers
        that already hold the ids fetch them together and index the result.
        """
        clean = list(dict.fromkeys(str(i) for i in item_ids if i))
        if not clean:
            return {}
        placeholders = ",".join("?" for _ in clean)
        rows = self._conn().execute(
            f"SELECT * FROM items WHERE id IN ({placeholders})", clean
        ).fetchall()
        return {str(row["id"]): _row_to_item(row) for row in rows}

    def item_titles(
        self, item_ids: Iterable[str], *, include_dismissed: bool = False
    ) -> dict[str, str]:
        """Titles for a batch of ids without the per-item weight recursion."""
        clean = list(dict.fromkeys(str(i) for i in item_ids if i))
        if not clean:
            return {}
        where = "" if include_dismissed else "dismissed_at = '' AND "
        placeholders = ",".join("?" for _ in clean)
        rows = self._conn().execute(
            f"SELECT id, title FROM items WHERE {where}id IN ({placeholders})", clean
        ).fetchall()
        return {str(row["id"]): str(row["title"]) for row in rows}

    def find_delegated_support_item(self, gate_id: str) -> Item | None:
        """The support item delegated from a gate, read in one query.

        Board pages resolve this for every active gate, so a full support-track
        scan per gate turned a page render into thousands of row conversions.
        """
        # The unary plus keeps the planner on idx_items_delegated_gate: the
        # board-order index would otherwise satisfy ORDER BY by scanning every
        # item and evaluating the JSON path once per row.
        row = self._conn().execute(
            "SELECT * FROM items WHERE dismissed_at = '' AND track = 'support' "
            "AND json_extract(spec_json, '$.delegation.source_gate_id') = ? "
            "ORDER BY +priority_tier ASC, created_at ASC, id ASC LIMIT 1",
            (gate_id,),
        ).fetchone()
        return None if row is None else _row_to_item(row)

    def require_item(self, item_id: str) -> Item:
        item = self.get_item(item_id)
        if item is None:
            raise NotFoundError(f"item not found: {item_id!r}")
        return item

    def list_items(
        self,
        *,
        stage: Stage | str | None = None,
        status: ItemStatus | str | None = None,
        kind: ItemKind | str | None = None,
        target_lane: str | None = None,
        track: Track | str | None = None,
        include_dismissed: bool = False,
    ) -> list[Item]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_dismissed:
            clauses.append("dismissed_at = ''")
        if track is not None:
            clauses.append("track = ?")
            params.append(Track(track).value)
        if stage is not None:
            clauses.append("stage = ?")
            params.append(Stage(stage).value)
        if status is not None:
            clauses.append("status = ?")
            params.append(ItemStatus(status).value)
        if kind is not None:
            clauses.append("kind = ?")
            params.append(ItemKind(kind).value)
        if target_lane is not None:
            clauses.append("target_lane = ?")
            params.append(target_lane)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM items {where} ORDER BY priority_tier ASC, created_at ASC, id ASC"
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_item(r) for r in rows]

    def item_rollup(self, *, include_dismissed: bool = False) -> list[sqlite3.Row]:
        """Per stage/status/track item counts for the status rollup."""
        where = "" if include_dismissed else "WHERE dismissed_at = ''"
        return self._conn().execute(
            "SELECT stage, status, track, COUNT(*) AS n FROM items "
            f"{where} GROUP BY stage, status, track"
        ).fetchall()

    def acquire_merge_lock(
        self,
        holder: str,
        *,
        ttl_s: float | None = None,
        now: float | None = None,
        actor: str = "merge",
    ) -> bool:
        """Take or renew the single-merge-queue lock; ``False`` while a live holder owns it.

        The holder's process signature and the decision are read and written in
        one transaction, so two contenders racing a dead holder serialize: one
        takes over, the other then sees the winner's live signature and refuses.
        A live recorded process is never displaced, even past its expiry; an
        empty or unreadable signature keeps the legacy TTL behavior.
        """
        clean = str(holder or "").strip()
        if not clean:
            raise ValueError("merge lock holder must be non-empty")
        clock = time.time() if now is None else float(now)
        signature = _process_signature()
        lease = MERGE_LOCK_TTL_S if ttl_s is None else float(ttl_s)
        if ttl_s is None and not signature:
            # No signature means no heartbeat guarantee either; the lease must
            # outlast the local gate plus the CI wait (about 62 minutes).
            lease = MERGE_LOCK_FALLBACK_TTL_S
        expires = clock + max(1.0, lease)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT holder, expires_at, holder_proc FROM merge_lock WHERE id = 1"
            ).fetchone()
            held_by = str(row["holder"]) if row is not None else ""
            prior_proc = str(row["holder_proc"] or "") if row is not None else ""
            prior_expires = float(row["expires_at"]) if row is not None else 0.0
            if row is not None and held_by == clean and prior_proc == signature:
                # The same holder renewing its own lease: quiet by design.
                conn.execute(
                    "UPDATE merge_lock SET expires_at = ? WHERE id = 1", (expires,)
                )
                return True
            reason = ""
            if row is not None:
                live = _signature_is_live(prior_proc)
                if live is True:
                    # A live recorded process is never stolen, whoever asks.
                    return False
                if live is None and prior_expires > clock:
                    # Empty legacy row (or an unreadable platform): its TTL holds.
                    return False
                reason = "dead-holder" if live is False else "expired"
            conn.execute(
                """
                INSERT INTO merge_lock (id, holder, acquired_at, expires_at, holder_proc)
                VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  holder = excluded.holder,
                  acquired_at = excluded.acquired_at,
                  expires_at = excluded.expires_at,
                  holder_proc = excluded.holder_proc
                """,
                (clean, utc_now_iso(), expires, signature),
            )
            if reason:
                self._insert_event(
                    conn,
                    "merge_queue",
                    "lock",
                    "merge.lock_taken_over",
                    actor,
                    {
                        "holder": clean,
                        "prior_holder": held_by,
                        "prior_proc": prior_proc,
                        "prior_expires_at": prior_expires,
                        "reason": reason,
                        "expires_at": expires,
                    },
                )
            else:
                self._insert_event(
                    conn,
                    "merge_queue",
                    "lock",
                    "merge.lock_acquired",
                    actor,
                    {
                        "holder": clean,
                        "prior_holder": held_by,
                        "expires_at": expires,
                    },
                )
        return True

    def release_merge_lock(self, holder: str, *, actor: str = "merge") -> bool:
        """Release the queue lock only for the holder that owns it."""
        clean = str(holder or "").strip()
        with self.transaction() as conn:
            row = conn.execute("SELECT holder FROM merge_lock WHERE id = 1").fetchone()
            if row is None or str(row["holder"]) != clean:
                return False
            conn.execute("DELETE FROM merge_lock WHERE id = 1")
            self._insert_event(
                conn, "merge_queue", "lock", "merge.lock_released", actor, {"holder": clean}
            )
        return True

    def clear_stale_merge_lock(self, *, actor: str = "startup") -> dict[str, Any] | None:
        """Clear a merge-lock row whose recorded process is dead or empty.

        A live holder's row is left alone; a row the platform cannot identify
        (non-empty but unreadable signature) is left to its TTL. Returns the
        cleared row's facts, or ``None`` when nothing was cleared.
        """
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT holder, expires_at, holder_proc FROM merge_lock WHERE id = 1"
            ).fetchone()
            if row is None:
                return None
            prior_proc = str(row["holder_proc"] or "")
            live = _signature_is_live(prior_proc)
            if live is True:
                return None
            if live is None and prior_proc:
                return None
            facts: dict[str, Any] = {
                "holder": str(row["holder"]),
                "prior_proc": prior_proc,
                "expires_at": float(row["expires_at"]),
                "reason": "dead-holder" if live is False else "empty-signature",
            }
            conn.execute("DELETE FROM merge_lock WHERE id = 1")
            self._insert_event(
                conn, "merge_queue", "lock", "merge.lock_cleared", actor, facts
            )
        return facts

    def merge_lock_holder(self, *, now: float | None = None) -> str:
        """The holder acquisition would see, or ``""`` when the queue is free.

        A dead recorded process reads free regardless of expiry (acquisition
        takes it over); a live one holds even past its TTL (a renewal is quiet
        but the process is alive); an empty or unreadable signature falls back
        to the TTL, exactly like acquisition.
        """
        clock = time.time() if now is None else float(now)
        row = self._conn().execute(
            "SELECT holder, expires_at, holder_proc FROM merge_lock WHERE id = 1"
        ).fetchone()
        if row is None:
            return ""
        live = _signature_is_live(str(row["holder_proc"] or ""))
        if live is True:
            return str(row["holder"])
        if live is False:
            return ""
        return str(row["holder"]) if float(row["expires_at"]) > clock else ""

    # ------------------------------------------------------------------
    # Scheduled tasks
    # ------------------------------------------------------------------

    def list_scheduled_tasks(self) -> list[ScheduledTask]:
        rows = self._conn().execute(
            "SELECT * FROM scheduled_tasks ORDER BY name"
        ).fetchall()
        return [_row_to_scheduled_task(r) for r in rows]

    def get_scheduled_task(self, name: str) -> ScheduledTask | None:
        row = self._conn().execute(
            "SELECT * FROM scheduled_tasks WHERE name = ?", (str(name),)
        ).fetchone()
        return None if row is None else _row_to_scheduled_task(row)

    def require_scheduled_task(self, name: str) -> ScheduledTask:
        task = self.get_scheduled_task(name)
        if task is None:
            raise NotFoundError(f"scheduled task not found: {str(name)!r}")
        return task

    def ensure_scheduled_task(
        self,
        name: str,
        title: str,
        *,
        interval_s: int,
        timeout_s: int,
        at_hour: str = "",
        owner: str = "operator",
        enabled: bool = True,
    ) -> bool:
        """Insert the row once; an operator's interval/enabled edits are never overwritten."""
        clean = str(name).strip()
        if not clean:
            raise ValueError("scheduled task name must be non-empty")
        if int(interval_s) < 60:
            raise ValueError("scheduled task interval_s must be at least 60")
        if int(timeout_s) <= 0:
            raise ValueError("scheduled task timeout_s must be positive")
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO scheduled_tasks
                  (name, title, owner, interval_s, at_hour, enabled, timeout_s,
                   next_run_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    clean,
                    str(title).strip() or clean,
                    str(owner).strip() or "operator",
                    int(interval_s),
                    str(at_hour or "").strip(),
                    1 if enabled else 0,
                    int(timeout_s),
                    now,
                    now,
                ),
            )
            return cur.rowcount > 0

    def claim_scheduled_task(
        self,
        name: str,
        holder: str,
        *,
        now: float | None = None,
        actor: str = "scheduler",
    ) -> bool:
        """Claim a due, enabled row; ``False`` when it is not due or a live run owns it.

        The due test, the live-signature test and the claim write share one
        transaction, so two passes race a dead claim and exactly one wins. A
        live recorded process is never displaced; an empty signature falls back
        to reclaimable because the platform offered no identity to protect.
        """
        clean = str(name).strip()
        who = str(holder).strip()
        if not clean or not who:
            raise ValueError("scheduled claim needs a name and a holder")
        clock = time.time() if now is None else float(now)
        signature = _process_signature()
        now_iso = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE name = ?", (clean,)
            ).fetchone()
            if row is None or not bool(row["enabled"]):
                return False
            if float(row["next_run_at"]) > clock:
                return False
            claim_holder = str(row["claim_holder"] or "")
            claim_proc = str(row["claim_proc"] or "")
            if claim_holder:
                live = _signature_is_live(claim_proc)
                if live is True or (live is None and claim_proc):
                    return False
            conn.execute(
                """
                UPDATE scheduled_tasks SET
                  claim_holder = ?, claim_proc = ?, claim_started_at = ?,
                  last_started_at = ?, updated_at = ?
                WHERE name = ?
                """,
                (who, signature, now_iso, now_iso, now_iso, clean),
            )
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.started",
                actor,
                {
                    "holder": who,
                    "proc": signature,
                    "due_at": float(row["next_run_at"]),
                    "prior_holder": claim_holder,
                    "prior_proc": claim_proc,
                },
            )
        return True

    def finish_scheduled_task(
        self,
        name: str,
        *,
        outcome: str,
        detail: str = "",
        duration_s: float = 0.0,
        next_run_at: float,
        failures: int,
        actor: str = "scheduler",
    ) -> ScheduledTask:
        """Record one run's outcome, release its claim, and set the next due time."""
        clean = str(name).strip()
        text = str(detail or "")[:2000]
        now_iso = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE scheduled_tasks SET
                  last_finished_at = ?, last_outcome = ?, last_detail = ?,
                  last_duration_s = ?, failures = ?, next_run_at = ?,
                  claim_holder = '', claim_proc = '', claim_started_at = '',
                  updated_at = ?
                WHERE name = ?
                """,
                (
                    now_iso,
                    str(outcome or "unknown"),
                    text,
                    max(0.0, float(duration_s)),
                    max(0, int(failures)),
                    float(next_run_at),
                    now_iso,
                    clean,
                ),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"scheduled task not found: {clean!r}")
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.finished",
                actor,
                {
                    "outcome": str(outcome or "unknown"),
                    "detail": text,
                    "duration_s": max(0.0, float(duration_s)),
                    "next_run_at": float(next_run_at),
                    "failures": max(0, int(failures)),
                },
            )
        return self.require_scheduled_task(clean)

    def recover_scheduled_claims(
        self, *, now: float | None = None, actor: str = "startup"
    ) -> list[str]:
        """Release claims whose recorded process is provably dead and rerun them now."""
        clock = time.time() if now is None else float(now)
        now_iso = utc_now_iso()
        recovered: list[str] = []
        rows = self._conn().execute(
            "SELECT * FROM scheduled_tasks WHERE claim_holder != '' ORDER BY name"
        ).fetchall()
        for row in rows:
            name = str(row["name"])
            prior_proc = str(row["claim_proc"] or "")
            if _signature_is_live(prior_proc) is not False:
                continue
            with self.transaction() as conn:
                conn.execute(
                    """
                    UPDATE scheduled_tasks SET
                      claim_holder = '', claim_proc = '', claim_started_at = '',
                      next_run_at = ?, updated_at = ?
                    WHERE name = ? AND claim_proc = ?
                    """,
                    (clock, now_iso, name, prior_proc),
                )
                self._insert_event(
                    conn,
                    "scheduled_task",
                    name,
                    "scheduled_task.claim_recovered",
                    actor,
                    {
                        "prior_holder": str(row["claim_holder"]),
                        "prior_proc": prior_proc,
                        "next_run_at": clock,
                    },
                )
            recovered.append(name)
        return recovered

    def request_scheduled_run(
        self, name: str, *, actor: str = "operator", now: float | None = None
    ) -> ScheduledTask:
        """Make an existing task due on the next pass (Run now)."""
        clean = str(name).strip()
        clock = time.time() if now is None else float(now)
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE scheduled_tasks SET next_run_at = ?, updated_at = ? WHERE name = ?",
                (clock, utc_now_iso(), clean),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"scheduled task not found: {clean!r}")
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.run_requested",
                actor,
                {"next_run_at": clock},
            )
        return self.require_scheduled_task(clean)

    def apply_scheduled_schedule(
        self,
        name: str,
        *,
        enabled: bool,
        interval_s: int,
        at_hour: str,
        next_run_at: float,
        timeout_s: int | None = None,
        actor: str = "config",
    ) -> ScheduledTask:
        """Apply the merged config/``schedules.toml`` values to the row (the DB is a cache).

        ``timeout_s`` is applied only when the caller owns it (the budget-owned
        watch row); ``None`` leaves the row's own value alone.
        """
        clean = str(name).strip()
        now = utc_now_iso()
        assignments = ["enabled = ?", "interval_s = ?", "at_hour = ?", "next_run_at = ?"]
        params: list[Any] = [
            1 if enabled else 0,
            int(interval_s),
            str(at_hour or "").strip(),
            float(next_run_at),
        ]
        payload: dict[str, Any] = {
            "enabled": bool(enabled),
            "interval_s": int(interval_s),
            "at_hour": str(at_hour or "").strip(),
        }
        if timeout_s is not None:
            assignments.append("timeout_s = ?")
            params.append(int(timeout_s))
            payload["timeout_s"] = int(timeout_s)
        assignments.append("updated_at = ?")
        params.append(now)
        params.append(clean)
        with self.transaction() as conn:
            cur = conn.execute(
                f"UPDATE scheduled_tasks SET {', '.join(assignments)} WHERE name = ?",
                params,
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"scheduled task not found: {clean!r}")
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.updated",
                actor,
                payload,
            )
        return self.require_scheduled_task(clean)

    def set_scheduled_task_enabled(
        self, name: str, *, enabled: bool, actor: str = "operator"
    ) -> ScheduledTask:
        clean = str(name).strip()
        flag = 1 if enabled else 0
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE scheduled_tasks SET enabled = ?, updated_at = ? WHERE name = ?",
                (flag, utc_now_iso(), clean),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"scheduled task not found: {clean!r}")
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.enabled" if enabled else "scheduled_task.disabled",
                actor,
                {"enabled": bool(enabled)},
            )
        return self.require_scheduled_task(clean)

    def set_scheduled_task_interval(
        self, name: str, *, interval_s: int, actor: str = "operator"
    ) -> ScheduledTask:
        """Change one task's cadence, leaving its next run where it is."""
        clean = str(name).strip()
        interval = int(interval_s)
        if interval < 60:
            raise ValueError("scheduled task interval_s must be at least 60")
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE scheduled_tasks SET interval_s = ?, updated_at = ? WHERE name = ?",
                (interval, utc_now_iso(), clean),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"scheduled task not found: {clean!r}")
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.interval",
                actor,
                {"interval_s": interval},
            )
        return self.require_scheduled_task(clean)

    def set_scheduled_next_run(
        self,
        name: str,
        next_run_at: float,
        *,
        actor: str = "watch",
        reason: str = "",
    ) -> ScheduledTask:
        """Move one task's next pass; the repair for a cadence that predates its failure."""
        clean = str(name).strip()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE scheduled_tasks SET next_run_at = ?, updated_at = ? WHERE name = ?",
                (float(next_run_at), utc_now_iso(), clean),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"scheduled task not found: {clean!r}")
            self._insert_event(
                conn,
                "scheduled_task",
                clean,
                "scheduled_task.rescheduled",
                actor,
                {"next_run_at": float(next_run_at), "reason": reason[:500]},
            )
        return self.require_scheduled_task(clean)

    # ------------------------------------------------------------------
    # Watch findings
    # ------------------------------------------------------------------

    def upsert_watch_finding(
        self,
        *,
        key: str,
        detector: str,
        severity: str,
        subject: str,
        evidence: dict[str, Any],
        state: str,
        actor: str = "watch",
        now_iso: str | None = None,
    ) -> WatchFinding:
        """Record one sighting: a repeat key keeps its first_seen and updates the rest."""
        clean_key = str(key).strip()
        if not clean_key:
            raise ValueError("watch finding key must be non-empty")
        if state not in WATCH_STATES:
            raise ValueError(f"unknown watch finding state: {state!r}")
        if severity not in WATCH_SEVERITIES:
            raise ValueError(f"unknown watch finding severity: {severity!r}")
        now = now_iso or utc_now_iso()
        with self.transaction() as conn:
            prior = conn.execute(
                "SELECT state, first_seen FROM watch_findings WHERE key = ?", (clean_key,)
            ).fetchone()
            first_seen = str(prior["first_seen"]) if prior is not None else now
            prior_state = str(prior["state"]) if prior is not None else ""
            conn.execute(
                """
                INSERT INTO watch_findings (
                  key, detector, severity, subject, evidence_json, state,
                  first_seen, last_seen
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  detector = excluded.detector,
                  severity = excluded.severity,
                  subject = excluded.subject,
                  evidence_json = excluded.evidence_json,
                  state = excluded.state,
                  last_seen = excluded.last_seen
                """,
                (
                    clean_key,
                    detector,
                    severity,
                    subject,
                    _dump_json(evidence),
                    state,
                    first_seen,
                    now,
                ),
            )
            self._insert_event(
                conn,
                "watch_finding",
                clean_key,
                "watch.finding_opened" if prior is None else "watch.finding_seen",
                actor,
                {
                    "detector": detector,
                    "severity": severity,
                    "subject": subject,
                    "state": state,
                    "prior_state": prior_state,
                },
            )
            row = conn.execute(
                "SELECT * FROM watch_findings WHERE key = ?", (clean_key,)
            ).fetchone()
        return _row_to_watch_finding(row)

    def get_watch_finding(self, key: str) -> WatchFinding | None:
        row = self._conn().execute(
            "SELECT * FROM watch_findings WHERE key = ?", (str(key),)
        ).fetchone()
        return None if row is None else _row_to_watch_finding(row)

    def list_watch_findings(self, *, state: str | None = None) -> list[WatchFinding]:
        if state is not None:
            rows = self._conn().execute(
                "SELECT * FROM watch_findings WHERE state = ? ORDER BY last_seen DESC, key",
                (str(state),),
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT * FROM watch_findings ORDER BY last_seen DESC, key"
            ).fetchall()
        return [_row_to_watch_finding(row) for row in rows]

    def close_watch_finding(
        self, key: str, *, actor: str = "watch", now_iso: str | None = None
    ) -> WatchFinding | None:
        """Close one finding because its evidence stopped; never deletes the row."""
        now = now_iso or utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM watch_findings WHERE key = ?", (str(key),)
            ).fetchone()
            if row is None:
                return None
            if str(row["state"]) != "closed":
                conn.execute(
                    "UPDATE watch_findings SET state = 'closed', last_seen = ? WHERE key = ?",
                    (now, str(key)),
                )
                self._insert_event(
                    conn, "watch_finding", str(key), "watch.finding_closed", actor,
                    {"detector": str(row["detector"])},
                )
            updated = conn.execute(
                "SELECT * FROM watch_findings WHERE key = ?", (str(key),)
            ).fetchone()
        return _row_to_watch_finding(updated)

    def set_watch_finding_action(
        self,
        key: str,
        *,
        state: str,
        action: str,
        agent_run_id: str = "",
        actor: str = "watch",
        now_iso: str | None = None,
    ) -> WatchFinding:
        """Record what the pass did about a finding (repair or escalation)."""
        if state not in WATCH_STATES:
            raise ValueError(f"unknown watch finding state: {state!r}")
        now = now_iso or utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE watch_findings SET state = ?, action = ?, action_at = ?,
                  agent_run_id = ?
                WHERE key = ?
                """,
                (state, action[:500], now, agent_run_id, str(key)),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"watch finding not found: {str(key)!r}")
            self._insert_event(
                conn, "watch_finding", str(key), "watch.finding_action", actor,
                {"state": state, "action": action[:500], "agent_run_id": agent_run_id},
            )
            row = conn.execute(
                "SELECT * FROM watch_findings WHERE key = ?", (str(key),)
            ).fetchone()
        return _row_to_watch_finding(row)

    # ------------------------------------------------------------------
    # Storage ledger: append-only admissions and measured frees
    # ------------------------------------------------------------------

    def append_storage_entry(
        self,
        *,
        kind: str,
        bytes: int,
        subject: str,
        receipt: str,
        models: int = 0,
        item_id: str = "",
        paired_id: str = "",
        note: str = "",
        actor: str = "storage",
        now_iso: str | None = None,
    ) -> StorageEntry:
        """One ledger row; a replay of ``(kind, subject, receipt)`` returns the first."""
        if kind not in {"admit", "free"}:
            raise ValueError(f"unknown storage ledger kind: {kind!r}")
        clean_subject = str(subject).strip()
        clean_receipt = str(receipt).strip()
        if not clean_subject or not clean_receipt:
            raise ValueError("a storage ledger row needs a subject and a receipt")
        amount = int(bytes)
        count = int(models)
        if amount < 0 or count < 0:
            raise ValueError("storage ledger bytes and models must be non-negative")
        now = now_iso or utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM storage_ledger WHERE kind = ? AND subject = ? AND receipt = ?",
                (kind, clean_subject, clean_receipt),
            ).fetchone()
            if existing is not None:
                return _row_to_storage_entry(existing)
            entry_id = _new_id("storage")
            conn.execute(
                "INSERT INTO storage_ledger (id, created_at, kind, bytes, models, subject, "
                "item_id, paired_id, note, receipt) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry_id,
                    now,
                    kind,
                    amount,
                    count,
                    clean_subject,
                    str(item_id or ""),
                    str(paired_id or ""),
                    str(note or ""),
                    clean_receipt,
                ),
            )
            self._insert_event(
                conn,
                "storage",
                entry_id,
                f"storage.{kind}",
                actor,
                {
                    "bytes": amount,
                    "models": count,
                    "subject": clean_subject,
                    "item_id": str(item_id or ""),
                    "receipt": clean_receipt,
                },
            )
            row = conn.execute(
                "SELECT * FROM storage_ledger WHERE id = ?", (entry_id,)
            ).fetchone()
        return _row_to_storage_entry(row)

    def get_storage_entry(
        self, *, kind: str, subject: str, receipt: str
    ) -> StorageEntry | None:
        row = self._conn().execute(
            "SELECT * FROM storage_ledger WHERE kind = ? AND subject = ? AND receipt = ?",
            (str(kind), str(subject).strip(), str(receipt).strip()),
        ).fetchone()
        return None if row is None else _row_to_storage_entry(row)

    def list_storage_entries(
        self, *, kind: str | None = None, limit: int | None = 20
    ) -> list[StorageEntry]:
        sql = "SELECT * FROM storage_ledger"
        params: list[Any] = []
        if kind is not None:
            sql += " WHERE kind = ?"
            params.append(str(kind))
        sql += " ORDER BY created_at DESC, rowid DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_storage_entry(row) for row in rows]

    def unpaired_freed(self) -> dict[str, int]:
        """The free rows no admit has consumed: the only credit an admit may pair."""
        row = self._conn().execute(
            "SELECT COUNT(*) AS rows, COALESCE(SUM(bytes), 0) AS bytes, "
            "COALESCE(SUM(models), 0) AS models FROM storage_ledger "
            "WHERE kind = 'free' AND paired_id = ''"
        ).fetchone()
        return {
            "rows": int(row["rows"]),
            "bytes": int(row["bytes"]),
            "models": int(row["models"]),
        }

    def consume_credit(self, admit_id: str, *, bytes: int, models: int = 0) -> list[str]:
        """Stamp whole unpaired free rows oldest-first until both sums cover the admit."""
        need_bytes = max(0, int(bytes))
        need_models = max(0, int(models))
        with self.transaction() as conn:
            admit = conn.execute(
                "SELECT kind FROM storage_ledger WHERE id = ?", (str(admit_id),)
            ).fetchone()
            if admit is None or str(admit["kind"]) != "admit":
                raise NotFoundError(f"storage admit row not found: {admit_id!r}")
            rows = conn.execute(
                "SELECT id, bytes, models FROM storage_ledger WHERE kind = 'free' "
                "AND paired_id = '' ORDER BY created_at, rowid"
            ).fetchall()
            chosen: list[sqlite3.Row] = []
            got_bytes = got_models = 0
            for row in rows:
                if got_bytes >= need_bytes and got_models >= need_models:
                    break
                amount = int(row["bytes"])
                count = int(row["models"])
                if amount == 0 and count == 0:
                    continue
                chosen.append(row)
                got_bytes += amount
                got_models += count
            if got_bytes < need_bytes or got_models < need_models:
                raise ValueError(
                    f"unpaired free credit covers {got_bytes} bytes / {got_models} models, "
                    f"not {need_bytes} / {need_models}"
                )
            for row in chosen:
                conn.execute(
                    "UPDATE storage_ledger SET paired_id = ? WHERE id = ?",
                    (str(admit_id), str(row["id"])),
                )
            return [str(row["id"]) for row in chosen]

    def storage_models_present(self, subject: str) -> bool:
        """True when the ledger's net model count says the repo is in the cache."""
        row = self._conn().execute(
            "SELECT COALESCE(SUM(CASE kind WHEN 'admit' THEN models ELSE -models END), 0) "
            "AS net FROM storage_ledger WHERE subject = ?",
            (str(subject).strip(),),
        ).fetchone()
        return int(row["net"]) > 0

    def storage_preauthorized_used(self, subject: str) -> bool:
        row = self._conn().execute(
            "SELECT 1 FROM storage_ledger WHERE kind = 'admit' AND subject = ? "
            "AND note = 'preauthorized' LIMIT 1",
            (str(subject).strip(),),
        ).fetchone()
        return row is not None

    def storage_summary(self) -> dict[str, int]:
        row = self._conn().execute(
            "SELECT "
            "COALESCE(SUM(CASE WHEN kind = 'admit' THEN 1 ELSE 0 END), 0) AS admit_rows, "
            "COALESCE(SUM(CASE WHEN kind = 'free' THEN 1 ELSE 0 END), 0) AS free_rows, "
            "COALESCE(SUM(CASE WHEN kind = 'admit' THEN bytes ELSE 0 END), 0) AS admitted_bytes, "
            "COALESCE(SUM(CASE WHEN kind = 'free' THEN bytes ELSE 0 END), 0) AS freed_bytes, "
            "COALESCE(SUM(CASE WHEN kind = 'free' AND paired_id = '' THEN bytes ELSE 0 END), 0) "
            "AS unpaired_bytes, "
            "COALESCE(SUM(CASE WHEN kind = 'free' AND paired_id = '' THEN models ELSE 0 END), 0) "
            "AS unpaired_models FROM storage_ledger"
        ).fetchone()
        return {key: int(row[key]) for key in row.keys()}

    def gate_pass_cached(
        self, tree_sha: str, base_sha: str, gate_version: str
    ) -> bool:
        """True when a local-gate pass is recorded for this exact key."""
        row = self._conn().execute(
            "SELECT 1 FROM gate_pass_cache "
            "WHERE tree_sha = ? AND base_sha = ? AND gate_version = ? LIMIT 1",
            (tree_sha, base_sha, gate_version),
        ).fetchone()
        return row is not None

    def record_gate_pass(
        self,
        tree_sha: str,
        base_sha: str,
        gate_version: str,
        *,
        pr_number: int,
    ) -> None:
        """Record one local-gate pass and prune the cache to its count cap.

        Only passes are ever stored; a red gate writes nothing, so it re-runs.
        A rewrite of the same key replaces the row (same fact, newest pr).
        """
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO gate_pass_cache "
                "(tree_sha, base_sha, gate_version, pr_number, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (tree_sha, base_sha, gate_version, int(pr_number), utc_now_iso()),
            )
            conn.execute(
                "DELETE FROM gate_pass_cache WHERE rowid NOT IN ("
                "SELECT rowid FROM gate_pass_cache "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?)",
                (GATE_PASS_CACHE_CAP,),
            )

    # ------------------------------------------------------------------
    # Pull-request record: ownership and state, never an arm authority
    # ------------------------------------------------------------------

    def record_published_pr(
        self,
        item_id: str | None,
        pr_url: str,
        *,
        branch: str = "",
        commit_sha: str = "",
        base: str = "",
    ) -> dict[str, Any] | None:
        """Record a freshly published PR; a URL with no repo/number records nothing.

        The publish has already happened, so a failure here is recorded as an
        event and swallowed: it must never sink a published PR. A resolved
        ``item_id`` survives a later publish that passes ``None``, and a
        terminal state is never reset.
        """
        repo = pr_slug(pr_url)
        number = _pull_request_number(pr_url)
        if not repo or number is None:
            return None
        now = utc_now_iso()
        try:
            with self.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO pull_requests
                      (repo, number, item_id, head_branch, base_branch, head_sha, state,
                       factory, first_seen_at, last_checked_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'open', 1, ?, ?)
                    ON CONFLICT(repo, number) DO UPDATE SET
                      item_id = COALESCE(excluded.item_id, pull_requests.item_id),
                      head_branch = excluded.head_branch,
                      base_branch = excluded.base_branch,
                      head_sha = excluded.head_sha,
                      last_checked_at = excluded.last_checked_at
                    """,
                    (
                        repo,
                        number,
                        item_id,
                        branch,
                        base or "main",
                        commit_sha,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM pull_requests WHERE repo = ? AND number = ?",
                    (repo, number),
                ).fetchone()
        except Exception as exc:  # noqa: BLE001 - bookkeeping never sinks a publish
            logging.getLogger(__name__).warning(
                "pull request record failed for %s: %s", pr_url, exc
            )
            try:
                self.append_event(
                    "pr",
                    str(number),
                    "pr.record_failed",
                    payload={"pr_url": str(pr_url), "error": str(exc)[:300]},
                )
            except Exception:  # noqa: BLE001 - the record is already lost
                pass
            return None
        return dict(row)

    def upsert_pull_request_state(
        self,
        repo: str,
        number: int,
        *,
        state: str,
        head_branch: str = "",
        base_branch: str = "",
        head_sha: str = "",
        gate_verdict: str = "",
        factory: int | None = None,
        item_id: str | None = None,
        owner_basis: str = "",
        merge_item_id: str = "",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Record one pass's observation of a PR; terminal rows never regress.

        ``item_id`` is sticky: a resolved owner is never overwritten with NULL.
        ``factory`` defaults to the branch family, so a foreign branch is
        recorded but never treated as factory work.
        """
        clean_repo = str(repo or "").strip()
        if not clean_repo:
            raise ValueError("pull request repo must be non-empty")
        number = int(number)
        if number <= 0:
            raise ValueError("pull request number must be positive")
        if state not in PR_STATES:
            raise ValueError(f"unknown pull request state: {state!r}")
        now = now_iso or utc_now_iso()
        with self.transaction() as conn:
            prior = conn.execute(
                "SELECT * FROM pull_requests WHERE repo = ? AND number = ?",
                (clean_repo, number),
            ).fetchone()
            if prior is not None and str(prior["state"]) in PR_TERMINAL_STATES:
                conn.execute(
                    "UPDATE pull_requests SET last_checked_at = ? "
                    "WHERE repo = ? AND number = ?",
                    (now, clean_repo, number),
                )
            else:
                branch = head_branch or (str(prior["head_branch"]) if prior else "")
                if factory is None:
                    factory = (
                        int(prior["factory"])
                        if prior is not None
                        else int(branch.startswith("autofactory/"))
                    )
                terminal = now if state in PR_TERMINAL_STATES else ""
                conn.execute(
                    """
                    INSERT INTO pull_requests (
                      repo, number, item_id, head_branch, base_branch, head_sha,
                      state, gate_verdict, factory, last_checked_at, first_seen_at,
                      merge_item_id, owner_basis, terminal_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(repo, number) DO UPDATE SET
                      item_id = COALESCE(excluded.item_id, pull_requests.item_id),
                      head_branch = excluded.head_branch,
                      base_branch = excluded.base_branch,
                      head_sha = excluded.head_sha,
                      state = excluded.state,
                      gate_verdict = excluded.gate_verdict,
                      factory = excluded.factory,
                      last_checked_at = excluded.last_checked_at,
                      merge_item_id = CASE WHEN excluded.merge_item_id != ''
                        THEN excluded.merge_item_id ELSE pull_requests.merge_item_id END,
                      owner_basis = CASE WHEN excluded.owner_basis != ''
                        THEN excluded.owner_basis ELSE pull_requests.owner_basis END,
                      terminal_at = CASE WHEN excluded.terminal_at != ''
                        THEN excluded.terminal_at ELSE pull_requests.terminal_at END
                    """,
                    (
                        clean_repo,
                        number,
                        item_id,
                        branch,
                        base_branch or "main",
                        head_sha,
                        state,
                        gate_verdict,
                        factory,
                        now,
                        now,
                        merge_item_id,
                        owner_basis,
                        terminal,
                    ),
                )
            row = conn.execute(
                "SELECT * FROM pull_requests WHERE repo = ? AND number = ?",
                (clean_repo, number),
            ).fetchone()
        return dict(row)

    def close_pull_request(
        self,
        repo: str,
        number: int,
        *,
        state: str = "closed",
        reason: str = "",
        actor: str = "policy",
    ) -> dict[str, Any] | None:
        """Mark a PR record terminal; an absent row is created terminal.

        The pass may close a PR it never recorded (a superseded open PR), so the
        close writes the row rather than losing the fact. ``state`` is
        ``merged`` or ``closed``; a later observation never clears either.
        """
        if state not in PR_TERMINAL_STATES:
            raise ValueError(f"not a terminal pull request state: {state!r}")
        clean_repo = str(repo or "").strip()
        if not clean_repo:
            raise ValueError("pull request repo must be non-empty")
        number = int(number)
        if number <= 0:
            raise ValueError("pull request number must be positive")
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO pull_requests
                  (repo, number, state, last_checked_at, first_seen_at,
                   closed_reason, terminal_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, number) DO UPDATE SET
                  state = excluded.state,
                  last_checked_at = excluded.last_checked_at,
                  closed_reason = CASE WHEN excluded.closed_reason != ''
                    THEN excluded.closed_reason ELSE pull_requests.closed_reason END,
                  terminal_at = CASE WHEN pull_requests.terminal_at != ''
                    THEN pull_requests.terminal_at ELSE excluded.terminal_at END
                """,
                (clean_repo, number, state, now, now, str(reason or ""), now),
            )
            self._insert_event(
                conn,
                "pr",
                str(number),
                "pr.record_closed",
                actor,
                {"repo": clean_repo, "state": state, "reason": str(reason or "")[:300]},
            )
            row = conn.execute(
                "SELECT * FROM pull_requests WHERE repo = ? AND number = ?",
                (clean_repo, number),
            ).fetchone()
        return dict(row)

    def bump_pr_repair(self, repo: str, number: int) -> int:
        """Count one repair card for a PR; returns the new count (0 without a row)."""
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE pull_requests SET repair_attempts = repair_attempts + 1, "
                "last_checked_at = ? WHERE repo = ? AND number = ?",
                (utc_now_iso(), str(repo), int(number)),
            )
            if cur.rowcount != 1:
                return 0
            row = conn.execute(
                "SELECT repair_attempts FROM pull_requests WHERE repo = ? AND number = ?",
                (str(repo), int(number)),
            ).fetchone()
        return int(row["repair_attempts"]) if row is not None else 0

    def update_pull_request(
        self,
        repo: str,
        number: int,
        *,
        conflict_signature: str = "",
        escalation_gate_id: str = "",
        closed_reason: str = "",
    ) -> dict[str, Any] | None:
        """Update the record's block/escalation bookkeeping; absent rows are untouched.

        Only the fields the caller names are written, so a block never clears an
        escalation and a decision never clears the last conflict signature.
        """
        assignments: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("conflict_signature", conflict_signature),
            ("escalation_gate_id", escalation_gate_id),
            ("closed_reason", closed_reason),
        ):
            if value:
                assignments.append(f"{column} = ?")
                params.append(str(value)[:1000])
        if not assignments:
            return self.pull_request(repo, number)
        params.extend([str(repo), int(number)])
        with self.transaction() as conn:
            conn.execute(
                f"UPDATE pull_requests SET {', '.join(assignments)} "
                "WHERE repo = ? AND number = ?",
                params,
            )
            row = conn.execute(
                "SELECT * FROM pull_requests WHERE repo = ? AND number = ?",
                (str(repo), int(number)),
            ).fetchone()
        return None if row is None else dict(row)

    def note_pr_conflict(self, pr_url: str, signature: str) -> dict[str, Any] | None:
        """Keep the last conflict signature on a published PR's record."""
        repo = pr_slug(pr_url)
        number = _pull_request_number(pr_url)
        if not repo or number is None or not signature:
            return None
        return self.update_pull_request(
            repo, number, conflict_signature=str(signature)
        )

    def list_pull_requests(
        self, *, repo: str = "", state: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo:
            clauses.append("repo = ?")
            params.append(str(repo))
        if state is not None:
            clauses.append("state = ?")
            params.append(str(state))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn().execute(
            f"SELECT * FROM pull_requests{where} ORDER BY number DESC", params
        ).fetchall()
        return [dict(row) for row in rows]

    def pull_request(self, repo: str, number: int) -> dict[str, Any] | None:
        row = self._conn().execute(
            "SELECT * FROM pull_requests WHERE repo = ? AND number = ?",
            (str(repo), int(number)),
        ).fetchone()
        return None if row is None else dict(row)

    def request_pr_merge(
        self,
        pr_number: int,
        *,
        requester: str = "operator",
        source_item_id: str = "",
        pr_url: str = "",
    ) -> dict[str, Any]:
        """Queue the merge job for an open PR, once per PR.

        A second request returns the existing job instead of creating another.

        ``source_item_id`` lets the reconciler name the owner it linked by
        branch/body even when that item's top-level ``pr_url`` is blank;
        ``pr_url`` is then the live PR URL the job stores. The board's Merge
        button passes neither and the original URL scan applies.

        Job item contract, consumed by the backend merge worker:
          * kind ``merge_pr``, track ``support``, stage ``backlog``, status
            ``queued``; id ``item-merge-pr-<number>`` (stable, so the queue is
            idempotent per PR).
          * ``spec.merge``: ``pr_number``, ``pr_url``, ``source_item_id``,
            ``head_branch``, ``base_branch``, ``requester``, ``state``
            (queued|running|armed|merged|blocked), ``mode`` and ``armed_head``
            while GitHub owns the wait, ``merge_commit``, ``blocked_reason``,
            ``fix_item_id``.
          * Events: ``item.merge_requested`` from this call; the worker writes
            ``item.merge_state`` on every change with ``state``,
            ``merge_commit``, ``blocked_reason`` and ``fix_item_id``.
        The worker owns conflict resolution, pipeline checks and the merge; the
        board only renders the job's state and never merges anything itself.
        """
        number = int(pr_number)
        source: Item | None = None
        if source_item_id:
            source = self.get_item(source_item_id)
            if source is None or source.kind is ItemKind.MERGE_PR:
                raise NotFoundError(
                    f"item {source_item_id!r} cannot own pull request #{number}"
                )
            if not _item_claims_pr(source, number):
                raise NotFoundError(
                    f"item {source_item_id!r} records a different pull request than #{number}"
                )
        else:
            for item in self.list_items(include_dismissed=True):
                if _recorded_pr_number(item) == number:
                    source = item
                    break
        if source is None:
            raise NotFoundError(f"no pull request #{number} is recorded on an item")
        live_url = str(pr_url or source.pr_url or "")
        job_id = f"item-merge-pr-{number}"
        job = self.get_item(job_id)
        if job is None:
            spec = source.spec if isinstance(source.spec, dict) else {}
            merge = {
                "pr_number": number,
                "pr_url": live_url,
                "source_item_id": source.id,
                "head_branch": str(source.pr_branch or ""),
                "base_branch": str(spec.get("pr_base") or "main"),
                "requester": str(requester or "operator")[:80],
                "state": "queued",
                "merge_commit": "",
                "blocked_reason": "",
                "fix_item_id": "",
            }
            job = self.create_item(
                kind="merge_pr",
                title=f"Merge PR #{number} — {source.title}",
                item_id=job_id,
                track="support",
                source="maintenance",
                stage="backlog",
                status="queued",
                pr_url=live_url,
                pr_branch=str(source.pr_branch or ""),
                spec={"merge": merge},
                actor=str(requester or "operator"),
            )
            self.append_event(
                "item",
                job.id,
                "item.merge_requested",
                actor=str(requester or "operator"),
                payload={
                    "pr_number": number,
                    "head_branch": merge["head_branch"],
                    "base_branch": merge["base_branch"],
                },
            )
        else:
            job = self._rearm_blocked_merge_job(
                job, requester=str(requester or "operator")
            )
        return self.merge_job_state(job)

    def _rearm_blocked_merge_job(self, job: Item, *, requester: str) -> Item:
        """A fresh merge request on a blocked job re-queues it (the retry button).

        The blocked reason travels in the event; the job's spec returns to
        ``queued`` so the board shows it waiting, and the next dispatch runs the
        whole resolve → rebase → gate → CI → merge path again.
        """
        if job.status is not ItemStatus.BLOCKED:
            return job
        spec = job.spec if isinstance(job.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        prior_reason = str(merge.get("blocked_reason") or "")
        merge = {
            key: value
            for key, value in merge.items()
            if not key.startswith("batch_") and not key.startswith("queue_")
        }
        now = utc_now_iso()
        merge.update(
            {
                "state": "queued",
                "mode": "",
                "owner": "",
                "armed_head": "",
                "armed_at": 0.0,
                "blocked_reason": "",
                "prior_blocked_reason": prior_reason,
                "requester": requester[:80],
                "escalated": False,
                "escalation_gate_id": "",
                "wait_started_at": now,
                "wait_alerted_at": "",
                "blocked_at": "",
                "last_retry_at": now,
            }
        )
        merge.pop("conflict_verdict", None)
        merge.pop("verified_conflict", None)
        with self.transaction() as conn:
            self._insert_event(
                conn,
                "item",
                job.id,
                "item.merge_requested",
                requester,
                {
                    "pr_number": int(merge.get("pr_number") or 0),
                    "retry": True,
                    "prior_blocked_reason": prior_reason,
                },
            )
        updated = self.transition_item(
            job.id,
            to_status=ItemStatus.QUEUED,
            expected_status=ItemStatus.BLOCKED,
            updates={"spec": {**spec, "merge": merge}, "next_retry_at": 0.0},
            actor=requester,
            reason=f"operator requested the merge of PR #{int(merge.get('pr_number') or 0)} again",
        )
        return updated

    def merge_job_state(self, item: Item) -> dict[str, Any]:
        spec = item.spec if isinstance(item.spec, dict) else {}
        merge = spec.get("merge") if isinstance(spec.get("merge"), dict) else {}
        return {
            "ok": True,
            "item_id": item.id,
            "pr_number": int(merge.get("pr_number") or 0),
            "state": str(merge.get("state") or "queued"),
            "mode": str(merge.get("mode") or ""),
            "armed_head": str(merge.get("armed_head") or ""),
            "merge_commit": str(merge.get("merge_commit") or ""),
            "blocked_reason": str(merge.get("blocked_reason") or ""),
            "fix_item_id": str(merge.get("fix_item_id") or ""),
            "queue_retries": int(merge.get("queue_retries") or 0),
            "queue_state": str(merge.get("queue_state") or ""),
            "queue_ejection_reason": str(merge.get("queue_ejection_reason") or ""),
            "queue_resolver_case": str(merge.get("queue_resolver_case") or ""),
            "batch_id": str(merge.get("batch_id") or ""),
            "batch_position": merge.get("batch_position"),
        }

    def list_shipped(
        self, *, within_days: float = 7.0, include_dismissed: bool = False
    ) -> list[Item]:
        """Return items shipped within the retention window, newest first."""
        # ISO-8601 UTC strings from utc_now_iso() sort lexicographically.
        cutoff = (datetime.now(timezone.utc) - timedelta(days=within_days)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        dismissed = "" if include_dismissed else "AND dismissed_at = '' "
        rows = self._conn().execute(
            "SELECT * FROM items WHERE stage = 'done' AND shipped_at != '' "
            f"{dismissed}AND shipped_at >= ? ORDER BY shipped_at DESC, id ASC",
            (cutoff,),
        ).fetchall()
        return [_row_to_item(r) for r in rows]

    def count_shipped(
        self, *, within_days: float = 7.0, include_dismissed: bool = False
    ) -> int:
        """Count items shipped within the retention window; counting only."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=within_days)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        dismissed = "" if include_dismissed else "AND dismissed_at = '' "
        row = self._conn().execute(
            "SELECT COUNT(*) AS n FROM items WHERE stage = 'done' AND shipped_at != '' "
            f"{dismissed}AND shipped_at >= ?",
            (cutoff,),
        ).fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------
    # Board dismissal (gc-sweep)
    # ------------------------------------------------------------------

    def dismiss_item(
        self,
        item_id: str,
        *,
        rule: str = "",
        basis: str = "",
        window_s: float = 0.0,
        actor: str = "operator",
    ) -> Item:
        """Hide one terminal item's card from every board surface; reversible.

        Refuses a non-terminal item, an unresolved gate, an unfinished stage run
        and a PR that has not reached MERGED/CLOSED: a card only leaves the board
        once the work behind it is provably finished. Repeating the call is quiet.
        """
        clean = str(item_id).strip()
        item = self.get_item(clean)
        if item is None:
            raise NotFoundError(f"item not found: {clean!r}")
        if item.stage not in TERMINAL_STAGES:
            raise InvalidTransitionError(
                f"item {clean!r} is in {item.stage.value}; only done or retired items are dismissed"
            )
        if item.dismissed_at:
            return item
        unresolved = [
            g for g in self.list_gates(item_id=clean) if g.status not in RESOLVED_GATE_STATUSES
        ]
        if unresolved:
            raise ConflictError(
                f"item {clean!r} still has {len(unresolved)} unresolved gate(s)"
            )
        if any(not run.finished_at for run in self.list_stage_runs(item_id=clean)):
            raise ConflictError(f"item {clean!r} still has an unfinished stage run")
        if item.pr_url:
            pr_state = str((item.spec or {}).get("pr_state") or "").upper()
            if pr_state not in {"MERGED", "CLOSED"}:
                raise ConflictError(
                    f"item {clean!r} records {pr_state or 'no'} PR state; "
                    "only a merged or closed PR is dismissed"
                )
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE items SET dismissed_at = ?, updated_at = ? "
                "WHERE id = ? AND dismissed_at = ''",
                (now, now, clean),
            )
            if cur.rowcount == 0:
                row = conn.execute("SELECT * FROM items WHERE id = ?", (clean,)).fetchone()
                if row is None:
                    raise NotFoundError(f"item not found: {clean!r}")
                return _row_to_item(row)
            self._insert_event(
                conn,
                "item",
                clean,
                "gc.item_dismissed",
                actor,
                {
                    "rule": str(rule or "operator"),
                    "basis": str(basis or ""),
                    "window_s": max(0.0, float(window_s)),
                    "dismissed_at": now,
                },
            )
            row = conn.execute("SELECT * FROM items WHERE id = ?", (clean,)).fetchone()
            return _row_to_item(row)

    def undismiss_item(self, item_id: str, *, actor: str = "operator") -> Item:
        """Restore a dismissed card to the board; quiet when it was not dismissed."""
        clean = str(item_id).strip()
        item = self.get_item(clean)
        if item is None:
            raise NotFoundError(f"item not found: {clean!r}")
        if not item.dismissed_at:
            return item
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE items SET dismissed_at = '', updated_at = ? WHERE id = ?",
                (now, clean),
            )
            self._insert_event(
                conn, "item", clean, "gc.item_undismissed", actor, {"was": item.dismissed_at}
            )
            row = conn.execute("SELECT * FROM items WHERE id = ?", (clean,)).fetchone()
            return _row_to_item(row)

    def create_lane(self, name: str, *, actor: str = "operator") -> dict[str, Any]:
        clean = validate_lane_name(name)
        now = utc_now_iso()
        with self.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO lanes (name, created_at) VALUES (?, ?)", (clean, now)
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"lane already exists: {clean!r}") from exc
            self._insert_event(conn, "lane", clean, "lane.created", actor, {"name": clean})
        return {"name": clean, "created_at": now}

    def list_lanes(self) -> list[str]:
        rows = self._conn().execute("SELECT name FROM lanes ORDER BY name").fetchall()
        return [str(r["name"]) for r in rows]

    def retirement_choice(self, target_kind: str, target: str) -> dict[str, Any] | None:
        """One stored hold/selection row, or ``None``."""
        kind, clean = _retirement_target(target_kind, target)
        row = self._conn().execute(
            "SELECT * FROM retirement_choices WHERE target_kind = ? AND target = ?",
            (kind, clean),
        ).fetchone()
        return None if row is None else dict(row)

    def list_retirement_choices(self, *, kind: str | None = None) -> list[dict[str, Any]]:
        """Every stored row, by target kind and name."""
        if kind is None:
            rows = self._conn().execute(
                "SELECT * FROM retirement_choices ORDER BY target_kind ASC, target ASC"
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT * FROM retirement_choices WHERE target_kind = ? "
                "ORDER BY target ASC",
                (_retirement_kind(kind),),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_retirement_hold(
        self,
        target_kind: str,
        target: str,
        hold: bool,
        *,
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Set or release a hold; idempotent, and a selection on the row survives."""
        kind, clean = _retirement_target(target_kind, target)
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO retirement_choices (target_kind, target, hold, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(target_kind, target) DO UPDATE SET
                  hold = excluded.hold,
                  updated_at = excluded.updated_at
                """,
                (kind, clean, 1 if hold else 0, now),
            )
            self._insert_event(
                conn,
                kind,
                clean,
                "retirement.hold" if hold else "retirement.release",
                actor,
                {"hold": bool(hold)},
            )
            row = conn.execute(
                "SELECT * FROM retirement_choices WHERE target_kind = ? AND target = ?",
                (kind, clean),
            ).fetchone()
            return dict(row)

    def select_retirement(
        self,
        target_kind: str,
        target: str,
        selected: bool,
        *,
        note: str = "",
        batch_id: str | None = None,
        actor: str = "operator",
    ) -> dict[str, Any]:
        """Select (or deselect) a target for the next retirement batch.

        Selecting without a ``batch_id`` joins the newest open batch, minting one
        when nothing is selected yet, so repeated clicks accumulate in one PR.
        A lane selection moves many arms, so it carries a note; an arm's record
        is the batch PR body.
        """
        kind, clean = _retirement_target(target_kind, target)
        if selected and kind == "lane" and not str(note or "").strip():
            raise ValueError("a lane selection requires a note")
        now = utc_now_iso()
        batch = ""
        with self.transaction() as conn:
            if selected:
                batch = (batch_id or "").strip() or self._current_retirement_batch(conn)
                if not batch:
                    batch = _new_id("retire")
                conn.execute(
                    """
                    INSERT INTO retirement_choices
                      (target_kind, target, selected_at, batch_id, note, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_kind, target) DO UPDATE SET
                      selected_at = excluded.selected_at,
                      batch_id = excluded.batch_id,
                      note = CASE WHEN excluded.note != ''
                        THEN excluded.note ELSE retirement_choices.note END,
                      updated_at = excluded.updated_at
                    """,
                    (kind, clean, now, batch, str(note or ""), now),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO retirement_choices
                      (target_kind, target, selected_at, batch_id, note, updated_at)
                    VALUES (?, ?, '', '', ?, ?)
                    ON CONFLICT(target_kind, target) DO UPDATE SET
                      selected_at = '',
                      batch_id = '',
                      updated_at = excluded.updated_at
                    """,
                    (kind, clean, str(note or ""), now),
                )
            self._insert_event(
                conn,
                kind,
                clean,
                "retirement.select" if selected else "retirement.deselect",
                actor,
                {"selected": bool(selected), "batch_id": batch if selected else "", "note": str(note or "")},
            )
            row = conn.execute(
                "SELECT * FROM retirement_choices WHERE target_kind = ? AND target = ?",
                (kind, clean),
            ).fetchone()
            return dict(row)

    def retirement_batch(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        """Selected rows of one batch; the current batch when no id is given."""
        clean = (batch_id or "").strip()
        conn = self._conn()
        if not clean:
            clean = self._current_retirement_batch(conn)
            if not clean:
                return []
        rows = conn.execute(
            "SELECT * FROM retirement_choices "
            "WHERE selected_at != '' AND batch_id = ? "
            "ORDER BY target_kind ASC, target ASC",
            (clean,),
        ).fetchall()
        return [dict(row) for row in rows]

    def close_retirement_batch(
        self,
        batch_id: str,
        *,
        actor: str = "operator",
        outcome: str = "landed",
        payload: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Clear one batch's selected rows and record why; holds survive.

        The rows stay for their hold and note; only the selection is cleared so
        the next selection opens a fresh batch. Returns the cleared rows.
        """
        clean = str(batch_id or "").strip()
        if not clean:
            return []
        now = utc_now_iso()
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM retirement_choices "
                "WHERE selected_at != '' AND batch_id = ? "
                "ORDER BY target_kind ASC, target ASC",
                (clean,),
            ).fetchall()
            if not rows:
                return []
            conn.execute(
                "UPDATE retirement_choices SET selected_at = '', batch_id = '', "
                "updated_at = ? WHERE selected_at != '' AND batch_id = ?",
                (now, clean),
            )
            self._insert_event(
                conn,
                "retirement_batch",
                clean,
                "retirement.batch_closed",
                actor,
                {
                    "batch_id": clean,
                    "outcome": str(outcome),
                    **dict(payload or {}),
                    "cleared": [
                        f"{row['target_kind']}:{row['target']}" for row in rows
                    ],
                },
            )
        return [dict(row) for row in rows]

    @staticmethod
    def _current_retirement_batch(conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT batch_id FROM retirement_choices "
            "WHERE selected_at != '' AND batch_id != '' "
            "ORDER BY selected_at DESC, target_kind ASC, target ASC LIMIT 1"
        ).fetchone()
        return "" if row is None else str(row["batch_id"])

    def _prepare_item_updates(
        self, current: Item, updates: dict[str, Any]
    ) -> tuple[list[str], list[Any]]:
        unknown = sorted(set(updates.keys()) - _UPDATABLE_ITEM_FIELDS)
        if unknown:
            if "stage" in unknown or "status" in unknown:
                raise InvalidTransitionError(
                    "use transition_item() to modify item stage or status"
                )
            raise ValueError(f"unknown or immutable item field(s): {', '.join(unknown)}")

        node_cost = int(updates.get("node_cost", current.node_cost))
        tp = int(updates.get("tp", current.tp))
        pp = int(updates.get("pp", current.pp))
        if node_cost not in VALID_NODE_COSTS:
            raise ValueError(f"node_cost must be one of {sorted(VALID_NODE_COSTS)}, got {node_cost}")
        if tp < 1 or pp < 1 or tp * pp != node_cost:
            raise ValueError(f"invalid rank shape tp={tp}, pp={pp} for node_cost={node_cost}")

        assignments: list[str] = []
        params: list[Any] = []
        for key, value in updates.items():
            if key == "title":
                clean = fold_support_title(str(value))
                if not clean:
                    raise ValueError("item title must be non-empty")
                assignments.append("title = ?")
                params.append(clean)
            elif key == "memory_risky":
                assignments.append("memory_risky = ?")
                params.append(1 if bool(value) else 0)
            elif key == "license_status":
                assignments.append("license_status = ?")
                params.append(LicenseStatus(value).value)
            elif key == "estimate_h":
                fval = float(value)
                if fval <= 0.0:
                    raise ValueError(f"estimate_h must be > 0, got {fval}")
                assignments.append("estimate_h = ?")
                params.append(fval)
            elif key == "retry_count":
                ival = int(value)
                if ival < 0:
                    raise ValueError("retry_count must be >= 0")
                assignments.append("retry_count = ?")
                params.append(ival)
            elif key in ("spec", "fit", "inclusion"):
                if not isinstance(value, dict):
                    raise ValueError(f"{key} must be a dict")
                assignments.append(f"{key}_json = ?")
                params.append(_dump_json(value))
            else:
                assignments.append(f"{key} = ?")
                params.append(value)
        return assignments, params

    def update_item(
        self,
        item_id: str,
        *,
        expected_version: int | None = None,
        actor: str = "system",
        **updates: Any,
    ) -> Item:
        if not updates:
            return self.require_item(item_id)
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"item not found: {item_id!r}")
            current = _row_to_item(row)
            if expected_version is not None and current.version != expected_version:
                raise ConflictError(
                    f"CAS mismatch on item {item_id!r}: expected version {expected_version}, "
                    f"actual version {current.version}"
                )
            assignments, params = self._prepare_item_updates(current, updates)
            now = utc_now_iso()
            assignments.extend(["version = version + 1", "updated_at = ?"])
            params.extend([now, item_id, current.version])
            cur = conn.execute(
                f"UPDATE items SET {', '.join(assignments)} WHERE id = ? AND version = ?",
                params,
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent modification on item {item_id!r}")
            self._insert_event(
                conn,
                "item",
                item_id,
                "item.updated",
                actor,
                {"fields": sorted(updates.keys()), "version": current.version + 1},
            )
            updated_row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            return _row_to_item(updated_row)

    def transition_item(
        self,
        item_id: str,
        *,
        to_status: ItemStatus | str,
        to_stage: Stage | str | None = None,
        to_track: Track | str | None = None,
        expected_stage: Stage | str | None = None,
        expected_status: ItemStatus | str | None = None,
        expected_version: int | None = None,
        actor: str = "system",
        reason: str = "",
        updates: dict[str, Any] | None = None,
        allow_pending_gates: bool = False,
    ) -> Item:
        target_status = ItemStatus(to_status)
        exp_stage = Stage(expected_stage) if expected_stage is not None else None
        exp_status = ItemStatus(expected_status) if expected_status is not None else None

        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"item not found: {item_id!r}")
            current = _row_to_item(row)

            if exp_stage is not None and current.stage is not exp_stage:
                raise ConflictError(
                    f"CAS stage mismatch on item {item_id!r}: expected {exp_stage.value!r}, "
                    f"actual {current.stage.value!r}"
                )
            if exp_status is not None and current.status is not exp_status:
                raise ConflictError(
                    f"CAS status mismatch on item {item_id!r}: expected {exp_status.value!r}, "
                    f"actual {current.status.value!r}"
                )
            if expected_version is not None and current.version != expected_version:
                raise ConflictError(
                    f"CAS version mismatch on item {item_id!r}: expected {expected_version}, "
                    f"actual {current.version}"
                )

            if target_status is ItemStatus.AWAITING_APPROVAL:
                from .gates import delegated_owner_gate, has_pending_owner_gate

                if not has_pending_owner_gate(self, item_id):
                    if current.track is Track.SUPPORT:
                        # Support cards wait blocked; only a pending owner gate is
                        # the owner's queue.
                        target_status = ItemStatus.BLOCKED
                        note = (
                            "refused awaiting_approval: no actionable pending owner gate; "
                            "waiting blocked"
                        )
                        reason = f"{reason}; {note}" if reason else note
                    else:
                        delegation = delegated_owner_gate(self, item_id)
                        if delegation is None:
                            # No invisible approvals: awaiting_approval IS the
                            # owner's queue, so only a pending owner gate may put
                            # an item in it.  Workers call open_gate(pause_item)
                            # or park the row blocked.
                            raise GateViolationError(
                                f"refused awaiting_approval for {item_id!r}: no pending "
                                "owner gate; open one with open_gate(pause_item=True) "
                                "or wait blocked"
                            )
                        # Production work carried by a delegated support item keeps
                        # its stage and waits queued; it is neither blocked nor the
                        # owner's decision.
                        target_status = ItemStatus.QUEUED
                        waiting_on = delegation["support_item_id"] or delegation["gate_id"]
                        note = (
                            f"waiting on delegated support item {waiting_on}; "
                            "production work keeps its stage instead of awaiting approval"
                        )
                        reason = f"{reason}; {note}" if reason else note
                        # The deferred owner gate is exactly why this waits: the
                        # scheduler's unresolved-gate skip keeps it idle.
                        allow_pending_gates = True

            target_stage = Stage(to_stage) if to_stage is not None else current.stage
            target_track = Track(to_track) if to_track is not None else current.track
            _validate_track_stage(target_track, target_stage)
            if (
                target_track is not current.track
                or target_stage is not current.stage
            ):
                if target_track is not current.track:
                    edge = (current.track, current.stage, target_track, target_stage)
                    if edge not in CROSS_TRACK_TRANSITIONS:
                        raise InvalidTransitionError(
                            f"undeclared cross-track transition for {item_id!r}: "
                            f"{current.track.value}/{current.stage.value} -> "
                            f"{target_track.value}/{target_stage.value}"
                        )
                else:
                    allowed = TRACK_TRANSITIONS.get(current.track, {})
                    if target_stage not in allowed.get(current.stage, frozenset()):
                        raise InvalidTransitionError(
                            f"illegal stage transition for {item_id!r} on the "
                            f"{current.track.value} track: "
                            f"{current.stage.value} -> {target_stage.value}"
                        )
            _validate_stage_status_pair(target_stage, target_status)
            if (
                target_stage is Stage.DONE
                and target_status is ItemStatus.DONE
                and current.stage is not Stage.DONE
            ):
                pr_url = str(
                    (updates or {}).get("pr_url") or current.pr_url or ""
                ).strip()
                spec = (updates or {}).get("spec", current.spec)
                reason = ""
                if isinstance(spec, dict):
                    reason = str(spec.get("no_pr_reason") or "").strip()
                    support = spec.get("support")
                    if not reason and isinstance(support, dict):
                        reason = str(support.get("no_pr_reason") or "").strip()
                if not pr_url and not reason:
                    raise InvalidTransitionError(
                        f"item {item_id!r} cannot be marked done without a real pr_url "
                        "or a recorded spec.no_pr_reason"
                    )
            if (
                target_status is ItemStatus.TROUBLESHOOTING
                and current.status not in TROUBLESHOOTING_ENTRY_STATUSES
            ):
                raise InvalidTransitionError(
                    f"only a running item may enter troubleshooting; {item_id!r} is "
                    f"{current.status.value}"
                )
            if (
                current.status is ItemStatus.TROUBLESHOOTING
                and target_status not in TROUBLESHOOTING_EXIT_STATUSES
            ):
                raise InvalidTransitionError(
                    f"troubleshooting may only exit to queued/awaiting_approval/blocked/retired; "
                    f"got {target_status.value}"
                )

            if target_status is ItemStatus.QUEUED:
                # Re-dispatching the stage supersedes its factory-handled
                # escalation; an owner boundary gate still holds the item.
                self.void_stage_technical_gates(
                    item_id,
                    target_stage,
                    reason=f"superseded by requeue of {target_stage.value}",
                    actor=actor,
                )

            if not allow_pending_gates:
                unresolved_gate = conn.execute(
                    """
                    SELECT id, gate_type, status, requested_at, details_json FROM gates
                    WHERE item_id = ? AND status IN ('pending', 'deferred')
                    LIMIT 1
                    """,
                    (item_id,),
                ).fetchone()
                if unresolved_gate is not None:
                    advancing_stage = (
                        target_stage is not current.stage and target_stage is not Stage.RETIRED
                    )
                    resuming_work = target_status in (
                        ItemStatus.RUNNING,
                        ItemStatus.QUEUED,
                        ItemStatus.DONE,
                    )
                    if advancing_stage or resuming_work:
                        blocked = _gate_block_payload(
                            conn, item_id, unresolved_gate, target_stage, target_status
                        )
                        raise GateViolationError(
                            f"item {item_id!r} has unresolved "
                            f"{unresolved_gate['status']} gate {unresolved_gate['id']!r} "
                            f"({unresolved_gate['gate_type']}); {blocked['reason']}; "
                            f"cannot transition to {target_stage.value}/{target_status.value}",
                            blocked=blocked,
                        )

            now = utc_now_iso()
            assignments = ["stage = ?", "status = ?"]
            params: list[Any] = [target_stage.value, target_status.value]
            if target_track is not current.track:
                assignments.append("track = ?")
                params.append(target_track.value)
            if target_stage is Stage.DONE and current.stage is not Stage.DONE:
                assignments.append("shipped_at = ?")
                params.append(now)
            elif (
                target_stage is not Stage.DONE
                or target_status is ItemStatus.AWAITING_MERGE
            ) and (current.stage is Stage.DONE or current.shipped_at):
                assignments.append("shipped_at = ''")
            if updates:
                extra_assign, extra_params = self._prepare_item_updates(current, updates)
                assignments.extend(extra_assign)
                params.extend(extra_params)

            assignments.extend(["version = version + 1", "updated_at = ?"])
            params.extend([now, item_id, current.version])

            cur = conn.execute(
                f"UPDATE items SET {', '.join(assignments)} WHERE id = ? AND version = ?",
                params,
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent modification on item {item_id!r}")

            self._insert_event(
                conn,
                "item",
                item_id,
                "item.transitioned",
                actor,
                {
                    "from_track": current.track.value,
                    "to_track": target_track.value,
                    "from_stage": current.stage.value,
                    "to_stage": target_stage.value,
                    "from_status": current.status.value,
                    "to_status": target_status.value,
                    "reason": reason,
                    "version": current.version + 1,
                },
            )
            if target_status is not ItemStatus.QUEUED or not reason.strip().startswith(
                "deferred:"
            ):
                # Progress past a wait (or an explicit requeue) ends the deferral
                # streak: a later deferral must not inherit this cooldown.
                conn.execute("DELETE FROM item_deferrals WHERE item_id = ?", (item_id,))
            if target_status is ItemStatus.RETIRED:
                self._void_gates_for_retired_item(
                    item_id,
                    reason=f"item retired: {reason}".rstrip(": "),
                    actor=actor,
                )
                if current.track is Track.SUPPORT:
                    # A support item that ends hands nothing live to its parent:
                    # detach or void every gate that still pointed at it.
                    self.reconcile_gates_with_retired_support(
                        actor=actor, support_item_ids={item_id}
                    )
            updated_row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            return _row_to_item(updated_row)

    def park_item(
        self,
        item_id: str,
        *,
        actor: str = "system",
        reason: str = "",
        expected_version: int | None = None,
    ) -> Item:
        """Park a waiting row where a pending owner gate or the factory holds it.

        A pending owner gate means the owner's queue; anything else means the
        factory is handling it, so the row waits blocked.  This is the one call a
        worker makes when a gate could not be opened because one already holds
        the item.
        """
        from .gates import has_pending_owner_gate

        target = (
            ItemStatus.AWAITING_APPROVAL
            if has_pending_owner_gate(self, item_id)
            else ItemStatus.BLOCKED
        )
        return self.transition_item(
            item_id,
            to_status=target,
            expected_version=expected_version,
            actor=actor,
            reason=reason,
            allow_pending_gates=True,
        )

    def get_deferral(self, item_id: str) -> ItemDeferral | None:
        """The item's last repeated deferral, if it is still waiting on one."""
        row = self._conn().execute(
            "SELECT * FROM item_deferrals WHERE item_id = ?", (item_id,)
        ).fetchone()
        return None if row is None else _row_to_deferral(row)

    def list_deferrals(self) -> list[ItemDeferral]:
        """Every recorded deferral streak (board and status enrichment)."""
        return [
            _row_to_deferral(row)
            for row in self._conn().execute(
                "SELECT * FROM item_deferrals ORDER BY last_seen_at DESC"
            ).fetchall()
        ]

    def active_blocker_nodes(self, *, now: float | None = None) -> str:
        """The held fleet nodes a deferral waits on, sorted for a stable compare."""
        ts = time.time() if now is None else float(now)
        return ",".join(
            sorted(
                {
                    node_id
                    for lease in self.list_active_leases(now=ts)
                    for node_id in lease.node_ids
                }
            )
        )

    def note_deferral(
        self,
        item_id: str,
        stage: str,
        reason: str,
        blockers: str = "",
        *,
        now: float | None = None,
        attempt: bool = True,
    ) -> tuple[ItemDeferral, bool]:
        """Record one deferral observation without touching the item's version.

        The same (stage, reason, blockers) fingerprint bumps ``count`` and
        ``last_seen_at`` and reports ``repeated=True``; a changed fingerprint
        starts a new row. ``attempt=True`` also stamps ``last_attempt_at``, the
        anchor the scheduler's dispatch cooldown reads; a suppressed observation
        passes ``attempt=False`` so the cooldown cannot slide forever.
        """
        ts = time.time() if now is None else float(now)
        stamp = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        clean_reason = str(reason or "").strip()[:300]
        clean_blockers = str(blockers or "").strip()[:1000]
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM item_deferrals WHERE item_id = ?", (item_id,)
            ).fetchone()
            repeated = (
                row is not None
                and str(row["stage"]) == str(stage)
                and str(row["reason"]) == clean_reason
                and str(row["blockers"]) == clean_blockers
            )
            if repeated:
                if attempt:
                    conn.execute(
                        "UPDATE item_deferrals SET count = count + 1,"
                        " last_seen_at = ?, last_attempt_at = ? WHERE item_id = ?",
                        (stamp, ts, item_id),
                    )
                else:
                    conn.execute(
                        "UPDATE item_deferrals SET count = count + 1,"
                        " last_seen_at = ? WHERE item_id = ?",
                        (stamp, item_id),
                    )
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO item_deferrals (item_id, stage, reason,"
                    " blockers, count, first_seen_at, last_seen_at, last_attempt_at)"
                    " VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                    (item_id, str(stage), clean_reason, clean_blockers, stamp, stamp, ts),
                )
            saved = conn.execute(
                "SELECT * FROM item_deferrals WHERE item_id = ?", (item_id,)
            ).fetchone()
            return _row_to_deferral(saved), repeated

    def clear_deferral(self, item_id: str) -> None:
        """Forget the item's deferral streak (a changed stage or a real dispatch)."""
        self._conn().execute("DELETE FROM item_deferrals WHERE item_id = ?", (item_id,))

    def void_gate(
        self,
        gate_id: str,
        *,
        reason: str,
        actor: str = "system",
        superseded_by: str = "",
    ) -> Gate:
        """Close an unresolved gate as void, without taking a decision on the item.

        The gate is ``rejected`` with ``details.voided`` so it never counts as a
        prior failure. When this was the item's last open gate, the item is
        returned from ``awaiting_approval`` to a coherent state in the same
        transaction; an already-resolved gate is returned unchanged (idempotent).
        """
        clean = str(reason or "").strip()
        if not clean:
            raise ValueError("a gate void needs a reason")
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            if current.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
                return current
            details = current.details if isinstance(current.details, dict) else {}
            handling = details.get("agent_handling")
            stamped = {
                **details,
                "voided": True,
                "void_reason": clean[:2000],
                "agent_handling": {
                    **(dict(handling) if isinstance(handling, dict) else {}),
                    "state": "voided",
                    "waiting_reason": "",
                },
            }
            if superseded_by:
                stamped["superseded_by"] = superseded_by
            now = utc_now_iso()
            cur = conn.execute(
                "UPDATE gates SET status = 'rejected', resolved_at = ?, resolved_by = ?, "
                "decision_note = ?, details_json = ? "
                "WHERE id = ? AND status IN ('pending', 'deferred')",
                (now, actor, clean[:300], _dump_json(stamped), gate_id),
            )
            if cur.rowcount != 1:
                return self.get_gate(gate_id) or current
            self._insert_event(
                conn,
                "gate",
                gate_id,
                "gate.voided",
                actor,
                {
                    "item_id": current.item_id,
                    "reason": clean[:2000],
                    "superseded_by": superseded_by,
                    "counted_as_failure": False,
                },
            )
            self._restore_item_after_gate_void(current, reason=clean, actor=actor)
            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return _row_to_gate(updated)

    def _restore_item_after_gate_void(
        self, gate: Gate, *, reason: str, actor: str = "system"
    ) -> Item | None:
        """Return an item whose last open gate is gone to a coherent state.

        A void is not a decision, so an item waiting on it must not stay
        ``awaiting_approval`` with nothing to decide: production returns to its
        stage's ready state, support is explicitly blocked, both with the void
        reason recorded. A remaining open gate or a non-waiting item is left alone.
        """
        open_gate = self._conn().execute(
            "SELECT 1 FROM gates WHERE item_id = ? AND status IN ('pending','deferred') LIMIT 1",
            (gate.item_id,),
        ).fetchone()
        if open_gate is not None:
            return None
        item = self.get_item(gate.item_id)
        if item is None or item.status is not ItemStatus.AWAITING_APPROVAL:
            return None
        return self._restore_awaiting_item(item, reason=reason, actor=actor, gate_id=gate.id)

    def _restore_awaiting_item(
        self, item: Item, *, reason: str, actor: str, gate_id: str = ""
    ) -> Item | None:
        """Move an awaiting_approval item to queued (production) or blocked (support)."""
        if item.status is not ItemStatus.AWAITING_APPROVAL:
            return None
        target = ItemStatus.BLOCKED if item.track is Track.SUPPORT else ItemStatus.QUEUED
        note = (f"gate {gate_id} voided: {reason}" if gate_id else reason)[:300]
        restored = self.transition_item(
            item.id,
            to_status=target,
            expected_version=item.version,
            actor=actor,
            reason=note,
        )
        payload: dict[str, Any] = {
            "from_status": item.status.value,
            "to_status": restored.status.value,
            "stage": restored.stage.value,
            "reason": note,
            "gate_ids": [gate_id] if gate_id else [],
        }
        if gate_id:
            payload["gate_id"] = gate_id
        self.append_event(
            "item",
            item.id,
            "item.gate_void_restored" if gate_id else "item.awaiting_approval_repaired",
            actor=actor,
            payload=payload,
        )
        return restored

    def _close_with_repin_verdict(
        self,
        parent_id: str,
        support: Item,
        outcome: Mapping[str, Any],
        *,
        actor: str = "system",
    ) -> Item | None:
        """Close a parent whose delegated re-pin card retired with a verdict.

        The card's retire verdict is the authoritative disposition for the work
        it was delegated: the parent ships nothing, so it retires with the same
        outcome instead of returning to the queue to fail again.
        """
        parent = self.get_item(parent_id)
        if (
            parent is None
            or parent.stage is Stage.RETIRED
            or parent.status is ItemStatus.RETIRED
        ):
            return None
        spec = dict(parent.spec)
        block = dict(spec.get("repin") or {}) if isinstance(spec.get("repin"), Mapping) else {}
        block["outcome"] = dict(outcome)
        spec["repin"] = block
        reason = (
            f"re-pin not required: {outcome.get('code')} ({outcome.get('note')})"
        )[:300]
        retired = self.transition_item(
            parent_id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_version=parent.version,
            actor=actor,
            reason=reason,
            updates={"spec": spec},
            allow_pending_gates=True,
        )
        self.append_event(
            "item",
            parent_id,
            "item.repin_not_required",
            actor=actor,
            payload={
                "code": str(outcome.get("code") or ""),
                "note": str(outcome.get("note") or ""),
                "outcome": dict(outcome),
                "source_support_item_id": support.id,
            },
        )
        return retired

    def void_stage_technical_gates(
        self, item_id: str, stage: Stage | str, *, reason: str, actor: str = "system"
    ) -> list[Gate]:
        """Void pending factory-handled gates for one stage; an owner gate survives."""
        from .gates import classify_gate

        stage_value = Stage(stage).value
        voided: list[Gate] = []
        for gate in self.list_gates(item_id=item_id, status=GateStatus.PENDING):
            details = gate.details if isinstance(gate.details, dict) else {}
            if str(details.get("stage") or "").strip() != stage_value:
                continue
            if classify_gate(gate) != "technical":
                continue
            result = self.void_gate(gate.id, reason=reason, actor=actor)
            if result.status is GateStatus.REJECTED:
                voided.append(result)
        return voided

    def _void_gates_for_retired_item(
        self, item_id: str, *, reason: str, actor: str = "system"
    ) -> list[Gate]:
        """No gate outlives its item: void every unresolved gate on a retirement."""
        voided: list[Gate] = []
        for gate in self.list_gates(item_id=item_id):
            if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
                continue
            result = self.void_gate(gate.id, reason=reason, actor=actor)
            if result.status is GateStatus.REJECTED:
                voided.append(result)
        return voided

    def void_gates_on_terminal_items(
        self, *, actor: str = "system"
    ) -> list[dict[str, Any]]:
        """No gate outlives its item: clear any gate still open on a terminal row.

        Every retirement path voids its own gates, so this only repairs rows
        retired before that contract existed; without it they stay pending --
        and counted as stuck -- forever.
        """
        rows = self._conn().execute(
            """
            SELECT g.id AS gate_id, g.item_id AS item_id, i.status AS item_status
            FROM gates g JOIN items i ON i.id = g.item_id
            WHERE g.status IN ('pending', 'deferred') AND i.status IN ('done', 'retired')
            """
        ).fetchall()
        voided: list[dict[str, Any]] = []
        for row in rows:
            gate = self.void_gate(
                row["gate_id"],
                reason=f"item {row['item_status']}: the gate outlived its item",
                actor=actor,
            )
            if gate.status is GateStatus.REJECTED:
                voided.append(
                    {
                        "gate_id": row["gate_id"],
                        "item_id": row["item_id"],
                        "item_status": row["item_status"],
                    }
                )
        return voided

    def reconcile_gates_with_retired_support(
        self,
        *,
        actor: str = "startup",
        support_item_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Clear every open gate whose host or delegated support item is not live.

        A gate hosted by a retired or missing item (``item_id``) is voided: the
        item that owns it is gone, so nothing can answer it. For a gate on a
        live item, a question the support escalated to the owner is re-derived
        with its dead holder detached, and any other gate the dead support never
        answered is voided as stale. Either way no unresolved gate keeps pointing
        at a retired host or support item.
        """
        from .gates import (
            classify_gate,
            escalated_owner_question,
            support_item_id,
        )

        reconciled: list[dict[str, Any]] = []
        for gate in self.list_gates():
            if gate.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
                continue
            host = self.get_item(gate.item_id)
            if host is None or host.status is ItemStatus.RETIRED or host.stage is Stage.RETIRED:
                host_state = "missing" if host is None else (
                    host.status.value
                    if host.status is ItemStatus.RETIRED
                    else host.stage.value
                )
                reason = f"host item {gate.item_id} {host_state} without answering this gate"
                self.void_gate(gate.id, reason=reason, actor=actor)
                reconciled.append(
                    {
                        "gate_id": gate.id,
                        "item_id": gate.item_id,
                        "host_item_id": gate.item_id,
                        "host_state": host_state,
                        "support_item_id": "",
                        "support_state": "",
                        "action": "voided",
                        "reason": reason,
                    }
                )
                continue
            holder_id = support_item_id(gate)
            if not holder_id:
                handling = gate.details.get("agent_handling")
                waiting = (
                    str(handling.get("waiting_reason") or "")
                    if isinstance(handling, Mapping)
                    else ""
                )
                marker = "delegated support item "
                if marker in waiting:
                    holder_id = waiting.split(marker, 1)[1].split()[0].strip(";,.")
            if not holder_id:
                continue
            if support_item_ids is not None and holder_id not in support_item_ids:
                continue
            support = self.get_item(holder_id)
            if support is None:
                state = "missing"
            elif support.status is ItemStatus.RETIRED or support.stage is Stage.RETIRED:
                state = (
                    support.status.value
                    if support.status is ItemStatus.RETIRED
                    else support.stage.value
                )
            else:
                continue
            owner_question = (
                classify_gate(gate) == "owner" or escalated_owner_question(gate)
            )
            if owner_question:
                reason = (
                    f"delegated support item {holder_id} {state}; owner question promoted pending"
                )
                details = dict(gate.details)
                handling = details.get("agent_handling")
                handling = dict(handling) if isinstance(handling, Mapping) else {}
                handling.update(
                    {
                        "support_item_id": "",
                        "waiting_reason": "",
                        "updated_at": utc_now_iso(),
                    }
                )
                details["agent_handling"] = handling
                if not str(details.get("question") or "").strip():
                    details["question"] = str(gate.summary or gate.id)[:4000]
                self.promote_gate_pending(
                    gate.id,
                    actor=actor,
                    details=details,
                    event_type="gate.support_retired",
                    event_payload={
                        "item_id": gate.item_id,
                        "gate_type": gate.gate_type.value,
                        "support_item_id": holder_id,
                        "support_state": state,
                        "action": "re-derived",
                        "reason": reason,
                    },
                )
                reconciled.append(
                    {
                        "gate_id": gate.id,
                        "item_id": gate.item_id,
                        "support_item_id": holder_id,
                        "support_state": state,
                        "action": "re-derived",
                        "reason": reason,
                    }
                )
                continue
            outcome = _repin_retire_outcome(support) if support is not None else None
            if outcome is not None:
                # The card answered with a terminal verdict: the parent
                # ships nothing, so it retires with the card's outcome
                # instead of re-queuing to fail the same way again.
                reason = (
                    f"delegated support item {holder_id} retired: re-pin not "
                    f"required ({outcome.get('code')})"
                )
                self._close_with_repin_verdict(
                    gate.item_id, support, outcome, actor=actor
                )
                reconciled.append(
                    {
                        "gate_id": gate.id,
                        "item_id": gate.item_id,
                        "support_item_id": holder_id,
                        "support_state": state,
                        "action": "closed_with_verdict",
                        "reason": reason,
                    }
                )
                continue
            holder_case = (
                support.spec.get("resolver_case")
                if support is not None and isinstance(support.spec, Mapping)
                else None
            )
            holder_state = (
                str(holder_case.get("state") or "").strip()
                if isinstance(holder_case, Mapping)
                else ""
            )
            holder_outcome = (
                str(holder_case.get("outcome") or "").strip()
                if isinstance(holder_case, Mapping)
                else ""
            )
            holder_affected = (
                holder_case.get("affected")
                if isinstance(holder_case, Mapping)
                else None
            )
            technical_deferred = (
                gate.status is GateStatus.DEFERRED
                and classify_gate(gate) == "technical"
            )
            pending_deploy = {"applied", "merged", "merged_pending_deploy"}
            covered_by_applied_case = (
                technical_deferred
                and isinstance(holder_affected, (list, tuple, set))
                and any(
                    str(affected_id) == gate.item_id
                    for affected_id in holder_affected
                )
                and (
                    holder_state in pending_deploy
                    or holder_outcome in pending_deploy
                )
            )
            reopening_rejected = holder_outcome == "rejected"
            if (
                technical_deferred
                and not reopening_rejected
                and not covered_by_applied_case
            ):
                details = dict(gate.details)
                if not details.get("technical_redelegated_once"):
                    from . import gates as gates_mod

                    fresh = gates_mod.route_technical_escalation(
                        self,
                        gate,
                        host,
                        signature=str(
                            details.get("error")
                            or details.get("agent_reason")
                            or gate.summary
                            or gate.id
                        )[:2000],
                        evidence={
                            "summary": str(gate.summary or "")[:2000],
                            "gate_id": gate.id,
                            "previous_holder": holder_id,
                            "previous_support_state": state,
                        },
                        details={
                            "technical_redelegated_once": True,
                            "technical_redelegated_from": holder_id,
                        },
                        actor=actor,
                    )
                    new_holder = support_item_id(fresh)
                    if new_holder and new_holder != holder_id:
                        reason = (
                            f"delegated support item {holder_id} {state}; technical gate "
                            f"re-delegated once to {new_holder}"
                        )
                        self.append_event(
                            "gate",
                            gate.id,
                            "gate.support_retired",
                            actor=actor,
                            payload={
                                "item_id": gate.item_id,
                                "gate_type": gate.gate_type.value,
                                "support_item_id": holder_id,
                                "support_state": state,
                                "action": "re-delegated",
                                "new_support_item_id": new_holder,
                                "reason": reason,
                            },
                        )
                        reconciled.append(
                            {
                                "gate_id": gate.id,
                                "item_id": gate.item_id,
                                "support_item_id": holder_id,
                                "support_state": state,
                                "new_support_item_id": new_holder,
                                "action": "re-delegated",
                                "reason": reason,
                            }
                        )
                    else:
                        code = "technical_budget_exhausted:unknown"
                        reason = (
                            f"delegated support item {holder_id} {state}; technical gate "
                            "re-delegation had no resolver case; retired with verdict"
                        )
                        self.annotate_gate(
                            gate.id,
                            "technical_verdict",
                            {
                                "code": code,
                                "reason": reason,
                                "at": utc_now_iso(),
                            },
                            actor=actor,
                        )
                        self.void_gate(gate.id, reason=reason, actor=actor)
                        self.append_event(
                            "gate",
                            gate.id,
                            "gate.support_retired",
                            actor=actor,
                            payload={
                                "item_id": gate.item_id,
                                "gate_type": gate.gate_type.value,
                                "support_item_id": holder_id,
                                "support_state": state,
                                "action": "retired",
                                "reason": reason,
                            },
                        )
                        reconciled.append(
                            {
                                "gate_id": gate.id,
                                "item_id": gate.item_id,
                                "support_item_id": holder_id,
                                "support_state": state,
                                "action": "retired",
                                "reason": reason,
                            }
                        )
                    continue
                code = f"technical_budget_exhausted:{details.get('decision_kind') or 'technical'}"
                reason = (
                    f"delegated support item {holder_id} {state} retired again; "
                    "technical gate retired with verdict"
                )
                self.annotate_gate(
                    gate.id,
                    "technical_verdict",
                    {"code": code, "reason": reason, "at": utc_now_iso()},
                    actor=actor,
                )
                self.void_gate(gate.id, reason=reason, actor=actor)
                self.append_event(
                    "gate",
                    gate.id,
                    "gate.support_retired",
                    actor=actor,
                    payload={
                        "item_id": gate.item_id,
                        "gate_type": gate.gate_type.value,
                        "support_item_id": holder_id,
                        "support_state": state,
                        "action": "retired",
                        "reason": reason,
                    },
                )
                reconciled.append(
                    {
                        "gate_id": gate.id,
                        "item_id": gate.item_id,
                        "support_item_id": holder_id,
                        "support_state": state,
                        "action": "retired",
                        "reason": reason,
                    }
                )
                continue
            if covered_by_applied_case:
                reason = (
                    f"delegated support item {holder_id} {state} applied a "
                    "resolver changeset covering this gate"
                )
            else:
                reason = (
                    f"delegated support item {holder_id} {state} "
                    "without answering this gate"
                )
            self.void_gate(gate.id, reason=reason, actor=actor)
            reconciled.append(
                {
                    "gate_id": gate.id,
                    "item_id": gate.item_id,
                    "support_item_id": holder_id,
                    "support_state": state,
                    "action": "voided",
                    "reason": reason,
                }
            )
        return reconciled

    def supersede_pending_duplicates(self, *, actor: str = "startup") -> list[dict[str, Any]]:
        """Keep the newest pending gate per item+stage and void the older ones."""
        from .gates import pending_gate_duplicates

        voided: list[dict[str, Any]] = []
        for row in pending_gate_duplicates(self):
            kept = row["kept_gate"]
            for gate in row["superseded"]:
                reason = f"superseded by {kept.id}"
                self.void_gate(gate.id, reason=reason, actor=actor, superseded_by=kept.id)
                voided.append(
                    {
                        "item_id": row["item_id"],
                        "stage": row["stage"],
                        "gate_id": gate.id,
                        "kept_gate_id": kept.id,
                        "reason": reason,
                    }
                )
        return voided

    def repair_awaiting_without_owner_gate(
        self, *, actor: str = "startup", item_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Return every gate-less ``awaiting_approval`` item to its queue.

        Resolving or voiding the last owner gate without restoring the item — or
        a technical gate parked in the owner's queue — leaves a row awaiting with
        nothing for the owner to decide.  It goes back to its stage's queue;
        idempotent because a repaired row is queued.
        """
        from .gates import items_awaiting_without_owner_gate

        repaired: list[dict[str, Any]] = []
        for item in items_awaiting_without_owner_gate(self):
            if item_ids is not None and item.id not in item_ids:
                continue
            item_gates = self.list_gates(item_id=item.id)
            summary = ", ".join(f"{gate.id}:{gate.status.value}" for gate in item_gates) or "none"
            reason = f"no pending owner gate (gates: {summary}); returned to its queue"[:300]
            try:
                self.transition_item(
                    item.id,
                    to_status=ItemStatus.QUEUED,
                    expected_version=item.version,
                    actor=actor,
                    reason=reason,
                    allow_pending_gates=True,
                )
            except (ConflictError, InvalidTransitionError, ValueError):
                continue
            self.append_event(
                "item",
                item.id,
                "item.awaiting_approval_repaired",
                actor=actor,
                payload={
                    "reason": reason,
                    "stage": item.stage.value,
                    "gate_ids": [gate.id for gate in item_gates],
                },
            )
            repaired.append(
                {
                    "item_id": item.id,
                    "title": item.title,
                    "stage": item.stage.value,
                    "reason": reason,
                }
            )
        return repaired

    def repair_legacy_parked_items(
        self, *, actor: str = "startup", item_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """Re-queue items parked by the retired unknown-class self-repair rule.

        The old rule parked known and unknown technical failures with the same
        ``support.park_reason``.  Returning them to their stage lets the current
        failure pipeline classify or escalate them; removing the stale reason
        keeps it out of the next turn's support context.  Idempotent because a
        repaired row is queued.
        """
        from .gates import items_parked_by_legacy_unknown_class

        repaired: list[dict[str, Any]] = []
        for item in items_parked_by_legacy_unknown_class(self):
            if item_ids is not None and item.id not in item_ids:
                continue
            spec = dict(item.spec) if isinstance(item.spec, dict) else {}
            support = spec.get("support")
            if isinstance(support, dict):
                support = dict(support)
                support.pop("park_reason", None)
                spec["support"] = support
            reason = "legacy unknown-class park: re-queued for the failure pipeline"
            try:
                self.transition_item(
                    item.id,
                    to_status=ItemStatus.QUEUED,
                    expected_version=item.version,
                    updates={
                        "spec": spec,
                        "retry_count": 0,
                        "last_error_sig": "",
                        "next_retry_at": 0.0,
                    },
                    actor=actor,
                    reason=reason,
                )
            except (ConflictError, InvalidTransitionError, ValueError):
                continue
            self.append_event(
                "item",
                item.id,
                "item.legacy_park_repaired",
                actor=actor,
                payload={
                    "reason": reason,
                    "stage": item.stage.value,
                    "prior_status": item.status.value,
                },
            )
            repaired.append(
                {
                    "item_id": item.id,
                    "title": item.title,
                    "stage": item.stage.value,
                    "reason": reason,
                }
            )
        return repaired

    def reassess_item(
        self,
        item_id: str,
        *,
        track: Track | str | None = None,
        stage: Stage | str | None = None,
        status: ItemStatus | str | None = None,
        source: ItemSource | str | None = None,
        updates: dict[str, Any] | None = None,
        actor: str = "operator",
        reason: str = "",
    ) -> Item:
        """Administrative reclassification that bypasses gates and transition edges."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"item not found: {item_id!r}")
            current = _row_to_item(row)
            track_enum = Track(track) if track is not None else current.track
            stage_enum = Stage(stage) if stage is not None else current.stage
            status_enum = ItemStatus(status) if status is not None else current.status
            source_enum = ItemSource(source) if source is not None else current.source
            _validate_track_stage(track_enum, stage_enum)
            _validate_stage_status_pair(stage_enum, status_enum)
            if (
                current.track is track_enum
                and current.stage is stage_enum
                and current.status is status_enum
                and current.source is source_enum
            ):
                raise InvalidTransitionError(
                    f"item {item_id!r} already has track/stage/status/source "
                    f"{track_enum.value}/{stage_enum.value}/{status_enum.value}/"
                    f"{source_enum.value}"
                )
            now = utc_now_iso()
            shipped_at = current.shipped_at
            if stage_enum is Stage.DONE and current.stage is not Stage.DONE:
                shipped_at = now
            elif stage_enum is not Stage.DONE and current.stage is Stage.DONE:
                shipped_at = ""
            extra_assign, extra_params = (
                self._prepare_item_updates(current, updates) if updates else ([], [])
            )
            set_clause = (
                "track = ?, stage = ?, status = ?, source = ?, shipped_at = ?"
                + (", " + ", ".join(extra_assign) if extra_assign else "")
                + ", version = version + 1, updated_at = ?"
            )
            cur = conn.execute(
                f"UPDATE items SET {set_clause} WHERE id = ? AND version = ?",
                (
                    track_enum.value,
                    stage_enum.value,
                    status_enum.value,
                    source_enum.value,
                    shipped_at,
                    *extra_params,
                    now,
                    item_id,
                    current.version,
                ),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent modification on item {item_id!r}")
            self._insert_event(
                conn,
                "item",
                item_id,
                "item.reassessed",
                actor,
                {
                    "from_track": current.track.value,
                    "to_track": track_enum.value,
                    "from_stage": current.stage.value,
                    "to_stage": stage_enum.value,
                    "from_status": current.status.value,
                    "to_status": status_enum.value,
                    "from_source": current.source.value,
                    "to_source": source_enum.value,
                    "reason": reason,
                },
            )
            updated_row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            return _row_to_item(updated_row)

    def delete_item(self, item_id: str, *, actor: str = "system") -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            if cur.rowcount == 0:
                return False
            self._insert_event(conn, "item", item_id, "item.deleted", actor, {})
            return True

    # ------------------------------------------------------------------
    # Discovery track: screening refusals and tick-driven stage state
    # ------------------------------------------------------------------

    def record_discovery_refusal(
        self,
        key: str,
        *,
        kind: str = "",
        title: str = "",
        model_repo: str = "",
        reason: str,
        detail: str = "",
        item_id: str = "",
        at: str | None = None,
    ) -> None:
        """Log one terminal screening refusal, keyed so the scout never re-offers it."""
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO discovery_refusals
                  (key, kind, title, model_repo, reason, detail, item_id, at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                  kind = excluded.kind,
                  title = excluded.title,
                  model_repo = excluded.model_repo,
                  reason = excluded.reason,
                  detail = excluded.detail,
                  item_id = excluded.item_id,
                  at = excluded.at
                """,
                (
                    str(key),
                    str(kind),
                    str(title),
                    str(model_repo),
                    str(reason),
                    str(detail),
                    str(item_id),
                    at or utc_now_iso(),
                ),
            )

    def list_discovery_refusals(self) -> list[dict[str, Any]]:
        """Every logged screening refusal, newest first."""
        rows = self._conn().execute(
            "SELECT key, kind, title, model_repo, reason, detail, item_id, at "
            "FROM discovery_refusals ORDER BY at DESC, key ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def upsert_stage_state(
        self,
        stage: Stage | str,
        *,
        started_at: str,
        finished_at: str,
        outcome: str,
        detail: str = "",
    ) -> None:
        """Record one tick-driven pass's cadence stamp and last verdict."""
        stage_value = Stage(stage).value
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO stage_state
                  (stage, last_started_at, last_finished_at, last_outcome, last_detail,
                   updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(stage) DO UPDATE SET
                  last_started_at = excluded.last_started_at,
                  last_finished_at = excluded.last_finished_at,
                  last_outcome = excluded.last_outcome,
                  last_detail = excluded.last_detail,
                  updated_at = excluded.updated_at
                """,
                (
                    stage_value,
                    str(started_at),
                    str(finished_at),
                    str(outcome),
                    str(detail),
                    utc_now_iso(),
                ),
            )

    def list_stage_state(self) -> list[dict[str, Any]]:
        """Every recorded tick-driven stage state, in stage order."""
        rows = self._conn().execute(
            "SELECT stage, last_started_at, last_finished_at, last_outcome, last_detail, "
            "updated_at FROM stage_state ORDER BY stage"
        ).fetchall()
        return [dict(row) for row in rows]

    def get_stage_state(self, stage: Stage | str) -> dict[str, Any] | None:
        """One stage's last recorded pass, or ``None`` before its first run."""
        row = self._conn().execute(
            "SELECT stage, last_started_at, last_finished_at, last_outcome, last_detail, "
            "updated_at FROM stage_state WHERE stage = ?",
            (Stage(stage).value,),
        ).fetchone()
        return None if row is None else dict(row)

    # ------------------------------------------------------------------
    # Dependencies (DAG with write-time cycle rejection)
    # ------------------------------------------------------------------

    def add_dependency(
        self, blocker_id: str, blocked_id: str, *, actor: str = "system"
    ) -> Dependency:
        with self.transaction() as conn:
            for candidate in (blocker_id, blocked_id):
                if conn.execute("SELECT 1 FROM gates WHERE id = ?", (candidate,)).fetchone():
                    raise GateViolationError(
                        f"gates cannot participate in dependencies: {candidate!r}"
                    )
            if conn.execute("SELECT 1 FROM items WHERE id = ?", (blocker_id,)).fetchone() is None:
                raise NotFoundError(f"blocker item not found: {blocker_id!r}")
            if conn.execute("SELECT 1 FROM items WHERE id = ?", (blocked_id,)).fetchone() is None:
                raise NotFoundError(f"blocked item not found: {blocked_id!r}")
            if blocker_id == blocked_id:
                raise CycleError(f"self-dependency rejected: {blocker_id!r} -> {blocked_id!r}")

            existing = conn.execute(
                "SELECT 1 FROM dependencies WHERE blocker_id = ? AND blocked_id = ?",
                (blocker_id, blocked_id),
            ).fetchone()
            if existing is not None:
                raise ConflictError(
                    f"dependency already exists: {blocker_id!r} -> {blocked_id!r}"
                )

            cycle_hit = conn.execute(
                """
                WITH RECURSIVE reachable(node_id) AS (
                  SELECT ?
                  UNION
                  SELECT d.blocked_id
                  FROM dependencies d
                  JOIN reachable r ON d.blocker_id = r.node_id
                )
                SELECT 1 FROM reachable WHERE node_id = ? LIMIT 1
                """,
                (blocked_id, blocker_id),
            ).fetchone()
            if cycle_hit is not None:
                raise CycleError(
                    f"adding dependency {blocker_id!r} -> {blocked_id!r} would create a cycle"
                )

            now = utc_now_iso()
            try:
                conn.execute(
                    """
                    INSERT INTO dependencies (blocker_id, blocked_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (blocker_id, blocked_id, now),
                )
            except sqlite3.IntegrityError as exc:
                if "cycle" in str(exc).lower():
                    raise CycleError(str(exc)) from exc
                raise ConflictError(str(exc)) from exc

            self._insert_event(
                conn,
                "dependency",
                f"{blocker_id}->{blocked_id}",
                "dependency.added",
                actor,
                {"blocker_id": blocker_id, "blocked_id": blocked_id},
            )
            return Dependency(blocker_id=blocker_id, blocked_id=blocked_id, created_at=now)

    def remove_dependency(
        self, blocker_id: str, blocked_id: str, *, actor: str = "system"
    ) -> bool:
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM dependencies WHERE blocker_id = ? AND blocked_id = ?",
                (blocker_id, blocked_id),
            )
            if cur.rowcount == 0:
                return False
            self._insert_event(
                conn,
                "dependency",
                f"{blocker_id}->{blocked_id}",
                "dependency.removed",
                actor,
                {"blocker_id": blocker_id, "blocked_id": blocked_id},
            )
            return True

    def list_dependencies(self) -> list[Dependency]:
        rows = self._conn().execute(
            "SELECT * FROM dependencies ORDER BY blocker_id ASC, blocked_id ASC"
        ).fetchall()
        return [_row_to_dependency(r) for r in rows]

    def get_blockers(self, item_id: str) -> list[str]:
        rows = self._conn().execute(
            "SELECT blocker_id FROM dependencies WHERE blocked_id = ? ORDER BY blocker_id ASC",
            (item_id,),
        ).fetchall()
        return [str(r["blocker_id"]) for r in rows]

    def get_blocked(self, item_id: str) -> list[str]:
        rows = self._conn().execute(
            "SELECT blocked_id FROM dependencies WHERE blocker_id = ? ORDER BY blocked_id ASC",
            (item_id,),
        ).fetchall()
        return [str(r["blocked_id"]) for r in rows]

    def get_transitively_blocked(self, item_id: str) -> set[str]:
        """Return all item IDs transitively blocked by ``item_id``."""
        rows = self._conn().execute(
            """
            WITH RECURSIVE downstream(node_id) AS (
              SELECT blocked_id FROM dependencies WHERE blocker_id = ?
              UNION
              SELECT d.blocked_id
              FROM dependencies d
              JOIN downstream ds ON d.blocker_id = ds.node_id
            )
            SELECT node_id FROM downstream
            """,
            (item_id,),
        ).fetchall()
        return {str(r["node_id"]) for r in rows}

    def get_unresolved_blockers(self, item_id: str) -> list[Item]:
        """Return direct blocker items that have not reached ``stage='done'`` or ``'retired'``."""
        rows = self._conn().execute(
            """
            SELECT i.*
            FROM items i
            JOIN dependencies d ON d.blocker_id = i.id
            WHERE d.blocked_id = ? AND i.stage NOT IN ('done', 'retired')
            ORDER BY i.priority_tier ASC, i.id ASC
            """,
            (item_id,),
        ).fetchall()
        return [_row_to_item(r) for r in rows]

    # ------------------------------------------------------------------
    # Asset acquisition items (DAG cards keyed by content)
    # ------------------------------------------------------------------

    def find_live_asset_item(self, key: str) -> Item | None:
        """Return the live (not done/retired) asset card for ``key``, if any."""
        row = self._conn().execute(
            """
            SELECT * FROM items
            WHERE kind = 'asset'
              AND stage NOT IN ('done', 'retired')
              AND json_extract(spec_json, '$.asset.key') = ?
            ORDER BY created_at ASC, rowid ASC
            LIMIT 1
            """,
            (key,),
        ).fetchone()
        return _row_to_item(row) if row is not None else None

    def find_latest_asset_item(self, key: str) -> Item | None:
        """Return the newest asset card for ``key`` regardless of stage."""
        row = self._conn().execute(
            """
            SELECT * FROM items
            WHERE kind = 'asset'
              AND json_extract(spec_json, '$.asset.key') = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (key,),
        ).fetchone()
        return _row_to_item(row) if row is not None else None

    @staticmethod
    def _asset_matches_requirement(
        spec_json: str,
        keys: set[str],
        digests: set[str],
        legacy_digests: set[str] | None = None,
    ) -> bool:
        try:
            spec = json.loads(spec_json or "{}")
        except (TypeError, ValueError):
            return False
        asset = spec.get("asset") if isinstance(spec, dict) else None
        if not isinstance(asset, dict):
            return False
        key = str(asset.get("key") or "").strip()
        requirement_key = str(asset.get("requirement_key") or "").strip()
        requirement_digest = str(asset.get("requirement_digest") or "").strip()
        if key in keys or (requirement_key and requirement_key in keys):
            return True
        if requirement_key or requirement_digest:
            # A content-addressed card matches by its full requirement digest;
            # a changed Dockerfile is a new requirement, not a digest alias.
            return bool(requirement_digest and requirement_digest in digests)
        suffix = key.rsplit(":", 1)[-1] if ":" in key else ""
        if suffix and (suffix in digests or suffix in (legacy_digests or set())):
            return True
        base = str(asset.get("requirement_digest_base") or "").strip()
        return bool(base and base in (legacy_digests or set()))

    def find_live_asset_for_requirement(
        self,
        *,
        keys: set[str] | None = None,
        digests: set[str] | None = None,
        legacy_digests: set[str] | None = None,
    ) -> Item | None:
        """Live asset card matching any canonical key or requirement digest.

        ``legacy_digests`` matches legacy consumer-prefixed keys
        ``build:<consumer>:<digest>``, so a pre-content-addressed card is
        reused instead of duplicated.
        """
        key_set = {str(k) for k in (keys or set()) if str(k or "").strip()}
        digest_set = {str(d) for d in (digests or set()) if str(d or "").strip()}
        legacy_set = {
            str(d) for d in (legacy_digests or set()) if str(d or "").strip()
        }
        rows = self._conn().execute(
            """
            SELECT * FROM items
            WHERE kind = 'asset'
              AND stage NOT IN ('done', 'retired')
            ORDER BY created_at ASC, rowid ASC
            """
        ).fetchall()
        for row in rows:
            if self._asset_matches_requirement(
                row["spec_json"], key_set, digest_set, legacy_set
            ):
                return _row_to_item(row)
        return None

    def find_latest_asset_for_requirement(
        self,
        *,
        keys: set[str] | None = None,
        digests: set[str] | None = None,
        legacy_digests: set[str] | None = None,
    ) -> Item | None:
        """Newest asset card matching a requirement regardless of stage."""
        key_set = {str(k) for k in (keys or set()) if str(k or "").strip()}
        digest_set = {str(d) for d in (digests or set()) if str(d or "").strip()}
        legacy_set = {
            str(d) for d in (legacy_digests or set()) if str(d or "").strip()
        }
        rows = self._conn().execute(
            """
            SELECT * FROM items
            WHERE kind = 'asset'
            ORDER BY created_at DESC, rowid DESC
            """
        ).fetchall()
        for row in rows:
            if self._asset_matches_requirement(
                row["spec_json"], key_set, digest_set, legacy_set
            ):
                return _row_to_item(row)
        return None

    def list_asset_consumers(self, asset_id: str) -> list[Item]:
        """Return items that depend on the given asset card."""
        rows = self._conn().execute(
            """
            SELECT i.*
            FROM items i
            JOIN dependencies d ON d.blocked_id = i.id
            WHERE d.blocker_id = ?
            ORDER BY i.priority_tier ASC, i.id ASC
            """,
            (asset_id,),
        ).fetchall()
        return [_row_to_item(r) for r in rows]

    def ensure_asset_acquisition(
        self,
        consumer_id: str,
        *,
        key: str,
        title: str,
        spec: dict[str, Any] | None = None,
        model_repo: str = "",
        model_revision: str = "",
        priority_tier: int = 5,
        estimate_h: float = 1.0,
        actor: str = "system",
        requirement_key: str = "",
        requirement_digest: str = "",
        requirement_digest_base: str = "",
    ) -> tuple[Item, bool]:
        """Find or open the live asset card for ``key`` and link it as a blocker.

        Returns ``(asset_item, created)``. The dependency and both link events
        are written only when the edge is new, so repeated calls for the same
        consumer are idempotent. Requirement keys/digests dedupe the same
        content across consumers, including legacy consumer-prefixed keys.
        """
        clean_key = str(key or "").strip()
        if not clean_key:
            raise ValueError("asset key must be non-empty")
        lookup_keys = {clean_key}
        if str(requirement_key or "").strip():
            lookup_keys.add(str(requirement_key).strip())
        lookup_digests = {
            str(value).strip()
            for value in (requirement_digest,)
            if str(value or "").strip()
        }
        legacy_digests = {
            str(value).strip()
            for value in (requirement_digest_base,)
            if str(value or "").strip()
        }
        with self.transaction() as conn:
            consumer = conn.execute(
                "SELECT * FROM items WHERE id = ?", (consumer_id,)
            ).fetchone()
            if consumer is None:
                raise NotFoundError(f"item {consumer_id!r} not found")
            row = None
            if lookup_digests or legacy_digests:
                rows = conn.execute(
                    """
                    SELECT * FROM items
                    WHERE kind = 'asset'
                      AND stage NOT IN ('done', 'retired')
                    ORDER BY created_at ASC, rowid ASC
                    """
                ).fetchall()
                for candidate in rows:
                    if self._asset_matches_requirement(
                        candidate["spec_json"],
                        lookup_keys,
                        lookup_digests,
                        legacy_digests,
                    ):
                        row = candidate
                        break
            if row is None:
                row = conn.execute(
                    """
                    SELECT * FROM items
                    WHERE kind = 'asset'
                      AND stage NOT IN ('done', 'retired')
                      AND json_extract(spec_json, '$.asset.key') = ?
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT 1
                    """,
                    (clean_key,),
                ).fetchone()
            created = False
            if row is None:
                raw_spec = dict(spec) if spec else {}
                raw_asset = dict(raw_spec.get("asset") or {})
                raw_asset["key"] = clean_key
                if str(requirement_key or "").strip():
                    raw_asset["requirement_key"] = str(requirement_key).strip()
                if str(requirement_digest or "").strip():
                    raw_asset["requirement_digest"] = str(requirement_digest).strip()
                if str(requirement_digest_base or "").strip():
                    raw_asset["requirement_digest_base"] = str(
                        requirement_digest_base
                    ).strip()
                raw_spec["asset"] = raw_asset
                raw_spec.setdefault(
                    "no_pr_reason", "asset acquisition; no repository change"
                )
                asset = self.create_item(
                    kind=ItemKind.ASSET,
                    title=title,
                    track=Track.PRODUCTION,
                    source=ItemSource.MAINTENANCE,
                    stage=Stage.ASSET_ACQUISITION,
                    status=ItemStatus.QUEUED,
                    priority_tier=priority_tier,
                    estimate_h=estimate_h,
                    model_repo=model_repo,
                    model_revision=model_revision,
                    spec=raw_spec,
                    actor=actor,
                )
                created = True
            else:
                asset = _row_to_item(row)
            edge = conn.execute(
                "SELECT 1 FROM dependencies WHERE blocker_id = ? AND blocked_id = ?",
                (asset.id, consumer_id),
            ).fetchone()
            if edge is None:
                self.add_dependency(asset.id, consumer_id, actor=actor)
                self._insert_event(
                    conn,
                    "item",
                    consumer_id,
                    "asset.acquisition_required",
                    actor,
                    {
                        "asset_item_id": asset.id,
                        "asset_key": clean_key,
                        "title": asset.title,
                        "model_repo": model_repo,
                        "model_revision": model_revision,
                    },
                )
                self._insert_event(
                    conn,
                    "item",
                    asset.id,
                    "asset.acquisition_linked",
                    actor,
                    {"consumer_item_id": consumer_id, "asset_key": clean_key},
                )
            return asset, created

    # ------------------------------------------------------------------
    # Gates (isolated from items/dependencies; recursion impossible)
    # ------------------------------------------------------------------

    def open_gate(
        self,
        item_id: str,
        gate_type: GateType | str,
        summary: str,
        *,
        details: dict[str, Any] | None = None,
        gate_id: str | None = None,
        actor: str = "system",
        pause_item: bool = True,
        initial_status: GateStatus | str = GateStatus.PENDING,
        force_pending: bool = False,
        owner_only: bool = False,
    ) -> Gate | None:
        gtype = GateType(gate_type)
        open_status = GateStatus(initial_status)
        if force_pending:
            open_status = GateStatus.PENDING
        if open_status not in (GateStatus.PENDING, GateStatus.DEFERRED):
            raise ValueError(f"invalid initial gate status: {open_status.value!r}")
        clean_summary = summary.strip()
        if not clean_summary:
            raise ValueError("gate summary must be non-empty")
        resolved_id = gate_id.strip() if gate_id is not None else _new_id("gate")
        if not resolved_id:
            raise ValueError("gate_id must be non-empty")

        payload = dict(details or {})
        if owner_only:
            from .gates import classify_gate

            if classify_gate({"gate_type": gtype.value, "details": payload}) != "owner":
                raise GateViolationError(
                    f"owner_only gate {gtype.value!r} is not an owner decision"
                )
        # The producer records a re-pin ship card's evidence here, from what the
        # item spec and its receipts already say; the approver never guesses it.
        if repin.attaches(gtype, payload):
            gate_item = self.get_item(item_id)
            if gate_item is not None and gate_item.kind is ItemKind.REPIN:
                payload["repin"] = repin.evidence(self, gate_item)
        # Read the live policy before the write lock: a deferred, technical or
        # forced owner gate never consults it.
        policy_snapshot = (
            self._gate_policy_snapshot()
            if open_status is GateStatus.PENDING and not force_pending and not owner_only
            else None
        )

        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM gates WHERE id = ?", (item_id,)).fetchone():
                raise GateViolationError(
                    f"recursive gate rejected: {item_id!r} is a gate, not a work item"
                )
            item_row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if item_row is None:
                raise NotFoundError(f"cannot open gate: item not found: {item_id!r}")
            if conn.execute("SELECT 1 FROM items WHERE id = ?", (resolved_id,)).fetchone():
                raise GateViolationError(f"gate id {resolved_id!r} collides with an item id")

            existing = conn.execute(
                """
                SELECT id, status FROM gates
                WHERE item_id = ? AND gate_type = ? AND status IN ('pending', 'deferred')
                """,
                (item_id, gtype.value),
            ).fetchone()
            if existing is not None:
                raise ConflictError(
                    f"item {item_id!r} already has unresolved ({existing['status']}) "
                    f"{gtype.value} gate {existing['id']!r}"
                )

            try:
                spec = _load_json_dict(item_row["spec_json"])
            except (DatabaseError, ValueError):
                spec = {}
            identity = {
                "model_title": item_row["title"],
                "model_repo": item_row["model_repo"],
                "model_revision": item_row["model_revision"],
                "license_status": item_row["license_status"],
                "source_urls": list(http_urls(spec.get("source_urls"))),
                "model_card_url": model_card_url(item_row["model_repo"]),
            }
            merged_details = {**identity, **payload}

            creation = None
            if policy_snapshot is not None:
                from . import autonomy

                try:
                    creation = autonomy.creation_decision(
                        self,
                        gtype,
                        clean_summary,
                        merged_details,
                        policy=policy_snapshot,
                        force_pending=force_pending,
                        owner_only=owner_only,
                    )
                except Exception:  # noqa: BLE001 - a bad policy read keeps today's path
                    logging.getLogger(__name__).exception(
                        "gate creation autonomy failed; writing the gate"
                    )
                    creation = None
            if creation is not None and creation.bypass and creation.decision is not None:
                # The enabled class resolved the question before it became a
                # gate: one item event records the decision and its evidence,
                # and the item moves in this same transaction.
                if not self._auto_approval_recorded(
                    conn,
                    item_id,
                    gtype,
                    str(item_row["stage"]),
                    str(item_row["status"]),
                ):
                    self._record_creation_approval(
                        conn, item_row, gtype, creation, merged_details, actor=actor
                    )
                return None

            now = utc_now_iso()
            try:
                conn.execute(
                    """
                    INSERT INTO gates (
                      id, item_id, gate_type, status, summary, details_json,
                      requested_at, resolved_at, resolved_by, decision_note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', '')
                    """,
                    (
                        resolved_id,
                        item_id,
                        gtype.value,
                        open_status.value,
                        clean_summary,
                        _dump_json(merged_details),
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot open gate {resolved_id!r}: {exc}") from exc

            # One live gate per item+stage: the newly opened question supersedes
            # any older pending one still parked on the same stage.
            new_stage = str(merged_details.get("stage") or "").strip()
            if new_stage:
                for older in self.list_gates(item_id=item_id, status=GateStatus.PENDING):
                    if older.id == resolved_id:
                        continue
                    older_details = older.details if isinstance(older.details, dict) else {}
                    if str(older_details.get("stage") or "").strip() != new_stage:
                        continue
                    self.void_gate(
                        older.id,
                        reason=f"superseded by {resolved_id}",
                        actor=actor,
                        superseded_by=resolved_id,
                    )

            if pause_item:
                current_item = _row_to_item(item_row)
                if (
                    current_item.stage not in (Stage.DONE, Stage.RETIRED)
                    and current_item.status is not ItemStatus.AWAITING_APPROVAL
                ):
                    # Only a pending owner gate is the owner's queue; a deferred
                    # or technical gate parks the card where the factory holds it.
                    from .gates import classify_gate

                    owner_pending = (
                        open_status is GateStatus.PENDING
                        and classify_gate(
                            {"gate_type": gtype.value, "details": merged_details}
                        )
                        == "owner"
                    )
                    self.transition_item(
                        item_id,
                        to_status=(
                            ItemStatus.AWAITING_APPROVAL
                            if owner_pending
                            else ItemStatus.BLOCKED
                        ),
                        expected_version=current_item.version,
                        actor=actor,
                        reason=f"gate opened: {gtype.value} ({resolved_id})",
                        allow_pending_gates=True,
                    )

            self._insert_event(
                conn,
                "gate",
                resolved_id,
                "gate.opened",
                actor,
                {"item_id": item_id, "gate_type": gtype.value, "summary": clean_summary},
            )
            if creation is not None and creation.enabled:
                # The class is on but the evidence refused: the gate carries the
                # same named refusal the next resolver pass would record.
                self._insert_event(
                    conn,
                    "gate",
                    resolved_id,
                    "gate.auto_resolve_skipped",
                    actor,
                    {
                        "gate_id": resolved_id,
                        "item_id": item_id,
                        "gate_type": gtype.value,
                        "reason": creation.reason,
                    },
                )
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (resolved_id,)).fetchone()
            return _row_to_gate(row)

    def _gate_policy_snapshot(self) -> Any:
        """The live policy provider's snapshot, or None to keep today's path."""
        provider = self.gate_creation_policy
        if provider is None:
            return None
        try:
            return provider()
        except Exception:  # noqa: BLE001 - an unreadable policy keeps today's path
            logging.getLogger(__name__).exception(
                "gate creation policy read failed; writing the gate"
            )
            return None

    def _auto_approval_recorded(
        self,
        conn: sqlite3.Connection,
        item_id: str,
        gtype: GateType,
        stage: str,
        status: str,
    ) -> bool:
        """True when this decision is already recorded or its effect is in place.

        The key is the gate type plus the stage the question was asked at, so
        two racing handlers submit the same decision once; an item already
        sitting at the recorded target is never advanced twice.
        """
        from . import autonomy

        rows = conn.execute(
            """
            SELECT payload_json FROM events
            WHERE entity_type = 'item' AND entity_id = ? AND event_type = ?
            ORDER BY id DESC LIMIT 50
            """,
            (item_id, autonomy.GATE_BYPASS_EVENT),
        ).fetchall()
        for row in rows:
            try:
                recorded = json.loads(row["payload_json"] or "{}")
            except ValueError:
                continue
            if not isinstance(recorded, dict):
                continue
            if str(recorded.get("gate_type") or "") != gtype.value:
                continue
            if str(recorded.get("from_stage") or "") == stage:
                return True
            if (
                str(recorded.get("to_stage") or "") == stage
                and str(recorded.get("to_status") or "") == status
            ):
                return True
        return False

    def _record_creation_approval(
        self,
        conn: sqlite3.Connection,
        item_row: sqlite3.Row,
        gtype: GateType,
        creation: Any,
        details: dict[str, Any],
        *,
        actor: str,
    ) -> None:
        """Record the creation-time approval and move the item in this transaction."""
        from . import autonomy

        item_id = str(item_row["id"])
        extra = dict(creation.details or {})
        recommendation = str(
            extra.get("recommendation") or details.get("recommendation") or ""
        )
        self._insert_event(
            conn,
            "item",
            item_id,
            autonomy.GATE_BYPASS_EVENT,
            actor,
            {
                "gate_type": gtype.value,
                "class": creation.subject,
                "decision": creation.decision.value,
                "recommendation": recommendation,
                "evidence": details,
                "details": extra,
                "policy": {"auto_approve": True, "class": creation.subject},
                "from_stage": str(item_row["stage"]),
                "to_stage": creation.next_stage,
                "to_status": creation.next_status,
                "at": utc_now_iso(),
            },
        )
        held = conn.execute(
            """
            SELECT 1 FROM gates
            WHERE item_id = ? AND status IN ('pending', 'deferred')
            LIMIT 1
            """,
            (item_id,),
        ).fetchone()
        if held is not None or not creation.next_status:
            # Another gate holds the item; the policy pass applies the recorded
            # target the moment that gate clears.
            return
        try:
            with self.transaction():
                self.transition_item(
                    item_id,
                    to_stage=creation.next_stage or None,
                    to_status=creation.next_status,
                    actor=actor,
                    reason=f"auto-approved {creation.subject} at gate creation"[:300],
                )
        except (ConflictError, InvalidTransitionError):
            logging.getLogger(__name__).warning(
                "auto-approved %s gate for %s could not move the item yet",
                creation.subject,
                item_id,
            )

    def get_gate(self, gate_id: str) -> Gate | None:
        row = self._conn().execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
        return None if row is None else _row_to_gate(row)

    def list_gates(
        self,
        *,
        item_id: str | None = None,
        status: GateStatus | str | None = None,
        gate_type: GateType | str | None = None,
    ) -> list[Gate]:
        clauses: list[str] = []
        params: list[Any] = []
        if item_id is not None:
            clauses.append("item_id = ?")
            params.append(item_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(GateStatus(status).value)
        if gate_type is not None:
            clauses.append("gate_type = ?")
            params.append(GateType(gate_type).value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM gates {where} ORDER BY requested_at ASC, id ASC"
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_gate(r) for r in rows]

    def count_gates(self, *, status: GateStatus | str | None = None) -> int:
        """Count gates, optionally restricted to one status; counting only."""
        if status is None:
            row = self._conn().execute("SELECT COUNT(*) AS n FROM gates").fetchone()
        else:
            row = self._conn().execute(
                "SELECT COUNT(*) AS n FROM gates WHERE status = ?",
                (GateStatus(status).value,),
            ).fetchone()
        return int(row["n"])

    def annotate_gate(
        self,
        gate_id: str,
        key: str,
        value: Any,
        *,
        actor: str = "system",
    ) -> Gate:
        """Merge one bounded annotation into a gate's details; agent updates keep the last five."""
        if not str(key or "").strip():
            raise ValueError("gate annotation key must be non-empty")
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            details = dict(current.details)
            if key == "agent_updates":
                updates = details.get("agent_updates")
                updates = list(updates) if isinstance(updates, list) else []
                entry = dict(value) if isinstance(value, dict) else {"text": str(value)}
                for field_name, field_value in list(entry.items()):
                    if isinstance(field_value, str):
                        entry[field_name] = field_value[:2000]
                details[key] = (updates + [entry])[-5:]
            elif key == "agent_handling" and isinstance(value, dict):
                merged = details.get(key)
                merged = dict(merged) if isinstance(merged, dict) else {}
                merged.update(value)
                details[key] = merged
            elif value is None:
                details.pop(key, None)
            else:
                details[key] = value[:2000] if isinstance(value, str) else value
            conn.execute(
                "UPDATE gates SET details_json = ? WHERE id = ?",
                (_dump_json(details), gate_id),
            )
            self._insert_event(
                conn, "gate", gate_id, "gate.updated", actor, {"key": key}
            )
            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
        gate = _row_to_gate(updated)
        if key == "agent_handling":
            handling = gate.details.get("agent_handling")
            if isinstance(handling, dict):
                self._mirror_delegation_tier(gate_id, handling.get("tier"), actor=actor)
        return gate

    def merge_gate_details(
        self,
        gate_id: str,
        values: Mapping[str, Any],
        *,
        actor: str = "system",
    ) -> Gate:
        """Merge several detail keys into a gate in one write, with one audit event."""
        clean = {str(key): value for key, value in dict(values or {}).items() if key}
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            details = dict(current.details)
            details.update(clean)
            cur = conn.execute(
                "UPDATE gates SET details_json = ? WHERE id = ?",
                (_dump_json(details), gate_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent change on gate {gate_id!r}")
            self._insert_event(
                conn, "gate", gate_id, "gate.updated", actor, {"keys": sorted(clean)}
            )
            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return _row_to_gate(updated)

    def _mirror_delegation_tier(self, gate_id: str, tier: Any, *, actor: str = "system") -> None:
        """Keep the delegated support item's spec tier in step with the gate's handling tier."""
        try:
            wanted = int(tier)
        except (TypeError, ValueError):
            return
        for item in self.list_items(track=Track.SUPPORT):
            spec = item.spec if isinstance(item.spec, dict) else {}
            delegation = spec.get("delegation")
            if (
                not isinstance(delegation, dict)
                or str(delegation.get("source_gate_id") or "") != gate_id
            ):
                continue
            if delegation.get("tier") == wanted:
                return
            try:
                self.update_item(
                    item.id,
                    expected_version=item.version,
                    spec={**spec, "delegation": {**delegation, "tier": wanted}},
                    actor=actor,
                )
            except ConflictError:
                pass
            return

    def defer_gate(
        self,
        gate_id: str,
        *,
        actor: str,
        details: dict[str, Any] | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> Gate:
        """Defer a pending gate in place (used by the technical-gate backfill)."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            if current.status is not GateStatus.PENDING:
                raise ConflictError(
                    f"gate {gate_id!r} is {current.status.value}; only a pending gate can be deferred"
                )
            cur = conn.execute(
                "UPDATE gates SET status = 'deferred', details_json = ?, "
                "resolved_at = '', resolved_by = '', decision_note = '' "
                "WHERE id = ? AND status = 'pending'",
                (_dump_json({**current.details, **(details or {})}), gate_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent change on gate {gate_id!r}")
            self._insert_event(
                conn,
                "gate",
                gate_id,
                "gate.reclassified",
                actor,
                dict(event_payload or {}),
            )
            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return _row_to_gate(updated)

    def promote_gate_pending(
        self,
        gate_id: str,
        *,
        actor: str,
        details: dict[str, Any] | None = None,
        event_type: str = "gate.promoted",
        event_payload: dict[str, Any] | None = None,
    ) -> Gate:
        """Promote a deferred or pending gate to a pending owner question."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            if current.status not in (GateStatus.PENDING, GateStatus.DEFERRED):
                raise ConflictError(
                    f"gate {gate_id!r} is {current.status.value}; only an unresolved gate can be promoted"
                )
            merged = {**current.details, **(details or {})}
            cur = conn.execute(
                "UPDATE gates SET status = 'pending', details_json = ?, "
                "resolved_at = '', resolved_by = '', decision_note = '' "
                "WHERE id = ? AND status IN ('pending', 'deferred')",
                (_dump_json(merged), gate_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent change on gate {gate_id!r}")
            if event_type:
                self._insert_event(
                    conn, "gate", gate_id, event_type, actor, dict(event_payload or {})
                )
            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return _row_to_gate(updated)

    def escalate_gate(
        self,
        gate_id: str,
        *,
        kind: str,
        question: str,
        options: list[Any] | None = None,
        reason: str = "",
        tiers_tried: list[int] | None = None,
        actor: str = "system",
        extra: dict[str, Any] | None = None,
    ) -> Gate:
        """Escalate an active deferred gate to tier 3; a real boundary re-enters the inbox."""
        from .gates import (
            OWNER_BOUNDARIES,
            OWNER_GATE_TYPES,
            requirement_decision,
        )

        clean_kind = str(kind or "").strip().lower()
        clean_question = str(question or "").strip()
        if not clean_kind:
            raise ValueError("gate escalation kind must be non-empty")
        if not clean_question:
            raise ValueError("gate escalation question must be non-empty")
        requirements = [
            dict(req)
            for req in list((extra or {}).get("requirements") or [])
            if isinstance(req, Mapping)
        ]
        from .gates import escalation_is_owner

        owner_class = escalation_is_owner(requirements, requested_kind=clean_kind)
        decision = requirement_decision(requirements, requested_kind=clean_kind)
        if decision is not None:
            clean_kind = decision.decision_kind
            target_type = decision.gate_type
            boundary = decision.boundary
        else:
            target_type = None
            boundary = clean_kind if clean_kind in OWNER_BOUNDARIES else ""
        if not owner_class:
            # A download, build, retry or verify is a class the factory decides:
            # the failure pipeline owns it, so no inbox row is written for it.
            raise ValueError(
                "a technical escalation is routed through the failure pipeline, "
                "not the owner inbox: use gates.route_technical_escalation"
            )
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            if current.status is not GateStatus.DEFERRED:
                raise ConflictError(
                    f"gate {gate_id!r} is {current.status.value}; only a deferred gate escalates"
                )
            handling = current.details.get("agent_handling")
            handling = dict(handling) if isinstance(handling, dict) else {}
            if str(handling.get("state") or "") not in {"active", "waiting"}:
                raise ConflictError(
                    f"gate {gate_id!r} is not actively delegated; nothing to escalate"
                )
            if decision is None:
                target_type = target_type or current.gate_type
            now = utc_now_iso()
            history = current.details.get("tier_history")
            history = list(history) if isinstance(history, list) else []
            history = (
                history
                + [
                    {
                        "tier": MAX_GATE_TIER,
                        "state": "escalated",
                        "kind": clean_kind,
                        "at": now,
                        "question": clean_question[:2000],
                    }
                ]
            )[-10:]
            details = {
                **(extra or {}),
                **current.details,
                "support_class": "owner" if owner_class else "technical",
                "decision_kind": clean_kind,
                "agent_reason": str(reason or "")[:2000],
                "agent_options": [str(opt)[:500] for opt in list(options or [])[:10]],
                "question": clean_question[:4000],
                "tier_history": history,
                "agent_handling": {
                    **handling,
                    "state": "escalated",
                    "tier": MAX_GATE_TIER,
                    "escalated_at": now,
                    "waiting_reason": "",
                },
            }
            if decision is not None:
                details["requirements"] = requirements[:10]
                details["items"] = [
                    {
                        "kind": str(req.get("kind") or "item")[:40],
                        "summary": str(req.get("summary") or "")[:300],
                    }
                    for req in requirements[:10]
                ]
            if boundary:
                details["boundary"] = boundary
                details["requires_owner_authority"] = True
            else:
                details.pop("boundary", None)
                details.pop("requires_owner_authority", None)
            cur = conn.execute(
                "UPDATE gates SET status = 'pending', gate_type = ?, details_json = ?, "
                "resolved_at = '', resolved_by = '', decision_note = '' "
                "WHERE id = ? AND status = 'deferred'",
                (target_type.value, _dump_json(details), gate_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent change on gate {gate_id!r}")
            self._insert_event(
                conn,
                "gate",
                gate_id,
                "gate.escalated",
                actor,
                {
                    "item_id": current.item_id,
                    "gate_type": target_type.value,
                    "from_gate_type": current.gate_type.value,
                    "kind": clean_kind,
                    "boundary": boundary,
                    "question": clean_question[:2000],
                    "tiers_tried": list(tiers_tried or []),
                },
            )
            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
        gate = _row_to_gate(updated)
        self._mirror_delegation_tier(gate_id, gate.details.get("agent_handling", {}).get("tier"), actor=actor)
        return gate

    def resolve_gate(
        self,
        gate_id: str,
        decision: GateStatus | str,
        *,
        actor: str,
        note: str = "",
        next_item_status: ItemStatus | str | None = None,
        next_item_stage: Stage | str | None = None,
        details: dict[str, Any] | None = None,
    ) -> Gate:
        target_decision = GateStatus(decision)
        if target_decision not in (
            GateStatus.APPROVED,
            GateStatus.REJECTED,
            GateStatus.DEFERRED,
        ):
            raise ValueError(f"invalid gate decision: {target_decision.value!r}")
        clean_actor = actor.strip()
        if not clean_actor:
            raise ValueError("gate resolution requires a non-empty actor")

        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gate not found: {gate_id!r}")
            current = _row_to_gate(row)
            if current.status in RESOLVED_GATE_STATUSES:
                raise ConflictError(
                    f"gate {gate_id!r} is already resolved ({current.status.value})"
                )
            item_row = conn.execute(
                "SELECT stage FROM items WHERE id = ?", (current.item_id,)
            ).fetchone()
            if item_row is not None and str(item_row["stage"]) in {"done", "retired"}:
                # A gate on a finished card decides the question, never the card:
                # the terminal stage has no legal move to requeue or retire it.
                next_item_stage = None
                next_item_status = None

            now = utc_now_iso()
            cur = conn.execute(
                """
                UPDATE gates
                SET status = ?, resolved_at = ?, resolved_by = ?, decision_note = ?, details_json = ?
                WHERE id = ? AND status IN ('pending', 'deferred')
                """,
                (
                    target_decision.value,
                    now,
                    clean_actor,
                    note,
                    _dump_json({**current.details, **(details or {})}),
                    gate_id,
                ),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent resolution on gate {gate_id!r}")

            self._insert_event(
                conn,
                "gate",
                gate_id,
                "gate.resolved",
                clean_actor,
                {
                    "item_id": current.item_id,
                    "gate_type": current.gate_type.value,
                    "decision": target_decision.value,
                    "note": note,
                },
            )

            if target_decision in (GateStatus.APPROVED, GateStatus.REJECTED) and str(
                (current.details or {}).get("origin") or ""
            ) == "item_budget":
                self._apply_budget_answer(conn, current, target_decision, actor=clean_actor)

            if (
                target_decision is GateStatus.APPROVED
                and str((current.details or {}).get("boundary") or "").strip().lower()
                == "security"
            ):
                self._apply_security_authorization(conn, current, actor=clean_actor)

            if next_item_status is not None:
                # A second unresolved gate would make transition_item refuse the
                # resume and deadlock the item; resolve this gate and stay parked.
                remaining_gate = conn.execute(
                    """
                    SELECT 1 FROM gates
                    WHERE item_id = ? AND status IN ('pending', 'deferred')
                    LIMIT 1
                    """,
                    (current.item_id,),
                ).fetchone()
                resuming = ItemStatus(next_item_status) in (
                    ItemStatus.RUNNING,
                    ItemStatus.QUEUED,
                    ItemStatus.DONE,
                )
                if remaining_gate is None or not resuming:
                    applied = False
                    if (
                        remaining_gate is None
                        and target_decision is GateStatus.APPROVED
                    ):
                        # A creation-time approval deferred because this gate
                        # held the item now takes its own recorded target.
                        from . import autonomy

                        applied = bool(
                            autonomy.apply_deferred_auto_approvals(
                                self, item_ids={current.item_id}, actor=clean_actor
                            )
                        )
                    if not applied:
                        self.transition_item(
                            current.item_id,
                            to_stage=next_item_stage,
                            to_status=next_item_status,
                            actor=clean_actor,
                            reason=f"gate {gate_id} {target_decision.value}: {note}".strip(),
                        )
            # A resolved owner decision must never leave a support row parked in
            # awaiting_approval: another unresolved gate skips the transition above.
            self.repair_awaiting_without_owner_gate(
                actor=clean_actor, item_ids={current.item_id}
            )

            updated = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return _row_to_gate(updated)

    def _apply_budget_answer(
        self,
        conn: sqlite3.Connection,
        gate: Gate,
        decision: GateStatus,
        *,
        actor: str,
    ) -> None:
        """Persist an item-budget answer: the grant on approval, the measured basis always.

        Runs in the resolution transaction so the extension and the item's resume
        commit together. A decline records the measured basis only, so the same
        overage cannot be asked twice; a later turn that spends more raises the
        next gate.
        """
        details = gate.details if isinstance(gate.details, dict) else {}
        row = conn.execute("SELECT * FROM items WHERE id = ?", (gate.item_id,)).fetchone()
        if row is None:
            return
        spec = _load_json_dict(row["spec_json"])
        budget = dict(spec.get("budget")) if isinstance(spec.get("budget"), dict) else {}
        now = utc_now_iso()
        measured_usd = float(details.get("measured_usd") or 0.0)
        measured_h = float(details.get("measured_h") or 0.0)
        answered = {
            "gate_id": gate.id,
            "decision": decision.value,
            "measured_usd": round(measured_usd, 6),
            "measured_h": round(measured_h, 3),
            "at": now,
        }
        budget["answered"] = answered
        payload: dict[str, Any] = {
            "gate_id": gate.id,
            "decision": decision.value,
            "measured_usd": answered["measured_usd"],
            "measured_h": answered["measured_h"],
        }
        if decision is GateStatus.APPROVED:
            extension_usd = float(details.get("extension_usd") or 0.0)
            extension_h = float(details.get("extension_h") or 0.0)
            before_usd = float(budget.get("usd_extension") or 0.0)
            before_h = float(budget.get("h_extension") or 0.0)
            budget["usd_extension"] = round(before_usd + extension_usd, 6)
            budget["h_extension"] = round(before_h + extension_h, 3)
            history = list(budget.get("history") or [])[-9:]
            history.append(
                {
                    "gate_id": gate.id,
                    "usd": round(extension_usd, 6),
                    "h": round(extension_h, 3),
                    "at": now,
                    "actor": actor,
                }
            )
            budget["history"] = history
            payload.update(
                {
                    "extension_usd": round(extension_usd, 6),
                    "extension_h": round(extension_h, 3),
                    "allowed_usd": round(float(details.get("allowed_usd") or 0.0) + extension_usd, 6),
                    "allowed_h": round(float(details.get("allowed_h") or 0.0) + extension_h, 3),
                }
            )
        spec["budget"] = budget
        conn.execute(
            "UPDATE items SET spec_json = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (_dump_json(spec), now, gate.item_id),
        )
        self._insert_event(
            conn,
            "item",
            gate.item_id,
            "item.budget_extended" if decision is GateStatus.APPROVED else "item.budget_declined",
            actor,
            payload,
        )

    def _apply_security_authorization(
        self, conn: sqlite3.Connection, gate: Gate, *, actor: str
    ) -> None:
        """Record the operator's CVSS>7 boot authorization on the card's spec."""
        details = gate.details if isinstance(gate.details, dict) else {}
        block = (
            details.get("repin_authorization")
            if isinstance(details.get("repin_authorization"), dict)
            else {}
        )
        cves = [str(cve) for cve in block.get("cves") or [] if str(cve).strip()]
        max_cvss = block.get("max_cvss")
        if not cves:
            return
        row = conn.execute(
            "SELECT spec_json FROM items WHERE id = ?", (gate.item_id,)
        ).fetchone()
        if row is None:
            return
        spec = _load_json_dict(row["spec_json"])
        repin = dict(spec.get("repin")) if isinstance(spec.get("repin"), dict) else {}
        now = utc_now_iso()
        repin["security_authorization"] = {
            "actor": actor,
            "at": now,
            "gate": gate.id,
            "max_cvss": float(max_cvss) if isinstance(max_cvss, (int, float)) else None,
            "cves": cves,
        }
        spec["repin"] = repin
        conn.execute(
            "UPDATE items SET spec_json = ?, version = version + 1, updated_at = ? WHERE id = ?",
            (_dump_json(spec), now, gate.item_id),
        )
        self._insert_event(
            conn,
            "item",
            gate.item_id,
            "item.repin_security_authorized",
            actor,
            {
                "gate_id": gate.id,
                "cves": cves,
                "max_cvss": repin["security_authorization"]["max_cvss"],
            },
        )

    def resolve_from_agent(
        self,
        gate_id: str,
        decision: GateStatus | str,
        *,
        actor: str,
        note: str = "",
        outcome: str = "",
        instruction: str = "",
        recommendation: str | None = None,
    ) -> Gate:
        """Resolve a delegated gate on an agent's outcome and apply the default transition."""
        from .gates import default_transition, gate_tier, rejection_transition

        gate = self.get_gate(gate_id)
        if gate is None:
            raise NotFoundError(f"gate not found: {gate_id!r}")
        target_decision = GateStatus(decision)
        if target_decision is GateStatus.REJECTED:
            next_stage, next_status = rejection_transition(self, gate)
        else:
            next_stage, next_status = default_transition(gate.gate_type, target_decision)
            if target_decision is GateStatus.APPROVED and gate.gate_type is GateType.FAILURE_TRIAGE:
                current = self.get_item(gate.item_id)
                if current is not None and current.stage is Stage.PERFORMANCE_ASSESSMENT:
                    # The documented failure_triage re-author edge: approving triage
                    # sends the item back through pre-production instead of re-queuing
                    # the same performance stage that just failed.
                    next_stage, next_status = Stage.PRE_PRODUCTION, ItemStatus.QUEUED
        handling = gate.details.get("agent_handling")
        handling = dict(handling) if isinstance(handling, dict) else {}
        details: dict[str, Any] = {
            "agent_outcome": str(outcome or "")[:2000],
            "agent_handling": {
                **handling,
                "state": "resolved",
                "tier": gate_tier(gate),
                "resolved_at": utc_now_iso(),
            },
        }
        if instruction:
            details["operator_instruction"] = str(instruction)[:4000]
        if recommendation:
            details["recommendation"] = str(recommendation)[:200]
        return self.resolve_gate(
            gate_id,
            decision,
            actor=actor,
            note=note,
            next_item_stage=next_stage,
            next_item_status=next_status,
            details=details,
        )

    # ------------------------------------------------------------------
    # Nodes
    # ------------------------------------------------------------------

    def upsert_node(
        self,
        node_id: str,
        role: NodeRole | str,
        *,
        memory_gib: float = 128.0,
    ) -> Node:
        role_enum = NodeRole(role)
        if memory_gib <= 0.0:
            raise ValueError("memory_gib must be > 0")
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO nodes (node_id, role, memory_gib)
                VALUES (?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                  role = excluded.role,
                  memory_gib = excluded.memory_gib
                """,
                (node_id, role_enum.value, float(memory_gib)),
            )
            row = conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            return _row_to_node(row)

    def sync_nodes_from_fleet(self, fleet: FleetConfig) -> list[Node]:
        """Synchronize configured fleet nodes into ``nodes`` preserving probe state."""
        with self.transaction() as conn:
            for node in fleet.nodes:
                conn.execute(
                    """
                    INSERT INTO nodes (node_id, role, memory_gib)
                    VALUES (?, ?, ?)
                    ON CONFLICT(node_id) DO UPDATE SET
                      role = excluded.role,
                      memory_gib = excluded.memory_gib
                    """,
                    (node.node_id, node.role.value, float(node.memory_gib)),
                )
            rows = conn.execute("SELECT * FROM nodes ORDER BY node_id ASC").fetchall()
            return [_row_to_node(r) for r in rows]

    def update_node_probe(
        self,
        node_id: str,
        *,
        health: str,
        mem_avail_pct: float | None,
        beegfs_ok: bool | None,
        running_containers: list[str] | tuple[str, ...],
        probed_at: str | None = None,
    ) -> Node:
        ts = probed_at or utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE nodes
                SET health = ?, mem_avail_pct = ?, beegfs_ok = ?,
                    running_containers_json = ?, last_probed_at = ?
                WHERE node_id = ?
                """,
                (
                    health,
                    mem_avail_pct,
                    None if beegfs_ok is None else (1 if beegfs_ok else 0),
                    _dump_json(list(running_containers)),
                    ts,
                    node_id,
                ),
            )
            if cur.rowcount != 1:
                raise NotFoundError(f"node not found: {node_id!r}")
            row = conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
            return _row_to_node(row)

    def get_node(self, node_id: str) -> Node | None:
        row = self._conn().execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        return None if row is None else _row_to_node(row)

    def list_nodes(self) -> list[Node]:
        rows = self._conn().execute("SELECT * FROM nodes ORDER BY node_id ASC").fetchall()
        return [_row_to_node(r) for r in rows]

    # ------------------------------------------------------------------
    # Leases & Permanent Fences
    # ------------------------------------------------------------------

    def create_lease(
        self,
        *,
        holder: str,
        purpose: LeasePurpose | str,
        node_ids: list[str] | tuple[str, ...],
        item_id: str | None = None,
        lease_id: str | None = None,
        permanent: bool = False,
        workload: str = "",
        workload_spec: Mapping[str, Any] | None = None,
        reason: str = "",
        window_name: str = "",
        guardrail_proof: list[dict[str, Any]] | None = None,
        launch_meta: dict[str, Any] | None = None,
        expires_at: float | None = None,
        now: float | None = None,
        actor: str | None = None,
        origin: str = "agent",
    ) -> Lease:
        purpose_enum = LeasePurpose(purpose)
        clean_holder = holder.strip()
        if not clean_holder:
            raise ValueError("lease holder must be non-empty")
        clean_origin = origin.strip()
        if clean_origin not in ORIGINS:
            raise ValueError(f"lease origin must be one of {sorted(ORIGINS)}")
        if not node_ids:
            raise ValueError("lease must specify at least one node_id")
        ordered_nodes = tuple(dict.fromkeys(node_ids))
        if len(ordered_nodes) != len(node_ids):
            raise ValueError("lease node_ids must not contain duplicates")

        if purpose_enum is LeasePurpose.FENCE:
            if not permanent or expires_at is not None:
                raise ValueError("fence leases must have permanent=True and expires_at=None")
            if not reason.strip():
                raise ValueError("fence leases require a non-empty reason")
        else:
            if permanent or expires_at is None:
                raise ValueError("non-fence leases must have permanent=False and expires_at set")

        resolved_id = lease_id.strip() if lease_id is not None else _new_id("lease")
        check_now = time.time() if now is None else float(now)
        acquired_at = utc_now_iso()
        event_actor = (actor or clean_holder).strip()

        with self.transaction() as conn:
            for nid in ordered_nodes:
                if conn.execute("SELECT 1 FROM nodes WHERE node_id = ?", (nid,)).fetchone() is None:
                    raise NotFoundError(f"cannot lease unknown node: {nid!r}")

            if item_id is not None:
                if conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
                    raise NotFoundError(f"cannot attach lease to unknown item: {item_id!r}")

            # Fail closed: one helper decides which nodes placement may not
            # take, so every path agrees and an open gap is the only exception.
            requested_set = set(ordered_nodes)
            holds = self._blocked_holds(check_now, conn=conn)
            overlap = sorted(requested_set.intersection(holds))
            if overlap:
                existing = holds[overlap[0]]
                state_note = (
                    "expired-unreaped"
                    if (
                        not existing.permanent
                        and existing.expires_at is not None
                        and existing.expires_at <= check_now
                    )
                    else existing.purpose.value
                )
                raise ConflictError(
                    f"node(s) {', '.join(overlap)} already held by {state_note} "
                    f"lease {existing.id!r} (holder={existing.holder!r})"
                )

            try:
                conn.execute(
                    """
                    INSERT INTO leases (
                      id, item_id, holder, purpose, node_ids_json, permanent,
                      workload, workload_json, reason, window_name,
                      guardrail_proof_json, launch_meta_json, acquired_at,
                      expires_at, released_at, release_reason, origin
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?)
                    """,
                    (
                        resolved_id,
                        item_id,
                        clean_holder,
                        purpose_enum.value,
                        _dump_json(list(ordered_nodes)),
                        1 if permanent else 0,
                        workload,
                        _dump_json(
                            validate_workload(workload_spec) if workload_spec else {}
                        ),
                        reason,
                        window_name,
                        _dump_json(guardrail_proof or []),
                        _dump_json(launch_meta or {}),
                        acquired_at,
                        expires_at,
                        clean_origin,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot create lease {resolved_id!r}: {exc}") from exc

            if purpose_enum is LeasePurpose.FENCE:
                conn.execute(
                    """
                    INSERT INTO fence_audit_log (
                      ts, action, actor, node_ids_json, workload, reason, forced, lease_id
                    ) VALUES (?, 'fence', ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        acquired_at,
                        event_actor,
                        _dump_json(list(ordered_nodes)),
                        workload,
                        reason.strip(),
                        resolved_id,
                    ),
                )
                self._insert_event(
                    conn,
                    "fence",
                    resolved_id,
                    "fence.created",
                    event_actor,
                    {"node_ids": list(ordered_nodes), "workload": workload, "reason": reason},
                )
            else:
                self._insert_event(
                    conn,
                    "lease",
                    resolved_id,
                    "lease.acquired",
                    event_actor,
                    {
                        "item_id": item_id,
                        "purpose": purpose_enum.value,
                        "node_ids": list(ordered_nodes),
                        "expires_at": expires_at,
                    },
                )
                self._record_gap_loans(
                    conn,
                    lease_id=resolved_id,
                    node_ids=ordered_nodes,
                    at=check_now,
                    observed_at=acquired_at,
                    actor=event_actor,
                )

            row = conn.execute("SELECT * FROM leases WHERE id = ?", (resolved_id,)).fetchone()
            created = _row_to_lease(row)

            if purpose_enum is not LeasePurpose.FENCE and expires_at is not None:
                from .active_time import ActiveClock

                ActiveClock(self).seed_ttl(
                    "lease",
                    created.id,
                    now=check_now,
                    budget_s=float(expires_at) - check_now,
                )
            return created

    def get_lease(self, lease_id: str) -> Lease | None:
        row = self._conn().execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
        return None if row is None else _row_to_lease(row)

    def list_active_leases(
        self,
        *,
        now: float | None = None,
        purpose: LeasePurpose | str | None = None,
    ) -> list[Lease]:
        check_now = time.time() if now is None else float(now)
        clauses = ["released_at = ''", "(permanent = 1 OR expires_at > ?)"]
        params: list[Any] = [check_now]
        if purpose is not None:
            clauses.append("purpose = ?")
            params.append(LeasePurpose(purpose).value)
        sql = f"SELECT * FROM leases WHERE {' AND '.join(clauses)} ORDER BY acquired_at ASC, id ASC"
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_lease(r) for r in rows]

    def lease_counts(self, *, now: float | None = None) -> tuple[int, int]:
        """Return (active lease count, active permanent fences); counting only."""
        check_now = time.time() if now is None else float(now)
        row = self._conn().execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(permanent), 0) AS fences FROM leases "
            "WHERE released_at = '' AND (permanent = 1 OR expires_at > ?)",
            (check_now,),
        ).fetchone()
        return int(row["n"]), int(row["fences"])

    def list_leases(self, *, include_released: bool = True) -> list[Lease]:
        where = "" if include_released else "WHERE released_at = ''"
        rows = self._conn().execute(
            f"SELECT * FROM leases {where} ORDER BY acquired_at ASC, id ASC"
        ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def list_expired_unreleased_leases(self, *, now: float | None = None) -> list[Lease]:
        """Return expired non-permanent leases awaiting container reap and release."""
        check_now = time.time() if now is None else float(now)
        rows = self._conn().execute(
            """
            SELECT * FROM leases
            WHERE released_at = '' AND permanent = 0 AND expires_at <= ?
            ORDER BY acquired_at ASC, id ASC
            """,
            (check_now,),
        ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def list_reapable_leases(self, *, now: float | None = None) -> list[Lease]:
        """Unreleased non-permanent leases whose hold has ended.

        A hold ends at the earlier of its TTL and its item leaving the dispatch
        queue: an item-owned lease whose item is parked/awaiting/blocked/
        troubleshooting/done/retired must not keep its nodes reserved, while
        ``running`` and ``queued`` items keep theirs (a queued item may hold a
        reservation that lifts its retry bound).  Leases with no item (operator
        fences are permanent and excluded; manual reservations) end on TTL alone.
        """
        check_now = time.time() if now is None else float(now)
        rows = self._conn().execute(
            """
            SELECT le.* FROM leases le
            LEFT JOIN items i ON i.id = le.item_id
            WHERE le.released_at = '' AND le.permanent = 0
              AND (
                le.expires_at <= ?
                OR (i.id IS NOT NULL AND i.status NOT IN (?, ?))
              )
            ORDER BY le.acquired_at ASC, le.id ASC
            """,
            (check_now, ItemStatus.RUNNING.value, ItemStatus.QUEUED.value),
        ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def renew_lease(
        self,
        lease_id: str,
        *,
        new_expires_at: float,
        expected_holder: str | None = None,
        now: float | None = None,
    ) -> Lease:
        check_now = time.time() if now is None else float(now)
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            lease = _row_to_lease(row)
            if lease.released_at:
                raise ConflictError(f"lease {lease_id!r} is already released")
            if lease.permanent:
                raise ConflictError(f"permanent fence {lease_id!r} does not expire or renew")
            if expected_holder is not None and lease.holder != expected_holder:
                raise ConflictError(
                    f"lease holder mismatch on {lease_id!r}: expected {expected_holder!r}, "
                    f"actual {lease.holder!r}"
                )
            if lease.expires_at is not None and lease.expires_at <= check_now:
                raise ConflictError(f"lease {lease_id!r} has already expired")
            if new_expires_at <= check_now:
                raise ValueError("new_expires_at must be in the future")

            conn.execute(
                "UPDATE leases SET expires_at = ? WHERE id = ? AND released_at = ''",
                (float(new_expires_at), lease_id),
            )
            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            renewed = _row_to_lease(updated)

        from .active_time import ActiveClock

        ActiveClock(self).seed_ttl(
            "lease",
            renewed.id,
            now=check_now,
            budget_s=float(new_expires_at) - check_now,
        )
        return renewed

    def set_lease_expiry(self, lease_id: str, expires_at: float) -> None:
        """Rebase an unreleased lease's wall expiry from its active-time clock."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE leases SET expires_at = ? WHERE id = ? AND released_at = ''",
                (float(expires_at), lease_id),
            )

    def update_lease_launch_meta(
        self,
        lease_id: str,
        launch_meta: dict[str, Any],
        *,
        actor: str = "system",
    ) -> Lease:
        """Persist scoped launch identity (task id, staged recipe label, stage dir) on a lease."""
        if not isinstance(launch_meta, dict):
            raise ValueError("launch_meta must be a dict")
        clean_actor = actor.strip()
        if not clean_actor:
            raise ValueError("update_lease_launch_meta requires a non-empty actor")

        raw_tid = launch_meta.get("sparkrun_task_id")
        if raw_tid is not None:
            if not isinstance(raw_tid, str):
                raise ValueError("sparkrun_task_id must be a string")
            if raw_tid.strip().startswith("sparkrun_"):
                raise ValueError(
                    f"sparkrun_task_id must be bare without 'sparkrun_' prefix: {raw_tid!r}"
                )

        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            lease = _row_to_lease(row)
            if lease.released_at:
                raise ConflictError(f"lease {lease_id!r} is already released")
            if lease.permanent or lease.purpose is LeasePurpose.FENCE:
                raise ConflictError(f"permanent fence {lease_id!r} cannot carry launch metadata")

            merged = dict(lease.launch_meta)
            for key, value in launch_meta.items():
                if value is None:
                    continue
                if isinstance(value, str) and not value.strip() and key in merged and merged[key]:
                    continue
                merged[key] = value

            conn.execute(
                "UPDATE leases SET launch_meta_json = ? WHERE id = ? AND released_at = ''",
                (_dump_json(merged), lease_id),
            )
            self._insert_event(
                conn,
                "lease",
                lease_id,
                "lease.launch_recorded",
                clean_actor,
                {"launch_meta": merged},
            )
            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return _row_to_lease(updated)

    def update_fence_commands(
        self,
        lease_id: str,
        *,
        name: str | None = None,
        start_command: str | None = None,
        stop_command: str | None = None,
        gone_check: str | None = None,
        healthy_check: str | None = None,
        port: int | None = None,
        reason: str,
        actor: str = "operator",
    ) -> Lease:
        """Amend a fence's recorded workload name, commands and served port, auditing both sides.

        The hold, node set, workload kind and fence reason never change here: a
        fence's commands and its workload name are its operator intent, not its
        placement. ``port`` is the one field a *recipe* record may take beside
        its recipe: recorded, the derived checks ask the endpoint instead of
        ``sparkrun status``, so a dead serve behind a live task row is caught.
        """
        clean_actor = actor.strip()
        clean_reason = reason.strip()
        if not clean_actor:
            raise ValueError("a fence edit requires a non-empty actor")
        if not clean_reason:
            raise ValueError("a fence edit requires a non-empty reason")
        edits: dict[str, Any] = {}
        provided = (
            ("name", name),
            ("start", start_command),
            ("stop", stop_command),
            ("gone_check", gone_check),
            ("healthy_check", healthy_check),
        )
        for key, value in provided:
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValueError(f"fence {key} must be a string")
            if not value.strip():
                raise ValueError(f"fence {key} must not be empty")
            edits[key] = value.strip()
        if port is not None:
            if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
                raise ValueError("fence port must be an integer in 1..65535")
            edits["port"] = port
        if not edits:
            raise ValueError(
                "a fence edit requires at least one of name, start_command, "
                "stop_command, gone_check, healthy_check or port"
            )

        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"fence not found: {lease_id!r}")
            lease = _row_to_lease(row)
            if lease.purpose is not LeasePurpose.FENCE:
                raise ConflictError(f"lease {lease_id!r} is not a fence")
            if lease.released_at:
                raise ConflictError(f"fence {lease_id!r} is already released")
            if not lease.workload_spec:
                raise ConflictError(
                    f"fence {lease_id!r} carries no typed workload record to edit"
                )

            spec = dict(lease.workload_spec)
            before = {key: spec.get(key, "") for key in edits}
            spec.update(edits)
            spec = validate_workload(spec)
            after = {key: spec[key] for key in edits}

            cur = conn.execute(
                "UPDATE leases SET workload_json = ? WHERE id = ? AND released_at = ''",
                (_dump_json(spec), lease_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent edit on fence {lease_id!r}")
            conn.execute(
                """
                INSERT INTO fence_audit_log (
                  ts, action, actor, node_ids_json, workload, reason, forced,
                  lease_id, detail_json
                ) VALUES (?, 'edit', ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    utc_now_iso(),
                    clean_actor,
                    _dump_json(list(lease.node_ids)),
                    lease.workload,
                    clean_reason,
                    lease_id,
                    _dump_json(
                        {"fields": sorted(edits), "before": before, "after": after}
                    ),
                ),
            )
            self._insert_event(
                conn,
                "fence",
                lease_id,
                "fence.edited",
                clean_actor,
                {"fields": sorted(edits), "before": before, "after": after},
            )
            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return _row_to_lease(updated)

    def record_fence_keepalive(
        self,
        lease_id: str,
        *,
        actor: str,
        reason: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Append one keeper restart attempt to the fence audit log and its events.

        The log's ``action`` is the schema's ``edit`` (a keeper attempt is neither
        a fence nor an unfence); the paired ``fence.keepalive_start`` event names
        the semantic type, so a reader never has to infer it from the action.
        """
        clean_actor = actor.strip()
        clean_reason = reason.strip()
        if not clean_actor:
            raise ValueError("a keepalive record requires a non-empty actor")
        if not clean_reason:
            raise ValueError("a keepalive record requires a non-empty reason")
        payload = dict(detail or {})
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT node_ids_json, workload, released_at FROM leases WHERE id = ?",
                (lease_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            if row["released_at"]:
                raise ConflictError(f"fence {lease_id!r} is already released")
            conn.execute(
                """
                INSERT INTO fence_audit_log (
                  ts, action, actor, node_ids_json, workload, reason, forced,
                  lease_id, detail_json
                ) VALUES (?, 'edit', ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    utc_now_iso(),
                    clean_actor,
                    row["node_ids_json"],
                    row["workload"],
                    clean_reason,
                    lease_id,
                    _dump_json(payload),
                ),
            )
            self._insert_event(
                conn, "fence", lease_id, "fence.keepalive_start", clean_actor, payload
            )

    def get_pending_cutover(self, lease_id: str) -> dict[str, Any]:
        """The recorded recipe replacement on one fence, or ``{}``."""
        lease = self.get_lease(lease_id)
        if lease is None:
            raise NotFoundError(f"lease not found: {lease_id!r}")
        return dict(lease.pending_cutover)

    def set_pending_cutover(
        self,
        lease_id: str,
        cutover: Mapping[str, Any] | None,
        *,
        actor: str = "operator",
        reason: str = "",
    ) -> Lease:
        """Record (or clear, with ``None``) the replacement a fence will cut over to.

        A recipe change never restarts a serve inline: this row is the whole
        write, and ``apply_fence_cutover`` (or the next gap's stop) consumes it.
        """
        clean_actor = actor.strip()
        if not clean_actor:
            raise ValueError("a cutover requires a non-empty actor")
        payload: dict[str, Any] = {}
        if cutover is not None:
            recipe = str(cutover.get("recipe") or "").strip()
            revision = str(cutover.get("recipe_revision") or "").strip()
            cluster = str(cutover.get("cluster") or "").strip()
            apply = str(cutover.get("apply") or "next_gap").strip()
            if apply not in ("now", "next_gap"):
                raise ValueError(f"cutover apply must be now or next_gap: {apply!r}")
            spec = validate_workload(
                {
                    "kind": "sparkrun",
                    "name": recipe_ref(recipe),
                    "recipe": recipe,
                    "recipe_revision": revision,
                    "cluster": cluster,
                }
            )
            payload = {
                "recipe": spec["recipe"],
                "recipe_revision": spec["recipe_revision"],
                "cluster": spec["cluster"],
                "apply": apply,
            }
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            lease = _row_to_lease(row)
            if lease.purpose is not LeasePurpose.FENCE:
                raise ConflictError(f"lease {lease_id!r} is not a fence")
            if lease.released_at:
                raise ConflictError(f"fence {lease_id!r} is already released")
            cur = conn.execute(
                "UPDATE leases SET pending_cutover_json = ? "
                "WHERE id = ? AND released_at = ''",
                (_dump_json(payload), lease_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent cutover on fence {lease_id!r}")
            self._insert_event(
                conn,
                "fence",
                lease_id,
                "fence.cutover_pending" if payload else "fence.cutover_cleared",
                clean_actor,
                {"pending_cutover": payload, "reason": reason.strip()},
            )
            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return _row_to_lease(updated)

    def apply_fence_cutover(
        self,
        lease_id: str,
        *,
        actor: str,
        reason: str,
    ) -> Lease:
        """Rewrite a fence onto its recorded replacement in one transaction.

        The stored recipe, its approval revision, the derived name and the
        display workload all move together; the pending row is cleared and the
        before/after pair lands in the append-only fence audit log.
        """
        clean_actor = actor.strip()
        clean_reason = reason.strip()
        if not clean_actor:
            raise ValueError("a cutover requires a non-empty actor")
        if not clean_reason:
            raise ValueError("a cutover requires a non-empty reason")
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            lease = _row_to_lease(row)
            if lease.purpose is not LeasePurpose.FENCE:
                raise ConflictError(f"lease {lease_id!r} is not a fence")
            if lease.released_at:
                raise ConflictError(f"fence {lease_id!r} is already released")
            pending = dict(lease.pending_cutover)
            if not pending:
                raise ConflictError(
                    f"fence {lease_id!r} has no recorded replacement to apply"
                )
            recipe = str(pending.get("recipe") or "").strip()
            revision = str(pending.get("recipe_revision") or "").strip()
            cluster = str(pending.get("cluster") or lease.workload_spec.get("cluster") or "").strip()
            new_spec = validate_workload(
                {
                    "kind": "sparkrun",
                    "name": recipe_ref(recipe),
                    "recipe": recipe,
                    "recipe_revision": revision,
                    "cluster": cluster,
                }
            )
            if lease.workload_spec.get("port") is not None:
                new_spec["port"] = lease.workload_spec["port"]
            before = {
                "recipe": lease.workload_spec.get("recipe", ""),
                "recipe_revision": lease.workload_spec.get("recipe_revision", ""),
                "name": lease.workload_spec.get("name", ""),
                "workload": lease.workload,
            }
            after = {
                "recipe": new_spec["recipe"],
                "recipe_revision": new_spec["recipe_revision"],
                "name": new_spec["name"],
                "workload": new_spec["name"],
            }
            cur = conn.execute(
                "UPDATE leases SET workload_json = ?, workload = ?, pending_cutover_json = '' "
                "WHERE id = ? AND released_at = ''",
                (_dump_json(new_spec), new_spec["name"], lease_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent cutover on fence {lease_id!r}")
            conn.execute(
                """
                INSERT INTO fence_audit_log (
                  ts, action, actor, node_ids_json, workload, reason, forced,
                  lease_id, detail_json
                ) VALUES (?, 'edit', ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    utc_now_iso(),
                    clean_actor,
                    _dump_json(list(lease.node_ids)),
                    new_spec["name"],
                    clean_reason,
                    lease_id,
                    _dump_json({"fields": ["recipe"], "before": before, "after": after}),
                ),
            )
            self._insert_event(
                conn,
                "fence",
                lease_id,
                "fence.cutover_applied",
                clean_actor,
                {"before": before, "after": after, "reason": clean_reason},
            )
            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return _row_to_lease(updated)

    def release_lease(
        self,
        lease_id: str,
        *,
        actor: str,
        reason: str,
        forced: bool = False,
    ) -> Lease:
        clean_actor = actor.strip()
        clean_reason = reason.strip()
        if not clean_actor:
            raise ValueError("release_lease requires a non-empty actor")
        if not clean_reason:
            raise ValueError("release_lease requires a non-empty reason")

        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            lease = _row_to_lease(row)
            if lease.released_at:
                raise ConflictError(f"lease {lease_id!r} is already released")

            now = utc_now_iso()
            if lease.purpose is LeasePurpose.FENCE:
                # A gap owns the workload until it has drained and restarted it;
                # unfencing mid-lifecycle would strand the serve stopped. Idle and
                # failed schedules are cancelled in this same transaction.
                gaps = [
                    _row_to_gap(row)
                    for row in conn.execute(
                        "SELECT * FROM fence_gaps WHERE fence_lease_id = ?",
                        (lease_id,),
                    ).fetchall()
                ]
                live = [
                    gap
                    for gap in gaps
                    if gap.state
                    in (GapState.OPENING, GapState.OPEN, GapState.CLOSING)
                ]
                if live:
                    raise ConflictError(
                        f"fence {lease_id!r} has gap {live[0].id!r} in state "
                        f"{live[0].state.value}; the gap must finish its drain and "
                        "restart the protected workload before the fence can be removed"
                    )
                if not forced and fence_removal_needs_confirmation(lease, gaps):
                    raise ConflictError(
                        f"removing fence {lease_id!r} requires forced=True (--force): it "
                        "holds a shipped-recipe serve or a booked gap window"
                    )
                for gap in gaps:
                    if gap.is_cancelled:
                        continue
                    conn.execute(
                        "UPDATE fence_gaps SET cancelled_at = ?, cancel_reason = ? "
                        "WHERE id = ?",
                        (now, "unfenced", gap.id),
                    )
                    self._insert_gap_audit(
                        conn,
                        gap.id,
                        lease_id,
                        GapAuditAction.CANCELLED,
                        observed_at=now,
                        detail="unfenced",
                        actor=clean_actor,
                    )

            cur = conn.execute(
                """
                UPDATE leases
                SET released_at = ?, release_reason = ?
                WHERE id = ? AND released_at = ''
                """,
                (now, clean_reason, lease_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent release on lease {lease_id!r}")

            if lease.purpose is LeasePurpose.FENCE:
                conn.execute(
                    """
                    INSERT INTO fence_audit_log (
                      ts, action, actor, node_ids_json, workload, reason, forced, lease_id
                    ) VALUES (?, 'unfence', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        clean_actor,
                        _dump_json(list(lease.node_ids)),
                        lease.workload,
                        clean_reason,
                        1 if forced else 0,
                        lease_id,
                    ),
                )
                self._insert_event(
                    conn,
                    "fence",
                    lease_id,
                    "fence.removed",
                    clean_actor,
                    {
                        "node_ids": list(lease.node_ids),
                        "workload": lease.workload,
                        "reason": clean_reason,
                        "forced": forced,
                    },
                )
            else:
                self._insert_event(
                    conn,
                    "lease",
                    lease_id,
                    "lease.released",
                    clean_actor,
                    {"node_ids": list(lease.node_ids), "reason": clean_reason},
                )

            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            return _row_to_lease(updated)

    def expire_leases(self, *, now: float | None = None, actor: str = "system") -> list[Lease]:
        """Release all expired non-permanent leases; permanent fences never expire."""
        check_now = time.time() if now is None else float(now)
        ts = utc_now_iso()
        expired: list[Lease] = []
        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM leases
                WHERE released_at = '' AND permanent = 0 AND expires_at <= ?
                ORDER BY acquired_at ASC, id ASC
                """,
                (check_now,),
            ).fetchall()
            for row in rows:
                lease_id = row["id"]
                conn.execute(
                    """
                    UPDATE leases
                    SET released_at = ?, release_reason = 'expired'
                    WHERE id = ? AND released_at = ''
                    """,
                    (ts, lease_id),
                )
                updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
                lease = _row_to_lease(updated)
                expired.append(lease)
                self._insert_event(
                    conn,
                    "lease",
                    lease_id,
                    "lease.expired",
                    actor,
                    {"node_ids": list(lease.node_ids)},
                )
        return expired

    def create_reservation(
        self,
        *,
        holder: str,
        reason: str,
        expires_at: float,
        node_ids: list[str] | tuple[str, ...] = (),
        tp: int = 1,
        node_cost: int = 1,
        count: int = 1,
        memory_risky: bool = False,
        window_name: str = "",
        purpose: LeasePurpose | str = LeasePurpose.MANUAL,
        item_id: str | None = None,
        holder_item_id: str | None = None,
        reservation_id: str | None = None,
        now: float | None = None,
        actor: str | None = None,
        origin: str = "agent",
        fence: bool = False,
        workload: str = "",
        workload_spec: Mapping[str, Any] | None = None,
    ) -> Reservation:
        """Insert a pending reservation; it holds nothing until a lease is attached."""
        clean_holder = holder.strip()
        if not clean_holder:
            raise ValueError("reservation holder must be non-empty")
        clean_origin = origin.strip()
        if clean_origin not in ORIGINS:
            raise ValueError(f"reservation origin must be one of {sorted(ORIGINS)}")
        purpose_enum = LeasePurpose(purpose)
        if purpose_enum is LeasePurpose.FENCE:
            raise ValueError("a fence cannot be a reservation; use fence()")
        check_now = time.time() if now is None else float(now)
        # A fence request is permanent, so it has no TTL to compare against.
        if not fence and float(expires_at) <= check_now:
            raise ValueError("reservation expires_at must be in the future")
        if fence and (purpose_enum is not LeasePurpose.MANUAL or not workload.strip()):
            raise ValueError("a fence request needs a workload and purpose=manual")
        ordered_nodes = tuple(dict.fromkeys(node_ids))
        if len(ordered_nodes) != len(node_ids):
            raise ValueError("reservation node_ids must not contain duplicates")
        if fence and not ordered_nodes:
            raise ValueError("a fence request must name its nodes")
        if ordered_nodes:
            if count != 1:
                raise ValueError("an explicit node set is one reservation unit (count=1)")
            node_cost = len(ordered_nodes)
        if int(node_cost) < 1 or int(count) < 1 or int(tp) < 1:
            raise ValueError("reservation node_cost, count and tp must be >= 1")

        resolved_id = reservation_id.strip() if reservation_id is not None else _new_id("res")
        requested_at = utc_now_iso()
        event_actor = (actor or clean_holder).strip()
        with self.transaction() as conn:
            for nid in ordered_nodes:
                if conn.execute("SELECT 1 FROM nodes WHERE node_id = ?", (nid,)).fetchone() is None:
                    raise NotFoundError(f"cannot reserve unknown node: {nid!r}")
            if item_id is not None:
                if conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
                    raise NotFoundError(f"cannot attach reservation to unknown item: {item_id!r}")
            if holder_item_id is not None:
                if conn.execute(
                    "SELECT 1 FROM items WHERE id = ?", (holder_item_id,)
                ).fetchone() is None:
                    raise NotFoundError(
                        f"cannot hold reservation for unknown item: {holder_item_id!r}"
                    )
            try:
                conn.execute(
                    """
                    INSERT INTO reservations (
                      id, holder, reason, node_ids_json, tp, node_cost, count,
                      memory_risky, window_name, purpose, item_id, holder_item_id,
                      lease_ids_json, requested_at, expires_at, released_at,
                      release_reason, actor, origin, fence, workload, workload_json,
                      blocked_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, '', '', ?, ?, ?, ?, ?, '')
                    """,
                    (
                        resolved_id,
                        clean_holder,
                        reason,
                        _dump_json(list(ordered_nodes)),
                        int(tp),
                        int(node_cost),
                        int(count),
                        1 if memory_risky else 0,
                        window_name,
                        purpose_enum.value,
                        item_id,
                        holder_item_id,
                        requested_at,
                        float(expires_at),
                        event_actor,
                        clean_origin,
                        1 if fence else 0,
                        workload,
                        _dump_json(
                            validate_workload(workload_spec) if workload_spec else {}
                        ),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot create reservation {resolved_id!r}: {exc}") from exc
            self._insert_event(
                conn,
                "reservation",
                resolved_id,
                "reservation.created",
                event_actor,
                {
                    "holder": clean_holder,
                    "node_ids": list(ordered_nodes),
                    "node_count": len(ordered_nodes) if ordered_nodes else int(node_cost) * int(count),
                    "expires_at": float(expires_at),
                    "origin": clean_origin,
                    "fence": bool(fence),
                },
            )
            row = conn.execute("SELECT * FROM reservations WHERE id = ?", (resolved_id,)).fetchone()
            created = _row_to_reservation(row)

        if not fence:
            from .active_time import ActiveClock

            ActiveClock(self).seed_ttl(
                "reservation",
                created.id,
                now=check_now,
                budget_s=float(expires_at) - check_now,
                eligible=False,
                reason="awaiting_capacity",
            )
        return created

    def get_reservation(self, reservation_id: str) -> Reservation | None:
        row = self._conn().execute(
            "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
        ).fetchone()
        return None if row is None else _row_to_reservation(row)

    def set_reservation_expiry(self, reservation_id: str, expires_at: float) -> None:
        """Rebase an unreleased reservation's wall expiry from its active-time clock."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE reservations SET expires_at = ? WHERE id = ? AND released_at = ''",
                (float(expires_at), reservation_id),
            )

    def list_reservations(
        self, *, include_released: bool = False
    ) -> list[Reservation]:
        where = "" if include_released else "WHERE released_at = ''"
        rows = self._conn().execute(
            f"SELECT * FROM reservations {where} ORDER BY requested_at ASC, id ASC"
        ).fetchall()
        return [_row_to_reservation(r) for r in rows]

    def attach_reservation_lease(
        self, reservation_id: str, lease_id: str, *, actor: str = "reservation"
    ) -> Reservation:
        """Append a lease that now holds part of the reservation's nodes."""
        clean_actor = actor.strip()
        if not clean_actor:
            raise ValueError("attach_reservation_lease requires a non-empty actor")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"reservation not found: {reservation_id!r}")
            reservation = _row_to_reservation(row)
            if reservation.released_at:
                raise ConflictError(f"reservation {reservation_id!r} is already released")
            lease_row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
            if lease_row is None:
                raise NotFoundError(f"lease not found: {lease_id!r}")
            lease_ids = list(reservation.lease_ids)
            if lease_id not in lease_ids:
                lease_ids.append(lease_id)
            conn.execute(
                "UPDATE reservations SET lease_ids_json = ? WHERE id = ? AND released_at = ''",
                (_dump_json(lease_ids), reservation_id),
            )
            self._insert_event(
                conn,
                "reservation",
                reservation_id,
                "reservation.leased",
                clean_actor,
                {"lease_id": lease_id, "node_ids": list(_row_to_lease(lease_row).node_ids)},
            )
            updated = conn.execute(
                "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            return _row_to_reservation(updated)

    def set_reservation_blocked_reason(self, reservation_id: str, reason: str) -> None:
        """Record why a pending reservation cannot take its full node set yet."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE reservations SET blocked_reason = ? "
                "WHERE id = ? AND released_at = '' AND blocked_reason != ?",
                (reason, reservation_id, reason),
            )

    def release_reservation(
        self, reservation_id: str, *, actor: str, reason: str
    ) -> Reservation:
        """Close a reservation (fulfilled, cancelled or expired); its leases are untouched."""
        clean_actor = actor.strip()
        clean_reason = reason.strip()
        if not clean_actor:
            raise ValueError("release_reservation requires a non-empty actor")
        if not clean_reason:
            raise ValueError("release_reservation requires a non-empty reason")
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"reservation not found: {reservation_id!r}")
            if row["released_at"]:
                raise ConflictError(f"reservation {reservation_id!r} is already released")
            cur = conn.execute(
                """
                UPDATE reservations
                SET released_at = ?, release_reason = ?
                WHERE id = ? AND released_at = ''
                """,
                (utc_now_iso(), clean_reason, reservation_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"concurrent release on reservation {reservation_id!r}")
            self._insert_event(
                conn,
                "reservation",
                reservation_id,
                "reservation.released",
                clean_actor,
                {"reason": clean_reason},
            )
            updated = conn.execute(
                "SELECT * FROM reservations WHERE id = ?", (reservation_id,)
            ).fetchone()
            return _row_to_reservation(updated)

    def list_fence_audit_log(self) -> list[FenceAuditEntry]:
        rows = self._conn().execute(
            "SELECT * FROM fence_audit_log ORDER BY id ASC"
        ).fetchall()
        return [_row_to_fence_audit(r) for r in rows]

    # ------------------------------------------------------------------
    # Fence gaps: booked windows that lift one fence
    # ------------------------------------------------------------------

    def _lifted_fence_ids(
        self, at: float, *, conn: sqlite3.Connection | None = None
    ) -> set[str]:
        """Fences whose open gap covers ``at`` (cancelled and non-open never lift)."""
        c = self._conn() if conn is None else conn
        rows = c.execute(
            "SELECT * FROM fence_gaps WHERE cancelled_at = '' AND state = 'open'"
        ).fetchall()
        return {
            gap.fence_lease_id
            for gap in (_row_to_gap(row) for row in rows)
            if gap_lifts(gap, at)
        }

    def _blocked_holds(
        self, at: float, *, conn: sqlite3.Connection | None = None
    ) -> dict[str, Lease]:
        """Every node a placement may not take at ``at``, mapped to its holding lease.

        Fail closed: any unreleased lease holds its nodes (live, fenced, or
        expired-unreaped) until explicitly released or reaped -- except a fence
        whose gap is open at ``at``, which steps aside for the window.
        """
        c = self._conn() if conn is None else conn
        lifted = self._lifted_fence_ids(at, conn=c)
        holds: dict[str, Lease] = {}
        rows = c.execute("SELECT * FROM leases WHERE released_at = ''").fetchall()
        for row in rows:
            lease = _row_to_lease(row)
            if lease.purpose is LeasePurpose.FENCE and lease.id in lifted:
                continue
            for node_id in lease.node_ids:
                holds[node_id] = lease
        return holds

    def held_node_ids(self, at: float) -> set[str]:
        """Nodes no lease releases at ``at``; the one placement-blocking check."""
        return set(self._blocked_holds(at))

    def _record_gap_loans(
        self,
        conn: sqlite3.Connection,
        *,
        lease_id: str,
        node_ids: tuple[str, ...],
        at: float,
        observed_at: str,
        actor: str,
    ) -> None:
        """Write one loan row per open gap whose fence lent this lease its nodes."""
        requested = set(node_ids)
        rows = conn.execute(
            "SELECT * FROM fence_gaps WHERE cancelled_at = '' AND state = 'open'"
        ).fetchall()
        for row in rows:
            gap = _row_to_gap(row)
            if not gap_lifts(gap, at):
                continue
            fence_row = conn.execute(
                "SELECT * FROM leases WHERE id = ?", (gap.fence_lease_id,)
            ).fetchone()
            if fence_row is None:
                continue
            loaned = requested.intersection(_row_to_lease(fence_row).node_ids)
            if not loaned:
                continue
            window = window_at(gap, at)
            self._insert_gap_audit(
                conn,
                gap.id,
                gap.fence_lease_id,
                GapAuditAction.LOAN,
                scheduled_start=None if window is None else window[0],
                scheduled_end=None if window is None else window[1],
                observed_at=observed_at,
                detail=f"lease {lease_id}",
                actor=actor,
                lease_id=lease_id,
                node_ids=tuple(sorted(loaned)),
            )

    def fence_blockers(self, at: float) -> list[Lease]:
        """Fences still protecting their nodes at ``at`` (their gaps are not open)."""
        lifted = self._lifted_fence_ids(at)
        return [
            lease
            for lease in self.list_leases(include_released=False)
            if lease.purpose is LeasePurpose.FENCE and lease.id not in lifted
        ]

    def create_gap(
        self,
        *,
        fence_lease_id: str,
        start_at: float,
        end_at: float,
        reason: str,
        creator: str,
        weekdays: tuple[int, ...] | list[int] = (),
        recur_start: str = "",
        recur_end: str = "",
        timezone: str = "",
        recur_until: float | None = None,
        gap_id: str | None = None,
    ) -> Gap:
        """Book a window on a fence; refuses without a valid, recorded workload."""
        fence_row = self._conn().execute(
            "SELECT * FROM leases WHERE id = ?", (fence_lease_id,)
        ).fetchone()
        fence = None if fence_row is None else _row_to_lease(fence_row)
        fields = validate_gap(
            {
                "start_at": start_at,
                "end_at": end_at,
                "weekdays": list(weekdays),
                "recur_start": recur_start,
                "recur_end": recur_end,
                "timezone": timezone,
                "recur_until": recur_until,
                "reason": reason,
                "creator": creator,
            },
            fence=fence,
            workload_spec=None if fence is None else fence.workload_spec,
        )
        # Two windows must never run at once. One in flight blocks; so does an
        # uncancelled schedule with a future window. A finished (idle) or
        # cancelled gap is history and does not block the next booking.
        booked_at = time.time()
        blocking = [
            gap
            for gap in self.list_gaps(fence_lease_id=fence_lease_id)
            if gap.state in (GapState.OPENING, GapState.OPEN, GapState.CLOSING)
            or (not gap.is_cancelled and gap_has_future_window(gap, booked_at))
        ]
        if blocking:
            first = blocking[0]
            raise ConflictError(
                f"fence {fence_lease_id!r} still has gap {first.id!r} in state "
                f"{first.state.value} or with a future window; wait for it to "
                "finish or cancel it before booking another"
            )
        resolved_id = gap_id.strip() if gap_id is not None else _new_id("gap")
        created_at = utc_now_iso()
        with self.transaction() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO fence_gaps (
                      id, fence_lease_id, start_at, end_at, weekdays_json,
                      recur_start, recur_end, timezone, recur_until, reason,
                      creator, created_at, cancelled_at, cancel_reason, state,
                      window_start_at, window_end_at, window_opened_at,
                      window_closed_at, last_error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', 'idle',
                              NULL, NULL, '', '', '')
                    """,
                    (
                        resolved_id,
                        fence_lease_id,
                        fields["start_at"],
                        fields["end_at"],
                        _dump_json(list(fields["weekdays"])),
                        fields["recur_start"],
                        fields["recur_end"],
                        fields["timezone"],
                        fields["recur_until"],
                        fields["reason"],
                        fields["creator"],
                        created_at,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"cannot create gap {resolved_id!r} on fence {fence_lease_id!r}: {exc}"
                ) from exc
            self._insert_gap_audit(
                conn,
                resolved_id,
                fence_lease_id,
                GapAuditAction.CREATED,
                actor=fields["creator"],
                detail=fields["reason"],
            )
            row = conn.execute("SELECT * FROM fence_gaps WHERE id = ?", (resolved_id,)).fetchone()
            return _row_to_gap(row)

    def get_gap(self, gap_id: str) -> Gap | None:
        row = self._conn().execute("SELECT * FROM fence_gaps WHERE id = ?", (gap_id,)).fetchone()
        return None if row is None else _row_to_gap(row)

    def list_gaps(
        self, *, fence_lease_id: str | None = None, include_cancelled: bool = True
    ) -> list[Gap]:
        clauses: list[str] = []
        params: list[Any] = []
        if fence_lease_id is not None:
            clauses.append("fence_lease_id = ?")
            params.append(fence_lease_id)
        if not include_cancelled:
            clauses.append("cancelled_at = ''")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn().execute(
            f"SELECT * FROM fence_gaps {where} ORDER BY created_at ASC, id ASC",
            params,
        ).fetchall()
        return [_row_to_gap(r) for r in rows]

    def cancel_gap(self, gap_id: str, *, actor: str = "", reason: str = "") -> Gap:
        """Mark a gap cancelled; the sweep closes an open window on its next tick."""
        ts = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM fence_gaps WHERE id = ?", (gap_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"gap not found: {gap_id!r}")
            gap = _row_to_gap(row)
            if gap.is_cancelled:
                return gap
            conn.execute(
                "UPDATE fence_gaps SET cancelled_at = ?, cancel_reason = ? WHERE id = ?",
                (ts, reason.strip(), gap_id),
            )
            self._insert_gap_audit(
                conn,
                gap_id,
                gap.fence_lease_id,
                GapAuditAction.CANCELLED,
                observed_at=ts,
                detail=reason.strip(),
                actor=actor.strip() or gap.creator,
            )
            updated = conn.execute(
                "SELECT * FROM fence_gaps WHERE id = ?", (gap_id,)
            ).fetchone()
            return _row_to_gap(updated)

    def set_gap_state(
        self,
        gap_id: str,
        state: GapState | str,
        *,
        window_start_at: float | None = None,
        window_end_at: float | None = None,
        window_opened_at: str | None = None,
        window_closed_at: str | None = None,
        last_error: str | None = None,
        start_attempts: int | None = None,
        last_retryable: bool | None = None,
        last_attempt_at: float | None = None,
    ) -> Gap:
        """Move a gap along its lifecycle and record the window it is acting on."""
        state_enum = GapState(state)
        assignments = ["state = ?"]
        params: list[Any] = [state_enum.value]
        for column, value in (
            ("window_start_at", window_start_at),
            ("window_end_at", window_end_at),
            ("window_opened_at", window_opened_at),
            ("window_closed_at", window_closed_at),
            ("last_error", last_error),
            ("start_attempts", start_attempts),
            ("last_retryable", None if last_retryable is None else int(last_retryable)),
            ("last_attempt_at", last_attempt_at),
        ):
            if value is not None:
                assignments.append(f"{column} = ?")
                params.append(value)
        params.append(gap_id)
        with self.transaction() as conn:
            cur = conn.execute(
                f"UPDATE fence_gaps SET {', '.join(assignments)} WHERE id = ?", params
            )
            if cur.rowcount != 1:
                raise NotFoundError(f"gap not found: {gap_id!r}")
            row = conn.execute("SELECT * FROM fence_gaps WHERE id = ?", (gap_id,)).fetchone()
            return _row_to_gap(row)

    def _insert_gap_audit(
        self,
        conn: sqlite3.Connection,
        gap_id: str,
        fence_lease_id: str,
        action: GapAuditAction,
        *,
        scheduled_start: float | None = None,
        scheduled_end: float | None = None,
        observed_at: str = "",
        detail: str = "",
        actor: str = "",
        lease_id: str = "",
        node_ids: tuple[str, ...] | list[str] = (),
    ) -> None:
        # The partial unique index makes a retried sweep step a no-op.
        conn.execute(
            """
            INSERT OR IGNORE INTO fence_gap_audit (
              ts, gap_id, fence_lease_id, action, scheduled_start, scheduled_end,
              observed_at, detail, actor, lease_id, node_ids_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                gap_id,
                fence_lease_id,
                action.value,
                scheduled_start,
                scheduled_end,
                observed_at,
                detail,
                actor,
                lease_id,
                _dump_json(list(node_ids)),
            ),
        )

    def append_gap_audit(
        self,
        gap_id: str,
        action: GapAuditAction | str,
        *,
        scheduled_start: float | None = None,
        scheduled_end: float | None = None,
        observed_at: str = "",
        detail: str = "",
        actor: str = "",
        lease_id: str = "",
        node_ids: tuple[str, ...] | list[str] = (),
    ) -> GapAuditEntry:
        """Append one gap lifecycle or loan record, idempotent per window step."""
        action_enum = GapAuditAction(action)
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM fence_gaps WHERE id = ?", (gap_id,)
            ).fetchone()
            if row is None:
                raise NotFoundError(f"gap not found: {gap_id!r}")
            gap = _row_to_gap(row)
            self._insert_gap_audit(
                conn,
                gap_id,
                gap.fence_lease_id,
                action_enum,
                scheduled_start=scheduled_start,
                scheduled_end=scheduled_end,
                observed_at=observed_at,
                detail=detail,
                actor=actor,
                lease_id=lease_id,
                node_ids=node_ids,
            )
            audit_row = conn.execute(
                """
                SELECT * FROM fence_gap_audit
                WHERE gap_id = ? AND action = ? AND scheduled_start IS ?
                ORDER BY id DESC LIMIT 1
                """,
                (gap_id, action_enum.value, scheduled_start),
            ).fetchone()
            return _row_to_gap_audit(audit_row)

    def list_gap_audit_log(self, *, gap_id: str | None = None) -> list[GapAuditEntry]:
        if gap_id is None:
            rows = self._conn().execute(
                "SELECT * FROM fence_gap_audit ORDER BY id ASC"
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT * FROM fence_gap_audit WHERE gap_id = ? ORDER BY id ASC",
                (gap_id,),
            ).fetchall()
        return [_row_to_gap_audit(r) for r in rows]


    # ------------------------------------------------------------------
    # Stage Runs
    # ------------------------------------------------------------------

    def new_run_id(self) -> str:
        """Return a fresh stage-run id without inserting (for pre-computed paths)."""
        return _new_id("run")

    def create_stage_run(
        self,
        *,
        item_id: str,
        stage: Stage | str,
        attempt: int,
        runner_kind: RunnerKind | str,
        status: str = "running",
        run_id: str | None = None,
        log_path: str = "",
        run_kind: str = "stage",
        actor: str = "system",
    ) -> StageRun:
        stage_enum = Stage(stage)
        runner_enum = RunnerKind(runner_kind)
        if attempt < 1:
            raise ValueError("attempt must be >= 1")
        resolved_id = run_id.strip() if run_id is not None else _new_id("run")
        clean_run_kind = str(run_kind).strip()
        if clean_run_kind not in {"stage", "triage", "watch"}:
            raise ValueError("run_kind must be 'stage', 'triage', or 'watch'")
        now = utc_now_iso()

        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
                raise NotFoundError(f"cannot create stage run for unknown item: {item_id!r}")
            base_id = resolved_id
            existing = conn.execute(
                "SELECT item_id, finished_at FROM stage_runs WHERE id = ?",
                (resolved_id,),
            ).fetchone()
            if existing is not None:
                # A finished run's id is deterministic for replayable turns
                # (resolver iterations, for example).  A re-dispatched turn
                # reuses its id, so give the replay a fresh suffix instead of
                # failing on the primary key.
                if existing["item_id"] != item_id or not existing["finished_at"]:
                    raise ConflictError(
                        f"cannot create stage_run {resolved_id!r}: "
                        "UNIQUE constraint failed: stage_runs.id"
                    )
                serial = 2
                while conn.execute(
                    "SELECT 1 FROM stage_runs WHERE id = ?",
                    (f"{base_id}-{serial}",),
                ).fetchone() is not None:
                    serial += 1
                resolved_id = f"{base_id}-{serial}"
            try:
                conn.execute(
                    """
                    INSERT INTO stage_runs (
                      id, item_id, stage, attempt, runner_kind, run_kind, status,
                      started_at, finished_at, cost_usd, tokens_in, tokens_out,
                      output_json, log_path, error_class, error_detail
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', 0.0, 0, 0, '{}', ?, '', '')
                    """,
                    (
                        resolved_id,
                        item_id,
                        stage_enum.value,
                        attempt,
                        runner_enum.value,
                        clean_run_kind,
                        status,
                        now,
                        log_path,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot create stage_run {resolved_id!r}: {exc}") from exc

            self._insert_event(
                conn,
                "stage_run",
                resolved_id,
                "stage_run.started",
                actor,
                {
                    "item_id": item_id,
                    "stage": stage_enum.value,
                    "attempt": attempt,
                    "runner_kind": runner_enum.value,
                    "run_kind": clean_run_kind,
                },
            )
            if clean_run_kind == "stage":
                # Dispatching the stage supersedes its factory-handled
                # escalation; an owner boundary gate is never voided here.
                self.void_stage_technical_gates(
                    item_id,
                    stage_enum,
                    reason=f"superseded by dispatch of {stage_enum.value}",
                    actor=actor,
                )
            row = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (resolved_id,)).fetchone()
            return _row_to_stage_run(row)

    def finish_stage_run(
        self,
        run_id: str,
        *,
        status: str,
        cost_usd: float = 0.0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        model: str = "",
        provider: str = "",
        output: dict[str, Any] | None = None,
        log_path: str | None = None,
        error_class: str = "",
        error_detail: str = "",
        actor: str = "system",
    ) -> StageRun:
        if cost_usd < 0.0 or tokens_in < 0 or tokens_out < 0:
            raise ValueError("cost_usd, tokens_in, and tokens_out must be >= 0")
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"stage_run not found: {run_id!r}")
            if str(row["finished_at"] or ""):
                if (
                    str(row["status"]) == str(status)
                    and str(row["error_class"] or "") == str(error_class or "")
                ):
                    return _row_to_stage_run(row)
                raise ConflictError(
                    f"stage_run {run_id!r} is already finished as {row['status']!r} "
                    f"at {row['finished_at']}; refusing to overwrite it with {status!r}"
                )
            resolved_log = row["log_path"] if log_path is None else log_path
            conn.execute(
                """
                UPDATE stage_runs
                SET status = ?, finished_at = ?, cost_usd = ?, tokens_in = ?, tokens_out = ?,
                    model = ?, provider = ?,
                    output_json = ?, log_path = ?, error_class = ?, error_detail = ?
                WHERE id = ?
                """,
                (
                    status,
                    now,
                    float(cost_usd),
                    int(tokens_in),
                    int(tokens_out),
                    str(model or ""),
                    str(provider or ""),
                    _dump_json(output or {}),
                    resolved_log,
                    error_class,
                    error_detail,
                    run_id,
                ),
            )
            self._insert_event(
                conn,
                "stage_run",
                run_id,
                "stage_run.finished",
                actor,
                {
                    "item_id": row["item_id"],
                    "status": status,
                    "cost_usd": float(cost_usd),
                    "error_class": error_class,
                },
            )
            updated = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            return _row_to_stage_run(updated)

    def reclassify_stage_run(
        self,
        run_id: str,
        *,
        expected_status: str,
        status: str,
        output: dict[str, Any] | None = None,
        log_path: str | None = None,
        error_class: str = "",
        error_detail: str = "",
        actor: str = "system",
        reason: str = "",
    ) -> StageRun:
        """Explicit audited correction of a finished run's verdict (not completion)."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"stage_run not found: {run_id!r}")
            if not str(row["finished_at"] or ""):
                raise ConflictError(f"stage_run {run_id!r} is still open")
            if str(row["status"]) != expected_status:
                raise ConflictError(
                    f"stage_run {run_id!r} is {row['status']!r}, expected {expected_status!r}"
                )
            resolved_log = row["log_path"] if log_path is None else log_path
            resolved_output = row["output_json"] if output is None else _dump_json(output)
            conn.execute(
                """
                UPDATE stage_runs
                SET status = ?, output_json = ?, log_path = ?, error_class = ?, error_detail = ?
                WHERE id = ? AND status = ?
                """,
                (status, resolved_output, resolved_log, error_class, error_detail, run_id, expected_status),
            )
            self._insert_event(
                conn,
                "stage_run",
                run_id,
                "stage_run.reclassified",
                actor,
                {
                    "item_id": row["item_id"],
                    "prior_status": expected_status,
                    "prior_error_class": str(row["error_class"] or ""),
                    "prior_error_detail": str(row["error_detail"] or ""),
                    "status": status,
                    "error_class": error_class,
                    "reason": reason,
                },
            )
            updated = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            return _row_to_stage_run(updated)

    def set_stage_run_finalizing(
        self, run_id: str, active: bool, *, actor: str = "system"
    ) -> StageRun | None:
        """Publish deliberate teardown (``active``) or the next boot on an open run."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"stage_run not found: {run_id!r}")
            if str(row["finished_at"] or ""):
                return _row_to_stage_run(row)
            current = str(row["finalizing_at"] or "")
            if active:
                if not current:
                    now = utc_now_iso()
                    conn.execute(
                        "UPDATE stage_runs SET finalizing_at = ? "
                        "WHERE id = ? AND finished_at = ''",
                        (now, run_id),
                    )
                    self._insert_event(
                        conn,
                        "stage_run",
                        run_id,
                        "stage_run.finalizing",
                        actor,
                        {"item_id": row["item_id"], "finalizing_at": now},
                    )
            elif current:
                conn.execute(
                    "UPDATE stage_runs SET finalizing_at = '' "
                    "WHERE id = ? AND finished_at = ''",
                    (run_id,),
                )
                self._insert_event(
                    conn,
                    "stage_run",
                    run_id,
                    "stage_run.booting",
                    actor,
                    {"item_id": row["item_id"]},
                )
            updated = conn.execute(
                "SELECT * FROM stage_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return _row_to_stage_run(updated)

    def get_stage_run(self, run_id: str) -> StageRun | None:
        row = self._conn().execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
        return None if row is None else _row_to_stage_run(row)

    def set_stage_run_attribution(
        self, run_id: str, *, model: str, provider: str
    ) -> StageRun | None:
        """Fill model/provider on a recorded run's empty columns; never overwrite."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"stage_run not found: {run_id!r}")
            conn.execute(
                """
                UPDATE stage_runs
                SET model = CASE WHEN model = '' THEN ? ELSE model END,
                    provider = CASE WHEN provider = '' THEN ? ELSE provider END
                WHERE id = ?
                """,
                (str(model or ""), str(provider or ""), run_id),
            )
            updated = conn.execute("SELECT * FROM stage_runs WHERE id = ?", (run_id,)).fetchone()
            return _row_to_stage_run(updated)

    def list_stage_runs(
        self,
        *,
        item_id: str | None = None,
        stage: Stage | str | None = None,
        status: str | Iterable[str] | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[StageRun]:
        clauses: list[str] = []
        params: list[Any] = []
        if item_id is not None:
            clauses.append("item_id = ?")
            params.append(item_id)
        if stage is not None:
            clauses.append("stage = ?")
            params.append(Stage(stage).value)
        if status is not None:
            statuses = (status,) if isinstance(status, str) else tuple(status)
            clauses.append(f"status IN ({', '.join('?' for _ in statuses)})")
            params.extend(statuses)
        # ISO-8601 UTC strings compare lexicographically; half-open [since, until).
        if since is not None:
            clauses.append("started_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("started_at < ?")
            params.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM stage_runs {where} ORDER BY started_at ASC, id ASC"
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_stage_run(r) for r in rows]

    def latest_stage_run_id(self, item_id: str) -> str:
        """The item's newest ``run_kind='stage'`` run id, finished or not."""
        row = self._conn().execute(
            "SELECT id FROM stage_runs WHERE item_id = ? AND run_kind = 'stage' "
            "ORDER BY started_at DESC, id DESC LIMIT 1",
            (item_id,),
        ).fetchone()
        return str(row["id"]) if row is not None else ""

    def stage_run_is_current(self, item_id: str, run_id: str) -> bool:
        """True while ``run_id`` still owns a running item (no newer dispatch)."""
        item = self.get_item(item_id)
        return (
            item is not None
            and item.status is ItemStatus.RUNNING
            and self.latest_stage_run_id(item_id) == parent_run_id(run_id)
        )

    # ------------------------------------------------------------------
    # Spend rollups (derived from stage_runs and approved owner gates)
    # ------------------------------------------------------------------

    def earliest_stage_run_start(self) -> str:
        """The oldest recorded run start, or ``''`` when the ledger is empty."""
        row = self._conn().execute("SELECT MIN(started_at) FROM stage_runs").fetchone()
        return str(row[0]) if row is not None and row[0] else ""

    def list_spend_rollups(
        self,
        bucket: str,
        *,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        """Rollup rows for one bucket size, half-open ``[since, until)`` by start."""
        clauses = ["bucket = ?"]
        params: list[Any] = [bucket]
        if since is not None:
            clauses.append("bucket_start >= ?")
            params.append(since)
        if until is not None:
            clauses.append("bucket_start < ?")
            params.append(until)
        rows = self._conn().execute(
            "SELECT * FROM spend_rollups WHERE "
            + " AND ".join(clauses)
            + " ORDER BY bucket_start ASC",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def latest_spend_rollup_start(self, bucket: str) -> str:
        """The newest rolled-up start for one bucket size, or ``''``."""
        row = self._conn().execute(
            "SELECT MAX(bucket_start) FROM spend_rollups WHERE bucket = ?", (bucket,)
        ).fetchone()
        return str(row[0]) if row is not None and row[0] else ""

    def approved_gates_resolved(self, since: str, until: str) -> list[Gate]:
        """Approved gates resolved inside half-open ``[since, until)``."""
        rows = self._conn().execute(
            "SELECT * FROM gates WHERE status = 'approved' "
            "AND resolved_at >= ? AND resolved_at < ? ORDER BY resolved_at ASC",
            (since, until),
        ).fetchall()
        return [_row_to_gate(row) for row in rows]

    def save_spend_rollups(self, rows: list[Mapping[str, Any]]) -> int:
        """Upsert absolute bucket values; a retried or racing pass converges."""
        now = utc_now_iso()
        with self.transaction() as conn:
            for row in rows:
                conn.execute(
                    """
                    INSERT INTO spend_rollups (
                        bucket, bucket_start, spend_usd, reserved_usd,
                        turn_count, item_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bucket, bucket_start) DO UPDATE SET
                        spend_usd = excluded.spend_usd,
                        reserved_usd = excluded.reserved_usd,
                        turn_count = excluded.turn_count,
                        item_count = excluded.item_count,
                        updated_at = excluded.updated_at
                    """,
                    (
                        str(row["bucket"]),
                        str(row["bucket_start"]),
                        float(row["spend_usd"]),
                        float(row["reserved_usd"]),
                        int(row["turn_count"]),
                        int(row["item_count"]),
                        now,
                    ),
                )
        return len(rows)

    # ------------------------------------------------------------------
    # Reclaims (pins a shipped re-pin superseded)
    # ------------------------------------------------------------------

    def create_reclaim(
        self,
        *,
        item_id: str,
        gate_id: str,
        recipe_path: str,
        kind: str,
        old_value: str,
        old_ref: str,
        new_value: str,
        ship_at: str | None = None,
        actor: str = "inclusion",
    ) -> Reclaim:
        """Idempotent per (item, gate, old value): re-shipping the same pin adds nothing."""
        now = utc_now_iso()
        with self.transaction() as c:
            existing = c.execute(
                "SELECT * FROM reclaims WHERE item_id = ? AND gate_id = ? AND old_value = ?",
                (item_id, gate_id, old_value),
            ).fetchone()
            if existing is not None:
                return _row_to_reclaim(existing)
            resolved = _new_id("reclaim")
            try:
                c.execute(
                    """
                    INSERT INTO reclaims (
                      id, item_id, gate_id, recipe_path, kind, old_value, old_ref,
                      new_value, ship_at, reclaim_state, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                    """,
                    (
                        resolved,
                        item_id,
                        gate_id,
                        recipe_path,
                        kind,
                        old_value,
                        old_ref,
                        new_value,
                        ship_at or now,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot create reclaim {resolved!r}: {exc}") from exc
            row = c.execute("SELECT * FROM reclaims WHERE id = ?", (resolved,)).fetchone()
            self._insert_event(
                c,
                "reclaim",
                resolved,
                "reclaim.pending",
                actor,
                {"item_id": item_id, "kind": kind, "old_ref": old_ref},
            )
            return _row_to_reclaim(row)

    def list_reclaims(self, *, state: str | None = None) -> list[Reclaim]:
        if state is None:
            rows = self._conn().execute(
                "SELECT * FROM reclaims ORDER BY ship_at ASC, id ASC"
            ).fetchall()
        else:
            rows = self._conn().execute(
                "SELECT * FROM reclaims WHERE reclaim_state = ? ORDER BY ship_at ASC, id ASC",
                (state,),
            ).fetchall()
        return [_row_to_reclaim(r) for r in rows]

    def get_reclaim(self, reclaim_id: str) -> Reclaim | None:
        row = self._conn().execute(
            "SELECT * FROM reclaims WHERE id = ?", (reclaim_id,)
        ).fetchone()
        return _row_to_reclaim(row) if row is not None else None

    def mark_reclaim_reclaimed(
        self,
        reclaim_id: str,
        *,
        node_id: str,
        freed_bytes: int,
        command: str,
        actor: str = "reclaim-sweep",
    ) -> Reclaim:
        """Written before the deletion, so a crashed delete is visible as reclaimed-with-work."""
        now = utc_now_iso()
        with self.transaction() as c:
            cur = c.execute(
                "UPDATE reclaims SET reclaim_state = 'reclaimed', node_id = ?, "
                "freed_bytes = ?, command = ?, error = '', updated_at = ? WHERE id = ?",
                (node_id, max(0, int(freed_bytes)), command, now, reclaim_id),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"reclaim {reclaim_id!r} not found")
            self._insert_event(
                c,
                "reclaim",
                reclaim_id,
                "reclaim.reclaimed",
                actor,
                {"node_id": node_id, "freed_bytes": int(freed_bytes), "command": command},
            )
            row = c.execute("SELECT * FROM reclaims WHERE id = ?", (reclaim_id,)).fetchone()
            return _row_to_reclaim(row)

    def mark_reclaim_failed(
        self, reclaim_id: str, *, error: str, actor: str = "reclaim-sweep"
    ) -> Reclaim:
        now = utc_now_iso()
        with self.transaction() as c:
            cur = c.execute(
                "UPDATE reclaims SET reclaim_state = 'failed', error = ?, updated_at = ? "
                "WHERE id = ?",
                (error[:2000], now, reclaim_id),
            )
            if cur.rowcount == 0:
                raise NotFoundError(f"reclaim {reclaim_id!r} not found")
            self._insert_event(
                c, "reclaim", reclaim_id, "reclaim.failed", actor, {"error": error[:500]}
            )
            row = c.execute("SELECT * FROM reclaims WHERE id = ?", (reclaim_id,)).fetchone()
            return _row_to_reclaim(row)

    # ------------------------------------------------------------------
    # Receipts
    # ------------------------------------------------------------------

    def create_receipt(
        self,
        *,
        item_id: str,
        recipe_path: str,
        hosts: list[str] | tuple[str, ...],
        boot_verdict: str,
        receipt_dir: str,
        stage_run_id: str | None = None,
        receipt_id: str | None = None,
        sparkrun_task_id: str = "",
        image_digest: str = "",
        model_revision: str = "",
        ttr_s: float | None = None,
        oom_verdict: str = "unknown",
        measured: bool = False,
        throughput: dict[str, Any] | None = None,
        quality: dict[str, Any] | None = None,
        metrics_status: dict[str, Any] | None = None,
        serve_logs: list[str] | tuple[str, ...] = (),
        overrides: list[str] | tuple[str, ...] = (),
        actor: str = "system",
    ) -> Receipt:
        resolved_id = receipt_id.strip() if receipt_id is not None else _new_id("rcpt")
        now = utc_now_iso()
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM items WHERE id = ?", (item_id,)).fetchone() is None:
                raise NotFoundError(f"cannot create receipt for unknown item: {item_id!r}")
            if stage_run_id is not None:
                if (
                    conn.execute(
                        "SELECT 1 FROM stage_runs WHERE id = ?", (stage_run_id,)
                    ).fetchone()
                    is None
                ):
                    raise NotFoundError(f"unknown stage_run_id: {stage_run_id!r}")
            try:
                conn.execute(
                    """
                    INSERT INTO receipts (
                      id, item_id, stage_run_id, recipe_path, hosts_json,
                      sparkrun_task_id, image_digest, model_revision, ttr_s,
                      boot_verdict, oom_verdict, measured, throughput_json,
                      quality_json, metrics_status_json, serve_logs_json,
                      overrides_json, receipt_dir, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_id,
                        item_id,
                        stage_run_id,
                        recipe_path,
                        _dump_json(list(hosts)),
                        sparkrun_task_id,
                        image_digest,
                        model_revision,
                        ttr_s,
                        boot_verdict,
                        oom_verdict,
                        1 if measured else 0,
                        _dump_json(throughput or {}),
                        _dump_json(quality or {}),
                        _dump_json(metrics_status or {}),
                        _dump_json(list(serve_logs)),
                        _dump_json(list(overrides)),
                        receipt_dir,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(f"cannot create receipt {resolved_id!r}: {exc}") from exc

            self._insert_event(
                conn,
                "receipt",
                resolved_id,
                "receipt.recorded",
                actor,
                {
                    "item_id": item_id,
                    "boot_verdict": boot_verdict,
                    "oom_verdict": oom_verdict,
                    "measured": bool(measured),
                },
            )
            row = conn.execute("SELECT * FROM receipts WHERE id = ?", (resolved_id,)).fetchone()
            return _row_to_receipt(row)

    def get_receipt(self, receipt_id: str) -> Receipt | None:
        row = self._conn().execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        return None if row is None else _row_to_receipt(row)

    def latest_receipts(self) -> dict[str, Receipt]:
        """``recipe_path -> newest receipt`` by ``created_at``.

        Every verdict counts, not only measured rows: a failed boot is evidence
        too, and ``latest_measured_receipts`` would hide it.
        """
        latest: dict[str, Receipt] = {}
        for receipt in self.list_receipts():
            latest[receipt.recipe_path] = receipt
        return latest

    def add_receipt_history(
        self,
        *,
        recipe_path: str,
        observed_at: str,
        verdict: str,
        source: str = "",
        pool_used_gb: float | None = None,
        backfilled: bool = True,
    ) -> bool:
        """Record one observed benchmark tree; ``False`` when the row already exists.

        Idempotent on ``(recipe_path, observed_at, verdict)`` so a repeated
        backfill writes nothing.
        """
        path = str(recipe_path or "").strip()
        if not path:
            raise ValueError("receipt_history.recipe_path must be non-empty")
        stamp = str(observed_at or "").strip()
        if not stamp:
            raise ValueError("receipt_history.observed_at must be non-empty")
        if verdict not in RECEIPT_HISTORY_VERDICTS:
            raise ValueError(
                f"receipt_history.verdict must be one of {sorted(RECEIPT_HISTORY_VERDICTS)}"
            )
        if pool_used_gb is not None and float(pool_used_gb) < 0.0:
            raise ValueError("receipt_history.pool_used_gb must be >= 0")
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO receipt_history "
                "(recipe_path, observed_at, verdict, source, pool_used_gb, backfilled) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    path,
                    stamp,
                    verdict,
                    str(source or ""),
                    None if pool_used_gb is None else float(pool_used_gb),
                    1 if backfilled else 0,
                ),
            )
            return cur.rowcount > 0

    def list_receipt_history(self, *, recipe_path: str | None = None) -> list[dict[str, Any]]:
        """Backfilled evidence rows, oldest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if recipe_path is not None:
            clauses.append("recipe_path = ?")
            params.append(recipe_path)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn().execute(
            f"SELECT * FROM receipt_history {where} "
            "ORDER BY observed_at ASC, recipe_path ASC, verdict ASC",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def list_receipts(
        self, *, item_id: str | None = None, measured_only: bool = False
    ) -> list[Receipt]:
        clauses: list[str] = []
        params: list[Any] = []
        if item_id is not None:
            clauses.append("item_id = ?")
            params.append(item_id)
        if measured_only:
            clauses.append("measured = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM receipts {where} ORDER BY created_at ASC, id ASC"
        rows = self._conn().execute(sql, params).fetchall()
        return [_row_to_receipt(r) for r in rows]

    def drained_item_ids(self) -> set[str]:
        """Item ids whose card is off the board: dismissed or retired.

        A receipt's ``receipt_dir`` names the same item as ``receipts/<item_id>/<run>``,
        so this set is the join the receipts page uses to skip a drained tree.
        """
        rows = self._conn().execute(
            "SELECT id FROM items WHERE dismissed_at != '' OR status = ?",
            (ItemStatus.RETIRED.value,),
        ).fetchall()
        return {str(row["id"]) for row in rows}

    def latest_measured_receipts(self) -> dict[str, Receipt]:
        """``recipe_path -> newest measured receipt`` in one query (updates census)."""
        rows = self._conn().execute(
            "SELECT * FROM receipts WHERE measured = 1 ORDER BY created_at ASC, id ASC"
        ).fetchall()
        latest: dict[str, Receipt] = {}
        for row in rows:
            receipt = _row_to_receipt(row)
            latest[receipt.recipe_path] = receipt
        return latest

    def purge_receipts(
        self,
        receipt_ids: list[str] | tuple[str, ...],
        *,
        evidence_path: Path | str,
        rule: str = "retired-receipt",
        actor: str = "gc-sweep",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Delete receipt rows in one transaction; return the artifact dirs to unlink.

        ``evidence_path`` is the merged digest file whose bytes the caller has
        already verified against ``origin/<base>``. Every id must appear in it:
        the row is the artifact's index, so it may only go once the frozen line
        that replaces it is on disk. Refusal raises before any row is deleted.
        """
        ids = [str(rid).strip() for rid in receipt_ids if str(rid).strip()]
        if not ids:
            return {"dry_run": bool(dry_run), "deleted": [], "dirs": []}
        evidence = Path(evidence_path)
        try:
            text = evidence.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise DatabaseError(f"receipt digest unreadable: {evidence}: {exc}") from exc
        missing = [rid for rid in ids if rid not in text]
        if missing:
            raise DatabaseError(
                "refusing to purge receipts absent from the verified digest: "
                + ", ".join(missing)
            )
        dirs: list[str] = []
        with self.transaction() as conn:
            for rid in ids:
                row = conn.execute(
                    "SELECT receipt_dir FROM receipts WHERE id = ?", (rid,)
                ).fetchone()
                if row is None:
                    raise NotFoundError(f"receipt not found: {rid!r}")
                dirs.append(str(row["receipt_dir"] or ""))
            if dry_run:
                return {
                    "dry_run": True,
                    "deleted": [],
                    "would_delete": ids,
                    "dirs": dirs,
                }
            for rid in ids:
                conn.execute("DELETE FROM receipts WHERE id = ?", (rid,))
                self._insert_event(
                    conn,
                    "receipt",
                    rid,
                    "gc.receipt_purged",
                    actor,
                    {
                        "rule": str(rule or "retired-receipt"),
                        "evidence": str(evidence),
                        "digest_sha256": hashlib.sha256(
                            text.encode("utf-8", "replace")
                        ).hexdigest(),
                    },
                )
        return {"dry_run": False, "deleted": ids, "dirs": dirs}
