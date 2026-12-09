"""`tools/check-pr-body.py` must reject what the pull-request template exists to prevent.

Why: the template is only a suggestion until something refuses an unfilled one, and an empty
"Verification" section reads exactly like a description nobody wrote. The good body below is
the control for every failing case: remove one heading, empty one section, plant one
placeholder, and the same body fails for that reason and no other.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "check-pr-body.py"
TEMPLATE = REPO_ROOT / ".github" / "pull_request_template.md"

GOOD = """## What and why

The repo had no check that a PR described what it changed and what it verified, so an empty
description reached review looking complete.

## Mechanism

`tools/check-pr-body.py:findings` splits the `##` sections, requires each one, and refuses a
`Verification` that restates its heading instead of naming a command.

## Verification

`uv run python -B -m unittest discover -s tests` -- the suite passes on this workstation.
`python3 -B tools/check-pr-body.py --body-file /tmp/body.md` prints `ok` for this body.

## Risk and rollback

A PR that predates the template fails the new job; revert the merge, nothing reads the checker
at runtime.

## Not covered

No local pre-push run of the body check; a human's description exists only after the PR opens.

## Checklist

- [x] I ran the tests that cover this change (named in Verification), or said there why none apply
- [x] `uv run python -B tools/push-gate.py` is green, or Verification says why it could not run
- [x] docs updated if behaviour changed
"""


def load_tool():
    spec = importlib.util.spec_from_file_location("check_pr_body", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_pr_body"] = module
    spec.loader.exec_module(module)
    return module


def without(heading: str) -> str:
    """The good body with one whole section removed: the heading and its text."""
    lines = GOOD.splitlines(keepends=True)
    out: list[str] = []
    dropping = False
    for line in lines:
        if line.startswith("## "):
            dropping = line.strip() == f"## {heading}"
        if not dropping:
            out.append(line)
    return "".join(out)


class Findings(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_the_template_and_the_checker_name_the_same_sections(self):
        headings = [
            line[3:].strip()
            for line in TEMPLATE.read_text(encoding="utf-8").splitlines()
            if line.startswith("## ")
        ]
        self.assertEqual(tuple(headings), self.tool.HEADINGS)

    def test_a_filled_body_passes(self):
        self.assertEqual(self.tool.findings(GOOD), [])

    def test_every_required_heading_is_required(self):
        for heading in self.tool.HEADINGS:
            with self.subTest(heading=heading):
                self.assertEqual(self.tool.findings(GOOD), [], "control body must pass")
                self.assertIn(f"missing section: ## {heading}",
                              self.tool.findings(without(heading)))

    def test_a_crlf_body_reads_the_same(self):
        # A body authored on Windows arrives with CRLF; the headings must still match.
        self.assertEqual(self.tool.findings(GOOD.replace("\n", "\r\n")), [])

    def test_an_empty_body_says_so(self):
        self.assertTrue(all("the PR body is empty" in finding
                            for finding in [self.tool.findings("")[0], self.tool.findings("  \n\t\n")[0]]))

    def test_an_empty_section_is_rejected(self):
        empty = GOOD.replace(
            "`uv run python -B -m unittest discover -s tests` -- the suite passes on this "
            "workstation.\n`python3 -B tools/check-pr-body.py --body-file /tmp/body.md` prints "
            "`ok` for this body.\n",
            "")
        self.assertIn("## Verification is empty", self.tool.findings(empty))

    def test_placeholder_text_is_rejected(self):
        for placeholder in ("TODO", "TBD", "FIXME", "fill this in"):
            with self.subTest(placeholder=placeholder):
                body = GOOD.replace("nothing reads the checker\nat runtime", placeholder)
                self.assertTrue(
                    any("placeholder text" in finding
                        for finding in self.tool.findings(body)),
                    self.tool.findings(body))

    def test_a_verification_that_restates_its_heading_is_not_substance(self):
        thin = GOOD.replace(
            "`uv run python -B -m unittest discover -s tests` -- the suite passes on this "
            "workstation.\n`python3 -B tools/check-pr-body.py --body-file /tmp/body.md` prints "
            "`ok` for this body.\n",
            "done.\n")
        self.assertTrue(
            any("no substance" in finding for finding in self.tool.findings(thin)),
            self.tool.findings(thin))

    def test_an_unticked_checklist_is_rejected(self):
        unticked = GOOD.replace("- [x]", "- [ ]")
        self.assertTrue(any("## Checklist has no ticked item" in finding
                            for finding in self.tool.findings(unticked)))
        # Control: one tick, the rest unticked, is a body that answered something.
        self.assertNotIn("## Checklist has no ticked item",
                         self.tool.findings(GOOD.replace("- [x] docs", "- [ ] docs")))


class CommandLine(unittest.TestCase):
    def test_a_good_file_exits_zero(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write(GOOD)
            path = fh.name
        out = subprocess.run([sys.executable, "-B", str(TOOL), "--body-file", path],
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("check-pr-body: ok", out.stdout)

    def test_a_bad_body_on_stdin_exits_one_and_names_the_section(self):
        out = subprocess.run([sys.executable, "-B", str(TOOL)], input="## What and why\n\nx\n",
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 1, out.stdout)
        self.assertIn("missing section: ## Verification", out.stderr)

    def test_an_unreadable_file_exits_two(self):
        out = subprocess.run([sys.executable, "-B", str(TOOL), "--body-file",
                              "/nonexistent/pr-body.md"], capture_output=True, text=True)
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertIn("cannot read the body", out.stderr)


if __name__ == "__main__":
    unittest.main()
