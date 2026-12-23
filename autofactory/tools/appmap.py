#!/usr/bin/env python3
"""Generate and verify ``autofactory/APPMAP.md``.

The map is two things: tables the code owns, and prose the code cannot write.
This tool derives the tables from the tree (argparse builders, URLconf, API
dispatch, stage specs, scheduled rows, schema, TUI bindings, config
dataclasses, tool docstrings) so they cannot drift, and ``--check`` fails when
a command, route, stage, page, screen, task, table, tool or config key that
exists in the code is missing from the document (or the reverse).

    python3 tools/appmap.py --check     # exit 1 unless the doc matches the tree
    python3 tools/appmap.py --write     # regenerate the tables between markers

Run from ``autofactory/``. Stdlib only; imports only the project's stdlib
modules. Curated columns live in the maps below and every entry is verified
against the tree, so a renamed handler or a dropped key fails the check too.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import inspect
import re
import sys
import typing
from pathlib import Path

HERE = Path(__file__).resolve().parent          # autofactory/tools
PROJECT = HERE.parent                            # autofactory/
REPO = PROJECT.parent                            # repository root
DOC = PROJECT / "APPMAP.md"
sys.path.insert(0, str(PROJECT))

BEGIN = "<!-- appmap:begin {id} -->"
END = "<!-- appmap:end {id} -->"

# ---------------------------------------------------------------------------
# Curated columns. Every value here is checked against the tree.
# ---------------------------------------------------------------------------

# cli leaf path -> "read" when it only reads daemon state; anything unlisted writes.
CLI_READS = {
    "status", "health", "logs", "runs log", "events recent", "graph",
    "gates list", "gates show", "autonomy show", "spend show",
    "fleet status", "fleet gap list", "receipts list", "receipts show",
    "receipts logs", "pr status", "gc status", "export", "queue list",
    "queue show", "retire list", "storage status", "storage ledger",
}

# urlconf route name -> what the page shows (pages only; actions are "write").
PAGE_SHOWS = {
    "board": "Work DAG: every live item, its gate, hold and card actions",
    "activity": "Recent operator/daemon activity feed",
    "gates": "Approval inbox: owner and delegated gates by bucket",
    "budget": "Spend windows, limits and per-item allowance defaults",
    "storage": "Pool cap, ledger, per-node floors and the warden's findings",
    "daily": "One UTC day: money, ships, re-pins, failures, gates, boots",
    "roles": "Per-worker model slots and the effective slot list",
    "support": "Technical support queue and its episodes",
    "fleet": "Node inventory, leases, reservations, fences and gaps",
    "shipped": "Recently shipped and retired items",
    "discovery": "Discovered candidates and the source list",
    "receipts": "Performance receipts and their log tails",
    "pull_requests": "Open factory PRs, CI state and merge readiness",
    "lanes": "Retirement selection: ranked lanes and arms, with holds and selects",
    "scheduled": "Scheduled task rows: cadence, last outcome, controls",
    "watch": "Persisted watch findings, suppressions and escalations",
}

# api dynamic families: segment -> [(method, pattern, mutates)]
API_DYNAMIC = {
    "items": [
        ("GET", "/api/items/{id}", False),
        ("PATCH", "/api/items/{id}", True),
        ("POST", "/api/items/{id}/{action}", True),
    ],
    "gates": [
        ("GET", "/api/gates/{id}", False),
        ("POST", "/api/gates/{id}/{action}", True),
        ("POST", "/api/gates/{id}/support/{action}", True),
    ],
    "leases": [
        ("DELETE", "/api/leases/{id}", True),
        ("POST", "/api/leases/{id}/kill", True),
    ],
    "fences": [
        ("GET", "/api/fences/{id}", False),
        ("PATCH", "/api/fences/{id}", True),
    ],
    "gaps": [("DELETE", "/api/gaps/{id}", True)],
    "receipts": [
        ("GET", "/api/receipts/{id}", False),
        ("GET", "/api/receipts/{id}/files", False),
        ("GET", "/api/receipts/{id}/file", False),
    ],
    "runs": [("GET", "/api/runs/{id}/log", False)],
}

# stage -> (module, function, autonomy classes, produces)
STAGE_INFO = {
    "discovery": ("autofactory.pipeline.discovery", "run_discovery_sweep",
                  "none; intake policy or the operator promotes it", "discovery-stage candidate items"),
    "fit": ("autofactory.pipeline.fit", "run_fit_stage",
            "post_fit", "fit verdict JSON and its gate"),
    "preprod": ("autofactory.pipeline.preprod", "run_preprod_stage",
                "model_download, container_build, external_access, credentials, licence",
                "branch, recipe/mod edits, build receipts"),
    "inclusion": ("autofactory.pipeline.inclusion", "run_inclusion_assessment",
                  "ship_or_retire, structural_change", "ship/retire recommendation and gate"),
    "troubleshooting": ("autofactory.runtime", "_begin_troubleshooting",
                        "failure_triage", "triage verdict and a retry or escalation"),
    "backlog": ("autofactory.pipeline.support", "run_support_stage",
                "none (planning)", "support plan for the episode"),
    "researching": ("autofactory.pipeline.support", "run_support_stage",
                    "none (read-only web)", "research findings"),
    "authoring": ("autofactory.pipeline.support", "run_support_stage",
                  "spend, credentials, external_access, licence, structural_change",
                  "branch edits and validation"),
    "verifying": ("autofactory.pipeline.support", "run_support_stage",
                  "spend", "verification evidence and receipt"),
    "updates": ("autofactory.pipeline.updates", "run_updates_sweep",
                "none (records findings)", "updates cards for human review"),
    "watch": ("autofactory.watch.handler", "run_watch",
              "none (report only)", "watch findings rows"),
    "resolver": ("autofactory.resolver", "run_case_turn",
                 "ambiguity, failure_triage", "resolver turn, patch, test"),
    "resolver_review": ("autofactory.resolver", "run_case_turn",
                        "none (reviewer turn)", "review verdict"),
    "discovery_review": ("autofactory.pipeline.discovery", "run_discovery_review",
                         "none (read-only review)",
                         "card verdict and rewritten card fields"),
    "discovery_screen_review": ("autofactory.discovery_review", "review_refusal",
                                "none (refusal adjudication)",
                                "admit/supersede/reject verdict on one screen refusal"),
}

# scheduled name -> (what it calls, "yes"/"no" spend, "yes"/"no" nodes)
TASK_INFO = {
    "deploy-check": ("deploycheck.run_deploy_check: compare HEAD with origin/main", "no", "no"),
    "discovery": ("runtime discovery sweep: omp discovery turn + screening", "yes", "no"),
    "recipe-updates": ("pipeline.updates census: recipe lint + omp updates turn", "yes", "no"),
    "gc-sweep": ("gc.run_gc_sweep: dismiss cards, expire receipts", "no", "no"),
    "watch": ("watch.handler.run_watch report-only pass", "yes", "no"),
    "repo_sync": ("reposync.run_repo_sync: fast-forward the shared clone", "no", "no"),
    "registry_sync": (
        "registrysync.run_registry_sync: fast-forward the registry clones",
        "no",
        "yes",
    ),
    "gap-sweep": ("gaprunner.reconcile: open/close fence windows, restart workloads", "no", "yes"),
    "fence-keepalive": (
        "keepalive.keepalive_pass: probe a permanent fence, file a case, restart it",
        "no",
        "yes",
    ),
    "spend-rollups": ("spend.rollup_tick: refresh open and missing closed spend buckets", "no", "no"),
    "storage-warden": (
        "storage.warden: df usage, head sentinel, per-node floors, README drift",
        "no",
        "yes",
    ),
    "self-deploy": ("selfdeploy.run_self_deploy: deploy while the queue is paused", "no", "no"),
    "retirement-sweep": (
        "retirement.ensure_batch_card: queue one support card per selected batch",
        "no",
        "no",
    ),
}

# table -> (purpose, owning module)
TABLE_INFO = {
    "schema_migrations": ("Applied schema versions", "db.py"),
    "active_meta": ("Factory online-cut and new-clock floor metadata", "active_time.py, db.py"),
    "active_clocks": (
        "Durable active-time clocks for waits, TTLs, runs and watches",
        "active_time.py, db.py",
    ),
    "items": ("Work items on every track, with CAS versioning", "db.py, models.py"),
    "dependencies": ("Blocker DAG with cycle-rejecting trigger", "db.py"),
    "gates": ("Owner and technical approval requests", "db.py, gates.py"),
    "nodes": ("Fleet inventory and cached probe telemetry", "db.py, leases.py"),
    "leases": ("Live holds and permanent fences", "leases.py"),
    "reservations": ("Queued whole-node holds above dispatch", "leases.py"),
    "fence_audit_log": ("Append-only fence/unfence record", "leases.py"),
    "fence_gaps": ("Booked windows in which a fence lends its nodes", "leases.py, gaprunner.py"),
    "fence_gap_audit": ("Append-only gap lifecycle record", "gaprunner.py"),
    "events": ("Monotonic audit log and SSE backbone", "db.py"),
    "stage_runs": ("Per-attempt execution ledger", "db.py"),
    "discovery_refusals": ("Candidates the intake screen refused, keyed for dedupe", "db.py, intake.py"),
    "stage_state": ("Per-tick-stage cadence and last verdict", "db.py, scheduler.py"),
    "spend_rollups": ("Derived daily/weekly/monthly spend aggregates", "spend.py, db.py"),
    "receipts": ("Performance measurement artifacts", "db.py, benchmarks/"),
    "receipt_history": (
        "Backfilled benchmark-tree evidence the receipt rows never captured",
        "db.py, tools/retire-select.py",
    ),
    "retirement_choices": (
        "Operator holds and selections for the next retirement batch",
        "db.py, retirement.py, tools/retire-select.py",
    ),
    "scheduled_tasks": ("In-daemon periodic work rows", "scheduled.py"),
    "watch_findings": ("Persisted watch findings", "watch/"),
    "reclaims": ("Pins a shipped re-pin superseded", "reclaim.py"),
    "storage_ledger": (
        "Append-only pool admissions and measured frees, paired oldest-first",
        "db.py, storage.py",
    ),
    "resume_intents": ("One-time human resume tokens", "db.py, scheduler.py"),
    "operator_tokens": ("One-time operator-intent tokens for lease priority", "db.py, api.py"),
    "item_deferrals": ("Repeated-dispatch dedupe counters", "db.py"),
    "lanes": ("Known recipe lanes", "db.py"),
    "pull_requests": (
        "One row per factory PR: owner, head, state and repair bound",
        "db.py, scheduler.py",
    ),
    "merge_lock": ("Single-row serialized merge lane", "db.py, pipeline/merge.py"),
    "gate_pass_cache": ("Recalled approved gate payloads for local passes", "db.py"),
}

# TUI class -> one-line purpose
TUI_INFO = {
    "FactoryTui": "Application shell; owns the daemon client and screen stack",
    "QueueScreen": "Live queue table with per-item actions",
    "DetailScreen": "One item's gates, runs, receipts and blockers",
    "LogScreen": "Live stage-run log, follow/scroll",
    "ReceiptScreen": "Receipt browser with the persisted run log verdict",
    "LimitsScreen": "Per-stage/track/global concurrency caps, plus read-only discovery rows",
    "DiscoveryScreen": "The three discovery stages and their live intake policies",
    "BudgetsScreen": "Every budget row: stored, effective and source, one save",
    "RolesScreen": "Per-worker model slot dropdowns",
    "AutonomyScreen": "Every autonomy switch and class from one view model",
    "ConfirmScreen": "Yes/no modal for destructive actions",
}

# config (section, key) -> what it changes
CONFIG_INFO = {
    ("server", "host"): "Bind address of the HTTP/SSE daemon",
    ("server", "port"): "Port of the daemon",
    ("server", "health_cache_s"): "Accepted but ignored; the background supervisor publishes a snapshot each tick and requests serve it (?fresh=1 forces a sweep)",
    ("paths", "repo_dir"): "Tracked recipe registry the factory works in",
    ("paths", "state_dir"): "Out-of-tree state: DB, workspaces, receipts, logs, sessions",
    ("omp", "binary"): "omp executable the stage runner spawns",
    ("omp", "default_model"): "Model when a stage/roles file pins none",
    ("omp", "stages"): "Per-stage model/cost/time pin (see the stage table)",
    ("scheduler", "poll_interval_s"): "Scheduler tick cadence",
    ("scheduler", "fleet_probe_ttl_s"): "How long a node probe stays fresh",
    ("scheduler", "discovery_interval_s"): "Accepted but ignored; the nightly Discovery task drives discovery",
    ("scheduler", "time_zone"): "IANA zone for fixed-hour schedules and the Scheduled page",
    ("scheduler", "tasks"): "Per-task enabled/interval_s/at_hour layer; schedules.toml overrides it per key",
    ("scheduler", "max_parallel_runs"): "Production stage runs in flight",
    ("scheduler", "pool_capacity"): "Worker pool size and live-cap ceiling",
    ("scheduler", "merge_lane_cap"): "PRs preparing/merging at once",
    ("scheduler", "merge_queue_fill"): "Feed GitHub's merge queue instead of one PR per slot",
    ("scheduler", "merge_queue_depth"): "Queue depth to keep filled",
    ("scheduler", "max_retries"): "Stage retries before a failure card",
    ("scheduler", "retry_backoff_s"): "Per-attempt retry delays",
    ("scheduler", "lease_ttl_s"): "Default lease lifetime",
    ("scheduler", "priority_models"): "Model-name priority tiers for dispatch order",
    ("scheduler", "support_dispatch"): "Dispatch general support stages (merge jobs run regardless)",
    ("scheduler", "support_max_runs"): "Support stage runs in flight",
    ("scheduler", "support_overflow_runs"): "Extra support slots seeded once from this pair",
    ("scheduler", "support_max_attempts"): "Support attempts before the item parks",
    ("scheduler", "support_max_episode_cost_usd"): "Support episode cost ceiling",
    ("scheduler", "support_verification_boot"): "Allow a verification boot in support",
    ("scheduler", "stall_silence_s"): "Silence that marks a run stale",
    ("scheduler", "stall_max_attempts"): "Stall recoveries before escalation",
    ("scheduler", "queue_starve_s"): "Unstarted age that counts as starvation",
    ("scheduler", "deferral_cooldown_s"): "Minimum gap between repeated deferrals",
    ("scheduler", "support_queue_alert_depth"): "Support depth that raises the alert",
    ("scheduler", "gate_stuck_s"): "Pending-gate age that counts as stuck",
    ("scheduler", "legacy_intake"): "The legacy [scheduler.intake] table, split into the stage-policy store at startup",
    ("scheduler.intake", "enabled"): "Policy promotion out of discovery",
    ("scheduler.intake", "min_interval_s"): "Minimum gap between intake_new passes",
    ("scheduler.intake", "per_tick"): "Intake promotions per tick",
    ("scheduler.intake", "per_day"): "Intake promotions per day",
    ("scheduler.intake", "max_in_flight"): "Intake-promoted items in flight",
    ("scheduler.intake", "kinds"): "Item kinds eligible for intake",
    ("scheduler.intake", "min_age_s"): "Candidate age before intake",
    ("scheduler.repin", "per_tick"): "Re-pin promotions per tick",
    ("scheduler.repin", "per_day"): "Re-pin promotions per day",
    ("scheduler.repin", "max_in_flight"): "Re-pin promotions in flight",
    ("scheduler.repin", "sources"): "Per-source re-pin ceilings",
    ("scheduler.resume_grant", "ttl_s"): "Lifetime of a minted resume grant",
    ("scheduler.self_deploy", "enabled"): "Deploy while the queue is paused",
    ("scheduler.self_deploy", "interval_s"): "Self-deploy check cadence",
    ("scheduler.self_deploy", "retry_after_s"): "Wait after a failed deploy",
    ("scheduler.self_deploy", "max_attempts_per_head"): "Deploy attempts per head",
    ("scheduler.self_deploy", "deploy_script"): "Deploy entry point",
    ("scheduler.merge_batch", "enabled"): "Intelligent merge-queue batching (false restores legacy fill)",
    ("scheduler.merge_batch", "batch_size"): "Optional batch cap; 0 derives from GitHub maximumEntriesToMerge",
    ("scheduler.merge_batch", "max_gate_runs"): "Combined-gate runs allowed while bisecting a red batch",
    ("scheduler.merge_batch", "queue_retries"): "Queue ejection retries before a resolver case",
    ("scheduler.merge_batch", "drain_drift_ratio"): "Budget drift ratio that rebases the queue wait deadline",
    ("scheduler.merge_batch", "drain_sample"): "Recent merge-group runs sampled for the drain median",
    ("scheduler.repair_batch", "enabled"): "One merge-repair card per failure class",
    ("scheduler.repair_batch", "batch_size"): "Failures per repair card",
    ("sparkrun", "binary"): "sparkrun executable",
    ("sparkrun", "home_override"): "Pinned SPARKRUN_HOME for every call",
    ("github", "remote"): "Git remote name",
    ("github", "base_branch"): "PR base and deploy target",
    ("github", "branch_prefix"): "Branch namespace factory PRs use",
    ("github", "gh_binary"): "GitHub CLI binary",
    ("troubleshooting", "actor"): "Agent identity on triage events",
    ("troubleshooting", "max_attempts"): "Triage attempts before escalation",
    ("troubleshooting", "max_reassessments"): "Stage reassessments after triage",
    ("troubleshooting", "episode_deadline_s"): "Wall-clock bound on one triage episode",
    ("troubleshooting", "dispatcher"): "Where triage runs (inline only)",
    ("logs", "host"): "Loopback logging daemon bind address",
    ("logs", "port"): "Logging daemon port",
    ("logs", "backlog_lines"): "Replayed backlog lines per channel",
    ("logs", "backlog_bytes"): "Replayed backlog bytes per channel",
    ("logs", "max_line_bytes"): "Longest accepted log line",
    ("logs", "idle_ttl_s"): "Idle channel lifetime",
    ("logs", "grace_s"): "Grace after the producer exits",
    ("logs", "max_channel_s"): "Hard channel lifetime",
    ("logs", "max_channels"): "Concurrent channels",
    ("logs", "persist_bytes"): "Persisted tail per channel",
    ("logs", "reconnect_max_s"): "Backoff ceiling for reconnects",
    ("logs", "heartbeat_s"): "Keepalive interval",
    ("gates", "auto_approve"): "Initial per-gate-type autonomy; gate-autonomy.json overrides",
    ("gates", "technical_self_resolve"): "Self-repair technical failures instead of opening an owner card",
    ("gates", "technical_max_self_repairs"): "Self-repairs per item before it parks with a reason",
    ("gates", "technical_park_on_exhaustion"): "Park at the repair bound instead of retrying forever",
    ("resolver", "turn_cost_usd"): "Fallback resolver turn cost ceiling (budget store wins)",
    ("resolver", "turn_time_s"): "Fallback resolver turn wall-clock ceiling (budget store wins)",
    ("resolver", "case_cost_usd"): "The whole resolver conversation's money allowance",
    ("resolver", "case_time_h"): "The whole resolver conversation's wall-clock allowance",
    ("resolver", "grace_s"): "Silence before a case is checked",
    ("resolver", "stuck_s"): "Age that marks a case stuck",
    ("resolver", "repeat_n"): "Identical-turn repeats before action",
    ("budget", "file"): "Live budget document path (default state_dir/budget.json)",
    ("budget", "item_allowed_h"): "Seed item hour allowance",
    ("budget", "item_allowed_usd"): "Seed item dollar allowance",
    ("gc", "enabled"): "Enable the gc-sweep task at seed",
    ("gc", "interval_s"): "GC cadence at seed",
    ("gc", "pr_card_grace_s"): "Closed-PR card retention",
    ("gc", "receipt_grace_s"): "Receipt retention",
    ("gc", "shipped_card_grace_s"): "Shipped-card retention",
    ("gc", "reclaim_grace_hours"): "Superseded artifact retention",
    ("gc", "branch_grace_s"): "Terminal-PR branch retention before reclamation",
    ("gc", "dry_run"): "Report without deleting",
    ("watch", "auto_repair"): "Apply deterministic class repairs inside the watch timer",
    ("watch", "shared_checkout_path"): "Shared clone the off-main detector reads",
    ("watch", "boot_silence_s"): "Boot silence that marks a child stalled",
    ("watch", "absence_grace_s"): "Never-seen run before the warning",
    ("watch", "finalize_grace_s"): "Deliberate teardown accepted before a stuck finalizer is dead",
    ("watch", "heartbeat_fresh_s"): "Heartbeat frame age after which its state is stale",
    ("watch", "gap_drain_alert_s"): "Drain time before a gap warning",
    ("watch", "pr_stale_s"): "Unobserved-PR record age before the drain finding",
    ("watch.decisions", "timeout_s"): "One watch decision's wall clock",
    ("watch.decisions", "budget_usd"): "One decision's dollar bound",
    ("watch.decisions", "pass_budget_usd"): "One acting pass's dollar bound",
    ("repo_sync", "path"): "Clone to fast-forward (per host, no default)",
    ("repo_sync", "enabled"): "Enable the repo_sync task",
    ("repo_sync", "remote"): "Remote to fetch",
    ("repo_sync", "branch"): "Branch to fast-forward to",
    ("registry_sync", "enabled"): "Enable the registry_sync task (re-applied at start)",
    ("registry_sync", "registries"): "Registry clones to keep current on each launch host",
    ("registry_sync", "branch"): "Branch the clones fast-forward to",
    ("registry_sync", "interval_s"): "Sync cadence at first seed (floor 60 s)",
    ("discovery", "review_per_sweep"): "Screen refusals one sweep may hand to the reviewer (0 disables)",
    ("cluster", "name"): "Cluster name",
    ("cluster", "ssh_user"): "SSH user on every node",
    ("cluster", "head_node_id"): "Node id that is the head",
    ("cluster", "remote_stage_dir"): "Per-run bundle staging dir on the nodes",
    ("cluster", "beegfs_mount"): "Shared BeeGFS mount",
    ("cluster", "beegfs_hf_hub"): "Shared HF cache root",
    ("cluster", "ssh_connect_timeout_s"): "SSH connect timeout",
    ("cluster", "ssh_server_alive_interval_s"): "SSH keepalive interval",
    ("cluster", "ssh_server_alive_count_max"): "Missed keepalives before disconnect",
    ("cluster", "ssh_identity_file"): "Optional SSH identity",
    ("cluster", "sparkrun_home"): "Pinned SPARKRUN_HOME on the nodes",
    ("nodes[]", "node_id"): "Stable node id used by leases and receipts",
    ("nodes[]", "host"): "Address or hostname",
    ("nodes[]", "role"): "head or worker",
    ("nodes[]", "memory_gib"): "Unified memory used for fit checks",
    ("nodes[]", "ssh_port"): "SSH port",
    ("nodes[]", "ssh_host"): "Optional SSH host distinct from host",
    ("nodes[]", "gpu_arch"): "GPU architecture for image choice",
    ("nodes[]", "memory_risky_exclude"): "Exclude from memory-risky placements",
}

# invariant -> (module, symbol) cite. Ten load-bearing rules.
INVARIANTS = [
    ("Resume is human-only: a minted, single-use intent must exist; no agent may lift a pause it did not own.",
     ("autofactory.scheduler", "resume")),
    ("A reservation takes its whole node set or nothing and never preempts a live lease.",
     ("autofactory.leases", "reserve")),
    ("The spend budget is the brake: over-budget pauses approvals and stops new work.",
     ("autofactory.spend", "budget_state")),
    ("Every gate decision goes through one write choke point with CAS.",
     ("autofactory.db", "resolve_gate")),
    ("Only POLICY_GATE_TYPES auto-resolve; everything else waits for the operator.",
     ("autofactory.autonomy", "gate_decision")),
    ("A dispatcher admits then settles: no item stays running after its handler returns.",
     ("autofactory.runtime", "_settle")),
    ("A stale handler result is dropped by item version, never applied over a newer dispatch.",
     ("autofactory.runtime", "_settle")),
    ("Mods run as root in the container: only staged, syntax-checked mods reach a boot.",
     ("autofactory.executor", "stage_run_bundle")),
    ("Events and the fence audit logs are append-only by trigger; pruning is one audited exception.",
     ("autofactory.db", "prune_events")),
    ("Reads through the board sidecar never answer for a live daemon; the daemon API is the writer.",
     ("autofactory.webdjango.views", "get_factory_api")),
]

# ---------------------------------------------------------------------------
# Source readers
# ---------------------------------------------------------------------------


def _module_file(module: str) -> Path:
    return PROJECT / (module.replace(".", "/") + ".py")


def cite(module: str, symbol: str, in_class: str = "") -> str:
    """``package/file.py::symbol`` for a function/class, verified; optional class scope."""
    path = _module_file(module)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    anchor = path.relative_to(PROJECT).as_posix()
    stack = list(tree.body)
    while stack:
        node = stack.pop(0)
        if isinstance(node, ast.ClassDef) and node.name == in_class:
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name == symbol:
                    return f"{anchor}::{in_class}.{symbol}"
            raise SystemExit(f"appmap: cite target vanished: {module}:{in_class}.{symbol}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not in_class and node.name == symbol:
                return f"{anchor}::{symbol}"
            stack.extend(node.body)
        elif isinstance(node, ast.If):
            stack.extend(node.body + node.orelse)
    raise SystemExit(f"appmap: cite target vanished: {module}:{symbol}")


def _first_docline(path: Path) -> str:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        tree = None
    if tree is not None:
        doc = ast.get_docstring(tree) or ""
        return doc.strip().splitlines()[0] if doc.strip() else ""
    # Shell scripts and markdown carry their summary in the first comment/line.
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    for line in lines[:20]:
        text = line.strip()
        if not text or text.startswith("#!") or set(text) <= {"-", "="}:
            continue
        if path.suffix == ".md":
            return text.lstrip("# ").strip()
        if text.startswith("#"):
            return text.lstrip("# ").strip()
        break
    return ""


def _table(headers: tuple[str, ...], rows: list[tuple[str, ...]]) -> list[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        cells = [str(c).replace("|", "\\|").replace("\n", " ") for c in row]
        out.append("| " + " | ".join(cells) + " |")
    return out


# --- CLI -------------------------------------------------------------------

def cli_rows() -> list[tuple[str, ...]]:
    from autofactory.cli import build_parser

    rows: list[tuple[str, ...]] = []

    def walk(parser, prefix: list[str]) -> None:
        sub = next(
            (a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction"),
            None,
        )
        if sub is not None:
            helps = {c.dest: c.help or "" for c in sub._choices_actions}
            for name, child in sub.choices.items():
                walk(child, prefix + [name])
            return
        flags = []
        for action in parser._actions:
            if action.dest in ("help",) or not action.option_strings and action.dest == "cmd":
                continue
            if action.option_strings:
                text = action.option_strings[0]
                if action.nargs != 0:
                    text += " " + (action.metavar or action.dest.upper())
                if action.required:
                    text += "!"
                flags.append(text)
            else:
                flags.append(action.metavar or action.dest)
        path = " ".join(prefix)
        rows.append((f"`{path}`", " ".join(f"`{f}`" for f in flags) or "—",
                     "read" if path in CLI_READS else "write"))

    walk(build_parser(), [])
    return sorted(rows)


# --- HTTP API --------------------------------------------------------------

def _methods(node: ast.AST) -> list[str]:
    found: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Name) and sub.left.id == "method":
            for op, comp in zip(sub.ops, sub.comparators):
                values = []
                if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant):
                    values = [comp.value]
                elif isinstance(op, ast.In) and isinstance(comp, (ast.Tuple, ast.Set, ast.List)):
                    values = [e.value for e in comp.elts if isinstance(e, ast.Constant)]
                for value in values:
                    if isinstance(value, str) and value not in found:
                        found.append(value)
    return found


def api_rows(path: Path | None = None) -> list[tuple[str, ...]]:
    path = path or PROJECT / "autofactory" / "api.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "FactoryAPI")
    dispatch = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_dispatch")
    rows: list[tuple[str, ...]] = []
    families: set[str] = set()

    for node in ast.walk(dispatch):
        if isinstance(node, ast.If):
            methods = _methods(node.test) or ["*"]
            # static comparisons: path == "/api/..." or path in (...)
            for sub in ast.walk(node.test):
                if not (isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Name)
                        and sub.left.id == "path"):
                    continue
                for op, comp in zip(sub.ops, sub.comparators):
                    values = []
                    if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant):
                        values = [comp.value]
                    elif isinstance(op, ast.In) and isinstance(comp, (ast.Tuple, ast.Set, ast.List)):
                        values = [e.value for e in comp.elts if isinstance(e, ast.Constant)]
                    for value in values:
                        if isinstance(value, str) and value.startswith("/api"):
                            for method in methods:
                                rows.append((method, f"`{value}`", "autofactory/api.py::_dispatch", "yes" if method != "GET" else "no"))
            # dynamic families: parts[1] == "segment"
            for sub in ast.walk(node.test):
                if (isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Subscript)
                        and isinstance(sub.left.value, ast.Name) and sub.left.value.id == "parts"
                        and isinstance(sub.left.slice, ast.Constant) and sub.left.slice.value == 1):
                    for op, comp in zip(sub.ops, sub.comparators):
                        if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                            families.add(comp.value)
                if (isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Subscript)
                        and isinstance(sub.left.value, ast.Name) and sub.left.value.id == "parts"
                        and isinstance(sub.left.slice, ast.Slice)
                        and isinstance(sub.comparators[0], ast.List)
                        and [e.value for e in sub.comparators[0].elts if isinstance(e, ast.Constant)]
                        == ["api", "gaps"]):
                    families.add("gaps")
    # regex routes assigned to a name, then matched in a later if
    regex_vars: dict[str, str] = {}
    for node in ast.walk(dispatch):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) \
                and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute) \
                and node.value.func.attr == "fullmatch" and node.value.args:
            pattern = node.value.args[0]
            if isinstance(pattern, ast.Constant) and isinstance(pattern.value, str):
                regex_vars[node.targets[0].id] = pattern.value
    for node in ast.walk(dispatch):
        if not isinstance(node, ast.If):
            continue
        named = {n.id for n in ast.walk(node.test) if isinstance(n, ast.Name)} & set(regex_vars)
        if not named:
            continue
        for method in _methods(node.test) or ["*"]:
            for var in named:
                pattern = regex_vars[var]
                rows.append((method, f"`{pattern}`", "autofactory/api.py::_dispatch", "yes" if method != "GET" else "no"))

    for segment in sorted(families):
        if segment not in API_DYNAMIC:
            raise SystemExit(f"appmap: dynamic API family /api/{segment} has no curated row")
        for method, pattern, mutates in API_DYNAMIC[segment]:
            anchor = _guard_anchor(dispatch, segment)
            rows.append((method, f"`{pattern}`", anchor, "yes" if mutates else "no"))
    for segment in API_DYNAMIC:
        if segment not in families:
            raise SystemExit(f"appmap: curated dynamic API family /api/{segment} vanished from api.py")

    return sorted(set(rows))


def _guard_anchor(dispatch: ast.AST, segment: str) -> str:
    for node in ast.walk(dispatch):
        if not (isinstance(node, ast.Compare) and isinstance(node.left, ast.Subscript)
                and isinstance(node.left.value, ast.Name) and node.left.value.id == "parts"):
            continue
        if isinstance(node.left.slice, ast.Constant) and node.left.slice.value == 1:
            for op, comp in zip(node.ops, node.comparators):
                if isinstance(op, ast.Eq) and isinstance(comp, ast.Constant) and comp.value == segment:
                    return f"autofactory/api.py::_dispatch[{segment}]"
        if isinstance(node.left.slice, ast.Slice) and isinstance(node.comparators[0], ast.List):
            values = [e.value for e in node.comparators[0].elts if isinstance(e, ast.Constant)]
            if values == ["api", segment]:
                return f"autofactory/api.py::_dispatch[{segment}]"
    raise SystemExit(f"appmap: no parts guard for {segment}")


def _string_consts(fn: ast.AST) -> dict[str, str]:
    """Local ``name = "/api/..."`` (and literal ``+`` concat) values in one function."""
    consts: dict[str, str] = {}
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            value = node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                consts[node.targets[0].id] = value.value
            elif isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
                left = _str_value(value.left, consts)
                right = _str_value(value.right, consts)
                if left and right:
                    consts[node.targets[0].id] = left + right
                elif left:
                    consts[node.targets[0].id] = left + "…"
    return consts


def _str_value(node: ast.AST, consts: dict[str, str]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return consts.get(node.id, "")
    return ""


def _view_info() -> dict[str, dict]:
    """Per view function: line, decorators, transitive _call methods and template."""
    path = PROJECT / "autofactory" / "webdjango" / "views.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fns = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    calls: dict[str, set[tuple[str, str]]] = {}
    posts: dict[str, bool] = {}
    templates: dict[str, str] = {}
    for name, fn in fns.items():
        got: set[tuple[str, str]] = set()
        tpl = ""
        seen = {name}
        queue = [fn]
        while queue:
            node = queue.pop(0)
            consts = _string_consts(node)
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    func = sub.func
                    if isinstance(func, ast.Name) and func.id in fns and func.id not in seen:
                        seen.add(func.id)
                        queue.append(fns[func.id])
                    if isinstance(func, ast.Name) and func.id == "_call" and len(sub.args) >= 2:
                        method = sub.args[0]
                        target = sub.args[1]
                        target_text = _str_value(target, consts)
                        if isinstance(method, ast.Constant) and target_text:
                            got.add((method.value, target_text))
                        elif isinstance(method, ast.Constant) and isinstance(target, ast.JoinedStr):
                            prefix = next((v.value for v in target.values if isinstance(v, ast.Constant)), "")
                            if prefix:
                                got.add((method.value, prefix + "…"))
                    if isinstance(func, ast.Name) and func.id == "_logs_daemon_call" \
                            and any(kw.arg == "body" for kw in sub.keywords):
                        posts[name] = True
                    if isinstance(func, ast.Name) and func.id in ("render", "_render") and len(sub.args) >= 2:
                        arg = sub.args[1]
                        if isinstance(arg, ast.Constant) and str(arg.value).endswith(".html"):
                            tpl = str(arg.value)
                if isinstance(sub, ast.Attribute) and sub.attr == "POST":
                    posts[name] = True
        calls[name] = got
        templates[name] = tpl
    info = {}
    for name, fn in fns.items():
        info[name] = {
            "csrf_exempt": any(
                ast.unparse(d).endswith("csrf_exempt") for d in fn.decorator_list
            ),
            "calls": calls[name],
            "post": posts.get(name, False),
            "template": templates[name],
        }
    return info


def urlconf_rows() -> list[tuple[str, ...]]:
    """All URLconf routes, with method and whether the view writes."""
    path = PROJECT / "autofactory" / "webdjango" / "urls.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    info = _view_info()
    rows: list[tuple[str, ...]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Name) and fn.id in ("path", "re_path")):
            continue
        if len(node.args) < 2:
            continue
        pattern = node.args[0]
        view = node.args[1]
        if not isinstance(pattern, ast.Constant):
            continue
        name = ""
        for kw in node.keywords:
            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                name = str(kw.value.value)
        if isinstance(view, ast.Attribute) and view.attr == "urls":
            view_name = "admin"
        elif isinstance(view, ast.Attribute):
            view_name = view.attr
        else:
            view_name = ast.unparse(view)
        shown = str(pattern.value)
        if not shown.startswith("^"):
            shown = "/" + shown
        meta = info.get(view_name)
        if meta is None:
            rows.append((f"`{shown}`", "`admin`", "admin site", "—", "write"))
            continue
        writes = (view_name == "api_view"
                  or any(m != "GET" for m, _ in meta["calls"])
                  or (not meta["template"] and meta["post"]))
        csrf = "exempt" if meta["csrf_exempt"] else ("required" if writes else "—")
        rows.append((
            f"`{shown}`",
            f"`{name or view_name}`",
            f"`{view_name}` autofactory/webdjango/views.py::{view_name}",
            csrf,
            "write" if writes else "read",
        ))
    return sorted(rows)


# --- Pages -----------------------------------------------------------------

def nav_menus() -> dict[str, tuple[str, str]]:
    path = PROJECT / "autofactory" / "webdjango" / "views.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.target.id == "NAV_MENUS" and node.value is not None:
            data = ast.literal_eval(node.value)
            out = {}
            for group, links in data:
                for link in links:
                    out[link["page"]] = (group, link["label"], link["url"])
            return out
    raise SystemExit("appmap: NAV_MENUS not found")


def page_rows() -> list[tuple[str, ...]]:
    """Pages come from NAV_MENUS; their route and view come from the URLconf."""
    path = PROJECT / "autofactory" / "webdjango" / "urls.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    info = _view_info()
    nav = nav_menus()
    routes: dict[str, tuple[str, str, dict]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) \
                or node.func.id not in ("path", "re_path") or len(node.args) < 2:
            continue
        pattern, view = node.args[0], node.args[1]
        if not isinstance(pattern, ast.Constant) or not isinstance(view, ast.Attribute):
            continue
        name = ""
        for kw in node.keywords:
            if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                name = str(kw.value.value)
        if name and view.attr in info:
            routes[name] = (str(pattern.value), view.attr, info[view.attr])
    rows = []
    for page, (group, label, url_name) in nav.items():
        if url_name not in routes:
            raise SystemExit(f"appmap: nav page {page!r} route {url_name!r} is not in the URLconf")
        if page not in PAGE_SHOWS:
            raise SystemExit(f"appmap: page {page!r} has no curated description")
        pattern, view, meta = routes[url_name]
        writes = any(m != "GET" for m, _ in meta["calls"])
        rows.append((
            f"`{page}`", f"`/{pattern}`",
            f"`{view}` autofactory/webdjango/views.py::{view}",
            PAGE_SHOWS[page], f"{group}: {label}", meta["calls"], "write" if writes else "read",
        ))
    shared = set.intersection(*(set(row[5]) for row in rows)) if rows else set()
    out = []
    for page, pattern, view, shows, group, calls, write in rows:
        apis = ", ".join(f"`{m} {p}`" for m, p in sorted(set(calls) - shared)) or "—"
        out.append((page, pattern, view, shows, group, apis, write))
    out.append((
        "*all pages*", "—", "shared base context", "Read by every page", "—",
        ", ".join(f"`{m} {p}`" for m, p in sorted(shared)) or "—", "read",
    ))
    return out


# --- Stages ----------------------------------------------------------------

def stage_rows() -> list[tuple[str, ...]]:
    from autofactory.omp_runner import DEFAULT_STAGE_SPECS

    rows = []
    for name, spec in sorted(DEFAULT_STAGE_SPECS.items()):
        module, func, autonomy, produces = STAGE_INFO[name]
        rows.append((
            f"`{name}`", f"`prompts/{spec.prompt_file}`",
            " ".join(f"`{t}`" for t in spec.tools),
            f"${spec.max_cost_usd:.2f} / {spec.max_time_s}s",
            f"`{func}` {cite(module, func)}",
            autonomy, produces,
        ))
    for name in STAGE_INFO:
        if name not in DEFAULT_STAGE_SPECS:
            raise SystemExit(f"appmap: curated stage {name!r} left DEFAULT_STAGE_SPECS")
    return rows


# --- Scheduled tasks --------------------------------------------------------

def scheduled_rows() -> list[tuple[str, ...]]:
    from autofactory.scheduled import TASK_SPECS, handler_registry

    registry = handler_registry()
    rows = []
    for name, spec in sorted(TASK_SPECS.items()):
        handler = registry[name]
        calls, spend, nodes = TASK_INFO[name]
        rows.append((
            f"`{name}`", str(spec["interval_s"]) + "s",
            f"`{handler.__name__}` {Path(inspect.getsourcefile(handler)).relative_to(PROJECT).as_posix()}::{handler.__name__}",
            calls, spend, nodes,
        ))
    unknown = set(registry) - set(TASK_SPECS)
    if unknown:
        raise SystemExit(f"appmap: handlers without a seed row: {sorted(unknown)}")
    return rows


# --- Persistence ------------------------------------------------------------

def table_rows() -> list[tuple[str, ...]]:
    from autofactory.db import _SCHEMA_SQL

    text = _SCHEMA_SQL.replace("{table}", "items")
    names = sorted(set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", text)))
    rows = []
    for name in names:
        purpose, owner = TABLE_INFO[name]
        rows.append((f"`{name}`", purpose, owner))
    for name in TABLE_INFO:
        if name not in names:
            raise SystemExit(f"appmap: curated table {name!r} is not in the schema")
    return rows


# --- TUI --------------------------------------------------------------------

def tui_rows() -> list[tuple[str, ...]]:
    path = PROJECT / "autofactory" / "tui.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    rows = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bindings = []
        for sub in node.body:
            if isinstance(sub, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "BINDINGS" for t in sub.targets
            ):
                for call in ast.walk(sub.value):
                    if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) \
                            and call.func.id == "Binding" and len(call.args) >= 3:
                        key = call.args[0]
                        desc = call.args[2]
                        if isinstance(key, ast.Constant) and isinstance(desc, ast.Constant):
                            bindings.append(f"`{key.value}` {desc.value}")
        if node.name not in TUI_INFO:
            if bindings:
                raise SystemExit(f"appmap: TUI screen {node.name!r} has no curated purpose")
            continue
        rows.append((f"`{node.name}`", f"autofactory/tui.py::{node.name}",
                     ", ".join(bindings) or "—", TUI_INFO[node.name]))
    for name in TUI_INFO:
        if not any(r[0] == f"`{name}`" for r in rows):
            raise SystemExit(f"appmap: curated TUI screen {name!r} vanished from tui.py")
    return rows


# --- Repo tools -------------------------------------------------------------

def tool_rows() -> list[tuple[str, ...]]:
    rows = []
    paths = sorted((REPO / "tools").iterdir())
    paths += sorted(HERE.glob("*.py"))
    for path in paths:
        if not path.is_file() or path.name.startswith("."):
            continue
        rel = path.relative_to(REPO).as_posix()
        purpose = _first_docline(path)
        if not purpose:
            purpose = {
                "tools/README.md": "Index of the repository tools",
                "tools/ci-shard-times.tsv": "Shard timing table for the CI split",
                "tools/recipe-updates-accepted.json": "Recorded accepted recipe-updates findings (test fixture)",
                "tools/refresh-sweep-accepted.json": "Recorded accepted refresh-sweep findings (test fixture)",
                "tools/retire-accepted.json": "Recorded accepted retirement-veto exceptions (retire-select)",
                "tools/gate-37111-design.md": "Design note for the gate-37111 probe",
                "tools/engine-exit-capture.sh": "Capture an engine's exit status and tail",
                "tools/head-boot.sh": "Boot helper used by the head-node recipes",
                "tools/run-arm.sh": "Launch one benchmark arm through sparkrun",
                "tools/upgrade-picom.sh": "In-place Picom upgrade on a node",
            }.get(rel, "—")
        rows.append((f"`{rel}`", purpose))
    return rows


# --- Config -----------------------------------------------------------------

def config_sections() -> list[tuple[str, type]]:
    from autofactory import config as C

    sections = [
        ("server", C.ServerConfig),
        ("paths", C.PathsConfig),
        ("omp", C.OmpConfig),
        ("scheduler", C.SchedulerConfig),
        ("scheduler.intake", C.IntakePolicy),
        ("scheduler.repin", C.RepinLimits),
        ("scheduler.resume_grant", C.ResumeGrantConfig),
        ("scheduler.self_deploy", C.SelfDeployConfig),
        ("scheduler.merge_batch", C.MergeBatchConfig),
        ("scheduler.repair_batch", C.RepairBatchConfig),
        ("sparkrun", C.SparkrunConfig),
        ("github", C.GitHubConfig),
        ("troubleshooting", C.TroubleshootingConfig),
        ("logs", C.LogsConfig),
        ("gates", C.GatesConfig),
        ("resolver", C.ResolverConfig),
        ("budget", C.BudgetConfig),
        ("gc", C.GcConfig),
        ("watch", C.WatchConfig),
        ("watch.decisions", C.WatchDecisionsConfig),
        ("repo_sync", C.RepoSyncConfig),
        ("registry_sync", C.RegistrySyncConfig),
        ("discovery", C.DiscoveryConfig),
        ("cluster", C.ClusterConfig),
        ("nodes[]", C.NodeConfig),
    ]
    # A nested dataclass is its own TOML table and must be listed, so a new
    # section cannot slip in unseen.
    listed = {section for section, _ in sections}
    for section, cls in list(sections):
        hints = typing.get_type_hints(cls)
        for f in dataclasses.fields(cls):
            t = hints.get(f.name)
            if inspect.isclass(t) and dataclasses.is_dataclass(t):
                nested = section + "." + f.name
                if nested not in listed:
                    raise SystemExit(f"appmap: config section [{nested}] is not documented")
    return sections


def _default_text(value: typing.Any) -> str:
    if value is dataclasses.MISSING:
        return "required"
    if isinstance(value, Path):
        text = str(value)
        home = str(Path.home())
        if text.startswith(home):
            text = "~" + text[len(home):]
        return f"`{text}`"
    if value is None:
        return "—"
    if isinstance(value, str):
        return f"`{value}`" if value else "`\"\"`"
    if isinstance(value, (dict, frozenset, set)):
        if not value:
            return "∅"
        return "`" + ", ".join(f"{k}={v}" for k, v in sorted(value.items()) if isinstance(value, dict)) + "`" \
            if isinstance(value, dict) else "`" + ", ".join(sorted(map(str, value))) + "`"
    if isinstance(value, tuple):
        return "(" + ", ".join(str(v) for v in value) + ")"
    return f"`{value}`"


CONFIG_INTERNAL = {("omp", "configured_models"), ("omp", "configured_budgets"), ("omp", "stages")}

# The TOML loader supplies these where the dataclass field is required.
CONFIG_DEFAULT_OVERRIDE = {
    ("paths", "state_dir"): "`~/.local/share/autofactory`",
    ("omp", "binary"): "`omp`",
    ("omp", "default_model"): "`@task`",
    ("cluster", "remote_stage_dir"): "`~/.local/share/autofactory-stage`",
    ("nodes[]", "memory_risky_exclude"): "head only",
    ("registry_sync", "registries"): '`["littlecedar"]`',
}


def config_rows() -> list[tuple[str, ...]]:
    rows = []
    for section, cls in config_sections():
        hints = typing.get_type_hints(cls)
        for f in dataclasses.fields(cls):
            t = hints.get(f.name)
            if inspect.isclass(t) and dataclasses.is_dataclass(t):
                continue
            if (section, f.name) in CONFIG_INTERNAL:
                continue
            if (section, f.name) not in CONFIG_INFO:
                raise SystemExit(f"appmap: config key [{section}] {f.name} has no curated effect")
            if f.default is not dataclasses.MISSING:
                value = f.default
            elif f.default_factory is not dataclasses.MISSING:
                value = f.default_factory()
            else:
                value = dataclasses.MISSING
            default = CONFIG_DEFAULT_OVERRIDE.get((section, f.name), _default_text(value))
            rows.append((f"`[{section}]`", f"`{f.name}`", default, CONFIG_INFO[(section, f.name)]))
    rows.append(("`[omp.stages.<stage>]`", "`model`, `max_cost_usd`, `max_time_s`", "per stage",
                 "Per-stage model pin and ceilings; defaults and the tool allowlist are in the stage table"))
    return rows


# --- Execution paths --------------------------------------------------------

EXEC_PATHS = [
    ("omp stage turn", ("autofactory.omp_runner", "build_command", ""),
     ("autofactory.omp_runner", "run_stage", ""),
     ("autofactory.db", "create_stage_run", "")),
    ("ssh_exec", ("autofactory.ssh", "build_ssh_argv", "SSHClient"),
     ("autofactory.ssh", "run", "SSHClient"),
     ("autofactory.db", "create_stage_run", "")),
    ("sparkrun boot", ("autofactory.executor", "_build_launch_command", "ArmExecutor"),
     ("autofactory.executor", "execute", "ArmExecutor"),
     ("autofactory.benchmarks.receipts", "write_receipt_json", "")),
    ("git branch + PR", ("autofactory.workspace", "commit_and_push", "IsolatedWorkspace"),
     ("autofactory.workspace", "commit_and_push", "IsolatedWorkspace"),
     ("autofactory.db", "append_event", "")),
    ("scheduled sweep", ("autofactory.scheduled", "handler_registry", ""),
     ("autofactory.scheduled", "pass_due", "ScheduledTaskRunner"),
     ("autofactory.db", "append_event", "")),
]


def exec_rows() -> list[tuple[str, ...]]:
    rows = []
    for name, built, runs, ledger in EXEC_PATHS:
        rows.append((
            name,
            f"`{built[1]}` {cite(*built)}",
            f"`{runs[1]}` {cite(*runs)}",
            f"`{ledger[1]}` {cite(*ledger)}",
        ))
    return rows


# --- Invariants -------------------------------------------------------------

def invariant_rows() -> list[tuple[str, ...]]:
    return [(rule, f"`{symbol}` {cite(module, symbol)}") for rule, (module, symbol) in INVARIANTS]


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------

SECTIONS: list[tuple[str, str, tuple[str, ...], typing.Callable[[], list[tuple[str, ...]]]]] = [
    ("cli", "CLI", ("Command", "Flags", "R/W"), cli_rows),
    ("api", "HTTP API", ("Method", "Path", "Handler", "Writes"), api_rows),
    ("urlconf", "Board routes", ("Path", "Name", "View", "CSRF", "Writes"), urlconf_rows),
    ("pages", "Web UI pages", ("Page", "Path", "View", "Shows", "Nav", "API", "Writes"), page_rows),
    ("stages", "Pipeline stages", ("Stage", "Prompt", "Tools", "Budget", "Handler", "Autonomy", "Produces"), stage_rows),
    ("exec", "Execution paths", ("Path", "Command built at", "Runs at", "Ledger"), exec_rows),
    ("tasks", "Scheduled tasks", ("Task", "Interval", "Handler", "Calls", "Spend", "Nodes"), scheduled_rows),
    ("tables", "Persistence", ("Table", "Purpose", "Owner"), table_rows),
    ("tui", "TUI screens", ("Screen", "Cite", "Keys", "Purpose"), tui_rows),
    ("tools", "Repo tools", ("Path", "Purpose"), tool_rows),
    ("config", "Config", ("Section", "Key", "Default", "Effect"), config_rows),
    ("invariants", "Invariants", ("Rule", "Cite"), invariant_rows),
]


def doc_rows(text: str, section_id: str) -> list[tuple[str, ...]]:
    begin = BEGIN.format(id=section_id)
    end = END.format(id=section_id)
    if begin not in text or end not in text:
        raise SystemExit(f"appmap: document has no {section_id} markers")
    body = text.split(begin, 1)[1].split(end, 1)[0]
    rows = []
    for line in body.splitlines():
        if not line.startswith("|") or line.startswith("|---") or line.startswith("| ---"):
            continue
        if line.startswith("| ") and "|" in line[2:]:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if cells and cells[0] in {h for _, _, headers, _ in SECTIONS for h in headers[:1]}:
                continue
            rows.append(tuple(cells))
    return rows


def _row_label(row: tuple[str, ...]) -> str:
    """The row's most identifying cell: a route path, else its first cell."""
    for cell in row[:2]:
        if cell.startswith("`/") or cell.startswith("`"):
            return cell
    return row[0]


