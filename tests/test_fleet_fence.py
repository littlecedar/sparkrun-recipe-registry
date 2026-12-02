# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guards for tools/fleet-fence.py -- the operator's fence, and the refusals around it.

Run:
    uv run python -B -m unittest tests.test_fleet_fence -v

Stdlib only, no network, no cluster.  The ledger is the campaign's own shape
(`campaign/sparkrun_campaign/leases.py`), written into a temp dir; the checkout's real window
lock and campaign env are patched away so a live window on this clone cannot colour a case.

What is pinned:

* a fence is one permanent record (`hosts`, `workload`, `reason`, `fenced_by`, `fenced_at`,
  `expiry: null`), idempotent on a repeat, and updated in place -- keeping `fenced_at` -- when the
  same host set is re-fenced for something else;
* `release` removes only the record whose host set is *exactly* the named set, appends the
  campaign's `fence_log` entry, and says what state each released node is now in; a subset of a
  multi-host fence refuses (the negative control for a node being unfenced as a side effect);
* a `production` workload refuses `release` without `--force`, file untouched;
* `check` is 3 for a fenced node, 0 for a free one, 2 when the ledger cannot be proven readable;
* unknown nodes, a missing ledger and a malformed ledger refuse (2) and change no byte;
* `leases`, `fence_log`, `version` and unknown keys round-trip exactly, and an expired lease is
  never pruned by this tool;
* `list` reads the ledger, the window lock and the fleet file, one row per node with the state a
  scheduler sees;
