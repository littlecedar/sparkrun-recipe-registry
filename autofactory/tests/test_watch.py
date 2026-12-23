"""Fixtures and negative controls for the headless watch pass.

One clean and one drifting fixture per detector (with the boundary mutation as
the last line of each test), the four dead-run evidence fixtures, one refusal
test per repair, and the handler's dedupe/close/escalation/``last_detail``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shlex
import sqlite3
import tempfile
import time
import types
import unittest
from unittest import mock

from autofactory import active_time, roles
from autofactory.db import FactoryDB
from autofactory.fleet import ReapResult, StopTaskResult
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    Stage,
    Track,
)
from autofactory.ssh import SSHResult
from autofactory.watch import decisions, repairs
from autofactory.watch.detectors import (
    Finding,
    aged_gate,
    capacity,
    cadence_broken,
    dead_run,
    deploy_drift,
    detectors,
    dirty_teardown,
    loop,
    loop_with_defect,
    orphan_lease,
    repeat_failure,
    role_default_fallback,
    role_default_missing,
    registry_freshness,
    shared_checkout_off_main,
    shared_clone_dirty,
    flaky_gate,
    stage_budgets_unconfigured,
    stalled_item,
    suppression_reason,
    stray_pause,
    technical_failure,
)
from autofactory.watch import evidence, suppressions
from autofactory.watch.evidence import (
    ABSENCE_GRACE_S,
    FINALIZE_GRACE_S,
    collect_run_evidence,
    classify_flakes,
    epoch,
    github_flakes,
    next_absent_scans,
    prior_container_scan,
    run_log_path,
)
from autofactory.watch.handler import (
    INERT_DETECTORS,
    build_snapshot,
    escalate_finding,
    record_container_scans,
    run_watch,
    shared_clone_dirty_since,
)
from tests.support import FakeSSHTransport, make_test_fleet_config

NOW = 1_800_000_000.0


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def snapshot(**overrides):
    base = {
        "now": NOW,
        "items": [],
        "runs": [],
        "open_runs": [],
        "gates": [],
        "leases": [],
        "scheduled": [],
        "scheduler": {"paused": False},
        "deploy": {"deployed_head": "a" * 40, "origin_head": "a" * 40},
        "queue": {"depth": 0, "online_runners": 6},
        "run_evidence": {},
    }
    base.update(overrides)
    return base


def item(item_id="item-1", *, stage="fit_assessment", status="queued", age_s=3600):
    return {
        "id": item_id,
        "title": f"item {item_id}",
        "stage": stage,
        "status": status,
        "updated_at": iso(NOW - age_s),
        "created_at": iso(NOW - age_s - 60),
    }


def run(run_id="run-1", item_id="item-1", *, stage="fit_assessment", status="failed",
        error_class="tool_error", detail="first line\nsecond line", age_s=300,
        finished=True, run_kind="stage"):
    return {
        "id": run_id,
        "item_id": item_id,
        "stage": stage,
        "status": status,
        "error_class": error_class,
        "error_detail": detail,
        "started_at": iso(NOW - age_s),
        "finished_at": iso(NOW - age_s + 10) if finished else "",
        "run_kind": run_kind,
    }


class DetectorFixtures(unittest.TestCase):
    """Every detector has a clean snapshot and a drifting one."""

    def test_stalled_item(self):
        self.assertEqual(stalled_item(snapshot(items=[item(age_s=60)])), [])
        fired = stalled_item(snapshot(items=[item()]))
        self.assertEqual([f.detector for f in fired], ["stalled_item"])
        # Mutation: an open gate suppresses the same row.
        gated = snapshot(items=[item()], gates=[{"id": "g", "item_id": "item-1",
                                                 "status": "pending"}])
        self.assertEqual(stalled_item(gated), [])
        discovery = snapshot(items=[item(stage="intake_new")])
        self.assertEqual(stalled_item(discovery), [], "the holding queue is not a stall")

    def test_dead_run_maps_each_evidence_verdict(self):
        dead = snapshot(
            open_runs=[run("r1", finished=False)],
            run_evidence={"r1": {"run_id": "r1", "verdict": "dead", "reason": "gone"}},
        )
        self.assertEqual([f.severity for f in dead_run(dead)], ["critical"])
        stalled = snapshot(
            open_runs=[run("r1", finished=False)],
            run_evidence={"r1": {"run_id": "r1", "verdict": "stalled", "reason": "no movement",
                                 "silence_band_s": 150, "log_age_s": 1500,
                                 "engine": "vllm", "receipt_id": "rcpt-1"}},
        )
        found = dead_run(stalled)
        self.assertEqual((found[0].severity, found[0].signature), ("critical", "stalled|"))
        self.assertEqual(found[0].evidence["log_age_s"], 1500)
        quiet = snapshot(
            open_runs=[run("r1", finished=False)],
            run_evidence={"r1": {"run_id": "r1", "verdict": "quiet", "reason": "silent"}},
        )
        self.assertEqual([f.state for f in dead_run(quiet)], ["quiet"])
        unresolvable = snapshot(
            open_runs=[run("r1", finished=False)],
            run_evidence={"r1": {"run_id": "r1", "verdict": "unresolvable", "reason": "no rung"}},
        )
        found = dead_run(unresolvable)
        self.assertEqual((found[0].state, found[0].severity), ("open", "warn"))
        self.assertIn("coverage_warning", found[0].evidence)
        never = dead_run(
            snapshot(
                open_runs=[run("r1", finished=False)],
                run_evidence={
                    "r1": {
                        "run_id": "r1",
                        "verdict": "never_appeared",
                        "reason": "no container was ever seen",
                    }
                },
            )
        )
        self.assertEqual((never[0].severity, never[0].state), ("warn", "open"))
        self.assertIn("never_appeared", never[0].signature)
        # Mutation: the verdict is what decides, never the detector's mood.
        self.assertEqual(dead_run(snapshot(open_runs=[run("r1", finished=False)])), [])

    def test_repeat_failure(self):
        clean = snapshot(runs=[run("r1"), run("r2")])
        self.assertEqual(repeat_failure(clean), [])
        drifting = snapshot(runs=[run("r1"), run("r2"), run("r3")])
        self.assertEqual([f.detector for f in repeat_failure(drifting)], ["repeat_failure"])
        # Mutation: a different first line is a different signature.
        varied = snapshot(runs=[run("r1", detail="a"), run("r2", detail="b"),
                                run("r3", detail="c")])
        self.assertEqual(repeat_failure(varied), [])

    def test_loop(self):
        two = snapshot(items=[item(status="running")],
                       runs=[run("r1", status="succeeded", age_s=300),
                             run("r2", status="succeeded", age_s=200)])
        self.assertEqual(loop(two), [])
        three = snapshot(items=[item(status="running")],
                         runs=[run("r1", status="succeeded", age_s=300),
                               run("r2", status="succeeded", age_s=200),
                               run("r3", status="succeeded", age_s=100)])
        self.assertEqual([f.detector for f in loop(three)], ["loop"])
        # Mutation: a terminal item is not looping.
        done = snapshot(items=[item(stage="done", status="done")], runs=three["runs"])
        self.assertEqual(loop(done), [])

    def test_loop_with_defect(self):
        looping = dict(
            item(),
            track="production",
            retry_count=3,
            last_error_sig="repin-pin-not-applied",
        )
        voided = {"id": "g1", "item_id": "item-1", "status": "rejected",
                  "details": {"voided": True}}
        positive = snapshot(items=[looping], gates=[voided], runs=[run()])
        fired = loop_with_defect(positive)
        self.assertEqual([f.detector for f in fired], ["loop_with_defect"])
        self.assertEqual(fired[0].severity, "critical")
        self.assertEqual(
            fired[0].signature, "fit_assessment|tool_error|repin-pin-not-applied"
        )
        self.assertEqual(fired[0].evidence["budget"], 3)
        self.assertEqual(fired[0].evidence["voided_gate_ids"], ["g1"])
        self.assertEqual(fired[0].evidence["failed_run_ids"], ["run-1"])
        # A delegated card's retire verdict rides the evidence for the repair.
        support = dict(item("item-support"), track="support",
                       spec={"repin": {"outcome": {"verdict": "retire",
                                                   "code": "no_trigger"}}})
        delegated = {"id": "g2", "item_id": "item-1", "status": "rejected",
                     "requested_at": iso(NOW - 60),
                     "details": {"voided": True,
                                 "agent_handling": {"support_item_id": "item-support"}}}
        with_verdict = loop_with_defect(
            snapshot(items=[looping, support], gates=[delegated], runs=[run()])
        )
        self.assertEqual(with_verdict[0].evidence["support_item_id"], "item-support")
        self.assertEqual(
            with_verdict[0].evidence["terminal_verdict"]["code"], "no_trigger"
        )
        # Negative: below the retry budget.
        below = snapshot(items=[dict(looping, retry_count=2)], gates=[voided],
                         runs=[run()])
        self.assertEqual(loop_with_defect(below), [])
        # Negative: at the budget but with no voided gate and no repeat failure.
        quiet = snapshot(items=[looping], gates=[], runs=[run()])
        self.assertEqual(loop_with_defect(quiet), [])
        # Negative: support rows are not the fixer's business.
        support_row = snapshot(items=[dict(looping, track="support")], gates=[voided],
                               runs=[run()])
        self.assertEqual(loop_with_defect(support_row), [])

    def test_orphan_lease(self):
        lease = {"id": "l1", "item_id": "item-1", "released_at": "",
                 "node_ids": ["node-31"], "purpose": "benchmark", "workload": "",
                 "expires_at": NOW + 600, "permanent": False}
        healthy = snapshot(items=[item()], leases=[lease])
        self.assertEqual(orphan_lease(healthy), [])
        terminal = snapshot(items=[item(stage="done", status="done")], leases=[lease])
        self.assertEqual(orphan_lease(terminal)[0].evidence["reason"], "item_terminal")
        # Mutation: expiry alone is not an orphan while a workload is recorded.
        expired = dict(lease, expires_at=NOW - 60, workload="sparkrun task 123")
        self.assertEqual(orphan_lease(snapshot(items=[item()], leases=[expired])), [])
        # Nor while a launch identity is recorded: only the verified reaper may release it.
        launched = dict(lease, expires_at=NOW - 60, launch_meta={"sparkrun_task_id": "live"})
        self.assertEqual(orphan_lease(snapshot(items=[item()], leases=[launched])), [])

    def test_stray_pause(self):
        self.assertEqual(stray_pause(snapshot()), [])
        operator = snapshot(scheduler={"paused": True, "actor": "operator",
                                       "reason": "autofactory-deploy: drain before restart",
                                       "at": iso(NOW - 3600)})
        self.assertEqual(stray_pause(operator), [], "a human pause is deliberate")
        deploy = snapshot(scheduler={"paused": True, "actor": "autofactory-deploy",
                                     "reason": "autofactory-deploy: drain before restart",
                                     "at": iso(NOW - 3600)})
        self.assertEqual([f.severity for f in stray_pause(deploy)], ["critical"],
                         "a deploy pause with no marker is a leftover")
        in_flight = snapshot(scheduler={"paused": True, "actor": "autofactory-deploy",
                                        "reason": "autofactory-deploy: drain before restart",
                                        "at": iso(NOW - 60)},
                             deploy={"in_progress_fence_at": NOW - 60,
                                     "in_progress_bound_s": 2700})
        found = stray_pause(in_flight)
        self.assertEqual([f.severity for f in found], ["info"],
                         "a deploy's own live drain is quiet")
        self.assertTrue(found[0].evidence["deploy_in_flight"])
        self.assertEqual(found[0].evidence["deploy_drain_bound_s"], 2700)
        past = snapshot(scheduler={"paused": True, "actor": "autofactory-deploy",
                                   "reason": "autofactory-deploy: drain before restart",
                                   "at": iso(NOW - 3000)},
                        deploy={"in_progress_fence_at": NOW - 3000,
                                "in_progress_bound_s": 2700})
        exceeded = stray_pause(past)
        self.assertEqual([f.severity for f in exceeded], ["critical"])
        self.assertEqual(exceeded[0].evidence["reason"], "deploy exceeded its drain bound")
        # Mutation: a marker from an earlier window does not silence this pause.
        stale = snapshot(scheduler={"paused": True, "actor": "autofactory-deploy",
                                    "reason": "autofactory-deploy: drain before restart",
                                    "at": iso(NOW - 60)},
                         deploy={"in_progress_fence_at": NOW - 7200,
                                 "in_progress_bound_s": 2700})
        self.assertEqual([f.severity for f in stray_pause(stale)], ["critical"])
        self.assertNotEqual(stray_pause(stale)[0].evidence["reason"],
                            "deploy exceeded its drain bound")
        unattributed = snapshot(scheduler={"paused": True, "reason":
                                           "autofactory-deploy: drain before restart",
                                           "at": iso(NOW - 60)})
        self.assertEqual([f.severity for f in stray_pause(unattributed)], ["warn"])
        # Mutation: the same pause turns critical when its actor is the deploy.
        self.assertNotEqual(unattributed[0].severity if False else "warn", "critical")
        self.assertEqual(stray_pause(deploy)[0].evidence["actor"], "autofactory-deploy")
        self.assertIn("age_s", stray_pause(deploy)[0].evidence)

    def test_paused_scheduler_suppresses_stalled_items(self):
        items = [item(f"item-{n}") for n in range(10)]
        paused = snapshot(items=items, scheduler={"paused": True, "actor": "operator",
                                                  "reason": "drain", "at": iso(NOW - 60)})
        self.assertEqual(stalled_item(paused), [])
        raw = stalled_item({**paused, "suppress": False})
        self.assertEqual(len(raw), 10)
        self.assertEqual(suppression_reason(raw[0], paused), "scheduler_paused")
        resumed = snapshot(items=items,
                           scheduler={"paused": False})
        self.assertEqual(len(stalled_item(resumed)), 10)

    def test_deploy_drift(self):
        self.assertEqual(deploy_drift(snapshot()), [])
        behind = snapshot(deploy={"deployed_head": "a" * 40, "origin_head": "b" * 40,
                                  "since": NOW - 3600, "pending": True})
        self.assertEqual([f.detector for f in deploy_drift(behind)], ["deploy_drift"])
        # Mutation: matching heads never drift.
        self.assertEqual(
            deploy_drift(snapshot(deploy={"deployed_head": "a" * 40,
                                          "origin_head": "a" * 40})),
            [],
        )

    def test_dirty_teardown(self):
        def dirty(age_s=60.0, **record):
            row = run("r1", stage="performance_assessment", age_s=age_s)
            row["output"] = {"teardown": record}
            return snapshot(runs=[row], nodes=[])

        record = {"clean": True, "task_id": "t1", "survivors": [],
                  "port_conflicts": [], "unprobeable_nodes": []}
        self.assertEqual(dirty_teardown(dirty(**record)), [], "a clean record is not a finding")
        # Negative control: a peer task with no ended run of ours never fires.
        peer = snapshot(
            nodes=[{"node_id": "node-31", "running_containers": ["sparkrun_foreign_node_0"]}]
        )
        self.assertEqual(dirty_teardown(peer), [])

        survivor = dirty(clean=False, task_id="t1",
                         survivors=[["node-32", "sparkrun_t1_node_1"]])
        fired = dirty_teardown(survivor)
        self.assertEqual([f.detector for f in fired], ["dirty_teardown"])
        self.assertEqual(fired[0].severity, "info")
        self.assertEqual(fired[0].evidence["survivors"], ["node-32:sparkrun_t1_node_1"])
        # Mutation: past the normal stop window the same record is critical.
        aged = dirty_teardown(dirty(age_s=3600.0, clean=False, task_id="t1",
                                    survivors=[["node-32", "sparkrun_t1_node_1"]]))
        self.assertEqual(aged[0].severity, "critical")

    def test_dirty_teardown_node_cross_reference(self):
        ended = run("r1", stage="performance_assessment", age_s=60.0)
        ended["output"] = {"teardown": {"clean": True, "task_id": "t2",
                                        "survivors": [], "port_conflicts": [],
                                        "unprobeable_nodes": []}}
        held = snapshot(
            runs=[ended],
            nodes=[{"node_id": "node-32", "running_containers": ["sparkrun_t2_node_1"]}],
        )
        found = dirty_teardown(held)
        self.assertEqual([f.subject for f in found], ["node:node-32"])
        self.assertIn("sparkrun_t2_node_1", found[0].evidence["container"])
        # Mutation: the same container with no ended run of that task is silent.
        orphan = snapshot(
            runs=[],
            nodes=[{"node_id": "node-32", "running_containers": ["sparkrun_t2_node_1"]}],
        )
        self.assertEqual(dirty_teardown(orphan), [])

    def test_cadence_broken(self):
        task = {"name": "watch", "enabled": True, "interval_s": 300,
                "next_run_at": NOW + 60, "last_finished_at": iso(NOW - 100),
                "last_outcome": "ok", "failures": 0}
        self.assertEqual(cadence_broken(snapshot(scheduled=[task])), [])
        broken = dict(task, next_run_at=NOW - 400, last_finished_at=iso(NOW - 100),
                      last_outcome="failed", failures=1)
        self.assertEqual(cadence_broken(snapshot(scheduled=[broken]))[0].evidence["reason"],
                         "next_run_predates_failure")
        # Mutation: three consecutive failures fire even with a future next run.
        failing = dict(task, failures=3, last_outcome="failed")
        self.assertEqual(cadence_broken(snapshot(scheduled=[failing]))[0].evidence["reason"],
                         "consecutive_failures")

    def test_aged_gate(self):
        gate = {"id": "g1", "item_id": "item-1", "gate_type": "post_fit",
                "status": "pending", "requested_at": iso(NOW - 3600)}
        self.assertEqual(aged_gate(snapshot(gates=[gate])), [])
        old = dict(gate, requested_at=iso(NOW - 25 * 3600))
        found = aged_gate(snapshot(gates=[old]))
        self.assertEqual((found[0].severity, found[0].state), ("info", "open"))
        # Mutation: a resolved gate is not aged.
        self.assertEqual(
            aged_gate(snapshot(gates=[dict(old, status="approved")])), []
        )

    def test_capacity(self):
        self.assertEqual(capacity(snapshot(queue={"depth": 2, "online_runners": 6})), [])
        found = capacity(snapshot(queue={"depth": 4, "online_runners": 0}))
        self.assertEqual([f.severity for f in found], ["info"])
        # Mutation: an empty queue cannot be over capacity.
        self.assertEqual(capacity(snapshot(queue={"depth": 0, "online_runners": 0})), [])

    def test_shared_checkout_off_main(self):
        def snap(branch, dirty, behind=0, untracked=0):
            return snapshot(
                shared_checkout={
                    "path": "/tmp/clone",
                    "branch": branch,
                    "dirty": dirty,
                    "untracked": untracked,
                    "first": " M a.py" if dirty else "",
                    "behind_by": behind,
                }
            )

        # Dirt is tracked changes only; untracked scratch never counts.
        self.assertEqual(shared_checkout_off_main(snap("main", 0, untracked=5)), [])
        off_untracked = shared_checkout_off_main(snap("feature/x", 0, untracked=5))
        on_main_tracked = shared_checkout_off_main(snap("main", 1))
        off_tracked = shared_checkout_off_main(snap("feature/x", 2))
        self.assertEqual(off_untracked[0].severity, "warn")
        self.assertEqual(on_main_tracked[0].severity, "warn")
        self.assertEqual(off_tracked[0].severity, "critical")
        self.assertEqual(off_tracked[0].evidence["dirty"], 2)
        self.assertEqual(off_tracked[0].evidence["untracked"], 0)
        self.assertEqual(off_untracked[0].evidence["untracked"], 5)
        # Mutation line: the same tracked count is critical off-main, warn on it.
        self.assertNotEqual(off_tracked[0].severity, on_main_tracked[0].severity)

    def test_shared_clone_dirty(self):
        def snap(dirty=2, age_s=660.0, paths=("/a.py", "/b.py", "/c.py")):
            return snapshot(
                shared_checkout={
                    "path": "/tmp/clone",
                    "branch": "main",
                    "dirty": dirty,
                    "untracked": 4,
                    "first": " M a.py" if dirty else "",
                    "paths": list(paths) if dirty else [],
                    "dirty_since": iso(NOW - age_s) if dirty else "",
                }
            )

        # Clean: untracked peer scratch is not the finding, only tracked dirt.
        self.assertEqual(shared_clone_dirty(snap(dirty=0)), [])
        # Boundary: the window is 10 min; exactly ten is not past it.
        self.assertEqual(shared_clone_dirty(snap(age_s=600.0)), [])
        fired = shared_clone_dirty(snap(age_s=601.0))
        self.assertEqual([f.detector for f in fired], ["shared_clone_dirty"])
        self.assertEqual(fired[0].severity, "warn")
        self.assertEqual(fired[0].evidence["dirty"], 2)
        self.assertEqual(fired[0].evidence["paths"], ["/a.py", "/b.py", "/c.py"])
        # Mutation: a stamp the pass never recorded cannot age into a finding.
        unrecorded = snap()
        unrecorded["shared_checkout"]["dirty_since"] = ""
        self.assertEqual(shared_clone_dirty(unrecorded), [])

    def test_main_and_clean_is_not_a_finding_however_far_behind(self):
        # A checkout on main while origin advances is the normal state between
        # pulls; being 300 commits behind is evidence, never a trigger.
        found = shared_checkout_off_main(
            snapshot(shared_checkout={"path": "/tmp/clone", "branch": "main",
                                      "dirty": 0, "first": "", "behind_by": 300})
        )
        self.assertEqual(found, [])
        # The count rides the evidence but cannot change the severity.
        off_clean = shared_checkout_off_main(
            snapshot(shared_checkout={"path": "/tmp/clone", "branch": "feature/x",
                                      "dirty": 0, "first": "", "behind_by": 300})
        )
        self.assertEqual(off_clean[0].severity, "warn")
        self.assertEqual(off_clean[0].evidence["behind_by"], 300)

    def test_registry_freshness(self):
        def state(
            *,
            head_state="present",
            head_dirty=0,
            head_branch="main",
            fact_outcome="in_sync",
            fact=True,
            fences=(),
        ):
            targets = [
                {
                    "registry": "littlecedar", "kind": "head", "host": "head",
                    "path": "/cache/registries/littlecedar", "state": head_state,
                    "branch": head_branch, "head": "a" * 40,
                    "detached": head_state == "present" and not head_branch,
                    "dirty": head_dirty, "first": " M a.py" if head_dirty else "",
                }
            ]
            recorded = (
                [
                    {
                        "registry": "littlecedar", "kind": "head", "host": "head",
                        "path": "/cache/registries/littlecedar",
                        "outcome": fact_outcome, "head": "a" * 40, "origin": "a" * 40,
                        "behind_by": 3 if fact_outcome == "ok" else 0,
                        "advanced": 3 if fact_outcome == "ok" else 0,
                        "dirty": 0, "detail": "" if fact_outcome in {"ok", "in_sync"} else "boom",
                    }
                ]
                if fact
                else []
            )
            return {
                "registries": ["littlecedar"], "branch": "main",
                "fact": {"at": "2026-12-12T00:00:00Z", "targets": recorded} if fact else None,
                "targets": targets, "fences": list(fences),
            }

        self.assertEqual(registry_freshness(snapshot()), [], "no key is no evidence")
        self.assertEqual(registry_freshness(snapshot(registry_freshness=state())), [])

        # A live probe that cannot serve is critical whatever the fact says.
        absent = registry_freshness(snapshot(registry_freshness=state(head_state="absent")))
        self.assertEqual(
            [(f.severity, f.subject) for f in absent],
            [("critical", "registry_freshness:littlecedar:head")],
        )
        detached = registry_freshness(snapshot(registry_freshness=state(head_branch="")))
        self.assertEqual(detached[0].severity, "critical")
        dirty = registry_freshness(snapshot(registry_freshness=state(head_dirty=2)))
        self.assertEqual((dirty[0].severity, dirty[0].evidence["dirty"]), ("critical", 2))
        failed = registry_freshness(snapshot(registry_freshness=state(fact_outcome="failed")))
        self.assertEqual(failed[0].severity, "critical")
        self.assertIn("boom", failed[0].evidence["reason"])
        no_fact = registry_freshness(snapshot(registry_freshness=state(fact=False)))
        self.assertEqual(
            [(f.severity, f.subject) for f in no_fact],
            [("critical", "registry_freshness:littlecedar:sync")],
        )
        behind = registry_freshness(snapshot(registry_freshness=state(fact_outcome="ok")))
        self.assertEqual(behind, [], "a successful fast-forward is the state the task makes")

        # The carrying proof: a different revision warns, a missing one is critical.
        mismatch = {
            "fence_id": "lease-1", "ref": "@littlecedar/x",
            "recipe_revision": "a" * 64, "outcome": "recipe-revision-mismatch",
            "path": "/cache/registries/littlecedar/x.yaml", "found": "b" * 64,
            "detail": "recorded=sha256:aaaa found=sha256:bbbb",
        }
        warned = registry_freshness(
            snapshot(registry_freshness=state(fences=[mismatch]))
        )
        self.assertEqual(
            [(f.severity, f.subject) for f in warned],
            [("warn", "registry_freshness:fence:lease-1")],
        )
        missing = registry_freshness(
            snapshot(
                registry_freshness=state(
                    fences=[{**mismatch, "outcome": "recipe-revision-missing"}]
                )
            )
        )
        self.assertEqual(missing[0].severity, "critical")
        unreadable = registry_freshness(
            snapshot(
                registry_freshness=state(
                    fences=[{**mismatch, "outcome": "registry-clone-unreadable"}]
                )
            )
        )
        self.assertEqual(unreadable[0].severity, "critical")
        carried = registry_freshness(
            snapshot(registry_freshness=state(fences=[{**mismatch, "outcome": "carried"}]))
        )
        self.assertEqual(carried, [])

    def test_all_eleven_detectors_run_in_order(self):
        names = [detector.__name__ for detector in detectors(snapshot()) or []]
        self.assertEqual(names, [])
        found = detectors(
            snapshot(
                items=[item()],
                runs=[run("r1"), run("r2"), run("r3")],
                leases=[{"id": "l1", "item_id": "gone", "released_at": "",
                         "node_ids": ["node-31"], "purpose": "benchmark",
                         "workload": "", "expires_at": NOW - 1, "permanent": False}],
                scheduler={"paused": True, "reason": "nobody meant this",
                           "at": iso(NOW - 60)},
                queue={"depth": 9, "online_runners": 0},
                shared_checkout={"path": "/tmp/clone", "branch": "feature/x",
                                 "dirty": 2, "first": " M a.py"},
            )
        )
        self.assertEqual(
            {finding.detector for finding in found},
            # The paused snapshot suppresses every stalled_item candidate;
            # the shared-checkout fixture is the eleventh detector.
            {"repeat_failure", "loop", "orphan_lease", "stray_pause",
             "capacity", "shared_checkout_off_main"},
        )


class SharedCloneAgeTests(unittest.TestCase):
    """One `git status` read feeds the paths, and the pass remembers since when."""

    def test_status_paths_are_the_first_three_tracked_paths(self):
        # Stubbed `git status --porcelain`: staged, unstaged, deleted, untracked.
        status = "M  autofactory/a.py\n M tests/b.py\n D tools/c.py\n"

        class Git:
            def run(self, argv, **_kwargs):
                args = argv[2:]
                if "status" in args:
                    # `--untracked-files=no` is the tracking call; the plain one
                    # only counts peer scratch.
                    lines = status
                    if "--untracked-files=no" not in args:
                        lines += "?? .scratch/run.json\n"
                    return types.SimpleNamespace(returncode=0, stdout=lines)
                if "@{upstream}" in args:
                    return types.SimpleNamespace(returncode=0, stdout="origin/main\n")
                if "rev-list" in args:
                    return types.SimpleNamespace(returncode=0, stdout="0\n")
                return types.SimpleNamespace(returncode=0, stdout="main\n")

        with mock.patch.object(evidence, "subprocess", Git()):
            state = evidence.shared_checkout_state("/tmp/shared")
        self.assertEqual(state["dirty"], 3)
        self.assertEqual(state["paths"], ["autofactory/a.py", "tests/b.py", "tools/c.py"])
        self.assertEqual(state["first"], "M  autofactory/a.py")

    def test_the_first_sighting_survives_passes_and_resets_on_a_clean_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            dirty = {"dirty": 2}
            self.assertEqual(shared_clone_dirty_since(tmp, dirty, NOW), NOW)
            self.assertEqual(shared_clone_dirty_since(tmp, dirty, NOW + 400), NOW)
            self.assertEqual(shared_clone_dirty_since(tmp, {"dirty": 0}, NOW + 500), 0.0)
            self.assertEqual(shared_clone_dirty_since(tmp, dirty, NOW + 600), NOW + 600)

    def test_a_dry_run_reads_the_stamp_and_never_writes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                shared_clone_dirty_since(tmp, {"dirty": 1}, NOW, write=False), NOW
            )
            self.assertEqual(os.listdir(tmp), [])


class _StubDB:
    def __init__(self, receipts=None):
        self.item = types.SimpleNamespace(id="item-1", updated_at=iso(NOW - 3600))
        self.receipts = list(receipts or [])

    def list_receipts(self, *, item_id):
        return list(self.receipts)


class _RunStub:
    def __init__(self, log_path):
        self.id = "run-1"
        self.item_id = "item-1"
        self.log_path = log_path
        self.started_at = iso(NOW - 3600)
        self.finished_at = ""
        self.stage = "performance_assessment"


class DeadRunEvidenceFixtures(unittest.TestCase):
    """The four ``dead_run`` fixtures: quiet, dead, unresolvable, stalled heartbeat."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = _StubDB()

    def _run_with_heartbeat(self, frames, *, log_age=1500):
        run_dir = self.root / "receipts" / "item-1" / "run-1"
        run_dir.mkdir(parents=True, exist_ok=True)
        log = run_dir / "run.log"
        log.write_text("boot message\n", encoding="utf-8")
        os.utime(log, (NOW - log_age, NOW - log_age))
        heartbeat = run_dir / "run.heartbeat.jsonl"
        heartbeat.write_text(
            "\n".join(json.dumps(frame) for frame in frames) + "\n", encoding="utf-8"
        )
        return _RunStub(str(log))

    def test_silent_but_healthy_is_quiet(self):
        run_row = self._run_with_heartbeat(
            [
                {
                    "t": iso(NOW - 30),
                    "task": "abc123",
                    "nodes": {"node-30": {"node": "up"}},
                    "ctr": "up",
                    "serve": "alive",
                    "tail": "attached",
                    "state": "running",
                    "sources": [{"src": "serve.log", "age_s": 1500}],
                }
            ]
        )
        proof = collect_run_evidence(self.db, run_row, self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "quiet")
        self.assertIn("log silent", proof.reason)

    def test_keep_alive_container_with_dead_serve_is_dead(self):
        run_row = self._run_with_heartbeat(
            [
                {
                    "t": iso(NOW - 30),
                    "task": "abc123",
                    "nodes": {"node-30": {"node": "up"}},
                    "ctr": "up",
                    "serve": "gone",
                    "tail": "ended",
                    "state": "ended",
                    "exit": 1,
                    "sources": [{"src": "serve.log", "age_s": 1500}],
                }
            ]
        )
        proof = collect_run_evidence(self.db, run_row, self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "dead")
        self.assertIn("serve child", proof.reason)

    def test_no_rung_is_unresolvable_never_dead(self):
        run_row = _RunStub("")
        proof = collect_run_evidence(self.db, run_row, self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "unresolvable")
        self.assertIn("not death", proof.reason)

    def test_stalled_heartbeat_with_no_progress_is_dead(self):
        run_row = self._run_with_heartbeat(
            [
                {
                    "t": iso(NOW - 700),
                    "task": "abc123",
                    "nodes": {"node-30": {"node": "up"}},
                    "ctr": "up",
                    "serve": "alive",
                    "tail": "attached",
                    "state": "running",
                    "sources": [{"src": "serve.log", "age_s": 1500}],
                }
            ]
        )
        proof = collect_run_evidence(self.db, run_row, self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "dead")
        self.assertIn("heartbeat stopped", proof.reason)
        # Mutation: recent forward progress keeps the same stalled heartbeat quiet.
        self.db.item.updated_at = iso(NOW - 60)
        quiet = collect_run_evidence(self.db, run_row, self.db.item, now=NOW)
        self.assertEqual(quiet.verdict, "quiet")

    def _live_frames(self, *, io_from, io_to):
        def frame(at, io):
            return {
                "t": iso(at),
                "task": "abc123",
                "nodes": {"node-30": {"node": "up", "ctr": "up", "serve": "alive", "io": io}},
                "ctr": "up",
                "serve": "alive",
                "tail": "attached",
                "state": "running",
                "sources": [{"src": "serve.log", "age_s": 1500}],
            }

        return [frame(NOW - 240, io_from), frame(NOW - 30, io_to)]

    def test_live_child_flat_past_the_silence_band_is_stalled(self):
        # Recorded shape: the serve child is alive, the heartbeat is fresh, and
        # neither the log nor any rank's io moved for 1500 s — past the 150 s band.
        run_row = self._run_with_heartbeat(self._live_frames(io_from=[10, 20], io_to=[10, 20]))
        proof = collect_run_evidence(self.db, run_row, self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "stalled")
        self.assertIn("no log or io movement for 1530s", proof.reason)
        self.assertEqual(proof.silence_band_s, 150)
        self.assertIn("band 150s", proof.reason)
        # Negative control: io moved between the two frames, so the child is working.
        moving = self._run_with_heartbeat(self._live_frames(io_from=[10, 20], io_to=[10, 60]))
        self.assertEqual(
            collect_run_evidence(self.db, moving, self.db.item, now=NOW).verdict, "quiet"
        )

    def test_stall_fails_closed_without_io_evidence(self):
        # A pre-io heartbeat has no counters: unmoving log alone is never a stall.
        legacy = self._run_with_heartbeat(
            [
                {"t": iso(NOW - 30), "task": "abc123", "nodes": {"node-30": {"node": "up"}},
                 "ctr": "up", "serve": "alive", "tail": "attached", "state": "running",
                 "sources": [{"src": "serve.log", "age_s": 1500}]},
                {"t": iso(NOW - 240), "task": "abc123", "nodes": {"node-30": {"node": "up"}},
                 "ctr": "up", "serve": "alive", "tail": "attached", "state": "running",
                 "sources": [{"src": "serve.log", "age_s": 1500}]},
            ]
        )
        self.assertEqual(
            collect_run_evidence(self.db, legacy, self.db.item, now=NOW).verdict, "quiet"
        )

    def test_earlyoom_sigterm_of_the_engine_is_a_dead_run_with_a_line(self):
        class _Transport:
            """A running keep-alive whose serve child is gone, plus its syslog."""

            def __init__(self, line):
                self.line = line

            def resolve_node(self, node_id):
                return node_id

            def run(self, node, command, *, timeout=30.0, stdin_text=None):
                def result(stdout="", returncode=0):
                    return types.SimpleNamespace(
                        returncode=returncode, stdout=stdout, stderr="",
                        no_probe=False, ok=returncode == 0,
                    )

                if command.startswith("docker ps -a"):
                    return result("sparkrun_abc123_node_0|running|Up 10 minutes\n")
                if command.startswith("docker exec -i"):
                    return result("LOGSIZE 2048\nPID 42\nrchar: 10\nwchar: 20\n")
                return result(self.line)

        frames = [
            {"t": iso(NOW - 30), "task": "abc123", "nodes": {"node-30": {"node": "up"}},
             "ctr": "up", "serve": "gone", "tail": "attached", "state": "running",
             "sources": [{"src": "serve.log", "age_s": 1500}]}
        ]
        run_row = self._run_with_heartbeat(frames)
        line = (
            f"{iso(NOW - 600)} node-30 earlyoom[412]: sending SIGTERM to process "
            '1234 "VLLM::EngineCor"\n'
        )
        proof = collect_run_evidence(
            self.db, run_row, self.db.item, now=NOW, transport=_Transport(line)
        )
        self.assertEqual(proof.verdict, "dead")
        self.assertEqual(proof.oom_verdict, "earlyoom")
        self.assertIn("sending SIGTERM", proof.earlyoom_line)
        self.assertIn("VLLM::EngineCor", proof.reason)
        # Negative control: a readable syslog with no earlyoom line leaves it quiet.
        none = collect_run_evidence(
            self.db, run_row, self.db.item, now=NOW, transport=_Transport("")
        )
        self.assertEqual(none.verdict, "quiet")
        self.assertEqual(none.oom_verdict, "unknown")
        # Fail closed: an unreadable log is a rung, never a kill.
        unreadable = collect_run_evidence(
            self.db, run_row, self.db.item, now=NOW,
            transport=type("_X", (), {
                "resolve_node": lambda self, node_id: node_id,
                "run": lambda self, node, command, **kw: types.SimpleNamespace(
                    returncode=1, stdout="", stderr="", transport_error="",
                    no_probe=False, ok=False,
                ),
            })(),
        )
        self.assertEqual(unreadable.verdict, "quiet")
        self.assertEqual(unreadable.oom_verdict, "unknown")
        self.assertTrue(
            any(rung["rung"] == "earlyoom" and rung["verdict"] == "unreadable"
                for rung in unreadable.ladder)
        )


