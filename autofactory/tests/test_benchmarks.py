"""Unit tests and negative controls for greenfield benchmark & evaluation runners."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import tempfile
import unittest
from typing import Any
import urllib.error
import urllib.request

from autofactory.benchmarks.decision import run_decision_ladder
from autofactory.benchmarks.eval_runner import (
    DEFAULT_MAX_TOKENS,
    run_eval_suite,
    run_house_axis,
)
from autofactory.benchmarks.media import run_media_smoke, verify_artifact_bytes
from autofactory.benchmarks.pooling import run_pooling_ladder
from autofactory.benchmarks.throughput import (
    SlotGrantError,
    build_benchmark_command,
    check_slot_grant,
    parse_throughput_dir,
    parse_throughput_json_records,
    run_throughput_benchmark,
)
from autofactory.config import NodeConfig
from autofactory.executor import ReadyContext, RecipeMeta, StagedBundle
from autofactory.ssh import SSHResult
from tests.support import FakeSSHTransport, MockOpenAIServer, MockOpenAIState, make_test_fleet_config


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
        cells, excluded, total = parse_throughput_json_records(records)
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
                return SSHResult(node.host, cmd, 0, "done\n", "")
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
        bench_cmd = next(c for c in seen_cmds if "benchmark performance" in c)
        self.assertIn("--skip-run", bench_cmd)
        self.assertIn("--fresh", bench_cmd)
        self.assertIn("--profile /home/op/.local/share/autofactory-stage/run-bench-1/benchmarking/standard-suite.yaml", bench_cmd)
        self.assertNotIn("sparkrun-recipe-registry", bench_cmd)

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
            res = parse_throughput_dir(d)
        self.assertTrue(res.ok, res.detail)
        self.assertEqual([c.concurrency for c in res.cells], [1, 10])
        self.assertEqual(res.cells[0].samples, 3)
        self.assertEqual(res.cells[0].prompt_tokens, 2048)
        self.assertEqual(res.cells[0].decode_tokens, 128)
        self.assertAlmostEqual(res.cells[0].tg_ts_mean, 60.0)
        self.assertAlmostEqual(res.cells[1].tg_ts_median, 200.0)

    def test_empty_json_or_yaml_only_dir_fails_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "ladder.yaml").write_text("status: ok\n", encoding="utf-8")
            (d / "empty.json").write_text("[]\n", encoding="utf-8")
            res = parse_throughput_dir(d)
            self.assertFalse(res.ok)
            self.assertEqual(res.cells, ())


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

    def test_decision_ladder_req_per_sec_and_accuracy(self) -> None:
        def _responder(path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
            if path != "/v1/chat/completions":
                return None
            p = body["messages"][-1]["content"]
            if "Throughput doubled" in p:
                ans = "POSITIVE"
            elif "crashed" in p:
                ans = "NEGATIVE"
            elif "read-only" in p:
                ans = "ALLOW"
            else:
                ans = "DENY"
            return 200, {"choices": [{"message": {"content": ans}, "finish_reason": "stop"}]}

        state = MockOpenAIState(model_id="jev-9b", post_responder=_responder)
        with MockOpenAIServer(state) as srv:
            res = run_decision_ladder(srv.base_url, concurrency_rungs=(1, 2))
        self.assertTrue(res.ok)
        self.assertAlmostEqual(res.overall_accuracy, 1.0)
        self.assertEqual(len(res.cells), 2)
        self.assertTrue(all(c.req_per_sec > 0.0 for c in res.cells))

    def test_media_smoke_artifact_validation(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        self.assertTrue(verify_artifact_bytes(png_bytes, "png"))
        self.assertFalse(verify_artifact_bytes(b"not a png", "png"))
        self.assertFalse(verify_artifact_bytes(b"", "png"))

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


if __name__ == "__main__":
    unittest.main()
