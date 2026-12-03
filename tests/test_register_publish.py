"""The outbox consumer: applies to origin's register, never the worktree copy."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "task-queue.py"
PUB = ROOT / "tools" / "register-publish.py"


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode:
        raise AssertionError(f"git {args}: {proc.stderr}")
    return proc


class Publisher(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.origin = base / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)],
                       check=True)
        self.ws = base / "ws"
        (self.ws / "tools").mkdir(parents=True)
        (self.ws / "mad-science").mkdir()
        (self.ws / "recipes" / "lane").mkdir(parents=True)
        (self.ws / "recipes" / "lane" / "arm.yaml").write_text("container: x\n")
        shutil.copy(TOOL, self.ws / "tools" / "task-queue.py")
        shutil.copy(PUB, self.ws / "tools" / "register-publish.py")
        self.register = self.ws / "mad-science" / "queue.json"
        backlog = self.row("b", "backlogged")
        for key in ("recipe", "tp", "evidence"):
            backlog.pop(key, None)
        self.register.write_text(json.dumps({"priority_models": [],
                                             "tasks": [self.row("a", "queued"), backlog]}))
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.ws)], check=True)
        git(self.ws, "config", "user.email", "t@example.com")
        git(self.ws, "config", "user.name", "t")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "init")
        git(self.ws, "remote", "add", "origin", str(self.origin))
        git(self.ws, "push", "-q", "-u", "origin", "main")
        # The worktree carries its owner's uncommitted edit; the publisher must not touch it.
        data = json.loads(self.register.read_text())
        data["tasks"][0]["notes"] = "local-owner-edit"
        self.register.write_text(json.dumps(data))
        self.head = base / "head"
        self.local_state = base / "local-state"
        self.outbox = self.head / "outbox"
        self.outbox.mkdir(parents=True)
        self.bin = base / "bin"
        self.bin.mkdir()
        fake = self.bin / "ssh"
        fake.write_text('#!/bin/sh\nwhile [ "$1" = "-o" ]; do shift 2; done\nshift\n'
                        'exec sh -c "$*"\n')
        fake.chmod(0o755)

    def row(self, tid, state):
        return {"id": tid, "title": tid, "estimate_h": 1.0, "state": state,
                "node_cost": "single", "model": "", "notes": "n", "provenance": "p",
                "blocks": [], "blocked_by": [], "evidence": "r",
                "recipe": "recipes/lane/arm.yaml", "tp": 1}

    def op(self, tid, fields, name):
        path = self.outbox / name
        path.write_text(json.dumps({"op": "update", "id": tid, "fields": fields,
                                    "actor": "head", "ts": "2026-12-03T00:00:00Z"}))
        return path

    def run_publisher(self):
        env = dict(os.environ, PATH=str(self.bin) + ":" + os.environ.get("PATH", ""),
                   SPARKRUN_HEAD="red@example", SPARKRUN_HEAD_STATE=str(self.head),
                   CAMPAIGN_STATE_ROOT=str(self.local_state))
        return subprocess.run([sys.executable, "-B",
                               str(self.ws / "tools" / "register-publish.py")],
                              cwd=str(self.ws), env=env, capture_output=True, text=True)

    def origin_register(self):
        shown = git(self.origin, "--git-dir", str(self.origin), "show",
                    "main:mad-science/queue.json").stdout
        return {row["id"]: row for row in json.loads(shown)["tasks"]}

    def origin_log(self):
        return git(self.origin, "--git-dir", str(self.origin), "log", "--oneline", "-2").stdout

    def test_apply_skip_push_then_move(self):
        self.op("a", {"state": "running", "claimed_by": "head", "job_id": "a@1"},
                "20261203T000000Z-1-1-a.json")
        self.op("b", {"state": "running", "claimed_by": "head", "job_id": "b@1"},
                "20261203T000001Z-1-1-b.json")
        proc = self.run_publisher()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("publish-skip: b:", proc.stdout)
        states = {tid: row["state"] for tid, row in self.origin_register().items()}
        self.assertEqual(states, {"a": "running", "b": "backlogged"})
        self.assertEqual(list(self.outbox.glob("*.json")), [])
        self.assertEqual(len(list((self.head / "applied").glob("*.json"))), 2)

    def test_the_commit_carries_only_the_op_row(self):
        self.op("a", {"state": "running", "claimed_by": "head", "job_id": "a@1"},
                "20261203T000000Z-1-1-a.json")
        proc = self.run_publisher()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        a = self.origin_register()["a"]
        self.assertEqual(a["state"], "running")
        self.assertEqual(a["notes"], "n", "the worktree's owner edit is not in the commit")
        local = json.loads(self.register.read_text())["tasks"][0]
        self.assertEqual(local["notes"], "local-owner-edit", "the worktree edit is untouched")
        commit = self.origin_log().splitlines()[0].split()[0]
        stat = git(self.origin, "--git-dir", str(self.origin), "show", "--stat",
                   "--oneline", commit).stdout
        self.assertIn("mad-science/queue.json", stat)
        self.assertEqual(stat.count("|"), 1, "exactly one file changed")

    def test_push_failure_leaves_the_files(self):
        self.op("a", {"state": "running", "claimed_by": "head", "job_id": "a@1"},
                "20261203T000000Z-1-1-a.json")
        git(self.ws, "remote", "set-url", "origin", str(self.tmp.name + "/missing.git"))
        proc = self.run_publisher()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(len(list(self.outbox.glob("*.json"))), 1)
        self.assertEqual(json.loads(self.register.read_text())["tasks"][0]["notes"],
                         "local-owner-edit")

    def test_the_health_record_is_mirrored_only_when_it_differs(self):
        (self.head / "health.json").write_text(
            '{"ts": "2026-12-03T18:00:00Z", "queue_read": "ok"}\n')
        self.assertEqual(self.run_publisher().returncode, 0)
        local = self.local_state / "health.json"
        self.assertTrue(local.is_file())
        first = local.read_bytes()
        mtime = local.stat().st_mtime_ns
        self.assertEqual(self.run_publisher().returncode, 0)
        self.assertEqual(local.read_bytes(), first)
        self.assertEqual(local.stat().st_mtime_ns, mtime, "an identical health is not rewritten")
        (self.head / "health.json").write_text(
            '{"ts": "2026-12-03T18:01:00Z", "queue_read": "ok"}\n')
        self.assertEqual(self.run_publisher().returncode, 0)
        self.assertNotEqual(local.read_bytes(), first, "a differing health is mirrored")

    def test_rerun_applies_nothing_twice(self):
        self.op("a", {"state": "running", "claimed_by": "head", "job_id": "a@1"},
                "20261203T000000Z-1-1-a.json")
        self.assertEqual(self.run_publisher().returncode, 0)
        self.op("a", {"state": "running", "claimed_by": "head", "job_id": "a@1"},
                "20261203T000002Z-1-1-again.json")
        proc = self.run_publisher()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("publish-skip: a: already applied", proc.stdout)
        self.assertEqual(len(list((self.head / "applied").glob("*.json"))), 2)


if __name__ == "__main__":
    unittest.main()