def check_doc(text: str, model: dict[str, list[tuple[str, ...]]]) -> list[str]:
    errors = []
    for sid, title, headers, _ in SECTIONS:
        expected = _table(headers, model[sid])
        begin, end = BEGIN.format(id=sid), END.format(id=sid)
        if begin not in text or end not in text:
            errors.append(f"{title}: no markers in the document")
            continue
        actual_block = text.split(begin, 1)[1].split(end, 1)[0].strip().splitlines()
        if actual_block[:len(expected)] != expected or len(actual_block) != len(expected):
            got = doc_rows(text, sid)
            want_rows = [tuple(c.strip() for c in r) for r in model[sid]]
            missing = [_row_label(r) for r in want_rows if r not in got]
            extra = [_row_label(r) for r in got if r not in want_rows]
            detail = []
            if missing:
                detail.append("missing: " + ", ".join(missing[:8]))
            if extra:
                detail.append("not in code: " + ", ".join(extra[:8]))
            first = next(
                (f"line {idx + 1}: expected {a!r} got {b!r}"
                 for idx, (a, b) in enumerate(zip(expected, actual_block)) if a != b),
                f"row count {len(actual_block)} != {len(expected)}",
            )
            errors.append(f"{title}: {first}" + (" (" + "; ".join(detail) + ")" if detail else ""))
    return errors


