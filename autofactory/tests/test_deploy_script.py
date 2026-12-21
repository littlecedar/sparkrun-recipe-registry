# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
"""`bin/autofactory-deploy`: dry-run report, refusals, self-check, and the fenced drain.

The `--apply` tests drive the real script against a stub API server, a stub
`systemctl`, and a throwaway origin. One of them mutates the world the way the
2026-12-08 incident did: a stage run starts after the pause, inside the
poll-then-restart window, and the script must abort the restart and name it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "bin" / "autofactory-deploy"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "deploy-test",
    "GIT_AUTHOR_EMAIL": "deploy-test@example.invalid",
    "GIT_COMMITTER_NAME": "deploy-test",
    "GIT_COMMITTER_EMAIL": "deploy-test@example.invalid",
}


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
        env=dict(os.environ, **GIT_ENV),
    )
    return proc.stdout.strip()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:  # keep the test output clean
        return

    def _send(self, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server contract
        state = self.server.state  # type: ignore[attr-defined]
        if self.path == "/api/health":
            self._send({"ok": True})
        elif self.path == "/api/status":
            worktree = state.get("worktree") or {
                "head": state["head"], "state": "clean",
            }
            self._send({
                "scheduler_paused": state["paused"],
                "scheduler": {
                    "paused": state["paused"],
                    "last_change": state["last_change"],
                },
                "worktree": worktree,
            })
        elif self.path == "/api/scheduled-tasks":
            self._send({"tasks": state["tasks"], "deploy": None})
        else:
            self._send({})

    def do_POST(self) -> None:  # noqa: N802 - http.server contract
        state = self.server.state  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or 0)
        payload: dict = {}
        if length:
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {}
        state["actors"].append(payload.get("actor"))
        state["reasons"].append(payload.get("reason"))
        if self.path == "/api/scheduler/pause":
            if state.get("state_dir") is not None:
                marker = Path(state["state_dir"]) / "deploy-in-progress.json"
                state["marker_at_pause"] = (
                    json.loads(marker.read_text(encoding="utf-8"))
                    if marker.exists() else None
                )
            state["paused"] = True
            state["pauses"] += 1
            state["last_change"] = {
                "action": "pause",
                "actor": state.get("pause_timeout_actor") or payload.get("actor"),
                "reason": payload.get("reason"),
            }
            state["pause_event"].set()
            if state.get("pause_timeout_s"):
                time.sleep(float(state["pause_timeout_s"]))
                try:
                    self._send({"paused": True, "actor": payload.get("actor")})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            self._send({"paused": True, "actor": payload.get("actor")})
        elif self.path == "/api/scheduler/resume":
            state["paused"] = False
            state["resumes"] += 1
            state["last_change"] = {
                "action": "resume",
                "actor": payload.get("actor"),
                "reason": payload.get("reason"),
            }
            self._send({"paused": False, "actor": payload.get("actor")})
        else:
            self._send({})


class StubAPI:
    def __init__(self, head: str) -> None:
        self.state = {
            "paused": False, "head": head, "pauses": 0, "resumes": 0,
            "pause_event": threading.Event(),
            "last_change": None, "actors": [], "reasons": [],
            "state_dir": None, "marker_at_pause": None, "worktree": None,
            "pause_timeout_s": None, "pause_timeout_actor": None,
            "tasks": [{
                "name": "deploy-check", "enabled": True,
                "next_run_at": time.time() + 3600,
            }],
        }
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.state = self.state  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class DeployFixture:
    """A bare origin plus a deployed clone of it, on branch main."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.seed = root / "seed"
        self.origin = root / "origin.git"
        self.dest = root / "dest"
        self.state = root / "state"
        self.home = root / "home"
        self.state.mkdir()
        self.home.mkdir()
        self.seed.mkdir()
        git(self.seed, "init", "--quiet", "-b", "main")
        (self.seed / "autofactory" / "autofactory").mkdir(parents=True)
        (self.seed / "autofactory" / "uv.lock").write_text("version = 1\n", encoding="utf-8")
        (self.seed / "autofactory" / "autofactory" / "db.py").write_text(
            "SCHEMA_VERSION = 12\n", encoding="utf-8"
        )
        git(self.seed, "add", "-A")
        git(self.seed, "commit", "--quiet", "-m", "seed")
        subprocess.run(["git", "init", "--quiet", "--bare", str(self.origin)],
                       check=True, capture_output=True)
        git(self.seed, "remote", "add", "origin", str(self.origin))
        git(self.seed, "push", "--quiet", "origin", "main")
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.dest)],
                       check=True, capture_output=True, env=dict(os.environ, **GIT_ENV))
        git(self.dest, "checkout", "--quiet", "main")

    def advance(self, lock: str | None = "version = 2\n") -> str:
        if lock is None:
            (self.seed / "autofactory" / "autofactory" / "db.py").write_text(
                "SCHEMA_VERSION = 12\n# advance\n", encoding="utf-8"
            )
        else:
            (self.seed / "autofactory" / "uv.lock").write_text(lock, encoding="utf-8")
        git(self.seed, "commit", "--quiet", "-am", "advance")
        git(self.seed, "push", "--quiet", "origin", "main")
        return git(self.seed, "rev-parse", "HEAD")

    def init_state(self, schema: int = 12) -> None:
        db = sqlite3.connect(self.state / "factory.db")
        db.execute("create table if not exists schema_migrations (version integer)")
        db.execute("insert into schema_migrations values (?)", (schema,))
        db.execute(
            "create table if not exists stage_runs "
            "(id text, item_id text, stage text, status text, started_at text, run_kind text)"
        )
        db.commit()
        db.close()

    def add_run(
        self,
        run_id: str,
        *,
        offset_s: int = 30,
        status: str = "running",
        run_kind: str = "stage",
    ) -> None:
        when = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + offset_s))
        when = when + ".000000Z"
        db = sqlite3.connect(self.state / "factory.db")
        db.execute(
            "insert into stage_runs values (?, 'item-x', 'verifying', ?, ?, ?)",
            (run_id, status, when, run_kind),
        )
        db.commit()
        db.close()

    def head(self) -> str:
        return git(self.dest, "rev-parse", "HEAD")

    def run(self, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        base = dict(
            os.environ,
            HOME=str(self.home),
            AUTOFACTORY_DEPLOY_DIR=str(self.dest),
            AUTOFACTORY_DEPLOY_STATE_DIR=str(self.state),
            AUTOFACTORY_DEPLOY_HEALTH_URL="http://127.0.0.1:9/api/health",
            AUTOFACTORY_DEPLOY_API="http://127.0.0.1:9/api",
            AUTOFACTORY_DEPLOY_PORTS="",
            AUTOFACTORY_DEPLOY_DRAIN_SECONDS="30",
            AUTOFACTORY_DEPLOY_POLL_SECONDS="1",
            AUTOFACTORY_DEPLOY_SETTLE_SECONDS="0",
        )
        base.update(env or {})
        return subprocess.run(
            [str(SCRIPT), *args], capture_output=True, text=True, timeout=120, env=base,
        )


class DeployScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fx = DeployFixture(Path(self._tmp.name))

    def test_dry_run_reports_pause_drain_forward_restart_resume(self) -> None:
        before = self.fx.head()
        self.fx.advance()
        self.fx.init_state()
        self.fx.add_run("run-live", offset_s=-60)
        proc = self.fx.run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("commits behind: 1", proc.stdout)
        self.assertIn("lock changed:   yes", proc.stdout)
        self.assertIn("live stage runs: 1", proc.stdout)
        self.assertIn("dry-run: would pause, drain 1 live stage run(s) to a fence-proven zero", proc.stdout)
        self.assertIn("uv sync --frozen", proc.stdout)
        self.assertIn("restart both units, verify, resume the scheduler", proc.stdout)
        self.assertEqual(self.fx.head(), before, "dry-run moved HEAD")

    def test_dry_run_no_resume_flag_keeps_scheduler_paused(self) -> None:
        self.fx.advance()
        proc = self.fx.run("--dry-run", "--no-resume")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("leave the scheduler paused", proc.stdout)

    def test_dry_run_is_up_to_date(self) -> None:
        proc = self.fx.run("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("already at origin/main", proc.stdout)
        self.assertNotIn("dry-run: would", proc.stdout)

    def test_refuses_dirty_deployed_tree(self) -> None:
        before = self.fx.head()
        self.fx.advance()
        (self.fx.dest / "autofactory" / "uv.lock").write_text("local edit\n", encoding="utf-8")
        proc = self.fx.run("--apply")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("dirty", proc.stderr)
        self.assertEqual(self.fx.head(), before)

    def test_untracked_files_are_reported_not_refused(self) -> None:
        before = self.fx.head()
        self.fx.advance(lock=None)
        (self.fx.dest / "scratch").mkdir()
        (self.fx.dest / "scratch" / "note.txt").write_text("keep\n", encoding="utf-8")
        proc = self.fx.run()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("untracked files: 1", proc.stdout)
        self.assertIn("dry-run: would pause", proc.stdout)
        self.assertEqual(self.fx.head(), before)

    def test_apply_with_prior_pause_and_untracked_collision_updates_and_stays_paused(
        self,
    ) -> None:
        self.fx.init_state()
        (self.fx.seed / "recipes" / "ling").mkdir(parents=True)
        (self.fx.seed / "recipes" / "ling" / "README.md").write_text(
            "tracked lane\n", encoding="utf-8"
        )
        git(self.fx.seed, "add", "-A")
        git(self.fx.seed, "commit", "--quiet", "-m", "add ling lane")
        git(self.fx.seed, "push", "--quiet", "origin", "main")
        new = git(self.fx.seed, "rev-parse", "HEAD")
        (self.fx.dest / "recipes" / "ling").mkdir(parents=True)
        (self.fx.dest / "recipes" / "ling" / "README.md").write_text(
            "stub\n", encoding="utf-8"
        )
        (self.fx.dest / "recipes" / "mellum").mkdir(parents=True)
        (self.fx.dest / "recipes" / "mellum" / "README.md").write_text(
            "keep me\n", encoding="utf-8"
        )
        state_file = self.fx.state / "scheduler-state.json"
        state_file.write_text(json.dumps({
            "actor": "tui", "reason": "queue viewer", "paused": True,
            "at": "2026-12-09T00:02:42.442932Z", "source": "tui",
        }), encoding="utf-8")
        before_state = state_file.read_bytes()
        api = self._paused_api(new, "tui", "queue viewer",
                               "2026-12-09T00:02:42.442932Z")
        api.state["worktree"] = {
            "head": new[:7], "state": "dirty", "tracked_dirty": False,
            "untracked_count": 1,
        }
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("already paused by tui (queue viewer); left untouched", proc.stdout)
        self.assertIn("untracked collisions: 1", proc.stdout)
        self.assertIn("untracked: moved recipes/ling/README.md ->", proc.stdout)
        self.assertIn("PASS:", proc.stdout)
        self.assertEqual(self.fx.head(), new)
        self.assertEqual((self.fx.dest / "recipes" / "ling" / "README.md").read_text(
            encoding="utf-8"), "tracked lane\n")
        self.assertEqual((self.fx.dest / "recipes" / "mellum" / "README.md").read_text(
            encoding="utf-8"), "keep me\n")
        moved = list((self.fx.state / "deploy-untracked").glob(
            "*/recipes/ling/README.md"))
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0].read_text(encoding="utf-8"), "stub\n")
        self.assertEqual(api.state["pauses"], 0)
        self.assertEqual(api.state["resumes"], 0)
        self.assertEqual(api.state["actors"], [])
        self.assertTrue(api.state["paused"])
        self.assertEqual(state_file.read_bytes(), before_state)
        record = json.loads((self.fx.state / "deploy-state.json").read_text(
            encoding="utf-8"))
        self.assertEqual(record["deployed_head"], new)
        self.assertEqual(record["drain"]["prior_paused"], "true")
        self.assertEqual(record["drain"]["prior_actor"], "tui")
        self.assertEqual(record["drain"]["prior_reason"], "queue viewer")

    def test_verify_refuses_tracked_dirt_after_restart(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        api.state["worktree"] = {
            "head": new[:7], "state": "dirty", "tracked_dirty": True,
            "tracked_count": 1,
        }
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("worktree has tracked modifications", proc.stderr)

    def test_refuses_off_main_checkout(self) -> None:
        git(self.fx.dest, "checkout", "--quiet", "-b", "side")
        proc = self.fx.run("--apply")
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("branch main", proc.stderr)

    def test_self_check_proves_the_ordered_steps(self) -> None:
        proc = self.fx.run("--self-check")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for line in (
            "PASS: self-check resume-after-verify: "
            "pause drain fast-forward restart verify record-state resume",
            "PASS: self-check prior-paused-stays-paused: "
            "pause drain fast-forward restart verify record-state",
            "PASS: self-check own-leftover-pause-resumes: "
            "pause drain fast-forward restart verify record-state resume",
            "PASS: self-check no-resume-flag: "
            "pause drain fast-forward restart verify record-state",
            "PASS: self-check lock-change-sync-order: "
            "pause drain fast-forward sync restart verify record-state resume",
            "PASS: self-check fence-breach-aborts-before-restart: pause",
            "PASS: self-check post-restart-audit-records-and-resumes: "
            "pause drain fast-forward restart record-state resume",
            "PASS: self-check post-restart-audit-prior-paused: "
            "pause drain fast-forward restart record-state",
            "PASS: self-check post-restart-audit-no-resume: "
            "pause drain fast-forward restart record-state",
        ):
            self.assertIn(line, proc.stdout)

    def _apply_env(self, api: StubAPI, systemctl_log: Path) -> dict[str, str]:
        stub_dir = Path(self._tmp.name) / "bin"
        stub_dir.mkdir(exist_ok=True)
        stub = stub_dir / "systemctl"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$*" >> "$SYSTEMCTL_LOG"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return {
            "PATH": f"{stub_dir}:{os.environ['PATH']}",
            "SYSTEMCTL_LOG": str(systemctl_log),
            "AUTOFACTORY_DEPLOY_API": f"{api.base}/api",
            "AUTOFACTORY_DEPLOY_HEALTH_URL": f"{api.base}/api/health",
        }

    def test_apply_restarts_only_after_a_fence_effective_zero(self) -> None:
        self.fx.init_state()
        old = self.fx.head()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        api.state["state_dir"] = self.fx.state
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        marker = api.state["marker_at_pause"]
        self.assertIsNotNone(marker, "the pause was posted without an in-progress marker")
        self.assertEqual((marker["from_sha"], marker["to_sha"]), (old, new))
        self.assertEqual(marker["drain_bound_s"], 30)
        self.assertGreater(marker["pid"], 0)
        self.assertTrue(marker["fence_at"])
        self.assertFalse(
            (self.fx.state / "deploy-in-progress.json").exists(),
            "the in-progress marker survived a completed window",
        )
        self.assertIn("drain: 0 live stage runs on two consecutive polls, fence proven", proc.stdout)
        self.assertIn("PASS:", proc.stdout)
        self.assertIn("timer=next@", proc.stdout)
        calls = log.read_text(encoding="utf-8")
        self.assertIn("daemon-reload", calls)
        self.assertIn("restart autofactory-logs.service autofactory.service", calls)
        state = json.loads((self.fx.state / "deploy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["deployed_head"], new)
        self.assertTrue(state["recorded_at"])
        self.assertEqual(api.state["pauses"], 1)
        self.assertEqual(api.state["resumes"], 1)

    def test_pause_and_resume_use_the_deploy_actor(self) -> None:
        self.fx.init_state()
        old = self.fx.head()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            api.state["actors"], ["autofactory-deploy", "autofactory-deploy"]
        )
        pause_reason, resume_reason = api.state["reasons"]
        self.assertIn("autofactory-deploy: drain before restart", pause_reason)
        self.assertIn(f"{old[:12]}->{new[:12]}", pause_reason)
        self.assertEqual(resume_reason, "autofactory-deploy: activation complete")
        self.assertIn("resume: scheduler resumed", proc.stdout)

    def test_pause_timeout_confirms_attributed_pause_and_continues_drain(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        api.state["pause_timeout_s"] = 5.4
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "pause: pause request timed out; scheduler state confirms the deploy's "
            "pause; continuing drain",
            proc.stdout,
        )
        self.assertIn("PASS:", proc.stdout)
        self.assertEqual(api.state["pauses"], 1)
        self.assertEqual(api.state["resumes"], 1)
        state = json.loads(
            (self.fx.state / "deploy-state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(state["deployed_head"], new)
        self.assertFalse((self.fx.state / "deploy-in-progress.json").exists())

    def test_pause_timeout_without_deploy_attribution_refuses_restart(self) -> None:
        self.fx.init_state()
        old = self.fx.head()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        api.state["pause_timeout_s"] = 5.4
        api.state["pause_timeout_actor"] = "operator"
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            "pause request timed out and the scheduler state does not confirm "
            "an autofactory-deploy pause; refusing to restart",
            proc.stdout,
        )
        self.assertEqual(api.state["resumes"], 0)
        self.assertEqual(self.fx.head(), old)
        self.assertFalse(log.exists(), "a non-deploy pause timeout restarted the daemon")

    def test_a_human_pause_taken_during_the_drain_is_not_resumed(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"

        def hand_over() -> None:
            api.state["pause_event"].wait(timeout=10)
            time.sleep(0.3)
            api.state["last_change"] = {
                "action": "pause", "actor": "operator", "reason": "operator hold",
            }

        thread = threading.Thread(target=hand_over, daemon=True)
        thread.start()
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        thread.join(timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "resume: refused: the pause in force was set by 'operator'", proc.stdout
        )
        self.assertEqual(api.state["resumes"], 0, "lifted a human pause")
        self.assertTrue(api.state["paused"], "the human's pause did not survive the deploy")

    def test_apply_clears_a_pending_marker(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        pending = self.fx.state / "deploy-pending.json"
        pending.write_text(
            json.dumps(
                {
                    "deployed_head": "a" * 40,
                    "main_head": new,
                    "detected_at": "2026-12-08T00:00:00.000000Z",
                }
            ),
            encoding="utf-8",
        )
        cached = self.fx.state / "deploy-remote-main.json"
        cached.write_text(
            json.dumps(
                {"main_head": new, "checked_at": "2026-12-08T00:00:00.000000Z"}
            ),
            encoding="utf-8",
        )
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(pending.exists(), "the pending marker survived the deploy")
        self.assertFalse(cached.exists(), "the cached remote head survived the deploy")

    def test_up_to_date_apply_records_state(self) -> None:
        api = StubAPI(head=self.fx.head())
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("already at origin/main", proc.stdout)
        state = json.loads((self.fx.state / "deploy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["deployed_head"], self.fx.head())
        self.assertFalse(log.exists(), "an up-to-date apply must not touch systemd")

    def test_up_to_date_apply_clears_its_own_leftover_pause(self) -> None:
        """The retry after an aborted window finds the new head deployed; only the pause remains."""
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        at = "2026-12-10T06:18:00.000000Z"
        self._prior_pause("autofactory-deploy", reason, at)
        api = self._paused_api(self.fx.head(), "autofactory-deploy", reason, at)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "pause: leftover from an aborted deploy "
            f"(actor=autofactory-deploy, at={at}, reason={reason}); will clear it on success",
            proc.stdout,
        )
        self.assertIn("resume: cleared the deploy's leftover pause", proc.stdout)
        self.assertIn("PASS: already at origin/main", proc.stdout)
        self.assertEqual(api.state["pauses"], 0)
        self.assertEqual(api.state["resumes"], 1)
        self.assertFalse(api.state["paused"], "an up-to-date apply left its own pause in force")
        self.assertFalse(log.exists(), "an up-to-date apply must not touch systemd")

    def test_up_to_date_apply_leaves_a_human_pause(self) -> None:
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        self._prior_pause("tui", reason)
        api = self._paused_api(self.fx.head(), "tui", reason)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("leftover from an aborted deploy", proc.stdout)
        self.assertNotIn("cleared the deploy's leftover pause", proc.stdout)
        self.assertIn("PASS: already at origin/main", proc.stdout)
        self.assertEqual(api.state["resumes"], 0)
        self.assertTrue(api.state["paused"], "an up-to-date apply lifted a human pause")

    def test_up_to_date_dry_run_reports_the_leftover_resume(self) -> None:
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        self._prior_pause("autofactory-deploy", reason)
        api = self._paused_api(self.fx.head(), "autofactory-deploy", reason)
        proc = self.fx.run(env={"AUTOFACTORY_DEPLOY_API": f"{api.base}/api"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("dry-run: would resume the deploy's leftover pause", proc.stdout)
        self.assertIn("PASS: already at origin/main", proc.stdout)
        self.assertEqual(api.state["resumes"], 0)
        self.assertTrue(api.state["paused"], "a dry run lifted the pause")

    def test_verify_fails_when_the_deploy_check_task_is_absent(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        api.state["tasks"] = []
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("scheduled task deploy-check: missing", proc.stderr)
        self.assertNotIn("PASS:", proc.stdout)
        self.assertIn("FAIL: verification failed", proc.stdout)

    def test_prior_operator_pause_is_not_rewritten(self) -> None:
        self.fx.init_state()
        state_file = self.fx.state / "scheduler-state.json"
        state_file.write_text(json.dumps({
            "actor": "tui", "reason": "queue viewer", "paused": True,
            "at": "2026-12-09T00:02:42.442932Z", "source": "api",
        }), encoding="utf-8")
        before_state = state_file.read_bytes()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        api.state["paused"] = True
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("already paused by tui (queue viewer); left untouched", proc.stdout)
        self.assertIn("PASS:", proc.stdout)
        self.assertEqual(api.state["pauses"], 0, "the deploy posted a pause the operator already held")
        self.assertEqual(api.state["resumes"], 0, "resumed a pause it did not create")
        self.assertEqual(api.state["actors"], [], "posted a request against a pause it did not create")
        self.assertEqual(state_file.read_bytes(), before_state, "operator pause state was rewritten")
        record = json.loads((self.fx.state / "deploy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(record["deployed_head"], new)
        self.assertTrue(record["drain"]["fence_at"])
        self.assertEqual(record["drain"]["prior_paused"], "true")
        self.assertEqual(record["drain"]["prior_actor"], "tui")
        self.assertEqual(record["drain"]["prior_reason"], "queue viewer")

    def _prior_pause(self, actor: str, reason: str,
                     at: str = "2026-12-10T06:18:00.000000Z") -> None:
        (self.fx.state / "scheduler-state.json").write_text(json.dumps({
            "actor": actor, "reason": reason, "paused": True, "at": at, "source": "api",
        }), encoding="utf-8")

    def _paused_api(self, new: str, actor: str, reason: str,
                    at: str = "2026-12-10T06:18:00.000000Z") -> StubAPI:
        api = StubAPI(head=new)
        api.state["paused"] = True
        api.state["last_change"] = {
            "action": "pause", "actor": actor, "reason": reason, "at": at,
        }
        self.addCleanup(api.close)
        return api

    def test_leftover_deploy_pause_is_resumed_after_success(self) -> None:
        """An aborted window's own pause must not strand the factory paused forever."""
        self.fx.init_state()
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        at = "2026-12-10T06:18:00.000000Z"
        self._prior_pause("autofactory-deploy", reason, at)
        new = self.fx.advance(lock=None)
        api = self._paused_api(new, "autofactory-deploy", reason, at)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            "pause: leftover from an aborted deploy "
            f"(actor=autofactory-deploy, at={at}, reason={reason}); will clear it on success",
            proc.stdout,
        )
        self.assertEqual(api.state["pauses"], 0, "posted a pause over its own leftover")
        self.assertEqual(api.state["resumes"], 1)
        self.assertFalse(api.state["paused"], "leftover deploy pause survived a successful window")

    def test_leftover_deploy_pause_survives_an_aborted_window(self) -> None:
        self.fx.init_state()
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        self._prior_pause("autofactory-deploy", reason)
        new = self.fx.advance(lock=None)
        api = self._paused_api(new, "autofactory-deploy", reason)
        log = Path(self._tmp.name) / "systemctl.log"
        proc_env = self._apply_env(api, log)
        proc_env["AUTOFACTORY_DEPLOY_SETTLE_SECONDS"] = "4"

        def spawn() -> None:
            time.sleep(1.0)
            self.fx.add_run("run-leftover-1", offset_s=30)

        thread = threading.Thread(target=spawn, daemon=True)
        thread.start()
        proc = self.fx.run("--apply", env=proc_env)
        thread.join(timeout=10)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("fence breach: run=run-leftover-1", proc.stdout)
        self.assertIn("will clear it on success", proc.stdout)
        self.assertFalse(log.exists(), "restarted despite the fence breach")
        self.assertEqual(api.state["pauses"], 0)
        self.assertEqual(api.state["resumes"], 0)
        self.assertTrue(api.state["paused"], "aborted window lifted its leftover pause")

    def test_a_human_pause_with_a_deploy_like_reason_is_not_resumed(self) -> None:
        """The actor gate holds: a deploy-shaped reason on a human pause proves nothing."""
        self.fx.init_state()
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        self._prior_pause("tui", reason)
        new = self.fx.advance(lock=None)
        api = self._paused_api(new, "tui", reason)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("leftover from an aborted deploy", proc.stdout)
        self.assertIn("resume: skipped (no-resume=0, scheduler was paused=true)", proc.stdout)
        self.assertEqual(api.state["resumes"], 0, "lifted a human pause with a deploy-like reason")
        self.assertTrue(api.state["paused"])

    def test_dry_run_plans_to_clear_its_own_leftover_pause(self) -> None:
        self.fx.advance(lock=None)
        reason = "autofactory-deploy: drain before restart " + "a" * 12 + "->" + "b" * 12
        self._prior_pause("autofactory-deploy", reason)
        api = self._paused_api(self.fx.head(), "autofactory-deploy", reason)
        proc = self.fx.run(env={"AUTOFACTORY_DEPLOY_API": f"{api.base}/api"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("will clear it on success", proc.stdout)
        self.assertIn("resume the scheduler", proc.stdout)

    def test_a_live_triage_run_holds_the_drain(self) -> None:
        """A triage turn is live work: the drain must wait for it, not restart over it."""
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        self.fx.add_run("triage-live-1", offset_s=-60, status="triage", run_kind="triage")
        proc = self.fx.run(
            "--apply",
            env=dict(self._apply_env(api, log), AUTOFACTORY_DEPLOY_DRAIN_SECONDS="5"),
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("still live at the 5s drain bound", proc.stdout)
        self.assertFalse(log.exists(), "restarted while a triage turn was live")
        self.assertEqual(api.state["resumes"], 0)

    def test_a_triage_run_starting_after_the_fence_aborts(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc_env = self._apply_env(api, log)
        proc_env["AUTOFACTORY_DEPLOY_SETTLE_SECONDS"] = "4"

        def spawn() -> None:
            api.state["pause_event"].wait(timeout=10)
            time.sleep(1.0)
            self.fx.add_run("triage-race-1", offset_s=30, status="triage", run_kind="triage")

        thread = threading.Thread(target=spawn, daemon=True)
        thread.start()
        proc = self.fx.run("--apply", env=proc_env)
        thread.join(timeout=10)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("fence breach: run=triage-race-1", proc.stdout)
        self.assertFalse(log.exists(), "restarted over a triage turn that started after the pause")

    def test_a_live_watch_turn_does_not_hold_the_drain(self) -> None:
        """A watch decision turn holds no item transition; the drain ignores it."""
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        self.fx.add_run("watch-live-1", offset_s=-60, run_kind="watch")
        proc = self.fx.run("--apply", env=self._apply_env(api, log))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("drain: 0 live stage runs on two consecutive polls, fence proven", proc.stdout)
        self.assertIn("PASS:", proc.stdout)
        self.assertIn("restart autofactory-logs.service autofactory.service",
                      log.read_text(encoding="utf-8"))
        self.assertEqual(api.state["resumes"], 1)

    def test_live_stage_and_triage_runs_still_hold_the_drain(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        self.fx.add_run("stage-live-1", offset_s=-60)
        self.fx.add_run("triage-live-2", offset_s=-60, status="triage", run_kind="triage")
        proc = self.fx.run(
            "--apply",
            env=dict(self._apply_env(api, log), AUTOFACTORY_DEPLOY_DRAIN_SECONDS="5"),
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("2 stage run(s) still live at the 5s drain bound", proc.stdout)
        self.assertFalse(log.exists(), "restarted over live dispatch work")
        self.assertEqual(api.state["resumes"], 0)

    def test_a_watch_decision_turn_after_the_fence_is_not_a_breach(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc_env = self._apply_env(api, log)
        proc_env["AUTOFACTORY_DEPLOY_SETTLE_SECONDS"] = "4"

        def spawn() -> None:
            api.state["pause_event"].wait(timeout=10)
            time.sleep(1.0)  # inside the poll-then-restart window
            self.fx.add_run("watch-race-1", offset_s=30, run_kind="watch")

        thread = threading.Thread(target=spawn, daemon=True)
        thread.start()
        proc = self.fx.run("--apply", env=proc_env)
        thread.join(timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("fence breach: run=watch-race-1", proc.stdout)
        self.assertIn(
            "note: 1 watch decision turn(s) started after the pause (not a dispatch breach)",
            proc.stdout,
        )
        self.assertIn("PASS:", proc.stdout)
        self.assertIn("restart", log.read_text(encoding="utf-8"))
        self.assertEqual(api.state["resumes"], 1)

    def _restart_writes_a_stage_run(self, api: StubAPI, log: Path) -> dict[str, str]:
        """A systemctl stub that logs, and on restart inserts a post-pause stage run."""
        stub_dir = Path(self._tmp.name) / "bin"
        stub_dir.mkdir(exist_ok=True)
        stub = stub_dir / "systemctl"
        stub.write_text(
            "#!/usr/bin/env bash\n"
            'printf \'%s\\n\' "$*" >> "$SYSTEMCTL_LOG"\n'
            'case "$*" in\n'
            "  *restart*)\n"
            '    python3 - "$FACTORY_DB" <<\'PY\'\n'
            "import sqlite3, sys, time\n"
            'when = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() + 30))\n'
            'db = sqlite3.connect(sys.argv[1])\n'
            'db.execute("insert into stage_runs values (?, \'item-x\', \'verifying\', '
            "'running', ?, 'stage')\", (\"run-post-1\", when + \".000000Z\"))\n"
            "db.commit()\n"
            "PY\n"
            "    ;;\n"
            "esac\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return {
            "PATH": f"{stub_dir}:{os.environ['PATH']}",
            "SYSTEMCTL_LOG": str(log),
            "FACTORY_DB": str(self.fx.state / "factory.db"),
            "AUTOFACTORY_DEPLOY_API": f"{api.base}/api",
            "AUTOFACTORY_DEPLOY_HEALTH_URL": f"{api.base}/api/health",
        }

    def test_a_post_restart_audit_breach_records_the_head_and_resumes(self) -> None:
        """The 05:36 window: the restart landed, the audit failed, nothing recorded."""
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        pending = self.fx.state / "deploy-pending.json"
        pending.write_text(
            json.dumps({"deployed_head": "a" * 40, "main_head": new,
                        "detected_at": "2026-12-14T05:00:00.000000Z"}),
            encoding="utf-8",
        )
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._restart_writes_a_stage_run(api, log))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("fence breach: run=run-post-1", proc.stdout)
        self.assertIn(
            f"warning: post-restart audit failed after {new[:12]} went live; "
            "recording the activated head and restoring the pause state found",
            proc.stdout,
        )
        self.assertNotIn("PASS:", proc.stdout)
        state = json.loads((self.fx.state / "deploy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["deployed_head"], new)
        self.assertFalse(pending.exists(), "the abort left the pending marker behind")
        self.assertEqual(api.state["resumes"], 1)
        self.assertFalse(api.state["paused"], "the aborted window left the scheduler paused")

    def test_a_post_restart_audit_breach_keeps_a_prior_pause(self) -> None:
        self.fx.init_state()
        reason = "operator hold"
        self._prior_pause("tui", reason)
        new = self.fx.advance(lock=None)
        api = self._paused_api(new, "tui", reason)
        log = Path(self._tmp.name) / "systemctl.log"
        proc = self.fx.run("--apply", env=self._restart_writes_a_stage_run(api, log))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("fence breach: run=run-post-1", proc.stdout)
        state = json.loads((self.fx.state / "deploy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["deployed_head"], new)
        self.assertEqual(api.state["resumes"], 0, "lifted a pause the deploy did not set")
        self.assertTrue(api.state["paused"])

    def test_apply_aborts_when_a_run_starts_after_the_fence(self) -> None:
        self.fx.init_state()
        new = self.fx.advance(lock=None)
        api = StubAPI(head=new)
        self.addCleanup(api.close)
        log = Path(self._tmp.name) / "systemctl.log"
        proc_env = self._apply_env(api, log)
        proc_env["AUTOFACTORY_DEPLOY_SETTLE_SECONDS"] = "4"

        def spawn() -> None:
            api.state["pause_event"].wait(timeout=10)
            time.sleep(1.0)  # inside the poll-then-restart window
            self.fx.add_run("run-race-1", offset_s=30)

        thread = threading.Thread(target=spawn, daemon=True)
        thread.start()
        proc = self.fx.run("--apply", env=proc_env)
        thread.join(timeout=10)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("fence breach: run=run-race-1", proc.stdout)
        self.assertIn("the dispatch fence did not hold, restart aborted", proc.stdout)
        self.assertNotIn("PASS:", proc.stdout)
        self.assertFalse(log.exists(), "the restart ran despite the fence breach")
        self.assertEqual(api.state["pauses"], 1)
        self.assertEqual(api.state["resumes"], 0, "resumed after an aborted apply")
        self.assertFalse(
            (self.fx.state / "deploy-in-progress.json").exists(),
            "an aborted window left its in-progress marker behind",
        )


if __name__ == "__main__":
    unittest.main()