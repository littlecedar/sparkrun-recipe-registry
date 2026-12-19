"""Real media-task runners: surface ladder, fail-closed runtimes, hard timeout."""

from __future__ import annotations

import base64
from collections.abc import Callable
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
import zlib

from autofactory.benchmarks.media import (
    has_media_runner,
    MEDIA_OCR_TEXT,
    MEDIA_SVG_IMAGE_PROMPT,
    MediaTaskUnavailable,
    _openai_chat_vision,
    _svg_chat,
    _svg_document,
    _with_deadline,
    classify_media_model,
    plan_media_task,
    png_bytes,
    png_dimensions,
    run_media_smoke,
    text_png,
    verify_artifact_bytes,
)
from autofactory.benchmarks.receipts import evaluate_measured
from autofactory.benchmarks.working_conditions import make_preheat_record
from autofactory.db import FactoryDB
from autofactory.executor import ReadyContext, RecipeMeta, StagedBundle
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.pipeline.perf import _default_benchmark_runner, measured_lane_kind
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

SVG_REPLY = (
    "```svg\n"
    '<svg xmlns="http://www.w3.org/2000/svg"><circle cx="50" cy="50" r="40" fill="red"/></svg>'
    "\n```"
)

# Verbatim head of the live Unlimited-SVG reply (run-b9af3c02e6c5): its prompt
# form pre-fills the <svg> opener, so the completion starts mid-tag.
SVG_RECEIPT_FRAGMENT = (
    '[0" y="128" width="1024" height="128"/><defs>\n'
    "  </defs>\n"
    '  <g id="g0"><rect x="0" y="0" width="1024" height="128" fill="#fff"/></g></svg>'
)


def _chat_reply(content: str, reasoning: str = "") -> dict[str, Any]:
    message: dict[str, Any] = {"content": content}
    if reasoning:
        message["reasoning_content"] = reasoning
    return {"choices": [{"message": message, "finish_reason": "stop"}]}


class StubMediaServe:
    """In-process media stub: JSON/raw route bodies, configurable slow paths and chat replies."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[str, bytes]] = {}
        self.slow_paths: set[str] = set()
        self.requests: list[str] = []
        self.post_bodies: list[tuple[str, bytes]] = []
        self.model_id = "stub/media-model"
        self.chat_responder: Callable[[dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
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
        stub = self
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
                    self._send(200, json.dumps({"data": [{"id": stub.model_id}]}).encode())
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
                if path == "/v1/chat/completions" and stub.chat_responder is not None:
                    try:
                        code, payload = stub.chat_responder(json.loads(body or b"{}"))
                    except Exception as exc:  # noqa: BLE001 - surfaced as a server error
                        code, payload = 500, {"error": f"{type(exc).__name__}: {exc}"}
                    self._send(code, json.dumps(payload).encode())
                    return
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


def _chat_body(stub: StubMediaServe) -> dict[str, Any]:
    raw = next(body for path, body in reversed(stub.post_bodies) if path == "/v1/chat/completions")
    return json.loads(raw)


def _has_image(body: dict[str, Any]) -> bool:
    content = body["messages"][0]["content"]
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "image_url" for part in content
    )


def _image_bytes(body: dict[str, Any]) -> bytes:
    parts = body["messages"][0]["content"]
    url = next(
        part["image_url"]["url"]
        for part in parts
        if isinstance(part, dict) and part.get("type") == "image_url"
    )
    return base64.b64decode(url.split(",", 1)[1])


def _png_pixels(data: bytes) -> tuple[int, int, set[tuple[int, int, int]], int]:
    """Decode the fixture's filter-0 RGB PNG: (width, height, colors, dark pixel count)."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    width, height = struct.unpack(">II", data[16:24])
    offset, idat = 8, b""
    while offset < len(data):
        length = struct.unpack(">I", data[offset : offset + 4])[0]
        tag = data[offset + 4 : offset + 8]
        chunk = data[offset + 8 : offset + 8 + length]
        if tag == b"IDAT":
            idat += chunk
        offset += 12 + length
    raw = zlib.decompress(idat)
    stride = width * 3
    colors: set[tuple[int, int, int]] = set()
    dark = 0
    for y in range(height):
        row = raw[y * (stride + 1) : (y + 1) * (stride + 1)]
        if row[0] != 0:
            raise ValueError(f"row {y} uses filter {row[0]}, expected 0")
        for x in range(width):
            pixel = tuple(row[1 + x * 3 : 1 + x * 3 + 3])
            colors.add(pixel)
            if max(pixel) < 64:
                dark += 1
    return width, height, colors, dark


