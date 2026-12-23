#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Split the gate's suites into duration-balanced shards.

Why this exists.  The gate used to run the repo suite (274 s), the autofactory
suite (186 s), 150 recipe validates (146 s) and a per-file py_compile (89 s) on
every pull request.  Each suite is a bag of independent units (a test module, a
class for a module too slow to sit whole in one shard, or a method for a class
still too slow to sit in one shard), so the work can be spread across runners.
Splitting by count would leave one shard holding the 85 s module; the split here
is greedy longest-processing-time over measured durations, which is why
`tools/ci-shard-times.tsv` exists.

The table is a *weight*, never the roster.  The roster is the tracked tree
(`git ls-files`), so a test module added after the last measurement still runs
-- it gets the median weight and a printed warning.  A stale table can only
mis-balance, never drop a test.  `--measure` re-times every unit and rewrites
the table; the guard in `tests/test_ci_shards.py` fails when a tracked module is
missing from it.  A class-split module whose class is still above the method
threshold is timed per test method, and `units()` packs those methods instead of
the monolithic class.  Classes with shared mutable class/fixture state (listed in
a suite's `method_split_exclude`) are never method-split and stay whole.

Usage:
    python3 tools/ci-shards.py shard --suite repo --shard 1 --shards 8
    python3 tools/ci-shards.py shard --suite validate --shard 2 --shards 6
    python3 tools/ci-shards.py units --suite autofactory
    python3 tools/ci-shards.py measure --suite repo [--split-above 8000]
    python3 tools/ci-shards.py measure --suite autofactory --only tests.test_api

Exit: 0 ok, 2 the request cannot be honoured (empty shard, unknown suite).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TABLE = REPO / "tools" / "ci-shard-times.tsv"

#: suite -> (tracked root, import prefix, cwd, interpreter, split thresholds ms)
SUITES = {
    "repo": {
        "root": "tests",
        "prefix": "tests.",
        "cwd": REPO,
        "python": REPO / ".venv" / "bin" / "python",
        "split_above": 8000,
        "method_split_above": 0,
    },
    "autofactory": {
        "root": "autofactory/tests",
        "prefix": "tests.",
        "cwd": REPO / "autofactory",
        "python": REPO / "autofactory" / ".venv" / "bin" / "python",
        # Class-split above 8 s, then method-split above 8 s: a single class like
        # DeployScriptTests/APIServerTests/WebdjangoBoardTests is otherwise one 20-70 s
        # unit that no shard count can balance across the 8-shard matrix.
        "split_above": 8000,
        "method_split_above": 8000,
        # Inherently order/state-coupled classes stay whole as their class unit.
        # WebdjangoBoardTests shares one setUpClass Django database/board state, so
        # methods packed into different shards (or reordered) fail in real CI.
        "method_split_exclude": frozenset({
            "tests.test_webdjango.WebdjangoBoardTests",
        }),
        # gate.yml runs the Django checks on shard 2; measured 12.0 s wall on CI run
        # 51241955509 (shard 2). Seed the pack with that cost so shard 2 gets slightly
        # fewer test units and all eight effective shards balance.
        "shard_overhead_ms": {2: 12000},
    },
}

#: The tracked conflict-copy fixture is deliberately inert: discover rejects a
#: dashed module name, and naming it explicitly yields a _FailedTest.  It holds
#: no tests, so it is not a unit.
INERT = "sync-conflict"

#: Modules the workflow's always-on `guards` job runs on every event.  They are
#: repo-wide facts (counts, addresses, conflict copies), so they must not wait for
#: a path filter and must not be duplicated in a shard.  The guard test checks
#: that the workflow names every one of them.
GUARDED = (
    "tests.test_doc_hygiene",
    "tests.test_tracked_address_hygiene",
    "tests.test_no_sync_conflict_copies",
)

#: Prints the class ids of one test module, one per line, deduplicated.
LIST_CLASSES = """
import sys, unittest
def walk(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            ids = [t.id() for t in item]
            if ids:
                print(ids[0].rsplit(".", 1)[0])
        else:
            print(item.id().rsplit(".", 1)[0])
walk(unittest.TestLoader().loadTestsFromName(sys.argv[1]))
"""

#: Prints the test method ids of one class, one per line, deduplicated.
LIST_METHODS = """
import sys, unittest
def walk(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            walk(item)
        else:
            print(item.id())
walk(unittest.TestLoader().loadTestsFromName(sys.argv[1]))
"""

#: Runs one test class in one process and reports each method's own elapsed time.
#: Timers wrap startTest/stopTest, so interpreter startup, module import and
#: setUpClass are paid once by the class row instead of being charged to every
#: method.
TIMING_MARKER = "@@CI_SHARDS_METHOD_TIMING@@"
TIME_CLASS = """
import json, sys, time, unittest

MARKER = %r

class TimedResult(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.rows = []
        self._starts = {}

    def startTest(self, test):
        super().startTest(test)
        self._starts[test.id()] = time.perf_counter()

    def stopTest(self, test):
        started = self._starts.pop(test.id(), None)
        super().stopTest(test)
        if started is not None:
            ms = max(1, int(round((time.perf_counter() - started) * 1000)))
            self.rows.append({"id": test.id(), "ms": ms})

suite = unittest.TestLoader().loadTestsFromName(sys.argv[1])
result = TimedResult()
suite.run(result)
print(MARKER + json.dumps({"tests": result.testsRun, "rows": result.rows}))
sys.exit(0 if result.wasSuccessful() else 1)
""" % TIMING_MARKER


def git(*args: str) -> list[str]:
    out = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit(f"ci-shards: git {' '.join(args)} failed: {out.stderr.strip()}")
    return [line for line in out.stdout.splitlines() if line]


def tracked_modules(suite: str) -> list[str]:
    """Importable test module ids in the tracked tree, sorted."""
    spec = SUITES[suite]
    files = git("ls-files", f"{spec['root']}/test_*.py")
    ids = []
    for path in files:
        name = Path(path).stem
        if INERT in name or "-" in name:
            continue  # dashed names are not importable (the tracked fixture)
        ids.append(spec["prefix"] + name)
    if not ids:
        sys.exit(f"ci-shards: no tracked test modules under {spec['root']}")
    return sorted(ids)


def load_table() -> tuple[dict[str, list[tuple[int, int, str, str]]], list[str]]:
    """(suite -> [(ms, tests, kind, unit)]), plus the header lines as written."""
    rows: dict[str, list[tuple[int, int, str, str]]] = {}
    header: list[str] = []
    if not TABLE.is_file():
        return rows, header
    suite = None
    for line in TABLE.read_text(encoding="utf-8").splitlines():
        if line.startswith("# suite"):
            suite = line.split()[-1]
            rows.setdefault(suite, [])
            continue
        if line.startswith("#") or not line.strip():
            header.append(line)
            continue
        if line.startswith("ms\t"):
            continue  # the column header
        if suite is None:
            sys.exit("ci-shards: table row before any `# suite` line")
        ms, tests, kind, unit = line.split("\t")
        rows[suite].append((int(ms), int(tests), kind, unit))
    return rows, header


def units(suite: str) -> list[tuple[int, int, str]]:
    """(ms, tests, unit id) the packer balances, roster taken from the tree."""
    rows, _ = load_table()
    by_unit = {unit: (ms, tests, kind) for ms, tests, kind, unit in rows.get(suite, [])}
    classes: dict[str, list[tuple[int, int, str]]] = {}
    methods: dict[str, list[tuple[int, int, str]]] = {}
    for ms, tests, kind, unit in rows.get(suite, []):
        if kind == "class":
            module = unit.rsplit(".", 1)[0]
            classes.setdefault(module, []).append((ms, tests, unit))
        elif kind == "method":
            klass = unit.rsplit(".", 1)[0]
            methods.setdefault(klass, []).append((ms, tests, unit))
    measured = [ms for ms, _t, _k, _u in rows.get(suite, []) if _k == "module"]
    median = int(statistics.median(measured)) if measured else 1000
    excluded = SUITES[suite].get("method_split_exclude", frozenset())
    out: list[tuple[int, int, str]] = []
    for module in tracked_modules(suite):
        if module in GUARDED:
            continue
        if module in classes:
            for ms, tests, klass in classes[module]:
                if klass in methods and klass not in excluded:
                    out.extend(methods[klass])
                else:
                    out.append((ms, tests, klass))
            continue
        if module in by_unit:
            ms, tests, _kind = by_unit[module]
            out.append((ms, tests, module))
        else:
            print(f"ci-shards: warning: {module} is not in {TABLE.name}; "
                  f"using the median {median} ms", file=sys.stderr)
            out.append((median, 1, module))
    return out


def pack(us: list[tuple[int, int, str]], shards: int,
         overhead: dict[int, int] | None = None) -> list[list[str]]:
    """Greedy LPT: heaviest unit first onto the least-loaded shard."""
    loads = [0] * shards
    for index, ms in (overhead or {}).items():
        if 1 <= index <= shards:
            loads[index - 1] += ms
    groups: list[list[str]] = [[] for _ in range(shards)]
    for ms, _tests, unit in sorted(us, reverse=True):
        k = loads.index(min(loads))
        groups[k].append(unit)
        loads[k] += ms
    return groups


def group_methods(picked: list[str]) -> list[str]:
    """Keep a split class's methods adjacent so unittest runs setUpClass once."""
    order: list[str] = []
    buckets: dict[str, list[str]] = {}
    for unit in picked:
        key = unit.rsplit(".", 1)[0] if len(unit.split(".")) >= 4 else unit
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(unit)
    return [unit for key in order for unit in buckets[key]]


def validate_files() -> list[str]:
    """`recipes/<lane>/<file>.yaml` only -- the set the gate's shell glob used.

    A git pathspec's `*` matches `/`, so `git ls-files 'recipes/*/*.yaml'` also returns
    a mod's deploy config at depth 6 (`recipes/explore/mods/.../deploy/haru.yaml`),
    which is not a recipe and fails `sparkrun recipe validate`. Measured on merge-group
    run 48464237905: validate shard 3 died on exactly that file.
    """
    files = [f for f in git("ls-files", "recipes/*.yaml") if f.count("/") == 2]
    if not files:
        sys.exit("ci-shards: no recipes/<lane>/<file>.yaml tracked")
    return sorted(files)


def shard(suite: str, k: int, n: int) -> list[str]:
    if n < 1 or not 1 <= k <= n:
        sys.exit(f"ci-shards: shard {k} of {n} is not a shard")
    if suite == "validate":
        groups = [validate_files()[i::n] for i in range(n)]
        print(f"ci-shards: validate {k}/{n}: {len(groups[k-1])} recipes", file=sys.stderr)
        return groups[k - 1]
    us = units(suite)
    overhead = SUITES[suite].get("shard_overhead_ms", {})
    groups = pack(us, n, overhead)
    picked = groups[k - 1]
    if not picked:
        sys.exit(f"ci-shards: shard {k}/{n} of {suite} is empty; ask for fewer shards")
    load = sum(ms for ms, _t, u in us if u in set(picked)) + overhead.get(k, 0)
    print(f"ci-shards: {suite} {k}/{n}: {len(picked)} units, "
          f"{load/1000:.1f} s measured", file=sys.stderr)
    return group_methods(picked)


def time_unit(suite: str, unit: str, python: Path) -> tuple[int, int, int]:
    """(ms, tests, rc) for one unit in its own process."""
    spec = SUITES[suite]
    start = time.monotonic()
    out = subprocess.run([str(python), "-B", "-m", "unittest", unit],
                         cwd=str(spec["cwd"]), capture_output=True, text=True)
    ms = int((time.monotonic() - start) * 1000)
    tests = 0
    for line in (out.stderr + out.stdout).splitlines():
        if line.startswith("Ran ") and " test" in line:
            tests = int(line.split()[1])
    return ms, tests, out.returncode


def classes_of(suite: str, module: str, python: Path) -> list[str]:
    if not Path(python).is_file():
        print(f"ci-shards: {python} is absent; cannot list the classes of {module}",
              file=sys.stderr)
        return []
    spec = SUITES[suite]
    out = subprocess.run([str(python), "-B", "-c", LIST_CLASSES, module],
                         cwd=str(spec["cwd"]), capture_output=True, text=True)
    if out.returncode != 0:
        print(f"ci-shards: warning: cannot list classes of {module}: "
              f"{out.stderr.strip().splitlines()[-1:] or ''}", file=sys.stderr)
        return []
    seen: list[str] = []
    for line in out.stdout.splitlines():
        if line and line not in seen:
            seen.append(line)
    return seen


def methods_of(suite: str, klass: str, python: Path) -> list[str]:
    if not Path(python).is_file():
        print(f"ci-shards: {python} is absent; cannot list the methods of {klass}",
              file=sys.stderr)
        return []
    spec = SUITES[suite]
    out = subprocess.run([str(python), "-B", "-c", LIST_METHODS, klass],
                         cwd=str(spec["cwd"]), capture_output=True, text=True)
    if out.returncode != 0:
        print(f"ci-shards: warning: cannot list methods of {klass}: "
              f"{out.stderr.strip().splitlines()[-1:] or ''}", file=sys.stderr)
        return []
    seen: list[str] = []
    for line in out.stdout.splitlines():
        if line and line not in seen:
            seen.append(line)
    return seen


def class_method_times(suite: str, klass: str, python: Path
                       ) -> tuple[int, int, int, list[tuple[int, int, str]]]:
    """(wall_ms, tests, rc, method rows) from one process running one class.

    The wall time is the class row weight (process + import + setUpClass + tests).
    Method rows carry only startTest..stopTest elapsed ms, so splitting a class
    into methods does not charge interpreter/import overhead per method.
    """
    spec = SUITES[suite]
    start = time.monotonic()
    out = subprocess.run([str(python), "-B", "-c", TIME_CLASS, klass],
                         cwd=str(spec["cwd"]), capture_output=True, text=True)
    wall_ms = int((time.monotonic() - start) * 1000)
    payload = None
    for line in out.stdout.splitlines():
        if line.startswith(TIMING_MARKER):
            payload = json.loads(line[len(TIMING_MARKER):])
    if payload is None:
        print(f"ci-shards: warning: no method timings from {klass}: "
              f"{out.stderr.strip().splitlines()[-1:] or ''}", file=sys.stderr)
        return wall_ms, 0, out.returncode, []
    rows = [(int(row["ms"]), 1, row["id"]) for row in payload.get("rows", [])]
    return wall_ms, int(payload.get("tests", 0)), out.returncode, rows


def python_version(python: Path) -> str:
    """The version string of the interpreter actually used for a measurement."""
    out = subprocess.run([str(python), "-c",
                          "import platform; print(platform.python_version())"],
                         capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else platform.python_version()


def measure(suite: str, split_above: int, method_split_above: int,
            only: list[str] | None = None) -> None:
    spec = SUITES[suite]
    python = spec["python"] if spec["python"].is_file() else Path(sys.executable)
    if python != spec["python"]:
        print(f"ci-shards: warning: {spec['python']} absent; measuring with {python}",
              file=sys.stderr)
    rows: list[tuple[int, int, str, str]] = []
    targets = only or tracked_modules(suite)
    unknown = [m for m in targets if m not in tracked_modules(suite)]
    if unknown:
        sys.exit(f"ci-shards: not a tracked {suite} module: {', '.join(unknown)}")
    for module in targets:
        ms, tests, rc = time_unit(suite, module, python)
        print(f"{ms:7d} ms {tests:5d} tests rc={rc} {module}", flush=True)
        if rc != 0:
            print(f"ci-shards: warning: {module} is red; its weight still counts",
                  file=sys.stderr)
        rows.append((ms, tests, "module", module))
        if split_above and ms > split_above:
            for klass in classes_of(suite, module, python):
                cms, ctests, crc, timed_rows = class_method_times(suite, klass, python)
                if ctests == 0:
                    continue
                print(f"{cms:7d} ms {ctests:5d} tests rc={crc} {klass}", flush=True)
                rows.append((cms, ctests, "class", klass))
                excluded = spec.get("method_split_exclude", frozenset())
                if (method_split_above and ctests > 1 and cms > method_split_above
                        and klass not in excluded):
                    for mms, mtests, method in timed_rows:
                        print(f"{mms:7d} ms {mtests:5d} tests rc={crc} {method}", flush=True)
                        rows.append((mms, mtests, "method", method))
    rows.sort(key=lambda row: row[3])
    # Rewrite only this suite's section; the other suite's measurement stands. With
    # `--only`, the untouched modules keep their rows (a rebase that adds one module
    # costs seconds instead of the whole suite); every old module/class/method row
    # under a re-measured module is replaced.
    existing, header = load_table()
    merged = dict(existing)
    if only:
        prefixes = tuple(f"{target}." for target in targets)
        kept = [row for row in merged.get(suite, [])
                if row[3] not in targets and not row[3].startswith(prefixes)]
        rows = sorted(kept + rows, key=lambda row: row[3])
    merged[suite] = rows
    versions: dict[str, str] = {}
    for line in header:
        if line.startswith("# python "):
            for part in line[len("# python "):].split(","):
                bits = part.strip().split(" ", 1)
                if len(bits) == 2:
                    versions[bits[0]] = bits[1]
    versions[suite] = python_version(python)
    python_line = "# python " + ", ".join(
        f"{name} {versions[name]}" for name in ("repo", "autofactory") if name in versions)
    notes = [line for line in header if line.startswith("# note")]
    if not notes:
        notes = ["# note one process per unit (method rows timed in their class process), "
                 "warm uv cache, measured durations"]
    stamp = [
        f"# machine {socket.gethostname()} ({platform.platform()})",
        f"# measured {time.strftime('%Y-%m-%d')}",
        python_line,
        *notes,
    ]
    lines = [f"# tools/ci-shard-times.tsv -- weights for tools/ci-shards.py; "
             f"regenerate with `measure`."]
    lines.extend(stamp)
    for name in ("repo", "autofactory"):
        if name not in merged:
            continue
        lines.append(f"# suite {name}")
        lines.append("ms\ttests\tkind\tunit")
        lines.extend(f"{ms}\t{tests}\t{kind}\t{unit}" for ms, tests, kind, unit in merged[name])
    TABLE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"ci-shards: wrote {TABLE.relative_to(REPO)} ({len(rows)} {suite} rows)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("shard", "units", "measure"):
        p = sub.add_parser(name)
        p.add_argument("--suite", required=True,
                       choices=("repo", "autofactory", "validate") if name == "shard"
                       else ("repo", "autofactory"))
        if name == "shard":
            p.add_argument("--shard", type=int, required=True)
            p.add_argument("--shards", type=int, required=True)
        if name == "measure":
            p.add_argument("--only", action="append", metavar="MODULE",
                           help="re-time just this module (repeatable); the rest of the "
                                "table stands")
            p.add_argument("--split-above", type=int, default=None,
                           help="ms above which a module is split by class "
                                "(default: the suite's own threshold)")
            p.add_argument("--split-methods-above", type=int, default=None,
                           help="ms above which a split class is timed per test method "
                                "(default: the suite's own threshold; 0 disables)")
    args = parser.parse_args()
    if args.cmd == "shard":
        for item in shard(args.suite, args.shard, args.shards):
            print(item)
    elif args.cmd == "units":
        for _ms, _tests, unit in units(args.suite):
            print(unit)
    else:
        measure(
            args.suite,
            args.split_above if args.split_above is not None
            else SUITES[args.suite]["split_above"],
            args.split_methods_above if args.split_methods_above is not None
            else SUITES[args.suite]["method_split_above"],
            args.only,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
