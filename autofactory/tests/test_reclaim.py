"""Re-pin supersession recording and the reclaim pass's safety rails.

Each test is one control the reclaim design promises; removing the guard it
names must make the test fail (referenced/still-in-use/fresh candidates stay,
a failed delete reads ``failed``).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from autofactory import reclaim
from autofactory.db import FactoryDB
from autofactory.models import Gate, GateStatus, GateType
from autofactory.ssh import SSHResult
from tests.support import FakeSSHTransport, make_test_fleet_config

OLD_REF = "ghcr.io/littlecedar/demo:old@sha256:" + "a" * 64
NEW_REF = "ghcr.io/littlecedar/demo:new@sha256:" + "b" * 64
IMAGE_ID = "sha256:" + "1" * 64
OLD_REV = "c" * 40
NEW_REV = "d" * 40
SHIPPED_LONG_AGO = "2026-12-01T00:00:00Z"


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env, check=False
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc.stdout


class ReclaimTestCase(unittest.TestCase):
    """One file DB, one real local git repo, one programmable fake fleet."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "t@example.test")
        _git(self.repo, "config", "user.name", "t")
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.fleet = make_test_fleet_config()
        self.transport = FakeSSHTransport(self.fleet)
        self.cfg = SimpleNamespace(fleet=self.fleet)
        self.rm_calls: list[str] = []
        self.removed = False
        self.rm_rc = 0
        self.in_use = ""
        self.transport.add_handler(self._handler)

    # ---- fixtures ----

    def _write(self, rel: str, text: str) -> None:
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        _git(self.repo, "add", rel)
        _git(self.repo, "commit", "-m", f"add {rel}")

    def _handler(self, node, command: str, stdin):
        digest = OLD_REF.split("@", 1)[1]
        if command.startswith("docker image inspect --format"):
            if OLD_REF.split("@")[0] in command or digest in command:
                out = f'{IMAGE_ID}|1000|["ghcr.io/littlecedar/demo@{digest}"]\n'
                return SSHResult(node.host, command, 0, out, "")
            return SSHResult(node.host, command, 1, "", "no such image")
        if command.startswith("docker ps -aq --filter ancestor="):
            return SSHResult(node.host, command, 0, self.in_use, "")
        if command.startswith("docker image rm "):
            self.rm_calls.append(command)
            if self.rm_rc:
                return SSHResult(node.host, command, self.rm_rc, "", "in use")
            self.removed = True
            return SSHResult(node.host, command, 0, "", "")
        if command.startswith("! docker image inspect"):
            return SSHResult(node.host, command, 0 if self.removed else 1, "", "")
        if command.startswith("df -Pk "):
            return SSHResult(node.host, command, 0, "beegfs 1000 100 900\n", "")
        return SSHResult(node.host, command, 0, "", "")

    def _item(self, **kwargs):
        return self.db.create_item(
            kind="repin",
            title=kwargs.pop("title", "re-pin demo"),
            model_repo=kwargs.pop("model_repo", ""),
            recipe_path=kwargs.pop("recipe_path", "recipes/explore/demo.yaml"),
            **kwargs,
        )

    def _record(self, item, *, kind="container", old=OLD_REF, new=NEW_REF, ship_at=SHIPPED_LONG_AGO):
        old_ref = old if kind == "container" else f"{item.model_repo}@{old}"
        return self.db.create_reclaim(
            item_id=item.id,
            gate_id="gate-demo",
            recipe_path=item.recipe_path or "recipes/explore/demo.yaml",
            kind=kind,
            old_value=old,
            old_ref=old_ref,
            new_value=new,
            ship_at=ship_at,
        )

    def _run(self, *, dry_run=False, now=None):
        return reclaim.run_pass(
            self.db,
            cfg=self.cfg,
            transport=self.transport,
            repo_dir=self.repo,
            receipts_root=self.root / "receipts",
            dry_run=dry_run,
            now=time.mktime(time.strptime("2026-12-10T12:00:00Z", "%Y-%m-%dT%H:%M:%SZ"))
            if now is None
            else now,
        )

    # ---- controls ----

    def test_referenced_candidate_is_never_reclaimed(self) -> None:
        """A tracked file (here a recipe) that still names the old ref blocks removal."""
        self._write("recipes/explore/demo.yaml", f"container: {OLD_REF}\n")
        item = self._item()
        record = self._record(item)
        result = self._run()
        self.assertEqual(self.db.get_reclaim(record.id).reclaim_state, "pending")
        self.assertEqual(self.rm_calls, [])
        self.assertTrue(result["candidates"][0]["referenced"])
        self.assertIn("referenced by", result["candidates"][0]["reason"])

    def test_unreferenced_candidate_is_reclaimed_with_receipt(self) -> None:
        """No tracked reference: the pass removes the image and writes a receipt."""
        self._write("README.md", "no pins here\n")
        item = self._item()
        record = self._record(item)
        result = self._run()
        row = self.db.get_reclaim(record.id)
        self.assertEqual(row.reclaim_state, "reclaimed")
        self.assertGreater(row.freed_bytes, 0)
        self.assertTrue(self.rm_calls)
        self.assertTrue(result["reclaimed"])
        receipts = self.db.list_receipts(item_id=item.id)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0].boot_verdict, "reclaimed")
        self.assertGreater(receipts[0].metrics_status["freed_bytes"], 0)

    def test_image_in_use_is_skipped(self) -> None:
        """A running or stopped container pins the image: the record stays pending."""
        self._write("README.md", "no pins here\n")
        self.in_use = "deadbeefcafe\n"
        item = self._item()
        record = self._record(item)
        result = self._run()
        self.assertEqual(self.db.get_reclaim(record.id).reclaim_state, "pending")
        self.assertEqual(self.rm_calls, [])
        self.assertTrue(result["skipped"])
        self.assertIn("container uses image", result["skipped"][0]["reason"])

    def test_scan_sees_attic(self) -> None:
        """Only an ``attic/`` reference is still a reference: the candidate stays."""
        self._write("attic/explore/demo.yaml", f"model_revision: {OLD_REV}\n")
        item = self._item(model_repo="org/model")
        record = self._record(item, kind="hf", old=OLD_REV, new=NEW_REV)
        result = self._run()
        self.assertEqual(self.db.get_reclaim(record.id).reclaim_state, "pending")
        referenced = result["candidates"][0]["referenced"]
        self.assertTrue(any(p.startswith("attic/") for p in referenced))

    def test_failed_delete_leaves_failed(self) -> None:
        """A refused ``docker image rm`` marks the record failed with the error."""
        self._write("README.md", "no pins here\n")
        self.rm_rc = 1
        item = self._item()
        record = self._record(item)
        result = self._run()
        row = self.db.get_reclaim(record.id)
        self.assertEqual(row.reclaim_state, "failed")
        self.assertIn("docker image rm", row.error)
        self.assertTrue(result["failed"])
        self.assertEqual(self.db.list_receipts(item_id=item.id), [])

    def test_grace_window_holds_a_fresh_supersession(self) -> None:
        """A record shipped one hour ago waits out the 24 h grace."""
        self._write("README.md", "no pins here\n")
        item = self._item()
        now = 1_786_200_000.0
        record = self._record(
            item, ship_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
        )
        result = self._run(now=now)
        self.assertEqual(self.db.get_reclaim(record.id).reclaim_state, "pending")
        self.assertEqual(self.rm_calls, [])
        self.assertIn("grace window", result["candidates"][0]["reason"])

    def test_dry_run_reports_but_deletes_nothing(self) -> None:
        """``--dry-run`` gives the scan and the estimate; the record stays pending."""
        self._write("README.md", "no pins here\n")
        item = self._item()
        record = self._record(item)
        result = self._run(dry_run=True)
        self.assertTrue(result["dry_run"])
        self.assertGreater(result["estimated_bytes"], 0)
        self.assertEqual(self.db.get_reclaim(record.id).reclaim_state, "pending")
        self.assertEqual(self.rm_calls, [])
        self.assertEqual(result["reclaimed"], [])

    def test_record_ship_supersession_from_repin_gate(self) -> None:
        """The ship gate's resolved pin is what gets recorded, idempotently."""
        item = self._item(
            model_repo="org/model", recipe_path="recipes/explore/demo.yaml"
        )
        gate = Gate(
            id="gate-ship",
            item_id=item.id,
            gate_type=GateType.SHIP_OR_RETIRE,
            status=GateStatus.APPROVED,
            summary="ship the re-pin",
            details={"repin": {"pin": {"field": "container", "from": OLD_REF, "to": NEW_REF}}},
        )
        first = reclaim.record_ship_supersession(self.db, item, gate)
        second = reclaim.record_ship_supersession(self.db, item, gate)
        self.assertIsNotNone(first)
        self.assertEqual(first.id, second.id)
        row = self.db.get_reclaim(first.id)
        self.assertEqual(row.kind, "container")
        self.assertEqual(row.old_value, OLD_REF)
        self.assertEqual(row.new_value, NEW_REF)
        self.assertEqual(row.reclaim_state, "pending")
        self.assertEqual(row.recipe_path, "recipes/explore/demo.yaml")

        hf_gate = Gate(
            id="gate-ship-hf",
            item_id=item.id,
            gate_type=GateType.SHIP_OR_RETIRE,
            status=GateStatus.APPROVED,
            summary="ship the revision re-pin",
            details={"repin": {"pin": {"field": "model_revision", "from": OLD_REV, "to": NEW_REV}}},
        )
        hf = reclaim.record_ship_supersession(self.db, item, hf_gate)
        self.assertIsNotNone(hf)
        self.assertEqual(hf.kind, "hf")
        self.assertEqual(hf.old_ref, f"org/model@{OLD_REV}")


if __name__ == "__main__":
    unittest.main()