def _ready_ctx(
    endpoint: str,
    local_dir: Path,
    *,
    runtime: str = "vllm",
    command: str = "",
) -> ReadyContext:
    fleet = make_test_fleet_config()
    bundle = StagedBundle(
        run_id="run-media-1",
        remote_stage_dir="/home/op/.local/share/autofactory-stage/run-media-1",
        remote_recipe_path="/home/op/.local/share/autofactory-stage/run-media-1/recipes/media/arm.yaml",
        remote_profile_path="",
        remote_outputs_dir="/home/op/.local/share/autofactory-stage/run-media-1/outputs",
        rewritten_shared_mods=(),
        uses_merged_shared_mods=False,
        recipe_meta=RecipeMeta(
            model="org/media-arm",
            model_revision="rev1",
            runtime=runtime,
            port=8000,
            command=command,
        ),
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
            media_kind="media",
            task_runner=plan,
            output_dir=out_dir,
            num_tasks=1,
            expected_format=getattr(plan, "expected_format", "any"),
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
        wc = payload["working_conditions"]
        self.assertEqual(wc["order"], ["cold", "preheat", "warm"])
        self.assertEqual(wc["primary"], "warm")
        self.assertTrue(wc["preheat"]["ok"])
        self.assertEqual(wc["preheat"]["requests"], 1)
        self.assertIn("row_cache", wc["context"])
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
        empty_verdict = evaluate_measured(
            lane_kind="media",
            boot_verdict="healthy",
            oom_verdict="clean",
            throughput=old.to_dict(),
        )
        self.assertFalse(empty_verdict.measured)
        self.assertTrue(
            any("working_conditions" in r for r in empty_verdict.reasons),
            empty_verdict.reasons,
        )

    def test_media_lane_unknown_runtime_raises_for_the_callback_error_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ctx = _ready_ctx(self.stub.base_url, Path(td), runtime="comfyui")
            with self.assertRaises(MediaTaskUnavailable) as caught:
                _default_benchmark_runner(self.item, ctx, mock.Mock(), "media")
        self.assertIn("no media task runner for runtime 'comfyui'", str(caught.exception))

    def test_text_arm_on_a_runtime_without_a_media_runner_measures_as_text(self) -> None:
        # A llama.cpp arm serves text; there is no media task runner for it, so a
        # perf run must select the text ladder instead of raising MediaTaskUnavailable.
        self.assertEqual(measured_lane_kind("media", "llama-cpp"), "chat")
        self.assertEqual(measured_lane_kind("media", "vllm"), "media")
        self.assertEqual(measured_lane_kind("chat", "llama-cpp"), "chat")
        self.assertFalse(has_media_runner("llama-cpp"))
        self.assertTrue(has_media_runner("vllm"))

    def test_classifier_claims_only_known_model_classes(self) -> None:
        self.assertEqual(classify_media_model("baidu/Unlimited-SVG"), "svg_image")
        self.assertEqual(classify_media_model("PaddlePaddle/PaddleOCR-VL-1.8"), "ocr_chat")
        self.assertEqual(classify_media_model("org/llama-3.2-3b"), "")

    def test_text_png_fixture_is_text_bearing(self) -> None:
        width, height, colors, dark = _png_pixels(text_png(MEDIA_OCR_TEXT))
        self.assertGreaterEqual(width, 300)
        self.assertGreaterEqual(height, 100)
        self.assertGreaterEqual(len(colors), 2)
        self.assertGreater(dark, 500)
        with self.assertRaises(ValueError):
            text_png("SPARKRUN?")

    def test_svg_class_uses_the_readme_image_to_svg_prompt_form(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda _body: (200, _chat_reply(SVG_REPLY))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        self.assertEqual(plan.surfaces, ("svg_image",))
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "svg_image")
        body = _chat_body(self.stub)
        self.assertTrue(_has_image(body))
        self.assertEqual(png_dimensions(_image_bytes(body)), (2048, 2048))
        parts = body["messages"][0]["content"]
        text = next(part["text"] for part in parts if part.get("type") == "text")
        self.assertEqual(text, MEDIA_SVG_IMAGE_PROMPT)
        self.assertEqual(text, "<image> SVG:")

    def test_svg_class_accepts_a_complete_svg_reply(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        complete = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect x="0" y="128" width="1024" height="128" fill="#fff"/></svg>'
        )
        self.stub.chat_responder = lambda _body: (200, _chat_reply(complete))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "svg_image")

    def test_svg_class_accepts_a_fragment_with_the_opener(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda _body: (
            200,
            _chat_reply('<svg xmlns="http://www.w3.org/2000/svg">' + SVG_RECEIPT_FRAGMENT),
        )
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "svg_image")

    def test_svg_class_accepts_the_receipt_prefilled_opener_fragment(self) -> None:
        """run-b9af3c02e6c5: the reply starts inside the prefilled <svg>; rebuilding the opener validates it."""
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda _body: (200, _chat_reply(SVG_RECEIPT_FRAGMENT))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "svg_image")

    def test_svg_class_reports_non_svg_reply(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda _body: (200, _chat_reply("A red circle."))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertFalse(res.ok)
        self.assertIn("is not SVG", res.detail)

    def test_svg_class_reports_reasoning_only_reply_distinctly(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda _body: (200, _chat_reply("", "thinking about the SVG"))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertFalse(res.ok)
        self.assertIn("reasoning-only reply", res.detail)
        self.assertNotIn("empty assistant message", res.detail)

    def test_svg_class_reports_empty_reply(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda _body: (200, _chat_reply(""))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertFalse(res.ok)
        self.assertIn("empty assistant message", res.detail)

    def test_prefilled_fragment_defeats_the_old_substring_check(self) -> None:
        """Mutation proof: the pre-fix `<svg` substring gate rejects the real fragment; reconstruction accepts it."""
        self.assertNotIn("<svg", SVG_RECEIPT_FRAGMENT.lower())
        _svg_document(SVG_RECEIPT_FRAGMENT, "svg_image")

    def test_malformed_svg_that_the_old_substring_check_passed_is_rejected(self) -> None:
        """Mutation proof: the parser catches an unterminated <svg the old substring gate accepted."""
        reply = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="10"'
        self.assertIn("<svg", reply.lower())
        with self.assertRaises(ValueError) as caught:
            _svg_document(reply, "svg_image")
        self.assertIn("not well-formed SVG", str(caught.exception))

    def test_text_to_svg_shape_still_answers_a_complete_svg(self) -> None:
        self.stub.chat_responder = lambda _body: (200, _chat_reply(SVG_REPLY))
        self.assertTrue(_svg_chat(self.stub.base_url, "baidu/Unlimited-SVG", 5.0))
        body = _chat_body(self.stub)
        self.assertIsInstance(body["messages"][0]["content"], str)
        self.assertIn("SVG", body["messages"][0]["content"])

    def test_text_to_svg_shape_rejects_a_reply_without_svg(self) -> None:
        self.stub.chat_responder = lambda _body: (200, _chat_reply("A red circle."))
        with self.assertRaises(ValueError) as caught:
            _svg_chat(self.stub.base_url, "baidu/Unlimited-SVG", 5.0)
        self.assertIn("is not SVG", str(caught.exception))

    def test_ocr_class_sends_text_bearing_image_and_requires_the_rendered_string(self) -> None:
        self.stub.model_id = "PaddlePaddle/PaddleOCR-VL-1.8"
        self.stub.chat_responder = lambda _body: (200, _chat_reply("SPARKRUN"))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        self.assertEqual(plan.surfaces, ("ocr_chat",))
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
            self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "ocr_chat")
        body = _chat_body(self.stub)
        self.assertTrue(_has_image(body))
        width, height, colors, dark = _png_pixels(_image_bytes(body))
        self.assertGreaterEqual(width, 300)
        self.assertGreaterEqual(height, 100)
        self.assertGreaterEqual(len(colors), 2)
        self.assertGreater(dark, 500)
        self.assertIn("Extract all text", json.dumps(body))

    def test_ocr_class_reports_reply_without_the_rendered_text(self) -> None:
        self.stub.model_id = "PaddlePaddle/PaddleOCR-VL-1.8"
        self.stub.chat_responder = lambda _body: (200, _chat_reply("I see a red square."))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertFalse(res.ok)
        self.assertIn(f"did not contain the rendered text {MEDIA_OCR_TEXT!r}", res.detail)

    def test_ocr_class_reports_reasoning_only_reply_distinctly(self) -> None:
        self.stub.model_id = "PaddlePaddle/PaddleOCR-VL-1.8"
        self.stub.chat_responder = lambda _body: (200, _chat_reply("", "the page says SPARKRUN"))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertFalse(res.ok)
        self.assertIn("reasoning-only reply", res.detail)
        self.assertNotIn("empty assistant message", res.detail)

    def test_ocr_class_reports_empty_reply(self) -> None:
        self.stub.model_id = "PaddlePaddle/PaddleOCR-VL-1.8"
        self.stub.chat_responder = lambda _body: (200, _chat_reply(""))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertFalse(res.ok)
        self.assertIn("empty assistant message", res.detail)

    def test_generic_vision_shape_still_fails_on_the_svg_stub(self) -> None:
        """Mutation proof: the pre-fix image probe gets nothing where the image-to-SVG shape answers."""
        self.stub.model_id = "baidu/Unlimited-SVG"
        self.stub.chat_responder = lambda body: (
            200,
            _chat_reply(SVG_REPLY if MEDIA_SVG_IMAGE_PROMPT in json.dumps(body) else ""),
        )
        with self.assertRaises(ValueError) as caught:
            _openai_chat_vision(self.stub.base_url, self.stub.model_id, 5.0)
        self.assertIn("empty assistant message", str(caught.exception))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "svg_image")

    def test_generic_vision_shape_still_fails_on_a_blank_image(self) -> None:
        """Mutation proof: a blank 32x32 image gets nothing; the text-bearing image transcribes."""
        self.stub.model_id = "PaddlePaddle/PaddleOCR-VL-1.8"

        def _responder(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            if not _has_image(body):
                return 200, _chat_reply("")
            width = png_dimensions(_image_bytes(body))[0]
            return 200, _chat_reply("SPARKRUN" if width > 100 else "")

        self.stub.chat_responder = _responder
        with self.assertRaises(ValueError) as caught:
            _openai_chat_vision(self.stub.base_url, self.stub.model_id, 5.0)
        self.assertIn("empty assistant message", str(caught.exception))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        with tempfile.TemporaryDirectory() as td:
            res = self._smoke(plan, Path(td))
        self.assertTrue(res.ok, res.detail)
        self.assertEqual(plan.surface, "ocr_chat")

    def test_pooling_backed_decision_arm_routes_to_score_ladder(self) -> None:
        decision_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="pooled decision arm",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.QUEUED,
            target_lane="decision",
        )
        with tempfile.TemporaryDirectory() as td:
            ctx = _ready_ctx(
                self.stub.base_url,
                Path(td),
                runtime="vllm",
                command="vllm serve org/media-arm --runner pooling --convert classify",
            )
            with mock.patch(
                "autofactory.pipeline.perf.run_pooling_ladder",
                return_value=mock.Mock(to_dict=lambda: {"ok": True, "mode": "score"}),
            ) as pooling, mock.patch(
                "autofactory.pipeline.perf.run_decision_ladder",
                side_effect=AssertionError("decision ladder used for a pooling-backed arm"),
            ):
                payload, _ = _default_benchmark_runner(
                    decision_item, ctx, mock.Mock(), "decision"
                )
        self.assertEqual(payload["mode"], "score")
        self.assertEqual(pooling.call_count, 2)
        self.assertEqual(
            pooling.call_args_list,
            [
                mock.call(self.stub.base_url, mode="score", model_id="org/media-arm"),
                mock.call(self.stub.base_url, mode="score", model_id="org/media-arm"),
            ],
        )
        self.assertEqual(payload["working_conditions"]["order"], ["cold", "preheat", "warm"])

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
            ), mock.patch(
                "autofactory.pipeline.perf.run_preheat",
                side_effect=lambda _endpoint, **kwargs: make_preheat_record(
                    lane_kind=str(kwargs.get("lane_kind") or "chat"),
                    spec={"fixture": True, "requests": 1},
                    completed=1,
                    requests=1,
                    elapsed_s=0.01,
                    telemetry={"fixture": True},
                    outcomes=[{"ok": True, "status": 200}],
                ),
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


class SvgArtifactContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stub = StubMediaServe().start()
        self.addCleanup(self.stub.stop)

    def test_svg_verifier_accepts_documents_and_rejects_bad_payloads(self) -> None:
        valid = (
            b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>',
            b'<?xml version="1.0" encoding="utf-8"?><svg xmlns="http://www.w3.org/2000/svg"/>',
            b'<svg:svg xmlns:svg="http://www.w3.org/2000/svg"/>',
        )
        for payload in valid:
            self.assertTrue(verify_artifact_bytes(payload, "svg"), payload)
        for payload in (b"", b"<svg", b"not xml", b'<html xmlns="http://www.w3.org/1999/xhtml"/>'):
            self.assertFalse(verify_artifact_bytes(payload, "svg"), payload)

    def test_image_to_svg_plan_records_the_svg_not_the_chat_envelope(self) -> None:
        self.stub.model_id = "baidu/Unlimited-SVG"
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg">'
            '<rect x="0" y="0" width="2048" height="2048" fill="#fff"/></svg>'
        )
        self.stub.chat_responder = lambda _body: (200, _chat_reply(svg))
        plan = plan_media_task(runtime="vllm", endpoint=self.stub.base_url)
        self.assertEqual(plan.expected_format, "svg")
        with tempfile.TemporaryDirectory() as td:
            res = run_media_smoke(
                media_kind="media",
                task_runner=plan,
                output_dir=Path(td),
                num_tasks=1,
                expected_format=plan.expected_format,
            )
            self.assertTrue(res.ok, res.detail)
            self.assertEqual(res.tasks_succeeded, 1)
            self.assertGreater(res.tasks_per_sec, 0.0)
            data = Path(res.samples[0].artifact_path).read_bytes()
            self.assertEqual(data, svg.encode())


if __name__ == "__main__":
    unittest.main()
