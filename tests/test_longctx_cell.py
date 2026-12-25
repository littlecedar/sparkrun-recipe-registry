"""Guards tools/longctx-cell.py.

Run: uv run python -B -m unittest tests.test_longctx_cell -v
Stdlib-only, like the rest of tools/ and tests/.
"""
from __future__ import annotations

import importlib.util
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "longctx-cell.py"


def load_tool():
    spec = importlib.util.spec_from_file_location("longctx_cell", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["longctx_cell"] = module
    spec.loader.exec_module(module)
    return module


TOOL = load_tool()


class LengthParsing(unittest.TestCase):
    def test_units(self):
        self.assertEqual(TOOL.parse_length("1m"), 1_000_000)
        self.assertEqual(TOOL.parse_length("128k"), 128_000)
        self.assertEqual(TOOL.parse_length("1039999"), 1_039_999)


class PromptBuild(unittest.TestCase):
    def test_one_needle_and_sized(self):
        prompt, code = TOOL.build_prompt(2000, 7, 3.5)
        self.assertEqual(prompt.count("ZX81-"), 1)
        self.assertIn(code, prompt)
        self.assertGreater(len(prompt), 6000)
        self.assertTrue(prompt.rstrip().endswith("Answer with the code only."))

    def test_unique_per_seed(self):
        first, _ = TOOL.build_prompt(500, 1, 3.5)
        second, _ = TOOL.build_prompt(500, 2, 3.5)
        self.assertNotEqual(first, second)


def rec(**kw):
    base = {"error": None, "needle": True, "completion_tokens": 100,
            "decode_s": 2.0, "ms_per_step": 20.0, "prompt_tokens": 200_000,
            "steps": 100}
    base.update(kw)
    return base


class Summary(unittest.TestCase):
    def test_medians_and_aggregate(self):
        cell = TOOL.summarize([rec(), rec(ms_per_step=30.0)], 2, 4.0)
        self.assertEqual(cell["ms_per_step_median"], 25.0)
        self.assertEqual(cell["needle_hits"], 2)
        self.assertEqual(cell["aggregate_tok_per_s"], 50.0)
        self.assertEqual(cell["prompt_tokens"], [200_000])
        self.assertIsNone(cell["ttft_s_median"])
        self.assertIsNone(cell["prefill_tok_s_median"])
        self.assertEqual(TOOL.verdict([cell], 200_000), [])

    def test_ttft_and_prefill_medians(self):
        cell = TOOL.summarize([
            rec(ttft_s=10.0, prompt_tokens=200_000),
            rec(ttft_s=30.0, prompt_tokens=300_000),
        ], 2, 4.0)
        self.assertEqual(cell["ttft_s_median"], 20.0)
        # Per-request prompt_tokens / ttft_s: 20,000 and 10,000.
        self.assertEqual(cell["prefill_tok_s_median"], 15_000.0)

    def test_single_stamp_answer_still_reports_ttft(self):
        cell = TOOL.summarize([rec(ttft_s=12.0, prompt_tokens=240_000,
                                   decode_s=None, ms_per_step=None)], 1, 13.0)
        self.assertEqual(cell["ttft_s_median"], 12.0)
        self.assertEqual(cell["prefill_tok_s_median"], 20_000.0)

    def test_findings(self):
        short = TOOL.summarize([rec(prompt_tokens=1000)], 1, 1.0)
        self.assertTrue(TOOL.verdict([short], 200_000))
        miss = TOOL.summarize([rec(needle=False)], 1, 1.0)
        self.assertTrue(TOOL.verdict([miss], 200_000))
        err = TOOL.summarize([rec(error="HTTP 400")], 1, 1.0)
        self.assertTrue(TOOL.verdict([err], 200_000))

    def test_unverified_length(self):
        unverified = TOOL.summarize([rec(prompt_tokens=None)], 1, 1.0)
        self.assertIn("unverified", " ".join(TOOL.verdict([unverified], 200_000)))


class SingleStampRequest(unittest.TestCase):
    def test_one_content_chunk_yields_ttft_without_decode_window(self):
        chunks = [
            b'data: {"choices": [{"delta": {"content": "ZX81-1234"}}]}\n',
            b'data: {"choices": [{"finish_reason": "stop"}], '
            b'"usage": {"prompt_tokens": 200000, "completion_tokens": 1}}\n',
            b"data: [DONE]\n",
        ]

        class FakeStream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def __iter__(self):
                time.sleep(0.01)
                return iter(chunks)

        with mock.patch.object(TOOL, "streaming_request", return_value=FakeStream()):
            answer = TOOL.run_request("http://x", "m", "p", "ZX81-1234", 8,
                                      30.0, None)
        self.assertIsNone(answer["error"])
        self.assertEqual(answer["steps"], 1)
        self.assertEqual(answer["prompt_tokens"], 200_000)
        self.assertGreater(answer["ttft_s"], 0.0)
        self.assertNotIn("decode_s", answer)
        self.assertNotIn("ms_per_step", answer)
        self.assertTrue(answer["needle"])


class ImageId(unittest.TestCase):
    def test_flag_is_echoed(self):
        # A receipt has to pin the image its cell ran on; the id travels through
        # the tool rather than being reconstructed from the log.
        args = TOOL.parse([]).parse_args([
            "--base-url", "http://x", "--context-length", "8k",
            "--image-id", "sha256:1778ec42"])
        self.assertEqual(args.image_id, "sha256:1778ec42")
        bare = TOOL.parse([]).parse_args(["--base-url", "http://x",
                                          "--context-length", "8k"])
        self.assertIsNone(bare.image_id)

if __name__ == "__main__":
    unittest.main()
