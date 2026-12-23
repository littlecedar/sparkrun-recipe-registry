"""Guards for `tools/ci-shards.py` and its measured duration table.

The shard tool balances the gate's suites across runners. Three things can go
wrong silently and all are guarded here:

* a tracked test module that is not a shard unit -- it would never run;
* a split module whose class list has drifted from the table -- the new class's
  tests would never run;
* a method-split class whose method list has drifted from the table -- the new
  method would never run;
* a method row for a class excluded from method splitting -- a stateful class
  must stay whole as its class unit.

The roster is the tracked tree, not the table, so the first is checked by
comparing `units()` with `git ls-files`. The other two are checked by loading
each split module/class in its own interpreter and comparing ids with the table;
they skip with a printed reason when that interpreter is absent (the autofactory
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


def method_row_findings(rows, modules, excluded=frozenset()) -> list[str]:
    """Method rows must name a class row in the same table and a tracked module.

    A class listed in the suite's `method_split_exclude` must never have method
    rows: its methods share class/fixture state and are only safe in one unit.
    """
    classes = {unit for _ms, _t, kind, unit in rows if kind == "class"}
    findings = []
    for _ms, _t, kind, unit in rows:
        if kind != "method":
            continue
        klass = unit.rsplit(".", 1)[0]
        if klass in excluded:
            findings.append(f"{unit}: method row for an excluded class")
        elif klass not in classes:
            findings.append(f"{unit}: method row without a class row")
        elif klass.rsplit(".", 1)[0] not in modules:
            findings.append(f"{unit}: method row for an untracked module")
    return findings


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

    def test_every_method_row_belongs_to_a_class_and_tracked_module(self):
        for suite in ("repo", "autofactory"):
            excluded = self.tool.SUITES[suite].get("method_split_exclude", frozenset())
            findings = method_row_findings(table_rows(suite),
                                          set(self.tool.tracked_modules(suite)),
                                          excluded)
            self.assertEqual(findings, [], f"{suite}: malformed method rows")


class Packing(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()

    def test_every_shard_is_a_complete_disjoint_slice(self):
        for suite, shards in SHARDS.items():
            if suite == "validate":
                continue
            units = [unit for _ms, _t, unit in self.tool.units(suite)]
            overhead = self.tool.SUITES[suite].get("shard_overhead_ms", {})
            groups = self.tool.pack(self.tool.units(suite), shards, overhead)
            self.assertTrue(all(groups), f"{suite}: an empty shard")
            flat = [u for g in groups for u in g]
            self.assertEqual(sorted(flat), sorted(units), f"{suite}: units lost or doubled")
            loads = [sum(ms for ms, _t, u in self.tool.units(suite) if u in set(g))
                     + overhead.get(index, 0)
                     for index, g in enumerate(groups, 1)]
            self.assertLessEqual(max(loads), 2 * (sum(loads) / shards),
                                 f"{suite}: a shard carries more than twice the mean")

    def test_fixed_shard_overhead_shifts_units_off_that_shard(self):
        units = [(10, 1, "a"), (10, 1, "b"), (10, 1, "c")]
        groups = self.tool.pack(units, 2, {1: 15})
        self.assertEqual(sorted(len(group) for group in groups), [1, 2])
        self.assertEqual(groups[0], ["a"])
        self.assertEqual(sorted(groups[1]), ["b", "c"])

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

    def test_a_method_split_class_is_represented_by_its_methods(self):
        for suite in ("repo", "autofactory"):
            methods: dict[str, set[str]] = {}
            for _ms, _t, kind, unit in table_rows(suite):
                if kind == "method":
                    methods.setdefault(unit.rsplit(".", 1)[0], set()).add(unit)
            if not methods:
                if suite == "autofactory":
                    self.fail("autofactory: no class is method-split; re-measure")
                continue
            for klass, expected in methods.items():
                live = self.tool.methods_of(suite, klass, self.tool.SUITES[suite]["python"])
                if not live:
                    self.skipTest(f"{klass}: the {suite} interpreter is absent here")
                self.assertEqual(sorted(live), sorted(expected),
                                 self._method_drift_message(suite, klass, live, expected))

    @staticmethod
    def _method_drift_message(suite: str, klass: str, live: list[str],
                              expected: set[str]) -> str:
        missing = sorted(set(live) - expected)
        stale = sorted(expected - set(live))
        module = klass.rsplit(".", 1)[0]
        return (f"{klass}: method list drifted from the table. "
                f"Missing rows: {', '.join(missing) or 'none'}. "
                f"Stale rows: {', '.join(stale) or 'none'}. "
                f"Regenerate with: python3 tools/ci-shards.py measure "
                f"--suite {suite} --only {module} --split-above 1 "
                f"--split-methods-above 1")

    def test_method_rows_replace_their_parent_class_in_the_pack(self):
        units = [unit for _ms, _t, unit in self.tool.units("autofactory")]
        methods = [unit for unit in units if len(unit.split(".")) >= 4]
        self.assertTrue(methods, "autofactory table has no method-split units; re-measure")
        parents = {unit.rsplit(".", 1)[0] for unit in methods}
        for parent in parents:
            self.assertNotIn(parent, units,
                             f"{parent}: class row and method rows are both packed")

    def test_split_class_methods_stay_contiguous_in_one_shard(self):
        picked = [
            "tests.a.C.test_two",
            "tests.a.Other.test_x",
            "tests.a.C.test_one",
            "tests.a",
            "tests.a.B",
        ]
        self.assertEqual(
            self.tool.group_methods(picked),
            [
                "tests.a.C.test_two",
                "tests.a.C.test_one",
                "tests.a.Other.test_x",
                "tests.a",
                "tests.a.B",
            ],
        )

    def test_units_pack_method_rows_without_the_parent_class(self):
        table = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False)
        table.write("# machine fixture\n# measured 2026-12-09\n# python 3\n")
        table.write("# suite repo\nms\ttests\tkind\tunit\n")
        table.write("100\t3\tmodule\ttests.synthetic\n")
        table.write("90\t3\tclass\ttests.synthetic.C\n")
        table.write("40\t1\tmethod\ttests.synthetic.C.test_two\n")
        table.write("30\t1\tmethod\ttests.synthetic.C.test_one\n")
        table.write("20\t1\tmethod\ttests.synthetic.C.test_three\n")
        table.close()
        saved_table, saved_tracked = self.tool.TABLE, self.tool.tracked_modules
        self.tool.TABLE = Path(table.name)
        self.tool.tracked_modules = lambda suite: ["tests.synthetic"]
        try:
            units = self.tool.units("repo")
        finally:
            self.tool.TABLE = saved_table
            self.tool.tracked_modules = saved_tracked
            Path(table.name).unlink()
        self.assertEqual(
            [unit for _ms, _t, unit in units],
            [
                "tests.synthetic.C.test_two",
                "tests.synthetic.C.test_one",
                "tests.synthetic.C.test_three",
            ],
        )
        self.assertNotIn("tests.synthetic.C", [unit for _ms, _t, unit in units])
        groups = self.tool.pack(units, 2)
        self.assertTrue(all(groups))
        self.assertEqual(sorted(unit for group in groups for unit in group),
                         sorted(unit for _ms, _t, unit in units))

    def test_excluded_classes_stay_whole_in_the_autofactory_table(self):
        excluded = self.tool.SUITES["autofactory"].get("method_split_exclude", frozenset())
        self.assertIn("tests.test_webdjango.WebdjangoBoardTests", excluded)
        rows = table_rows("autofactory")
        classes = {unit for _ms, _t, kind, unit in rows if kind == "class"}
        method_parents = {unit.rsplit(".", 1)[0]
                          for _ms, _t, kind, unit in rows if kind == "method"}
        units = [unit for _ms, _t, unit in self.tool.units("autofactory")]
        for klass in excluded:
            self.assertIn(klass, classes, f"{klass}: excluded class has no class row")
            self.assertNotIn(klass, method_parents,
                             f"{klass}: excluded class still has method rows")
            self.assertIn(klass, units, f"{klass}: excluded class is not packed whole")
            self.assertFalse([unit for unit in units if unit.startswith(f"{klass}.")],
                             f"{klass}: an excluded class method is packed")

    def test_units_keep_an_excluded_class_whole_despite_method_rows(self):
        table = tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False)
        table.write("# machine fixture\n# measured 2026-12-09\n# python 3\n")
        table.write("# suite repo\nms\ttests\tkind\tunit\n")
        table.write("100\t3\tmodule\ttests.synthetic\n")
        table.write("90\t3\tclass\ttests.synthetic.C\n")
        table.write("40\t1\tmethod\ttests.synthetic.C.test_two\n")
        table.write("30\t1\tmethod\ttests.synthetic.C.test_one\n")
        table.write("20\t1\tmethod\ttests.synthetic.C.test_three\n")
        table.close()
        saved_table, saved_tracked = self.tool.TABLE, self.tool.tracked_modules
        saved_excluded = self.tool.SUITES["repo"].get("method_split_exclude")
        self.tool.TABLE = Path(table.name)
        self.tool.tracked_modules = lambda suite: ["tests.synthetic"]
        self.tool.SUITES["repo"]["method_split_exclude"] = frozenset({"tests.synthetic.C"})
        try:
            units = self.tool.units("repo")
        finally:
            self.tool.TABLE = saved_table
            self.tool.tracked_modules = saved_tracked
            if saved_excluded is None:
                self.tool.SUITES["repo"].pop("method_split_exclude", None)
            else:
                self.tool.SUITES["repo"]["method_split_exclude"] = saved_excluded
            Path(table.name).unlink()
        self.assertEqual(units, [(90, 3, "tests.synthetic.C")])

    def test_method_timing_excludes_process_and_setupclass_baseline(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "fixture.py").write_text(
                "import time, unittest\n"
                "\n"
                "class BaselineTests(unittest.TestCase):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        time.sleep(0.30)\n"
                "\n"
                "    def test_a(self):\n"
                "        time.sleep(0.01)\n"
                "\n"
                "    def test_b(self):\n"
                "        time.sleep(0.01)\n",
                encoding="utf-8",
            )
            saved_cwd = self.tool.SUITES["repo"]["cwd"]
            self.tool.SUITES["repo"]["cwd"] = Path(td)
            try:
                wall_ms, tests, rc, rows = self.tool.class_method_times(
                    "repo", "fixture.BaselineTests", Path(sys.executable))
            finally:
                self.tool.SUITES["repo"]["cwd"] = saved_cwd
        self.assertEqual(rc, 0)
        self.assertEqual(tests, 2)
        self.assertEqual([unit for _ms, _t, unit in rows],
                         ["fixture.BaselineTests.test_a",
                          "fixture.BaselineTests.test_b"])
        self.assertGreaterEqual(wall_ms, 250, "setUpClass baseline was not in wall time")
        for ms, _tests, unit in rows:
            self.assertLess(ms, 200,
                            f"{unit}: method row appears to include process/setUpClass "
                            f"baseline ({ms} ms)")
        self.assertLess(sum(ms for ms, _t, _u in rows), 150,
                        "method rows sum to the baseline instead of test cost")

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
                self.assertRegex(unit, r"^tests\.\w+(\.\w+){0,2}$")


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

    def test_a_method_row_without_a_class_row_is_caught(self):
        rows = [row for row in table_rows("autofactory")]
        victim = next((row for row in rows if row[2] == "method"), None)
        self.assertIsNotNone(victim, "autofactory table has no method row to mutate")
        parent = victim[3].rsplit(".", 1)[0]
        broken = [row for row in rows if not (row[2] == "class" and row[3] == parent)]
        findings = method_row_findings(broken, set(self.tool.tracked_modules("autofactory")))
        self.assertTrue(any(victim[3] in finding for finding in findings), findings)

    def test_a_method_row_for_an_excluded_class_is_caught(self):
        excluded = self.tool.SUITES["autofactory"]["method_split_exclude"]
        klass = next(iter(excluded))
        victim = f"{klass}.test_synthetic_method"
        rows = [row for row in table_rows("autofactory")]
        broken = [*rows, (1, 1, "method", victim)]
        findings = method_row_findings(
            broken, set(self.tool.tracked_modules("autofactory")), excluded)
        self.assertTrue(
            any(victim in finding and "excluded" in finding for finding in findings),
            findings)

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