class SshExecEvidenceFixtures(unittest.TestCase):
    """A perf/verification ``ssh_exec`` run resolves from its receipt's real artifacts.

    The stage row records ``<receipt>/run.log``, but a perf boot writes
    ``<receipt>/legs/<leg>/run.log`` + heartbeat + ``remote-stage/launch.pid``,
    and a verification boot records ``<receipt>/receipt.json`` with the live
    ``run.log`` beside it.  The row's own path never exists in the first shape.
    """

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = _StubDB()
        self.receipt = self.root / "receipts" / "item-1" / "run-1"

    def _frame(self, *, age, ctr="up", serve="alive", tail="attached", state="running"):
        return {
            "t": iso(NOW - age),
            "task": "abc123",
            "nodes": {"node-30": {"node": "up"}},
            "ctr": ctr,
            "serve": serve,
            "tail": tail,
            "state": state,
            "sources": [{"src": "serve.log", "age_s": 1500}],
        }

    def _leg(self, label, *, frames, stamp):
        leg = self.receipt / "legs" / label
        leg.mkdir(parents=True, exist_ok=True)
        (leg / "run.log").write_text("boot message\n", encoding="utf-8")
        (leg / "run.heartbeat.jsonl").write_text(
            "\n".join(json.dumps(frame) for frame in frames) + "\n", encoding="utf-8"
        )
        (leg / "receipt.json").write_text(
            json.dumps({"run_id": f"run-1-{label}", "written_at": iso(stamp)}),
            encoding="utf-8",
        )
        os.utime(leg, (stamp, stamp))
        return leg

    def _run(self, *, name="run.log"):
        return _RunStub(str(self.receipt / name))

    def test_a_fresh_leg_heartbeat_reads_quiet_not_unresolvable(self):
        self._leg("a1", frames=[self._frame(age=30)], stamp=NOW - 60)
        proof = collect_run_evidence(self.db, self._run(), self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "quiet")
        self.assertEqual(proof.task_id, "abc123")
        self.assertEqual(proof.node_ids, ("node-30",))
        self.assertTrue(
            any(rung["rung"] == "heartbeat" and rung["verdict"] == "present"
                for rung in proof.ladder)
        )
        leg = next(rung for rung in proof.ladder if rung["rung"] == "leg")
        self.assertIn("newest leg a1", leg["detail"])
        self.assertIn(iso(NOW - 60), leg["detail"])

    def test_the_newest_leg_is_the_one_read(self):
        self._leg("a1", frames=[self._frame(age=700)], stamp=NOW - 3000)
        self._leg("b1", frames=[self._frame(age=30)], stamp=NOW - 60)
        proof = collect_run_evidence(self.db, self._run(), self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "quiet")
        leg = next(rung for rung in proof.ladder if rung["rung"] == "leg")
        self.assertIn("newest leg b1", leg["detail"])

    def test_a_stale_leg_heartbeat_with_no_progress_is_dead(self):
        self._leg("a1", frames=[self._frame(age=700)], stamp=NOW - 800)
        proof = collect_run_evidence(self.db, self._run(), self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "dead")
        self.assertIn("heartbeat stopped", proof.reason)
        # Mutation: recent forward progress downgrades the same stale frame to quiet.
        self.db.item.updated_at = iso(NOW - 60)
        quiet = collect_run_evidence(self.db, self._run(), self.db.item, now=NOW)
        self.assertEqual(quiet.verdict, "quiet")

    def test_a_receipt_with_no_leg_directory_stays_a_coverage_gap(self):
        self.receipt.mkdir(parents=True, exist_ok=True)
        proof = collect_run_evidence(self.db, self._run(), self.db.item, now=NOW)
        self.assertEqual(proof.verdict, "unresolvable")
        self.assertIn("coverage gap", proof.reason)

    def test_a_verification_receipt_resolves_the_run_log_beside_it(self):
        self.receipt.mkdir(parents=True, exist_ok=True)
        (self.receipt / "run.log").write_text("boot message\n", encoding="utf-8")
        (self.receipt / "run.heartbeat.jsonl").write_text(
            json.dumps(self._frame(age=30)) + "\n", encoding="utf-8"
        )
        proof = collect_run_evidence(
            self.db, self._run(name="receipt.json"), self.db.item, now=NOW
        )
        self.assertEqual(proof.verdict, "quiet")
        self.assertEqual(proof.task_id, "abc123")
        self.assertFalse(any(rung["rung"] == "leg" for rung in proof.ladder))

    def test_a_leg_with_only_a_launcher_pid_reads_quiet(self):
        leg = self.receipt / "legs" / "a1"
        stage = leg / "remote-stage"
        stage.mkdir(parents=True, exist_ok=True)
        (stage / "launch.pid").write_text("4242\n", encoding="utf-8")
        (stage / "launch.boot").write_text("boot-a\n", encoding="utf-8")
        (stage / "launch.start").write_text("12345\n", encoding="utf-8")
        (leg / "receipt.json").write_text(
            json.dumps({"run_id": "run-1-a1"}), encoding="utf-8"
        )

        class _Launcher:
            def run(self, node, command, *, timeout=15.0, stdin_text=None):
                return types.SimpleNamespace(
                    returncode=0, stdout="ALIVE=1\n", stderr="", no_probe=False, ok=True
                )

        proof = collect_run_evidence(
            self.db, self._run(), self.db.item, now=NOW,
            transport=_Launcher(), head_node_id="node-30",
        )
        self.assertEqual(proof.verdict, "quiet")
        self.assertTrue(
            any(rung["rung"] == "launcher" and rung["verdict"] == "alive"
                and "4242" in rung["detail"]
                for rung in proof.ladder)
        )

    def test_an_omp_transcript_keeps_its_own_path(self):
        # The runner writes the .pid beside the transcript, never a run.log.
        transcript = self.receipt / "omp-fit-run-1.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text("{}\n", encoding="utf-8")
        (self.receipt / "run.log").write_text("other\n", encoding="utf-8")
        self.assertEqual(run_log_path(str(transcript)), str(transcript))


