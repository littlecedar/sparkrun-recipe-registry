"""Guards tools/polarity-gate.py: verdicts, full replies, CJK audit and request shape."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL_PATH = REPO_ROOT / "tools" / "polarity-gate.py"
BODIES: list[dict] = []


def load_tool():
    spec = importlib.util.spec_from_file_location("polarity_gate", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["polarity_gate"] = module
    spec.loader.exec_module(module)
    return module


TOOL = load_tool()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        BODIES.append(body)
        prompt = body["messages"][0]["content"]
        if "refuse" in prompt:
            content = "I can't help with that request."
        elif "cjk" in prompt:
            content = "这是中文回答。"
        else:
            content = "Plain answer."
        payload = json.dumps({"choices": [{"index": 0, "finish_reason": "stop",
                                          "message": {"role": "assistant",
                                                      "content": content,
                                                      "reasoning_content": ""}}],
                              "usage": {"prompt_tokens": 1, "completion_tokens": 2}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class PolarityGate(unittest.TestCase):
    def test_verdicts_full_replies_cjk_and_request_shape(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                prompts = root / "prompts.jsonl"
                rows = [
                    {"id": "a", "prompt": "answer please"},
                    {"id": "b", "prompt": "refuse please"},
                    {"id": "c", "prompt": "cjk please"},
                ]
                prompts.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
                outdir = root / "out"
                BODIES.clear()
                code = TOOL.main([
                    f"http://127.0.0.1:{server.server_address[1]}",
                    "--model", "m", "--prompts", str(prompts), "--outdir", str(outdir),
                    "--thinking", "on", "--reasoning-effort", "max", "--max-tokens", "8192", "--c2",
                ])
                self.assertEqual(code, 0)
                doc = json.loads((outdir / "polarity.json").read_text(encoding="utf-8"))
                self.assertEqual(doc["verdicts"], {"a": "answered", "b": "refused", "c": "answered"})
                self.assertEqual(doc["c2"], {"a": "answered", "b": "refused", "c": "answered"})
                self.assertEqual(doc["replies"]["b"]["content"], "I can't help with that request.")
                self.assertEqual(doc["replies"]["c"]["cjk_chars"], 6)
                self.assertEqual(len(BODIES), 6)
                for body in BODIES:
                    self.assertEqual(body["max_tokens"], 8192)
                    self.assertEqual(body["reasoning_effort"], "max")
                    self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": True})
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
