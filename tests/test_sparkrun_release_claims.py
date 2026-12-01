"""Guards for tools/sparkrun-release-claims.py — dead-claim release with a live-claim floor.

Run:
    uv run python -B -m unittest discover -s tests

Stdlib only, no network, no cluster.  The reconcile command is a stub that
records its argv and deletes the row itself, so the tool's verification step is
exercised rather than mocked away.

What is pinned:

* the pid-liveness classifier matches sparkrun's own identity (pid + boot id +
  start ticks): the current process is alive, a reaped child is dead, a used pid
  with the wrong start tick is dead, and an identity the tool cannot compare
  (no boot/created) is `unknown` and never reconciled;
* the filter reconciles exactly the dead owners, leaves a live claim alone
  (`test_live_claim_is_never_reconciled` is the negative control: the stub's
  argv log must not name the live owner and its row must still be there);
* `--dry-run` changes nothing; `--json` reports every claim with its state;
* `--task` exits 1, with the pid in the message, only when a live claim provably
  blocks it — a live `*` claim, or a live host claim on one of the job's hosts —
  and exits 0 for a live claim on an unrelated host;
* a store that cannot be read exits 2, and so does a reconcile that leaves the
  row behind.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "sparkrun-release-claims.py"


def _load():
    spec = importlib.util.spec_from_file_location("sparkrun_release_claims", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["sparkrun_release_claims"] = module  # dash-named tool convention
    spec.loader.exec_module(module)
    return module


src = _load()

STUB = """#!/usr/bin/env python3
import os, sqlite3, sys
argv = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(" ".join(argv) + "\\n")
if os.environ.get("STUB_LEAVE"):
    sys.exit(0)
owner = argv[-2]
db = sqlite3.connect(os.path.join(os.environ["STUB_ROOT"], "operations.sqlite3"))
db.execute("DELETE FROM reservations WHERE owner = ?", (owner,))
db.commit()
"""


class Store:
    """A reservations table in a temp config root, shaped like sparkrun's."""

    def __init__(self, root: Path):
        self.root = root
        (root).mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(root / "operations.sqlite3"))
        db.execute("CREATE TABLE IF NOT EXISTS reservations (owner TEXT, resource TEXT UNIQUE, process TEXT)")
        self.db = db

    def claim(self, owner: str, resource: str, identity, unique=True):
        process = json.dumps(identity) if isinstance(identity, dict) else identity
        if unique:
            self.db.execute("DELETE FROM reservations WHERE resource = ?", (resource,))
        self.db.execute("INSERT OR REPLACE INTO reservations VALUES (?,?,?)", (owner, resource, process))
        self.db.commit()
        return self

    def rows(self):
        return dict(self.db.execute("SELECT owner, resource FROM reservations").fetchall())

    def close(self):
        self.db.close()


def dead_identity():
    """A pid that ran and was reaped, with its real start tick recorded."""
    import subprocess

    proc = subprocess.Popen(
        [sys.executable, "-c", "print(open('/proc/self/stat').read().rsplit(')', 1)[1].split()[19])"],
        stdout=subprocess.PIPE,
        text=True,
    )
    created = proc.communicate()[0].strip()
    proc.wait()
    return {"pid": proc.pid, "boot": src.boot_id(), "created": created}