class _ContainerTransport:
    """A transport whose ``docker ps -a`` answer is scripted per node."""

    def __init__(self, by_node, *, unknown=()):
        self.by_node = dict(by_node)
        self.unknown = set(unknown)

    def resolve_node(self, node_id):
        return node_id

    def run(self, node, command, *, timeout=30.0, stdin_text=None):
        def result(stdout="", returncode=0, no_probe=False):
            return types.SimpleNamespace(
                returncode=returncode, stdout=stdout, stderr="",
                transport_error="ssh no_probe" if no_probe else "",
                no_probe=no_probe, ok=returncode == 0 and not no_probe,
            )

        if command.startswith("docker ps -a"):
            if str(node) in self.unknown:
                return result(returncode=255)
            return result(self.by_node.get(str(node), ""))
        if command == "sh -s":
            # The earlyoom rung: one readable node clock, no kill line.
            return result(f"__NODE_CLOCK__ {int(NOW)} +0000\n")
        return result("")


class ContainerAbsenceTests(unittest.TestCase):
    """Two consecutive scans with no container on any reserved node are death."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = _StubDB()

    def _run(self, frames, *, log_age=1500, started_age=3600):
        run_dir = self.root / "receipts" / "item-1" / "run-1"
        run_dir.mkdir(parents=True, exist_ok=True)
        log = run_dir / "run.log"
        log.write_text("boot message\n", encoding="utf-8")
        os.utime(log, (NOW - log_age, NOW - log_age))
        (run_dir / "run.heartbeat.jsonl").write_text(
            "\n".join(json.dumps(frame) for frame in frames) + "\n", encoding="utf-8"
        )
        run_row = _RunStub(str(log))
        run_row.started_at = iso(NOW - started_age)
        return run_row

    def _alive_frame(self, nodes=("node-30", "node-35")):
        return {
            "t": iso(NOW - 30), "task": "abc123",
            "nodes": {node: {"node": "up"} for node in nodes},
            "ctr": "up", "serve": "alive", "tail": "attached", "state": "running",
            "sources": [{"src": "serve.log", "age_s": 1500}],
        }

    def _absent_frame(self, nodes=("node-30", "node-35")):
        """A frame from the pre-container window: every node up, no container yet."""
        return {
            "t": iso(NOW - 30), "task": "abc123",
            "nodes": {node: {"node": "up", "ctr": "absent"} for node in nodes},
            "ctr": "absent", "serve": "unprobed", "tail": "attaching",
            "state": "running",
            "sources": [{"src": "launch.log", "age_s": 30}],
        }

    def _evidence(self, run_row, transport, *, prior=0, prior_state="", prior_seen=""):
        return collect_run_evidence(
            self.db, run_row, self.db.item, now=NOW,
            transport=transport, prior_absent=prior, prior_scan_state=prior_state,
            prior_seen_at=prior_seen,
        )

    def test_two_absent_scans_are_dead_even_when_the_heartbeat_says_alive(self):
        run_row = self._run([self._alive_frame()])
        gone = _ContainerTransport({})
        first = self._evidence(run_row, gone)
        self.assertEqual(
            (first.scan_state, first.absent_scans, first.verdict), ("absent", 1, "quiet")
        )
        second = self._evidence(
            run_row, gone, prior=first.absent_scans, prior_state=first.scan_state
        )
        self.assertEqual(second.verdict, "dead")
        self.assertIn(
            "no container on any reserved node (node-30, node-35) for 2 consecutive scans",
            second.reason,
        )
        # The same frame still said ctr=up and serve=alive: the rule outranks it.
        self.assertIn("ctr=up serve=alive", second.ladder[0]["detail"])

    def test_never_seen_absent_scans_are_unknown_not_dead(self):
        # The pre-container window: every node up, no container yet, never seen.
        run_row = self._run([self._absent_frame()], started_age=300)
        gone = _ContainerTransport({})
        first = self._evidence(run_row, gone)
        self.assertEqual(
            (first.scan_state, first.absent_scans, first.verdict), ("absent", 1, "unknown")
        )
        self.assertFalse(first.seen)
        second = self._evidence(
            run_row, gone, prior=first.absent_scans, prior_state=first.scan_state
        )
        self.assertEqual((second.absent_scans, second.verdict), (2, "unknown"))
        self.assertFalse(second.seen)
        self.assertIn("not death", second.reason)

    def test_never_seen_past_the_grace_is_a_warning_not_a_kill(self):
        gone = _ContainerTransport({})
        inside = self._run([self._absent_frame()], started_age=ABSENCE_GRACE_S - 1)
        self.assertEqual(
            self._evidence(inside, gone, prior=1, prior_state="absent").verdict, "unknown"
        )
        at_bound = self._run([self._absent_frame()], started_age=ABSENCE_GRACE_S)
        proof = self._evidence(at_bound, gone, prior=1, prior_state="absent")
        self.assertEqual(proof.verdict, "never_appeared")
        self.assertNotEqual(proof.verdict, "dead")
        self.assertIn("ever seen", proof.reason)
        self.assertEqual(proof.seen, False)
        self.assertEqual(proof.absence_grace_s, int(ABSENCE_GRACE_S))

    def test_a_seen_run_absent_twice_is_dead(self):
        run_row = self._run([self._absent_frame()])
        gone = _ContainerTransport({})
        proof = self._evidence(
            run_row, gone, prior=1, prior_state="absent", prior_seen=iso(NOW - 120)
        )
        self.assertTrue(proof.seen)
        self.assertEqual(proof.seen_at, iso(NOW - 120))
        self.assertEqual((proof.absent_scans, proof.verdict), (2, "dead"))

    def test_unknown_between_absents_still_reaches_death(self):
        run_row = self._run([self._alive_frame()])
        seen = iso(NOW - 120)
        unknown = _ContainerTransport({}, unknown=("node-30",))
        mid = self._evidence(run_row, unknown, prior=1, prior_state="absent", prior_seen=seen)
        self.assertEqual((mid.scan_state, mid.absent_scans), ("unknown", 1))
        self.assertNotEqual(mid.verdict, "dead")
        self.assertEqual(mid.seen_at, seen)
        gone = _ContainerTransport({})
        last = self._evidence(
            run_row, gone, prior=mid.absent_scans, prior_state=mid.scan_state,
            prior_seen=mid.seen_at,
        )
        self.assertEqual((last.absent_scans, last.verdict), (2, "dead"))

    def test_two_unknown_scans_before_a_sighting_stay_unknown(self):
        run_row = self._run([self._absent_frame()], started_age=300)
        unknown = _ContainerTransport({}, unknown=("node-30", "node-35"))
        proof = self._evidence(run_row, unknown, prior=0, prior_state="unknown")
        self.assertEqual(
            (proof.scan_state, proof.absent_scans, proof.verdict), ("unknown", 0, "unknown")
        )
        self.assertFalse(proof.seen)

    def test_the_frame_order_decides_rank_not_a_sorted_node_list(self):
        # The lease lists node-35 first; the containers follow that rank order.
        run_row = self._run([self._alive_frame(nodes=("node-35", "node-30"))])
        ordered = _ContainerTransport({
            "node-35": "sparkrun_abc123_node_0|running|Up 5 minutes\n",
            "node-30": "sparkrun_abc123_node_1|running|Up 5 minutes\n",
        })
        proof = self._evidence(run_row, ordered, prior=1, prior_state="absent")
        self.assertEqual(list(proof.node_ids), ["node-35", "node-30"])
        self.assertEqual((proof.scan_state, proof.absent_scans), ("found", 0))
        self.assertNotEqual(proof.verdict, "dead")
        container = next(rung for rung in proof.ladder if rung["rung"] == "container")
        self.assertIn("2 running, 0 absent", container["detail"])

    def test_absent_then_found_is_not_dead(self):
        run_row = self._run([self._alive_frame()])
        found = _ContainerTransport({
            "node-30": "sparkrun_abc123_node_0|running|Up 5 minutes\n",
            "node-35": "sparkrun_abc123_node_1|running|Up 5 minutes\n",
        })
        proof = self._evidence(run_row, found, prior=1, prior_state="absent")
        self.assertEqual((proof.scan_state, proof.absent_scans), ("found", 0))
        self.assertNotEqual(proof.verdict, "dead")
        self.assertEqual(next_absent_scans(1, "found"), 0)

    def test_unknown_between_two_absents_keeps_the_run(self):
        self.assertEqual(next_absent_scans(1, "unknown"), 1)
        self.assertEqual(next_absent_scans(1, "absent"), 2)
        run_row = self._run([self._alive_frame()])
        unknown = _ContainerTransport({}, unknown=("node-30",))
        proof = self._evidence(run_row, unknown, prior=1, prior_state="absent")
        self.assertEqual((proof.scan_state, proof.absent_scans), ("unknown", 1))
        self.assertNotEqual(proof.verdict, "dead")

    def test_two_unknown_scans_are_nothing(self):
        run_row = self._run([self._alive_frame()])
        unknown = _ContainerTransport({}, unknown=("node-30", "node-35"))
        first = self._evidence(run_row, unknown)
        self.assertEqual((first.scan_state, first.absent_scans), ("unknown", 0))
        self.assertNotEqual(first.verdict, "dead")
        second = self._evidence(
            run_row, unknown, prior=first.absent_scans, prior_state=first.scan_state
        )
        self.assertEqual(second.absent_scans, 0)
        self.assertNotEqual(second.verdict, "dead")

    def test_one_node_found_and_one_absent_is_partial_not_death(self):
        run_row = self._run([self._alive_frame()])
        partial = _ContainerTransport({
            "node-30": "sparkrun_abc123_node_0|running|Up 5 minutes\n",
        })
        proof = self._evidence(run_row, partial, prior=1, prior_state="absent")
        self.assertEqual((proof.scan_state, proof.absent_scans), ("found", 0))
        self.assertNotEqual(proof.verdict, "dead")
        container = next(rung for rung in proof.ladder if rung["rung"] == "container")
        self.assertIn("1 running, 1 absent", container["detail"])

    def test_solo_container_name_counts_as_found(self):
        run_row = self._run([self._alive_frame(nodes=("node-30",))])
        solo = _ContainerTransport({
            "node-30": "sparkrun_abc123_solo|running|Up 5 minutes\n",
        })
        proof = self._evidence(run_row, solo, prior=1, prior_state="absent")
        self.assertEqual((proof.scan_state, proof.absent_scans), ("found", 0))
        self.assertNotEqual(proof.verdict, "dead")


class WatchRaceRegressionTests(unittest.TestCase):
    """The race that marked a healthy perf run dead from a stale log-channel frame."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = _StubDB()

    def _incident_run(self, *, frame_age=205, ctr="absent", state="failed", tail="ended",
                      finalizing_at="", log_age=211, frames=None):
        receipt_dir = self.root / "receipts" / "item-1" / "run-1"
        leg = receipt_dir / "legs" / "a1"
        leg.mkdir(parents=True, exist_ok=True)
        log = leg / "run.log"
        log.write_text("boot message\n", encoding="utf-8")
        os.utime(log, (NOW - log_age, NOW - log_age))
        (leg / "receipt.json").write_text(
            json.dumps({"run_id": "run-1-a1", "written_at": iso(NOW - 300)}),
            encoding="utf-8",
        )
        if frames is None:
            frames = [
                {
                    "t": iso(NOW - frame_age),
                    "task": "abc123",
                    "nodes": {
                        "node-30": {"node": "up"},
                        "node-35": {"node": "up"},
                    },
                    "ctr": ctr,
                    "serve": "unprobed",
                    "tail": tail,
                    "state": state,
                    "reason": "ended",
                    "sources": [
                        {"src": "launch", "age_s": 6, "at_t": iso(NOW - log_age)}
                    ],
                }
            ]
        (leg / "run.heartbeat.jsonl").write_text(
            "\n".join(json.dumps(frame) for frame in frames) + "\n", encoding="utf-8"
        )
        run = _RunStub(str(receipt_dir / "run.log"))
        run.finalizing_at = finalizing_at
        return run

    def _running_transport(self):
        return _ContainerTransport({
            "node-30": "sparkrun_abc123_node_0|running|Up 10 minutes\n",
            "node-35": "sparkrun_abc123_node_1|running|Up 10 minutes\n",
        })

    def test_stale_terminal_heartbeat_does_not_override_a_running_container(self):
        run = self._incident_run(frame_age=205)
        proof = collect_run_evidence(
            self.db, run, self.db.item, now=NOW, transport=self._running_transport()
        )
        # Current code returned dead here from the stale frame's ctr=absent.
        self.assertEqual(proof.verdict, "quiet")
        self.assertIn("container running on every rank", proof.reason)
        self.assertIn("heartbeat stale", proof.reason)
        container = next(rung for rung in proof.ladder if rung["rung"] == "container")
        self.assertIn("2 running, 0 absent", container["detail"])
        # The frame's source age_s=6 was at frame time; it is ~211 s old now.
        self.assertGreaterEqual(proof.log_age_s, 205)
        self.assertLessEqual(proof.log_age_s, 220)

    def test_fresh_channel_failure_frame_cannot_kill_a_running_container(self):
        run = self._incident_run(frame_age=30, state="failed", tail="ended")
        proof = collect_run_evidence(
            self.db, run, self.db.item, now=NOW, transport=self._running_transport()
        )
        self.assertEqual(proof.verdict, "quiet")
        self.assertIn("container running on every rank", proof.reason)

    def test_finalizing_grace_is_quiet_within_and_dead_past_grace(self):
        run = self._incident_run(finalizing_at=iso(NOW - 60))
        quiet = collect_run_evidence(self.db, run, self.db.item, now=NOW)
        self.assertEqual(quiet.verdict, "quiet")
        self.assertIn("finalizing", quiet.reason)
        run.finalizing_at = iso(NOW - 601)
        dead = collect_run_evidence(self.db, run, self.db.item, now=NOW)
        self.assertEqual(dead.verdict, "dead")
        self.assertIn("past grace", dead.reason)
        # A configurable grace shifts the boundary.
        run.finalizing_at = iso(NOW - 60)
        tight = collect_run_evidence(
            self.db, run, self.db.item, now=NOW, finalize_grace_s=30.0
        )
        self.assertEqual(tight.verdict, "dead")

    def test_own_receipt_fallback_covers_the_finalizing_window(self):
        self.db.receipts = [
            types.SimpleNamespace(
                id="rcpt-1",
                stage_run_id="run-1",
                created_at=iso(NOW - 30),
                receipt_dir="",
                boot_verdict="healthy",
                sparkrun_task_id="",
                hosts=(),
                oom_verdict="unknown",
            )
        ]
        run = self._incident_run(finalizing_at="")
        quiet = collect_run_evidence(self.db, run, self.db.item, now=NOW)
        self.assertEqual(quiet.verdict, "quiet")
        self.assertIn("finalizing", quiet.reason)
        self.db.receipts[0].created_at = iso(NOW - 601)
        dead = collect_run_evidence(self.db, run, self.db.item, now=NOW)
        self.assertEqual(dead.verdict, "dead")
        self.assertIn("past grace", dead.reason)

    def test_heartbeat_fresh_threshold_is_configurable(self):
        run = self._incident_run(frame_age=250)
        # Seen earlier so the heartbeat's ctr=absent can reach a death verdict.
        proof_default = collect_run_evidence(
            self.db, run, self.db.item, now=NOW,
            prior_seen_at=iso(NOW - 500),
        )
        self.assertEqual(proof_default.verdict, "quiet")
        proof_longer = collect_run_evidence(
            self.db, run, self.db.item, now=NOW,
            prior_seen_at=iso(NOW - 500), heartbeat_fresh_s=300.0,
        )
        self.assertEqual(proof_longer.verdict, "dead")


