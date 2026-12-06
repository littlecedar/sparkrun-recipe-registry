"""One writer for the register, and the board is a derived view.

The engine's contract is `mad-science/queue.schema.json`; the register has exactly one write path
(`tools/task-queue.py::_save`, CAS + atomic replace). This guard is a review gate, not a
heuristic: a tracked file that names the register *and* contains any write sink must be the one
writer, or be explicitly allowlisted as a reader whose sinks target something else. A new ad-hoc
writer then fails CI instead of silently racing the tool.

Run: python3 -m unittest tests.test_register_writer
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LITERAL = "mad-science/queue.json"
WRITER = "tools/task-queue.py"
#: Readers whose write sinks target their own files (STATUS.md, receipts, journals), never the
#: register. Adding a path here is the review decision the guard exists to force.
READERS = {
    "tools/board-tick.py",
    "tools/board-render.py",
    "tools/board-census.py",
    "tools/push-gate.py",
    "tools/supply-watch.py",
    "tools/authoring-runner.py",
    "tools/register-publish.py",
    # cli.py's mad-science/queue.json literal is the read-only import-legacy default
    # (cli.py:206); its write sink is the --output export (cli.py:545), never the register.
    "autofactory/autofactory/cli.py",
}
SINK = re.compile(r"write_text|write_bytes|json\.dump|os\.replace|\.write\(")


def tracked() -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True,
                         check=True).stdout
    return [line for line in out.splitlines() if line]


def write_sink(text: str) -> bool:
    return bool(SINK.search(text))


class SingleWriter(unittest.TestCase):
    def test_the_tool_is_the_only_register_writer(self):
        writers = []
        for rel in tracked():
            if rel.startswith("tests/") or not rel.endswith(".py"):
                continue
            if not (ROOT / rel).is_file():
                continue  # deleted in the worktree, not yet committed: no content to judge
            text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
            if LITERAL in text and write_sink(text) and rel not in READERS:
                writers.append(rel)
        self.assertEqual(writers, [WRITER],
                         "a tracked file writes the register outside tools/task-queue.py")

    def test_the_one_write_path_is_private_to_the_tool(self):
        callers = [rel for rel in tracked()
                   if rel.endswith(".py") and not rel.startswith("tests/")
                   and rel != WRITER and (ROOT / rel).is_file()
                   and "_save(" in (ROOT / rel).read_text(encoding="utf-8", errors="replace")]
        self.assertEqual(callers, [], "another module calls the register's _save")

    def test_a_rogue_writer_is_detected(self):
        """Negative control: the predicate must flag the exact shape of an ad-hoc write."""
        rogue = 'p = Path("mad-science/queue.json")\np.write_text("x")\n'
        self.assertTrue(write_sink(rogue) and LITERAL in rogue)
        read = 'p = Path("mad-science/queue.json")\ndata = p.read_text()\n'
        self.assertFalse(write_sink(read), "a plain read must not look like a write")

    def test_the_board_renderer_only_reads_the_register(self):
        text = (ROOT / "tools" / "board-render.py").read_text(encoding="utf-8")
        self.assertIn(LITERAL, text)
        self.assertNotIn("_save", text)
        self.assertNotIn("queue.json\").write", text)
