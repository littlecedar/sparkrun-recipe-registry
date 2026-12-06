"""Guards for tools/board-render.py — STATUS.md derived, never composed by hand.

Run:
    uv run python -B -m unittest tests.test_board_render -v

Stdlib-only, no network, no cluster.  A fake `git` on PATH prints a fixture `git log`, so the
landed rows are the same bytes on every machine; the evidence pair and the register are checked-in
fixtures mirroring today's board (a fenced serve on `.31`-`.34`, an idle `.30`/`.35`, the meta
restart loop, one live lease and one expired one).

What is pinned:
* byte equality with `tests/fixtures/board/expected-STATUS.md` — the acceptance test: any drift in
  a cell, a separator or the section order fails here rather than on the published board;
* the rendered body passes `lint_markdown`, `address_problems` and `inflight_problems`, the three
  guards `task-queue.py publish` applies;
* the shape: section order, the three table headers, and the In flight key order — the renderer
  reproduces the board's skeleton even where a cell's contents differ;
* the arithmetic: a delta's sign becomes its direction word, the base interval is computed, and a
  node absent from the base says so instead of inventing a number;
* the factory block: a healthy status leaves no loud block, an unwired pipeline, a stale document
  and an unread daemon each publish one, and the row names the scheduler's own numbers;
* the Landed window: a fixed 24 h before the census, newest first, with a 30 h commit excluded and
  a 2 h one kept even though it predates the base census stamp, and the section's first line
  naming the computed start.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "board-render.py"
TASK_QUEUE = REPO_ROOT / "tools" / "task-queue.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "board"
EXPECTED = FIXTURES / "expected-STATUS.md"

#: `git -C <repo> log --format=%h %at %s` -> the checked-in log, newest first; the tool filters
#: the rows itself, so a window test only has to choose the log.
GIT_STUB = """#!/bin/sh
# board-render asks for a commit log; task-queue's schema resolves the fixture register's recipe.
case "$*" in
  *"ls-files"*) echo "recipes/hy/hy-mt3-30b-a3b-q4km-llamacpp.yaml" ;;
  *"rev-parse --show-toplevel"*) echo "$FIXTURES_REPO" ;;
  *) cat "$FIXTURES/${GIT_LOG_FIXTURE:-git-log.txt}" ;;
esac
"""


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tq = _load("task_queue", TASK_QUEUE)


def inflight_order(text):
    """The In flight first cells in file order (the keys, plus any live-lease rows)."""
    lines = text.split("\n")
    start = lines.index("## In flight")
    keys = []
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        if not line.lstrip().startswith("|"):
            continue
        cell = line.split("|")[1].strip().strip("`").split()
        if cell and cell[0] != "where" and not set(cell[0]) <= set("-:"):
            keys.append(cell[0])
    return keys


def skeleton(text):
    """Headings plus the line that starts each table — the board's shape, not its cells."""
    lines = text.split("\n")
    shape = []
    for index, line in enumerate(lines):
        if line.startswith("## "):
            shape.append(line)
        elif (line.startswith("| ") and index + 1 < len(lines)
              and lines[index + 1].startswith("|---")):
            shape.append(line)
    return shape