def collect_model() -> dict[str, list[tuple[str, ...]]]:
    return {sid: reader() for sid, _, _, reader in SECTIONS}


def write(doc: Path, model: dict[str, list[tuple[str, ...]]]) -> None:
    text = doc.read_text(encoding="utf-8")
    for sid, *_ in SECTIONS:
        begin, end = BEGIN.format(id=sid), END.format(id=sid)
        if begin not in text or end not in text:
            raise SystemExit(f"appmap: {doc} has no {sid} markers; add them first")
        head, rest = text.split(begin, 1)
        _, tail = rest.split(end, 1)
        header = next(h for s, _, h, _ in SECTIONS if s == sid)
        block = "\n".join([begin, "", *_table(header, model[sid]), end])
        text = head + block + tail
    doc.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate and verify APPMAP.md")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true", help="exit 1 unless the doc matches the tree")
    group.add_argument("--write", action="store_true", help="regenerate the tables between markers")
    parser.add_argument("--doc", default=str(DOC), help="document to read or write")
    args = parser.parse_args(argv)

    doc = Path(args.doc)
    if args.write:
        model = collect_model()
        write(doc, model)
        print(f"appmap: wrote {doc}: " + ", ".join(f"{sid}={len(rows)}" for sid, rows in model.items()))
        return 0
    if not doc.is_file():
        print(f"appmap: missing {doc}", file=sys.stderr)
        return 1
    errors = check_doc(doc.read_text(encoding="utf-8"), collect_model())
    if errors:
        for error in errors:
            print(f"appmap: {error}", file=sys.stderr)
        return 1
    print(f"appmap: ok -- {doc} matches the tree")
    return 0


if __name__ == "__main__":
    sys.exit(main())
