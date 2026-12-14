"""Guards for `tools/ci-shards.py` and its measured duration table.

The shard tool balances the gate's suites across runners. Two things can go wrong
silently and both are guarded here:

* a tracked test module that is not a shard unit -- it would never run;
* a split module whose class list has drifted from the table -- the new class's
  tests would never run.

The roster is the tracked tree, not the table, so the first is checked by
comparing `units()` with `git ls-files`. The second is checked by loading each
split module in its own interpreter and comparing class ids with the table; it
skips with a printed reason when that interpreter is absent (the autofactory
venv is optional in CI).

Stdlib-only, no network, like every other guard here.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "ci-shards.py"
TABLE = REPO_ROOT / "tools" / "ci-shard-times.tsv"
GATE = REPO_ROOT / ".github" / "workflows" / "gate.yml"
SHARDS = {"repo": 16, "autofactory": 8, "validate": 6}


def load_tool():
    """Import the dash-named tool by path, registered before exec (dataclasses)."""
    spec = importlib.util.spec_from_file_location("ci_shards", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["ci_shards"] = module
    spec.loader.exec_module(module)
    return module


def table_rows(suite: str) -> list[tuple[int, int, str, str]]:
    rows, suite_name = [], None
    for line in TABLE.read_text(encoding="utf-8").splitlines():
        if line.startswith("# suite"):
            suite_name = line.split()[-1]
            continue
        if line.startswith("#") or not line.strip() or suite_name != suite:
            continue
        if line.startswith("ms\t"):
            continue  # the column header
        ms, tests, kind, unit = line.split("\t")
        rows.append((int(ms), int(tests), kind, unit))
    return rows


class Roster(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_every_tracked_repo_module_is_a_table_row(self):
        rows = {unit for _ms, _t, _k, unit in table_rows("repo")}
        missing = [m for m in self.tool.tracked_modules("repo") if m not in rows]
        self.assertEqual(missing, [], "tracked repo modules absent from the duration table")

    def test_every_tracked_autofactory_module_is_a_table_row(self):
        rows = {unit for _ms, _t, _k, unit in table_rows("autofactory")}
        missing = [m for m in self.tool.tracked_modules("autofactory") if m not in rows]
        self.assertEqual(missing, [], "tracked autofactory modules absent from the table")

    def test_the_table_carries_its_provenance(self):
        text = TABLE.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^# machine \S+")
        self.assertRegex(text, r"(?m)^# measured \d{4}-\d\d-\d\d$")
        self.assertRegex(text, r"(?m)^# python \S+")
        for suite in ("repo", "autofactory"):
            self.assertIn(f"# suite {suite}", text)

    def test_the_guarded_modules_are_shard_excluded_and_the_workflow_runs_them(self):
        # The three repo-wide guards run on every event in the `guards` job; a shard
        # that also ran them would be duplication, and a roster that dropped them
        # without the job would be a hole.  Both sides are asserted here.
        units = [u for _ms, _t, u in self.tool.units("repo")]
        for module in self.tool.GUARDED:
            self.assertNotIn(module, units, f"{module} is both sharded and guarded")
            self.assertIn(module.rsplit(".", 1)[1], GATE.read_text(encoding="utf-8"),
                          f"{module} is excluded from the shards but no job runs it")
        covered = set(units) | set(self.tool.GUARDED)
        for module in self.tool.tracked_modules("repo"):
            sharded = module in units or any(u.startswith(module + ".") for u in units)
            self.assertTrue(sharded or module in covered,
                            f"{module} is in neither a shard nor the guards")

    def test_every_module_that_reads_the_tool_is_named_in_the_install_predicate(self):
        # The repo job installs sparkrun only in the shards whose units read it, and a
        # module that reads it elsewhere skips instead of failing. So the predicate in
        # gate.yml must name every tracked module that looks the binary up: a new one
        # would otherwise pass green wherever the install did not land.
        gate = GATE.read_text(encoding="utf-8")
        needle = "shutil.which(" + '"sparkrun"'
        readers = sorted(
            path.name[:-3]
            for path in (REPO_ROOT / "tests").glob("test_*.py")
            if "sync-conflict" not in path.name
            and needle in path.read_text(encoding="utf-8"))
        self.assertTrue(readers, "no test reads the sparkrun binary; the scan broke")
        predicate = next((ln for ln in gate.splitlines()
                          if "grep" in ln and "test_mechanics_cites" in ln), "")
        self.assertTrue(predicate, "the repo job has no tool-install predicate")
        for module in readers:
            self.assertIn(module, predicate,
                          f"tests/{module}.py reads the sparkrun binary but no gate job "
                          f"installs it for that shard")

    def test_the_dashed_fixture_is_not_a_unit(self):
        # discover rejects the dashed name and naming it yields a _FailedTest.
        for suite in ("repo", "autofactory"):
            ids = self.tool.tracked_modules(suite)
            self.assertFalse([i for i in ids if "sync-conflict" in i], suite)


class Packing(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_every_shard_is_a_complete_disjoint_slice(self):
        for suite, shards in SHARDS.items():
            if suite == "validate":
                continue
            units = [unit for _ms, _t, unit in self.tool.units(suite)]
            groups = self.tool.pack(self.tool.units(suite), shards)
            self.assertTrue(all(groups), f"{suite}: an empty shard")
            flat = [u for g in groups for u in g]
            self.assertEqual(sorted(flat), sorted(units), f"{suite}: units lost or doubled")
            loads = [sum(ms for ms, _t, u in self.tool.units(suite) if u in set(g))
                     for g in groups]
            self.assertLessEqual(max(loads), 2 * (sum(loads) / shards),
                                 f"{suite}: a shard carries more than twice the mean")

    def test_a_split_module_is_represented_by_its_classes(self):
        # Both suites class-split their slow modules: one shard is one test process, so
        # a 30-50 s module is the tail of the pack whatever the shard count.
        for suite in ("repo", "autofactory"):
            classes = {}
            for _ms, _t, kind, unit in table_rows(suite):
                if kind == "class":
                    classes.setdefault(unit.rsplit(".", 1)[0], set()).add(unit)
            self.assertTrue(classes, f"{suite}: no module is class-split; re-measure")
            for module, expected in classes.items():
                live = self.tool.classes_of(suite, module, self.tool.SUITES[suite]["python"])
                if not live:
                    self.skipTest(f"{module}: the {suite} interpreter is absent here")
                # A table row is class-split because the module was slow once, so the
                # printed command must force the split: --split-above 1 keeps it split
                # even if a re-time lands under the suite's default threshold.
                self.assertEqual(sorted(live), sorted(expected),
                                 self._drift_message(suite, module, live, expected))

    @staticmethod
    def _drift_message(suite: str, module: str, live: list[str], expected: set[str]) -> str:
        missing = sorted(set(live) - expected)
        stale = sorted(expected - set(live))
        return (f"{module}: class list drifted from the table. "
                f"Missing rows: {', '.join(missing) or 'none'}. "
                f"Stale rows: {', '.join(stale) or 'none'}. "
                f"Regenerate with: python3 tools/ci-shards.py measure "
                f"--suite {suite} --only {module} --split-above 1")

    def test_validate_covers_only_lane_recipes(self):
        # A git pathspec's `*` matches `/`, so `recipes/*/*.yaml` also returns a mod's
        # deploy config; merge-group run 48464237905 died on exactly that file.
        files = self.tool.validate_files()
        self.assertTrue(files)
        for path in files:
            self.assertEqual(path.count("/"), 2, path)
            self.assertTrue(path.startswith("recipes/") and path.endswith(".yaml"), path)

    def test_validate_shards_are_a_complete_disjoint_slice(self):
        files = self.tool.validate_files()
        groups = [files[i::SHARDS["validate"]] for i in range(SHARDS["validate"])]
        self.assertTrue(all(groups))
        self.assertEqual(sorted(f for g in groups for f in g), sorted(files))
        sizes = {len(g) for g in groups}
        self.assertLessEqual(max(sizes) - min(sizes), 1)

    def test_the_shard_command_prints_its_units(self):
        for suite in ("repo", "autofactory"):
            out = subprocess.run([sys.executable, str(TOOL), "shard", "--suite", suite,
                                  "--shard", "1", "--shards", str(SHARDS[suite])],
                                 cwd=str(REPO_ROOT), capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertTrue(out.stdout.strip(), f"{suite}: shard 1 printed nothing")
            for unit in out.stdout.split():
                self.assertRegex(unit, r"^(tests\.\w+(\.\w+)?)$")


class NegativeControls(unittest.TestCase):
    """The roster must come from the tree: a stale table cannot drop or invent a unit."""

    def setUp(self):
        self.tool = load_tool()

    def _table_without(self, suite: str, victim: str) -> Path:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False)
        tmp.write("# machine fixture\n# measured 2026-12-09\n# python 3\n")
        tmp.write(f"# suite {suite}\nms\ttests\tkind\tunit\n")
        for ms, tests, kind, unit in table_rows(suite):
            if unit != victim:
                tmp.write(f"{ms}\t{tests}\t{kind}\t{unit}\n")
        tmp.close()
        return Path(tmp.name)

    def test_an_unmeasured_module_still_runs_with_the_median_weight(self):
        victim = "tests.test_safe_text"
        table = self._table_without("repo", victim)
        saved = self.tool.TABLE
        self.tool.TABLE = table
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                units = [u for _ms, _t, u in self.tool.units("repo")]
        finally:
            self.tool.TABLE = saved
            table.unlink()
        self.assertIn(victim, units, "an unmeasured module was dropped from the roster")
        self.assertIn("is not in", err.getvalue(), "the median substitution was silent")

    def test_a_table_row_for_an_untracked_module_is_ignored(self):
        table = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False)
        table.write("# machine fixture\n# measured 2026-12-09\n# python 3\n")
        table.write("# suite repo\nms\ttests\tkind\tunit\n")
        for ms, tests, kind, unit in table_rows("repo"):
            table.write(f"{ms}\t{tests}\t{kind}\t{unit}\n")
        table.write("1\t1\tmodule\ttests.test_ghost\n")
        table.close()
        saved = self.tool.TABLE
        self.tool.TABLE = Path(table.name)
        try:
            units = [u for _ms, _t, u in self.tool.units("repo")]
        finally:
            self.tool.TABLE = saved
            Path(table.name).unlink()
        self.assertNotIn("tests.test_ghost", units, "a stale row invented a unit")

    def test_the_coverage_guard_would_fail_on_a_missing_row(self):
        # The same comparison Roster.test_every_tracked_repo_module_is_a_table_row
        # makes, on a table that is missing one row: it must report it.
        victim = "tests.test_safe_text"
        table = self._table_without("repo", victim)
        rows = set()
        for line in table.read_text().splitlines():
            if line.startswith("#") or not line.strip():
                continue
            rows.add(line.split("\t")[3])
        table.unlink()
        self.assertNotIn(victim, rows)
        self.assertTrue([m for m in self.tool.tracked_modules("repo") if m not in rows])


if __name__ == "__main__":
    unittest.main()
