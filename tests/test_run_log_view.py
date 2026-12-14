"""Guards for tools/run-log-view.py -- the repo-side viewer over a receipt's run.log.

Run:
    uv run python -B -m unittest discover -s tests

Stdlib only, no TTY: the frame renderer is exercised through `--dump`, the index through
`--list --json`, and the follower through `Reader.poll`. The negative controls are the
ones that matter for a viewer: an ambiguous selector must refuse instead of guessing, a
receipt with no heartbeat must not read `quiet`, and a rotated (shortened) file must be
re-read from byte 0 rather than from a stale offset.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "run-log-view.py"


def load():
    spec = importlib.util.spec_from_file_location("run_log_view", TOOL)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def stamp(age_s: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=age_s)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def frame(*, tail: str = "attached", task: str = "t1", serve: str = "alive") -> dict:
    return {
        "v": 1,
        "t": stamp(2.0),
        "mono": 1.0,
        "run": "run-1",
        "task": task,
        "tail": tail,
        "src": "serve:198.51.100.31",
        "sources": [
            {"src": "serve:198.51.100.31", "bytes": 40, "lines": 2, "off": 40,
             "age_s": 2.0, "at_t": stamp(2.0)}
        ],
        "node": "up",
        "node_ev": {"src": "cluster_status", "ts": stamp(2.0), "reachable": True, "detail": ""},
        "ctr": "up",
        "serve": serve,
        "probe": None,
        "exit": None,
        "rotated": 0,
    }


class ViewerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="runlog-view-")
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name) / "receipts"
        self.root.mkdir()
        self.view = load()

    def receipt(self, name: str, *, lines: list[str] | None = None, heartbeat: bool = True,
                task: str = "t1") -> Path:
        path = self.root / "item" / name
        path.mkdir(parents=True)
        (path / "run.log").write_text(
            "".join(lines or [
                f"{stamp(9)} [launch] launch up\n",
                f"{stamp(8)} [serve:198.51.100.31] engine ready\n",
            ])
        )
        if heartbeat:
            (path / "run.heartbeat.jsonl").write_text(json.dumps(frame(task=task)) + "\n")
        return path

    def run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TOOL), *args], capture_output=True, text=True, timeout=30
        )

    def test_omp_transcript_shows_every_kind_and_filters(self) -> None:
        transcript = self.root / "omp.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session", "id": "s1"}),
                    json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "answer text"}]}}),
                    json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "thinking", "thinking": "private reasoning"}]}}),
                    json.dumps({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "ls"}}),
                    json.dumps({"type": "tool_execution_end", "toolName": "bash", "result": {"content": [{"type": "text", "text": "tool output"}]}}),
                    json.dumps({"type": "mystery_event", "detail": "raw payload"}),
                    "plain stderr line",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        everything = self.view._strip_ansi(
            self.run_tool("--log", str(transcript), "--dump", "160x20").stdout
        )
        for expected in (
            "[assistant] answer text",
            "[thinking] private reasoning",
            "[tool] bash ls",
            "[result] bash tool output",
            "[event:mystery_event]",
            "raw payload",
            "[stderr] plain stderr line",
        ):
            self.assertIn(expected, everything)
        self.assertNotIn("[session]", everything)  # structural, not dropped by accident
        no_thinking = self.view._strip_ansi(
            self.run_tool("--log", str(transcript), "--no-thinking", "--dump", "160x20").stdout
        )
        self.assertIn("answer text", no_thinking)
        self.assertNotIn("private reasoning", no_thinking)
        results = self.view._strip_ansi(
            self.run_tool("--log", str(transcript), "--results", "--dump", "160x20").stdout
        )
        self.assertIn("bash ls", results)
        self.assertIn("tool output", results)
        self.assertNotIn("answer text", results)
        self.assertNotIn("private reasoning", results)
        only_thinking = self.view._strip_ansi(
            self.run_tool("--log", str(transcript), "--kind", "thinking", "--dump", "160x20").stdout
        )
        self.assertIn("private reasoning", only_thinking)
        self.assertNotIn("answer text", only_thinking)
        self.assertNotIn("tool output", only_thinking)

    def test_viewer_states_lines_left_out_and_the_full_artifact(self) -> None:
        path = self.receipt("run-aaa")
        reader = self.view.Reader(path / "run.log", limit=1)
        self.assertEqual(len(reader.lines), 1)
        self.assertIn("1 earlier lines elided", reader.note())
        self.assertIn(str(path / "run.log"), reader.note())
        frame = self.view.render(
            {
                "receipt": path,
                "reader": reader,
                "colours": {},
                "verdict": "quiet",
                "tail": "attached",
                "node": "up",
                "serve": "alive",
                "header_age": "",
            },
            200,
            12,
        )
        plain = [self.view._strip_ansi(line) for line in frame]
        self.assertTrue(any("earlier lines elided" in line for line in plain))

    def test_index_reports_each_run_with_its_verdict(self) -> None:
        self.receipt("run-aaa")
        self.receipt("run-bbb", heartbeat=False)
        done = self.run_tool("--root", str(self.root), "--list", "--json")
        entries = {Path(e["receipt"]).name: e for e in json.loads(done.stdout)}
        self.assertEqual(set(entries), {"run-aaa", "run-bbb"})
        self.assertEqual(entries["run-aaa"]["verdict"], "quiet")
        self.assertEqual(entries["run-bbb"]["verdict"], "unresolvable")
        self.assertEqual(entries["run-aaa"]["task"], "t1")
        plain = self.run_tool("--root", str(self.root), "--list")
        self.assertIn("run-aaa", plain.stdout)
        self.assertIn("quiet", plain.stdout)

    def test_select_refuses_an_ambiguous_name(self) -> None:
        self.receipt("run-aaa")
        self.receipt("run-aab")
        done = self.run_tool("--root", str(self.root), "--run", "run-aa")
        self.assertEqual(done.returncode, 2)
        self.assertIn("2 runs match", done.stderr)
        one = self.run_tool("--root", str(self.root), "--run", "run-aaa", "--dump", "100x12")
        self.assertEqual(one.returncode, 0, one.stderr)

    def test_dump_renders_a_frame_of_the_requested_size(self) -> None:
        path = self.receipt("run-aaa")
        done = self.run_tool("--receipt", str(path), "--dump", "60x10")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.rstrip("\n").split("\n")
        self.assertEqual(len(lines), 10)
        self.assertIn("run-aaa", lines[0])
        self.assertIn("verdict=quiet", lines[0])
        self.assertIn("serve=alive", lines[1])
        self.assertIn("engine ready", done.stdout)
        for line in lines:
            self.assertLessEqual(len(self.view._strip_ansi(line)), 60)
            self.assertNotIn("\x00", line)

    def test_dump_clips_long_lines_to_the_width(self) -> None:
        path = self.receipt("run-aaa", lines=[f"{stamp(1)} [serve:x] " + "y" * 400 + "\n"])
        done = self.run_tool("--receipt", str(path), "--dump", "50x8")
        body = [line for line in done.stdout.splitlines() if "y" in line][0]
        self.assertLessEqual(len(self.view._strip_ansi(body)), 50)
        self.assertTrue(body.endswith("\x1b[0m"))

    def test_follower_reads_appended_bytes_only(self) -> None:
        path = self.receipt("run-aaa")
        reader = self.view.Reader(path / "run.log")
        self.assertEqual(len(reader.lines), 2)
        self.assertFalse(reader.poll())
        with (path / "run.log").open("a") as handle:
            handle.write(f"{stamp(0)} [serve:198.51.100.31] second request\n")
        self.assertTrue(reader.poll())
        self.assertIn("second request", reader.lines[-1])
        self.assertEqual(len(reader.lines), 3)

    def test_follower_re_reads_from_zero_after_rotation(self) -> None:
        path = self.receipt("run-aaa")
        reader = self.view.Reader(path / "run.log")
        reader.poll()
        (path / "run.log").write_text(f"{stamp(0)} [launch] rotated start\n")
        self.assertTrue(reader.poll())
        self.assertIn("rotated start", reader.lines[-1])

    def test_colours_are_stable_per_source(self) -> None:
        colours: dict[str, str] = {}
        frame_lines = self.view.render(
            {
                "receipt": Path("run-aaa"),
                "reader": self._reader([f"{stamp(3)} [serve:x] one", f"{stamp(2)} [serve:y] two", f"{stamp(1)} [serve:x] three"]),
                "colours": colours,
                "verdict": "quiet",
                "tail": "attached",
                "node": "up",
                "serve": "alive",
                "header_age": "",
            },
            80,
            10,
        )
        self.assertEqual(colours["serve:x"], colours["serve:x"])
        self.assertNotEqual(colours["serve:x"], colours["serve:y"])
        self.assertTrue(any("three" in line for line in frame_lines))

    def _reader(self, lines: list[str]):
        class Stub:
            def __init__(self, items: list[str]) -> None:
                self.lines = items
                self.follow = True
                self.scroll = 0
                self.offset = 0

        return Stub(lines)

    def test_strip_ansi_helper(self) -> None:
        self.assertEqual(self.view._strip_ansi("\x1b[1;36mabc\x1b[0m"), "abc")


if __name__ == "__main__":
    unittest.main()
