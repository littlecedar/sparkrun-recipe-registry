"""Two concurrent writers: the publisher replays the head's transitions onto origin."""

import json, os, shutil, subprocess, sys, tempfile, unittest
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
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.ws = base / "ws"
        (self.ws / "tools").mkdir(parents=True)
        (self.ws / "mad-science").mkdir()
        (self.ws / "recipes" / "lane").mkdir(parents=True)
        (self.ws / "recipes" / "lane" / "arm.yaml").write_text("container: x\n")
        shutil.copy(TOOL, self.ws / "tools" / "task-queue.py")
        shutil.copy(PUB, self.ws / "tools" / "register-publish.py")
        self.register = self.ws / "mad-science" / "queue.json"
        self.register.write_text(json.dumps({"priority_models": [], "tasks": [self.row("a"), self.row("b")]}))
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.ws)], check=True)
        git(self.ws, "config", "user.email", "t@example.com")
        git(self.ws, "config", "user.name", "t")
        git(self.ws, "add", "-A")
        git(self.ws, "commit", "-qm", "init")
        git(self.ws, "remote", "add", "origin", str(self.origin))
        git(self.ws, "push", "-q", "-u", "origin", "main")
        # the head commits a running row but never pushes it
        self.head = base / "head"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.head)], check=True)
        git(self.head, "config", "user.email", "t@example.com")
        git(self.head, "config", "user.name", "t")
        self.bump(self.head, 0, "head", "a@1")
        git(self.head, "commit", "-qam", "head: a running")
        # the workstation advances origin with the other row
        self.bump(self.ws, 1, "ws", "b@1")
        git(self.ws, "commit", "-qam", "ws: b running")
        git(self.ws, "push", "-q", "origin", "main")

    def row(self, tid):
        return {"id": tid, "title": tid, "estimate_h": 1.0, "state": "queued",
                "node_cost": "single", "model": "", "notes": "n", "provenance": "p",
                "blocks": [], "blocked_by": [], "evidence": "r",
                "recipe": "recipes/lane/arm.yaml", "tp": 1}

    def bump(self, repo, index, who, job):
        path = repo / "mad-science" / "queue.json"
        data = json.loads(path.read_text())
        row = data["tasks"][index]
        row.update(state="running", claimed_by=who, claimed_at="2026-12-03T00:00:00Z", job_id=job)
        path.write_text(json.dumps(data))

    def test_two_writers_end_with_both_transitions_on_origin(self):
        env = dict(os.environ, SPARKRUN_HEAD=str(self.head))
        proc = subprocess.run([sys.executable, "-B", str(self.ws / "tools" / "register-publish.py")],
                              cwd=str(self.ws), env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        shown = json.loads(git(self.origin, "show", "main:mad-science/queue.json").stdout)
        states = {row["id"]: row["state"] for row in shown["tasks"]}
        self.assertEqual(states, {"a": "running", "b": "running"},
                         "both writers' transitions survive the replay")


if __name__ == "__main__":
    unittest.main()
