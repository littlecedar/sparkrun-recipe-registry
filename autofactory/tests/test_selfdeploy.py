"""``self-deploy``: update and restart a paused or idle queue with no outside help.

Every case stubs the unit launcher (``deploy_runner``) except the launcher's
own tests, which put a fake ``systemd-run`` on ``PATH``; the assertions are the
argv, the recorded unit, the row outcome, the state file counts and the
recorded events.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
from typing import Callable
import unittest
from unittest import mock

from autofactory.config import SelfDeployConfig
from autofactory.db import FactoryDB
from autofactory.deploy import DEPLOY_IN_PROGRESS_FILE_NAME, write_deploy_pending
from autofactory.models import ItemKind, Stage
from autofactory.scheduled import ScheduledContext, ScheduledTaskRunner
from autofactory.selfdeploy import (
    NO_MANAGER_REASON,
    UNIT_PREFIX,
    DeployLaunch,
    run_self_deploy,
)

DEPLOYED = "a" * 40
MAIN = "b" * 40
NOW = 1000.0


class _Clock:
    def __init__(self, value: float = NOW) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class _Launcher:
    """The stub unit launcher: records argv and the unit it was asked to start."""

    def __init__(self, started: bool = True, reason: str = "") -> None:
        self.calls: list[tuple[list[str], str]] = []
        self.started = started
        self.reason = reason

    def __call__(self, argv, unit: str) -> DeployLaunch:
        self.calls.append((list(argv), unit))
        if not self.started:
            return DeployLaunch(unit="", started=False, reason=self.reason)
        return DeployLaunch(unit=unit, started=True)


class SelfDeployTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = FactoryDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.clock = _Clock()
        self.marker = self.root / "deploy-pending.json"
        self.script = self.root / "bin" / "autofactory-deploy"
        self.script.parent.mkdir()
        self.script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.pause = {"paused": True}

    def _ctx(
        self,
        *,
        paused: bool = True,
        child: _Launcher | None = None,
        deployed: str = DEPLOYED,
        script: Path | None = None,
        cfg: SelfDeployConfig | None = None,
        repo_dir: Path | None = None,
    ) -> ScheduledContext:
        self.pause["paused"] = paused
        return ScheduledContext(
            db=self.db,
            state_dir=self.root,
            repo_dir=repo_dir,
            remote="origin",
            base_branch="main",
            deployed_head=deployed,
            origin_tip=lambda: MAIN,
            worktree=lambda: {},
            clock=self.clock,
            paused=lambda: self.pause["paused"],
            self_deploy=cfg
            or SelfDeployConfig(deploy_script=str(script or self.script)),
            deploy_runner=child,
        )

    def _repo_with_commits(
        self,
    ) -> tuple[Path, str, Callable[[str, str], str]]:
        origin = self.root / "origin.git"
        work = self.root / "git-work"
        subprocess.run(
            ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(origin)],
            check=True,
        )
        subprocess.run(["git", "clone", "--quiet", str(origin), str(work)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@local")):
            subprocess.run(["git", "-C", str(work), "config", key, value], check=True)

        def commit(path: str, text: str) -> str:
            target = work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", path], check=True)
            subprocess.run(
                ["git", "-C", str(work), "commit", "--quiet", "-m", path], check=True
            )
            subprocess.run(
                ["git", "-C", str(work), "push", "--quiet", "origin", "main"], check=True
            )
            return subprocess.run(
                ["git", "-C", str(work), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()

        initial = commit("autofactory/autofactory/code.py", "x = 1\n")
        return work, initial, commit

    def _pending(self) -> None:
        write_deploy_pending(self.marker, DEPLOYED, MAIN, "2026-12-11T00:00:00Z")

    def _state(self) -> dict:
        return json.loads((self.root / "self-deploy.json").read_text(encoding="utf-8"))

    def _failed_events(self) -> list:
        return self.db.list_recent_events(
            entity_type="scheduled_task",
            entity_id="self-deploy",
            event_type="self_deploy_failed",
        )

    def _record(self, head: str) -> None:
        (self.root / "deploy-state.json").write_text(
            json.dumps({"deployed_head": head, "recorded_at": "2026-12-14T05:00:00Z"}),
            encoding="utf-8",
        )

    def _cached_remote(self, head: str) -> None:
        (self.root / "deploy-remote-main.json").write_text(
            json.dumps({"main_head": head, "checked_at": "2026-12-14T05:30:00Z"}),
            encoding="utf-8",
        )

    def _stale_events(self) -> list:
        return self.db.list_recent_events(
            entity_type="scheduled_task",
            entity_id="self-deploy",
            event_type="self_deploy_record_stale",
        )

    def _live_run(self, status: str = "running") -> str:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="live turn", stage=Stage.PERFORMANCE_ASSESSMENT
        )
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
            status=status,
        )
        return run.id

    def test_paused_and_pending_starts_one_unit_with_its_name_recorded(self) -> None:
        self._pending()
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(len(child.calls), 1)
        argv, unit = child.calls[0]
        self.assertEqual(argv, [str(self.script), "--apply"])
        self.assertTrue(unit.startswith(UNIT_PREFIX))
        self.assertEqual(self._state()["unit"], unit)
        self.assertEqual(result.outcome, "ok")
        self.assertIn(f"started {unit}", result.detail)
        self.assertIn("deployed head aaaaaaaaaaaa", result.detail)
        self.assertIn("last attempt 1970-01-01T00:16:40Z", result.detail)

        # A detached unit's outcome is unknown here, so the next tick inside the
        # backoff window must not start a second one.
        second = run_self_deploy(self._ctx(child=child))
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(second.outcome, "refused")
        self.assertIn("backing off until", second.detail)

    def test_the_started_unit_retries_once_the_backoff_has_passed(self) -> None:
        self._pending()
        child = _Launcher()
        run_self_deploy(self._ctx(child=child))
        self.clock.value = NOW + 901
        run_self_deploy(self._ctx(child=child))
        self.assertEqual(len(child.calls), 2)
        self.assertEqual(self._state()["attempts"], 2)

    def test_a_unit_that_cannot_start_is_refused_with_its_reason(self) -> None:
        self._pending()
        child = _Launcher(started=False, reason=NO_MANAGER_REASON)
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "refused")
        self.assertIn(f"refused: {NO_MANAGER_REASON}", result.detail)
        self.assertEqual(self._state()["outcome"], "refused")
        self.assertNotIn("attempts", self._state())

    def test_pending_and_unpaused_with_no_live_run_launches_the_deploy(self) -> None:
        self._pending()
        child = _Launcher()
        result = run_self_deploy(self._ctx(paused=False, child=child))

        self.assertEqual(len(child.calls), 1)
        argv, unit = child.calls[0]
        self.assertEqual(argv, [str(self.script), "--apply"])
        self.assertTrue(unit.startswith(UNIT_PREFIX))
        self.assertEqual(result.outcome, "ok")
        self.assertIn(f"started {unit}", result.detail)

    def test_paused_with_a_live_run_still_launches_the_deploy(self) -> None:
        self._pending()
        self._live_run()
        child = _Launcher()
        result = run_self_deploy(self._ctx(paused=True, child=child))

        self.assertEqual(len(child.calls), 1, "the deploy script owns the drain")
        self.assertEqual(child.calls[0][0], [str(self.script), "--apply"])
        self.assertEqual(result.outcome, "ok")
        self.assertTrue(self.pause["paused"], "the task must never resume a pause itself")

    def test_scheduled_runner_runs_self_deploy_while_paused(self) -> None:
        from dataclasses import replace as _replace

        db = FactoryDB(str(self.root / "scheduled.db"))
        db.initialize()
        self.addCleanup(db.close)
        self._pending()
        child = _Launcher()
        ctx = _replace(self._ctx(paused=True, child=child), db=db)
        db.ensure_scheduled_task(
            "self-deploy", "Update while paused", interval_s=300, timeout_s=3600
        )
        runner = ScheduledTaskRunner(
            db, ctx, registry=lambda: {"self-deploy": run_self_deploy}
        )
        self.addCleanup(runner.stop)
        self.assertEqual(runner.pass_due(), ["self-deploy"])
        deadline = time.time() + 5.0
        while not child.calls and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(child.calls[0][0], [str(self.script), "--apply"])
        self.assertTrue(self.pause["paused"])

    def test_pending_and_unpaused_with_a_live_run_launches_the_deploy(self) -> None:
        self._pending()
        self._live_run()
        child = _Launcher()
        result = run_self_deploy(self._ctx(paused=False, child=child))

        self.assertEqual(len(child.calls), 1, "the deploy script owns the drain")
        self.assertEqual(child.calls[0][0], [str(self.script), "--apply"])
        self.assertEqual(result.outcome, "ok")

    def test_a_live_run_does_not_block_a_stale_attempting_retry(self) -> None:
        self._pending()
        (self.root / "self-deploy.json").write_text(
            json.dumps(
                {
                    "head": MAIN,
                    "old_head": DEPLOYED,
                    "attempts": 1,
                    "attempt_at": "2026-12-14T05:00:00Z",
                    "attempt_epoch": NOW - 5000.0,
                    "unit": "autofactory-selfdeploy-old",
                    "outcome": "attempting",
                    "detail": "attempt 1/3: started autofactory-selfdeploy-old",
                }
            ),
            encoding="utf-8",
        )
        self._live_run()
        child = _Launcher()
        result = run_self_deploy(self._ctx(paused=False, child=child))

        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "ok")
        state = self._state()
        self.assertEqual(state["outcome"], "attempting")
        self.assertEqual(state["attempts"], 2)

    def test_pending_and_unpaused_with_an_unfinished_interrupted_run_launches(self) -> None:
        self._pending()
        self._live_run(status="interrupted")
        child = _Launcher()
        result = run_self_deploy(self._ctx(paused=False, child=child))

        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "ok")

    def test_no_pending_does_not_invoke(self) -> None:
        child = _Launcher()
        for paused in (True, False):
            result = run_self_deploy(self._ctx(paused=paused, child=child))
            self.assertEqual(result.outcome, "in_sync")
            self.assertIn("no pending update", result.detail)
        self.assertEqual(child.calls, [])

    def test_docs_only_advance_is_in_sync_without_restart_and_keeps_provenance(self) -> None:
        work, deployed, commit = self._repo_with_commits()
        docs = commit("README.md", "docs only\n")
        self._record(deployed)
        child = _Launcher()
        result = run_self_deploy(
            self._ctx(paused=False, deployed=deployed, child=child, repo_dir=work)
        )
        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "in_sync")
        self.assertIn("no pending update", result.detail)
        self.assertIn(deployed[:12], result.detail)
        self.assertEqual(
            json.loads((self.root / "deploy-state.json").read_text())["deployed_head"],
            deployed,
        )
        cache = json.loads((self.root / "deploy-remote-main.json").read_text())
        self.assertEqual(cache["deployed_head"], deployed)
        self.assertEqual(cache["main_head"], docs)
        self.assertFalse(cache["pending"])
        self.assertIn("no deploy-relevant", cache["reason"])

    def test_stale_marker_for_docs_only_advance_does_not_launch(self) -> None:
        work, deployed, commit = self._repo_with_commits()
        docs = commit("recipes/explore/example.yaml", "recipe: true\n")
        self._record(deployed)
        write_deploy_pending(
            self.marker, deployed, docs, "2026-12-21T00:00:00Z"
        )
        child = _Launcher()
        result = run_self_deploy(
            self._ctx(deployed=deployed, child=child, repo_dir=work)
        )
        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "in_sync")

    def test_deploy_relevant_advance_launches_deploy_and_records_heads(self) -> None:
        work, deployed, commit = self._repo_with_commits()
        code = commit("autofactory/autofactory/code.py", "x = 2\n")
        self._record(deployed)
        child = _Launcher()
        result = run_self_deploy(
            self._ctx(paused=False, deployed=deployed, child=child, repo_dir=work)
        )
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "ok")
        state = self._state()
        self.assertEqual(state["head"], code)
        self.assertEqual(state["old_head"], deployed)
        self.assertIn(f"({deployed[:12]}->{code[:12]})", result.detail)

    def test_a_cleared_marker_with_a_stale_record_still_deploys(self) -> None:
        """The 05:36 window cleared the marker before the head was recorded."""
        (self.root / "deploy-state.json").write_text(
            json.dumps({"deployed_head": DEPLOYED, "recorded_at": "2026-12-14T05:00:00Z"}),
            encoding="utf-8",
        )
        (self.root / "deploy-remote-main.json").write_text(
            json.dumps({"main_head": MAIN, "checked_at": "2026-12-14T05:30:00Z"}),
            encoding="utf-8",
        )
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child))
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "ok")
        self.assertIn(f"({DEPLOYED[:12]}->{MAIN[:12]})", result.detail)

    def test_an_equal_revision_with_no_marker_is_in_sync(self) -> None:
        (self.root / "deploy-state.json").write_text(
            json.dumps({"deployed_head": MAIN, "recorded_at": "2026-12-14T05:00:00Z"}),
            encoding="utf-8",
        )
        (self.root / "deploy-remote-main.json").write_text(
            json.dumps({"main_head": MAIN, "checked_at": "2026-12-14T05:30:00Z"}),
            encoding="utf-8",
        )
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child))
        self.assertEqual(result.outcome, "in_sync")
        self.assertEqual(child.calls, [])

    def test_a_live_deploy_window_blocks_the_attempt(self) -> None:
        self._pending()
        (self.root / DEPLOY_IN_PROGRESS_FILE_NAME).write_text(
            json.dumps(
                {
                    "fence_at": "2026-12-11T00:00:00.000000Z",
                    "from_sha": DEPLOYED,
                    "to_sha": MAIN,
                    "drain_bound_s": 2700,
                    "pid": 1,  # init is alive on every host
                }
            ),
            encoding="utf-8",
        )
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "refused")
        self.assertIn("deploy window is in progress", result.detail)

    def test_a_dead_windows_marker_does_not_block_recovery(self) -> None:
        self._pending()
        (self.root / DEPLOY_IN_PROGRESS_FILE_NAME).write_text(
            json.dumps(
                {
                    "fence_at": "2026-12-11T00:00:00.000000Z",
                    "drain_bound_s": 2700,
                    "pid": 2**31 - 1,
                }
            ),
            encoding="utf-8",
        )
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "ok")

    def test_failure_state_backs_off_then_retries(self) -> None:
        self._pending()
        (self.root / "self-deploy.json").write_text(
            json.dumps(
                {
                    "head": MAIN,
                    "attempts": 1,
                    "attempt_at": "1970-01-01T00:16:40Z",
                    "attempt_epoch": NOW,
                    "outcome": "failed",
                    "detail": "failed: drain bound reached",
                }
            ),
            encoding="utf-8",
        )
        child = _Launcher()
        cfg = SelfDeployConfig(deploy_script=str(self.script), retry_after_s=900)

        second = run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(child.calls, [])
        self.assertEqual(second.outcome, "refused")
        self.assertIn("backing off until", second.detail)

        self.clock.value = NOW + 901
        third = run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(third.outcome, "ok")
        self.assertEqual(self._state()["attempts"], 2)

    def test_cap_records_the_event_and_stops(self) -> None:
        self._pending()
        (self.root / "self-deploy.json").write_text(
            json.dumps(
                {
                    "head": MAIN,
                    "attempts": 3,
                    "attempt_at": "1970-01-01T00:16:40Z",
                    "attempt_epoch": NOW - 1000,
                    "outcome": "attempting",
                    "unit": f"{UNIT_PREFIX}19700101T001640Z",
                    "detail": "attempt 3/3: started unit",
                }
            ),
            encoding="utf-8",
        )
        child = _Launcher()
        cfg = SelfDeployConfig(
            deploy_script=str(self.script), retry_after_s=0, max_attempts_per_head=3
        )
        capped = run_self_deploy(self._ctx(child=child, cfg=cfg))

        self.assertEqual(child.calls, [])
        self.assertEqual(capped.outcome, "refused")
        self.assertIn("3/3 attempts used", capped.detail)

        events = self._failed_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "scheduled_task")
        self.assertEqual(events[0].payload["head"], MAIN)
        self.assertEqual(events[0].payload["attempts"], 3)
        self.assertEqual(
            events[0].payload["unit"], f"{UNIT_PREFIX}19700101T001640Z"
        )

        # Recorded once: further checks stay quiet and never start a unit.
        run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(len(self._failed_events()), 1)
        self.assertEqual(child.calls, [])

    def test_a_start_never_resumes_the_pause_itself(self) -> None:
        self._pending()
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(result.outcome, "ok")
        self.assertTrue(self.pause["paused"], "the task must never resume a pause itself")

    def test_a_landed_deploy_is_recorded_after_the_restart(self) -> None:
        self._pending()
        self._record(MAIN)
        self._cached_remote(MAIN)
        (self.root / "self-deploy.json").write_text(
            json.dumps(
                {
                    "head": MAIN,
                    "old_head": DEPLOYED,
                    "attempts": 1,
                    "attempt_at": "2026-12-11T00:01:00Z",
                    "attempt_epoch": NOW - 60,
                    "outcome": "attempting",
                }
            ),
            encoding="utf-8",
        )
        child = _Launcher()
        with self.assertLogs("autofactory.selfdeploy", level="INFO") as logs:
            result = run_self_deploy(self._ctx(child=child, deployed=MAIN))

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "ok")
        self.assertIn("updated aaaaaaaaaaaa->bbbbbbbbbbbb", result.detail)
        self.assertTrue(
            any(
                "self-deploy: updated aaaaaaaaaaaa->bbbbbbbbbbbb; deployed head "
                "bbbbbbbbbbbb" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_the_early_return_with_a_stale_record_launches_instead_of_returning(
        self,
    ) -> None:
        # The window restarted onto MAIN and died before the script recorded it:
        # the state says updated, the record still names the old head, and the
        # script's already-at-main branch is the only repair.
        self._record(DEPLOYED)
        self._cached_remote(MAIN)
        (self.root / "self-deploy.json").write_text(
            json.dumps({"head": MAIN, "old_head": DEPLOYED, "outcome": "updated"}),
            encoding="utf-8",
        )
        child = _Launcher()
        first = run_self_deploy(self._ctx(child=child, deployed=MAIN))

        self.assertEqual(len(child.calls), 1)
        self.assertEqual(child.calls[0][0], [str(self.script), "--apply"])
        self.assertEqual(first.outcome, "ok")
        self.assertIn("attempt 1/3", first.detail)
        self.assertNotIn("updated ", first.detail)
        events = self._stale_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(
            events[0].payload,
            {
                "running_head": MAIN,
                "recorded_head": DEPLOYED,
                "target_head": MAIN,
                "reason": "the running head has no matching deploy-state record",
            },
        )

        # The next tick backs off the started unit; the guard fired once.
        second = run_self_deploy(self._ctx(child=child, deployed=MAIN))
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(second.outcome, "refused")
        self.assertIn("backing off until", second.detail)
        self.assertNotIn("updated ", second.detail)
        self.assertEqual(len(self._stale_events()), 1)

    def test_a_clean_record_returns_without_launching(self) -> None:
        # The fence still says pending; the record and the cache prove the
        # running head is deployed, so the landed update is reported, not run.
        self._pending()
        self._record(MAIN)
        self._cached_remote(MAIN)
        (self.root / "self-deploy.json").write_text(
            json.dumps({"head": MAIN, "old_head": DEPLOYED, "outcome": "updated"}),
            encoding="utf-8",
        )
        child = _Launcher()
        result = run_self_deploy(self._ctx(child=child, deployed=MAIN))

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "ok")
        self.assertIn("updated aaaaaaaaaaaa->bbbbbbbbbbbb", result.detail)
        self.assertEqual(self._stale_events(), [])

    def test_a_missing_script_is_refused(self) -> None:
        self._pending()
        child = _Launcher()
        result = run_self_deploy(
            self._ctx(child=child, script=self.root / "nope" / "autofactory-deploy")
        )

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "refused")
        self.assertIn("deploy script missing", result.detail)


class DefaultLauncherTests(unittest.TestCase):
    """The real launcher: a fake ``systemd-run`` on PATH, no waiting on the unit."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = FactoryDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.clock = _Clock()
        self.marker = self.root / "deploy-pending.json"
        self.script = self.root / "bin" / "autofactory-deploy"
        self.script.parent.mkdir()
        self.script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        write_deploy_pending(self.marker, DEPLOYED, MAIN, "2026-12-11T00:00:00Z")
        self.bin = self.root / "stub-bin"
        self.bin.mkdir()
        self.argv_file = self.root / "systemd-run-argv"

    def _fake_systemd_run(self, body: str) -> None:
        path = self.bin / "systemd-run"
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

    def _ctx(self) -> ScheduledContext:
        return ScheduledContext(
            db=self.db,
            state_dir=self.root,
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head=DEPLOYED,
            origin_tip=lambda: MAIN,
            worktree=lambda: {},
            clock=self.clock,
            paused=lambda: True,
            self_deploy=SelfDeployConfig(deploy_script=str(self.script)),
            deploy_runner=None,
        )

    def _env(self, **extra: str) -> dict[str, str]:
        env = dict(os.environ)
        env["PATH"] = f"{self.bin}{os.pathsep}{env.get('PATH', '')}"
        env.update(extra)
        return env

    def test_starts_the_exact_transient_unit_argv_without_waiting(self) -> None:
        self._fake_systemd_run(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$@\" > {self.argv_file}\n"
            "sleep 5\n"
        )
        started = time.monotonic()
        with mock.patch.dict(
            os.environ, self._env(XDG_RUNTIME_DIR=str(self.root)), clear=True
        ):
            result = run_self_deploy(self._ctx())
        elapsed = time.monotonic() - started

        self.assertEqual(result.outcome, "ok")
        self.assertLess(elapsed, 2.0, "the launcher must not wait for the unit")
        deadline = time.monotonic() + 2.0
        while not self.argv_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        argv = self.argv_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(argv[:5], ["--user", argv[1], "--collect", "--quiet", "--"])
        self.assertTrue(argv[1].startswith(f"--unit={UNIT_PREFIX}"))
        self.assertEqual(argv[5:], [str(self.script), "--apply"])
        state = json.loads((self.root / "self-deploy.json").read_text(encoding="utf-8"))
        self.assertEqual(state["unit"], argv[1].removeprefix("--unit="))
        self.assertEqual(state["outcome"], "attempting")

    def test_no_user_manager_refuses_instead_of_running_in_process(self) -> None:
        # Empty PATH: no systemd-run anywhere; XDG_RUNTIME_DIR deliberately unset.
        empty = self.root / "empty-bin"
        empty.mkdir()
        env = {"PATH": str(empty), "HOME": os.environ.get("HOME", str(self.root))}
        with mock.patch.dict(os.environ, env, clear=True):
            result = run_self_deploy(self._ctx())

        self.assertEqual(result.outcome, "refused")
        self.assertIn(f"refused: {NO_MANAGER_REASON}", result.detail)
        state = json.loads((self.root / "self-deploy.json").read_text(encoding="utf-8"))
        self.assertEqual(state["outcome"], "refused")
        self.assertNotIn("attempts", state)


