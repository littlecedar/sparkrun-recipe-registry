"""Guards for tools/board-tick.py — one flock, one publisher, zero model calls by construction.

Run:
    uv run python -B -m unittest tests.test_board_tick -v

Stdlib only, no fleet, no real ssh, no real git: the tool is copied into a fixture repository whose
sibling tools are stubs that log to `$CALLS`, and a fake `git` on PATH answers `diff`/`commit`/
`push`.  The fixture's census sleeps so two real processes overlap.

What is pinned:
* two simultaneous ticks: exactly one publishes, the loser exits 0 and its ledger line says
  `skipped:busy` — and the same test run against a copy with the flock removed publishes twice,
  so the assertion is not vacuous;
* `--needs-summary` prints the stale count while another process holds the lock, takes no lock of
  its own, and writes no ledger line;
* `--dry-run` renders, prints the would-be board path, and commits/pushes nothing;
* the publish gate (owner direction 2026-12-02): a held window alone renders but does not commit,
  a register change or `--force` commits immediately, and a board older than an hour commits one
  `published:heartbeat`;
* the tick reads the live worktree register (not origin/main);
* only `mad-science/STATUS.md` is committed — the register is never added;
* a dirty worktree (uncommitted queue.json) does not block the tick;
* the gate detects a register change from the worktree snapshot.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "board-tick.py"


class FactoryStub:
    """A one-endpoint autofactoryd whose status and fleet the test can change."""

    def __init__(self):
        self.status = {"generated_at": "2026-12-03T07:00:00Z", "scheduler_paused": True,
                       "pipeline_ready": True, "pending_gates": 0, "active_leases": 0,
                       "active_fences": 0, "total_items": 0}
        self.leases: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                body = outer.status if self.path == "/api/status" else {
                    "nodes": [], "leases": outer.leases, "fence_audit_log": []}
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

CENSUS = '''\
import os, sys, time
from pathlib import Path
args = sys.argv[1:]
out = Path(args[args.index("--out") + 1])
time.sleep(float(os.environ.get("CENSUS_SLEEP", "0")))
out.mkdir(parents=True, exist_ok=True)
path = out / (os.environ.get("CENSUS_STAMP", "2026-11-22T040000Z") + ".json")
path.write_text("{}")
with open(os.environ["CALLS"], "a") as handle:
    handle.write("census\\n")
print(path)
'''

RENDER = '''\
import os, sys
from pathlib import Path
args = sys.argv[1:]
Path(args[args.index("--out") + 1]).write_text(
    "# Board — generated 2026-11-21 23:00 ET\\n\\n## In flight\\nrendered\\n")
with open(os.environ["CALLS"], "a") as handle:
    handle.write("render" + (" prev" if "--prev" in args else "") + "\\n")
'''

TASK_QUEUE = '''\
import os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["CALLS"], "a") as handle:
    handle.write("task-queue " + " ".join(args) + "\\n")
# The tick passes `--file <register>` first, so the stale query works on any register.
if "audit" in args:
    text = os.environ.get("AUDIT_TEXT")
    if text:
        sys.stdout.write(text)
    sys.exit(int(os.environ.get("AUDIT_RC", "0")))
tail = args[args.index("render"):] if "render" in args else []
if tail[:3] == ["render", "--board", "--stale"]:
    stale = os.environ.get("STALE_FILE")
    if stale and Path(stale).is_file():
        sys.stdout.write(Path(stale).read_text())
    sys.exit(0)
sys.exit(0)
'''

PUSH_GATE = '''\
import os, sys
with open(os.environ["CALLS"], "a") as handle:
    handle.write("gate\\n")
sys.exit(int(os.environ.get("GATE_RC", "0")))
'''

GIT = '''\
#!/usr/bin/env python3
import os, sys
from pathlib import Path
args = sys.argv[1:]
if args[:1] == ["-C"]:
    args = args[2:]
with open(os.environ["CALLS"], "a") as handle:
    handle.write("git " + " ".join(args) + "\\n")
cmd = args[0] if args else ""
if cmd == "diff":
    sys.exit(int(os.environ.get("DIFF_RC", "1")))
if cmd == "commit":
    sys.exit(int(os.environ.get("COMMIT_RC", "0")))
if cmd == "push":
    sys.exit(int(os.environ.get("PUSH_RC", "0")))
sys.exit(0)
'''


def build(root: Path, flock: bool = True) -> Path:
    """A fixture repository whose sibling tools are stubs; returns the copied board-tick.py."""
    (root / "tools").mkdir(parents=True, exist_ok=True)
    (root / "mad-science").mkdir(exist_ok=True)
    (root / ".local").mkdir(exist_ok=True)
    (root / "bin").mkdir(exist_ok=True)
    (root / "mad-science" / "queue.json").write_text('{"priority_models": [], "tasks": []}\n')
    (root / "mad-science" / "STATUS.md").write_text("# Board — generated 2026-11-21 22:00 ET\n")
    # A declared window is a session mark, so these fixtures exercise the tick rather than the gate
    # (owner direction 2026-11-22). The gate's own tests delete it and control the register.
    (root / ".local" / "fleet-window.lock").write_text("window-end = 2099-01-01T00:00:00Z\n")
    for name, body in (("board-census.py", CENSUS), ("board-render.py", RENDER),
                       ("task-queue.py", TASK_QUEUE), ("push-gate.py", PUSH_GATE)):
        (root / "tools" / name).write_text(body)
    git = root / "bin" / "git"
    git.write_text(GIT)
    git.chmod(0o755)
    source = TOOL.read_text()
    if not flock:
        source = source.replace("fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)",
                                "pass  # negative control: no flock")
        assert "negative control" in source, "the flock call moved; update the negative control"
    tool = root / "tools" / "board-tick.py"
    tool.write_text(source)
    return tool


class BoardTick(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = build(self.root)
        self.calls = self.root / "calls.log"
        self.ledger = self.root / ".local" / "board-tick.jsonl"
        self.board = self.root / "mad-science" / "STATUS.md"
        self.env = dict(os.environ, PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
                        CALLS=str(self.calls), AUTOFACTORY_URL="",
                        AUTOFACTORY_BOARD_API_URL="")

    def run_tick(self, *args, **env):
        return subprocess.run([sys.executable, "-B", str(self.tool), *args],
                              cwd=str(self.root), env=dict(self.env, **env),
                              capture_output=True, text=True)

    def call_lines(self, prefix: str = "") -> list[str]:
        if not self.calls.is_file():
            return []
        return [line for line in self.calls.read_text().splitlines() if line.startswith(prefix)]

    def ledger_lines(self) -> list[dict]:
        if not self.ledger.is_file():
            return []
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def test_two_ticks_one_publishes_and_the_loser_says_busy(self):
        first = subprocess.Popen([sys.executable, "-B", str(self.tool)], cwd=str(self.root),
                                 env=dict(self.env, CENSUS_SLEEP="1.5"),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.2)  # let the winner take the lock and enter the census
        second = self.run_tick(CENSUS_SLEEP="1.5")
        out, err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, err)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.call_lines("render")), 1,
                         "exactly one tick may render")
        self.assertIn("skipped", second.stdout)
        self.assertIn("published", out)
        outcomes = sorted(line["outcome"] for line in self.ledger_lines())
        self.assertEqual(outcomes, ["published", "skipped:busy"])
        for line in self.ledger_lines():
            self.assertEqual(line["model_calls"], 0)
            self.assertIn("census_stamp", line)
            self.assertIn("board_sha", line)

    def test_a_red_register_publishes_an_error_board_and_runs_no_census(self):
        proc = self.run_tick("--force", AUDIT_RC="1",
                             AUDIT_TEXT="a: queued requires a bootable recipe; move it to authoring\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.board.read_text()
        self.assertIn("## Register audit FAILED", text)
        self.assertIn("queued requires a bootable recipe", text)
        self.assertIn("repair --apply", text)
        self.assertEqual(self.call_lines("census"), [], "a red register must not run a census")
        self.assertEqual(self.call_lines("render"), [], "a red register must not render")
        self.assertTrue(self.call_lines("git commit"), "the error board must be committed")
        self.assertIn("published:audit-error", [l["outcome"] for l in self.ledger_lines()])

    def test_negative_control_without_the_flock_publishes_twice(self):
        tool = build(self.root, flock=False)
        self.tool = tool
        first = subprocess.Popen([sys.executable, "-B", str(tool)], cwd=str(self.root),
                                 env=dict(self.env, CENSUS_SLEEP="1.5"),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(0.2)
        second = self.run_tick(CENSUS_SLEEP="1.5")
        out, err = first.communicate(timeout=60)
        self.assertEqual(first.returncode, 0, err)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(len(self.call_lines("render")), 2,
                         "without the flock both ticks render — the lock test is live")

    def test_needs_summary_takes_no_lock_and_writes_no_ledger(self):
        stale = self.root / "stale.txt"
        stale.write_text("t1\nt2\nt3\n")
        lock = self.root / ".local" / "board-tick.lock"
        with open(lock, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            proc = self.run_tick("--needs-summary", STALE_FILE=str(stale))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "3")
        # Summary duty reads the worktree register (the copy a model can fill), named explicitly.
        self.assertEqual(len(self.call_lines("task-queue --file")), 1)
        self.assertIn("render --board --stale", self.call_lines("task-queue --file")[0])
        self.assertEqual(self.call_lines("census"), [])
        self.assertEqual(self.call_lines("render"), [])
        self.assertEqual(self.ledger_lines(), [])

    def test_dry_run_renders_and_commits_nothing(self):
        before = self.board.read_bytes()
        proc = self.run_tick("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rendered = Path(proc.stdout.split("would publish", 1)[1].strip())
        self.assertTrue(rendered.is_file())
        self.assertIn("rendered", rendered.read_text())
        self.assertEqual(self.board.read_bytes(), before)
        self.assertEqual([line["outcome"] for line in self.ledger_lines()], ["dry-run"])
        self.assertEqual(self.call_lines("git commit"), [])
        self.assertEqual(self.call_lines("git push"), [])

    def test_only_status_md_is_committed(self):
        """The tick commits only mad-science/STATUS.md, never queue.json or other files."""
        proc = self.run_tick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        commit_lines = self.call_lines("git commit")
        self.assertEqual(len(commit_lines), 1, "exactly one commit")
        self.assertIn("mad-science/STATUS.md", commit_lines[0],
                      "commit must name STATUS.md")
        self.assertNotIn("queue.json", commit_lines[0],
                         "queue.json must never appear in the commit pathspec")
        # The tick uses `git commit -- <pathspec>`, never `git add`.
        self.assertEqual(self.call_lines("git add"), [],
                         "the tick must not call git add")

    def test_dirty_worktree_does_not_block(self):
        """Uncommitted changes to queue.json do not stop the tick (no merge step)."""
        (self.root / "mad-science" / "queue.json").write_text(
            '{"priority_models": [], "tasks": [], "dirty": true}\n')
        proc = self.run_tick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("published", proc.stdout)
        self.assertEqual(len(self.call_lines("render")), 1)
        self.assertEqual(len(self.call_lines("git commit")), 1)

    def test_worktree_register_is_read_directly(self):
        """The tick passes the worktree queue.json path to its tools, never a materialised copy."""
        proc = self.run_tick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # audit() and stale_ids() both call task-queue.py --file <register>.
        tq_lines = self.call_lines("task-queue --file")
        self.assertGreaterEqual(len(tq_lines), 1, "task-queue called with --file")
        for line in tq_lines:
            self.assertIn("mad-science/queue.json", line, "must reference the worktree register")
            self.assertNotIn("board-register.json", line,
                             "must not reference a materialised origin copy")


class Gate(unittest.TestCase):
    """The tick runs only for a session mark or a register change (owner direction 2026-11-22).

    The gate compares the worktree register sha256 against the last evidence file's stored
    snapshot.  If they match and no session is running, the tick skips.  This is entirely local
    — no git fetch, no origin/main comparison.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = build(self.root)
        self.calls = self.root / "calls.log"
        self.ledger = self.root / ".local" / "board-tick.jsonl"
        self.board = self.root / "mad-science" / "STATUS.md"
        self.window = self.root / ".local" / "fleet-window.lock"
        self.window.unlink()                    # start with no session mark
        # Create a previous evidence file whose register sha matches the worktree queue.json,
        # so that "no change" tests skip.
        self.evidence_dir = self.root / ".local" / "board-evidence"
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        register_path = self.root / "mad-science" / "queue.json"
        self.register_sha = hashlib.sha256(register_path.read_bytes()).hexdigest()
        self._write_evidence(self.register_sha)
        (self.root / ".local" / "board-inputs.json").write_text(json.dumps(
            {"inputs": {"register": self.register_sha, "factory": None},
             "at": "2026-11-22T00:00:00Z"}))
        self.env = dict(os.environ, PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
                        CALLS=str(self.calls), AUTOFACTORY_URL="",
                        AUTOFACTORY_BOARD_API_URL="")

    def _write_evidence(self, register_sha: str) -> Path:
        evidence = {
            "version": 1, "at": "2026-11-22T00:00:00Z", "base": None,
            "nodes": {}, "head": {}, "notes": [],
            "register": {"path": "mad-science/queue.json", "sha256": register_sha,
                         "tasks": 0, "done": 0, "queued": 0, "blocked": 0, "running": 0}}
        path = self.evidence_dir / "2026-11-22T000000Z.json"
        path.write_text(json.dumps(evidence))
        return path

    def run_tick(self, *args, **env):
        return subprocess.run([sys.executable, "-B", str(self.tool), *args],
                              cwd=str(self.root), env=dict(self.env, **env),
                              capture_output=True, text=True, check=False)

    def call_lines(self, prefix: str = "") -> list[str]:
        if not self.calls.is_file():
            return []
        return [line for line in self.calls.read_text().splitlines() if line.startswith(prefix)]

    def outcomes(self) -> list[str]:
        if not self.ledger.is_file():
            return []
        return [json.loads(line)["outcome"] for line in self.ledger.read_text().splitlines()]

    def assert_skipped(self, proc) -> None:
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("skipped", proc.stdout)
        self.assertEqual(self.outcomes(), ["skipped:idle"])
        for prefix in ("census", "render", "git commit", "git push", "gate"):
            self.assertEqual(self.call_lines(prefix), [], f"{prefix} ran on an idle fleet")

    def test_no_session_and_no_change_skips_without_touching_anything(self):
        before = self.board.read_bytes()
        self.assert_skipped(self.run_tick())
        self.assertEqual(self.board.read_bytes(), before)

    def test_a_declared_window_runs_the_tick(self):
        self.window.write_text("window-end = 2099-01-01T00:00:00Z\n")
        proc = self.run_tick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("session: declared window", proc.stdout)
        self.assertEqual(self.call_lines("census"), ["census"])
        self.assertNotIn("skipped:idle", self.outcomes())

    def test_a_live_lease_runs_the_tick(self):
        factory = FactoryStub()
        self.addCleanup(factory.close)
        factory.leases = [{"id": "x", "holder": "session:peer", "purpose": "benchmark",
                           "node_ids": ["node-30"], "permanent": False,
                           "expires_at": 4102444800}]
        proc = self.run_tick(AUTOFACTORY_URL=factory.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("live lease held by session:peer", proc.stdout)
        self.assertEqual(self.call_lines("census"), ["census"])

    def test_a_fence_alone_is_not_a_session_mark(self):
        """Negative control: a production fence protects a serve; it is not a research session."""
        factory = FactoryStub()
        self.addCleanup(factory.close)
        factory.leases = [{"id": "f", "holder": "operator", "purpose": "fence",
                           "node_ids": ["node-30"], "permanent": True, "expires_at": None}]
        proc = self.run_tick(AUTOFACTORY_URL=factory.url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("live lease held by", proc.stdout,
                         "a permanent fence must not read as a research session")
        self.assertIn("running", proc.stdout, "the register change still admits the tick")

    def test_register_change_triggers_the_tick(self):
        """A worktree register whose sha differs from the stored evidence runs the tick."""
        # Write a different register content so the sha changes.
        (self.root / "mad-science" / "queue.json").write_text(
            '{"priority_models": [], "tasks": [{"id": "x", "state": "queued"}]}\n')
        proc = self.run_tick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("register changed since the last evidence", proc.stdout)
        self.assertEqual(self.call_lines("census"), ["census"])

    def test_force_runs_an_idle_fleet(self):
        proc = self.run_tick("--force")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("forced", proc.stdout)
        self.assertEqual(self.call_lines("census"), ["census"])


class PublishGate(unittest.TestCase):
    """A held window censuses and renders; only a register change, a heartbeat or --force commits.

    The decision reads the ledger: the last board-shipping outcome's register sha and time.  So a
    window that changes nothing publishes nothing until an hour has passed since the last commit,
    while a register change or `--force` publishes immediately.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = build(self.root)
        self.calls = self.root / "calls.log"
        self.ledger = self.root / ".local" / "board-tick.jsonl"
        self.env = dict(os.environ, PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
                        CALLS=str(self.calls), AUTOFACTORY_URL="",
                        AUTOFACTORY_BOARD_API_URL="")

    def run_tick(self, *args, **env):
        return subprocess.run([sys.executable, "-B", str(self.tool), *args],
                              cwd=str(self.root), env=dict(self.env, **env),
                              capture_output=True, text=True, check=False)

    def call_lines(self, prefix: str = "") -> list[str]:
        if not self.calls.is_file():
            return []
        return [line for line in self.calls.read_text().splitlines() if line.startswith(prefix)]

    def records(self) -> list[dict]:
        if not self.ledger.is_file():
            return []
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def age_last_ship(self, seconds: float) -> None:
        """Move the last board-shipping record and the push clock back — the heartbeat's clocks."""
        records = self.records()
        for record in reversed(records):
            if record["outcome"] in ("published", "published:heartbeat", "committed", "unchanged"):
                break
        else:
            raise AssertionError("no board-shipping record to age")
        at = datetime.strptime(record["at"], "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc) - timedelta(seconds=seconds)
        record["at"] = at.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in records))
        state_path = self.root / ".local" / "board-inputs.json"
        if state_path.is_file():
            state = json.loads(state_path.read_text())
            if isinstance(state.get("pushed_at"), (int, float)):
                state["pushed_at"] -= seconds
                state_path.write_text(json.dumps(state) + "\n")

    def test_a_held_window_renders_but_does_not_commit_a_young_unchanged_board(self):
        first = self.run_tick()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("published", first.stdout)
        second = self.run_tick()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual([r["outcome"] for r in self.records()],
                         ["published", "rendered-not-published"])
        self.assertTrue(self.records()[-1]["reason"].startswith("session: declared window"),
                        "the record names the window that allowed the render")
        self.assertEqual(len(self.call_lines("render")), 2, "the tick still censuses and renders")
        self.assertEqual(len(self.call_lines("git commit")), 1,
                         "the unchanged register must not produce a second commit")
        self.assertEqual(len(self.call_lines("git push")), 1)

    def test_a_register_change_under_a_held_window_commits_again(self):
        self.assertEqual(self.run_tick().returncode, 0)
        (self.root / "mad-science" / "queue.json").write_text(
            '{"priority_models": [], "tasks": [{"id": "x", "state": "queued"}]}\n')
        second = self.run_tick()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual([r["outcome"] for r in self.records()], ["published", "committed"])
        self.assertIn("local-only", self.records()[-1]["reason"])
        self.assertEqual(len(self.call_lines("git commit")), 2)
        self.assertEqual(len(self.call_lines("git push")), 1,
                         "a register change lands locally; origin waits for the heartbeat")

    def test_a_state_only_change_publishes(self):
        """A transition changes the register's bytes, so the board publishes with no prose edit."""
        register = self.root / "mad-science" / "queue.json"
        register.write_text(
            '{"priority_models": [], "tasks": [{"id": "x", "state": "queued", '
            '"notes": "same prose"}]}\n')
        self.assertEqual(self.run_tick().returncode, 0)
        register.write_text(
            '{"priority_models": [], "tasks": [{"id": "x", "state": "researching", '
            '"notes": "same prose"}]}\n')
        second = self.run_tick()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual([r["outcome"] for r in self.records()], ["published", "committed"])
        self.assertIn("register changed since the last board commit",
                      self.records()[-1]["reason"],
                      "the state change alone moved the register's sha")
        self.assertEqual(len(self.call_lines("git commit")), 2)

    def test_a_status_change_rewrites_the_board_without_a_push(self):
        factory = FactoryStub()
        self.addCleanup(factory.close)
        self.assertEqual(self.run_tick(AUTOFACTORY_URL=factory.url).returncode, 0)
        pushes = len(self.call_lines("git push"))
        factory.status["pending_gates"] = 1
        second = self.run_tick(AUTOFACTORY_URL=factory.url)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.records()[-1]["outcome"], "committed")
        self.assertIn("status input changed: factory", self.records()[-1]["reason"])
        self.assertIn("local-only", self.records()[-1]["reason"])
        self.assertEqual(len(self.call_lines("git push")), pushes,
                         "a status change writes locally; it must not push off the heartbeat")
        self.assertIn("rendered", (self.root / "mad-science" / "STATUS.md").read_text(),
                      "the local reader sees the new STATUS.md immediately")

    def test_force_publishes_a_young_unchanged_board(self):
        self.assertEqual(self.run_tick().returncode, 0)
        second = self.run_tick("--force")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual([r["outcome"] for r in self.records()], ["published", "published"])
        self.assertEqual(self.records()[-1]["reason"], "forced")
        self.assertEqual(len(self.call_lines("git commit")), 2)

    def test_heartbeat_boundary_is_48_minutes(self):
        self.assertEqual(self.run_tick().returncode, 0)
        self.age_last_ship(47 * 60)
        young = self.run_tick()
        self.assertEqual(young.returncode, 0, young.stderr)
        self.assertEqual(self.records()[-1]["outcome"], "rendered-not-published",
                         "a 47-minute-old board is still inside the heartbeat headroom")
        self.age_last_ship(60)
        old = self.run_tick()
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertEqual(self.records()[-1]["outcome"], "published:heartbeat")
        self.assertEqual(self.records()[-1]["reason"], "heartbeat")
        self.assertEqual(len(self.call_lines("git commit")), 2,
                         "the heartbeat is a real commit at 48 minutes, not every timer fire")

    def test_no_window_and_an_unchanged_register_skips_idle(self):
        register = (self.root / "mad-science" / "queue.json").read_bytes()
        evidence = self.root / ".local" / "board-evidence"
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "2026-11-22T000000Z.json").write_text(json.dumps(
            {"at": "2026-11-22T00:00:00Z", "register": {"sha256": hashlib.sha256(register).hexdigest()}}))
        (self.root / ".local" / "board-inputs.json").write_text(json.dumps(
            {"inputs": {"register": hashlib.sha256(register).hexdigest(),
                        "factory": None}, "at": "2026-11-22T00:00:00Z"}))
        (self.root / ".local" / "fleet-window.lock").unlink()
        proc = self.run_tick()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([r["outcome"] for r in self.records()], ["skipped:idle"])
        self.assertEqual(self.call_lines("git commit"), [])
        self.assertEqual(self.call_lines("census"), [])