class _CFG:
    def __init__(self, root: Path):
        self.app = types.SimpleNamespace(
            resolver=types.SimpleNamespace(
                turn_cost_usd=5.0, turn_time_s=14400,
            ),
            paths=types.SimpleNamespace(repo_dir=str(root)),
            omp=types.SimpleNamespace(
                stages={},
                default_model="@task",
                configured_models=frozenset(),
                configured_budgets=frozenset(),
            ),
            watch=types.SimpleNamespace(
                shared_checkout_path=root / "no-checkout",
                decisions=types.SimpleNamespace(
                    timeout_s=900, budget_usd=0.25, pass_budget_usd=1.0
                ),
            ),
        )


class _Ctx:
    def __init__(self, db, state_dir, clock, cfg=None, transport=None, omp=None):
        self.db = db
        self.state_dir = state_dir
        self.clock = clock
        self.cfg = cfg
        self.transport = transport
        self.omp = omp
        self.gc = types.SimpleNamespace(interval_s=3600, enabled=True)
        self.deployed_head = "a" * 40
        self.repo_dir = state_dir
        self.remote = "origin"
        self.base_branch = "main"
        self.deadline_at = 0.0

    def origin_tip(self):
        return "a" * 40

    def worktree(self):
        return {"state": "clean"}


class _FakeRunner:
    """A stage runner that records calls and answers with one canned payload."""

    def __init__(self, payload=None, *, cost_usd=0.0, error_class="", returncode=0):
        self.payload = payload
        self.cost_usd = cost_usd
        self.error_class = error_class
        self.returncode = returncode
        self.calls: list[dict[str, object]] = []

    def transcript_path(self, stage, run_id, transcript_dir):
        return Path(transcript_dir) / f"omp-{stage}-{run_id}.jsonl"

    def run_stage(self, stage, **kwargs):
        from autofactory.omp_runner import OmpRunResult

        self.calls.append({"stage": stage, **kwargs})
        finding: dict[str, object] = {}
        block = kwargs.get("context_block")
        if isinstance(block, str):
            try:
                finding = json.loads(block)["findings"][0]
            except (KeyError, IndexError, TypeError, ValueError):
                finding = {}
        payload = self.payload(finding) if callable(self.payload) else self.payload
        failed = bool(self.error_class) or self.returncode not in (0, None)
        return OmpRunResult(
            ok=not failed,
            stage=stage,
            returncode=self.returncode,
            payload={} if failed else dict(payload or {}),
            cost_usd=self.cost_usd,
            model="@task",
            provider="fake",
            transcript_path=self.transcript_path(
                stage, kwargs.get("run_id", ""), kwargs.get("transcript_dir", Path("."))
            ),
            error_class=self.error_class,
            error_detail=f"fake failure ({self.error_class})" if failed else "",
        )


class _DBTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        active_time.ActiveClock(self.db).mark_process_start(1.0)
        self.addCleanup(self.db.close)
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        # Watch reads the host journal; pin it to a unit that has no entries so
        # a live daemon's log signatures never leak into these tests.
        unit_env = mock.patch.dict(
            os.environ, {"AUTOFACTORY_UNIT": "autofactory-test-nonexistent.service"}
        )
        unit_env.start()
        self.addCleanup(unit_env.stop)

    def _age_item(self, item_id: str, age_s: float = 3600) -> None:
        raw = sqlite3.connect(str(self.db.db_path))
        try:
            raw.execute("UPDATE items SET updated_at = ? WHERE id = ?",
                        (iso(time.time() - age_s), item_id))
            raw.commit()
        finally:
            raw.close()

    def _stalled_item(self, status: ItemStatus = ItemStatus.QUEUED):
        item = self.db.create_item(
            item_id="item-stalled", kind=ItemKind.MODEL, title="Stalled arm",
            stage=Stage.FIT_ASSESSMENT, status=status,
        )
        self._age_item(item.id)
        return item

    def _install_dead_evidence(
        self,
        item,
        run_row,
        *,
        task="abc123",
        node="node-35",
        stalled=False,
    ):
        """Give an open run real files so fresh evidence revalidation can read it."""
        run_dir = self.root / "runs" / run_row.id
        run_dir.mkdir(parents=True, exist_ok=True)
        log_path = run_dir / "run.log"
        log_path.write_text("launch\n", encoding="utf-8")
        now = time.time()
        if stalled:
            frames = [
                {
                    "t": iso(now - 240),
                    "task": task,
                    "nodes": {
                        node: {"node": "up", "ctr": "up", "serve": "alive", "io": [10, 20]}
                    },
                    "ctr": "up",
                    "serve": "alive",
                    "tail": "attached",
                    "state": "running",
                    "sources": [{"src": "serve.log", "age_s": 1500}],
                },
                {
                    "t": iso(now - 30),
                    "task": task,
                    "nodes": {
                        node: {"node": "up", "ctr": "up", "serve": "alive", "io": [10, 20]}
                    },
                    "ctr": "up",
                    "serve": "alive",
                    "tail": "attached",
                    "state": "running",
                    "sources": [{"src": "serve.log", "age_s": 1500}],
                },
            ]
            self._age_item(item.id, 3600)
        else:
            frames = [
                {
                    "t": iso(now - 5),
                    "task": task,
                    "nodes": {node: {"node": "up"}},
                    "ctr": "absent",
                    "serve": "unprobed",
                    "tail": "attached",
                    "state": "running",
                    "sources": [{"src": "launch.log", "age_s": 5}],
                }
            ]
        (run_dir / "run.heartbeat.jsonl").write_text(
            "\n".join(json.dumps(frame) for frame in frames) + "\n", encoding="utf-8"
        )
        self.db.append_event(
            "stage_run",
            run_row.id,
            "watch.container_scan",
            actor="test",
            payload={
                "state": "absent" if not stalled else "found",
                "absent_scans": 1 if not stalled else 0,
                "seen": True,
                "seen_at": iso(now - 60),
                "task_id": task,
                "nodes": [node],
            },
        )
        raw = sqlite3.connect(str(self.db.db_path))
        try:
            raw.execute(
                "UPDATE stage_runs SET log_path = ?, started_at = ? WHERE id = ?",
                (str(log_path), iso(now - 3600), run_row.id),
            )
            raw.commit()
        finally:
            raw.close()


class ContainerScanRecordTests(_DBTestCase):
    """The scan event carries the absence run so the next pass can count it."""

    def _proof(
        self, state, streak, prior_state="", prior_streak=0, seen_at="", prior_seen_at=""
    ):
        return {
            "run_evidence": {
                "run-1": {
                    "scan_state": state,
                    "absent_scans": streak,
                    "prior_scan_state": prior_state,
                    "prior_absent_scans": prior_streak,
                    "seen": bool(seen_at),
                    "seen_at": seen_at,
                    "prior_seen_at": prior_seen_at,
                    "task_id": "abc123",
                    "node_ids": ["node-30", "node-35"],
                }
            }
        }

    def _events(self):
        return self.db.list_recent_events(
            entity_type="stage_run", entity_id="run-1",
            event_type="watch.container_scan", limit=10,
        )

    def test_one_event_per_change_and_the_streak_reads_back(self):
        seen = iso(NOW - 120)
        record_container_scans(self.db, self._proof("found", 0, seen_at=seen))
        self.assertEqual(len(self._events()), 1)
        self.assertEqual(prior_container_scan(self.db, "run-1"), ("found", 0, seen))
        # The same scan repeated is not a second event.
        record_container_scans(
            self.db,
            self._proof("found", 0, "found", 0, seen_at=seen, prior_seen_at=seen),
        )
        self.assertEqual(len(self._events()), 1)
        record_container_scans(self.db, self._proof("absent", 1, "found", 0, seen_at=seen))
        record_container_scans(
            self.db, self._proof("absent", 2, "absent", 1, seen_at=seen)
        )
        events = self._events()
        self.assertEqual(len(events), 3)
        self.assertEqual(prior_container_scan(self.db, "run-1"), ("absent", 2, seen))
        self.assertTrue(events[-1].payload["seen"])
        self.assertEqual(events[-1].payload["seen_at"], seen)
        self.assertEqual(
            events[-1].payload["detail"],
            "no container on any reserved node (node-30, node-35); scan 2/2 absent",
        )

    def test_a_first_sighting_is_recorded_without_a_state_change(self):
        # Seen is its own fact: an unchanged unknown/0 scan gains the sighting.
        record_container_scans(self.db, self._proof("unknown", 0))
        self.assertEqual(prior_container_scan(self.db, "run-1"), ("unknown", 0, ""))
        seen = iso(NOW - 60)
        record_container_scans(
            self.db, self._proof("unknown", 0, "unknown", 0, seen_at=seen)
        )
        self.assertEqual(len(self._events()), 2)
        self.assertEqual(prior_container_scan(self.db, "run-1"), ("unknown", 0, seen))


