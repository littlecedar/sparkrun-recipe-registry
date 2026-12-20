"""Guards tools/engram-cache-profile.py.

Run: uv run python -B -m unittest tests.test_engram_cache_profile -v
Stdlib-only, like the rest of tools/ and tests/.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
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

    def test_run_records_counters_and_prompt_identity(self):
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
                    "--settle-s", "0",
                ])
                self.assertEqual(rc, 0)
                result = json.loads(out.read_text())
                self.assertTrue(result["ok"], result.get("error"))
                self.assertEqual(result["prompts_used"], 5)
                self.assertEqual(result["requests"]["batch_count"], 3)
                self.assertEqual(result["summary"]["hits"], 5 * 17)
                self.assertEqual(result["summary"]["misses"], 5 * 3)
                self.assertEqual(result["summary"]["evictions"], 5)
                self.assertAlmostEqual(result["summary"]["hit_rate"], 17 / 20)
                self.assertEqual(result["summary"]["disk_reads"], 10)
                self.assertIsNotNone(result["requests"]["prompt_tokens_sha256"])
                manifest = json.loads(manifest_path.read_text())
                expected = TOOL.load_prompt_cache(cache, manifest)
                self.assertEqual(sorted(handler.posts), sorted(p["text"] for p in expected))
                self.assertTrue((out.parent / "result.metrics-before.prom").is_file())
                self.assertTrue((out.parent / "result.metrics-after.prom").is_file())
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
                ])
                self.assertNotEqual(rc, 0)
                result = json.loads(out.read_text())
                self.assertFalse(result["ok"])
                self.assertIn("HTTP 400", result["error"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
