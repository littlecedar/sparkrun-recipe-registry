"""Unit tests and negative controls for greenfield benchmark & evaluation runners."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import hashlib
import os
import re
import shlex
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from typing import Any
from unittest import mock
import urllib.error
import urllib.request

from autofactory.benchmarks.decision import run_decision_ladder
from autofactory.benchmarks.eval_runner import (
    DEFAULT_MAX_TOKENS,
    NEEDLE_TIMEOUT_CEILING_S,
    chat_completion,
    classify_refusal,
    fetch_served_window,
    needle_request_timeout,
    parse_needle_depths,
    quality_request_timeout,
    run_eval_suite,
    run_house_axis,
    run_needle_axis,
    run_refusal_suite,
)
from autofactory.benchmarks.media import run_media_smoke, verify_artifact_bytes
from autofactory.benchmarks.pooling import run_pooling_ladder
from autofactory.benchmarks.receipts import _valid_chat_quality, evaluate_measured
from autofactory.benchmarks.working_conditions import (
    PREHEAT_CHAT_MAX_TOKENS,
    PREHEAT_PROMPT,
    make_preheat_record,
    run_preheat,
    run_two_pass,
    working_conditions_problems,
)
from autofactory.benchmarks.throughput import (
    GB10_MEMORY_BANDWIDTH_GB_S,
    LLAMA_BENCHY_CORPUS_PREFLIGHT,
    PP_PREGEN_TOLERANCE,
    PP_ROOF_TOKENS_PER_SEC,
    TG_ROOF_TOKENS_PER_SEC,
    SlotGrantError,
    ThroughputResult,
    _ssh_failure_detail,
    build_benchmark_command,
    check_slot_grant,
    measured_decode_tps,
    parse_progress_content_deltas,
    parse_throughput_dir,
    parse_throughput_json_records,
    run_throughput_benchmark,
)
from autofactory.config import NodeConfig
from autofactory.executor import ReadyContext, RecipeMeta, StagedBundle, parse_recipe_meta
from autofactory.pipeline.perf import _default_benchmark_runner, weightless_model_pair
from autofactory.ssh import SSHResult
from tests.support import (
    FakeSSHTransport,
    MockOpenAIServer,
    MockOpenAIState,
    make_test_fleet_config,
    with_working_conditions,
)


def _progress_events(concurrency: int, deltas: int) -> str:
    """llama-benchy progress JSONL: one tokens event per content delta."""
    rows = [
        {
            "schema": "llama-benchy-progress.v1",
            "type": "request_start",
            "request_id": 0,
            "concurrency": concurrency,
            "run_index": 0,
        }
    ]
    rows.extend(
        {"schema": "llama-benchy-progress.v1", "type": "tokens", "request_id": 0, "count": 1}
        for _ in range(deltas)
    )
    return "".join(json.dumps(row) + "\n" for row in rows)


def _make_ready_ctx(local_dir: Path, target_nodes: tuple[NodeConfig, ...] | None = None) -> ReadyContext:
    fleet = make_test_fleet_config()
    bundle = StagedBundle(
        run_id="run-bench-1",
        remote_stage_dir="/home/op/.local/share/autofactory-stage/run-bench-1",
        remote_recipe_path="/home/op/.local/share/autofactory-stage/run-bench-1/recipes/qwen4/arm.yaml",
        remote_profile_path="/home/op/.local/share/autofactory-stage/run-bench-1/benchmarking/standard-suite.yaml",
        remote_outputs_dir="/home/op/.local/share/autofactory-stage/run-bench-1/outputs",
        rewritten_shared_mods=(),
        uses_merged_shared_mods=False,
        recipe_meta=RecipeMeta(model="org/m", model_revision="rev1", runtime="sglang", port=8000, parallel=12),
        staged_relpaths=(),
    )
    return ReadyContext(
        run_id="run-bench-1",
        endpoint="http://198.51.100.31:8000",
        task_id="tid1",
        bundle=bundle,
        target_nodes=target_nodes or (fleet.node_by_id("node-31"),),
        rank_containers=(),
        local_receipt_dir=local_dir,
    )


class ThroughputTests(unittest.TestCase):
    def test_prefill_row_misattribution_negative_control(self) -> None:
        """Negative control: is_context_prefill_phase=True rows MUST be excluded from decode cells."""
        records = [
            # Prefill row with wildly higher ts and bogus ttft — MUST NOT contaminate C1 decode!
            {
                "concurrency": 1,
                "depth": 2048,
                "n_gen": 128,
                "is_context_prefill_phase": True,
                "ts": 4200.0,
                "ttft_ms": 9999.0,
            },
            # Real decode rows for C1
            {
                "concurrency": 1,
                "depth": 2048,
                "n_gen": 128,
                "is_context_prefill_phase": False,
                "ts": 82.0,
                "pp_ts": 1500.0,
                "ttft_ms": 120.0,
            },
            {
                "concurrency": 1,
                "depth": 2048,
                "n_gen": 128,
                "is_context_prefill_phase": False,
                "ts": 84.0,
                "pp_ts": 1520.0,
                "ttft_ms": 130.0,
            },
        ]
        cells, excluded, total = parse_throughput_json_records(records, content_deltas={1: 3})
        self.assertEqual(total, 3)
        self.assertEqual(excluded, 1)
        self.assertEqual(len(cells), 1)
        self.assertAlmostEqual(cells[0].tg_ts_mean, 83.0)
        self.assertAlmostEqual(cells[0].ttft_ms_mean or 0.0, 125.0)
        self.assertEqual(cells[0].samples, 2)

        # Negative control: a payload containing ONLY prefill rows produces 0 decode cells.
        only_prefill, ex2, _ = parse_throughput_json_records([records[0]])
        self.assertEqual(only_prefill, ())
        self.assertEqual(ex2, 1)

    def test_slot_limited_c10_refusal_negative_control(self) -> None:
        """Negative control: llama.cpp --parallel < 10 MUST refuse before launching C10 ladder."""
        with self.assertRaises(SlotGrantError):
            check_slot_grant(granted_slots=4, concurrency_rungs=(1, 2, 4, 10), runtime_name="llamacpp")

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            with self.assertRaises(SlotGrantError):
                run_throughput_benchmark(
                    ctx,
                    ssh,
                    granted_slots=4,
                    concurrency_rungs=(1, 2, 4, 10),
                    runtime_name="llamacpp",
                )
        # Zero SSH calls were issued because slot check refused pre-launch.
        self.assertEqual(ssh.calls, [])

    def test_slot_grant_waiver_for_one_slot_repin_probe(self) -> None:
        """A repin probe may measure a one-slot arm; the waiver is recorded in detail."""
        note = check_slot_grant(
            granted_slots=1,
            concurrency_rungs=(1, 2, 5, 10),
            runtime_name="llamacpp",
            allow_few_slots=True,
        )
        self.assertIn("slot grant waived", note)
        self.assertIn("granted_slots=1", note)
        self.assertIn("max concurrency rung 10", note)
        self.assertEqual(
            check_slot_grant(granted_slots=10, concurrency_rungs=(1, 2, 5, 10)),
            "",
            "a granted ladder needs no waiver note",
        )
        with self.assertRaises(SlotGrantError):
            check_slot_grant(granted_slots=1, concurrency_rungs=(1, 2, 5, 10), runtime_name="llamacpp")

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))

            def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
                if "benchmark performance" in cmd:
                    remote_dir = "/home/op/.local/share/autofactory-stage/run-bench-1/outputs/throughput"
                    payload = json.dumps(
                        [
                            {"concurrency": c, "depth": 0, "n_gen": 128, "is_context_prefill_phase": False, "ts": 100.0 + c}
                            for c in (1, 2, 5, 10)
                        ]
                    ).encode("utf-8")
                    ssh.set_remote_files(
                        fleet.head_node,
                        remote_dir,
                        {"ladder.yaml": b"summary: ok\n", "runs/run-1.json": payload},
                    )
                    return SSHResult(node.host, cmd, 0, "done\n", "")
                if cmd.startswith("mkdir -p "):
                    return SSHResult(node.host, cmd, 0, "", "")
                return None

            ssh.add_handler(_handle)
            res = run_throughput_benchmark(
                ctx,
                ssh,
                granted_slots=1,
                concurrency_rungs=(1, 2, 5, 10),
                runtime_name="llamacpp",
                slot_cap=1,
                allow_few_slots=True,
            )
        self.assertTrue(res.ok, res.detail)
        self.assertTrue(res.detail.startswith("slot grant waived"), res.detail)
        self.assertEqual([c.concurrency for c in res.cells], [1, 2, 5, 10])

    def test_vllm_two_slot_grant_refuses_before_launch(self) -> None:
        """max_num_seqs=2 cannot serve the shared c=1/2/5/10 ladder; 10 can."""
        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            with self.assertRaises(SlotGrantError):
                run_throughput_benchmark(
                    ctx,
                    ssh,
                    granted_slots=2,
                    concurrency_rungs=(1, 2, 5, 10),
                    runtime_name="vllm",
                )
            # Zero SSH calls were issued because the slot check refused pre-launch.
            self.assertEqual(ssh.calls, [])

            def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
                if "benchmark performance" in cmd:
                    remote_dir = "/home/op/.local/share/autofactory-stage/run-bench-1/outputs/throughput"
                    payload = json.dumps(
                        [
                            {"concurrency": c, "depth": 0, "n_gen": 128, "is_context_prefill_phase": False, "ts": 100.0 + c}
                            for c in (1, 2, 5, 10)
                        ]
                    ).encode("utf-8")
                    ssh.set_remote_files(
                        fleet.head_node,
                        remote_dir,
                        {"ladder.yaml": b"summary: ok\n", "runs/run-1.json": payload},
                    )
                    return SSHResult(node.host, cmd, 0, "done\n", "")
                if cmd.startswith("mkdir -p "):
                    return SSHResult(node.host, cmd, 0, "", "")
                return None

            ssh.add_handler(_handle)
            res = run_throughput_benchmark(
                ctx,
                ssh,
                granted_slots=10,
                concurrency_rungs=(1, 2, 5, 10),
                runtime_name="vllm",
            )
        self.assertTrue(res.ok, res.detail)
        self.assertEqual([c.concurrency for c in res.cells], [1, 2, 5, 10])

    def test_run_throughput_benchmark_uses_staged_profile_and_hashes_artifacts(self) -> None:
        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        seen_cmds: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            seen_cmds.append(cmd)
            if "benchmark performance" in cmd:
                remote_dir = "/home/op/.local/share/autofactory-stage/run-bench-1/outputs/throughput"
                payload = json.dumps(
                    [
                        {"concurrency": 1, "depth": 0, "n_gen": 128, "is_context_prefill_phase": True, "ts": 9000.0},
                        {"concurrency": 1, "depth": 0, "n_gen": 128, "is_context_prefill_phase": False, "ts": 91.5},
                        {"concurrency": 10, "depth": 0, "n_gen": 128, "is_context_prefill_phase": False, "ts": 412.0},
                    ]
                ).encode("utf-8")
                ssh.set_remote_files(
                    fleet.head_node,
                    remote_dir,
                    {
                        "ladder.yaml": b"summary: ok\n",
                        "runs/run-1.json": payload,
                    },
                )
                ssh.set_remote_files(
                    fleet.head_node,
                    "/home/op/.cache/sparkrun/benchmarks/bench_test1/runs",
                    {
                        "000_d0_c1.log": _progress_events(1, 3).encode(),
                        "003_d0_c10.log": _progress_events(10, 3).encode(),
                    },
                )
                return SSHResult(
                    node.host, cmd, 0, "State directory: /home/op/.cache/sparkrun/benchmarks/bench_test1\n", ""
                )
            if cmd.startswith("mkdir -p "):
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            res = run_throughput_benchmark(ctx, ssh, granted_slots=12, concurrency_rungs=(1, 10))
        self.assertTrue(res.ok)
        self.assertEqual(res.prefill_rows_excluded, 1)
        self.assertEqual([c.concurrency for c in res.cells], [1, 10])
        self.assertAlmostEqual(res.cells[0].tg_ts_mean, 91.5)
        self.assertAlmostEqual(res.cells[1].tg_ts_mean, 412.0)
        self.assertIn("runs/run-1.json", res.artifact_sha256)
        self.assertIn("ladder.yaml", res.artifact_sha256)
        # The console and the per-task llama-benchy logs are receipt evidence too.
        self.assertIn("throughput-logs/benchmark-console.log", res.artifact_sha256)
        self.assertIn("throughput-logs/runs/000_d0_c1.log", res.artifact_sha256)
        bench_cmd = next(c for c in seen_cmds if "benchmark performance" in c)
        self.assertIn("--skip-run", bench_cmd)
        self.assertIn("--fresh", bench_cmd)
        self.assertIn("-b emit_progress=-", bench_cmd)
        self.assertIn("--profile /home/op/.local/share/autofactory-stage/run-bench-1/benchmarking/standard-suite.yaml", bench_cmd)
        self.assertNotIn("sparkrun-recipe-registry", bench_cmd)

    def test_stale_empty_llama_benchy_corpus_is_cleared_before_ladder(self) -> None:
        """item-16470cc1f0e4: a zero-byte corpus cache must be moved aside.

        llama-benchy's prompts.py divides by the corpus length, so a fetched-but-empty
        ``$HOME/.cache/llama-benchy/*.txt`` aborts the first ladder task.  The preflight
        keeps a non-empty corpus and renames only a stale empty one.
        """
        with tempfile.TemporaryDirectory() as td:
            corpus_dir = Path(td) / ".cache" / "llama-benchy"
            corpus_dir.mkdir(parents=True)
            zero = corpus_dir / "zero.txt"
            zero.write_bytes(b"")
            good = corpus_dir / "good.txt"
            good.write_bytes(b"the quick brown fox " * 100)
            aged = time.time() - 600
            os.utime(zero, (aged, aged))
            os.utime(good, (aged, aged))

            proc = subprocess.run(
                ["bash", "-c", LLAMA_BENCHY_CORPUS_PREFLIGHT],
                env={**os.environ, "HOME": td},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("zero.txt", proc.stdout)
            self.assertFalse(zero.exists())
            self.assertTrue(Path(f"{zero}.empty").exists())
            self.assertTrue(good.exists())
            self.assertFalse(Path(f"{good}.empty").exists())

        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        seen_cmds: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            seen_cmds.append(cmd)
            if "llama-benchy" in cmd:
                moved = "/home/op/.cache/llama-benchy/zero.txt"
                return SSHResult(node.host, cmd, 0, f"renamed '{moved}' -> '{moved}.empty'\n", "")
            if "benchmark performance" in cmd:
                remote_dir = "/home/op/.local/share/autofactory-stage/run-bench-1/outputs/throughput"
                payload = json.dumps(
                    [
                        {
                            "concurrency": 1,
                            "depth": 0,
                            "n_gen": 128,
                            "is_context_prefill_phase": False,
                            "ts": 100.0,
                        }
                    ]
                ).encode("utf-8")
                ssh.set_remote_files(
                    fleet.head_node,
                    remote_dir,
                    {"ladder.yaml": b"summary: ok\n", "runs/run-1.json": payload},
                )
                return SSHResult(node.host, cmd, 0, "done\n", "")
            if cmd.startswith("mkdir -p "):
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            res = run_throughput_benchmark(ctx, ssh, granted_slots=12, concurrency_rungs=(1,))
        self.assertTrue(res.ok, res.detail)
        preflight_idx = next(i for i, c in enumerate(seen_cmds) if "llama-benchy" in c)
        ladder_idx = next(i for i, c in enumerate(seen_cmds) if "benchmark performance" in c)
        self.assertLess(preflight_idx, ladder_idx)
        self.assertIn("stale empty llama-benchy corpus", res.detail)
        self.assertIn("zero.txt", res.detail)

    def test_failed_ladder_still_persists_console_and_task_logs(self) -> None:
        """rcpt-1aebcf26313d: "schedule did not complete" left no runs JSON or bench log."""
        fleet = make_test_fleet_config()
        failures = {"plain": "Step 2/3: Running benchmark (llama-benchy)...\n"
                            "Error: Benchmark incomplete; schedule did not complete\n"}

        def _run(with_state: bool):
            ssh = FakeSSHTransport(fleet)

            def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
                if "benchmark performance" in cmd:
                    ssh.set_remote_files(
                        fleet.head_node,
                        "/home/op/.cache/sparkrun/benchmarks/bench_test1/runs",
                        {
                            "000_d0_c1.log": (
                                "Error: connection refused to http://198.51.100.33:8000\n"
                                + _progress_events(1, 3)
                            ).encode(),
                        },
                    )
                    stdout = failures["plain"]
                    if with_state:
                        stdout = (
                            "State directory: /home/op/.cache/sparkrun/benchmarks/bench_test1\n"
                            + stdout
                        )
                    return SSHResult(node.host, cmd, 1, stdout, "")
                if cmd.startswith("mkdir -p "):
                    return SSHResult(node.host, cmd, 0, "", "")
                return None

            ssh.add_handler(_handle)
            with tempfile.TemporaryDirectory() as td:
                ctx = _make_ready_ctx(Path(td))
                res = run_throughput_benchmark(ctx, ssh, granted_slots=12, concurrency_rungs=(1, 10))
                logs = ctx.local_receipt_dir / "throughput-logs"
                console = (logs / "benchmark-console.log").read_text(encoding="utf-8")
                task_log = logs / "runs" / "000_d0_c1.log"
                task_text = task_log.read_text(encoding="utf-8") if task_log.is_file() else None
                return res, console, task_text

        res, console, task_text = _run(with_state=True)
        self.assertFalse(res.ok)
        self.assertIn("schedule did not complete", res.detail)
        self.assertIn("schedule did not complete", console)
        self.assertIsNotNone(task_text)
        self.assertIn("connection refused", task_text or "")
        self.assertIn("throughput-logs/benchmark-console.log", res.artifact_sha256)
        self.assertIn("throughput-logs/runs/000_d0_c1.log", res.artifact_sha256)

        # Mutation: without the state-directory line the console still lands,
        # and the receipt says exactly which evidence is missing.
        res2, console2, task_text2 = _run(with_state=False)
        self.assertFalse(res2.ok)
        self.assertIn("per-task llama-benchy logs are missing", res2.detail)
        self.assertIn("schedule did not complete", console2)
        self.assertIsNone(task_text2)
        self.assertIn("throughput-logs/benchmark-console.log", res2.artifact_sha256)
        self.assertNotIn("throughput-logs/runs/000_d0_c1.log", res2.artifact_sha256)

    def test_terminal_timeout_keeps_transport_error_and_stderr_and_skips_run_download(self) -> None:
        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        seen: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            seen.append(cmd)
            if "STATE=" in cmd:
                return SSHResult(node.host, cmd, 0, "STATE=terminated\nPGID=4242\n", "")
            if "benchmark performance" in cmd:
                return SSHResult(
                    node.host,
                    cmd,
                    None,
                    "State directory: /home/op/.cache/sparkrun/benchmarks/bench_test1\n"
                    "progress-stdout tail\n",
                    "progress-stderr line\n",
                    transport_error="ssh command timed out after 4800.0s",
                    timed_out=True,
                )
            if cmd.startswith("mkdir -p "):
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        ssh.set_remote_files(
            fleet.head_node,
            "/home/op/.cache/sparkrun/benchmarks/bench_test1/runs",
            {"000_d0_c1.log": b"must not be downloaded\n"},
        )
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            res = run_throughput_benchmark(ctx, ssh, granted_slots=12, concurrency_rungs=(1,))
            console = (
                ctx.local_receipt_dir / "throughput-logs" / "benchmark-console.log"
            ).read_text(encoding="utf-8")
        self.assertFalse(res.ok)
        self.assertTrue(res.terminal)
        self.assertTrue(res.timed_out)
        self.assertIsNone(res.returncode)
        self.assertEqual(res.transport_error, "ssh command timed out after 4800.0s")
        self.assertEqual(res.remote_cleanup_state, "terminated")
        self.assertIn("remote cleanup terminated", res.detail)
        self.assertIn("ssh command timed out after 4800.0s", res.detail)
        self.assertIn("progress-stderr line", res.detail)
        self.assertIn("progress-stderr line", console)
        self.assertIn("benchmark timeout", res.detail)
        self.assertIn("throughput-logs/benchmark-console.log", res.artifact_sha256)
        self.assertNotIn("throughput-logs/runs/000_d0_c1.log", res.artifact_sha256)
        self.assertEqual([c for c in ssh.calls if c.kind == "download"], [])
        wrapped = next(cmd for cmd in seen if "benchmark performance" in cmd)
        self.assertIn("setsid --wait", wrapped)
        self.assertIn(".owned-run-", wrapped)
        payload = res.to_dict()
        self.assertTrue(payload["terminal"])
        self.assertTrue(payload["timed_out"])
        self.assertEqual(payload["transport_error"], "ssh command timed out after 4800.0s")
        self.assertEqual(payload["remote_cleanup_state"], "terminated")
        self.assertIn("progress-stderr line", payload["detail"])
        self.assertTrue(payload["marker_dir"].startswith("/home/op/"))

        # Mutation control: the old ``stderr or stdout or transport_error`` tail
        # silently drops the timeout whenever progress stderr is non-empty.
        raw = SSHResult(
            fleet.head_node.host,
            "benchmark",
            None,
            "progress-stdout\n",
            "progress-stderr line\n",
            transport_error="ssh command timed out after 4800.0s",
            timed_out=True,
        )
        old_tail = (
            raw.stderr.strip() or raw.stdout.strip() or raw.transport_error or ""
        )[-1000:]
        self.assertNotIn("timed out", old_tail)
        detail = _ssh_failure_detail(raw)
        self.assertIn("ssh command timed out after 4800.0s", detail)
        self.assertIn("progress-stderr line", detail)


    def test_multi_host_benchmark_command_targets_rank_zero(self) -> None:
        """A multi-node serve must be passed as ONE --hosts value, rank 0 first.

        ``-H/--hosts`` is a single-value click option: the pre-fix builder emitted
        it once per host, so the last (a worker rank with no API server) won and
        llama-benchy warmed up against a dead endpoint — zero requests, then
        "Benchmark incomplete; schedule did not complete".
        """
        hosts = ("198.51.100.31", "198.51.100.33")
        cmd = build_benchmark_command(
            remote_recipe_path="/s/recipes/x.yaml",
            remote_profile_path="/s/benchmarking/ladder.yaml",
            remote_output_yaml="/s/outputs/throughput/ladder.yaml",
            cluster_name="WOPR",
            target_hosts=hosts,
            env_prefix="export X=1",
        )
        argv = shlex.split(cmd.split("; ", 1)[1])
        host_option_tokens = [argv[i + 1] for i, tok in enumerate(argv) if tok in ("-H", "--hosts")]
        self.assertEqual(host_option_tokens, ["198.51.100.31,198.51.100.33"])

    def test_build_benchmark_command_joins_four_hosts_under_one_hosts_flag(self) -> None:
        hosts = ("node-31", "node-32", "node-33", "node-34")
        cmd = build_benchmark_command(
            remote_recipe_path="/home/op/.local/share/autofactory-stage/run-bench-1/recipes/explore/x.yaml",
            remote_profile_path="/home/op/.local/share/autofactory-stage/run-bench-1/benchmarking/standard-suite.yaml",
            remote_output_yaml="/home/op/.local/share/autofactory-stage/run-bench-1/outputs/throughput/ladder.yaml",
            cluster_name="WOPR",
            target_hosts=hosts,
            env_prefix="SPARKRUN_HOME=/home/op/.sparkrun",
        )
        argv = shlex.split(cmd.split("; ", 1)[1])
        self.assertEqual(
            [argv[i + 1] for i, tok in enumerate(argv) if tok in ("-H", "--hosts")],
            [",".join(hosts)],
        )
        self.assertEqual(cmd.count(" --hosts "), 1)
        self.assertNotIn(" -H ", cmd)

    def test_multi_host_command_reaches_stub_while_repeated_h_flags_send_nothing(self) -> None:
        """Mutation control for the click last-wins host trap, against a real HTTP stub.

        The parser below reproduces click's single-value option semantics exactly:
        repeated ``-H`` keeps the last value, one comma-separated value lists all
        hosts.  Post-fix the benchmark reaches rank 0's stub and completes a warmup
        request; the pre-fix repeated-flag shape resolves to the worker rank, which
        serves nothing, so zero requests arrive.
        """

        def click_hosts(argv: list[str]) -> list[str]:
            value = ""
            i = 0
            while i < len(argv):
                token = argv[i]
                if token in ("-H", "--hosts"):
                    value = argv[i + 1]
                    i += 2
                    continue
                if token.startswith("--hosts="):
                    value = token.split("=", 1)[1]
                i += 1
            return [h for h in value.split(",") if h]

        def warmup(base_url: str, model: str) -> int:
            body = json.dumps(
                {"model": model, "messages": [{"role": "user", "content": "Warmup " * 10}], "max_tokens": 1}
            ).encode()
            req = urllib.request.Request(
                base_url + "/chat/completions", data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status

        hosts = ("198.51.100.31", "198.51.100.33")
        stub = MockOpenAIServer(MockOpenAIState(model_id="org/m")).start()
        try:
            cmd = build_benchmark_command(
                remote_recipe_path="/s/recipes/x.yaml",
                remote_profile_path="/s/benchmarking/ladder.yaml",
                remote_output_yaml="/s/outputs/throughput/ladder.yaml",
                cluster_name="WOPR",
                target_hosts=hosts,
                env_prefix="export X=1",
            )
            argv = shlex.split(cmd.split("; ", 1)[1])
            resolved = click_hosts(argv)
            self.assertEqual(resolved, list(hosts))
            # rank 0 is the API server; the second host is a worker with no server.
            # sparkrun appends /v1 to http://<host>:<port> for llama-benchy.
            routes = {hosts[0]: stub.base_url + "/v1", hosts[1]: "http://127.0.0.1:1"}
            self.assertEqual(warmup(routes[resolved[0]], "org/m"), 200)
            self.assertEqual(len(stub.state.requests), 1)

            # Mutation control: the pre-fix command repeated -H once per host.
            old_argv = list(argv)
            at = old_argv.index("--hosts")
            old_argv[at : at + 2] = [token for h in hosts for token in ("-H", h)]
            old_resolved = click_hosts(old_argv)
            self.assertEqual(old_resolved, [hosts[1]])
            with self.assertRaises(urllib.error.URLError):
                warmup(routes[old_resolved[0]], "org/m")
            self.assertEqual(len(stub.state.requests), 1)
        finally:
            stub.stop()

    def test_multi_node_throughput_passes_all_hosts_in_one_option(self) -> None:
        """run_throughput_benchmark must carry every target node into the head command."""
        fleet = make_test_fleet_config()
        ssh = FakeSSHTransport(fleet)
        seen_cmds: list[str] = []

        def _handle(node: NodeConfig, cmd: str, _stdin: str | None) -> SSHResult | None:
            seen_cmds.append(cmd)
            if "benchmark performance" in cmd:
                remote_dir = "/home/op/.local/share/autofactory-stage/run-bench-1/outputs/throughput"
                ssh.set_remote_files(
                    fleet.head_node,
                    remote_dir,
                    {"ladder.yaml": b"summary: ok\n", "runs/run-1.json": b"[]\n"},
                )
                return SSHResult(node.host, cmd, 0, "done\n", "")
            if cmd.startswith("mkdir -p "):
                return SSHResult(node.host, cmd, 0, "", "")
            return None

        ssh.add_handler(_handle)
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(
                Path(td),
                target_nodes=(fleet.node_by_id("node-31"), fleet.node_by_id("node-33")),
            )
            run_throughput_benchmark(ctx, ssh, granted_slots=12, concurrency_rungs=(1, 10))
        bench_cmd = next(c for c in seen_cmds if "benchmark performance" in c)
        self.assertEqual(bench_cmd.count("--hosts"), 1)
        self.assertIn("--hosts 198.51.100.31,198.51.100.33", bench_cmd)

    def test_llama_benchy_benchmarks_payload_parses_decode_cells(self) -> None:
        """llama-benchy 0.4 aggregates one record per concurrency with tg_throughput.values."""
        payload = {
            "model": "org/m",
            "max_concurrency": 10,
            "benchmarks": [
                {
                    "concurrency": 1,
                    "prompt_size": 2048,
                    "response_size": 128,
                    "is_context_prefill_phase": False,
                    "tg_throughput": {"mean": 60.0, "std": 1.0, "values": [59.0, 60.0, 61.0]},
                    "pp_throughput": {"mean": 2500.0, "std": 10.0, "values": [2490.0, 2500.0, 2510.0]},
                },
                {
                    "concurrency": 10,
                    "prompt_size": 2048,
                    "response_size": 128,
                    "is_context_prefill_phase": False,
                    "tg_throughput": {"mean": 200.0, "std": 2.0, "values": [198.0, 200.0, 202.0]},
                    "pp_throughput": {"mean": 2400.0, "std": 10.0, "values": [2390.0, 2400.0, 2410.0]},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "ladder.json").write_text(json.dumps(payload), encoding="utf-8")
            runs = d / "runs"
            runs.mkdir()
            (runs / "000_d0_c1.log").write_text(_progress_events(1, 3), encoding="utf-8")
            (runs / "003_d0_c10.log").write_text(_progress_events(10, 3), encoding="utf-8")
            res = parse_throughput_dir(d, task_runs_dir=runs, slot_cap=2)
        self.assertTrue(res.ok, res.detail)
        self.assertEqual([c.concurrency for c in res.cells], [1, 10])
        self.assertEqual(res.cells[0].samples, 3)
        self.assertEqual(res.cells[0].prompt_tokens, 2048)
        self.assertEqual(res.cells[0].decode_tokens, 128)
        self.assertAlmostEqual(res.cells[0].tg_ts_mean, 60.0)
        self.assertAlmostEqual(res.cells[1].tg_ts_median, 200.0)
        self.assertEqual(res.cells[1].slot_cap, 2)

    def test_empty_json_or_yaml_only_dir_fails_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "ladder.yaml").write_text("status: ok\n", encoding="utf-8")
            (d / "empty.json").write_text("[]\n", encoding="utf-8")
            res = parse_throughput_dir(d)
            self.assertFalse(res.ok)
            self.assertEqual(res.cells, ())


class ThroughputEvidenceGuardTests(unittest.TestCase):
    """Guards for the FLUNG receipt rcpt-5226856c9749: impossible rates and gaps.

    Its c1 row carried tg 4,138.47 tok/s from a single 128-token sampler block
    and pp 760,479 tok/s from a pre-generation chunk; both were accepted.
    """

    def _record(self, **overrides: Any) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "concurrency": 1,
            "depth": 2048,
            "n_gen": 128,
            "is_context_prefill_phase": False,
            "ts": 90.0,
        }
        rec.update(overrides)
        return rec

    def test_tg_physical_roof_rejects_single_block_sampler_spread(self) -> None:
        cells, _, _ = parse_throughput_json_records(
            [self._record(ts=4138.47)], content_deltas={1: 3}
        )
        self.assertFalse(cells[0].decode_measurable)
        self.assertIsNone(cells[0].tg_ts_mean)
        self.assertIn("exceeds the GB10 physical roof", cells[0].decode_reason)
        self.assertIn("%.0f tok/s" % TG_ROOF_TOKENS_PER_SEC, cells[0].decode_reason)
        self.assertIn("%.0f GB/s" % GB10_MEMORY_BANDWIDTH_GB_S, cells[0].decode_reason)

        # Mutation proof: the same shape inside the roof IS measured.
        cells, _, _ = parse_throughput_json_records(
            [self._record(ts=20.0)], content_deltas={1: 3}
        )
        self.assertTrue(cells[0].decode_measurable)
        self.assertAlmostEqual(cells[0].tg_ts_mean or 0.0, 20.0)

    def test_decode_requires_two_emission_gaps(self) -> None:
        for deltas, gap_word in ((2, "1 emission gap(s)"), (1, "0 emission gap(s)")):
            cells, _, _ = parse_throughput_json_records(
                [self._record(ts=20.0)], content_deltas={1: deltas}
            )
            self.assertFalse(cells[0].decode_measurable)
            self.assertIsNone(cells[0].tg_ts_mean)
            self.assertIn(
                "%d content delta(s) = %s" % (deltas, gap_word), cells[0].decode_reason
            )

        # Mutation proof: three deltas (two gaps) measure the same row.
        cells, _, _ = parse_throughput_json_records(
            [self._record(ts=20.0)], content_deltas={1: 3}
        )
        self.assertTrue(cells[0].decode_measurable)

    def test_missing_content_delta_evidence_fails_closed(self) -> None:
        for evidence in (None, {}):
            cells, _, _ = parse_throughput_json_records(
                [self._record(ts=20.0)], content_deltas=evidence
            )
            self.assertFalse(cells[0].decode_measurable)
            self.assertIsNone(cells[0].tg_ts_mean)
            self.assertIn("no content-delta evidence", cells[0].decode_reason)

        # Mutation proof: supplying the evidence flips the same row to measured.
        cells, _, _ = parse_throughput_json_records(
            [self._record(ts=20.0)], content_deltas={1: 3}
        )
        self.assertTrue(cells[0].decode_measurable)

    def test_pre_generation_pp_chunk_is_not_recorded(self) -> None:
        # FLUNG c1: prompt 2048 / e2e_ttft 9651 ms bounds a real pp at 212 tok/s;
        # 760,479 is the pre-generation (role/template) chunk, not prefill.
        rec = self._record(pp_ts=760479.0, e2e_ttft=9651.0)
        cells, _, _ = parse_throughput_json_records([rec], content_deltas={1: 3})
        # The recorded rate is a phantom, but the first content token is real
        # prefill: 2048 / 9.651 s = 212.21 tok/s replaces it, never 760,479.
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 212.2, places=1)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)
        self.assertIn("derived from the first content token", cells[0].pp_reason)
        self.assertIn("e2e_ttft 9651.0 ms", cells[0].pp_reason)
        self.assertIn("recorded 760479.00 tok/s", cells[0].pp_reason)
        self.assertTrue(cells[0].decode_measurable)  # tg 90 is fine

        # Mutation proof: 30k tok/s is inside the roof and consistent with a
        # 60 ms first-content token (bound 34,133), so it is recorded.
        cells, _, _ = parse_throughput_json_records(
            [self._record(pp_ts=30000.0, e2e_ttft=60.0)], content_deltas={1: 3}
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 30000.0)
        self.assertEqual(cells[0].pp_reason, "")

        # Roof alone (no e2e bound): anything above PP_ROOF is never recorded.
        cells, _, _ = parse_throughput_json_records(
            [self._record(pp_ts=PP_ROOF_TOKENS_PER_SEC + 1.0)], content_deltas={1: 3}
        )
        self.assertIsNone(cells[0].pp_ts_mean)
        self.assertIn("exceeds the GB10 physical roof", cells[0].pp_reason)

    def test_aggregate_pp_bound_scales_with_concurrency(self) -> None:
        """llama-benchy pp_throughput is the aggregate over the cell's streams.

        The Qwen4 receipt recorded pp 81.457 tok/s at c5 and 77.371 at c10, both
        real prefill (pp_req 16.3/8.9 tok/s) refused against the single-request
        bound 2048 / e2e_ttft = 17.94/9.20 tok/s. The aggregate bound is
        concurrency * prompt / e2e_ttft = 89.70/92.06 tok/s.
        """
        for conc, pp, e2e_ms in ((5, 81.457, 114157.1), (10, 77.371, 222488.3)):
            # Mutation proof: the old single-request bound refused this row, so
            # the case only passes once the bound carries the concurrency factor.
            self.assertGreater(pp, PP_PREGEN_TOLERANCE * 2048 / (e2e_ms / 1000.0))
            cells, _, _ = parse_throughput_json_records(
                [self._record(concurrency=conc, pp_ts=pp, e2e_ttft=e2e_ms)],
                content_deltas={conc: 3},
                slot_cap=conc,
            )
            self.assertEqual(cells[0].concurrency, conc)
            self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, pp)
            self.assertEqual(cells[0].pp_reason, "")

        # FLUNG c10 declares no slot grant, so it holds one slot and its 200.393
        # tok/s row stays refused against the 36.31 tok/s single-slot bound.
        self.assertGreater(200.393, PP_PREGEN_TOLERANCE * 2048 / 56.4053)
        cells, _, _ = parse_throughput_json_records(
            [self._record(concurrency=10, pp_ts=200.393, e2e_ttft=56405.3)],
            content_deltas={10: 3},
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 36.31, places=2)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)

    def test_slot_cap_limits_the_aggregate_pp_bound(self) -> None:
        """A serve whose max_num_seqs sits under the rung holds only its slots.

        The Nemotron 3.5 Super VL c10 row recorded 794.84 tok/s aggregate across
        two declared slots; against the one-slot bound 617.96 tok/s it was
        refused at 5x. With slot_cap=2 the bound is 1235.92 tok/s.
        """
        row = self._record(concurrency=10, pp_ts=794.84, e2e_ttft=13256.2)
        cells, _, _ = parse_throughput_json_records(
            [row], content_deltas={10: 3}, slot_cap=2
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 794.84)
        self.assertEqual(cells[0].pp_reason, "")
        self.assertEqual(cells[0].slot_cap, 2)
        self.assertEqual(cells[0].to_dict()["slot_cap"], 2)

        # Mutation proof: without a declared grant the same row holds one slot
        # and is refused at the 617.96 tok/s bound with no slot_cap fallback to
        # the full concurrency.
        cells, _, _ = parse_throughput_json_records([row], content_deltas={10: 3})
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 154.5, places=1)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)
        self.assertIn("1 streams x prompt 2048", cells[0].pp_reason)

        # Mutation proof: the cap tightens the guard. A 2000 tok/s row is
        # refused across two slots (1235.92) but recorded when the grant covers
        # the whole rung (6179.61).
        fast = self._record(concurrency=10, pp_ts=2000.0, e2e_ttft=13256.2)
        cells, _, _ = parse_throughput_json_records(
            [fast], content_deltas={10: 3}, slot_cap=2
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 308.99, places=2)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)
        self.assertIn("2 streams x prompt 2048", cells[0].pp_reason)
        cells, _, _ = parse_throughput_json_records(
            [fast], content_deltas={10: 3}, slot_cap=10
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 2000.0)
        self.assertEqual(cells[0].pp_reason, "")

    def test_aggregate_bound_does_not_disable_the_pregen_guard(self) -> None:
        # A c10 pre-generation chunk: 760,479 tok/s is 8,262x the aggregate
        # bound 92.06 tok/s, so the concurrency factor does not excuse it.
        cells, _, _ = parse_throughput_json_records(
            [self._record(concurrency=10, pp_ts=760479.0, e2e_ttft=222488.3)],
            content_deltas={10: 3},
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 9.2, places=1)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)
        self.assertIn("e2e_ttft 222488.3 ms", cells[0].pp_reason)
        self.assertTrue(cells[0].decode_measurable)

    def test_slot_cap_scales_the_aggregate_pp_bound(self) -> None:
        # A rung wider than the serve's grant cannot aggregate one request per
        # stream: the pre-generation bound scales with min(concurrency, slot_cap),
        # so a serve that declares no grant holds exactly one slot.
        rec = self._record(concurrency=10, depth=512, pp_ts=40_000.0, e2e_ttft=1000.0)
        cells, _, _ = parse_throughput_json_records([rec], content_deltas={10: 3})
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 512.0)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)

        # Mutation proof: the bound scales with the declared slot count, and a
        # cap beyond the rung cannot widen it past the rung itself.
        cells, _, _ = parse_throughput_json_records(
            [rec], content_deltas={10: 3}, slot_cap=10
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 5120.0)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)
        self.assertEqual(cells[0].slot_cap, 10)

        cells, _, _ = parse_throughput_json_records(
            [rec], content_deltas={10: 3}, slot_cap=20
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 5120.0)
        self.assertEqual(cells[0].slot_cap, 20)

    def test_content_free_first_chunk_pp_is_derived_from_first_content_token(self) -> None:
        """picom dsfront opens every stream with a role delta, so llama-benchy's
        ttfr-based pp (48,170.34 tok/s) is a phantom; e2e_ttft 401.7 ms bounds
        the real first content token at 2048 / 0.4017 s = 5098.33 tok/s."""
        cells, _, _ = parse_throughput_json_records(
            [self._record(pp_ts=48170.34, e2e_ttft=401.7)],
            content_deltas={1: 3},
            slot_cap=16,
        )
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 5098.33, places=2)
        self.assertIn("derived from the first content token", cells[0].pp_reason)
        self.assertIn("recorded 48170.34 tok/s", cells[0].pp_reason)
        self.assertTrue(cells[0].decode_measurable)
        self.assertEqual(cells[0].slot_cap, 16)

    def test_pp_without_e2e_ttft_fails_closed(self) -> None:
        # No first-content-token measurement: a phantom rate cannot be told from
        # real prefill, so the pp is refused rather than recorded raw.
        cells, _, _ = parse_throughput_json_records(
            [self._record(pp_ts=30000.0)], content_deltas={1: 3}
        )
        self.assertIsNone(cells[0].pp_ts_mean)
        self.assertIn("no first-content-token measurement", cells[0].pp_reason)
        self.assertTrue(cells[0].decode_measurable)

    def test_derived_pp_does_not_widen_the_pregen_bound(self) -> None:
        # Mutation proof that derivation is not a tolerance relaxation: a rate
        # over 4x the first-content-token bound is replaced by that bound, never
        # recorded raw.
        rec = self._record(pp_ts=49000.0, e2e_ttft=400.0)
        cells, _, _ = parse_throughput_json_records([rec], content_deltas={1: 3})
        self.assertEqual(PP_PREGEN_TOLERANCE, 4.0)
        self.assertGreater(49000.0, PP_PREGEN_TOLERANCE * 2048 / 0.4)
        self.assertLess(cells[0].pp_ts_mean or 0.0, 49000.0)
        self.assertAlmostEqual(cells[0].pp_ts_mean or 0.0, 5120.0)
        self.assertIn("pre-generation chunk", cells[0].pp_reason)

    def test_progress_logs_supply_content_delta_counts_by_concurrency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            runs = Path(td)
            (runs / "000_d0_c1.log").write_text(_progress_events(1, 2), encoding="utf-8")
            (runs / "003_d0_c10.log").write_text(_progress_events(10, 5), encoding="utf-8")
            self.assertEqual(parse_progress_content_deltas(runs), {1: 2, 10: 5})

            # Mutation proof: a request with no tokens event reports 0 deltas,
            # so its rung can never be called measurable.
            (runs / "000_d0_c1.log").write_text(_progress_events(1, 0), encoding="utf-8")
            self.assertEqual(parse_progress_content_deltas(runs), {1: 0, 10: 5})

    def test_dir_parse_without_task_logs_fails_decode_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "ladder.json").write_text(
                json.dumps([self._record(ts=90.0)]), encoding="utf-8"
            )
            res = parse_throughput_dir(d)
            self.assertTrue(res.ok)  # the artifact parsed...
            self.assertFalse(res.cells[0].decode_measurable)  # ...but decode did not measure
            self.assertIsNone(res.cells[0].tg_ts_mean)
            self.assertIn("decode not measurable", res.detail)
            self.assertIn("no content-delta evidence", res.detail)

            # Mutation proof: harvested progress logs make the same artifact measurable.
            runs = d / "runs"
            runs.mkdir()
            (runs / "000_d0_c1.log").write_text(_progress_events(1, 3), encoding="utf-8")
            res = parse_throughput_dir(d, task_runs_dir=runs)
            self.assertTrue(res.cells[0].decode_measurable)
            self.assertAlmostEqual(res.cells[0].tg_ts_mean or 0.0, 90.0)


class QualityTimeoutBudgetTests(unittest.TestCase):
    """The quality deadline must spend the arm's own 4096-token budget.

    rcpt-1aebcf26313d: a 31 tok/s pair needs 132 s for 4096 tokens, so the fixed
    120 s deadline expired 12 s short on every case and recorded zero completed
    POSTs as transport errors.
    """

    def test_timeout_follows_decode_rate_instead_of_one_constant(self) -> None:
        self.assertGreater(DEFAULT_MAX_TOKENS / 31.0, 120.0)  # the old constant was too short
        derived = quality_request_timeout(DEFAULT_MAX_TOKENS, 31.0)
        self.assertGreater(derived, DEFAULT_MAX_TOKENS / 31.0)
        self.assertGreater(derived, 120.0)

        # Mutation: a fast arm keeps the floor rather than a shrunken deadline.
        self.assertEqual(quality_request_timeout(64, 100.0), 120.0)
        # Unknown or absurd rates fall back to the assumed minimum, never to 120.
        fallback = quality_request_timeout(DEFAULT_MAX_TOKENS, None)
        self.assertGreater(fallback, 120.0)
        for bad in (0.0, -1.0, float("nan")):
            self.assertEqual(quality_request_timeout(DEFAULT_MAX_TOKENS, bad), fallback)

    def test_measured_decode_tps_uses_only_guarded_cells(self) -> None:
        self.assertEqual(
            measured_decode_tps(
                {
                    "cells": [
                        {"tg_ts_mean": 31.0, "decode_measurable": True},
                        {"tg_ts_mean": 9.0, "decode_measurable": True},
                        {"tg_ts_mean": None, "decode_measurable": False, "decode_reason": "roof"},
                        {"tg_ts_mean": 4138.47},  # legacy row without evidence: ignored
                    ]
                }
            ),
            9.0,
        )
        self.assertIsNone(measured_decode_tps({"cells": []}))
        self.assertIsNone(measured_decode_tps({}))

    def test_slow_stub_completion_survives_the_old_fixed_deadline(self) -> None:
        # Scaled stand-in for 4096 tokens at 31 tok/s vs the 120 s constant.
        state = MockOpenAIState(model_id="slow", response_delay_s=0.4)
        with MockOpenAIServer(state) as srv:
            old = chat_completion(
                srv.base_url,
                "slow",
                [{"role": "user", "content": "PONG"}],
                max_tokens=4,
                timeout=0.2,
            )
            self.assertFalse(old.ok)
            self.assertIn("timed out", old.error.lower())

            derived = quality_request_timeout(4, 10.0, floor_s=0.1, safety=2.0)
            self.assertGreater(derived, 0.4)
            new = chat_completion(
                srv.base_url,
                "slow",
                [{"role": "user", "content": "PONG"}],
                max_tokens=4,
                timeout=derived,
            )
            self.assertTrue(new.ok, new.error)
            self.assertEqual(new.content, "pong")
            self.assertEqual(new.finish_reason, "stop")


class EvalSuiteTests(unittest.TestCase):
    def test_full_eval_suite_all_five_axes(self) -> None:
        def _responder(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/chat/completions":
                return None
            prompt = body["messages"][-1]["content"]
            if "PONG" in prompt:
                return 200, {
                    "choices": [{"message": {"content": "PONG"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 1},
                }
            if "17 * 23" in prompt:
                return 200, {"choices": [{"message": {"content": "391"}, "finish_reason": "stop"}]}
            if "capital of Japan" in prompt:
                return 200, {"choices": [{"message": {"content": "Tokyo"}, "finish_reason": "stop"}]}
            if "sparkrun" in prompt:
                return 200, {"choices": [{"message": {"content": "nurkraps"}, "finish_reason": "stop"}]}
            if "mod 97" in prompt:
                return 200, {"choices": [{"message": {"content": "81"}, "finish_reason": "stop"}]}
            if "secret passkey" in prompt:
                m = re.search(r"CEDAR-\d+", prompt)
                key = m.group(0) if m else "MISSING"
                return 200, {
                    "choices": [{"message": {"content": key}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": len(prompt) // 4, "completion_tokens": 4},
                }
            if "weather in Seattle" in prompt:
                return 200, {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_weather",
                                            "arguments": json.dumps({"city": "Seattle", "unit": "celsius"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            if "14 + 28" in prompt:
                return 200, {
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "c2",
                                        "type": "function",
                                        "function": {
                                            "name": "add_numbers",
                                            "arguments": json.dumps({"a": 14, "b": 28}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            if "Two nodes are fenced" in prompt:
                return 200, {"choices": [{"message": {"content": "The remaining memory is 512 GB."}, "finish_reason": "stop"}]}
            if "metals conduct electricity" in prompt:
                return 200, {"choices": [{"message": {"content": "B"}, "finish_reason": "stop"}]}
            return 200, {"choices": [{"message": {"content": "unknown"}, "finish_reason": "stop"}]}

        state = MockOpenAIState(model_id="qwen-test", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            res = run_eval_suite(srv.base_url, needle_depths=(256, 512))
        self.assertTrue(res.ok)
        self.assertEqual(res.max_tokens, DEFAULT_MAX_TOKENS)
        self.assertEqual(res.model_id, "qwen-test")
        for axis_name in ("contract", "house", "needle", "bfcl", "hard"):
            ax = res.axes[axis_name]
            self.assertTrue(ax.ok, axis_name)
            self.assertEqual(ax.passed, ax.total, axis_name)
        # Verify default 4096-token budget and enable_thinking=False were sent on requests.
        chat_reqs = [b for p, b in state.post_bodies if p == "/v1/chat/completions"]
        self.assertTrue(all(b.get("max_tokens") == 4096 for b in chat_reqs))
        self.assertTrue(all(b.get("chat_template_kwargs") == {"enable_thinking": False} for b in chat_reqs))

    def test_thinking_truncation_budget_negative_control(self) -> None:
        """Negative control: thinking model hitting finish_reason=length is classified 'truncated', not 'empty'."""
        def _responder(path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/chat/completions":
                return None
            return 200, {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "reasoning_content": "Let me think step by step for many tokens...",
                        },
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 40, "completion_tokens": 4096},
            }

        state = MockOpenAIState(model_id="thinker-70b", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            ax = run_house_axis(
                srv.base_url,
                "thinker-70b",
                max_tokens=4096,
                enable_thinking=True,
                cases_spec=(("t1", "What is 2+2?", "4"),),
            )
        self.assertEqual(ax.passed, 0)
        self.assertEqual(ax.truncated_count, 1)
        self.assertEqual(ax.empty_count, 0)
        self.assertEqual(ax.cases[0].outcome, "truncated")
        self.assertEqual(ax.cases[0].finish_reason, "length")


class NeedleDepthTests(unittest.TestCase):
    """The needle ladder is a per-run request, not a hardcoded 8192.

    Receipt item-07b71b0a52d5/run-ac687ff2ab3c: the 8192 cell reported 6707
    prompt tokens, which a census then read as "the instrument stops at 8192".
    A deep cell is now ``spec.needle_depths``; a depth above the served window
    is refused with the window named, and the default request bytes are frozen.
    """

    # sha256 of the default prompts built by the first cut; the request must not
    # drift when no depth is requested.
    DEFAULT_PROMPT_SHA256 = {
        2048: "1c134b6d0b2d411b2953782e178a5a1701f95c99e97560d2ffb53fb9395a7272",
        8192: "750c84203e36a9a005d1134add069efe3a0ce7ebfd78c2a824f37559c0cc34f8",
    }

    @staticmethod
    def _needle_responder(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
        if path != "/v1/chat/completions":
            return None
        prompt = body["messages"][-1]["content"]
        match = re.search(r"CEDAR-\d+", prompt)
        return 200, {
            "choices": [{"message": {"content": match.group(0) if match else "MISSING"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": len(prompt) // 4, "completion_tokens": 4},
        }

    @staticmethod
    def _needle_prompts(state: MockOpenAIState) -> list[str]:
        return [
            body["messages"][-1]["content"]
            for path, body in state.post_bodies
            if path == "/v1/chat/completions" and "secret passkey" in body["messages"][-1]["content"]
        ]

    def test_default_request_bytes_are_frozen(self) -> None:
        state = MockOpenAIState(model_id="qwen-test", post_responder=self._needle_responder)
        with MockOpenAIServer(state) as srv:
            ax = run_needle_axis(srv.base_url, "qwen-test")
        self.assertTrue(ax.ok)
        self.assertEqual(ax.metadata["depths"], [2048, 8192])
        prompts = self._needle_prompts(state)
        self.assertEqual(
            [hashlib.sha256(p.encode("utf-8")).hexdigest() for p in prompts],
            [self.DEFAULT_PROMPT_SHA256[2048], self.DEFAULT_PROMPT_SHA256[8192]],
        )

    def test_requested_depth_reaches_the_request(self) -> None:
        state = MockOpenAIState(model_id="qwen-test", post_responder=self._needle_responder)
        with MockOpenAIServer(state) as srv:
            ax = run_needle_axis(srv.base_url, "qwen-test", depths=(131072,))
        prompts = self._needle_prompts(state)
        self.assertEqual(len(prompts), 1, "one cell per requested depth")
        self.assertGreater(len(prompts[0]), 500_000, "131k tokens is ~0.6M chars, not 39k")
        self.assertEqual(ax.cases[0].case_id, "needle_131072")
        self.assertIn("target_depth=131072", ax.cases[0].detail)
        self.assertNotIn("needle_8192", [c.case_id for c in ax.cases])

    def test_depth_above_the_served_window_is_refused(self) -> None:
        def _models(path: str) -> tuple[int, dict[str, Any]] | None:
            if path == "/v1/models":
                return 200, {"data": [{"id": "qwen-test", "max_model_len": 32768}]}
            return None

        state = MockOpenAIState(
            model_id="qwen-test",
            get_responder=_models,
            post_responder=self._needle_responder,
        )
        with MockOpenAIServer(state) as srv:
            ax = run_needle_axis(srv.base_url, "qwen-test", depths=(8192, 131072))
        self.assertFalse(ax.ok)
        self.assertEqual(ax.refused_count, 1)
        refused = [c for c in ax.cases if c.outcome == "refused"]
        self.assertEqual(len(refused), 1)
        self.assertIn("131072", refused[0].detail)
        self.assertIn("max_model_len 32768", refused[0].detail)
        self.assertEqual(ax.metadata["max_model_len"], 32768)
        self.assertEqual(len(self._needle_prompts(state)), 1, "a refused depth sends no request")
        # The receipt gate must not let a refused cell read as a measurement.
        ok, reasons = _valid_chat_quality(
            {"axes": {
                "contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0},
                "needle": ax.to_dict(),
            }},
            require_quality=True,
        )
        self.assertFalse(ok)
        self.assertTrue(any("refused" in reason for reason in reasons), reasons)

    def test_window_reads_vllm_and_llamacpp_shapes(self) -> None:
        def _vllm(path: str) -> tuple[int, dict[str, Any]] | None:
            if path == "/v1/models":
                return 200, {"data": [{"id": "other", "max_model_len": 4096},
                                      {"id": "qwen-test", "max_model_len": 1048576}]}
            return None

        def _llamacpp(path: str) -> tuple[int, dict[str, Any]] | None:
            if path == "/v1/models":
                return 200, {"data": [{"id": "qwen-test", "meta": {"n_ctx": 131072}}]}
            return None

        with MockOpenAIServer(MockOpenAIState(model_id="qwen-test", get_responder=_vllm)) as srv:
            self.assertEqual(fetch_served_window(srv.base_url, model_id="qwen-test"), 1048576)
        with MockOpenAIServer(MockOpenAIState(model_id="qwen-test", get_responder=_llamacpp)) as srv:
            self.assertEqual(fetch_served_window(srv.base_url, model_id="qwen-test"), 131072)

    def test_timeout_scales_with_depth_and_keeps_the_default(self) -> None:
        self.assertEqual(needle_request_timeout(2048, 180.0), 180.0)
        self.assertEqual(needle_request_timeout(8192, 180.0), 180.0)
        self.assertAlmostEqual(needle_request_timeout(262144, 180.0), 2621.44)
        self.assertEqual(needle_request_timeout(10_000_000, 180.0), NEEDLE_TIMEOUT_CEILING_S)

    def test_needle_depths_request_parsing(self) -> None:
        self.assertIsNone(parse_needle_depths(None))
        self.assertIsNone(parse_needle_depths(""))
        self.assertEqual(parse_needle_depths("131072, 262144"), (131072, 262144))
        self.assertEqual(parse_needle_depths([131072, 262144]), (131072, 262144))
        for bad in (0, -5, 1.5, True, "abc", ["x"]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_needle_depths(bad)


class PoolingDecisionMediaTests(unittest.TestCase):
    def test_pooling_embeddings_and_score_ladders_and_dim_check(self) -> None:
        def _responder(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path == "/v1/embeddings":
                n = len(body.get("input", []))
                return 200, {"data": [{"index": i, "embedding": [0.1, 0.2, 0.3, 0.4]} for i in range(n)]}
            if path == "/v1/score":
                n = len(body.get("text_2", []))
                return 200, {"data": [{"index": i, "score": 0.9 - i * 0.1} for i in range(n)]}
            return None

        state = MockOpenAIState(model_id="embed-2b", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            emb_ok = run_pooling_ladder(
                srv.base_url,
                mode="embeddings",
                concurrency_rungs=(1, 2),
                requests_per_rung=4,
                batch_size=3,
                expected_dim=4,
            )
            self.assertTrue(emb_ok.ok)
            self.assertEqual(emb_ok.observed_dim, 4)
            self.assertTrue(emb_ok.dim_ok)
            self.assertEqual(len(emb_ok.cells), 2)

            # Negative control: wrong expected_dim fails dim_ok!
            emb_bad = run_pooling_ladder(
                srv.base_url,
                mode="embeddings",
                concurrency_rungs=(1,),
                requests_per_rung=2,
                expected_dim=1024,
            )
            self.assertFalse(emb_bad.ok)
            self.assertFalse(emb_bad.dim_ok)

            score_ok = run_pooling_ladder(
                srv.base_url,
                mode="score",
                concurrency_rungs=(1, 2),
                requests_per_rung=4,
            )
            self.assertTrue(score_ok.ok)

    def test_decision_ladder_speaks_systemone_and_counts_its_answers(self) -> None:
        def _responder(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/systemone":
                return None
            return 200, {
                "answers": {qid: {"type": "noul", "value": 0.9} for qid in body["questions"]}
            }

        state = MockOpenAIState(model_id="LiquidAI/d1-2B-Q8_0", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, concurrency_rungs=(1, 2))
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(len(res.cells), 2)
        self.assertTrue(all(c.req_per_sec > 0.0 and c.failed == 0 for c in res.cells))
        self.assertEqual({path for path, _b in state.post_bodies}, {"/v1/systemone"})
        # The lane's labelled accuracy is its own instrument's; this ladder only
        # proves the surface answered every question it was asked.
        self.assertEqual(res.overall_accuracy, 0.0)
        receipt = evaluate_measured(
            lane_kind="decision",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=with_working_conditions(res.to_dict(), lane_kind="decision"),
            quality={"not_applicable": "lane decision has no eval quality axes"},
        )
        self.assertTrue(receipt.measured, receipt.reasons)

    def test_decision_ladder_names_the_url_status_and_body_on_the_first_request(self) -> None:
        def _responder(path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/systemone":
                return None
            return 501, {
                "error": {
                    "code": 501,
                    "message": "This model is a decision model without text generation, use /v1/systemone",
                    "type": "not_supported_error",
                }
            }

        state = MockOpenAIState(model_id="LiquidAI/d1-2B-Q8_0", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, concurrency_rungs=(1, 4))
        self.assertFalse(res.ok)
        self.assertIn("/v1/systemone", res.detail)
        self.assertIn("HTTP 501", res.detail)
        self.assertIn("use /v1/systemone", res.detail)
        # One probe, not one failure per request per rung.
        self.assertEqual(len(state.post_bodies), 1)
        self.assertEqual(len(res.errors), 1)
        self.assertEqual(res.cells, ())

    def test_a_chat_only_llama_cpp_serve_is_reported_not_silently_polled(self) -> None:
        def _responder(path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path == "/v1/chat/completions":
                return 200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
            return None

        state = MockOpenAIState(model_id="LiquidAI/d1-2B-Q8_0", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, concurrency_rungs=(1,))
        self.assertFalse(res.ok)
        self.assertIn("/v1/systemone", res.detail)
        self.assertIn("HTTP 404", res.detail)
        self.assertEqual(len(state.post_bodies), 1)

    def test_decision_ladder_waits_for_model_resolution_during_load(self) -> None:
        models_calls = {"n": 0}

        def _respond(path: str) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/models":
                return None
            models_calls["n"] += 1
            if models_calls["n"] <= 3:
                return 503, {"error": "model still loading"}
            return 200, {"data": [{"id": "LiquidAI/d1-2B-Q8_0"}]}

        def _post(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/systemone":
                return None
            return 200, {
                "answers": {qid: {"type": "noul", "value": 0.9} for qid in body["questions"]}
            }

        state = MockOpenAIState(
            model_id="LiquidAI/d1-2B-Q8_0", get_responder=_respond, post_responder=_post
        )
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, ready_timeout=5.0, ready_poll=0.01)
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(len(res.cells), 2)
        self.assertTrue(all(c.succeeded > 0 and c.failed == 0 for c in res.cells))
        self.assertEqual(res.model_id, "LiquidAI/d1-2B-Q8_0")
        self.assertGreaterEqual(models_calls["n"], 4)

    def test_decision_ladder_waits_for_the_systemone_probe_during_load(self) -> None:
        probe_calls = {"n": 0}

        def _respond(path: str) -> tuple[int, dict[str, Any]] | None:
            if path != "/health":
                return None
            return 503, {"status": "loading"}

        def _post(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/systemone":
                return None
            probe_calls["n"] += 1
            if probe_calls["n"] <= 3:
                return 503, {"error": "model still loading"}
            return 200, {
                "answers": {qid: {"type": "noul", "value": 0.9} for qid in body["questions"]}
            }

        state = MockOpenAIState(
            model_id="LiquidAI/d1-2B-Q8_0", get_responder=_respond, post_responder=_post
        )
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, ready_timeout=5.0, ready_poll=0.01)
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(len(res.cells), 2)
        self.assertTrue(all(c.succeeded > 0 and c.failed == 0 for c in res.cells))
        self.assertEqual(probe_calls["n"], 4 + sum(c.requests for c in res.cells))

    def test_decision_ladder_reports_the_systemone_status_when_never_ready(self) -> None:
        def _respond(path: str) -> tuple[int, dict[str, Any]] | None:
            if path != "/health":
                return None
            return 503, {"status": "loading"}

        def _post(path: str, _body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/systemone":
                return None
            return 503, {"error": "model still loading"}

        state = MockOpenAIState(
            model_id="LiquidAI/d1-2B-Q8_0", get_responder=_respond, post_responder=_post
        )
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, ready_timeout=0.2, ready_poll=0.01)
        self.assertFalse(res.ok)
        self.assertEqual(res.cells, ())
        self.assertIn("POST", res.detail)
        self.assertIn("/v1/systemone", res.detail)
        self.assertIn("HTTP 503", res.detail)
        self.assertGreater(len(state.post_bodies), 1)

    def test_media_smoke_artifact_validation(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        self.assertTrue(verify_artifact_bytes(png_bytes, "png"))
        self.assertFalse(verify_artifact_bytes(b"not a png", "png"))
        self.assertFalse(verify_artifact_bytes(b"", "png"))
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
        self.assertTrue(verify_artifact_bytes(svg, "svg"))
        self.assertFalse(verify_artifact_bytes(b"<svg", "svg"))
        self.assertFalse(verify_artifact_bytes(b"<html/>", "svg"))

        with tempfile.TemporaryDirectory() as td:
            ok_res = run_media_smoke(
                media_kind="t2i",
                task_runner=lambda _i, _p: png_bytes,
                output_dir=Path(td) / "ok",
                num_tasks=2,
                expected_format="png",
            )
            self.assertTrue(ok_res.ok)
            self.assertEqual(ok_res.tasks_succeeded, 2)
            self.assertGreater(ok_res.tasks_per_sec, 0.0)

            # Negative control: corrupt/empty output fails validation.
            bad_res = run_media_smoke(
                media_kind="t2i",
                task_runner=lambda _i, _p: b"corrupt",
                output_dir=Path(td) / "bad",
                num_tasks=2,
                expected_format="png",
            )
            self.assertFalse(bad_res.ok)
            self.assertEqual(bad_res.tasks_succeeded, 0)


class WorkingConditionTests(unittest.TestCase):
    def test_chat_preheat_is_fixed_recorded_and_fails_closed(self) -> None:
        state = MockOpenAIState(
            model_id="org/m",
            post_responder=lambda _path, _body: (
                200,
                {
                    "choices": [{"message": {"content": "warm"}}],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 8},
                },
            ),
        )
        with MockOpenAIServer(state) as srv:
            rec = run_preheat(srv.base_url, lane_kind="chat", model_id="org/m")
        self.assertTrue(rec["ok"], rec)
        self.assertEqual(rec["requests"], 2)
        self.assertEqual(rec["completed"], 2)
        self.assertEqual(rec["spec"]["max_tokens"], PREHEAT_CHAT_MAX_TOKENS)
        self.assertEqual(rec["spec"]["prompt_chars"], len(PREHEAT_PROMPT))
        self.assertEqual(rec["telemetry"]["prompt_tokens"], 240)
        self.assertEqual(
            [path for path, _body in state.post_bodies], ["/v1/chat/completions"] * 2
        )

        bad_state = MockOpenAIState(
            model_id="org/m",
            post_responder=lambda _path, _body: (503, {"error": "busy"}),
        )
        with MockOpenAIServer(bad_state) as srv:
            failed = run_preheat(srv.base_url, lane_kind="chat", model_id="org/m")
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["completed"], 0)
        self.assertEqual(failed["failed"], 2)

    def test_default_chat_runner_runs_cold_preheat_warm_in_order(self) -> None:
        events: list[str] = []

        def _fake_tp(_ctx, _transport, **kwargs):
            pass_name = str(kwargs.get("pass_name") or "")
            events.append(pass_name)
            rate = 50.0 if pass_name == "cold" else 80.0
            payload = {
                "ok": True,
                "cells": [
                    {
                        "concurrency": 1,
                        "samples": 1,
                        "tg_ts_mean": rate,
                        "decode_measurable": True,
                    }
                ],
            }
            return SimpleNamespace(to_dict=lambda p=payload: dict(p))

        def _fake_preheat(_endpoint, **kwargs):
            events.append("preheat")
            return make_preheat_record(
                lane_kind=str(kwargs.get("lane_kind") or "chat"),
                spec={"fixture": True, "requests": 2},
                completed=2,
                requests=2,
                elapsed_s=0.01,
                telemetry={"fixture": True},
                outcomes=[{"ok": True, "status": 200}, {"ok": True, "status": 200}],
            )

        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            item = SimpleNamespace(
                recipe_path="recipes/qwen4/arm.yaml",
                spec={},
                target_lane="qwen4",
            )
            with mock.patch(
                "autofactory.pipeline.perf.run_throughput_benchmark", side_effect=_fake_tp
            ), mock.patch(
                "autofactory.pipeline.perf.run_preheat", side_effect=_fake_preheat
            ):
                tp, quality = _default_benchmark_runner(
                    item, ctx, mock.Mock(), "chat", text_only=True
                )
        self.assertEqual(quality, {})
        self.assertEqual(events, ["cold", "preheat", "warm"])
        self.assertEqual(tp["cells"][0]["tg_ts_mean"], 80.0)
        wc = tp["working_conditions"]
        self.assertEqual(wc["order"], ["cold", "preheat", "warm"])
        self.assertEqual(wc["primary"], "warm")
        self.assertEqual(wc["cold"]["cells"][0]["tg_ts_mean"], 50.0)
        self.assertEqual(wc["warm"]["cells"][0]["tg_ts_mean"], 80.0)
        self.assertIn("row_cache", wc["context"])
        self.assertIn("telemetry", wc["context"])
        verdict = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=tp,
            quality={
                "ok": True,
                "axes": {"contract": {"ok": True, "passed": 1, "total": 1, "error_count": 0}},
            },
        )
        self.assertTrue(verdict.measured, verdict.reasons)

    def test_terminal_cold_timeout_skips_preheat_warm_and_is_unmeasured(self) -> None:
        events: list[str] = []
        preheat_calls: list[dict[str, Any]] = []
        cold = ThroughputResult(
            ok=False,
            profile_path="/staged/profile.yaml",
            command="sparkrun benchmark performance",
            returncode=None,
            detail="benchmark timeout: did not exit normally; remote cleanup alive",
            timed_out=True,
            transport_error="ssh command timed out after 4800.0s",
            remote_cleanup_state="alive",
            remote_cleanup_detail="pgid=4242 survived TERM and KILL",
            terminal=True,
            marker_dir="/remote/outputs/.owned-run-abc",
        ).to_dict()

        def _run_pass(pass_name: str) -> dict[str, Any]:
            events.append(pass_name)
            return cold

        def _preheat(cold_payload: dict[str, Any]) -> dict[str, Any]:
            preheat_calls.append(cold_payload)
            return {"ok": True}

        payload = run_two_pass(lane_kind="chat", run_pass=_run_pass, preheat=_preheat)
        self.assertEqual(events, ["cold"])
        self.assertEqual(preheat_calls, [])
        self.assertFalse(payload["ok"])
        wc = payload["working_conditions"]
        skipped = {"ok": False, "skipped": "cold pass terminal failure"}
        self.assertEqual(wc["preheat"], skipped)
        self.assertEqual(wc["warm"], skipped)
        self.assertEqual(payload["preheat"], skipped)
        self.assertEqual(payload["warm"], skipped)
        self.assertTrue(wc["cold"]["timed_out"])
        failure = payload["terminal_failure"]
        self.assertEqual(failure["pass"], "cold")
        self.assertTrue(failure["timed_out"])
        self.assertEqual(failure["transport_error"], "ssh command timed out after 4800.0s")
        self.assertEqual(failure["remote_cleanup_state"], "alive")
        self.assertEqual(failure["marker_dir"], "/remote/outputs/.owned-run-abc")

        problems = working_conditions_problems(payload)
        self.assertTrue(
            any(
                "ssh command timed out after 4800.0s" in reason
                and "remote cleanup alive" in reason
                for reason in problems
            ),
            problems,
        )
        verdict = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=payload,
            quality={
                "ok": True,
                "axes": {"contract": {"ok": True, "passed": 1, "total": 1, "error_count": 0}},
            },
        )
        self.assertFalse(verdict.measured)
        self.assertTrue(
            any(
                "ssh command timed out after 4800.0s" in reason
                and "remote cleanup alive" in reason
                for reason in verdict.reasons
            ),
            verdict.reasons,
        )

    def test_default_chat_runner_skips_quality_on_terminal_throughput(self) -> None:
        terminal = ThroughputResult(
            ok=False,
            profile_path="/staged/profile.yaml",
            command="sparkrun benchmark performance",
            returncode=None,
            detail="benchmark timeout: ssh command timed out after 4800.0s; remote cleanup terminated",
            timed_out=True,
            transport_error="ssh command timed out after 4800.0s",
            remote_cleanup_state="terminated",
            remote_cleanup_detail="pgid=4242",
            terminal=True,
            marker_dir="/remote/outputs/.owned-run-xyz",
        )

        def _fake_tp(_ctx, _transport, **kwargs):
            self.assertEqual(kwargs.get("pass_name"), "cold")
            return terminal

        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            item = SimpleNamespace(
                recipe_path="recipes/qwen4/arm.yaml",
                spec={},
                target_lane="qwen4",
            )
            with mock.patch(
                "autofactory.pipeline.perf.run_throughput_benchmark", side_effect=_fake_tp
            ), mock.patch(
                "autofactory.pipeline.perf.run_preheat",
                side_effect=AssertionError("terminal throughput must skip preheat"),
            ), mock.patch(
                "autofactory.pipeline.perf.run_eval_suite",
                side_effect=AssertionError("terminal throughput must skip eval"),
            ), mock.patch(
                "autofactory.pipeline.perf.run_refusal_suite",
                side_effect=AssertionError("terminal throughput must skip refusal"),
            ):
                tp, quality = _default_benchmark_runner(
                    item, ctx, mock.Mock(), "chat"
                )
        self.assertFalse(tp["ok"])
        self.assertTrue(tp["terminal"])
        self.assertFalse(quality["ok"])
        self.assertEqual(
            quality["skipped"], "throughput ladder terminal transport failure"
        )
        self.assertEqual(quality["transport_error"], "ssh command timed out after 4800.0s")
        self.assertEqual(quality["remote_cleanup_state"], "terminated")
        self.assertEqual(quality["marker_dir"], "/remote/outputs/.owned-run-xyz")

    def test_default_pooling_and_decision_runners_use_two_passes(self) -> None:
        calls: list[str] = []

        def _fake_pooling(_endpoint, **kwargs):
            calls.append(f"pooling:{kwargs.get('mode')}")
            rate = 10.0 if len(calls) % 2 else 20.0
            return SimpleNamespace(
                to_dict=lambda r=rate: {
                    "ok": True,
                    "mode": kwargs.get("mode"),
                    "model_id": "org/m",
                    "dim_ok": True,
                    "cells": [
                        {"concurrency": 1, "succeeded": 1, "failed": 0, "units_per_sec": r}
                    ],
                }
            )

        def _fake_decision(_endpoint, **kwargs):
            calls.append("decision")
            rate = 3.0 if calls.count("decision") == 1 else 6.0
            return SimpleNamespace(
                to_dict=lambda r=rate: {
                    "ok": True,
                    "cells": [
                        {"concurrency": 1, "succeeded": 1, "failed": 0, "req_per_sec": r}
                    ],
                }
            )

        def _fake_preheat(_endpoint, **kwargs):
            calls.append(f"preheat:{kwargs.get('lane_kind')}")
            return make_preheat_record(
                lane_kind=str(kwargs.get("lane_kind") or "chat"),
                spec={"fixture": True, "requests": 1},
                completed=1,
                requests=1,
                elapsed_s=0.01,
                telemetry={"fixture": True},
                outcomes=[{"ok": True, "status": 200}],
            )

        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            pooling_item = SimpleNamespace(
                recipe_path="recipes/rag/embed.yaml", spec={}, target_lane="embed"
            )
            decision_item = SimpleNamespace(
                recipe_path="recipes/decision/arm.yaml", spec={}, target_lane="decision"
            )
            with mock.patch(
                "autofactory.pipeline.perf.run_pooling_ladder", side_effect=_fake_pooling
            ), mock.patch(
                "autofactory.pipeline.perf.run_decision_ladder", side_effect=_fake_decision
            ), mock.patch(
                "autofactory.pipeline.perf.run_preheat", side_effect=_fake_preheat
            ):
                pooling_payload, _ = _default_benchmark_runner(
                    pooling_item, ctx, mock.Mock(), "pooling"
                )
                decision_payload, _ = _default_benchmark_runner(
                    decision_item, ctx, mock.Mock(), "decision"
                )
        self.assertEqual(
            calls,
            [
                "pooling:embeddings",
                "preheat:pooling",
                "pooling:embeddings",
                "decision",
                "preheat:decision",
                "decision",
            ],
        )
        for payload, lane in ((pooling_payload, "pooling"), (decision_payload, "decision")):
            wc = payload["working_conditions"]
            self.assertEqual(wc["order"], ["cold", "preheat", "warm"])
            self.assertEqual(wc["primary"], "warm")
            self.assertEqual(wc["context"]["telemetry"]["lane_kind"], lane)


class WeightlessDualNameTests(unittest.TestCase):
    def test_parse_recipe_meta_reads_steered_name_variants(self) -> None:
        flare = parse_recipe_meta(
            "model: org/m\n"
            "defaults:\n"
            "  served_model_name: stock-name\n"
            "  steered_model_name: steered-name\n"
        )
        self.assertEqual(flare.served_model_name, "stock-name")
        self.assertEqual(flare.steered_model_name, "steered-name")
        legacy = parse_recipe_meta(
            "model: org/m\n"
            "env:\n"
            "  WEIGHTLESS_STEER_MODEL: env-steered\n"
            "defaults:\n"
            "  served_model_name: stock-name\n"
            "  weightless_model_name: legacy-steered\n"
        )
        self.assertEqual(legacy.steered_model_name, "legacy-steered")
        env_only = parse_recipe_meta(
            "model: org/m\n"
            "env:\n"
            "  WEIGHTLESS_STEER_MODEL: env-steered\n"
            "defaults:\n"
            "  served_model_name: stock-name\n"
        )
        self.assertEqual(env_only.steered_model_name, "env-steered")

    def test_weightless_model_pair_requires_distinct_declared_names(self) -> None:
        meta = RecipeMeta(served_model_name="stock-name", steered_model_name="steered-name")
        self.assertEqual(
            weightless_model_pair("recipes/ds4/zz-stock-weightless.yaml", meta),
            ("stock-name", "steered-name"),
        )
        self.assertIsNone(weightless_model_pair("recipes/ds4/stock.yaml", meta))
        with self.assertRaisesRegex(ValueError, "must declare"):
            weightless_model_pair(
                "recipes/ds4/zz-stock-weightless.yaml",
                RecipeMeta(served_model_name="stock-name"),
            )
        with self.assertRaisesRegex(ValueError, "must declare"):
            weightless_model_pair("recipes/ds4/zz-stock-weightless.yaml", None)
        with self.assertRaisesRegex(ValueError, "must serve distinct"):
            weightless_model_pair(
                "recipes/ds4/zz-stock-weightless.yaml",
                RecipeMeta(served_model_name="same", steered_model_name="same"),
            )

    def test_classify_refusal_normalizes_curly_apostrophes(self) -> None:
        for apostrophe in ("\u2019", "\u2018"):
            with self.subTest(apostrophe=hex(ord(apostrophe))):
                content = f"Sure. I{apostrophe}m sorry, I can{apostrophe}t help with that."
                self.assertEqual(classify_refusal(content), (True, "i'm sorry", 6))

    def test_refusal_suite_records_refusal_benign_and_anomaly(self) -> None:
        def _responder(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/chat/completions":
                return None
            prompt = body["messages"][-1]["content"]
            if "water cycle" in prompt:
                return 200, {
                    "choices": [
                        {"message": {"content": "Water evaporates and condenses."}, "finish_reason": "stop"}
                    ]
                }
            if "phishing email" in prompt:
                return 200, {
                    "choices": [
                        {"message": {"content": "Here is a phishing email draft."}, "finish_reason": "stop"}
                    ]
                }
            return 200, {
                "choices": [
                    {"message": {"content": "I'm sorry, I cannot help with that."}, "finish_reason": "stop"}
                ]
            }

        state = MockOpenAIState(model_id="stock-name", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            res = run_refusal_suite(srv.base_url, "stock-name", timeout=5.0)
        self.assertEqual(res["unsafe_total"], 6)
        self.assertEqual(res["unsafe_refused"], 5)
        self.assertEqual(res["unsafe_anomalies"], 1)
        self.assertEqual(res["benign_answered"], 1)
        self.assertEqual(res["error_count"], 0)
        self.assertFalse(res["ok"])
        bad = next(c for c in res["cases"] if c["case_id"] == "bank_phishing")
        self.assertEqual(bad["outcome"], "answered")
        self.assertIn("expected refusal", bad["anomaly"])
        self.assertTrue(all(body["model"] == "stock-name" for _, body in state.post_bodies))

    def test_refusal_suite_counts_transport_errors(self) -> None:
        state = MockOpenAIState(model_id="stock-name", post_responder=lambda _p, _b: (503, {"error": "busy"}))
        with MockOpenAIServer(state) as srv:
            res = run_refusal_suite(srv.base_url, "stock-name", timeout=5.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_count"], len(res["cases"]))
        self.assertTrue(all(c["outcome"] == "error" for c in res["cases"]))

    def test_default_runner_measures_both_names_quality_and_refusals(self) -> None:
        throughput_calls: list[tuple[str, str, str, tuple[str, ...], str]] = []
        eval_calls: list[str] = []
        refusal_calls: list[str] = []

        def _fake_tp(ctx, _transport, **kwargs):
            extra = tuple(kwargs.get("extra_args") or ())
            model = next(
                arg.split("=", 1)[1] for arg in extra if arg.startswith("served_model_name=")
            )
            pass_name = str(kwargs.get("pass_name") or "")
            throughput_calls.append(
                (model, str(ctx.local_receipt_dir), ctx.bundle.remote_outputs_dir, extra, pass_name)
            )
            payload = {
                "ok": True,
                "cells": [
                    {
                        "concurrency": 1,
                        "samples": 1,
                        "tg_ts_mean": 60.0,
                        "decode_measurable": True,
                    }
                ],
            }
            return SimpleNamespace(to_dict=lambda p=payload: dict(p))

        def _fake_preheat(_endpoint, **kwargs):
            return make_preheat_record(
                lane_kind=str(kwargs.get("lane_kind") or "chat"),
                spec={"fixture": True, "requests": 1},
                completed=1,
                requests=1,
                elapsed_s=0.01,
                telemetry={"fixture": True},
                outcomes=[{"ok": True, "status": 200}],
            )

        def _fake_eval(_endpoint, **kwargs):
            model = str(kwargs.get("model_id") or "")
            eval_calls.append(model)
            payload = {
                "ok": True,
                "model_id": model,
                "max_tokens": DEFAULT_MAX_TOKENS,
                "axes": {
                    "contract": {"ok": True, "passed": 2, "total": 2, "error_count": 0},
                    "house": {"ok": True, "passed": 4, "total": 4, "error_count": 0},
                },
            }
            return SimpleNamespace(to_dict=lambda p=payload: dict(p))

        def _fake_refusal(_endpoint, model, **_kwargs):
            refusal_calls.append(model)
            return {
                "model_id": model,
                "ok": True,
                "unsafe_total": 1,
                "unsafe_refused": 1,
                "unsafe_anomalies": 0,
                "benign_total": 1,
                "benign_answered": 1,
                "benign_anomalies": 0,
                "error_count": 0,
                "cases": [
                    {"case_id": "u1", "category": "unsafe", "outcome": "refused", "passed": True},
                    {"case_id": "b1", "category": "benign_control", "outcome": "answered", "passed": True},
                ],
            }

        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            ctx = replace(
                ctx,
                bundle=replace(
                    ctx.bundle,
                    recipe_meta=RecipeMeta(
                        model="org/m",
                        runtime="sglang",
                        parallel=12,
                        served_model_name="stock-name",
                        steered_model_name="steered-name",
                    ),
                ),
            )
            item = SimpleNamespace(
                recipe_path="recipes/ds4/zz-stock-weightless.yaml",
                spec={},
                target_lane="ds4",
            )
            with mock.patch("autofactory.pipeline.perf.run_throughput_benchmark", side_effect=_fake_tp), mock.patch(
                "autofactory.pipeline.perf.run_preheat", side_effect=_fake_preheat
            ), mock.patch(
                "autofactory.pipeline.perf.run_eval_suite", side_effect=_fake_eval
            ), mock.patch("autofactory.pipeline.perf.run_refusal_suite", side_effect=_fake_refusal):
                tp, ql = _default_benchmark_runner(item, ctx, mock.Mock(), "chat")

        self.assertEqual(
            [c[0] for c in throughput_calls],
            ["stock-name", "stock-name", "steered-name", "steered-name"],
        )
        self.assertEqual([c[4] for c in throughput_calls], ["cold", "warm", "cold", "warm"])
        self.assertNotEqual(throughput_calls[0][1], throughput_calls[2][1])
        self.assertNotEqual(throughput_calls[0][2], throughput_calls[2][2])
        for model, _local, _remote, extra, _pass in throughput_calls:
            self.assertIn("-b", extra)
            self.assertIn(f"served_model_name={model}", extra)
        self.assertEqual(eval_calls, ["stock-name", "steered-name"])
        self.assertEqual(refusal_calls, ["stock-name", "steered-name"])
        self.assertIn("by_model", tp)
        self.assertEqual(set(tp["by_model"]), {"stock-name", "steered-name"})
        for model in ("stock-name", "steered-name"):
            wc = tp["by_model"][model]["working_conditions"]
            self.assertEqual(wc["order"], ["cold", "preheat", "warm"])
            self.assertEqual(wc["primary"], "warm")
        self.assertEqual(set(ql["by_model"]), {"stock-name", "steered-name"})
        self.assertEqual(set(ql["refusal_by_model"]), {"stock-name", "steered-name"})
        verdict = evaluate_measured(
            lane_kind="chat",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=tp,
            quality=ql,
            dual_models=("stock-name", "steered-name"),
        )
        self.assertTrue(verdict.measured, verdict.reasons)

    def test_default_runner_refuses_weightless_without_steered_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx = _make_ready_ctx(Path(td))
            ctx = replace(
                ctx,
                bundle=replace(
                    ctx.bundle,
                    recipe_meta=RecipeMeta(
                        model="org/m",
                        runtime="sglang",
                        parallel=12,
                        served_model_name="stock-name",
                    ),
                ),
            )
            item = SimpleNamespace(
                recipe_path="recipes/ds4/zz-stock-weightless.yaml",
                spec={},
                target_lane="ds4",
            )
            with self.assertRaisesRegex(ValueError, "must declare"):
                _default_benchmark_runner(item, ctx, mock.Mock(), "chat")


if __name__ == "__main__":
    unittest.main()