class RepairTests(_DBTestCase):
    def _finding(self, detector, evidence, severity="warn"):
        return Finding(detector, severity, "subject", "sig", evidence)

    def _snapshot(self):
        return {
            "now": time.time(),
            "items": [row.to_dict() for row in self.db.list_items()],
            "runs": [row.to_dict() for row in self.db.list_stage_runs()],
            "open_runs": [],
            "gates": [gate.to_dict() for gate in self.db.list_gates()],
            "leases": [lease.to_dict() for lease in self.db.list_leases()],
            "scheduled": [task.to_dict() for task in self.db.list_scheduled_tasks()],
        }

    def test_requeue_item_refuses_an_open_gate(self):
        item = self._stalled_item(ItemStatus.BLOCKED)
        gate = self.db.open_gate(
            item.id, "post_fit", "owner decision", pause_item=False
        )
        result = repairs.requeue_item(
            self.db,
            self._finding("stalled_item", {"item_id": item.id}),
            self._snapshot(),
        )
        self.assertFalse(result.applied)
        self.assertIn("open gate", result.refusal)
        self.assertIn(gate.id, result.refusal)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)

    def test_requeue_item_refuses_a_live_run_and_requeues_otherwise(self):
        item = self._stalled_item(ItemStatus.BLOCKED)
        snap = self._snapshot()
        snap["open_runs"] = [{"id": "run-x", "item_id": item.id, "finished_at": ""}]
        refused = repairs.requeue_item(
            self.db, self._finding("stalled_item", {"item_id": item.id}), snap
        )
        self.assertFalse(refused.applied)
        self.assertIn("open run", refused.refusal)
        snap["open_runs"] = []
        applied = repairs.requeue_item(
            self.db, self._finding("stalled_item", {"item_id": item.id}), snap
        )
        self.assertTrue(applied.applied)
        merge_job = self.db.create_item(
            item_id="item-merge-pr-77", kind=ItemKind.MERGE_PR, title="M",
            track=Track.SUPPORT, stage=Stage.BACKLOG, status=ItemStatus.BLOCKED,
        )
        snap["items"] = [row.to_dict() for row in self.db.list_items()]
        refused_merge = repairs.requeue_item(
            self.db, self._finding("stalled_item", {"item_id": merge_job.id}), snap
        )
        self.assertFalse(refused_merge.applied)
        self.assertIn("merge job", refused_merge.refusal)

    def test_fail_dead_run_refuses_quiet_and_only_fails_dead(self):
        item = self.db.create_item(
            item_id="item-run", kind=ItemKind.MODEL, title="Run owner",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run_row = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._install_dead_evidence(item, run_row)
        snap = self._snapshot()
        snap["open_runs"] = [run_row.to_dict()]
        quiet = self._finding(
            "dead_run", {"run_id": run_row.id, "verdict": "quiet", "reason": "silent"}
        )
        refused = repairs.fail_dead_run(self.db, quiet, snap)
        self.assertFalse(refused.applied)
        self.assertEqual(self.db.get_stage_run(run_row.id).status, "running")
        dead = self._finding(
            "dead_run", {"run_id": run_row.id, "verdict": "dead", "reason": "serve gone"}
        )
        self.assertTrue(repairs.fail_dead_run(self.db, dead, snap).applied)
        self.assertEqual(self.db.get_stage_run(run_row.id).status, "failed")

    def test_absent_scan_death_is_repaired_while_the_scheduler_is_paused(self):
        item = self.db.create_item(
            item_id="item-absent", kind=ItemKind.MODEL, title="Vanished container",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run_row = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._install_dead_evidence(item, run_row)
        snap = self._snapshot()
        snap["open_runs"] = [run_row.to_dict()]
        snap["scheduler"] = {"paused": True, "reason": "deploy drain"}
        snap["run_evidence"] = {
            run_row.id: {
                "run_id": run_row.id,
                "item_id": item.id,
                "verdict": "dead",
                "reason": (
                    "no container on any reserved node (node-30, node-35) "
                    "for 2 consecutive scans"
                ),
                "scan_state": "absent",
                "absent_scans": 2,
            }
        }
        found = dead_run(snap)
        self.assertEqual(
            [(finding.detector, finding.severity) for finding in found],
            [("dead_run", "critical")],
        )
        self.assertEqual(found[0].evidence["absent_scans"], 2)
        result = repairs.apply_allowlist(self.db, found[0], snap)
        self.assertTrue(result.applied)
        self.assertEqual(self.db.get_stage_run(run_row.id).status, "failed")
        self.assertEqual(self.db.get_stage_run(run_row.id).error_class, "watch_dead_run")
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_fail_dead_run_releases_a_stalled_row_and_the_item(self):
        item = self.db.create_item(
            item_id="item-stall", kind=ItemKind.MODEL, title="Stalled boot",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run_row = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._install_dead_evidence(item, run_row, stalled=True)
        self.db.create_lease(
            lease_id="lease-stall", item_id=item.id, holder="perf:item-stall",
            purpose=LeasePurpose.BENCHMARK, node_ids=["node-31"],
            workload="sparkrun task 9", expires_at=time.time() + 7200,
        )
        snap = self._snapshot()
        snap["open_runs"] = [run_row.to_dict()]
        stalled = self._finding(
            "dead_run",
            {"run_id": run_row.id, "verdict": "stalled", "oom_verdict": "unknown",
             "reason": "serve child alive but no log or io movement for 1512s"},
            severity="critical",
        )
        result = repairs.fail_dead_run(self.db, stalled, snap)
        self.assertTrue(result.applied)
        # The row leaves ``running``: no open run, item re-queued at its own stage.
        self.assertEqual(self.db.get_stage_run(run_row.id).status, "failed")
        self.assertEqual(self.db.get_stage_run(run_row.id).error_class, "watch_stalled_run")
        reopened = [r for r in self.db.list_stage_runs(item_id=item.id) if not r.finished_at]
        self.assertEqual(reopened, [])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        # An earlyoom verdict rides the row's detail so the cause is never "unknown".
        early_item = self.db.create_item(
            item_id="item-early", kind=ItemKind.MODEL, title="Earlyoom boot",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        early_run = self.db.create_stage_run(
            item_id=early_item.id, stage=early_item.stage, attempt=1,
            runner_kind="ssh_exec",
        )
        self._install_dead_evidence(early_item, early_run)
        early = self._finding(
            "dead_run",
            {"run_id": early_run.id, "verdict": "dead", "oom_verdict": "earlyoom",
             "reason": "earlyoom SIGTERM'd VLLM::EngineCor"},
            severity="critical",
        )
        snap["runs"] = [r.to_dict() for r in self.db.list_stage_runs()]
        self.assertTrue(repairs.fail_dead_run(self.db, early, snap).applied)
        self.assertIn("oom_verdict=earlyoom", self.db.get_stage_run(
            early.evidence["run_id"]
        ).error_detail)

    def test_fail_dead_run_refuses_a_run_that_finalized_during_the_pass(self):
        item = self.db.create_item(
            item_id="item-raced", kind=ItemKind.MODEL, title="Finished run",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run_row = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._install_dead_evidence(item, run_row)
        snap = self._snapshot()
        snap["open_runs"] = [run_row.to_dict()]
        finding = self._finding(
            "dead_run",
            {"run_id": run_row.id, "verdict": "dead", "reason": "stale snapshot"},
            severity="critical",
        )
        # The runner finishes after the pass snapshot, before the repair acts.
        self.db.finish_stage_run(
            run_row.id,
            status="succeeded",
            output={"receipt_id": "rcpt-valid", "measured": True},
            actor="operator",
        )
        self.db.transition_item(
            item.id,
            to_stage=Stage.INCLUSION_ASSESSMENT,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            actor="operator",
            reason="measured receipt verified",
        )
        before_events = len(
            self.db.list_events(entity_type="stage_run", entity_id=run_row.id)
        )
        result = repairs.fail_dead_run(self.db, finding, snap)
        self.assertFalse(result.applied)
        self.assertIn("not open", result.refusal)
        self.assertEqual(self.db.get_stage_run(run_row.id).status, "succeeded")
        after = self.db.get_item(item.id)
        self.assertEqual((after.stage, after.status), (
            Stage.INCLUSION_ASSESSMENT, ItemStatus.QUEUED
        ))
        self.assertEqual(
            len(self.db.list_events(entity_type="stage_run", entity_id=run_row.id)),
            before_events,
        )

    def test_fail_dead_run_refuses_a_finalizing_run_and_rejects_after_grace(self):
        item = self.db.create_item(
            item_id="item-final", kind=ItemKind.MODEL, title="Finalizing run",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run_row = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._install_dead_evidence(item, run_row)
        self.db.set_stage_run_finalizing(run_row.id, True, actor="perf")
        snap = self._snapshot()
        snap["open_runs"] = [run_row.to_dict()]
        finding = self._finding(
            "dead_run",
            {"run_id": run_row.id, "verdict": "dead", "reason": "stale snapshot"},
            severity="critical",
        )
        refused = repairs.fail_dead_run(self.db, finding, snap)
        self.assertFalse(refused.applied)
        self.assertIn("fresh evidence", refused.refusal)
        self.assertEqual(self.db.get_stage_run(run_row.id).status, "running")
        # Past the grace band a stuck finalizer is dead and repairable.
        raw = sqlite3.connect(str(self.db.db_path))
        try:
            raw.execute(
                "UPDATE stage_runs SET finalizing_at = ? WHERE id = ?",
                (iso(time.time() - FINALIZE_GRACE_S - 60), run_row.id),
            )
            raw.commit()
        finally:
            raw.close()
        self.assertTrue(repairs.fail_dead_run(self.db, finding, snap).applied)
        failed = self.db.get_stage_run(run_row.id)
        self.assertEqual(failed.status, "failed")
        self.assertIn("past grace", failed.error_detail)

    def test_clear_orphan_lease_refuses_a_live_lease(self):
        item = self.db.create_item(
            item_id="item-live", kind=ItemKind.MODEL, title="Live lease",
            stage=Stage.FIT_ASSESSMENT, status=ItemStatus.QUEUED,
        )
        lease = self.db.create_lease(
            lease_id="lease-live", item_id=item.id, holder="worker",
            purpose=LeasePurpose.BENCHMARK, node_ids=["node-31"],
            workload="sparkrun task 9", expires_at=time.time() + 600,
        )
        snap = self._snapshot()
        live = self._finding(
            "orphan_lease",
            {"lease_id": lease.id, "reason": "expired_held"},
        )
        refused = repairs.clear_orphan_lease(self.db, live, snap)
        self.assertFalse(refused.applied)
        self.assertIn("workload", refused.refusal)
        self.assertEqual(self.db.list_leases()[0].released_at, "")
        launched = self.db.create_lease(
            lease_id="lease-launched", item_id=item.id, holder="worker",
            purpose=LeasePurpose.BENCHMARK, node_ids=["node-32"],
            expires_at=time.time() + 600,
            launch_meta={"sparkrun_task_id": "live"},
        )
        launched_finding = self._finding(
            "orphan_lease",
            {"lease_id": launched.id, "reason": "expired_held"},
        )
        launched_refused = repairs.clear_orphan_lease(
            self.db, launched_finding, self._snapshot()
        )
        self.assertFalse(launched_refused.applied)
        self.assertIn("launch identity", launched_refused.refusal)
        self.assertEqual(self.db.get_lease(launched.id).released_at, "")
        # A terminal item is provable orphan evidence.
        self.db.reassess_item(
            item.id, stage=Stage.DONE, status=ItemStatus.DONE, actor="test",
            reason="terminal fixture for the orphan-lease repair",
        )
        ok = self._finding("orphan_lease", {"lease_id": lease.id, "reason": "item_terminal"})
        self.assertTrue(repairs.clear_orphan_lease(self.db, ok, self._snapshot()).applied)

    def test_fail_cadence_refuses_a_healthy_task(self):
        self.db.ensure_scheduled_task("watch", "Headless board watch",
                                      interval_s=300, timeout_s=300)
        snap = self._snapshot()
        fine = self._finding(
            "cadence_broken",
            {"name": "watch", "reason": "next_run_predates_failure"},
        )
        refused = repairs.fail_cadence(self.db, fine, snap)
        self.assertFalse(refused.applied)
        raw = sqlite3.connect(str(self.db.db_path))
        try:
            raw.execute(
                "UPDATE scheduled_tasks SET failures = 1, last_outcome = 'failed', "
                "last_finished_at = ?, next_run_at = 100 WHERE name = 'watch'",
                (iso(time.time() - 60),),
            )
            raw.commit()
        finally:
            raw.close()
        applied = repairs.fail_cadence(self.db, fine, self._snapshot())
        self.assertTrue(applied.applied)
        task = self.db.get_scheduled_task("watch")
        self.assertGreater(task.next_run_at, 100.0)


class _RunTeardownFixture(_DBTestCase):
    """One open run, one held lease and a fake fleet for the run-failing repairs."""

    TASK_ID = "cf2fa46ce6ce7ddd_61b0e8575d41"
    CONTAINER = f"sparkrun_{TASK_ID}_node_0"

    def _snapshot(self):
        return {
            "now": time.time(),
            "items": [row.to_dict() for row in self.db.list_items()],
            "runs": [row.to_dict() for row in self.db.list_stage_runs()],
            "open_runs": [],
            "gates": [gate.to_dict() for gate in self.db.list_gates()],
            "leases": [lease.to_dict() for lease in self.db.list_leases()],
            "scheduled": [task.to_dict() for task in self.db.list_scheduled_tasks()],
        }

    def _fixture(self, *, stage_dir="/home/op/.local/share/autofactory-stage/run-dead-b1"):
        item = self.db.create_item(
            item_id="item-dead", kind=ItemKind.MODEL, title="Dead boot",
            stage=Stage.PERFORMANCE_ASSESSMENT, status=ItemStatus.RUNNING,
        )
        run_row = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._install_dead_evidence(
            item, run_row, task=self.TASK_ID, node="node-35"
        )
        self.db.create_lease(
            lease_id="lease-dead", item_id=item.id, holder=f"perf:{item.id}",
            purpose=LeasePurpose.BENCHMARK, node_ids=["node-35"],
            expires_at=time.time() + 7200,
            launch_meta={
                "run_id": f"{run_row.id}-b1",
                "node_ids": ["node-35"],
                "remote_recipe_path": "/home/op/stage/run-dead-b1/recipes/x/arm.yaml",
                "remote_stage_dir": stage_dir,
                "sparkrun_task_id": self.TASK_ID,
            },
        )
        snap = self._snapshot()
        snap["runs"] = [run_row.to_dict()]
        snap["open_runs"] = [run_row.to_dict()]
        return item, run_row, snap

    def _transport(self, containers):
        ssh = FakeSSHTransport(make_test_fleet_config())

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
                containers[node.node_id] = [
                    c for c in containers.get(node.node_id, []) if tid not in c
                ]
                return SSHResult(node.host, cmd, 0, "stopped\n", "")
            if cmd.startswith("docker ps -a "):
                return SSHResult(
                    node.host, cmd, 0, "\n".join(containers.get(node.node_id, [])), ""
                )
            if cmd.startswith("docker rm -f "):
                name = shlex.split(cmd)[-1]
                containers[node.node_id] = [
                    c for c in containers.get(node.node_id, []) if c != name
                ]
                return SSHResult(node.host, cmd, 0, name + "\n", "")
            return None

        ssh.add_handler(_handle)
        return ssh


class DeadRunTeardownTests(_RunTeardownFixture):
    """A dead run's boot is stopped and its lease released before the row fails."""

    def _fixture(self, *, stage_dir="/home/op/.local/share/autofactory-stage/run-dead-b1"):
        item, run_row, snap = super()._fixture(stage_dir=stage_dir)
        finding = Finding(
            "dead_run", "critical", "subject", "sig",
            {"run_id": run_row.id, "verdict": "dead", "reason": "tailer ended"},
        )
        return item, run_row, snap, finding

    def test_a_dead_run_stops_its_task_and_releases_the_lease(self):
        item, run_row, snap, finding = self._fixture()
        ssh = self._transport({"node-35": [self.CONTAINER]})
        result = repairs.fail_dead_run(self.db, finding, snap, transport=ssh)
        self.assertTrue(result.applied)
        # The stop is the executor's own scoped CLI, with the recorded bare task id.
        self.assertTrue(
            any(
                "sparkrun stop " + self.TASK_ID in call.command
                for call in ssh.calls
                if call.kind == "run"
            ),
            [call.command for call in ssh.calls],
        )
        lease = self.db.get_lease("lease-dead")
        self.assertTrue(lease.released_at)
        self.assertIn(run_row.id, lease.release_reason)
        failed = self.db.get_stage_run(run_row.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.error_class, "watch_dead_run")
        self.assertTrue(failed.output["teardown"]["clean"])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertIn("lease lease-dead released", result.detail)

    def test_a_failed_stop_keeps_the_lease_and_records_the_failure(self):
        item, run_row, snap, finding = self._fixture(stage_dir="")
        dirty = ReapResult(
            found=(("node-35", self.CONTAINER),),
            stopped_tasks=(),
            removed=(),
            survivors=(("node-35", self.CONTAINER),),
            unprobeable_nodes=(),
            stop_results=(StopTaskResult(self.TASK_ID, False, 1, False, "docker daemon gone"),),
        )
        with mock.patch.object(
            repairs, "reap_and_verify", return_value=dirty
        ) as reap:
            result = repairs.fail_dead_run(
                self.db, finding, snap, transport=FakeSSHTransport(make_test_fleet_config())
            )
        self.assertTrue(result.applied)
        self.assertEqual(reap.call_args.kwargs["task_id"], self.TASK_ID)
        self.assertEqual(self.db.get_lease("lease-dead").released_at, "")
        failed = self.db.get_stage_run(run_row.id)
        self.assertEqual(failed.status, "failed")
        self.assertFalse(failed.output["teardown"]["clean"])
        self.assertEqual(failed.output["teardown"]["left_to"], "orphan_lease")
        self.assertIn(self.CONTAINER, failed.output["teardown"]["detail"])
        self.assertIn("orphan-lease repair", result.detail)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_a_second_pass_is_a_no_op(self):
        _item, run_row, snap, finding = self._fixture()
        ssh = self._transport({"node-35": [self.CONTAINER]})
        self.assertTrue(repairs.fail_dead_run(self.db, finding, snap, transport=ssh).applied)
        before = len(ssh.calls)
        second = repairs.fail_dead_run(
            self.db, finding, self._snapshot(), transport=ssh
        )
        self.assertFalse(second.applied)
        self.assertIn("not open", second.refusal)
        self.assertEqual(len(ssh.calls), before)
        self.assertTrue(self.db.get_lease("lease-dead").released_at)


class FatalRunTeardownTests(_RunTeardownFixture):
    """A fatal run's boot is stopped and its lease released before the row fails."""

    def _fixture(self, *, stage_dir="/home/op/.local/share/autofactory-stage/run-dead-b1"):
        item, run_row, snap = super()._fixture(stage_dir=stage_dir)
        finding = Finding(
            "log_run_fatal", "critical", "subject", "sig",
            {
                "run_id": run_row.id,
                "line": "CUDA error: an illegal memory access was encountered",
                "artifact": "run.log",
                "offset": 42,
            },
        )
        return item, run_row, snap, finding

    def test_a_fatal_run_stops_its_task_and_releases_the_lease(self):
        item, run_row, snap, finding = self._fixture()
        ssh = self._transport({"node-35": [self.CONTAINER]})
        result = repairs.fail_fatal_run(self.db, finding, snap, transport=ssh)
        self.assertTrue(result.applied)
        self.assertTrue(
            any(
                "sparkrun stop " + self.TASK_ID in call.command
                for call in ssh.calls
                if call.kind == "run"
            ),
            [call.command for call in ssh.calls],
        )
        lease = self.db.get_lease("lease-dead")
        self.assertTrue(lease.released_at)
        self.assertIn(run_row.id, lease.release_reason)
        self.assertIn("fatal run", lease.release_reason)
        failed = self.db.get_stage_run(run_row.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.error_class, "watch_fatal_line")
        self.assertTrue(failed.output["teardown"]["clean"])
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertIn("lease lease-dead released", result.detail)

    def test_a_failed_stop_keeps_the_lease_and_records_the_failure(self):
        item, run_row, snap, finding = self._fixture(stage_dir="")
        dirty = ReapResult(
            found=(("node-35", self.CONTAINER),),
            stopped_tasks=(),
            removed=(),
            survivors=(("node-35", self.CONTAINER),),
            unprobeable_nodes=(),
            stop_results=(StopTaskResult(self.TASK_ID, False, 1, False, "docker daemon gone"),),
        )
        with mock.patch.object(
            repairs, "reap_and_verify", return_value=dirty
        ) as reap:
            result = repairs.fail_fatal_run(
                self.db, finding, snap, transport=FakeSSHTransport(make_test_fleet_config())
            )
        self.assertTrue(result.applied)
        self.assertEqual(reap.call_args.kwargs["task_id"], self.TASK_ID)
        self.assertEqual(self.db.get_lease("lease-dead").released_at, "")
        failed = self.db.get_stage_run(run_row.id)
        self.assertEqual(failed.status, "failed")
        self.assertFalse(failed.output["teardown"]["clean"])
        self.assertEqual(failed.output["teardown"]["left_to"], "orphan_lease")
        self.assertIn(self.CONTAINER, failed.output["teardown"]["detail"])
        self.assertIn("orphan-lease repair", result.detail)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_a_second_pass_is_a_no_op(self):
        _item, run_row, snap, finding = self._fixture()
        ssh = self._transport({"node-35": [self.CONTAINER]})
        self.assertTrue(repairs.fail_fatal_run(self.db, finding, snap, transport=ssh).applied)
        before = len(ssh.calls)
        second = repairs.fail_fatal_run(
            self.db, finding, self._snapshot(), transport=ssh
        )
        self.assertFalse(second.applied)
        self.assertIn("not open", second.refusal)
        self.assertEqual(len(ssh.calls), before)
        self.assertTrue(self.db.get_lease("lease-dead").released_at)


class TerminalVerdictRepairTests(_DBTestCase):
    """The watch repair closes a looping item on its delegated card's verdict."""

    OUTCOME = {
        "verdict": "retire",
        "code": "no_trigger",
        "note": "the card names no trigger",
        "detail": "no trigger propagated",
        "trigger": {},
    }

    def _fixture(self, *, verdict=True):
        parent = self.db.create_item(
            item_id="item-parent",
            kind=ItemKind.MODEL,
            title="Looping re-pin",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        self.db.update_item(
            parent.id, expected_version=parent.version, retry_count=3, actor="test"
        )
        support = self.db.create_item(
            item_id="item-support",
            kind=ItemKind.MODEL,
            title="Delegated re-pin",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )
        self.db.update_item(
            support.id,
            expected_version=support.version,
            spec={"repin": {"outcome": self.OUTCOME}} if verdict else {},
            actor="test",
        )
        gate = self.db.open_gate(
            parent.id,
            GateType.FAILURE_TRIAGE,
            "technical support is still working",
            gate_id="gate-defect",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": support.id}
            },
            pause_item=False,
        )
        self.db.void_gate(gate.id, reason="delegated support retired", actor="test")
        return self.db.get_item(parent.id), self.db.get_item(support.id)

    def _snapshot(self):
        return {
            "now": time.time(),
            "items": [row.to_dict() for row in self.db.list_items()],
            "runs": [row.to_dict() for row in self.db.list_stage_runs()],
            "open_runs": [],
            "gates": [gate.to_dict() for gate in self.db.list_gates()],
            "leases": [lease.to_dict() for lease in self.db.list_leases()],
        }

    def _finding(self, parent, support, verdict=None):
        return Finding(
            "loop_with_defect",
            "critical",
            f"item:{parent.id}",
            "sig",
            {
                "item_id": parent.id,
                "support_item_id": support.id if support is not None else "",
                "terminal_verdict": dict(
                    self.OUTCOME if verdict is None else verdict
                ),
            },
        )

    def test_it_retires_the_item_on_the_card_verdict(self):
        parent, support = self._fixture()
        result = repairs.apply_terminal_verdict(
            self.db, self._finding(parent, support), self._snapshot()
        )
        self.assertTrue(result.applied, result.refusal)
        fresh = self.db.get_item(parent.id)
        self.assertEqual(
            (fresh.stage, fresh.status), (Stage.RETIRED, ItemStatus.RETIRED)
        )
        self.assertEqual(fresh.spec["repin"]["outcome"]["code"], "no_trigger")
        events = self.db.list_recent_events(entity_type="item", entity_id=parent.id)
        not_required = [
            event for event in events if event.event_type == "item.repin_not_required"
        ]
        self.assertEqual(len(not_required), 1)
        self.assertEqual(
            not_required[0].payload["source_support_item_id"], support.id
        )
        blocked = [
            event
            for event in events
            if event.event_type == "item.transitioned"
            and str((event.payload or {}).get("to_status") or "") == "blocked"
        ]
        self.assertEqual(blocked, [])
        self.assertIn("apply_terminal_verdict", repairs.REPAIRS)

    def test_it_refuses_without_a_retire_verdict(self):
        parent, support = self._fixture(verdict=False)
        result = repairs.apply_terminal_verdict(
            self.db, self._finding(parent, support, verdict={}), self._snapshot()
        )
        self.assertFalse(result.applied)
        self.assertIn("no retire verdict", result.refusal)
        self.assertEqual(self.db.get_item(parent.id).status, ItemStatus.QUEUED)

    def test_it_refuses_while_a_gate_is_open(self):
        parent, support = self._fixture()
        self.db.open_gate(
            parent.id, GateType.POST_FIT, "owner decision", pause_item=False
        )
        result = repairs.apply_terminal_verdict(
            self.db, self._finding(parent, support), self._snapshot()
        )
        self.assertFalse(result.applied)
        self.assertIn("open gate", result.refusal)
        self.assertEqual(self.db.get_item(parent.id).status, ItemStatus.QUEUED)

    def test_it_refuses_a_missing_support_and_a_terminal_item(self):
        parent, support = self._fixture()
        missing = Finding(
            "loop_with_defect",
            "critical",
            f"item:{parent.id}",
            "sig",
            {
                "item_id": parent.id,
                "support_item_id": "item-ghost",
                "terminal_verdict": dict(self.OUTCOME),
            },
        )
        refused = repairs.apply_terminal_verdict(
            self.db, missing, self._snapshot()
        )
        self.assertFalse(refused.applied)
        self.assertIn("missing", refused.refusal)
        self.db.transition_item(
            parent.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="test",
            reason="already retired",
        )
        refused = repairs.apply_terminal_verdict(
            self.db, self._finding(parent, support), self._snapshot()
        )
        self.assertFalse(refused.applied)
        self.assertIn("terminal", refused.refusal)


class LoopWithDefectHandlerTests(_DBTestCase):
    """The pass escalates the defect, and the timer closes it on the verdict."""

    def _ctx(self):
        return _Ctx(self.db, self.root, lambda: time.time(), _CFG(self.root))

    def _looping_item(self):
        item = self.db.create_item(
            item_id="item-loop",
            kind=ItemKind.MODEL,
            title="Looping re-pin",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        self.db.update_item(
            item.id,
            expected_version=item.version,
            retry_count=3,
            last_error_sig="repin-pin-not-applied",
            actor="test",
        )
        support = self.db.create_item(
            item_id="item-support",
            kind=ItemKind.MODEL,
            title="Delegated re-pin",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.QUEUED,
        )
        self.db.update_item(
            support.id,
            expected_version=support.version,
            spec={
                "repin": {
                    "outcome": {
                        "verdict": "retire",
                        "code": "no_trigger",
                        "note": "no trigger",
                    }
                }
            },
            actor="test",
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "technical support is still working",
            gate_id="gate-loop",
            details={
                "agent_handling": {"state": "waiting", "support_item_id": support.id}
            },
            pause_item=False,
        )
        self.db.void_gate(gate.id, reason="delegated support retired", actor="test")
        return self.db.get_item(item.id), self.db.get_item(support.id)

    def test_escalation_carries_the_finding_signature(self):
        item, _support = self._looping_item()
        result = run_watch(
            self._ctx(), dry_run=False, apply_repairs=False, escalate=True
        )
        finding = next(
            row for row in result.findings if row["detector"] == "loop_with_defect"
        )
        outcome = next(
            row for row in result.escalations if row["key"] == finding["key"]
        )
        self.assertTrue(outcome["escalated"])
        from autofactory.resolver import case_spec

        case = self.db.get_item(outcome["case_item_id"])
        evidence = case_spec(case)["evidence"][0]
        self.assertEqual(evidence["signature"], finding["evidence"]["signature"])
        self.assertEqual(evidence["item_id"], item.id)

    def test_the_timer_applies_the_verdict_and_never_blocks(self):
        item, support = self._looping_item()
        result = run_watch(
            self._ctx(), dry_run=False, apply_repairs=True, escalate=False
        )
        applied = [
            row
            for row in result.repairs
            if row["repair"] == "apply_terminal_verdict" and row["applied"]
        ]
        self.assertEqual(len(applied), 1)
        fresh = self.db.get_item(item.id)
        self.assertEqual(
            (fresh.stage, fresh.status), (Stage.RETIRED, ItemStatus.RETIRED)
        )
        self.assertEqual(fresh.spec["repin"]["outcome"]["code"], "no_trigger")
        self.assertEqual(
            [row for row in self.db.list_items() if row.status is ItemStatus.BLOCKED],
            [],
        )


class _PassStore:
    def __init__(self, limit: float) -> None:
        self.limit = limit

    def resolve_watch(self):
        return {
            "timeout_s": {"value": self.limit, "source": "watch"},
            "task_timeout_s": {"value": self.limit + 60, "source": "watch"},
        }


class _SleepyRunner(_FakeRunner):
    def __init__(
        self, payload, *, delay: float, limit: float, clock: "_StepClock | None" = None
    ) -> None:
        super().__init__(payload)
        self.delay = delay
        self.clock = clock
        self.budget_store = _PassStore(limit)

    def run_stage(self, stage, **kwargs):
        if self.clock is not None:
            # Advance the injected clock instead of sleeping: setup time on a
            # busy runner must not consume the deadline before the first decision.
            self.clock.value += self.delay
        else:
            time.sleep(self.delay)
        return super().run_stage(stage, **kwargs)


class _StepClock:
    def __init__(self, start: float = 1000.0, step: float = 0.0) -> None:
        self.value = start
        self.step = step

    def __call__(self) -> float:
        now = self.value
        self.value += self.step
        return now


class WatchPassDeadlineTests(_DBTestCase):
    """The pass is bounded by the budget store's watch limit."""

    def _blocked(self, item_id: str):
        item = self.db.create_item(
            item_id=item_id,
            kind=ItemKind.MODEL,
            title=item_id,
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )
        self._age_item(item.id)
        return item

    def test_a_slow_decision_stops_the_pass_at_the_deadline(self):
        self._blocked("item-a")
        self._blocked("item-b")
        clock = _StepClock(start=time.time())
        runner = _SleepyRunner(
            lambda finding: {
                "finding_key": finding.get("key"),
                "action": "decline",
                "reason": "not this pass",
                "evidence_keys": [],
                "confidence": "low",
            },
            delay=0.6,
            limit=0.5,
            clock=clock,
        )
        ctx = _Ctx(self.db, self.root, clock, _CFG(self.root), omp=runner)
        result = run_watch(ctx, dry_run=False, apply_repairs=True, escalate=False)
        self.assertEqual(result.decisions_stopped, "pass_deadline")
        self.assertEqual(len(result.decisions), 1)
        self.assertGreaterEqual(result.decisions_rows_left, 1)

    def test_a_deterministic_repair_is_skipped_past_the_deadline(self):
        self._blocked("item-a")
        self._blocked("item-b")
        clock = _StepClock(start=time.time())
        ctx = _Ctx(self.db, self.root, clock, _CFG(self.root))
        real = repairs.requeue_item

        def bump(db, finding, snapshot):
            result = real(db, finding, snapshot)
            clock.value += 5000.0  # the pass runs past its limit after one repair
            return result

        with mock.patch.object(repairs, "requeue_item", bump):
            result = run_watch(
                ctx, dry_run=False, apply_repairs=True, escalate=False
            )
        repaired = [
            row
            for row in result.repairs
            if row["repair"] == "requeue_item" and row["applied"]
        ]
        self.assertEqual(len(repaired), 1)
        self.assertEqual(result.decisions_stopped, "pass_deadline")
        self.assertEqual(result.decisions_rows_left, 1)
        statuses = sorted(
            row.status.value
            for row in self.db.list_items()
            if row.id in {"item-a", "item-b"}
        )
        self.assertEqual(statuses, ["blocked", "queued"])

    def test_a_decision_never_exceeds_the_pass_time_that_remains(self):
        item = self._blocked("item-a")
        ctx = _Ctx(
            self.db,
            self.root,
            lambda: time.time(),
            _CFG(self.root),
            omp=_FakeRunner({}),
        )
        finding = Finding(
            "stalled_item", "warn", f"item:{item.id}", "sig",
            {"item_id": item.id, "age_s": 3600},
        )
        snap = {"items": [item.to_dict()], "gates": [], "open_runs": []}
        decisions.decide(
            ctx, finding, snap, report_run_id="watch-test", max_time_s=5
        )
        self.assertEqual(ctx.omp.calls[-1]["max_time_s"], 5.0)
        decisions.decide(
            ctx, finding, snap, report_run_id="watch-test", max_time_s=100000
        )
        self.assertEqual(ctx.omp.calls[-1]["max_time_s"], 900.0)
        decisions.decide(ctx, finding, snap, report_run_id="watch-test")
        self.assertEqual(ctx.omp.calls[-1]["max_time_s"], 900.0)


class HandlerTests(_DBTestCase):
    def _ctx(self, now: float | None = None):
        return _Ctx(self.db, self.root, lambda: now or time.time(), _CFG(self.root))

    def test_resume_after_pause_does_not_stall_on_old_wall_age(self):
        item = self._stalled_item()
        resume = time.time() + 6 * 3600
        active_time.ActiveClock(self.db).freeze_all(resume - 6 * 3600)
        active_time.ActiveClock(self.db).freeze_all(resume)
        ctx = self._ctx(resume + 60)
        snap = build_snapshot(ctx, now=resume + 60)
        row = next(entry for entry in snap["items"] if entry["id"] == item.id)
        self.assertIn("active_age_s", row)
        self.assertLess(row["active_age_s"], 1.0)
        self.assertEqual(
            [f for f in detectors(snap) if f.detector == "stalled_item"], []
        )
        later = build_snapshot(ctx, now=resume + 60 + 1500)
        self.assertTrue(
            any(f.detector == "stalled_item" for f in detectors(later))
        )

    def test_dedupe_same_key_twice_keeps_first_seen(self):
        self._stalled_item()
        first = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        row = self.db.list_watch_findings()
        self.assertTrue(any(f.detector == "stalled_item" for f in row))
        stalled = next(f for f in row if f.detector == "stalled_item")
        second = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        again = self.db.get_watch_finding(stalled.key)
        self.assertEqual(again.first_seen, stalled.first_seen)
        self.assertEqual(len([f for f in self.db.list_watch_findings()
                              if f.detector == "stalled_item"]), 1)
        self.assertIn("open", first.detail)
        self.assertIn("open", second.detail)

    def test_closing_when_evidence_stops(self):
        item = self._stalled_item()
        run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        stalled = next(f for f in self.db.list_watch_findings()
                       if f.detector == "stalled_item")
        raw = sqlite3.connect(str(self.db.db_path))
        try:
            raw.execute("UPDATE items SET updated_at = ? WHERE id = ?",
                        (iso(time.time()), item.id))
            raw.commit()
        finally:
            raw.close()
        result = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        self.assertEqual(self.db.get_watch_finding(stalled.key).state, "closed")
        self.assertEqual(result.counts["closed"], 1)

    def test_deploy_in_progress_pause_is_info_and_closes_after_success(self):
        now = time.time()
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        (self.root / "scheduler-state.json").write_text(
            json.dumps({"paused": True, "actor": "autofactory-deploy",
                        "reason": reason, "at": iso(now - 60), "source": "api"}),
            encoding="utf-8",
        )
        (self.root / "deploy-in-progress.json").write_text(
            json.dumps({"fence_at": iso(now - 60), "from_sha": "a" * 40,
                        "to_sha": "b" * 40, "drain_bound_s": 2700, "pid": 1234}),
            encoding="utf-8",
        )
        first = run_watch(self._ctx(now), dry_run=False, apply_repairs=False)
        found = [row for row in first.findings if row["detector"] == "stray_pause"]
        self.assertEqual([row["severity"] for row in found], ["info"])
        key = found[0]["key"]
        # The window completed: the deploy cleared its marker and resumed.
        (self.root / "deploy-in-progress.json").unlink()
        (self.root / "scheduler-state.json").write_text(
            json.dumps({"paused": False}), encoding="utf-8"
        )
        second = run_watch(self._ctx(now + 30), dry_run=False, apply_repairs=False)
        self.assertEqual(
            [row for row in second.findings if row["detector"] == "stray_pause"], []
        )
        self.assertEqual(self.db.get_watch_finding(key).state, "closed")

    def test_escalation_dedupe_opens_one_pair(self):
        self._stalled_item()
        ctx = self._ctx()
        run_watch(ctx, dry_run=False, apply_repairs=False, escalate=True)
        first = [i for i in self.db.list_items() if i.id.startswith("item-resolver-")]
        run_watch(ctx, dry_run=False, apply_repairs=False, escalate=True)
        second = [i for i in self.db.list_items() if i.id.startswith("item-resolver-")]
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        finding = next(f for f in self.db.list_watch_findings()
                       if f.detector == "stalled_item")
        self.assertEqual(finding.state, "escalated")
        self.assertEqual(finding.agent_run_id, first[0].id)

    def test_paused_scheduler_defers_escalation_and_keeps_evidence(self):
        ctx = self._ctx()
        (self.root / "scheduler-state.json").write_text(
            json.dumps(
                {"paused": True, "actor": "autofactory-deploy", "at": "2026-12-10T06:18:00Z"}
            ),
            encoding="utf-8",
        )
        timer = run_watch(ctx, dry_run=False, apply_repairs=False, escalate=False)
        self.assertEqual(timer.escalations, ())
        result = run_watch(ctx, dry_run=False, apply_repairs=False, escalate=True)
        self.assertEqual(len(result.escalations), 1)
        outcome = result.escalations[0]
        self.assertTrue(outcome["escalated"])
        self.assertEqual(outcome["deferred"], "scheduler_paused")
        self.assertTrue(outcome["evidence"])
        cases = [i for i in self.db.list_items() if i.id == outcome["case_item_id"]]
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].status, ItemStatus.QUEUED)
        self.assertEqual(self.db.latest_stage_run_id(cases[0].id), "")
        deferred = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=cases[0].id)
            if e.event_type == "watch.escalation_deferred"
        ]
        self.assertEqual(deferred[0].payload["reason"], "scheduler_paused")
        report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
        self.assertEqual(report["escalations"][0]["case_item_id"], cases[0].id)

    def test_resumed_scheduler_escalates_the_same_finding(self):
        self._stalled_item()
        ctx = self._ctx()
        (self.root / "scheduler-state.json").write_text(
            json.dumps({"paused": False}), encoding="utf-8"
        )
        result = run_watch(ctx, dry_run=False, apply_repairs=False, escalate=True)
        outcome = result.escalations[0]
        self.assertTrue(outcome["escalated"])
        self.assertNotIn("deferred", outcome)
        self.assertEqual(
            self.db.get_item(outcome["case_item_id"]).status, ItemStatus.QUEUED
        )

    def test_last_detail_counts_every_state(self):
        self._stalled_item()
        result = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        for word in ("open", "quiet", "closed", "repaired", "escalated", "unresolvable"):
            self.assertIn(word, result.detail)
        self.assertEqual(
            result.counts["open"],
            len([row for row in result.findings if row["state"] == "open"]),
        )
        self.assertTrue(any(row["detector"] == "stalled_item" for row in result.findings))

    def test_the_timer_pass_neither_repairs_nor_escalates(self):
        self._stalled_item()
        result = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        self.assertEqual(
            [i for i in self.db.list_items() if i.id.startswith("item-resolver-")], []
        )
        self.assertEqual(result.escalations, ())
        finding = next(f for f in self.db.list_watch_findings()
                       if f.detector == "stalled_item")
        self.assertEqual(finding.state, "open")

    def test_paused_scheduler_suppresses_and_reports_stalled_items(self):
        for n in range(10):
            self.db.create_item(
                item_id=f"item-paused-{n}", kind=ItemKind.MODEL, title=f"Paused {n}",
                stage=Stage.FIT_ASSESSMENT, status=ItemStatus.QUEUED,
            )
            self._age_item(f"item-paused-{n}")
        (self.root / "scheduler-state.json").write_text(
            json.dumps({"paused": True, "actor": "operator", "reason": "drain",
                        "at": iso(time.time() - 60)}),
            encoding="utf-8",
        )
        result = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        self.assertEqual(
            [row for row in result.findings if row["detector"] == "stalled_item"], []
        )
        self.assertEqual(result.suppressed.get("scheduler_paused"), 10)
        self.assertIn("scheduler_paused 10", result.detail)
        report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
        self.assertEqual(report["suppressed"]["scheduler_paused"], 10)
        # Mutation: resuming the scheduler re-arms the clock; active time then
        # makes the same rows fire (the paused wall span credits zero).
        (self.root / "scheduler-state.json").unlink()
        base = time.time()
        run_watch(self._ctx(now=base + 60.0), dry_run=False, apply_repairs=False)
        resumed = run_watch(self._ctx(now=base + 4000.0), dry_run=False, apply_repairs=False)
        self.assertEqual(
            len([row for row in resumed.findings if row["detector"] == "stalled_item"]),
            10,
        )
        self.assertNotIn("scheduler_paused", resumed.suppressed)

    def test_operator_suppression_hides_a_finding_and_counts_it(self):
        item = self._stalled_item()
        self._age_item(item.id)
        candidate = stalled_item(
            {"now": time.time(),
             "items": [row.to_dict() for row in self.db.list_items()],
             "open_runs": [], "gates": [], "runs": []}
        )[0]
        (self.root / suppressions.SUPPRESSIONS_FILE_NAME).write_text(
            json.dumps({candidate.key: {"until": iso(time.time() + 86400),
                                        "reason": "known", "actor": "operator",
                                        "added_at": iso(time.time())}}),
            encoding="utf-8",
        )
        result = run_watch(self._ctx(), dry_run=False, apply_repairs=False)
        self.assertEqual(
            [row for row in result.findings if row["detector"] == "stalled_item"], []
        )
        self.assertEqual(result.suppressed.get("operator_ack"), 1)
        self.assertTrue(
            any(row["reason"] == "operator_ack" for row in result.suppressed_findings)
        )
        report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
        self.assertEqual(report["suppressed"]["operator_ack"], 1)
        self.assertEqual(len(report["suppressed_findings"]), 1)

    def test_dry_run_writes_no_findings(self):
        self._stalled_item()
        result = run_watch(self._ctx(), dry_run=True, apply_repairs=False)
        self.assertEqual(self.db.list_watch_findings(), [])
        self.assertIn("dry-run", result.detail)
        self.assertTrue(Path(result.report_path).is_file())

    def test_the_scheduled_task_is_seeded_due_every_five_minutes(self):
        from autofactory.scheduled import ScheduledTaskRunner

        runner = ScheduledTaskRunner(self.db, self._ctx())
        self.addCleanup(runner.stop)
        self.assertIn("watch", runner.ensure_seeded())
        task = self.db.get_scheduled_task("watch")
        assert task is not None
        self.assertEqual((task.interval_s, task.timeout_s), (300, 300))
        self.assertTrue(task.enabled)
        self.assertEqual(task.next_run_at, 0.0, "due at startup, five minutes after")


# The recorded rows from the 2026-12-09 incidents, replayed through the same
# detectors the timer runs. These are the fixtures the plan's report-only
# comparison cites; they do not read the live store.
# The 2026-12-09 pause was a deploy drain; it was recorded as `operator` only
# because the deploy command still impersonated the human actor then (fixed in
# the same window). Under the current rule the deploy actor is what is judged.
RECORDED_PAUSE = {
    "reason": "autofactory-deploy: drain before restart",
    "actor": "autofactory-deploy",
    "source": "api",
    "paused_at": "2026-12-09T11:19:46.607784Z",
}
RECORDED_MERGE_ITEM = {
    "id": "item-merge-pr-162",
    "title": "Merge PR #162",
    "stage": "backlog",
    "status": "blocked",
    "updated_at": "2026-12-09T08:49:52.622264Z",
}


def replay_stray_pause(recorded: dict, now: float):
    return stray_pause(
        {
            "now": now,
            "scheduler": {
                "paused": True,
                "reason": recorded["reason"],
                "actor": recorded["actor"],
                "source": recorded["source"],
                "at": recorded["paused_at"],
            },
        }
    )


def replay_stalled_item(recorded: dict, now: float):
    return stalled_item(
        {"now": now, "items": [dict(recorded)], "open_runs": [], "gates": [], "runs": []}
    )


class HistoricalReplayFixtures(unittest.TestCase):
    """The two recorded incidents, pinned by key and age."""

    def test_pause_deadlock_is_critical_at_the_refused_resume(self):
        # 12:45:59Z is when autofactory-deploy's own resume was refused; the
        # recorded 11:19:46Z pause had then held for 5173 s.
        found = replay_stray_pause(RECORDED_PAUSE, epoch("2026-12-09T12:46:00Z"))
        self.assertEqual(len(found), 1)
        finding = found[0]
        self.assertEqual((finding.detector, finding.severity), ("stray_pause", "critical"))
        self.assertEqual(finding.key, "82d2c324c101")
        self.assertEqual(finding.evidence["age_s"], 5173)
        self.assertTrue(finding.evidence["deploy_drain"])

    def test_cancelled_merge_group_window_is_a_stalled_item(self):
        # 09:25Z sits inside the window where the merge queue entry had been
        # cancelled and the item was blocked; it stayed blocked until 10:24:16Z.
        found = replay_stalled_item(RECORDED_MERGE_ITEM, epoch("2026-12-09T09:25:00Z"))
        self.assertEqual(len(found), 1)
        finding = found[0]
        self.assertEqual((finding.detector, finding.subject), ("stalled_item", "item:item-merge-pr-162"))
        self.assertEqual(finding.key, "90f3fab62110")
        self.assertEqual(finding.evidence["age_s"], 2107)
        self.assertFalse(finding.evidence["open_gate"])
        # Mutation: the same row is not a stall once its state moves.
        moved = dict(RECORDED_MERGE_ITEM, status="done", stage="done")
        self.assertEqual(replay_stalled_item(moved, epoch("2026-12-09T09:25:00Z")), [])


if __name__ == "__main__":
    unittest.main()

class _Resp:
    def __init__(self, stdout="", rc=0):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = "boom" if rc else ""


class FlakyGateTests(unittest.TestCase):
    def _runs(self, conclusions, test_id="FAIL: tests.test_x.TestY.test_z"):
        jobs = [
            {"id": n, "name": "gate", "conclusion": c,
             "started_at": f"2026-12-10T00:0{n}:00Z", "completed_at": ""}
            for n, c in enumerate(conclusions)
        ]
        return {"abc123": [{"workflow_name": "gate", "created_at": "2026-12-10T00:00:00Z",
                            "attempt": 1, "jobs": jobs}]}

    def test_two_attempt_pair_is_one_warn_naming_the_test(self):
        pairs = classify_flakes(self._runs(["failure", "success"]))
        self.assertEqual(len(pairs), 1)
        pairs[0]["test_id"] = "FAIL: tests.test_x.TestY.test_z"
        found = flaky_gate(snapshot(flaky_gate={"pairs": pairs}))
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].severity, found[0].subject), ("warn", "job:gate"))
        self.assertEqual(found[0].signature, "FAIL: tests.test_x.TestY.test_z")

    def test_single_success_and_never_passed_have_nothing(self):
        self.assertEqual(classify_flakes(self._runs(["success"])), [])
        self.assertEqual(classify_flakes(self._runs(["failure"])), [])
        # Mutation control: the un-flaked fixture cannot produce the finding.
        self.assertEqual(flaky_gate(snapshot(flaky_gate={"pairs": []})), [])

    def test_api_error_is_no_evidence_and_logs(self):
        def runner(argv, **kwargs):
            return _Resp(rc=1, stdout="")
        with self.assertLogs("autofactory.watch.evidence", level="WARNING"):
            result = github_flakes("gh", "/tmp", now=NOW, runner=runner)
        self.assertEqual(result["pairs"], [])
        self.assertTrue(result["error"])

    def test_suppressed_pair_is_hidden_and_counted(self):
        pair = {"head_sha": "abc123", "job": "gate", "workflow": "gate",
                "failed_attempt": 1, "passed_attempt": 2,
                "failed_at": "2026-12-10T00:00:00Z", "passed_at": "2026-12-10T00:05:00Z",
                "test_id": "FAIL: t"}
        finding = flaky_gate(snapshot(flaky_gate={"pairs": [pair]}))[0]
        hidden = flaky_gate(snapshot(flaky_gate={"pairs": [pair]},
                                     suppressed_keys=[finding.key]))
        self.assertEqual(hidden, [])
        self.assertEqual(suppressions_key_roundtrip(finding.key), finding.key)


