"""The engine's contract is machine-readable; no doc may restate a schema-owned rule.

`mad-science/queue.schema.json` is emitted by `tools/task-queue.py schema` and must match the
tool's declared constants.  The prose docs are pointers: a state-by-field table or a transition
list in markdown is a doc bug, and the one deliberate markdown input (`TODO.md`'s frozen archive)
is pinned by name.

Run: python3 -m unittest tests.test_register_contract
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "task-queue.py"
SCHEMA = ROOT / "mad-science" / "queue.schema.json"
CANONICAL = ("mad-science/QUEUE.md", "mad-science/REGISTER-DESIGN.md", "AGENTS.md",
             "tools/README.md")


def _load():
    spec = importlib.util.spec_from_file_location("task_queue", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["task_queue"] = module
    spec.loader.exec_module(module)
    return module


tq = _load()
STATES = set(tq.STATES)
FIELDS = set(tq.BASE_KEYS) | set(tq.UNIVERSAL_OPTIONAL)
TRANSITION = re.compile(
    r"\b(" + "|".join(sorted(STATES)) + r")\b\s*(?:->|→)\s*\b("
    + "|".join(sorted(STATES)) + r")\b")


def tracked_markdown() -> list[str]:
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.md"], capture_output=True,
                         text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


def restates(block: str) -> bool:
    """A table row whose first cell is a state and which names ≥3 schema fields restates a rule."""
    for line in block.splitlines():
        if not line.startswith("|"):
            continue
        first = line.split("|")[1].strip().strip("`").strip()
        named = {field for field in FIELDS if re.search(rf"\b{field}\b", line)}
        if first in STATES and len(named) >= 3:
            return True
    return False


def transitions(block: str) -> bool:
    """A line with ≥3 `state ->` arrows is a transition list (chains do not overlap in findall)."""
    arrow = re.compile(r"\b(" + "|".join(sorted(STATES)) + r")\b\s*(?:->|→)")
    return any(len(arrow.findall(line)) >= 3 for line in block.splitlines())


class SchemaIsTheContract(unittest.TestCase):
    def test_the_committed_schema_matches_the_tool(self):
        proc = subprocess.run([sys.executable, "-B", str(TOOL), "schema", "--check"],
                              capture_output=True, text=True, cwd=str(ROOT))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_no_doc_restates_a_state_field_table_or_a_transition_list(self):
        offenders = []
        for rel in tracked_markdown():
            if not (ROOT / rel).is_file():
                continue  # deleted in the worktree, not yet committed
            block = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
            if restates(block) or transitions(block):
                offenders.append(rel)
        self.assertEqual(offenders, [],
                         "markdown restates a schema-owned rule; link queue.schema.json instead")

    def test_canonical_docs_link_the_schema(self):
        for rel in CANONICAL:
            self.assertTrue((ROOT / rel).is_file(), rel)
            self.assertIn("queue.schema.json", (ROOT / rel).read_text(encoding="utf-8"), rel)

    def test_the_rogue_doc_controls_are_detected(self):
        table = "| `queued` | `recipe` | `tp` | `evidence` |\n"
        self.assertTrue(restates(table), "a state-by-field table must be caught")
        arrows = "`backlogged -> researching -> authoring -> queued`\n"
        self.assertTrue(transitions(arrows), "a transition list must be caught")
        self.assertFalse(restates("The fields are declared in queue.schema.json.\n"))


class OneMarkdownInput(unittest.TestCase):
    def test_todo_is_the_only_markdown_task_queue_parses(self):
        text = TOOL.read_text(encoding="utf-8")
        literals = set(re.findall(r'"((?:[\w.-]+/)+[^"]+\.md)"', text))
        self.assertEqual(literals, {"mad-science/TODO.md", "mad-science/STATUS.md"},
                         "task-queue parses markdown for rules; TODO.md is the only input")

    def test_the_roster_tools_do_not_read_the_queue_doc(self):
        for rel in ("tools/doc-census.py", "tests/test_doc_hygiene.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("QUEUE.md", text, rel)
