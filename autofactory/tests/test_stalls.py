"""Engine stall diagnostics and benchmark-silence evidence tests.

Both halves carry negative controls: a healthy slow boot/load log has no stall
diagnostic, and normal llama-benchy progress gaps stay below the silence
threshold.  The positive fixtures are the exact warning lines and stack shape
captured from the qwen38-next b12x perf run on 2026-12-21.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from autofactory.benchmarks import stalls

STALL_LOG = """\
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280] Engine core has spent 61 s in one engine step without finishing; the engine is blocked, not idle. Loop thread stack:
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]   File "<string>", line 1, in <module>
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]     exitcode = _main(fd, parent_sentinel)
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]   File "/usr/local/lib/python3.12/dist-packages/vllm/models/qwen4_exp/nvidia/model_state.py", line 533, in prepare_inputs
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]     embedding.prepare_disk(
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]   File "/usr/local/lib/python3.12/dist-packages/flashinfer/experimental/b12x/sequence/_shared/disk_table.py", line 361, in _read_staged
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:280]     self._native.ple_reader_run(
(APIServer pid=94) INFO:     127.0.0.1:54138 - "GET /metrics HTTP/1.1" 200 OK
(EngineCore pid=473) WARNING 12-21 18:04:12 [stall_diagnostics.py:258] Engine core engine step finished after 78.6 s
"""

HEALTHY_LOG = """\
(EngineCore pid=489) INFO 12-21 17:46:51 [vllm.py:1497] Resolved Engram configuration: EngramConfig(cpu_offload=True, ...)
(EngineCore pid=489) INFO 12-21 17:48:02 [model_runner.py:456] Model loading took 73.75 GiB memory and 62.699554 seconds
(EngineCore pid=489) INFO 12-21 17:48:02 [core.py:390] init engine (profile, create kv cache, warmup model) took 68.42 s
(EngineCore pid=473) WARNING 12-21 18:03:55 [stall_diagnostics.py:258] Engine core engine step finished after 12.0 s
(APIServer pid=94) INFO:     127.0.0.1:54138 - "GET /metrics HTTP/1.1" 200 OK
"""


class EngineStallParseTests(unittest.TestCase):
    def test_warning_stack_names_the_blocked_leaf_and_totals_time(self) -> None:
        summary = stalls.scan_stall_text(STALL_LOG, source="/receipts/serve.log")
        self.assertTrue(summary["present"])
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["finished_count"], 1)
        self.assertEqual(summary["max_spent_s"], 61.0)
        self.assertEqual(summary["total_spent_s"], 61.0)
        self.assertEqual(summary["first_at"], "12-21 18:03:55")
        self.assertEqual(summary["stages"], ["engine step"])
        self.assertIn("disk_table.py:361 _read_staged", summary["leaf_signature"])
        self.assertIn("ple_reader_run", summary["leaf_signature"])
        self.assertEqual(summary["files"][0]["path"], "/receipts/serve.log")
        self.assertEqual(summary["samples"][0]["spent_s"], 61.0)

    def test_healthy_slow_boot_and_alone_finished_line_are_not_a_stall(self) -> None:
        # A 62.7 s weight load and a 68.4 s init are healthy; only a spent
        # warning or explicit stalled-core line is evidence of blocking.
        self.assertFalse(stalls.scan_stall_text(HEALTHY_LOG)["present"])
        self.assertEqual(stalls.scan_stall_text(HEALTHY_LOG)["count"], 0)
        self.assertFalse(stalls.scan_stall_text("Engine core initialized cleanly")["present"])

    def test_explicit_stalled_core_throw_is_caught(self) -> None:
        summary = stalls.scan_stall_text("RuntimeError: stalled core in engine step\n")
        self.assertTrue(summary["present"])
        self.assertEqual(summary["count"], 1)
        self.assertEqual(summary["stages"], ["stalled core"])

    def test_multiple_warnings_sum_and_keep_distinct_leaf_frames(self) -> None:
        text = STALL_LOG + STALL_LOG.replace("61 s", "64 s").replace("18:03:55", "18:05:15")
        summary = stalls.scan_stall_text(text)
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["max_spent_s"], 64.0)
        self.assertEqual(summary["total_spent_s"], 125.0)
        self.assertEqual(len(summary["leaf_frames"]), 1)


class ProgressSilenceTests(unittest.TestCase):
    def _line(self, ts: float, kind: str = "tokens", request: int = 0) -> str:
        return json.dumps(
            {
                "schema": "llama-benchy-progress.v1",
                "type": kind,
                "ts": ts,
                "request_id": request,
                "count": 1,
            }
        )

    def test_healthy_progress_gaps_do_not_fire(self) -> None:
        text = "\n".join(
            [
                self._line(1000.0, "request_start"),
                self._line(1045.0, "request_first_response"),
                self._line(1100.0, "tokens"),
                self._line(1140.0, "request_end"),
            ]
        )
        summary = stalls.scan_progress_lines(text.splitlines())
        self.assertTrue(summary["present"])
        self.assertFalse(summary["stalled"])
        self.assertEqual(summary["max_gap_s"], 55.0)
        self.assertEqual(summary["gaps"], [])

    def test_long_silent_gap_is_caught(self) -> None:
        text = "\n".join(
            [
                self._line(1000.0, "request_start"),
                self._line(1400.0, "request_first_response"),
                self._line(1410.0, "tokens"),
            ]
        )
        summary = stalls.scan_progress_lines(text.splitlines())
        self.assertTrue(summary["stalled"])
        self.assertEqual(summary["max_gap_s"], 400.0)
        self.assertEqual(summary["gaps"][0]["gap_s"], 400.0)
        self.assertEqual(summary["gaps"][0]["from_type"], "request_start")

    def test_non_progress_log_is_not_a_progress_stall(self) -> None:
        summary = stalls.scan_progress_lines(HEALTHY_LOG.splitlines())
        self.assertFalse(summary["present"])
        self.assertFalse(summary["stalled"])


class CollectStallEvidenceTests(unittest.TestCase):
    def _receipt(self, root: Path) -> Path:
        leg = root / "legs" / "a1"
        (leg / "throughput-logs" / "cold" / "runs").mkdir(parents=True)
        return leg

    def _write_progress(self, path: Path, lines: list[str], end_ts: float) -> None:
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.utime(path, (end_ts, end_ts))

    def test_engine_stall_in_serve_log_is_collected_and_ignored_in_token_snippets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            leg = self._receipt(Path(td))
            now = time.time()
            (leg / "serve-live-node-35-sparkrun_x_solo.log").write_text(
                STALL_LOG, encoding="utf-8"
            )
            # A token snippet quoting the warning is benchmark output, not engine bytes.
            self._write_progress(
                leg / "throughput-logs" / "cold" / "runs" / "000_d0_c1.log",
                [
                    json.dumps(
                        {
                            "schema": "llama-benchy-progress.v1",
                            "type": "tokens",
                            "ts": now - 1.0,
                            "snippet": "Engine core has spent 61 s in one engine step without finishing;",
                        }
                    )
                ],
                now,
            )
            evidence = stalls.collect_stall_evidence(leg)
            self.assertTrue(evidence["present"])
            self.assertEqual(evidence["failure_class"], "engine_stall")
            self.assertEqual(evidence["engine"]["count"], 1)
            self.assertFalse(evidence["progress"]["stalled"])

    def test_progress_silence_without_engine_warning_is_progress_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            leg = self._receipt(Path(td))
            now = time.time()
            (leg / "serve-live-node-35-x.log").write_text(HEALTHY_LOG, encoding="utf-8")
            run_log = leg / "throughput-logs" / "cold" / "runs" / "003_d0_c10.log"
            self._write_progress(
                run_log,
                [
                    json.dumps({"schema": "llama-benchy-progress.v1", "type": "request_start", "ts": now - 460.0}),
                    json.dumps({"schema": "llama-benchy-progress.v1", "type": "request_end", "ts": now - 10.0}),
                ],
                now,
            )
            evidence = stalls.collect_stall_evidence(leg)
            self.assertTrue(evidence["present"])
            self.assertEqual(evidence["failure_class"], "progress_stall")
            self.assertTrue(evidence["progress"]["stalled"])
            self.assertFalse(evidence["engine"]["present"])

    def test_healthy_logs_are_not_a_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            leg = self._receipt(Path(td))
            now = time.time()
            (leg / "serve-live-node-35-x.log").write_text(HEALTHY_LOG, encoding="utf-8")
            self._write_progress(
                leg / "throughput-logs" / "cold" / "runs" / "000_d0_c1.log",
                [
                    json.dumps({"schema": "llama-benchy-progress.v1", "type": "tokens", "ts": now - 40.0}),
                    json.dumps({"schema": "llama-benchy-progress.v1", "type": "bench_complete", "ts": now - 1.0}),
                ],
                now,
            )
            evidence = stalls.collect_stall_evidence(leg)
            self.assertFalse(evidence["present"])
            self.assertEqual(evidence["failure_class"], "")

    def test_combine_and_snapshot_preserve_run_and_leg_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            leg_a = self._receipt(root / "a")
            (leg_a / "serve-live-node-35-x.log").write_text(STALL_LOG, encoding="utf-8")
            ev_a = stalls.collect_stall_evidence(leg_a)
            ev_a["leg"], ev_a["run_id"] = "a1", "run-1-a1"
            combined = stalls.combine_stall_evidence([ev_a])
            self.assertTrue(combined["present"])
            self.assertEqual(combined["failure_class"], "engine_stall")
            self.assertEqual(combined["legs"][0]["leg"], "a1")
            self.assertEqual(combined["legs"][0]["run_id"], "run-1-a1")
            snapshot = stalls.write_stall_snapshot(
                root / "receipt", combined, item_id="item-1", recipe_path="recipes/x.yaml",
                run_id="run-1", legs=combined["legs"],
            )
            payload = json.loads(snapshot.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "autofactory.stall-diagnostics.v1")
            self.assertEqual(payload["item_id"], "item-1")
            self.assertEqual(payload["evidence"]["engine"]["count"], 1)
            self.assertIn("disk_table.py", payload["evidence"]["engine"]["leaf_signature"])


if __name__ == "__main__":
    unittest.main()