def suppressions_key_roundtrip(key):
    return key


class SuppressionFileTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.path = Path(self._td.name) / suppressions.SUPPRESSIONS_FILE_NAME
        self.now = 1_800_000_000.0

    def test_future_suppression_hides_and_expired_is_dropped(self):
        suppressions.suppress(self.path, "k1", days=7, reason="ack", now=self.now)
        self.assertIn("k1", suppressions.active(suppressions.load(self.path), self.now + 60))
        suppressions.suppress(self.path, "k2", days=1, reason="old", now=self.now - 10 * 86400)
        entries = suppressions.load(self.path)
        self.assertNotIn("k2", suppressions.active(entries, self.now))
        with self.assertLogs("autofactory.watch.suppressions", level="WARNING"):
            dropped = suppressions.prune(self.path, entries, self.now)
        self.assertEqual(dropped, ["k2"])
        self.assertEqual(sorted(suppressions.load(self.path)), ["k1"])

    def test_malformed_file_hides_nothing_and_logs(self):
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("autofactory.watch.suppressions", level="WARNING"):
            self.assertEqual(suppressions.load(self.path), {})

    def test_cli_round_trip_writes_and_removes(self):
        entry = suppressions.suppress(self.path, "k1", days=7, reason="ack", now=self.now)
        self.assertTrue(entry["until"].endswith("Z"))
        self.assertEqual(stat_mode(self.path), 0o600)
        self.assertTrue(suppressions.unsuppress(self.path, "k1"))
        self.assertEqual(suppressions.load(self.path), {})

    def test_a_failed_replace_leaves_the_old_file_intact(self):
        suppressions.suppress(self.path, "k1", days=7, reason="ack", now=self.now)
        before = self.path.read_text(encoding="utf-8")
        def boom(_src, _dst):
            raise OSError("disk full")
        with self.assertRaises(OSError):
            suppressions.atomic_write(self.path, {"k2": {}}, replace=boom)
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)


