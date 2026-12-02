# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guards for tools/fleet-fence.py -- the operator's fence, and the refusals around it.

Run:
    uv run python -B -m unittest tests.test_fleet_fence -v

Stdlib only, no network, no cluster.  The tool reads the campaign's own ledger shape
(`campaign/sparkrun_campaign/leases.py`) from a temp checkout; `fence` and `release` hand every
write to `campaign/bin/campaign lease --fence/--unfence`, and the subprocess is stubbed here so
these cases pin the exact argv and prove the tool never writes the ledger itself.  The campaign
suite pins what those writes do.

What is pinned:

* `fence` refuses an unknown node, a missing workload/reason and an unreadable ledger before any
  write is attempted, then runs exactly `campaign lease --fence <nodes> --for ... --reason ...
  --holder ... --repo-root <checkout>`;
* `release` refuses a subset of a multi-host fence and a `production` fence without `--force`,
  then runs exactly `campaign lease --unfence <hosts> --holder ... --reason ... --repo-root ...
  [--force]`;
* the tool itself changes no byte of the ledger on any write path (the campaign does), and a
  ledger that is not a checkout's `.local/fleet-leases.json` is refused;
* the campaign's exit code is returned unchanged;
* `check` is 3 for a fenced node, 0 for a free one, 2 when the ledger cannot be proven readable;
* a missing or malformed ledger refuses (2) and changes no byte;
* `list` reads the ledger, the window lock and the fleet file, one row per node with the state a
  scheduler sees.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "fleet-fence.py"