* the first edit of the day leaves a `.bak-YYYYMMDD` copy of the pre-edit document.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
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
        self.ledger = self.dir / "fleet-leases.json"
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

    # --- helpers -------------------------------------------------------------------------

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

    # --- fence ---------------------------------------------------------------------------

    def test_fence_writes_one_permanent_record(self):
        rc, out, err = self.tool("fence", "node-a", "--for", "tp4-eval", "--reason", "owner window")
        self.assertEqual(rc, 0, err)
        record = self.doc()["fenced"][0]
        self.assertEqual(record["hosts"], ["node-a"])
        self.assertEqual(record["workload"], "tp4-eval")
        self.assertEqual(record["reason"], "owner window")
        self.assertEqual(record["fenced_by"], "tester")
        self.assertIsNone(record["expiry"])
        self.assertRegex(record["fenced_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertIn("fenced node-a", out)

    def test_fence_is_idempotent(self):
        self.assertEqual(self.tool("fence", "node-a", "--for", "x", "--reason", "y")[0], 0)
        first = self.raw()
        rc, out, _ = self.tool("fence", "node-a", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 0)
        self.assertEqual(self.raw(), first)
        self.assertEqual(len(self.doc()["fenced"]), 1)
        self.assertIn("already fenced", out)

    def test_fence_updates_the_matching_record_and_keeps_its_since(self):
        self.tool("fence", "node-a", "--for", "x", "--reason", "y")
        at = self.doc()["fenced"][0]["fenced_at"]
        rc, _, err = self.tool("fence", "node-a", "--for", "z", "--reason", "w")
        self.assertEqual(rc, 0, err)
        doc = self.doc()
        self.assertEqual(len(doc["fenced"]), 1)
        self.assertEqual(doc["fenced"][0]["workload"], "z")
        self.assertEqual(doc["fenced"][0]["reason"], "w")
        self.assertEqual(doc["fenced"][0]["fenced_at"], at)

    def test_fence_refuses_an_unknown_node(self):
        """Negative control: nothing is written for a host no fleet source names."""
        before = self.raw()
        rc, _, err = self.tool("fence", "node-z", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 2)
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
        self.assertEqual(self.doc()["fenced"][0]["hosts"], ["node-c"])

    # --- release -------------------------------------------------------------------------

    def test_release_removes_exactly_that_fence_and_logs_it(self):
        self.tool("fence", "node-a", "node-b", "--for", "eval", "--reason", "why")
        self.tool("fence", "node-c", "--for", "other", "--reason", "why2", "--nodes", "node-c")
        rc, out, err = self.tool("release", "node-a", "node-b", "--reason", "done")
        self.assertEqual(rc, 0, err)
        doc = self.doc()
        self.assertEqual([fence["hosts"] for fence in doc["fenced"]], [["node-c"]])
        entry = doc["fence_log"][0]
        self.assertEqual(entry["actor"], "tester")
        self.assertEqual(entry["reason"], "done")
        self.assertEqual(entry["hosts"], ["node-a", "node-b"])
        self.assertEqual(entry["removed"]["workload"], "eval")
        self.assertIn("released node-a,node-b", out)
        self.assertIn("node-a: free", out)

    def test_release_refuses_a_subset_of_a_multi_host_fence(self):
        """Negative control: naming one rank must not open a fence another session declared."""
        self.tool("fence", "node-a", "node-b", "--for", "eval", "--reason", "why")
        before = self.raw()
        rc, _, err = self.tool("release", "node-a")
        self.assertEqual(rc, 2)
        self.assertEqual(self.raw(), before)
        self.assertIn("no fence covers exactly node-a", err)

    def test_release_refuses_a_production_fence_without_force(self):
        self.tool("fence", "node-a", "--for", "production Aneda serve", "--reason", "serve online")
        before = self.raw()
        rc, _, err = self.tool("release", "node-a")
        self.assertEqual(rc, 2)
        self.assertEqual(self.raw(), before)
        self.assertIn("production", err)
        self.assertIn("--force", err)
        rc, _, err = self.tool("release", "node-a", "--force")
        self.assertEqual(rc, 0, err)
        doc = self.doc()
        self.assertEqual(doc["fenced"], [])
        self.assertEqual(doc["fence_log"][0]["removed"]["workload"], "production Aneda serve")

    def test_release_says_what_still_holds_the_node(self):
        self.tool("fence", "node-a", "--for", "eval", "--reason", "why")
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-a\nwindow=open\nreason=drain\n", encoding="utf-8")
        original = src.WINDOW_LOCKS
        self.addCleanup(setattr, src, "WINDOW_LOCKS", original)
        src.WINDOW_LOCKS = (lock,)
        rc, out, _ = self.tool("release", "node-a")
        self.assertEqual(rc, 0)
        self.assertIn("node-a: window", out)

    # --- check ---------------------------------------------------------------------------

    def test_check_exits_3_only_when_a_named_node_is_fenced(self):
        self.assertEqual(self.tool("check", "node-a")[0], 0)
        self.tool("fence", "node-a", "--for", "x", "--reason", "y")
        self.assertEqual(self.tool("check", "node-b")[0], 0)
        rc, out, _ = self.tool("check", "node-b", "node-a")
        self.assertEqual(rc, 3)
        self.assertIn("fenced node-a", out)
        self.tool("release", "node-a")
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

    def test_leases_and_unknown_keys_round_trip(self):
        now = time.time()
        seed = {
            "version": 1,
            "leases": [
                {"id": "live", "holder": "peer", "hosts": ["node-c"],
                 "issued_at": now - 60, "expires_at": now + 600},
                {"id": "expired", "holder": "gone", "hosts": ["node-d"],
                 "issued_at": now - 900, "expires_at": now - 300},
            ],
            "fenced": [],
            "fence_log": [{"actor": "peer", "removed_at": "2026-11-01T00:00:00Z", "reason": "old",
                           "hosts": ["node-e"], "removed": {"hosts": ["node-e"]}}],
            "custom": {"keep": [1, 2], "nested": {"a": None}},
        }
        self.write(seed)
        before = self.doc()
        self.assertEqual(self.tool("fence", "node-a", "--for", "x", "--reason", "y")[0], 0)
        after = self.doc()
        self.assertEqual(json.dumps({k: v for k, v in after.items() if k != "fenced"},
                                    sort_keys=True),
                         json.dumps({k: v for k, v in before.items() if k != "fenced"},
                                    sort_keys=True))
        self.assertEqual(self.tool("release", "node-a")[0], 0)
        final = self.doc()
        for key in ("version", "leases", "custom"):
            self.assertEqual(final[key], before[key], key)
        self.assertEqual(final["fence_log"][:1], before["fence_log"])
        self.assertEqual(final["fence_log"][1]["removed"]["hosts"], ["node-a"])

    def test_the_first_edit_of_the_day_keeps_a_backup(self):
        seed = self.raw()
        self.assertEqual(self.tool("fence", "node-a", "--for", "x", "--reason", "y")[0], 0)
        backup = self.ledger.with_name(
            self.ledger.name + ".bak-" + datetime.now().strftime("%Y%m%d"))
        self.assertTrue(backup.exists())
        self.assertEqual(backup.read_bytes(), seed)
        self.assertEqual(self.tool("fence", "node-a", "--for", "z", "--reason", "w")[0], 0)
        self.assertEqual(backup.read_bytes(), seed)
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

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
