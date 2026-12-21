"""Guards tools/engram-cache-profile.py.

Run: uv run python -B -m unittest tests.test_engram_cache_profile -v
Stdlib-only, like the rest of tools/ and tests/.
"""
from __future__ import annotations

import contextlib
import gzip
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "engram-cache-profile.py"


def load_tool():
    spec = importlib.util.spec_from_file_location("engram_cache_profile", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["engram_cache_profile"] = module
    spec.loader.exec_module(module)
    return module


TOOL = load_tool()


def write_shard(path: Path, docs: list[str]) -> dict:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for i, text in enumerate(docs):
            fh.write(json.dumps({"text": text, "url": f"https://example.invalid/{i}"}) + "\n")
    return {
        "id": "synthetic/test",
        "revision": "0" * 40,
        "file": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def build_fixture(tmp: Path):
    docs = [
        f"Document {i}: " + ("alpha beta gamma delta epsilon " * (3 + (i % 7)))
        for i in range(12)
    ]
    docs.append(docs[0])  # exact duplicate row must not create a duplicate prompt
    docs.append("Long " + ("lorem ipsum dolor sit amet " * 80))  # longer than chunk_chars
    shard = tmp / "shard.json.gz"
    meta = write_shard(shard, docs)
    manifest = tmp / "manifest.json"
    cache = tmp / "prompts.jsonl.gz"
    TOOL.prepare_dataset(shard, manifest, cache, dataset_meta=meta,
                         chunk_chars=220, prompt_count=5, seed=7)
    return shard, meta, manifest, cache


class ManifestBuild(unittest.TestCase):
    def test_pinned_list_is_deterministic_and_traceable(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            shard, meta, manifest_path, cache = build_fixture(tmp)
            manifest = json.loads(manifest_path.read_text())
            self.assertEqual(manifest["dataset"]["sha256"], meta["sha256"])
            self.assertEqual(len(manifest["prompts"]), 5)
            self.assertEqual(len({p["sha256"] for p in manifest["prompts"]}), 5)
            self.assertEqual(manifest["prompts_checksum"],
                             TOOL.prompts_checksum(manifest["prompts"]))
            for entry in manifest["prompts"]:
                first, last = entry["rows"]
                self.assertGreaterEqual(first, 1)
                self.assertGreaterEqual(last, first)
                self.assertLessEqual(entry["chars"], 220)
            # Same shard + params rebuild to the same manifest bytes.
            manifest2 = tmp / "manifest2.json"
            cache2 = tmp / "prompts2.jsonl.gz"
            TOOL.prepare_dataset(shard, manifest2, cache2, dataset_meta=meta,
                                 chunk_chars=220, prompt_count=5, seed=7)
            self.assertEqual(manifest_path.read_bytes(), manifest2.read_bytes())
            self.assertEqual(cache.read_bytes(), cache2.read_bytes())
            self.assertTrue(TOOL.verify_manifest(shard, manifest_path, cache)["ok"])

    def test_verify_rejects_a_tampered_cache_or_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            shard, meta, manifest_path, cache = build_fixture(tmp)
            tampered = tmp / "bad.jsonl.gz"
            rows = [json.loads(line) for line in gzip.open(cache, "rt", encoding="utf-8")]
            rows[0]["text"] += " tampered"
            with gzip.open(tampered, "wt", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
            with self.assertRaises(ValueError):
                TOOL.verify_manifest(shard, manifest_path, tampered)

            manifest = json.loads(manifest_path.read_text())
            manifest["prompts"][0]["sha256"] = "0" * 64
            bad_manifest = tmp / "bad-manifest.json"
            bad_manifest.write_text(json.dumps(manifest))
            with self.assertRaises(ValueError):
                TOOL.verify_manifest(shard, bad_manifest)

    def test_limit_uses_a_prefix_and_keeps_hashes(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _shard, _meta, manifest_path, cache = build_fixture(tmp)
            manifest = json.loads(manifest_path.read_text())
            prompts = TOOL.load_prompt_cache(cache, manifest, limit=2)
            self.assertEqual([p["id"] for p in prompts], [0, 1])
            self.assertEqual(prompts[0]["sha256"], manifest["prompts"][0]["sha256"])


class MetricsSummary(unittest.TestCase):
    def test_parse_and_delta(self):
        before_text = """
# HELP flare_engram_row_cache_hits_total hits
flare_engram_row_cache_hits_total 100
flare_engram_row_cache_misses_total 5
flare_engram_row_cache_evictions_total 0
flare_engram_disk_reads_total 10
flare_engram_disk_bytes_total 4096
flare_engram_disk_wait_nanoseconds_total 1000000000
flare_engram_gather_outcomes_total{outcome="cache"} 3
flare_engram_row_cache_capacity_rows 3712140
flare_engram_row_cache_resident_rows 10
flare_other_metric 99
"""
        after_text = """
flare_engram_row_cache_hits_total 850
flare_engram_row_cache_misses_total 155
flare_engram_row_cache_evictions_total 42
flare_engram_disk_reads_total 610
flare_engram_disk_bytes_total 2097252
flare_engram_disk_wait_nanoseconds_total 11000000000
flare_engram_gather_outcomes_total{outcome="cache"} 9
flare_engram_row_cache_capacity_rows 3712140
flare_engram_row_cache_resident_rows 377
"""
        before = TOOL.parse_prom(before_text)
        after = TOOL.parse_prom(after_text)
        deltas, summary = TOOL.summarize_metrics(before, after, elapsed_s=20.0,
                                                 prompt_tokens=1000)
        self.assertEqual(deltas["flare_engram_row_cache_hits_total"], 750)
        self.assertEqual(deltas["flare_engram_row_cache_misses_total"], 150)
        self.assertEqual(deltas["flare_engram_row_cache_evictions_total"], 42)
        self.assertEqual(deltas["flare_engram_disk_reads_total"], 600)
        self.assertEqual(deltas["flare_engram_gather_outcomes_total{outcome=\"cache\"}"], 6)
        self.assertNotIn("flare_engram_row_cache_capacity_rows", deltas)
        self.assertAlmostEqual(summary["hit_rate"], 750 / 900)
        self.assertAlmostEqual(summary["disk_iops"], 30.0)
        self.assertAlmostEqual(summary["disk_gib"], 2093156 / 1024 ** 3)
        self.assertAlmostEqual(summary["disk_wait_share"], 10.0 / 20.0)
        self.assertAlmostEqual(summary["rows_per_prompt_token"], 0.9)
        self.assertEqual(summary["row_cache_capacity_rows_after"], 3712140)


class _StubHandler(BaseHTTPRequestHandler):
    model = "test/model"
    fail_marker = None
    lock = threading.Lock()
    posts: list[str] = []
    counters = {
        "hits": 0, "misses": 0, "evictions": 0, "reads": 0, "bytes": 0, "wait_ns": 0,
    }

    def log_message(self, *args):
        return

    def _send(self, code, body, content_type="application/json"):
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/v1/models":
            self._send(200, json.dumps({"data": [{"id": self.model}]}))
        elif self.path == "/metrics":
            with self.lock:
                c = dict(self.counters)
            text = "\n".join([
                f"flare_engram_row_cache_hits_total {c['hits']}",
                f"flare_engram_row_cache_misses_total {c['misses']}",
                f"flare_engram_row_cache_evictions_total {c['evictions']}",
                f"flare_engram_disk_reads_total {c['reads']}",
                f"flare_engram_disk_bytes_total {c['bytes']}",
                f"flare_engram_disk_wait_nanoseconds_total {c['wait_ns']}",
                "flare_engram_row_cache_capacity_rows 1000",
                "flare_engram_row_cache_resident_rows 500",
                "flare_engram_row_cache_bytes 1024",
                "",
            ])
            self._send(200, text, "text/plain")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self._send(404, "not found", "text/plain")
            return
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length))
        content = body["messages"][0]["content"]
        if self.fail_marker and self.fail_marker in content:
            self._send(400, json.dumps({"error": "rejected"}), "application/json")
            return
        ptok = max(1, len(content) // 10)
        with self.lock:
            self.posts.append(content)
            self.counters["hits"] += 17
            self.counters["misses"] += 3
            self.counters["evictions"] += 1
            self.counters["reads"] += 2
            self.counters["bytes"] += 1024
            self.counters["wait_ns"] += 1_000_000
        self._send(200, json.dumps({
            "model": body["model"],
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": ptok, "completion_tokens": 1},
        }))


class RunProfileEndToEnd(unittest.TestCase):
    def _serve(self, fail_marker=None):
        handler = type("Handler", (_StubHandler,), {
            "posts": [], "fail_marker": fail_marker,
            "counters": {"hits": 0, "misses": 0, "evictions": 0, "reads": 0, "bytes": 0, "wait_ns": 0},
        })
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, handler

    def test_run_records_two_passes_and_prompt_identity(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _shard, _meta, manifest_path, cache = build_fixture(tmp)
            out = tmp / "receipt" / "result.json"
            server, handler = self._serve()
            try:
                base = f"http://127.0.0.1:{server.server_address[1]}"
                rc = TOOL.main([
                    "run", "--base-url", base, "--model", _StubHandler.model,
                    "--manifest", str(manifest_path), "--prompts-cache", str(cache),
                    "--metrics-url", base + "/metrics", "--out", str(out),
                    "--leg", "test", "--cache-size", "1GiB",
                    "--concurrency", "2", "--max-tokens", "4", "--timeout", "10",
                    "--settle-s", "0", "--passes", "2",
                    "--fill-prompts", "5", "--steady-prompts", "2",
                    "--min-lookups-per-token", "0.5", "--min-steady-coverage", "0.1",
                ])
                self.assertEqual(rc, 0)
                result = json.loads(out.read_text())
                self.assertTrue(result["ok"], result.get("error"))
                self.assertTrue(result["valid"])
                self.assertEqual(result["requests"]["prompts_sent"], 7)
                self.assertEqual([p["role"] for p in result["passes"]], ["fill", "steady"])
                self.assertEqual([p["prompts"] for p in result["passes"]], [5, 2])
                self.assertEqual(result["schedule"]["steady_indices"], [1, 3])
                self.assertEqual(result["schedule"]["schedule_version"], "fill-warm-v2")
                self.assertEqual(result["summary"]["hits"], 7 * 17)
                self.assertEqual(result["summary"]["misses"], 7 * 3)
                self.assertEqual(result["summary"]["evictions"], 7)
                self.assertAlmostEqual(result["summary"]["hit_rate"], 17 / 20)
                self.assertEqual(result["summary"]["disk_reads"], 14)
                self.assertEqual(result["requests"]["completion_tokens_total"], 7)
                self.assertIsNotNone(result["requests"]["latency_ms"]["p95_ms"])
                manifest = json.loads(manifest_path.read_text())
                expected = TOOL.load_prompt_cache(cache, manifest)
                warm = TOOL.build_warm_prompts([expected[1], expected[3]], [1, 3])
                expected_posts = [p["text"] for p in expected] + [p["text"] for p in warm]
                self.assertEqual(sorted(handler.posts), sorted(expected_posts))
                self.assertNotEqual(warm[0]["text"], expected[1]["text"])
                self.assertNotIn("source_index", result["passes"][1]["summary"])
                for p in result["passes"]:
                    self.assertIn("lookups_per_prompt_token", p)
                    self.assertIn("lookup_ratio_vs_fill", p)
                    self.assertIn("lookup_guard", p)
                self.assertEqual(result["passes"][1]["prompts_checksum_scheme"],
                                 "steady-recombined-v1")
                self.assertEqual(len(result["validation"]["pass_lookup_ratios"]), 2)
                self.assertNotEqual(result["passes"][0]["prompt_tokens_sha256"],
                                    result["passes"][1]["prompt_tokens_sha256"])
                self.assertNotEqual(result["passes"][0]["prompts_checksum"],
                                    result["passes"][1]["prompts_checksum"])
                self.assertTrue((out.parent / "result.pass1-before.prom").is_file())
                self.assertTrue((out.parent / "result.pass2-after.prom").is_file())

                out_bad = tmp / "receipt-bad" / "result.json"
                rc_bad = TOOL.main([
                    "run", "--base-url", base, "--model", _StubHandler.model,
                    "--manifest", str(manifest_path), "--prompts-cache", str(cache),
                    "--metrics-url", base + "/metrics", "--out", str(out_bad),
                    "--leg", "test-bad", "--cache-size", "1GiB",
                    "--concurrency", "2", "--max-tokens", "4", "--timeout", "10",
                    "--settle-s", "0", "--passes", "2",
                    "--fill-prompts", "5", "--steady-prompts", "2",
                    "--min-lookups-per-token", "1000",
                ])
                self.assertEqual(rc_bad, 0)
                bad_result = json.loads(out_bad.read_text())
                self.assertTrue(bad_result["ok"])
                self.assertFalse(bad_result["valid"])
                self.assertFalse(bad_result["passes"][0]["valid"])
                self.assertFalse(bad_result["validation"]["all_valid"])
                self.assertTrue(bad_result["passes"][0]["lookup_guard"]["reasons"])
            finally:
                server.shutdown()
                server.server_close()

    def test_http_failure_fails_loudly_with_a_result_file(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _shard, _meta, manifest_path, cache = build_fixture(tmp)
            out = tmp / "result.json"
            server, _handler = self._serve(fail_marker="Document 0:")
            try:
                base = f"http://127.0.0.1:{server.server_address[1]}"
                rc = TOOL.main([
                    "run", "--base-url", base, "--model", _StubHandler.model,
                    "--manifest", str(manifest_path), "--prompts-cache", str(cache),
                    "--metrics-url", base + "/metrics", "--out", str(out),
                    "--concurrency", "2", "--timeout", "5", "--settle-s", "0",
                    "--fill-prompts", "5", "--steady-prompts", "2",
                ])
                self.assertNotEqual(rc, 0)
                result = json.loads(out.read_text())
                self.assertFalse(result["ok"])
                self.assertIn("HTTP 400", result["error"])
            finally:
                server.shutdown()
                server.server_close()


class ScheduleAndSafety(unittest.TestCase):
    def test_steady_indices_are_evenly_spaced_and_deterministic(self):
        indices = TOOL.steady_indices(1536, 128)
        self.assertEqual(len(indices), 128)
        self.assertEqual(indices[0], 6)
        self.assertEqual(indices[-1], 1530)
        self.assertEqual(indices, sorted(set(indices)))
        self.assertEqual(indices, TOOL.steady_indices(1536, 128))

    def test_warm_prompt_reorders_segments_with_unique_marker(self):
        text = "\n".join(f"Paragraph {i} " + ("alpha beta gamma " * 20) for i in range(8))
        segments = TOOL.split_warm_segments(text)
        self.assertEqual("".join(segments), text)
        first = TOOL.build_warm_prompt(text, 0, 3, "a" * 64)
        second = TOOL.build_warm_prompt(text, 1, 3, "a" * 64)
        self.assertNotEqual(first, second)
        self.assertIn(" steady replay 000/003:", first.split("\n", 1)[0])
        self.assertRegex(first.split("\n", 1)[0], r"^[0-9a-f]{16} steady replay 000/003:$")
        body = first.split("\n", 1)[1]
        self.assertNotEqual(body, text)
        self.assertEqual(body, TOOL._join_warm_segments(segments[1:] + segments[:1]))
        for segment in segments:
            self.assertIn(segment.strip(), first)
        source = [{"id": 0, "sha256": TOOL.sha256_text(text), "text": text},
                  {"id": 1, "sha256": TOOL.sha256_text(text + "x"), "text": text + "x"}]
        warmed = TOOL.build_warm_prompts(source, [0, 1])
        self.assertEqual(warmed, TOOL.build_warm_prompts(source, [0, 1]))
        self.assertNotEqual(TOOL.derived_prompts_checksum(warmed),
                            TOOL.derived_prompts_checksum(
                                TOOL.build_warm_prompts(source, [1, 0])))

    def test_lookup_guard_flags_low_rate_and_cache0_disk_fallback(self):
        low = {"hits": 20.0, "misses": 20.0, "disk_reads": 500.0}
        guard = TOOL.evaluate_lookup_guard(low, 100, 5.0, 0.5)
        self.assertFalse(guard["valid"])
        self.assertAlmostEqual(guard["lookups_per_prompt_token"], 0.4)
        self.assertIn("effective lookups", guard["reasons"][0])
        cache0 = {"hits": 0.0, "misses": 0.0, "disk_reads": 1000.0}
        guard0 = TOOL.evaluate_lookup_guard(cache0, 100, 5.0, 0.5)
        self.assertTrue(guard0["valid"])
        self.assertEqual(guard0["lookup_source"], "disk_reads_fallback")
        self.assertAlmostEqual(guard0["lookups_per_prompt_token"], 10.0)
        covered = TOOL.evaluate_lookup_guard(
            {"hits": 300.0, "misses": 200.0}, 100, 5.0, 0.5, fill_ratio=20.0)
        self.assertFalse(covered["valid"])
        self.assertAlmostEqual(covered["coverage_vs_fill"], 0.25)
        self.assertTrue(TOOL.evaluate_lookup_guard(
            {"hits": 600.0, "misses": 400.0}, 100, 5.0, 0.5, fill_ratio=20.0)["valid"])

    def test_production_floor_formula_on_gb10(self):
        # 121.69 GiB MemTotal host: min(2 GiB, total/32) + total/20 + 64 MiB.
        total_kb = 127601213
        floor_kib = TOOL.production_floor_kib(total_kb)
        self.assertAlmostEqual(floor_kib / (1024 ** 2), 8.147, places=3)
        self.assertLess(floor_kib, 8.16 * 1024 ** 2)
        self.assertEqual(TOOL.parse_floor_per_host("rank-a:8542748,rank-b:8542748"),
                         {"rank-a": 8542748, "rank-b": 8542748})

    def test_mem_series_records_swap_metric_and_floor_triggers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "mem-series-rank-a.csv").write_text(
                "ts_unix,MemTotal_kB,MemFree_kB,MemAvailable_kB,SwapFree_kB,SwapTotal_kB\n"
                "1,127601213,1000000,9000000,1000,0\n"
                "2,127601213,500000,8000000,900,0\n")
            floor = TOOL.production_floor_kib(127601213)
            mem = TOOL.summarize_mem_series(str(root), floor_kib=floor)
            self.assertEqual(mem["min_mem_available_gib"], 8000000 / 1024 ** 2)
            self.assertEqual(mem["max_swap_drop_kib"], 100)
            self.assertEqual(mem["min_production_floor_kib"], floor)
            self.assertEqual(mem["floor_source"], "override")
            self.assertTrue(mem["below_floor"])
            self.assertFalse(mem["guard_triggered"])
            self.assertNotIn("swap_trigger_kib", mem)
            (root / "mem-stop-trigger-rank-a").write_text(
                "low_mem ts=2 MemAvailable_kB=8000000 floor_kB=8542748")
            triggered = TOOL.summarize_mem_series(str(root), floor_kib=floor)
            self.assertTrue(triggered["guard_triggered"])
            self.assertIn("rank-a", triggered["guard_triggers"])
            disabled = TOOL.summarize_mem_series(str(root), floor_kib=0,
                                                 below_floor_expected=True)
            self.assertEqual(disabled["floor_source"], "disabled-below-floor-expected")
            self.assertFalse(disabled["below_floor"])
            self.assertTrue(disabled["below_production_floor"])

    def test_compare_reports_marginal_hit_rate_and_rejects_mismatch(self):
        def make_result(cache: str, rates: list[float | None], lookups: list[int],
                        checksums: list[str], token_hashes: list[str]) -> dict:
            passes = []
            for i, rate in enumerate(rates):
                n_lookups = lookups[i]
                zero_cache = cache == "0"
                summary = {
                    "hits": 0 if zero_cache else n_lookups // 2,
                    "misses": 0 if zero_cache else n_lookups - n_lookups // 2,
                    "hit_rate": rate, "evictions": 0,
                    "disk_reads": n_lookups if zero_cache else 10,
                    "disk_gib": 0.1, "disk_wait_s": 0.1,
                    "disk_iops": 10.0, "disk_mib_per_s": 5.0,
                    "misses_per_prompt_token": 0.1,
                    "row_cache_resident_rows_after": 10,
                    "row_cache_capacity_rows_after": 100,
                }
                passes.append({
                    "pass": i + 1, "role": "fill" if i == 0 else "steady",
                    "prompts": 5 if i == 0 else 2, "prompt_tokens_total": 100,
                    "prompts_checksum": checksums[i],
                    "prompt_tokens_sha256": token_hashes[i],
                    "prompt_tokens_per_s": 50.0,
                    "latency_ms": {"mean_ms": 10.0},
                    "summary": summary,
                })
            return {
                "ok": True, "valid": True, "leg": f"cache{cache}", "cache_size": cache,
                "schedule": {
                    "schedule_version": "fill-warm-v2", "passes": 2,
                    "fill_prompts": 5, "steady_prompts": 2,
                    "fill_checksum": checksums[0],
                    "steady_source_checksum": checksums[1],
                    "steady_checksum": checksums[1],
                    "steady_derivation": "steady-replay-v1", "steady_segments": 4,
                    "steady_marker_version": "steady-replay-v1",
                },
                "passes": passes,
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            r0 = root / "r0.json"
            r2 = root / "r2.json"
            r0.write_text(json.dumps(make_result(
                "0", [None, None], [500, 500], ["c1", "c2"], ["t1", "t2"])))
            r2.write_text(json.dumps(make_result(
                "2GiB", [0.3, 0.3], [500, 500], ["c1", "c2"], ["t1", "t2"])))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(TOOL.compare_results([str(r0), str(r2)]), 0)
            out = buf.getvalue()
            self.assertIn("gain/GiB", out)
            self.assertIn("0.1500", out)
            self.assertIn("lookups/tok", out)
            self.assertIn("| yes |", out)
            self.assertNotIn("WARNING", out)
            bad_token = root / "bad-token.json"
            bad_token.write_text(json.dumps(make_result(
                "4GiB", [0.3, 0.3], [500, 500], ["c1", "c2"], ["t1-bad", "t2"])))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(TOOL.compare_results([str(r0), str(bad_token)]), 1)
            self.assertIn("tokenization differs", buf.getvalue())
            bad_lookup = root / "bad-lookup.json"
            bad_lookup.write_text(json.dumps(make_result(
                "4GiB", [0.3, 0.3], [500, 40], ["c1", "c2"], ["t1", "t2"])))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(TOOL.compare_results([str(r0), str(bad_lookup)]), 1)
            self.assertIn("INVALID", buf.getvalue())
            self.assertIn("cannot be presented as steady state", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