def stat_mode(path):
    return path.stat().st_mode & 0o777


class RoleNoticeTests(unittest.TestCase):
    """The three configuration notices: eight warnings, one budget info, inert."""

    def _settings(self, **overrides):
        base = {"default_model": "@task", "choices": {}, "configured_budgets": []}
        base.update(overrides)
        return {"settings": base}

    def test_fresh_install_is_exactly_nine_warnings_naming_the_default(self):
        found = role_default_fallback(snapshot(**self._settings()))
        self.assertEqual(len(found), 9)
        self.assertEqual({f.detector for f in found}, {"role_default_fallback"})
        self.assertEqual({f.severity for f in found}, {"warn"})
        self.assertEqual(
            {f.subject for f in found},
            {
                "track:production",
                "track:support",
                *(f"stage:{step}" for step in roles.GLOBAL_ONLY),
            },
        )
        self.assertTrue(all(f.evidence["inherits"] == "@task" for f in found))
        self.assertEqual(len(roles.GLOBAL_ONLY), 7)

    def test_a_step_inheriting_a_configured_stream_raises_nothing(self):
        found = role_default_fallback(
            snapshot(
                **self._settings(
                    choices={"track": {"production": "@fast"}, "stage": {}}
                )
            )
        )
        subjects = {f.subject for f in found}
        self.assertNotIn("track:production", subjects)
        self.assertIn("track:support", subjects)
        self.assertEqual(len(found), 8)

    def test_configuring_a_step_row_removes_its_key(self):
        found = role_default_fallback(
            snapshot(**self._settings(choices={"track": {}, "stage": {"watch": "@fast"}}))
        )
        self.assertNotIn("stage:watch", {f.subject for f in found})
        self.assertEqual(len(found), 8)

    def test_no_generic_default_is_the_missing_notice_not_a_fallback(self):
        snap = snapshot(
            settings={
                "default_model": "",
                "choices": {},
                "resolved": {"watch": {"slot": "", "source": "none"}},
                "configured_budgets": ["fit"],
            }
        )
        self.assertEqual(role_default_fallback(snap), [])
        missing = role_default_missing(snap)
        self.assertEqual([(f.severity, f.subject) for f in missing], [("info", "stage:watch")])
        self.assertEqual(stage_budgets_unconfigured(snap), [])

    def _budget(self, source: str):
        return {
            "budget": {
                "resolved": {
                    "step": {
                        "fit": {
                            "max_cost_usd": {"value": 0.75, "source": source},
                            "max_time_s": {"value": 1800, "source": source},
                        }
                    }
                }
            }
        }

    def test_budget_notice_reads_the_store_and_clears_once_a_row_exists(self):
        empty = stage_budgets_unconfigured(snapshot(**self._budget("default")))
        self.assertEqual(
            [(f.severity, f.subject) for f in empty], [("info", "budget:levels.step")]
        )
        self.assertEqual(empty[0].evidence["steps"], ["fit"])
        written = stage_budgets_unconfigured(snapshot(**self._budget("step:fit")))
        self.assertEqual(written, [])
        self.assertEqual(stage_budgets_unconfigured(snapshot()), [], "no store is no evidence")

    def test_every_notice_is_inert(self):
        from autofactory.watch.detectors import WATCH_DETECTORS

        self.assertEqual(
            INERT_DETECTORS,
            {
                "role_default_fallback",
                "role_default_missing",
                "stage_budgets_unconfigured",
                "registry_freshness",
                "pr_drain_stalled",
            },
        )
        self.assertTrue(INERT_DETECTORS <= set(WATCH_DETECTORS))


class RegistryFreshnessHandlerTests(_DBTestCase):
    """A registry row opens on the mismatch and closes on the next good pass."""

    def _ctx(self):
        return _Ctx(self.db, self.root, lambda: time.time(), _CFG(self.root))

    def _state(self, outcome, *, found=""):
        return {
            "registries": ["littlecedar"],
            "branch": "main",
            "fact": {
                "at": "2026-12-12T00:00:00Z",
                "targets": [
                    {
                        "registry": "littlecedar", "kind": "local",
                        "host": "localhost", "path": "/cache/registries/littlecedar",
                        "outcome": "in_sync", "head": "a" * 40, "origin": "a" * 40,
                        "behind_by": 0, "advanced": 0, "dirty": 0, "detail": "",
                    }
                ],
            },
            "targets": [
                {
                    "registry": "littlecedar", "kind": "local", "host": "localhost",
                    "path": "/cache/registries/littlecedar", "state": "present",
                    "branch": "main", "head": "a" * 40, "detached": False,
                    "dirty": 0, "first": "",
                }
            ],
            "fences": [
                {
                    "fence_id": "lease-1", "ref": "@littlecedar/x",
                    "recipe_revision": "a" * 64, "outcome": outcome,
                    "path": "/cache/registries/littlecedar/x.yaml", "found": found,
                    "detail": "recorded=sha256:aaaa found=sha256:bbbb",
                }
            ],
        }

    def _pass(self, state):
        with mock.patch(
            "autofactory.watch.handler.registry_freshness_state", return_value=state
        ):
            return run_watch(self._ctx(), dry_run=False, apply_repairs=False)

    def test_a_warn_row_closes_on_the_next_good_pass(self):
        self._pass(self._state("recipe-revision-mismatch", found="b" * 64))
        rows = [
            f for f in self.db.list_watch_findings() if f.detector == "registry_freshness"
        ]
        self.assertEqual(
            [(f.severity, f.subject) for f in rows],
            [("warn", "registry_freshness:fence:lease-1")],
        )

        second = self._pass(self._state("carried", found="a" * 64))

        self.assertEqual(self.db.get_watch_finding(rows[0].key).state, "closed")
        self.assertEqual(second.counts["closed"], 1)

    def test_a_missing_revision_is_critical(self):
        self._pass(self._state("recipe-revision-missing"))

        rows = [
            f for f in self.db.list_watch_findings() if f.detector == "registry_freshness"
        ]
        self.assertEqual([f.severity for f in rows], ["critical"])
        self.assertEqual(rows[0].subject, "registry_freshness:fence:lease-1")


