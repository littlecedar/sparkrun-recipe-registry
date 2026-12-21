"""Fixtures and negative controls for the log evidence source.

One captured fixture per real signature (the ten most frequent over a 24 h
window of this host's receipts), a benign control, and one clean/drifting pair
per detector with the boundary mutation as the last assertion. The handler tests
prove the artifact pair and the pair-ownership guard; the reader tests prove a
failed source is "no evidence", never a finding.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import time
import types
import unittest

from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.watch import logs, repairs
from autofactory.watch.detectors import (
    Finding,
    engine_stall,
    log_daemon_signature,
    log_run_fatal,
    log_signature_recurring,
    log_source_stale,
    suppression_reason,
)
from autofactory.watch.handler import run_watch
from autofactory.watchdog import ANEDA_FATAL_LINES, SERVE_FATAL_RE as fatal_re
from tests.support import make_test_fleet_config

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "logwatch"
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
        "logs": {},
    }
    base.update(overrides)
    return base


def signature(exception="RuntimeError", message="head container is not running", *, count=1,
              accounted=False, raw="RuntimeError: head container is not running"):
    return {
        "exception": exception,
        "message": message,
        "digest": logs.digest(exception, message),
        "count": count,
        "first_at": iso(NOW - 60),
        "last_at": iso(NOW - 60),
        "raw_lines": [raw],
        "accounted": accounted,
    }


def run_row(run_id="run-abc123", *, open_=False, error_class="", error_detail="",
            signatures=(), stage="performance_assessment"):
    return {
        "run_id": run_id,
        "item_id": "item-1",
        "stage": stage,
        "status": "running" if open_ else "failed",
        "open": open_,
        "error_class": error_class,
        "error_detail": error_detail,
        "path": f"/state/receipts/item-1/{run_id}",
        "artifacts": [f"/state/receipts/item-1/{run_id}/serve-live-node-30-x.log"],
        "signatures": list(signatures),
    }


def log_snapshot(runs, *, daemon=(), stale=(), window_s=logs.WINDOW_S):
    return {
        "now": NOW,
        "window_s": window_s,
        "scan_window_s": logs.SCAN_WINDOW_S,
        "sources": [{"kind": "receipts", "path": "/state/receipts", "ok": True, "count": len(runs)}],
        "runs": {row["run_id"]: row for row in runs},
        "daemon": {"signatures": list(daemon), "sources": []},
        "stale": list(stale),
        "budget": {"bytes": 0, "used": 0, "files": 0, "skipped": 0},
        "coverage": {"run_dirs": len(runs), "scanned": len(runs), "run_rows": len(runs)},
    }


class LogParseTests(unittest.TestCase):
    def test_each_captured_fixture_yields_its_signature(self):
        expected = {
            "oomkill.log": {"Fatal", "OOMKill"},
            "head_container_gone.log": {"RuntimeError"},
            "fused_moe_attr.log": {"AttributeError"},
            "checkpoint_missing.log": {"FileNotFoundError"},
            "hf_cache_missing.log": {"LocalEntryNotFoundError", "OSError"},
            "read_timeout.log": {"TimeoutError", "ReadTimeoutError"},
            "benchmark_zerodiv.log": {"ZeroDivisionError"},
            "engine_request_error.log": {"EngineError", "AssertionError"},
        }
        for name, classes in expected.items():
            with self.subTest(name):
                hits = logs.scan_text((FIXTURES / name).read_text(encoding="utf-8"))
                self.assertEqual({hit["exception"] for hit in hits}, classes)

    def test_benign_fixture_is_silent(self):
        self.assertEqual(
            logs.scan_text((FIXTURES / "benign.log").read_text(encoding="utf-8")), []
        )

    def test_progress_frame_quoting_killed_is_not_a_signature(self):
        line = ('{"schema":"llama-benchy-progress.v1","type":"tokens","count":1,'
                '"snippet":" killed"}')
        self.assertIsNone(logs.classify(line))

    def test_a_bare_traceback_header_is_not_a_signature(self):
        self.assertIsNone(logs.classify("Traceback (most recent call last):"))
        self.assertEqual(
            logs.classify("RuntimeError: head container is not running"),
            ("RuntimeError", "head container is not running"),
        )

    def test_volatile_tokens_collapse_to_one_digest(self):
        a = logs.classify("RuntimeError: [198.51.100.31]:20402: Connection reset by peer")
        b = logs.classify("RuntimeError: [198.51.100.35]:22011: Connection reset by peer")
        self.assertEqual(a, b)
        rank_a = logs.classify("[2026-12-10 04:40:08 TP1 EP3] Scheduler hit an exception: "
                               "Traceback (most recent call last):")
        rank_b = logs.classify("[2026-12-09 06:19:40 TP2 EP0] Scheduler hit an exception: "
                               "Traceback (most recent call last):")
        self.assertEqual(rank_a, rank_b)
        self.assertEqual(logs.digest(*rank_a), logs.digest(*rank_b))

    def test_daemon_lines_group_by_logger_and_masked_message(self):
        lines = (FIXTURES / "daemon_errors.log").read_text(encoding="utf-8").splitlines()
        found = logs._daemon_hits(lines, since=0.0)
        self.assertEqual(
            sorted(row["exception"] for row in found.values()),
            ["executor.WARNING", "runtime.ERROR", "runtime.WARNING"],
        )
        self.assertEqual(logs._daemon_hits(["not a daemon line"], since=0.0), {})


class LogRunFatalTests(unittest.TestCase):
    def test_open_run_oom_kill_is_critical_and_other_classes_warn(self):
        critical = log_run_fatal(snapshot(logs=log_snapshot([
            run_row(open_=True, signatures=[signature("OOMKill", "sglang")]),
        ])))
        self.assertEqual([finding.severity for finding in critical], ["critical"])
        self.assertEqual(critical[0].subject, "run:run-abc123")
        warn = log_run_fatal(snapshot(logs=log_snapshot([
            run_row(open_=True, signatures=[signature()]),
        ])))
        self.assertEqual([finding.severity for finding in warn], ["warn"])

    def test_terminal_run_unrecorded_line_is_info(self):
        rows = log_run_fatal(snapshot(logs=log_snapshot([
            run_row(error_class="watchdog_failed", signatures=[signature()]),
        ])))
        self.assertEqual([finding.severity for finding in rows], ["info"])
        self.assertFalse(rows[0].evidence["accounted"])

    def test_recorded_line_is_withheld_and_keeps_its_evidence(self):
        run = run_row(error_class="boot_failed", signatures=[signature(accounted=True)])
        self.assertEqual(log_run_fatal(snapshot(logs=log_snapshot([run]))), [])
        raw = log_run_fatal(snapshot(suppress=False, logs=log_snapshot([run])))
        self.assertEqual(len(raw), 1)
        self.assertEqual(suppression_reason(raw[0], snapshot()), "run_outcome_recorded")

    def test_missing_log_snapshot_is_no_finding(self):
        self.assertEqual(log_run_fatal(snapshot()), [])
        self.assertEqual(log_run_fatal(snapshot(logs={})), [])


class LogRecurringTests(unittest.TestCase):
    def _runs(self, count, **kwargs):
        return [run_row(run_id=f"run-{n}", signatures=[signature()], **kwargs)
                for n in range(count)]

    def test_two_runs_do_not_fire_and_three_warn(self):
        self.assertEqual(log_signature_recurring(snapshot(logs=log_snapshot(self._runs(2)))), [])
        rows = log_signature_recurring(snapshot(logs=log_snapshot(self._runs(3))))
        self.assertEqual([finding.severity for finding in rows], ["warn"])
        self.assertEqual(rows[0].evidence["run_count"], 3)

    def test_ten_runs_climb_to_critical(self):
        rows = log_signature_recurring(snapshot(logs=log_snapshot(self._runs(10))))
        self.assertEqual([finding.severity for finding in rows], ["critical"])

    def test_one_run_with_many_lines_is_one_run(self):
        run = run_row(run_id="run-a", signatures=[signature(count=9)])
        self.assertEqual(log_signature_recurring(snapshot(logs=log_snapshot([run]))), [])

    def test_all_accounted_is_withheld_as_window_accounted(self):
        runs = self._runs(3)
        for run in runs:
            run["signatures"] = [signature(accounted=True)]
        self.assertEqual(log_signature_recurring(snapshot(logs=log_snapshot(runs))), [])
        raw = log_signature_recurring(snapshot(suppress=False, logs=log_snapshot(runs)))
        self.assertEqual(len(raw), 1)
        self.assertEqual(suppression_reason(raw[0], snapshot()), "window_accounted")


class LogDaemonTests(unittest.TestCase):
    def _daemon(self, count, exception="runtime.ERROR"):
        return {"exception": exception, "message": "unhandled WorkspaceError",
                "digest": "abcd1234", "count": count,
                "first_at": iso(NOW - 60), "last_at": iso(NOW - 60),
                "raw_lines": ["2026-12-10 05:28:58,284 ERROR autofactory.runtime [t] x"]}

    def test_three_occurrences_warn_and_twenty_go_critical(self):
        two = log_snapshot([], daemon=[self._daemon(2)])
        self.assertEqual(log_daemon_signature(snapshot(logs=two)), [])
        three = log_daemon_signature(snapshot(logs=log_snapshot([], daemon=[self._daemon(3)])))
        self.assertEqual([finding.severity for finding in three], ["warn"])
        many = log_daemon_signature(snapshot(logs=log_snapshot([], daemon=[self._daemon(20)])))
        self.assertEqual([finding.severity for finding in many], ["critical"])


class LogSourceStaleTests(unittest.TestCase):
    def _stale(self, age, *, journal_ok=True, journal_lines=10):
        return log_snapshot([], stale=[{
            "kind": "daemon", "path": "/state/logs/autofactoryd.log",
            "age_s": age, "journal_lines": journal_lines, "journal_ok": journal_ok,
        }])

    def test_a_stale_file_with_a_live_journal_warns(self):
        rows = log_source_stale(snapshot(logs=self._stale(3 * 3600)))
        self.assertEqual([finding.severity for finding in rows], ["warn"])
        self.assertEqual(log_source_stale(snapshot(logs=self._stale(3600))), [])

    def test_no_journal_means_no_finding(self):
        self.assertEqual(log_source_stale(snapshot(logs=self._stale(3 * 3600, journal_ok=False))), [])
        self.assertEqual(
            log_source_stale(snapshot(logs=self._stale(3 * 3600, journal_lines=0))), []
        )


class _Cfg:
    def __init__(self, root: Path):
        self.app = types.SimpleNamespace(
            resolver=types.SimpleNamespace(
                turn_cost_usd=5.0, turn_time_s=14400,
            ),
            paths=types.SimpleNamespace(
                repo_dir=str(root), receipts_dir=root / "receipts", logs_dir=root / "logs"
            ),
            omp=types.SimpleNamespace(stages={}),
            watch=types.SimpleNamespace(shared_checkout_path=root / "no-checkout"),
        )


class _Ctx:
    def __init__(self, db, state_dir, clock, cfg=None):
        self.db = db
        self.state_dir = state_dir
        self.clock = clock
        self.cfg = cfg
        self.transport = None
        self.gc = types.SimpleNamespace(interval_s=3600, enabled=True)
        self.deployed_head = "a" * 40
        self.repo_dir = state_dir
        self.remote = "origin"
        self.base_branch = "main"

    def origin_tip(self):
        return "a" * 40

    def worktree(self):
        return {"state": "clean"}


class _DBTestCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.db.sync_nodes_from_fleet(make_test_fleet_config())

    def ctx(self):
        return _Ctx(self.db, self.root, time.time, cfg=_Cfg(self.root))

    def receipt(self, run_id="run-cafe1234", *, name="serve-live-node-30-x.log", text=""):
        directory = self.root / "receipts" / "item-1" / run_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "run.log").write_text("", encoding="utf-8")
        (directory / name).write_text(text, encoding="utf-8")
        return directory


class ReaderTests(_DBTestCase):
    def test_a_receipt_tree_becomes_one_run_snapshot(self):
        self.receipt(text="RuntimeError: head container is not running\n")
        snap = logs.collect(self.ctx(), now=time.time())
        self.assertEqual(snap["coverage"]["run_dirs"], 1)
        self.assertIn("run-cafe1234", snap["runs"])
        row = snap["runs"]["run-cafe1234"]
        self.assertEqual([sig["exception"] for sig in row["signatures"]], ["RuntimeError"])
        self.assertFalse(row["open"])

    def test_a_missing_tree_is_empty_not_an_error(self):
        snap = logs.collect(self.ctx(), now=time.time())
        self.assertEqual(snap["runs"], {})
        self.assertFalse(snap["sources"][0]["ok"])

    def test_a_budget_exhausted_pass_keeps_what_it_read(self):
        for n in range(3):
            self.receipt(f"run-cafe000{n}", text="RuntimeError: head container is not running\n")
        held = logs.PASS_BYTES
        logs.PASS_BYTES = 1
        try:
            snap = logs.collect(self.ctx(), now=time.time())
        finally:
            logs.PASS_BYTES = held
        self.assertGreater(snap["budget"]["skipped"], 0)
        self.assertEqual(snap["budget"]["used"], 1)
        self.assertLess(
            len(snap["runs"]), 3,
            "a budget-stop must leave runs unscanned, not fail the pass",
        )

    def test_a_failed_journal_is_a_source_note_not_a_finding(self):
        self.receipt(text="RuntimeError: head container is not running\n")
        held = logs._journal_lines
        logs._journal_lines = lambda unit, window: ([], {"ok": False, "error": "boom"})
        try:
            snap = logs.collect(self.ctx(), now=time.time())
        finally:
            logs._journal_lines = held
        self.assertFalse(snap["daemon"]["sources"][-1]["ok"])
        self.assertEqual(log_source_stale(snapshot(logs=snap)), [])
        self.assertTrue(snap["runs"])


STALL_SERVE_TEXT = """\
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280] Engine core has spent 61 s in one engine step without finishing; the engine is blocked, not idle. Loop thread stack:
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]   File "/usr/local/lib/python3.12/dist-packages/flashinfer/experimental/b12x/sequence/_shared/disk_table.py", line 361, in _read_staged
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]     self._native.ple_reader_run(
"""


class EngineStallWatchTests(_DBTestCase):
    def test_engine_stall_is_a_warn_finding_with_stack_evidence_not_a_fatal(self):
        self.receipt(text=STALL_SERVE_TEXT)
        snap = logs.collect(self.ctx(), now=time.time())
        row = snap["runs"]["run-cafe1234"]
        self.assertEqual(row["signatures"], [])
        self.assertTrue(row["stalls"]["present"])
        self.assertEqual(row["stalls"]["count"], 1)
        self.assertIn("disk_table.py:361 _read_staged", row["stalls"]["leaf_signature"])
        findings = engine_stall(snapshot(logs=snap))
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].severity, "warn")
        self.assertEqual(findings[0].detector, "engine_stall")
        self.assertEqual(findings[0].evidence["count"], 1)
        self.assertIn("disk_table.py", findings[0].evidence["leaf_signature"])
        # Stall diagnostics are not fatal-line repairs: the run must not be killed.
        self.assertEqual(log_run_fatal(snapshot(logs=snap)), [])

    def test_healthy_slow_load_has_no_engine_stall_finding(self):
        self.receipt(
            text="Model loading took 73.75 GiB memory and 62.699554 seconds\n"
            "init engine took 68.42 s\n"
        )
        snap = logs.collect(self.ctx(), now=time.time())
        row = snap["runs"].get("run-cafe1234", {})
        self.assertFalse(row.get("stalls", {}).get("present", False))
        self.assertEqual(engine_stall(snapshot(logs=snap)), [])


class HandlerTests(_DBTestCase):
    def test_the_pass_writes_report_and_latest_with_the_same_payload(self):
        self.receipt(text="RuntimeError: head container is not running\n")
        result = run_watch(self.ctx(), dry_run=False, apply_repairs=False)
        root = self.root / "sessions" / "watch"
        report = json.loads((Path(result.report_path)).read_text(encoding="utf-8"))
        latest = json.loads((root / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(report, latest)
        self.assertTrue(
            any(row["detector"] == "log_run_fatal" for row in report["findings"]),
            report["findings"],
        )
        persisted = self.db.list_watch_findings()
        self.assertTrue(any(row.detector == "log_run_fatal" for row in persisted))

    def _case(self, state: str):
        return self.db.create_item(
            item_id=f"item-resolver-{state or 'new'}", kind=ItemKind.MAINTENANCE,
            title=f"Resolver case {state or 'new'}", track=Track.SUPPORT,
            stage=Stage.BACKLOG, status=ItemStatus.QUEUED,
            spec={"resolver_case": {"state": state, "key": "watch:abc"}},
        )

    def _close_a_pair(self, case) -> None:
        self.db.upsert_watch_finding(
            key="deadbeef0001", detector="log_run_fatal", severity="warn",
            subject="run:run-gone", evidence={}, state="escalated", actor="test",
        )
        self.db.set_watch_finding_action(
            "deadbeef0001", state="escalated", action="escalated",
            agent_run_id=case.id, actor="test",
        )
        run_watch(self.ctx(), dry_run=False, apply_repairs=False)
        self.assertEqual(
            self.db.get_watch_finding("deadbeef0001").state, "closed"
        )

    def test_a_case_that_has_begun_a_turn_survives_its_finding_closing(self):
        case = self._case("iterating")
        self._close_a_pair(case)
        self.assertEqual(self.db.get_item(case.id).stage, Stage.BACKLOG)

    def test_a_never_started_case_is_retired_with_its_finding(self):
        case = self._case("")
        self._close_a_pair(case)
        self.assertEqual(self.db.get_item(case.id).stage, Stage.RETIRED)

    def test_the_daemon_sweep_does_not_clear_a_watch_case(self):
        from autofactory import resolver

        case = self._case("new")
        spec = resolver.case_spec(self.db.get_item(case.id))
        spec["key"] = "watch:abc"
        spec["family"] = "watch:log_run_fatal"
        ctx = self.ctx()
        self.assertFalse(resolver._anomaly_clear(self.db, ctx.cfg, spec))
        other = {"key": "sig:stale", "family": "authoring:ValueError"}
        self.assertTrue(resolver._anomaly_clear(self.db, ctx.cfg, other))

    def test_a_closed_case_gets_a_successor_on_the_next_escalation(self):
        from autofactory import resolver
        from autofactory.watch.detectors import Finding
        from autofactory.watch.handler import escalate_finding

        ctx = self.ctx()
        finding = Finding(
            "log_signature_recurring", "warn", "signature:RuntimeError:abcd1234", "recurring",
            {"summary": "recurring", "item_ids": ["item-1"]},
        )
        self.db.upsert_watch_finding(
            key=finding.key, detector=finding.detector, severity=finding.severity,
            subject=finding.subject, evidence=finding.evidence, state="open", actor="test",
        )
        first = escalate_finding(ctx, finding)
        self.assertTrue(first["escalated"])
        self.db.transition_item(
            first["case_item_id"], to_stage=Stage.RETIRED, to_status=ItemStatus.RETIRED,
            actor="test", reason="the pair verified the fix",
        )
        second = escalate_finding(ctx, finding)
        self.assertEqual(second["case_item_id"], first["case_item_id"] + "-r1")
        self.assertEqual(
            resolver.case_spec(self.db.get_item(second["case_item_id"]))["prior_case"],
            first["case_item_id"],
        )


# One real line per emitter entry. The watchdog, launcher-exit, launcher-refusal,
# `level=fatal` and rank lines are the plan's own quoted text (or the emitter's
# literal format); NCCL and CUDA error are the plan's section-4 discriminator.
_QUOTED_FATAL = (
    'ts=2026-12-13T06:54:54.037Z level=fatal node=spark-d325 rank=0 src=engine '
    'event=watchdog.abort timeout_s=120 msg="rank 0 proxy: next_post 7351194"',
    'ts=2026-12-13T06:54:55.270Z level=info node=spark-d325 rank=0 src=launcher '
    'event=launcher.log msg="[aneda-launcher] rank 0: a serve process exited (rc 3); '
    'stopping the rest"',
    'ts=2026-12-13T05:00:00.000Z level=error node=spark-d325 rank=0 src=launcher '
    'event=launcher.log msg="aneda-launcher: pinned snapshot /mnt/beegfs/hub is absent; '
    'refusing to serve another revision"',
    'ts=2026-12-13T04:47:10.284Z level=fatal node=spark-d325 rank=1 src=engine '
    'event=fatal msg="engine/cuda.cu:12: CUDA_CHECK(x): CUDA error: invalid argument"',
    "Traceback (most recent call last):",
    'ts=2026-12-13T04:47:10.284Z level=info node=spark-d325 rank=2 src=engine '
    'event=log.line msg="NCCL error: unhandled system error"',
    'ts=2026-12-13T04:47:10.284Z level=error node=spark-d325 rank=2 src=engine '
    'event=log.line msg="CUDA error: device-side assert triggered"',
    'ts=2026-12-13T04:47:10.284Z level=info node=spark-d325 rank=2 src=engine '
    'event=log.line msg="rank 2 missing from the rendezvous after 600s timeout"',
)

# Routine progress captured from the same serve: never a death. The three NCCL
# lines are verbatim from the healthy Inkling-2-Small TP4 vLLM serve log
# (receipts/item-a040fb100de4/run-cd474141bffe/legs/a1/..._node_0.log:23-24).
_ROUTINE_PROGRESS = (
    'ts=2026-12-13T07:51:54.001Z level=info node=spark-d325 rank=0 src=front event=req.done '
    'id=42 reused=467577 prompt=12 tokens=345',
    'ts=2026-12-13T07:51:54.002Z level=info node=spark-d325 rank=0 src=engine event=moe.oea '
    'keep_top=4 prefer_top=12 min_rows=9',
    'ts=2026-12-13T07:51:54.003Z level=info node=spark-d325 rank=0 src=engine event=turn '
    'slot=0 n=1',
    'ts=2026-12-13T07:51:54.004Z level=info node=spark-d325 rank=0 src=engine event=batch '
    'slot=0 rows=9',
    'ts=2026-12-13T07:51:54.005Z level=info node=spark-d325 rank=0 src=engine event=prefill '
    'chunks=3 tokens=16384',
    'ts=2026-12-13T07:51:54.006Z level=info node=spark-d325 rank=0 src=launcher '
    'event=launcher.log msg="[aneda-launcher] rank 0: front ready on :8000"',
)

# The healthy serve's own lines, verbatim from disk: the vLLM TP4 log
# (receipts/item-a040fb100de4/run-cd474141bffe/legs/a1/..._node_0.log:23-24)
# and the GLM tensorfold log. The private rank address is masked, as tracked
# files must not carry one (test_tracked_address_hygiene).
_VLLM_PROGRESS = (
    '(Worker pid=335) INFO 12-13 12:30:29 [parallel_state.py:1978] world_size=4 rank=0 '
    'local_rank=0 distributed_init_method=tcp://<addr>:25000 backend=nccl',
    '(Worker pid=335) INFO 12-13 12:30:53 [pynccl.py:148] vLLM is using nccl==2.31.2',
    "[tensorfold] all-gathers up to 1024 KiB over RoCE (rank 1 over roceP2p1s0f0+rocep1s0f0; "
    "rank 2 over roceP2p1s0f0+rocep1s0f0; rank 3 over roceP2p1s0f0+rocep1s0f0; b12x's "
    "RoCEnante transport), larger ones over NCCL",
)


class FatalVocabularyTests(unittest.TestCase):
    def test_every_pattern_matches_a_quoted_fatal_line(self):
        for entry in ANEDA_FATAL_LINES:
            with self.subTest(entry.pattern):
                self.assertTrue(
                    any(re.search(entry.pattern, line, re.IGNORECASE)
                        for line in _QUOTED_FATAL),
                    f"{entry.pattern} ({entry.source}) matches none of the quoted lines",
                )

    def test_no_pattern_matches_routine_progress(self):
        for line in _ROUTINE_PROGRESS:
            with self.subTest(line):
                self.assertIsNone(logs.fatal_line_match(line))
                self.assertIsNone(logs.classify(line))

    def test_a_healthy_serve_banner_never_matches(self):
        for line in _VLLM_PROGRESS:
            with self.subTest(line):
                self.assertIsNone(fatal_re.search(line), "composite probe pattern matched")
                self.assertIsNone(logs.fatal_line_match(line))
                self.assertIsNone(logs.fatal_line_match(line, runtime="vllm"))
                self.assertIsNone(logs.classify(line, runtime="vllm"))
                self.assertIsNone(logs.classify(line, runtime="aneda"))

    def test_a_real_nccl_error_still_matches(self) -> None:
        line = '2026-12-13 12:31:10,000 ERROR [engine.py] NCCL error: unhandled system error'
        hit = logs.classify(line, runtime="vllm")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit[0], "EngineStart")

    def test_sglang_server_args_echo_is_not_fatal(self) -> None:
        line = (
            "[2026-12-21 10:10:47] server_args=ServerArgs(model_path='/cache/runtime/labq-patched', "
            "device='cuda', " + "x=1, " * 80
            + "hicache_storage_prefetch_policy='timeout')"
        )
        self.assertIsNone(fatal_re.search(line), "composite probe pattern matched config echo")
        self.assertIsNone(logs.fatal_line_match(line))
        self.assertIsNone(logs.fatal_line_match(line.split("] ", 1)[1]))
        self.assertIsNone(logs.classify(line, runtime="sglang"))

    def test_config_echo_is_not_fatal_even_with_close_keywords(self) -> None:
        line = "server_args=ServerArgs(device='cuda', watchdog_timeout=300)"
        self.assertIsNone(logs.fatal_line_match(line))
        self.assertIsNone(logs.classify(line, runtime="sglang"))

    def test_the_vocabulary_names_its_classes(self):
        expected = {
            0: "WatchdogAbort",
            1: "ServeExited",
            2: "LauncherRefusal",
            3: "Fatal",
            5: "EngineStart",
            6: "EngineStart",
        }
        for index, cls in expected.items():
            with self.subTest(_QUOTED_FATAL[index]):
                hit = logs.classify(_QUOTED_FATAL[index])
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit[0], cls)

    def test_the_rank_rendezvous_line_is_aneda_scoped(self):
        line = _QUOTED_FATAL[7]
        self.assertIsNone(logs.classify(line), "unknown runtime must not guess aneda")
        self.assertIsNone(logs.classify(line, runtime="vllm"))
        hit = logs.classify(line, runtime="aneda")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit[0], "EngineStart")


class FatalRunDetectorTests(_DBTestCase):
    LINE = _QUOTED_FATAL[0]
    PREAMBLE = "boot start\n"

    def _finding(self):
        item = self.db.create_item(
            item_id="item-fatal",
            kind=ItemKind.MODEL,
            title="Aneda fatal line",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        self.db.create_stage_run(
            item_id=item.id,
            stage=item.stage,
            attempt=1,
            runner_kind="ssh_exec",
            run_id="run-fatal1",
        )
        self.receipt("run-fatal1", text=self.PREAMBLE + self.LINE + "\n")
        snap = logs.collect(self.ctx(), now=time.time())
        self.assertIn("run-fatal1", snap["runs"])
        findings = log_run_fatal({"now": time.time(), "logs": snap, "suppress": False})
        self.assertEqual(len(findings), 1, findings)
        return snap, findings[0]

    def test_a_synthetic_watchdog_abort_line_is_a_critical_finding(self):
        _snap, finding = self._finding()
        self.assertEqual(finding.severity, "critical")
        self.assertEqual(finding.evidence["run_id"], "run-fatal1")
        self.assertEqual(finding.evidence["line"], self.LINE)
        self.assertEqual(finding.evidence["offset"], len(self.PREAMBLE))
        self.assertIn("run-fatal1", finding.evidence["artifact"])


class FatalRunRepairTests(_DBTestCase):
    LINE = _QUOTED_FATAL[0]

    def _open_run(self):
        item = self.db.create_item(
            item_id="item-fatal",
            kind=ItemKind.MODEL,
            title="Aneda fatal line",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        directory = self.receipt(run.id, text="boot start\n" + self.LINE + "\n")
        (directory / "receipt.json").write_text('{"receipt_id": "rcpt-1"}\n', encoding="utf-8")
        snap = logs.collect(self.ctx(), now=time.time())
        findings = log_run_fatal({"now": time.time(), "logs": snap, "suppress": False})
        self.assertEqual(len(findings), 1, findings)
        repair_snapshot = {
            "now": time.time(),
            "runs": [run.to_dict()],
            "items": [item.to_dict()],
            "logs": snap,
        }
        return item, run, directory, findings[0], repair_snapshot

    def test_the_run_fails_with_the_line_and_offset_and_is_never_restarted(self):
        item, run, directory, finding, snap = self._open_run()
        result = repairs.apply_allowlist(self.db, finding, snap)
        self.assertTrue(result.applied, result.refusal)
        failed = self.db.get_stage_run(run.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(failed.error_class, "watch_fatal_line")
        self.assertIn(self.LINE, failed.error_detail)
        self.assertIn(f"+{finding.evidence['offset']}", failed.error_detail)
        # The repair states the failure; it never dispatches a replacement run.
        self.assertEqual(len(self.db.list_stage_runs(item_id=item.id)), 1)
        receipt = json.loads((directory / "receipt.json").read_text(encoding="utf-8"))
        self.assertEqual(receipt["failure_class"], "watchdog_abort")
        self.assertEqual(receipt["fatal_line"], self.LINE)
        self.assertEqual(receipt["fatal_offset"], finding.evidence["offset"])
        # Idempotent: the run is no longer open, so a second pass changes nothing.
        again = repairs.apply_allowlist(self.db, finding, snap)
        self.assertFalse(again.applied)
        self.assertIn("not open", again.refusal)
        self.assertEqual(self.db.get_stage_run(run.id).error_detail, failed.error_detail)
        self.assertEqual(len(self.db.list_stage_runs(item_id=item.id)), 1)


class RuntimeScopeTests(_DBTestCase):
    def _run_with(self, runtime: str, text: str) -> None:
        item = self.db.create_item(
            item_id=f"item-{runtime}",
            kind=ItemKind.MODEL,
            title=f"{runtime} arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            recipe_path=f"recipes/{runtime}.yaml",
        )
        recipe = self.root / "recipes" / f"{runtime}.yaml"
        recipe.parent.mkdir(parents=True, exist_ok=True)
        recipe.write_text(f"runtime: {runtime}\n", encoding="utf-8")
        self.db.create_stage_run(
            item_id=item.id,
            stage=item.stage,
            attempt=1,
            runner_kind="ssh_exec",
            run_id=f"run-{runtime}",
        )
        self.receipt(f"run-{runtime}", text=text)

    def test_a_healthy_vllm_boot_is_not_a_fatal_run(self):
        self._run_with("vllm", "\n".join(_VLLM_PROGRESS) + "\n")
        snap = logs.collect(self.ctx(), now=time.time())
        self.assertEqual(snap["runs"]["run-vllm"]["runtime"], "vllm")
        self.assertEqual(snap["runs"]["run-vllm"]["signatures"], [])
        self.assertEqual(
            log_run_fatal({"now": time.time(), "logs": snap, "suppress": False}), []
        )

    def test_the_rank_rendezvous_line_only_fires_on_aneda(self):
        self._run_with("vllm", _QUOTED_FATAL[7] + "\n")
        self.assertEqual(
            logs.collect(self.ctx(), now=time.time())["runs"]["run-vllm"]["signatures"], []
        )
        self._run_with("aneda", _QUOTED_FATAL[7] + "\n")
        snap = logs.collect(self.ctx(), now=time.time())
        self.assertEqual(
            [sig["exception"] for sig in snap["runs"]["run-aneda"]["signatures"]],
            ["EngineStart"],
        )


if __name__ == "__main__":
    unittest.main()
