"""Guards for tools/doc-census.py — the entry points point at the census, they never state it.

Run:
    uv run python -B -m unittest discover -s tests

Stdlib-only, no network, no cluster, like every other guard here.

Why this file exists.  A global count restated in prose rots the moment the tree
changes, and on 2026-10-31 four entry-point counts were stale at once
(`AGENTS.md` claimed 79 tracked recipes against 80, 46 test modules against 51).
Checking those statements against a derivation still made every PR that adds a
test or a recipe edit the same literal, so 2026-12-09 PRs 28/137/143 each went
DIRTY on exactly those two numbers.  The count now lives in `tools/doc-census.py`
only; this file is what keeps a literal from creeping back.

The negative controls are the point, not the happy path: a literal in a copy of
an entry point must fail the check *and* name its file and line; dropping the
snapshot marker must turn the dated snapshot back into a flagged claim; and
`--fix` must remove the digits without inserting any.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "doc-census.py"

# A miniature entry point: legacy numeric wording, the shape a PR would reintroduce.
LEGACY = ("# Facts\n\n"
          "Covers 80 tracked recipes, 51 test modules and 35 profiles.\n"
          "suite 9 tests. **7 tests, 0 skipped**\n")
# The same statement as a pointer: this must pass untouched.
POINTER = ("# Facts\n\n"
           "Covers recipes (the count is derived by `tools/doc-census.py`) and the suite is\n"
           "derived by discovery (`uv run python -B -m unittest discover -s tests -v`).\n")
SNAPSHOT = ("The snapshot is one run over the tracked tree: 80 tracked recipes, 51 test\n"
            "modules, 35 profiles, suite 9 tests.\n")
CLAIM = "Elsewhere: 40 recipes.\n"


def run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(TOOL), *args],
                          capture_output=True, text=True, cwd=REPO_ROOT, check=False)


def tree(agents: str) -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    Path(tmp.name, "AGENTS.md").write_text(agents, encoding="utf-8")
    Path(tmp.name, "README.md").write_text("# README\n", encoding="utf-8")
    return tmp


class EntryPointCounts(unittest.TestCase):
    def test_roster_docs_exist(self):
        """A rename must fail here, not silently disable the whole check."""
        for name in ("AGENTS.md", "README.md"):
            self.assertTrue((REPO_ROOT / name).is_file(), f"missing roster doc {name}")

    def test_entry_points_state_no_count(self):
        out = run("--check")
        self.assertEqual(out.returncode, 0,
                         f"stated count in an entry point:\n{out.stderr}")
        self.assertEqual(out.stderr, "")

    def test_facts_are_derived_from_git_not_the_working_tree(self):
        """An untracked draft recipe must not move the derived number.

        2026-10-30: five commits were reported green off a local suite while CI
        failed, because the tool read an untracked `.scratch/` file.  The count
        has the same failure: a draft recipe on the workstation is not a recipe
        the registry ships.
        """
        git = shutil.which("git")
        if not git:
            self.skipTest("git not on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([git, "init", "-q", tmp], check=True, capture_output=True)
            lane = Path(tmp, "recipes", "lane")
            lane.mkdir(parents=True)
            Path(lane, "shipped.yaml").write_text("x: 1\n")
            subprocess.run([git, "-C", tmp, "add", "recipes/lane/shipped.yaml"],
                           check=True, capture_output=True)
            Path(lane, "draft.yaml").write_text("x: 2\n")  # untracked
            out = run("--root", tmp, "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["facts"]["recipes"], 1)


class StatedCounts(unittest.TestCase):
    def test_a_stated_count_fails_naming_the_file_and_line(self):
        with tree(LEGACY) as tmp:
            out = run("--root", tmp, "--check")
        self.assertEqual(out.returncode, 1, "a literal count must fail the check")
        self.assertIn("AGENTS.md:3:", out.stderr)
        self.assertIn("stated recipe count", out.stderr)
        self.assertIn("tools/doc-census.py", out.stderr)

    def test_a_count_wrapped_across_lines_is_caught(self):
        with tree("# Facts\n\nCovers 80\ntracked recipes here.\n") as tmp:
            out = run("--root", tmp, "--check")
        self.assertEqual(out.returncode, 1, "a wrapped literal must not slip past")
        self.assertIn("AGENTS.md:3:", out.stderr)

    def test_pointer_wording_passes(self):
        with tree(POINTER) as tmp:
            out = run("--root", tmp, "--check")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_the_dated_snapshot_is_the_only_place_a_count_may_live(self):
        with tree(SNAPSHOT + "\n" + CLAIM) as tmp:
            out = run("--root", tmp, "--check")
        self.assertEqual(out.returncode, 1)
        self.assertIn("AGENTS.md:4:", out.stderr)
        self.assertNotIn("AGENTS.md:1:", out.stderr)

    def test_dropping_the_snapshot_marker_makes_it_a_claim(self):
        """Mutation control: the exemption belongs to the marker, not to any old paragraph."""
        with tree(SNAPSHOT.replace("The snapshot is one run over the tracked tree: ", "")) as tmp:
            out = run("--root", tmp, "--check")
        self.assertEqual(out.returncode, 1, "an unmarked paragraph must not be exempt")
        self.assertIn("stated recipe count", out.stderr)


class FixWording(unittest.TestCase):
    def test_fix_replaces_legacy_wording_with_a_pointer_and_inserts_no_number(self):
        with tree(LEGACY) as tmp:
            agents = Path(tmp, "AGENTS.md")
            out = run("--root", tmp, "--fix")
            after = agents.read_text()
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("AGENTS.md:3:", out.stdout, "the rewrite must name its line")
            self.assertNotIn("80 tracked", after)
            self.assertNotIn("suite 9 tests", after)
            self.assertNotIn("**7 tests", after)
            self.assertIn("the count is derived by `tools/doc-census.py`", after)
            self.assertIn("`uv run python -B -m unittest discover -s tests -v`", after)
            self.assertIsNone(
                re.search(r"\d+\s+(?:tracked\s+)?recipes?\b|suite \d+ tests", after),
                "--fix must not leave a count behind")
            again = run("--root", tmp, "--fix")
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual(agents.read_text(), after, "a second --fix must be a no-op")

    def test_fix_leaves_the_dated_snapshot_byte_for_byte(self):
        with tree(SNAPSHOT + "\n" + CLAIM) as tmp:
            agents = Path(tmp, "AGENTS.md")
            out = run("--root", tmp, "--fix")
            after = agents.read_text()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(SNAPSHOT, after)
        self.assertNotIn("40 recipes", after)


if __name__ == "__main__":
    unittest.main()