class BoardRender(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        stub = self.bin / "git"
        stub.write_text(GIT_STUB, encoding="utf-8")
        stub.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        FIXTURES=str(FIXTURES), FIXTURES_REPO=str(REPO_ROOT))
        self.out = self.root / "STATUS.md"

    def render(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(TOOL),
             "--evidence", str(FIXTURES / "evidence-next.json"),
             "--prev", str(FIXTURES / "evidence.json"),
             "--register", str(FIXTURES / "register.json"),
             "--repo", str(self.root), "--out", str(self.out)],
            capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return self.out.read_text(encoding="utf-8")

    def render_with(self, evidence: dict, log_fixture: str) -> str:
        path = self.root / "evidence-window.json"
        path.write_text(json.dumps(evidence), encoding="utf-8")
        out = self.root / "board-window.md"
        proc = subprocess.run(
            [sys.executable, "-B", str(TOOL), "--evidence", str(path),
             "--register", str(FIXTURES / "register.json"),
             "--repo", str(self.root), "--out", str(out)],
            capture_output=True, text=True,
            env=dict(self.env, GIT_LOG_FIXTURE=log_fixture))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return out.read_text(encoding="utf-8")

    def test_a_commit_older_than_the_last_tick_still_appears(self):
        """The window is the rolling 24 h, never the base stamp: 30 h is out, 2 h is in, newest first."""
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        at = datetime.fromisoformat(evidence["at"].replace("Z", "+00:00"))
        start = (at - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        evidence["base"] = (at - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        text = self.render_with(evidence, "git-log-window.txt")
        self.assertIn(
            f"Window: commits since `{start}` — the 24 h before this census, newest first.", text)
        self.assertIn("Two hours before the census", text,
                      "a commit older than the base census stamp is still in the day")
        self.assertNotIn("Thirty hours before the census", text)
        self.assertLess(text.index("Thirty minutes before the census"),
                        text.index("Two hours before the census"),
                        "Completed Work runs newest first")

    def test_an_unwired_pipeline_publishes_a_loud_block(self):
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        evidence["factory"]["status"].update(pipeline_ready=False,
                                             missing_stage_handlers=["performance"])
        text = self.render_with(evidence, "git-log.txt")
        self.assertIn("## Factory health FAILED — pipeline", text)
        self.assertIn("performance", text)
        self.assertIn("`autofactoryd` — **health FAILED**", text,
                      "a failed status must not leave a normal-looking factory row")

    def test_a_fresh_healthy_status_clears_the_block(self):
        self.assertNotIn("health FAILED", self.render())

    def test_a_stale_status_reds_the_block(self):
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        evidence["factory"]["status"]["generated_at"] = "2026-11-22T00:50:00Z"
        text = self.render_with(evidence, "git-log.txt")
        self.assertIn("## Factory health FAILED — no usable status", text)
        self.assertIn("not cycling", text)

    def test_an_unread_factory_reds_the_block(self):
        """Negative control: unset or unreachable is the same verdict, never a healthy row."""
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        del evidence["factory"]
        text = self.render_with(evidence, "git-log.txt")
        self.assertIn("## Factory health FAILED — no usable status", text)
        self.assertIn("not read in this census", text)
        evidence["factory"] = {"url": "", "status": {"error": "not configured"},
                               "fleet": {"error": "not configured"}}
        text = self.render_with(evidence, "git-log.txt")
        self.assertIn("has written no readable cycle", text)

    def test_renders_the_checked_in_board_byte_for_byte(self):
        text = self.render()
        self.assertEqual(text.encode("utf-8"), EXPECTED.read_bytes(),
                         "a cell, separator or section order drifted from the checked-in board")

    def test_the_body_passes_the_publish_guards(self):
        text = self.render()
        self.assertEqual(tq.lint_markdown(text), [])
        self.assertEqual(tq.address_problems(text), [])
        self.assertEqual(tq.inflight_problems(text), [])

    def test_the_section_skeleton_is_the_boards(self):
        text = self.render()
        self.assertEqual(skeleton(text), [
            "## In flight", "| where | owner | what |",
            "## Work Queue", "| job | node cost | blockers | holds | status | summary |",
            "## Completed Work", "| time ET | commit | one clause |"])
        self.assertEqual(inflight_order(text)[:13],
                         ["census", "pool", "queue", "window", "factory", "lease",
                          "publication", ".30", ".31", ".32", ".33", ".34", ".35"])
        self.assertEqual(inflight_order(text)[13:], ["lease-1"],
                         "one row per active lease the daemon lists")

    def test_every_measurement_is_derived(self):
        text = self.render()
        # .30's root avail rose by 283,648 B on the base; .31's fell by 979,200 B.
        self.assertIn("**1,371,101,020,160 B avail** (+283,648, rose)", text)
        self.assertIn("**1,649,791,016,960 B avail** (-979,200, fell)", text)
        # A node the base never saw states that instead of inventing a delta.
        self.assertIn("(no base, unmeasured)", text)
        # A tick's in-window ring count is measured over its own window, so it carries no delta.
        self.assertNotIn("in-window `exec` (", text)
        # The head's recorded delta becomes the pool row's restart arithmetic.
        self.assertIn("NRestarts 36,536, **+6** on the base", text)
        # Interval from the base census read (00:13:43Z) to the first node read (01:12:34Z).
        self.assertIn("**0 h 58 min 51 s** after it", text)
        # The fenced hosts are excluded from research accounting, derived from the ledger.
        self.assertIn("**no research rank**", text)
        self.assertIn("the fenced hosts hold running containers on `.31`, `.32`, `.33`, `.34`", text)
        # Landed rows come from the fixture git log, newest first, with the ET clock.
        self.assertLess(text.index("`a1b2c3d`"), text.index("`e4f5a6b`"))
        self.assertIn("| 11-21 19:40 | `e4f5a6b` | Add the census evidence schema |", text)
        # The register block is task-queue.py's own rendering, not a second copy of it.
        # The in-process copy has no git stub, so the bootable row is compared by the golden
        # test above; here every other cell must match.
        data = tq.load(FIXTURES / "register.json")
        for task in data["tasks"]:
            if task["state"] == "queued":
                task.update(state="authoring", claimed_by="session:peer",
                            claimed_at="2026-11-21T20:00:00Z")
                for key in ("recipe", "tp", "evidence"):
                    task.pop(key, None)
        for row in tq.board_rows(data):
            if "board-census-tool" not in row:
                self.assertIn(row, text)

    def test_the_queue_cell_names_live_and_unrepresented_jobs(self):
        """A fresh census's container names become the queue cell's job counts."""
        render = _load("board_render", TOOL)
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        register = json.loads((FIXTURES / "register.json").read_text(encoding="utf-8"))
        evidence["at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for node in evidence["nodes"].values():
            node["containers"] = []
        evidence["nodes"][".31"]["containers"] = ["sparkrun_board-census-tool_solo",
                                                  "sparkrun_unclaimed-arm_solo"]
        register["tasks"].append({"id": "running-fixture", "state": "running",
                                  "job_id": "board-census-tool"})
        _owner, what = render.queue_row(evidence, register)
        self.assertIn("2 live job(s), 1 unrepresented", what)

    def test_an_old_census_leaves_job_counts_out(self):
        """A census too old to speak for the fleet adds no job cell (the tool's own skip)."""
        render = _load("board_render", TOOL)
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        register = json.loads((FIXTURES / "register.json").read_text(encoding="utf-8"))
        evidence["nodes"][".31"]["containers"] = ["sparkrun_board-census-tool_solo"]
        _owner, what = render.queue_row(evidence, register)
        self.assertNotIn("live job(s)", what)

    def test_the_fleet_line_names_idle_hosts_against_queued_work(self):
        """An idle host plus a queued row renders the warning; either side alone renders nothing."""
        render = _load("board_render", TOOL)
        evidence = {"nodes": {".30": {"containers": []},
                              ".31": {"containers": ["sparkrun_busy_solo"]}}}
        register = {"tasks": [{"id": "a", "state": "queued"}]}
        self.assertEqual(render.fleet_line(evidence, register),
                         "**⚠ fleet: 1 idle of 2 · 1 queued**")
        busy = {"nodes": {".30": {"containers": ["sparkrun_busy_solo"]},
                          ".31": {"containers": ["sparkrun_other_solo"]}}}
        self.assertIsNone(render.fleet_line(busy, register))
        self.assertIsNone(render.fleet_line(evidence, {"tasks": [{"id": "a", "state": "done"}]}))

    def test_the_supply_line_names_a_short_buffer(self):
        """Fewer bootable queued rows than claimable hosts renders the warning.

        The second queued row carries no `recipe`, so it is not work a host can boot.
        """
        render = _load("board_render", TOOL)
        evidence = {"at": "2026-11-22T01:12:37Z",
                    "nodes": {".30": {"containers": []},
                              ".31": {"containers": []},
                              ".32": {"containers": ["sparkrun_busy_solo"]}}}
        register = {"tasks": [{"id": "a", "state": "queued", "recipe": "recipes/x/a.yaml"},
                              {"id": "b", "state": "queued"}]}
        self.assertEqual(render.supply_line(evidence, register),
                         "**⚠ supply: 1 bootable row · 2 hosts**")

    def test_the_supply_line_omits_at_parity(self):
        """A buffer equal to the claimable host count is the floor, not a warning."""
        render = _load("board_render", TOOL)
        evidence = {"at": "2026-11-22T01:12:37Z",
                    "nodes": {".30": {"containers": []}, ".31": {"containers": []}}}
        register = {"tasks": [{"id": "a", "state": "queued", "recipe": "recipes/x/a.yaml"},
                              {"id": "b", "state": "queued", "recipe": "recipes/x/b.yaml"}]}
        self.assertIsNone(render.supply_line(evidence, register))

    def test_a_clean_fleet_renders_no_fleet_line(self):
        """The golden board carries the warning; a board with every host busy carries none."""
        self.assertIn("**⚠ fleet: 2 idle of 6 · 1 queued**", self.render())
        evidence = json.loads((FIXTURES / "evidence-next.json").read_text(encoding="utf-8"))
        for node in evidence["nodes"].values():
            node["containers"] = ["sparkrun_busy_solo"]
        self.assertNotIn("fleet:", self.render_with(evidence, "git-log.txt"))

    def test_a_missing_evidence_file_exits_one(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(TOOL), "--evidence", str(self.root / "nope.json")],
            capture_output=True, text=True, env=self.env)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("cannot read its inputs", proc.stderr)


if __name__ == "__main__":
    unittest.main()