def _load():
    spec = importlib.util.spec_from_file_location("fleet_fence", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["fleet_fence"] = module  # dash-named tool convention
    spec.loader.exec_module(module)
    return module


src = _load()

SEED = {"version": 1, "leases": [], "fenced": [], "fence_log": [], "custom": {"keep": [1, 2]}}


class Fence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.repo = self.dir / "repo"
        self.ledger = self.repo / ".local" / "fleet-leases.json"
        self.ledger.parent.mkdir(parents=True)
        self.fleet = self.dir / "fleet.yaml"
        self.fleet.write_text("research:\n  - node-a\n  - node-b\n", encoding="utf-8")
        self.write(SEED)
        # The checkout's own window lock and campaign env would otherwise name real hosts.
        for name, value in (("WINDOW_LOCKS", ()), ("CAMPAIGN_ENV", self.dir / "absent.env")):
            original = getattr(src, name)
            self.addCleanup(setattr, src, name, original)
            setattr(src, name, value)
        env = mock.patch.dict(os.environ, {"CAMPAIGN_HOSTS": ""})
        env.start()
        self.addCleanup(env.stop)
        # Every write is the campaign's; stub it and keep the argv each command built.
        self.calls: list[list[str]] = []
        self.rc = 0
        patcher = mock.patch.object(src.subprocess, "run", self._campaign)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- helpers -------------------------------------------------------------------------

    def _campaign(self, argv, **_kwargs):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.rc)

    def write(self, data: dict) -> None:
        self.ledger.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    def doc(self) -> dict:
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def raw(self) -> bytes:
        return self.ledger.read_bytes()

    def tool(self, *argv: str):
        args = list(argv) + ["--ledger", str(self.ledger), "--fleet", str(self.fleet),
                             "--by", "tester"]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = src.main(args)
        return rc, out.getvalue(), err.getvalue()

    def expected(self, *argv: str) -> list[str]:
        return [str(src.CAMPAIGN), "lease", *argv, "--repo-root", str(self.repo)]

    # --- fence ---------------------------------------------------------------------------

    def test_fence_delegates_one_write_and_keeps_the_ledger_untouched(self):
        before = self.raw()
        rc, _, err = self.tool("fence", "node-a", "node-b", "--for", "tp4-eval",
                               "--reason", "owner window")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.calls, [self.expected(
            "--fence", "node-a", "node-b", "--for", "tp4-eval", "--reason", "owner window",
            "--holder", "tester")])
        self.assertEqual(self.raw(), before, "the tool never writes the ledger itself")

    def test_fence_refuses_an_unknown_node_before_any_write(self):
        """Negative control: nothing is attempted for a host no fleet source names."""
        before = self.raw()
        rc, _, err = self.tool("fence", "node-z", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.raw(), before)
        self.assertIn("node-z", err)
        self.assertIn("known:", err)

    def test_fence_accepts_a_host_only_the_window_lock_names(self):
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-c\nwindow=open\n", encoding="utf-8")
        original = src.WINDOW_LOCKS
        self.addCleanup(setattr, src, "WINDOW_LOCKS", original)
        src.WINDOW_LOCKS = (lock,)
        rc, _, err = self.tool("fence", "node-c", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.calls, [self.expected(
            "--fence", "node-c", "--for", "x", "--reason", "y", "--holder", "tester")])

    def test_a_write_ledger_outside_a_checkout_is_refused(self):
        """Negative control: the preflight and the campaign's write must name the same file."""
        other = self.dir / "elsewhere.json"
        other.write_text(json.dumps(SEED), encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = src.main(["fence", "node-a", "--for", "x", "--reason", "y",
                           "--ledger", str(other), "--fleet", str(self.fleet), "--by", "tester"])
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])
        self.assertIn("not a checkout's", err.getvalue())

    # --- release -------------------------------------------------------------------------

    def test_release_delegates_the_exact_host_set(self):
        self.write({**SEED, "fenced": [
            {"hosts": ["node-a", "node-b"], "workload": "eval", "reason": "why",
             "fenced_by": "tester", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
            {"hosts": ["node-c"], "workload": "other", "reason": "why2",
             "fenced_by": "tester", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
        ]})
        rc, out, err = self.tool("release", "node-a", "node-b", "--reason", "done")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.calls, [self.expected(
            "--unfence", "node-a,node-b", "--holder", "tester", "--reason", "done")])
        self.assertIn("released node-a,node-b", out)

    def test_release_refuses_a_subset_of_a_multi_host_fence(self):
        """Negative control: naming one rank must not open a fence another session declared."""
        self.write({**SEED, "fenced": [
            {"hosts": ["node-a", "node-b"], "workload": "eval", "reason": "why",
             "fenced_by": "tester", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
        ]})
        before = self.raw()
        rc, _, err = self.tool("release", "node-a")
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.raw(), before)
        self.assertIn("no fence covers exactly node-a", err)

    def test_release_names_when_nothing_is_fenced(self):
        rc, _, err = self.tool("release", "node-a")
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])
        self.assertIn("nothing is fenced", err)

    def test_release_refuses_a_production_fence_without_force(self):
        self.write({**SEED, "fenced": [
            {"hosts": ["node-a"], "workload": "production Aneda serve", "reason": "serve online",
             "fenced_by": "operator", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
        ]})
        before = self.raw()
        rc, _, err = self.tool("release", "node-a")
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.raw(), before)
        self.assertIn("production", err)
        self.assertIn("--force", err)

    def test_release_passes_force_through(self):
        self.write({**SEED, "fenced": [
            {"hosts": ["node-a"], "workload": "production Aneda serve", "reason": "serve online",
             "fenced_by": "operator", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
        ]})
        rc, _, err = self.tool("release", "node-a", "--force")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.calls, [self.expected(
            "--unfence", "node-a", "--holder", "tester",
            "--reason", "released via tools/fleet-fence.py", "--force")])

    def test_release_reports_each_node_state_after_the_campaign_write(self):
        self.write({**SEED, "fenced": [
            {"hosts": ["node-a"], "workload": "eval", "reason": "why",
             "fenced_by": "tester", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
        ]})
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-a\nwindow=open\nreason=drain\n",
                        encoding="utf-8")
        original = src.WINDOW_LOCKS
        self.addCleanup(setattr, src, "WINDOW_LOCKS", original)
        src.WINDOW_LOCKS = (lock,)

        def campaign(argv):
            data = self.doc()
            data["fenced"] = []
            self.write(data)
            return subprocess.CompletedProcess(argv, 0)

        with mock.patch.object(src.subprocess, "run", campaign):
            rc, out, _ = self.tool("release", "node-a")
        self.assertEqual(rc, 0)
        self.assertIn("node-a: window", out)

    def test_the_campaign_exit_code_is_returned_unchanged(self):
        self.rc = 3
        rc, _, _ = self.tool("fence", "node-a", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 3)

    # --- check ---------------------------------------------------------------------------

    def test_check_exits_3_only_when_a_named_node_is_fenced(self):
        self.assertEqual(self.tool("check", "node-a")[0], 0)
        self.write({**SEED, "fenced": [
            {"hosts": ["node-a"], "workload": "eval", "reason": "why",
             "fenced_by": "tester", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
        ]})
        self.assertEqual(self.tool("check", "node-b")[0], 0)
        rc, out, _ = self.tool("check", "node-b", "node-a")
        self.assertEqual(rc, 3)
        self.assertIn("fenced node-a", out)
        self.write(SEED)
        self.assertEqual(self.tool("check", "node-a")[0], 0)

    def test_check_fails_closed_on_a_malformed_ledger(self):
        self.ledger.write_text("[]", encoding="utf-8")
        rc, _, err = self.tool("check", "node-a")
        self.assertEqual(rc, 2)
        self.assertIn("not a lease ledger", err)

    # --- the file itself -----------------------------------------------------------------

    def test_a_missing_ledger_is_a_refusal_not_an_empty_fleet(self):
        self.ledger.unlink()
        for argv in (("fence", "node-a", "--for", "x", "--reason", "y"),
                     ("release", "node-a"), ("list",), ("check", "node-a")):
            rc, _, err = self.tool(*argv)
            self.assertEqual(rc, 2, argv)
            self.assertIn("no lease ledger", err)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.ledger.exists())

    def test_a_malformed_ledger_refuses_every_command_and_changes_nothing(self):
        for text in ("{not json", '{"leases": {}}', '{"leases": [], "fenced": {}}'):
            self.ledger.write_text(text, encoding="utf-8")
            before = self.raw()
            for argv in (("fence", "node-a", "--for", "x", "--reason", "y"),
                         ("release", "node-a"), ("list",), ("check", "node-a")):
                rc, _, _ = self.tool(*argv)
                self.assertEqual(rc, 2, (text, argv))
                self.assertEqual(self.raw(), before, (text, argv))
        self.assertEqual(self.calls, [])

    # --- list ----------------------------------------------------------------------------

    def test_list_reports_each_state_from_the_files_the_schedulers_read(self):
        now = time.time()
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-d\nwindow-end=2099-01-01T00:00:00Z\n"
                        "declared_at=2026-12-02T00:00:00Z\nreason=drain\n", encoding="utf-8")
        original = src.WINDOW_LOCKS
        self.addCleanup(setattr, src, "WINDOW_LOCKS", original)
        src.WINDOW_LOCKS = (lock,)
        self.write({
            "version": 1,
            "leases": [{"id": "live", "holder": "peer", "hosts": ["node-c"],
                        "issued_at": now - 60, "expires_at": now + 600}],
            "fenced": [
                {"hosts": ["node-a"], "workload": "eval", "reason": "why",
                 "fenced_by": "tester", "fenced_at": "2026-12-02T00:00:00Z", "expiry": None},
                {"hosts": ["node-b"], "workload": "production Aneda serve", "reason": "serve",
                 "fenced_by": "operator", "fenced_at": "2026-12-01T00:00:00Z", "expiry": None},
            ],
            "fence_log": [],
        })
        rc, out, err = self.tool("list", "--nodes", "node-e")
        self.assertEqual(rc, 0, err)
        rows = {line.split()[0]: line for line in out.splitlines()[1:]}
        self.assertEqual(set(rows), {"node-a", "node-b", "node-c", "node-d", "node-e"})
        self.assertIn("fenced", rows["node-a"])
        self.assertIn("tester", rows["node-a"])
        self.assertIn("production", rows["node-b"])
        self.assertIn("lease", rows["node-c"])
        self.assertIn("peer", rows["node-c"])
        self.assertIn("window", rows["node-d"])
        self.assertIn("drain", rows["node-d"])
        self.assertIn("free", rows["node-e"])


if __name__ == "__main__":
    unittest.main()
