"""Guards for tools/authoring-runner.py: one omp turn, the validator is the gate, one promotion.

Run: python3 -m unittest tests.test_authoring_runner

The fixture is a real git clone with a bare origin, so the promotion rule is exercised end to end:
a passing recipe is staged, the register moves to `queued`, and both land in one pushed commit; a
validator failure holds the row behind an `ask` row; a push failure returns the row to
`authoring`.  `omp` and `sparkrun` are fakes on PATH; nothing boots.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "authoring-runner.py"
QUEUE = ROOT / "tools" / "task-queue.py"

OMP = '''#!/usr/bin/env python3
import os, re, sys, time
from pathlib import Path
with open(os.environ["OMP_LOG"], "a") as handle:
    handle.write("omp\\n")
time.sleep(float(os.environ.get("OMP_SLEEP", "0")))
fail = os.environ.get("OMP_FAIL_RC")
if fail:
    print(os.environ.get("OMP_FAIL_MSG", "omp failed"))
    sys.exit(int(fail))
brief = sys.argv[-1]
m = re.search(r"^Write the recipe at: (.+)$", brief, re.M)
target = m.group(1).strip()
Path(target).parent.mkdir(parents=True, exist_ok=True)
Path(target).write_text(os.environ.get("OMP_CONTENT", "container: fake/image:tag\\n"))
print(f"DONE {target}")
'''

SPARKRUN = '''#!/usr/bin/env python3
import os, sys
if int(os.environ.get("VALIDATE_RC", "0")) != 0:
    sys.stdout.write("Recipe: 1 error\\n\\nERROR  unknown-runtime\\n    Unknown runtime: fake\\n")
    sys.exit(1)
print("Recipe: ok")
'''


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args}: {proc.stderr}")
    return proc


class Runner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.origin = base / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True)
        self.repo = base / "repo"
        self.repo.mkdir()
        (self.repo / "tools").mkdir()
        (self.repo / "mad-science").mkdir()
        (self.repo / ".local").mkdir()
        shutil.copy(QUEUE, self.repo / "tools" / "task-queue.py")
        shutil.copy(TOOL, self.repo / "tools" / "authoring-runner.py")
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        git(self.repo, "config", "user.email", "test@example.com")
        git(self.repo, "config", "user.name", "test")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        self.bin = base / "bin"
        self.bin.mkdir()
        for name, body in (("omp", OMP), ("sparkrun", SPARKRUN)):
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.omp_log = base / "omp.log"
        self.queue_file = self.repo / "mad-science" / "queue.json"
        self.row = {"id": "a", "title": "a", "estimate_h": 2.0, "state": "authoring",
                    "node_cost": "single", "model": "", "notes": "n", "provenance": "p",
                    "blocks": [], "blocked_by": [], "claimed_by": "repair",
                    "claimed_at": "2026-12-03T00:00:00Z", "recipe": "recipes/lane/arm.yaml",
                    "tp": 1}
        self.write([self.row])
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        git(self.repo, "commit", "-qm", "init")
        git(self.repo, "push", "-q", "-u", "origin", "main")
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        OMP_LOG=str(self.omp_log), HOME=str(base))

    def write(self, rows):
        self.queue_file.write_text(json.dumps({"priority_models": [], "tasks": rows}),
                                   encoding="utf-8")

    def run_tool(self, *args, **env):
        return subprocess.run([sys.executable, "-B", str(self.repo / "tools" / "authoring-runner.py"),
                               "--repo", str(self.repo), "--file", str(self.queue_file),
                               "--jobs", "1", "--row-timeout", "30", *args],
                              env=dict(self.env, **env), capture_output=True, text=True)

    def row_by_id(self, tid="a"):
        return next(t for t in json.loads(self.queue_file.read_text())["tasks"] if t["id"] == tid)

    def test_a_passing_recipe_is_queued_and_pushed_in_one_commit(self):
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        row = self.row_by_id()
        self.assertEqual(row["state"], "queued")
        self.assertEqual(row["artifact"], "recipes/lane/arm.yaml")
        self.assertIn("receipt.json", row["evidence"])
        self.assertEqual(git(self.repo, "show", "HEAD:recipes/lane/arm.yaml").returncode, 0)
        self.assertEqual(git(self.origin, "rev-parse", "main").stdout.strip(),
                         git(self.repo, "rev-parse", "HEAD").stdout.strip())
        self.assertIn("Queue a:", git(self.repo, "log", "-1", "--format=%s").stdout)

    def _retry(self, rid="a"):
        return json.loads((self.repo / ".local" / "authoring" / rid / "retry.json")
                          .read_text())

    def _asks(self):
        return [t for t in json.loads(self.queue_file.read_text())["tasks"]
                if str(t.get("id", "")).startswith("ask-")]

    def test_an_artifact_without_a_row_token_is_parked(self):
        self.row["title"] = "cve-rebuild"
        self.write([self.row])
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        row = self.row_by_id()
        self.assertEqual(row["state"], "parking", "a mismatched artifact is parked, never queued")
        self.assertIn("artifact mismatch", row["notes"])
        self.assertNotIn("recipe", row)

    def test_an_artifact_with_a_row_token_is_queued(self):
        self.row["title"] = "cve-rebuild"
        self.write([self.row])
        proc = self.run_tool(OMP_CONTENT="model: cve-rebuild\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.row_by_id()["state"], "queued")

    def test_a_validator_failure_retries_before_parking(self):
        proc = self.run_tool(VALIDATE_RC="1", AUTHORING_NOW="1000")
        self.assertEqual(proc.returncode, 1, proc.stderr)
        row = self.row_by_id()
        self.assertEqual(row["state"], "authoring", "a mechanical failure retries itself")
        state = self._retry()
        self.assertEqual((state["streak"], int(state["next_at"])), (1, 1060))
        self.assertEqual(self._asks(), [], "a retryable failure never creates an ask")

    def test_two_identical_failures_retry_with_backoff(self):
        self.assertEqual(self.run_tool(AUTHORING_NOW="1000", OMP_FAIL_RC="1").returncode, 1)
        state = self._retry()
        self.assertEqual((state["streak"], int(state["next_at"])), (1, 1060))
        self.assertEqual(self.run_tool(AUTHORING_NOW="1061", OMP_FAIL_RC="1").returncode, 1)
        state = self._retry()
        self.assertEqual((state["streak"], int(state["next_at"])), (2, 1361))
        self.assertEqual(self.row_by_id()["state"], "authoring")

    def test_the_third_identical_failure_parks(self):
        for now in ("1000", "1061", "1362"):
            self.assertEqual(self.run_tool(AUTHORING_NOW=now, OMP_FAIL_RC="1").returncode, 1)
        row = self.row_by_id()
        self.assertEqual(row["state"], "parking")
        self.assertIn("the reported recipe does not exist", row["notes"])
        self.assertIn("DECISION FOR THE OWNER", row["notes"])
        self.assertEqual(self._asks(), [], "the exhausted ladder parks, never asks")

    def test_a_changed_error_resets_the_streak(self):
        self.run_tool(AUTHORING_NOW="1000", OMP_FAIL_RC="1")
        self.run_tool(AUTHORING_NOW="1061", VALIDATE_RC="1")
        state = self._retry()
        self.assertEqual((state["streak"], int(state["next_at"])), (1, 1121),
                         "a different failure starts a new ladder")

    def test_a_running_row_is_never_authored(self):
        running = dict(self.row, id="busy", state="running", job_id="job-1",
                       claimed_by="worker", claimed_at="2026-12-03T00:00:00Z")
        self.write([self.row, running])
        self.run_tool()
        self.assertEqual(self.omp_log.read_text().count("\n"), 1, "one row, one omp turn")

    def test_no_validator_means_no_queued(self):
        env = dict(self.env, PATH=f"{self.bin}:/usr/bin:/bin")
        # Remove sparkrun from the PATH by pointing it at a directory without it.
        (self.bin / "sparkrun").rename(self.bin / "sparkrun.off")
        try:
            proc = self.run_tool(AUTHORING_NOW="1000", PATH=f"{self.bin}:/usr/bin:/bin")
            self.assertEqual(proc.returncode, 1, proc.stderr)
            row = self.row_by_id()
            self.assertEqual(row["state"], "authoring")
            self.assertIn("sparkrun not on PATH", self._retry()["last_error"])
            self.assertNotEqual(row["state"], "queued")
        finally:
            (self.bin / "sparkrun.off").rename(self.bin / "sparkrun")

    def test_a_push_failure_returns_the_row_to_authoring(self):
        before = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "remote", "set-url", "origin", str(Path(self.tmp.name) / "missing.git"))
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 1, proc.stdout)
        row = self.row_by_id()
        self.assertEqual(row["state"], "authoring", proc.stderr)
        self.assertIn("promotion failed", row["notes"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD").stdout.strip(), before,
                         "a failed push must not move the local branch")

    def test_two_runners_one_turn(self):
        first = subprocess.Popen(
            [sys.executable, "-B", str(self.repo / "tools" / "authoring-runner.py"),
             "--repo", str(self.repo), "--file", str(self.queue_file), "--jobs", "1"],
            env=dict(self.env, OMP_SLEEP="1.5"), cwd=str(self.repo),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.3)
        second = self.run_tool()
        out, err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, err)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("another runner holds the lock", second.stdout)
        self.assertEqual(self.omp_log.read_text().count("\n"), 1)