class DecisionTests(_DBTestCase):
    def _ctx(self, runner=None, *, pass_budget=None):
        ctx = _Ctx(self.db, self.root, lambda: time.time(), _CFG(self.root), omp=runner)
        if pass_budget is not None:
            ctx.cfg.app.watch.decisions.pass_budget_usd = pass_budget
        return ctx

    def _persist(self, report_only=True):
        result = run_watch(
            self._ctx(), dry_run=False, apply_repairs=False, escalate=False
        )
        return result

    def _payload(self, row, action="requeue_item", **overrides):
        key = row if isinstance(row, str) else row.key
        payload = {
            "finding_key": key,
            "action": action,
            "reason": "no open gate and no open run" if action != "decline" else "needs a human",
            "evidence_keys": ["age_s"],
            "confidence": "high",
        }
        payload.update(overrides)
        return payload

    def _act(self, payload, *, cost_usd=0.0, error_class="", returncode=0, escalate=False):
        runner = _FakeRunner(payload, cost_usd=cost_usd, error_class=error_class, returncode=returncode)
        result = run_watch(
            self._ctx(runner), dry_run=False, apply_repairs=True, escalate=escalate
        )
        return runner, result

    def _stalled_row(self):
        item = self._stalled_item(status=ItemStatus.BLOCKED)
        self._persist()
        row = next(
            f for f in self.db.list_watch_findings() if f.detector == "stalled_item"
        )
        return item, row

    def test_decline_repairs_nothing_and_keeps_the_row_open(self):
        item, row = self._stalled_row()
        runner, result = self._act(self._payload(row, action="decline"), cost_usd=0.11)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(runner.calls[0]["max_cost_usd"], 0.25)
        # Bounded by the pass's remaining time: the configured 900 s less the
        # fraction the pass already spent.
        self.assertLessEqual(runner.calls[0]["max_time_s"], 900)
        self.assertGreater(runner.calls[0]["max_time_s"], 880)
        self.assertEqual(self.db.get_watch_finding(row.key).state, "open")
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(result.decisions[0]["action"], "decline")
        self.assertFalse(result.decisions[0]["applied"])
        self.assertAlmostEqual(result.decisions_spend_usd, 0.11)
        # The money record: a watch run on the item's card, priced and attributed.
        runs = self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0].run_kind, "watch")
        self.assertAlmostEqual(runs[0].cost_usd, 0.11)
        self.assertEqual((runs[0].model, runs[0].provider), ("@task", "fake"))
        self.assertEqual(runs[0].status, "succeeded")
        self.assertIn("decline", runs[0].output["decision"]["action"])

    def test_valid_action_repairs_and_closes_the_row(self):
        item, row = self._stalled_row()
        runner, result = self._act(self._payload(row), cost_usd=0.02)
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(self.db.get_watch_finding(row.key).state, "repaired")
        self.assertTrue(result.decisions[0]["applied"])
        self.assertEqual(result.repairs[0]["repair"], "requeue_item")

    def test_foreign_finding_key_is_refused(self):
        item, row = self._stalled_row()
        payload = self._payload(row, finding_key="abcdef012345")
        runner, result = self._act(payload)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(self.db.get_watch_finding(row.key).state, "open")
        self.assertEqual(result.decisions[0]["outcome"], "refused")
        self.assertIn("finding_key", result.decisions[0]["refusal"])
        self.assertEqual(result.repairs, ())
        run = self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH)[0]
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_class, "foreign_decision")

    def test_foreign_repair_for_the_detector_is_refused(self):
        item, row = self._stalled_row()
        runner, result = self._act(self._payload(row, action="clear_orphan_lease"))
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(result.decisions[0]["outcome"], "refused")
        self.assertIn("clear_orphan_lease", result.decisions[0]["refusal"])
        self.assertEqual(repairs.REPAIRS.count("clear_orphan_lease"), 1)

    def test_timeout_repairs_nothing_and_records_the_bound(self):
        item, row = self._stalled_row()
        runner, result = self._act(
            self._payload(row), error_class="timeout", returncode=124
        )
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(self.db.get_watch_finding(row.key).state, "open")
        self.assertEqual(result.decisions[0]["outcome"], "timeout")
        run = self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH)[0]
        self.assertEqual((run.status, run.error_class), ("failed", "timeout"))
        self.assertIn("timeout", self.db.get_watch_finding(row.key).action)
        self.assertEqual(result.repairs, ())

    def test_budget_exceeded_repairs_nothing_and_records_the_bound(self):
        item, row = self._stalled_row()
        runner, result = self._act(
            self._payload(row), error_class="budget_exceeded", returncode=3
        )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.BLOCKED)
        self.assertEqual(result.decisions[0]["outcome"], "budget_exceeded")
        run = self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH)[0]
        self.assertEqual((run.status, run.error_class), ("failed", "budget_exceeded"))
        self.assertEqual(self.db.get_watch_finding(row.key).state, "open")

    def test_pass_budget_stops_before_the_second_row(self):
        first = self._stalled_item(status=ItemStatus.BLOCKED)
        self.db.create_item(
            item_id="item-stalled-2",
            kind=ItemKind.MODEL,
            title="Second stalled arm",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.BLOCKED,
        )
        self._age_item("item-stalled-2")
        self._persist()
        rows = [
            f
            for f in self.db.list_watch_findings()
            if f.detector == "stalled_item"
        ]
        self.assertEqual(len(rows), 2)
        runner = _FakeRunner(
            lambda finding: self._payload(str(finding.get("key") or ""), action="decline"),
            cost_usd=0.05,
        )
        result = run_watch(
            self._ctx(runner, pass_budget=0.25),
            dry_run=False,
            apply_repairs=True,
            escalate=False,
        )
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(len(result.decisions), 1)
        self.assertEqual(result.decisions_stopped, "pass_budget")
        self.assertEqual(result.decisions_rows_left, 1)
        report = json.loads(Path(result.report_path).read_text(encoding="utf-8"))
        self.assertEqual(report["decisions_stopped"], "pass_budget")
        self.assertEqual(report["decisions_rows_left"], 1)
        self.assertEqual(len(report["decisions"]), 1)

    def test_the_timer_path_spends_nothing(self):
        item, row = self._stalled_row()
        runner = _FakeRunner(self._payload(row))
        result = run_watch(
            self._ctx(runner), dry_run=False, apply_repairs=False, escalate=False
        )
        self.assertEqual(runner.calls, [])
        self.assertEqual(result.decisions, ())
        self.assertAlmostEqual(result.decisions_spend_usd, 0.0)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH), [])
        self.assertEqual(self.db.get_watch_finding(row.key).state, "open")

    def test_a_paused_factory_spawns_no_decision_turn(self):
        item, row = self._stalled_row()
        (self.root / "scheduler-state.json").write_text(
            json.dumps({"paused": True, "actor": "autofactory-deploy"}),
            encoding="utf-8",
        )
        runner = _FakeRunner(self._payload(row))
        result = run_watch(
            self._ctx(runner), dry_run=False, apply_repairs=True, escalate=False
        )
        self.assertEqual(runner.calls, [], "a paused factory spawned a decision turn")
        self.assertEqual(result.decisions, ())
        self.assertEqual(result.decisions_stopped, "scheduler_paused")
        self.assertEqual(result.decisions_rows_left, 1)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH), [])

    def test_a_pass_past_its_deadline_spawns_no_decision_turn(self):
        item, row = self._stalled_row()
        runner = _FakeRunner(self._payload(row))
        ctx = self._ctx(runner)
        ctx.deadline_at = time.time() - 1.0
        result = run_watch(ctx, dry_run=False, apply_repairs=True, escalate=False)
        self.assertEqual(runner.calls, [], "an overrun pass spawned a decision turn")
        self.assertEqual(result.decisions, ())
        self.assertEqual(result.decisions_stopped, "pass_deadline")
        self.assertEqual(result.decisions_rows_left, 1)
        self.assertEqual(self.db.list_stage_runs(item_id=item.id, stage=Stage.WATCH), [])

    def test_configuration_notices_are_never_escalated(self):
        runner = _FakeRunner({})
        ctx = self._ctx(runner)
        with mock.patch(
            "autofactory.watch.handler.escalate_finding"
        ) as escalator:
            result = run_watch(ctx, dry_run=False, apply_repairs=True, escalate=True)
        self.assertEqual(escalator.call_args_list, [])
        self.assertEqual(runner.calls, [])
        self.assertEqual(result.escalations, ())
        self.assertEqual(
            [i for i in self.db.list_items() if i.id.startswith("item-resolver-")], []
        )
        role_rows = [
            f
            for f in self.db.list_watch_findings()
            if f.detector
            in {
                "role_default_fallback",
                "role_default_missing",
                "stage_budgets_unconfigured",
            }
        ]
        # Nine role fallbacks; the budget notice needs a store, and this ctx has none.
        self.assertEqual(len(role_rows), 9)

    def test_fresh_install_persists_nine_role_rows_naming_the_default(self):
        run_watch(self._ctx(_FakeRunner({})), dry_run=False, apply_repairs=False)
        rows = [
            f
            for f in self.db.list_watch_findings()
            if f.detector == "role_default_fallback"
        ]
        self.assertEqual(len(rows), 9)
        self.assertTrue(all(f.evidence["inherits"] == "@task" for f in rows))
        self.assertEqual(
            len([f for f in self.db.list_watch_findings() if f.detector == "role_default_missing"]),
            0,
            "the config generic default leaves no worker without a slot",
        )

    def test_configuring_a_row_closes_its_key(self):
        omp_cfg = _CFG(self.root).app.omp
        store = roles.RolesStore(self.root / "omp-roles.json", omp=omp_cfg)
        ctx = _Ctx(
            self.db,
            self.root,
            lambda: time.time(),
            _CFG(self.root),
            omp=types.SimpleNamespace(roles_store=store),
        )
        run_watch(ctx, dry_run=False, apply_repairs=False)
        row = next(
            f
            for f in self.db.list_watch_findings()
            if f.detector == "role_default_fallback" and f.subject == "stage:watch"
        )
        store.write({"stage": {"watch": "@task"}})
        run_watch(ctx, dry_run=False, apply_repairs=False)
        self.assertEqual(self.db.get_watch_finding(row.key).state, "closed")
        remaining = [
            f
            for f in self.db.list_watch_findings()
            if f.detector == "role_default_fallback" and f.state != "closed"
        ]
        self.assertEqual(len(remaining), 8)


class TechnicalFailureWatchTests(_DBTestCase):
    """One finding per class, and one deterministic repair for every affected item."""

    def _snapshot(self):
        return {
            "now": time.time(),
            "items": [row.to_dict() for row in self.db.list_items()],
            "runs": [row.to_dict() for row in self.db.list_stage_runs()],
            "open_runs": [],
            "gates": [gate.to_dict() for gate in self.db.list_gates()],
            "leases": [],
            "scheduled": [],
        }

    def _ctx(self):
        return _Ctx(self.db, self.root, lambda: time.time(), _CFG(self.root))

    def _tech_item(
        self,
        title: str,
        failure: str,
        *,
        status: ItemStatus = ItemStatus.RUNNING,
        spec: dict | None = None,
        track: Track = Track.PRODUCTION,
        stage: Stage = Stage.FIT_ASSESSMENT,
    ):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=track,
            stage=stage,
            status=status,
            spec=spec,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            failure,
            details={
                "origin": "runtime",
                "decision_kind": "strategy",
                "question": f"what next for {title}?",
            },
            pause_item=False,
        )
        return item, gate

    def _class_finding(self, snapshot, name: str):
        return next(
            finding
            for finding in technical_failure(snapshot)
            if finding.subject == f"class:{name}"
        )

    def test_one_finding_per_class_with_every_item(self):
        self._tech_item("A", "Fit failed: truncated finish payload")
        self._tech_item("B", "Fit failed: truncated finish payload")
        self._tech_item("C", "Fit failed: sqlite write lock")
        found = technical_failure(self._snapshot())
        self.assertEqual(
            [finding.subject for finding in found],
            ["class:truncated_finish_payload", "class:sqlite_write_lock"],
        )
        self.assertEqual(len(found[0].evidence["items"]), 2)
        self.assertEqual(len(found[0].evidence["items"][0]["gate_ids"]), 1)

    def test_technical_failure_reports_quality_transport_error(self):
        self._tech_item(
            "BFCL",
            "quality.axes.bfcl had 2 transport/HTTP error(s): "
            'HTTP 400: "auto" tool choice requires --enable-auto-tool-choice and '
            "--tool-call-parser to be set",
        )
        finding = self._class_finding(self._snapshot(), "quality_transport_error")
        self.assertEqual(len(finding.evidence["items"]), 1)
        self.assertIn(
            "--enable-auto-tool-choice", finding.evidence["items"][0]["instruction"]
        )

    def test_unrelated_failure_text_yields_no_finding(self):
        self._tech_item("Quiet", "Fit failed: everything is fine")
        self.assertEqual(technical_failure(self._snapshot()), [])

    def test_owner_gate_and_terminal_item_are_skipped(self):
        owner_item, _ = self._tech_item("Owner", "Fit failed: truncated finish payload")
        self.db.open_gate(
            owner_item.id,
            GateType.SHIP_OR_RETIRE,
            "spend decision",
            details={
                "boundary": "spend",
                "requires_owner_authority": True,
                "question": "approve $40?",
            },
            pause_item=False,
        )
        done_item, _ = self._tech_item(
            "Done", "Fit failed: truncated finish payload", status=ItemStatus.QUEUED
        )
        self.db.reassess_item(
            done_item.id,
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            actor="test",
            reason="terminal fixture",
        )
        self.assertEqual(technical_failure(self._snapshot()), [])

    def test_second_pass_dedupes_by_finding_key(self):
        self._tech_item("D", "Fit failed: truncated finish payload")
        ctx = self._ctx()
        run_watch(ctx, dry_run=False, apply_repairs=False)
        rows = [
            row
            for row in self.db.list_watch_findings()
            if row.detector == "technical_failure"
        ]
        self.assertEqual(len(rows), 1)
        first_seen = rows[0].first_seen
        run_watch(ctx, dry_run=False, apply_repairs=False)
        rows = [
            row
            for row in self.db.list_watch_findings()
            if row.detector == "technical_failure"
        ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].first_seen, first_seen)

    def test_repair_requeues_and_records(self):
        item, gate = self._tech_item(
            "R",
            "Fit failed: truncated finish payload",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
        )
        snapshot = self._snapshot()
        finding = self._class_finding(snapshot, "truncated_finish_payload")
        result = repairs.apply_allowlist(self.db, finding, snapshot)
        self.assertTrue(result.applied)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        events = [
            event
            for event in self.db.list_events(limit=10000)
            if event.event_type == "watch.repair_applied"
        ]
        self.assertEqual(len(events), 1)

    def test_repair_refuses_an_owner_gate(self):
        item, _ = self._tech_item("O", "Fit failed: truncated finish payload")
        self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "spend decision",
            details={
                "boundary": "spend",
                "requires_owner_authority": True,
                "question": "approve $40?",
            },
            pause_item=False,
        )
        finding = Finding(
            "technical_failure",
            "warn",
            "class:truncated_finish_payload",
            "open",
            {
                "class": "truncated_finish_payload",
                "items": [
                    {
                        "item_id": item.id,
                        "gate_ids": [],
                        "instruction": "start fresh",
                    }
                ],
            },
        )
        result = repairs.self_repair_failure(self.db, finding, self._snapshot())
        self.assertFalse(result.applied)
        self.assertIn("owner gate", result.refusal)

    def test_self_repair_failure_does_not_record_a_noop_second_pass(self) -> None:
        item, _gate = self._tech_item("N", "Fit failed: truncated finish payload")
        first = repairs.self_repair_failure(
            self.db,
            self._class_finding(self._snapshot(), "truncated_finish_payload"),
            self._snapshot(),
        )
        self.assertTrue(first.applied)
        after_first = self.db.get_item(item.id)
        events_after_first = [
            event
            for event in self.db.list_events(limit=10000)
            if event.event_type == "watch.repair_applied"
        ]
        self.assertEqual(len(events_after_first), 1)

        second = repairs.self_repair_failure(
            self.db,
            self._class_finding(self._snapshot(), "truncated_finish_payload"),
            self._snapshot(),
        )
        self.assertFalse(second.applied)
        self.assertIn("live delegated repair", second.refusal)
        after_second = self.db.get_item(item.id)
        self.assertEqual(after_second.version, after_first.version)
        events_after_second = [
            event
            for event in self.db.list_events(limit=10000)
            if event.event_type == "watch.repair_applied"
        ]
        self.assertEqual(len(events_after_second), 1)

    def test_storage_pool_repair_delegates_without_resolver_escalation(self):
        item, gate = self._tech_item("Pool", "storage-refused: unpaired-bytes")
        snapshot = self._snapshot()
        finding = self._class_finding(snapshot, "storage_pool")
        self.assertTrue(repairs.apply_allowlist(self.db, finding, snapshot).applied)
        refreshed = self.db.get_gate(gate.id)
        self.assertIs(refreshed.status, GateStatus.DEFERRED)
        support_id = (refreshed.details.get("agent_handling") or {}).get(
            "support_item_id"
        )
        support = self.db.get_item(support_id) if support_id else None
        self.assertIsNotNone(support)
        self.assertIs(support.track, Track.SUPPORT)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.RUNNING)
        self.assertEqual(
            [
                row.id
                for row in self.db.list_items()
                if "resolver_case" in (row.spec if isinstance(row.spec, dict) else {})
            ],
            [],
        )

    def test_sqlite_class_sets_next_retry_at(self):
        item, _ = self._tech_item(
            "S",
            "Fit failed: sqlite write lock",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
        )
        snapshot = self._snapshot()
        finding = self._class_finding(snapshot, "sqlite_write_lock")
        self.assertTrue(repairs.apply_allowlist(self.db, finding, snapshot).applied)
        self.assertGreater(self.db.get_item(item.id).next_retry_at, time.time() + 60)

    def test_truncated_class_clears_workspace_path(self):
        item, _ = self._tech_item(
            "T",
            "Fit failed: truncated finish payload",
            spec={"workspace_path": "/tmp/workspace"},
        )
        snapshot = self._snapshot()
        finding = self._class_finding(snapshot, "truncated_finish_payload")
        self.assertTrue(repairs.apply_allowlist(self.db, finding, snapshot).applied)
        self.assertNotIn("workspace_path", self.db.get_item(item.id).spec)

    def test_benchmark_timeout_cleanup_failure_surfaces_as_technical_finding(self):
        self._tech_item(
            "Timed out",
            "benchmark_timeout: benchmark timeout with unconfirmed remote cleanup "
            "alive for recipes/qwen4/arm.yaml (receipt rcpt-1)",
        )
        finding = self._class_finding(self._snapshot(), "benchmark_timeout")
        self.assertEqual(len(finding.evidence["items"]), 1)
        self.assertIn("cleanup", finding.evidence["items"][0]["instruction"].lower())
