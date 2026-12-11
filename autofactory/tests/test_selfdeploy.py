"""``self-deploy``: update and restart a paused queue with no outside help.

Every case stubs the deploy child (``deploy_runner``), so no test runs the real
script; the assertions are the argv, the row outcome, the state file counts and
the recorded events.
"""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from autofactory.config import SelfDeployConfig
from autofactory.db import FactoryDB
from autofactory.deploy import DEPLOY_IN_PROGRESS_FILE_NAME, write_deploy_pending
from autofactory.scheduled import ScheduledContext, ScheduledTaskRunner
from autofactory.selfdeploy import run_self_deploy

DEPLOYED = "a" * 40
MAIN = "b" * 40
NOW = 1000.0


class _Clock:
    def __init__(self, value: float = NOW) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value


class _Child:
    """The stub deploy child: records argv and reports a canned exit."""

    def __init__(self, returncode: int = 0, output: str = "PASS: deployed\n") -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode
        self.output = output

    def __call__(self, argv, log_path: Path, timeout_s: float):
        self.calls.append(list(argv))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(self.output, encoding="utf-8")
        return SimpleNamespace(returncode=self.returncode, stdout=self.output, stderr="")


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
        child: _Child | None = None,
        deployed: str = DEPLOYED,
        script: Path | None = None,
        cfg: SelfDeployConfig | None = None,
    ) -> ScheduledContext:
        self.pause["paused"] = paused
        return ScheduledContext(
            db=self.db,
            state_dir=self.root,
            repo_dir=None,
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

    def _pending(self) -> None:
        write_deploy_pending(self.marker, DEPLOYED, MAIN, "2026-12-11T00:00:00Z")

    def _failed_events(self) -> list:
        return self.db.list_recent_events(
            entity_type="scheduled_task",
            entity_id="self-deploy",
            event_type="self_deploy_failed",
        )

    def test_paused_and_pending_invokes_apply_once(self) -> None:
        self._pending()
        child = _Child()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(child.calls, [[str(self.script), "--apply"]])
        self.assertEqual(result.outcome, "ok")
        self.assertIn("updated aaaaaaaaaaaa->bbbbbbbbbbbb", result.detail)
        self.assertIn("deployed head aaaaaaaaaaaa", result.detail)
        self.assertIn("last attempt 1970-01-01T00:16:40Z", result.detail)

        # The head is done: a second check must not spawn the deploy again.
        second = run_self_deploy(self._ctx(child=child))
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(second.outcome, "ok")

    def test_not_paused_does_not_invoke(self) -> None:
        self._pending()
        child = _Child()
        result = run_self_deploy(self._ctx(paused=False, child=child))

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "refused")
        self.assertIn("not paused", result.detail)

    def test_no_pending_does_not_invoke(self) -> None:
        child = _Child()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "in_sync")
        self.assertIn("no pending update", result.detail)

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
        child = _Child()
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
        child = _Child()
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(len(child.calls), 1)
        self.assertEqual(result.outcome, "ok")

    def test_failure_backs_off_then_retries(self) -> None:
        self._pending()
        child = _Child(returncode=1, output="begin\nFAIL: drain bound reached\n")
        cfg = SelfDeployConfig(deploy_script=str(self.script), retry_after_s=900)

        first = run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(first.outcome, "failed")
        self.assertIn("failed: FAIL: drain bound reached", first.detail)

        self.clock.value = NOW + 60
        second = run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(len(child.calls), 1)
        self.assertEqual(second.outcome, "refused")
        self.assertIn("backing off until", second.detail)

        self.clock.value = NOW + 901
        third = run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(len(child.calls), 2)
        self.assertEqual(third.outcome, "failed")

    def test_cap_records_the_event_and_stops(self) -> None:
        self._pending()
        child = _Child(returncode=1, output="begin\nFAIL: verify failed\n")
        cfg = SelfDeployConfig(
            deploy_script=str(self.script), retry_after_s=0, max_attempts_per_head=3
        )
        for _ in range(3):
            run_self_deploy(self._ctx(child=child, cfg=cfg))
            self.clock.value += 1
        self.assertEqual(len(child.calls), 3)

        capped = run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(len(child.calls), 3)
        self.assertEqual(capped.outcome, "refused")
        self.assertIn("3/3 attempts used", capped.detail)

        events = self._failed_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "scheduled_task")
        self.assertEqual(events[0].payload["head"], MAIN)
        self.assertEqual(events[0].payload["attempts"], 3)
        self.assertIn("FAIL: verify failed", events[0].payload["last_lines"])

        # Recorded once: further checks stay quiet and never spawn again.
        run_self_deploy(self._ctx(child=child, cfg=cfg))
        self.assertEqual(len(self._failed_events()), 1)
        self.assertEqual(len(child.calls), 3)

    def test_precondition_refusal_is_refused_not_failed(self) -> None:
        self._pending()
        child = _Child(
            returncode=2,
            output="autofactory-deploy: deployed checkout is dirty; refusing\n",
        )
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(result.outcome, "refused")
        self.assertIn("refused: autofactory-deploy: deployed checkout is dirty", result.detail)

    def test_success_leaves_the_pause_as_the_script_left_it(self) -> None:
        self._pending()
        child = _Child(
            output="pause: already paused by operator (maintenance); left untouched\n"
            "PASS: bbbbbbbbbbbb health=200\n"
        )
        result = run_self_deploy(self._ctx(child=child))

        self.assertEqual(result.outcome, "ok")
        self.assertTrue(self.pause["paused"], "the task must never resume a pause itself")
        self.assertIn("updated", result.detail)

    def test_a_landed_deploy_is_recorded_after_the_restart(self) -> None:
        self._pending()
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
        child = _Child()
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

    def test_a_missing_script_is_refused(self) -> None:
        self._pending()
        child = _Child()
        result = run_self_deploy(
            self._ctx(child=child, script=self.root / "nope" / "autofactory-deploy")
        )

        self.assertEqual(child.calls, [])
        self.assertEqual(result.outcome, "refused")
        self.assertIn("deploy script missing", result.detail)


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