class SelfDeploySeedingTests(unittest.TestCase):
    """The row follows ``[scheduler.self_deploy]``: interval on seed, enabled every start."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = FactoryDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.initialize()
        self.base = ScheduledContext(
            db=self.db,
            state_dir=self.root,
            repo_dir=None,
            remote="origin",
            base_branch="main",
            deployed_head="",
            origin_tip=lambda: "",
            worktree=lambda: {},
        )

    def _seed(self, cfg: SelfDeployConfig) -> list[str]:
        runner = ScheduledTaskRunner(
            self.db,
            replace(self.base, self_deploy=cfg),
            registry=lambda: {"self-deploy": run_self_deploy},
        )
        self.addCleanup(runner.stop)
        return runner.ensure_seeded()

    def _row(self):
        return self.db.require_scheduled_task("self-deploy")

    def test_ships_enabled_at_the_configured_interval(self) -> None:
        self.assertEqual(self._seed(SelfDeployConfig()), ["self-deploy"])
        row = self._row()
        self.assertTrue(row.enabled)
        self.assertEqual(row.interval_s, 300)
        self.assertEqual(row.timeout_s, 3600)

    def test_enabled_follows_the_config_on_every_start(self) -> None:
        self._seed(SelfDeployConfig())
        self.assertEqual(self._seed(SelfDeployConfig(enabled=False)), [])
        self.assertFalse(self._row().enabled)
        self._seed(SelfDeployConfig(enabled=True))
        self.assertTrue(self._row().enabled)

    def test_interval_is_floored_and_set_on_seed(self) -> None:
        self._seed(SelfDeployConfig(interval_s=120))
        self.assertEqual(self._row().interval_s, 120)