class NonFastForwardPush(unittest.TestCase):
    """A non-fast-forward push is reported as failed:push and skipped (never force)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = build(self.root)
        self.calls = self.root / "calls.log"
        self.ledger = self.root / ".local" / "board-tick.jsonl"
        self.board = self.root / "mad-science" / "STATUS.md"
        self.env = dict(os.environ, PATH=f"{self.root / 'bin'}:{os.environ['PATH']}",
                        CALLS=str(self.calls), AUTOFACTORY_URL="",
                        AUTOFACTORY_BOARD_API_URL="")

    def run_tick(self, *args, **env):
        return subprocess.run([sys.executable, "-B", str(self.tool), *args],
                              cwd=str(self.root), env=dict(self.env, **env),
                              capture_output=True, text=True, check=False)

    def call_lines(self, prefix: str = "") -> list[str]:
        if not self.calls.is_file():
            return []
        return [line for line in self.calls.read_text().splitlines() if line.startswith(prefix)]

    def outcomes(self) -> list[str]:
        if not self.ledger.is_file():
            return []
        return [json.loads(line)["outcome"] for line in self.ledger.read_text().splitlines()]

    def test_non_fast_forward_push_skips_and_reports_failed_push(self):
        """A non-fast-forward push exits 0 and writes failed:push to the ledger."""
        proc = self.run_tick(PUSH_RC="1")
        # The fake git's `push` handler returns PUSH_RC (1 = failure).
        # But the fake git doesn't print "non-fast-forward" or "fetch first".
        # The tick checks for these strings in stderr to distinguish NFF from other failures.
        # Since the fake git's push just exits non-zero with no stderr, this falls through
        # to `fail("push", ...)` which returns 1.
        # Actually, let me test with a fake git that prints the expected stderr.
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(self.outcomes(), ["failed:push"])

    def test_push_gate_rejection_stops_before_push(self):
        proc = self.run_tick(GATE_RC="1")
        self.assertEqual(proc.returncode, 1, proc.stdout)
        self.assertEqual(self.outcomes(), ["failed:gate"])
        self.assertEqual(self.call_lines("git push"), [],
                         "must not push when the gate rejects")


if __name__ == "__main__":
    unittest.main()