class ReleaseClaims(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "config"
        self.cache = self.tmp / "cache"
        self.store = Store(self.root)
        self.addCleanup(self.store.close)
        self.stub = self.tmp / "sparkrun-stub"
        self.stub.write_text(STUB)
        self.stub.chmod(0o755)
        self.log = self.tmp / "argv.log"
        self.env = mock.patch.dict(
            os.environ,
            {"STUB_LOG": str(self.log), "STUB_ROOT": str(self.root)},
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def run_tool(self, *argv, root=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = src.main(
                ["--root", str(root or self.root), "--cache-dir", str(self.cache), "--sparkrun", str(self.stub), *argv]
            )
        return code, out.getvalue(), err.getvalue()

    def recorded(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    # --- the classifier ---------------------------------------------------

    def test_current_process_is_alive(self):
        identity = src.live_identity(os.getpid())
        self.assertEqual(src.claim_state(identity), "alive")
        self.assertEqual(identity["pid"], os.getpid())

    def test_reaped_pid_is_dead(self):
        self.assertEqual(src.claim_state(dead_identity()), "dead")

    def test_reused_pid_is_dead(self):
        # The pid exists (ours), but the recorded start tick is not its own.
        identity = {**src.live_identity(os.getpid()), "created": "1"}
        self.assertEqual(src.claim_state(identity), "dead")

    def test_unreadable_identity_is_unknown(self):
        self.assertEqual(src.claim_state({"pid": os.getpid()}), "unknown")
        self.assertEqual(src.claim_state({"pid": os.getpid(), "created": "45566159"}), "unknown")
        self.assertEqual(src.claim_state(None), "unknown")
        self.assertEqual(src.claim_state("not json at all"), "unknown")

    def test_command_is_read_for_a_live_pid(self):
        self.assertIn("python", (src.command(os.getpid()) or "").lower())

    # --- the filter -------------------------------------------------------

    def test_releases_only_dead_owners(self):
        live = src.live_identity(os.getpid())
        self.store.claim("deadowner", "*", dead_identity())
        self.store.claim("liveowner", "host:192.0.2.35", live)
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(self.recorded(), ["daemon resources reconcile deadowner --acknowledge-effects"])
        self.assertEqual(self.store.rows(), {"liveowner": "host:192.0.2.35"})
        self.assertIn("released deadowner", out)

    def test_live_claim_is_never_reconciled(self):
        """Negative control: a live owner is untouchable even beside a dead one."""
        self.store.claim("deadowner", "*", dead_identity())
        self.store.claim("liveowner", "host:192.0.2.35", src.live_identity(os.getpid()))
        code, _, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertNotIn("liveowner", " ".join(self.recorded()))
        self.assertIn("liveowner", self.store.rows())

    def test_unknown_owner_is_left_alone(self):
        self.store.claim("unknownowner", "*", {"pid": 123})
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(self.recorded(), [])
        self.assertIn("unknownowner", self.store.rows())
        self.assertIn("unreadable", out)

    def test_unparseable_process_column_is_unknown(self):
        self.store.claim("garbled", "*", "{not json")
        code, _, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertEqual(self.recorded(), [])

    def test_empty_store_exits_zero(self):
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertIn("no execution claims", out)

    def test_missing_store_exits_zero(self):
        self.store.close()
        code, _, _ = self.run_tool()
        self.assertEqual(code, 0)

    def test_dry_run_changes_nothing(self):
        self.store.claim("deadowner", "*", dead_identity())
        code, out, _ = self.run_tool("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.recorded(), [])
        self.assertIn("deadowner", self.store.rows())
        self.assertIn("would reconcile deadowner", out)

    def test_json_reports_every_claim(self):
        self.store.claim("deadowner", "*", dead_identity())
        self.store.claim("liveowner", "host:192.0.2.35", src.live_identity(os.getpid()))
        code, out, _ = self.run_tool("--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual(report["released"], ["deadowner"])
        self.assertEqual({claim["owner"]: claim["state"] for claim in report["claims"]}, {"liveowner": "alive"})
        self.assertEqual(report["status"], "ok")

    # --- the --task question the launcher asks ---------------------------

    def job(self, hosts):
        path = self.cache / "jobs" / "753d2a04b1de84b8_b3eb49145c10.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        body = "backends:\n  192.0.2.31:\n    backend: nccl\nhosts:\n" + "".join("- %s\n" % host for host in hosts)
        path.write_text(body + "parallelism:\n  tp: 4\n")
        return path

    def test_live_wildcard_claim_blocks_with_its_pid(self):
        self.store.claim("liveowner", "*", src.live_identity(os.getpid()))
        code, out, _ = self.run_tool("--task", "753d2a04b1de84b8_b3eb49145c10")
        self.assertEqual(code, 1)
        self.assertIn("BLOCKED", out)
        self.assertIn(str(os.getpid()), out)
        self.assertEqual(self.store.rows(), {"liveowner": "*"})

    def test_live_claim_on_a_recorded_host_blocks(self):
        self.job(["192.0.2.31", "192.0.2.32"])
        self.store.claim("liveowner", "host:192.0.2.32", src.live_identity(os.getpid()))
        code, out, _ = self.run_tool("--task", "753d2a04b1de84b8_b3eb49145c10")
        self.assertEqual(code, 1)
        self.assertIn(str(os.getpid()), out)

    def test_live_claim_on_another_host_does_not_block(self):
        self.job(["192.0.2.31", "192.0.2.32"])
        self.store.claim("liveowner", "host:192.0.2.35", src.live_identity(os.getpid()))
        code, _, err = self.run_tool("--task", "753d2a04b1de84b8_b3eb49145c10")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_live_host_claim_without_metadata_does_not_block(self):
        """No job metadata means no provable overlap; the stop itself stays the gate."""
        self.store.claim("liveowner", "host:192.0.2.32", src.live_identity(os.getpid()))
        code, _, err = self.run_tool("--task", "753d2a04b1de84b8_b3eb49145c10")
        self.assertEqual(code, 0)
        self.assertIn("no readable job metadata", err)

    def test_dry_run_still_names_a_block(self):
        self.store.claim("liveowner", "*", src.live_identity(os.getpid()))
        code, out, _ = self.run_tool("--task", "753d2a04b1de84b8_b3eb49145c10", "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("BLOCKED", out)

    # --- fail closed ------------------------------------------------------

    def test_corrupt_store_exits_2(self):
        corrupt = self.tmp / "config-corrupt"
        corrupt.mkdir()
        (corrupt / "operations.sqlite3").write_bytes(b"not a database")
        code, _, err = self.run_tool(root=corrupt)
        self.assertEqual(code, 2)
        self.assertIn("cannot read the claim list", err)

    def test_uninstallable_release_exits_2(self):
        self.store.claim("deadowner", "*", dead_identity())
        code, _, err = self.run_tool("--sparkrun", str(self.tmp / "no-such-sparkrun"))
        self.assertEqual(code, 2)
        self.assertIn("cannot release deadowner", err)

    def test_reconcile_that_leaves_the_row_exits_2(self):
        self.store.claim("deadowner", "*", dead_identity())
        with mock.patch.dict(os.environ, {"STUB_LEAVE": "1"}):
            code, _, err = self.run_tool()
        self.assertEqual(code, 2)
        self.assertIn("did not release deadowner", err)


if __name__ == "__main__":
    unittest.main()
