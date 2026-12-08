"""Real media-task runners: surface ladder, fail-closed runtimes, hard timeout."""

from __future__ import annotations

import base64
import http.server
import json
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from typing import Any

from autofactory.benchmarks.media import (
    MediaTaskUnavailable,
    _with_deadline,
    plan_media_task,
    png_bytes,
    run_media_smoke,
)
from autofactory.benchmarks.receipts import evaluate_measured
from autofactory.db import FactoryDB
from autofactory.executor import ReadyContext, RecipeMeta, StagedBundle
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.pipeline.perf import _default_benchmark_runner
from tests.support import make_test_fleet_config

SURFACE_PATHS = {
    "script_generate": "/generate",
    "openai_speech": "/v1/audio/speech",
    "openai_images": "/v1/images/generations",
    "openai_chat_vision": "/v1/chat/completions",
}

WAV_BYTES = (
    b"RIFF"
    + struct.pack("<I", 36)
    + b"WAVE"
    + b"fmt "
    + struct.pack("<I", 16)
    + struct.pack("<HHIIHH", 1, 1, 16000, 32000, 2, 16)
    + b"data"
    + struct.pack("<I", 0)
)


class StubMediaServe:
    """In-process media stub: JSON/raw route bodies, configurable slow paths."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[str, bytes]] = {}
        self.slow_paths: set[str] = set()
        self.requests: list[str] = []
        self.post_bodies: list[tuple[str, bytes]] = []
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def enable(self, surface: str, body: bytes | None = None) -> None:
        path = SURFACE_PATHS[surface]
        if body is None:
            body = {
                "script_generate": json.dumps({"image_path": "/cache/samples/x.png", "wall_s": 1.5}),
                "openai_speech": WAV_BYTES,
                "openai_images": json.dumps(
                    {"data": [{"b64_json": base64.b64encode(png_bytes()).decode("ascii")}]}
                ),
                "openai_chat_vision": json.dumps(
                    {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}
                ),
            }[surface]
        if isinstance(body, str):
            body = body.encode("utf-8")
        ctype = "audio/wav" if surface == "openai_speech" else "application/json"
        self.routes[path] = (ctype, body)

    def start(self) -> "StubMediaServe":
        routes = self.routes
        slow = self.slow_paths
        requests = self.requests
        post_bodies = self.post_bodies

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                requests.append(f"GET {path}")
                if path == "/v1/models":
                    self._send(200, json.dumps({"data": [{"id": "stub/media-model"}]}).encode())
                else:
                    self._send(404, b'{"error": "not found"}')

            def do_POST(self) -> None:
                path = urllib.parse.urlparse(self.path).path
                requests.append(f"POST {path}")
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                post_bodies.append((path, body))
                if path in slow:
                    time.sleep(3.0)
                route = routes.get(path)
                if route is None:
                    self._send(404, b'{"error": "not found"}')
                    return
                self._send(200, route[1], route[0])

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


def _ready_ctx(endpoint: str, local_dir: Path, *, runtime: str = "vllm") -> ReadyContext:
    fleet = make_test_fleet_config()
    bundle = StagedBundle(
        run_id="run-media-1",
        remote_stage_dir="/home/op/.local/share/autofactory-stage/run-media-1",
        remote_recipe_path="/home/op/.local/share/autofactory-stage/run-media-1/recipes/media/arm.yaml",
        remote_profile_path="",
        remote_outputs_dir="/home/op/.local/share/autofactory-stage/run-media-1/outputs",
        rewritten_shared_mods=(),
        uses_merged_shared_mods=False,
        recipe_meta=RecipeMeta(model="org/media-arm", model_revision="rev1", runtime=runtime, port=8000),
        staged_relpaths=(),
    )
    return ReadyContext(
        run_id="run-media-1",
        endpoint=endpoint,
        task_id="media-task-1",
        bundle=bundle,
        target_nodes=(fleet.node_by_id("node-31"),),
        rank_containers=(),
        local_receipt_dir=local_dir,
    )


class MediaTaskRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.stub = StubMediaServe().start()
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="media arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            target_lane="media",
            recipe_path="recipes/media/arm.yaml",
        )

    def tearDown(self) -> None:
        self.stub.stop()
        self.db.close()

    def _smoke(self, plan, out_dir: Path):
        return run_media_smoke(
            media_kind="media", task_runner=plan, output_dir=out_dir, num_tasks=1
        )

    def test_script_lane_runs_a_real_generate_and_records_the_artifact(self) -> None:
        self.stub.enable("script_generate")
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(plan.surface, "script_generate")
            sample = res.samples[0]
            self.assertTrue(sample.format_valid)
            self.assertGreater(sample.bytes_written, 0)
            self.assertTrue(Path(sample.artifact_path).is_file())
        self.assertIn("POST /generate", self.stub.requests)
        # A response naming an ltx/viggle-style output list is an artifact too.
        self.stub.routes["/generate"] = (
            "application/json",
            json.dumps({"outputs": [{"filename": "clip.mp4", "path": "/out/clip.mp4"}]}).encode(),
        )
        plan2 = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            self.assertTrue(self._smoke(plan2, Path(td)).ok)

    def test_ladder_falls_through_dead_surfaces_to_speech(self) -> None:
        self.stub.enable("openai_speech")
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(plan.surface, "openai_speech")
            self.assertEqual(Path(res.samples[0].artifact_path).read_bytes(), WAV_BYTES)
        self.assertTrue(any(e.startswith("script_generate:") for e in plan.attempt_errors))

    def test_ladder_falls_through_to_images_and_validates_png(self) -> None:
        self.stub.enable("openai_images")
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(plan.surface, "openai_images")
            data = Path(res.samples[0].artifact_path).read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")

    def test_ladder_falls_through_to_chat_vision(self) -> None:
        self.stub.enable("openai_chat_vision")
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(plan.surface, "openai_chat_vision")
        chat_body = next(b for p, b in self.stub.post_bodies if p == "/v1/chat/completions")
        self.assertIn(b"data:image/png;base64,", chat_body)

    def test_all_surfaces_dead_reports_each_attempt(self) -> None:
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with self.assertRaises(MediaTaskUnavailable) as caught:
            plan(0, Path("/tmp/unused.bin"))
        message = str(caught.exception)
        self.assertIn("no media surface answered", message)
        for surface in ("script_generate", "openai_speech", "openai_images", "openai_chat_vision"):
            self.assertIn(f"{surface}:", message)
        self.assertIn("HTTP 404", message)
        self.assertEqual(plan.surface, "")

    def test_unknown_runtime_fails_closed_before_any_request(self) -> None:
        with self.assertRaises(MediaTaskUnavailable) as caught:
            plan_media_task(runtime="comfyui", endpoint=self.stub.base_url)
        self.assertIn("no media task runner for runtime 'comfyui'", str(caught.exception))
        self.assertEqual(self.stub.requests, [])

    def test_timeout_honored_across_the_ladder(self) -> None:
        self.stub.enable("script_generate")
        self.stub.slow_paths.add("/generate")
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url, timeout_s=0.3)
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        elapsed = time.monotonic() - started
        self.assertFalse(res.ok)
        self.assertIn("timeout", res.detail.lower().replace("timed out", "timeout"))
        self.assertEqual(res.samples[0].bytes_written, 0)
        self.assertLess(elapsed, 2.0)

    def test_hard_deadline_wrapper(self) -> None:
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            _with_deadline(lambda: time.sleep(2.0) or b"x", 0.2)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_media_lane_uses_the_real_runner_and_measures(self) -> None:
        self.stub.enable("script_generate")
        with tempfile.TemporaryDirectory() as td:
            ctx = _ready_ctx(self.stub.base_url, Path(td))
            payload, quality = _default_benchmark_runner(self.item, ctx, mock.Mock(), "media")
            self.assertEqual(quality, {})
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["task_surface"], "script_generate")
        self.assertEqual(payload["tasks_succeeded"], 1)
        self.assertTrue(payload["samples"][0]["format_valid"])
        self.assertTrue(evaluate_measured(
            lane_kind="media",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=payload,
        ).measured)

    def test_empty_runner_mutation_proves_the_bug(self) -> None:
        """The old hardcoded empty runner must never satisfy the receipt gate."""
        with tempfile.TemporaryDirectory() as td:
            old = run_media_smoke(
                media_kind="media",
                task_runner=lambda _i, _p: b"",
                output_dir=Path(td) / "old",
                num_tasks=1,
            )
        self.assertFalse(old.ok)
        self.assertIn("0 bytes", old.detail)
        self.assertFalse(evaluate_measured(
            lane_kind="media",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=old.to_dict(),
        ).measured)

    def test_media_lane_unknown_runtime_raises_for_the_callback_error_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx = _ready_ctx(self.stub.base_url, Path(td), runtime="comfyui")
            with self.assertRaises(MediaTaskUnavailable) as caught:
                _default_benchmark_runner(self.item, ctx, mock.Mock(), "media")
        self.assertIn("no media task runner for runtime 'comfyui'", str(caught.exception))

    def test_non_media_lanes_unchanged(self) -> None:
        embed_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="embed arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            target_lane="embed",
        )
        with tempfile.TemporaryDirectory() as td:
            ctx = _ready_ctx(self.stub.base_url, Path(td), runtime="sglang")
            with mock.patch(
                "autofactory.pipeline.perf.plan_media_task",
                side_effect=AssertionError("media planner used for a non-media lane"),
            ), mock.patch(
                "autofactory.pipeline.perf.run_pooling_ladder",
                return_value=mock.Mock(to_dict=lambda: {"ok": True, "mode": "embeddings"}),
            ), mock.patch(
                "autofactory.pipeline.perf.run_decision_ladder",
                return_value=mock.Mock(to_dict=lambda: {"ok": True, "mode": "decision"}),
            ), mock.patch(
                "autofactory.pipeline.perf.run_throughput_benchmark",
                return_value=mock.Mock(to_dict=lambda: {"ok": True}),
            ), mock.patch(
                "autofactory.pipeline.perf.run_eval_suite",
                return_value=mock.Mock(to_dict=lambda: {"ok": True}),
            ):
                self.assertEqual(
                    _default_benchmark_runner(embed_item, ctx, mock.Mock(), "pooling")[0]["mode"],
                    "embeddings",
                )
                self.assertEqual(
                    _default_benchmark_runner(embed_item, ctx, mock.Mock(), "decision")[0]["mode"],
                    "decision",
                )
                self.assertEqual(
                    _default_benchmark_runner(embed_item, ctx, mock.Mock(), "chat")[0]["ok"], True
                )


if __name__ == "__main__":
    unittest.main()
