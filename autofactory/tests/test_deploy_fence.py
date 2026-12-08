"""Deploy-pending fence: marker round-trip, dispatch refusal, health, fail-closed.

Each guard carries a mutation control: removing the marker (or the guard it
protects) makes the same assertion fail, so the test is not passing on the
absence of the condition it claims to detect.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest import mock

from autofactory import health
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.deploy import (
    DEPLOY_PENDING_FILE_NAME,
    DEPLOY_STATE_FILE_NAME,
    DeployCheckError,
    DeployFence,
    check_deploy_pending,
    read_deploy_pending,
    read_deploy_state,
)
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.scheduler import REQUIRED_PIPELINE_STAGES, FactoryScheduler

DEPLOYED = "a" * 40
MAIN = "b" * 40
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _scheduler(db: FactoryDB, pending_path: Path | None) -> FactoryScheduler:
    return FactoryScheduler(
        db,
        stage_handlers={stage: (lambda _item: None) for stage in REQUIRED_PIPELINE_STAGES},
        deploy_pending_path=pending_path,
    )


def _write_pending(path: Path, deployed: str = DEPLOYED, main: str = MAIN) -> None:
    path.write_text(
        json.dumps(
            {
                "deployed_head": deployed,
                "main_head": main,
                "detected_at": "2026-12-08T00:00:00.000000Z",
            }
        ),
        encoding="utf-8",
    )


class DeployCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def _state(self, head: str = DEPLOYED) -> None:
        (self.state / DEPLOY_STATE_FILE_NAME).write_text(
            json.dumps({"deployed_head": head, "recorded_at": "2026-12-08T00:00:00Z"}),
            encoding="utf-8",
        )

    @staticmethod
    def _runner(head: str = MAIN, *, returncode: int = 0):
        def runner(*_args, **_kwargs):
            return SimpleNamespace(
                returncode=returncode,
                stdout=f"{head}\trefs/heads/main\n" if returncode == 0 else "",
                stderr="ls-remote boom" if returncode else "",
            )

        return runner

    def test_marker_round_trip(self) -> None:
        pending = self.state / DEPLOY_PENDING_FILE_NAME
        self.assertFalse(read_deploy_pending(pending).pending)
        _write_pending(pending)
        fence = read_deploy_pending(pending)
        self.assertTrue(fence.pending)
        self.assertEqual((fence.deployed_head, fence.main_head), (DEPLOYED, MAIN))
        self.assertEqual(fence.detected_at, "2026-12-08T00:00:00.000000Z")
        self.assertEqual(fence.error, "")

    def test_check_writes_the_marker_when_main_moved(self) -> None:
        self._state()
        fence = check_deploy_pending(
            self.state, self.repo, runner=self._runner(MAIN)
        )
        self.assertTrue(fence.pending)
        on_disk = json.loads((self.state / DEPLOY_PENDING_FILE_NAME).read_text())
        self.assertEqual(
            (on_disk["deployed_head"], on_disk["main_head"]), (DEPLOYED, MAIN)
        )
        self.assertTrue(on_disk["detected_at"])

    def test_check_clears_the_marker_when_deployed_covers_main(self) -> None:
        self._state(MAIN)
        pending = self.state / DEPLOY_PENDING_FILE_NAME
        _write_pending(pending)
        fence = check_deploy_pending(self.state, self.repo, runner=self._runner(MAIN))
        self.assertFalse(fence.pending)
        self.assertFalse(pending.exists(), "a stale marker survived a matching check")

    def test_missing_state_fails_closed_with_a_named_error_marker(self) -> None:
        with self.assertRaises(DeployCheckError) as ctx:
            check_deploy_pending(self.state, self.repo, runner=self._runner(MAIN))
        self.assertIn(DEPLOY_STATE_FILE_NAME, str(ctx.exception))
        fence = read_deploy_pending(self.state / DEPLOY_PENDING_FILE_NAME)
        self.assertTrue(fence.pending)
        self.assertIn(DEPLOY_STATE_FILE_NAME, fence.error)

    def test_malformed_state_is_not_mistaken_for_a_head(self) -> None:
        (self.state / DEPLOY_STATE_FILE_NAME).write_text("{not json", encoding="utf-8")
        with self.assertRaises(DeployCheckError):
            read_deploy_state(self.state / DEPLOY_STATE_FILE_NAME)
        with self.assertRaises(DeployCheckError):
            check_deploy_pending(self.state, self.repo, runner=self._runner(MAIN))

    def test_remote_failure_keeps_an_existing_marker(self) -> None:
        self._state(DEPLOYED)
        pending = self.state / DEPLOY_PENDING_FILE_NAME
        _write_pending(pending)
        before = pending.read_text(encoding="utf-8")
        with self.assertRaises(DeployCheckError):
            check_deploy_pending(
                self.state, self.repo, runner=self._runner(returncode=1)
            )
        self.assertEqual(pending.read_text(encoding="utf-8"), before)

    def test_remote_failure_writes_nothing_without_a_marker(self) -> None:
        """Control for the previous test: the failure path itself does not create one."""
        self._state(DEPLOYED)
        with self.assertRaises(DeployCheckError):
            check_deploy_pending(
                self.state, self.repo, runner=self._runner(returncode=1)
            )
        self.assertFalse((self.state / DEPLOY_PENDING_FILE_NAME).exists())


class DeployCheckCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.cfg = SimpleNamespace(
            app=SimpleNamespace(
                paths=SimpleNamespace(state_dir=self.state, repo_dir=self.root / "repo")
            )
        )
        (self.state / DEPLOY_STATE_FILE_NAME).write_text(
            json.dumps({"deployed_head": DEPLOYED, "recorded_at": "now"}),
            encoding="utf-8",
        )

    def _run(self, remote: str) -> tuple[int, str]:
        buf = io.StringIO()
        with mock.patch(
            "autofactory.config.load_factory_config", return_value=self.cfg
        ), mock.patch("autofactory.deploy.remote_main_head", return_value=remote):
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["deploy", "check"])
        return rc, buf.getvalue().strip()

    def test_check_exits_zero_up_to_date(self) -> None:
        rc, out = self._run(DEPLOYED)
        self.assertEqual(rc, 0)
        self.assertIn("up to date", out)
        self.assertEqual(len(out.splitlines()), 1, "the command must print one line")

    def test_check_exits_one_and_writes_the_marker_when_pending(self) -> None:
        rc, out = self._run(MAIN)
        self.assertEqual(rc, 1)
        self.assertIn(f"deployed {DEPLOYED[:12]}", out)
        self.assertIn(f"main {MAIN[:12]}", out)
        self.assertTrue((self.state / DEPLOY_PENDING_FILE_NAME).exists())

    def test_check_exits_two_when_it_cannot_prove(self) -> None:
        (self.state / DEPLOY_STATE_FILE_NAME).unlink()
        rc, out = self._run(MAIN)
        self.assertEqual(rc, 2)
        self.assertIn("cannot prove", out)
        self.assertTrue(read_deploy_pending(self.state / DEPLOY_PENDING_FILE_NAME).error)


class SchedulerFenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.pending = Path(self._td.name) / DEPLOY_PENDING_FILE_NAME
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Must wait for the deploy",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )

    def test_dispatch_is_refused_with_the_stable_reason(self) -> None:
        _write_pending(self.pending)
        report = _scheduler(self.db, self.pending).tick()
        self.assertFalse(report.paused)
        self.assertTrue(report.deploy_pending)
        self.assertEqual(report.skipped_reasons, {self.item.id: "deploy_pending"})
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.QUEUED)

    def test_control_without_the_marker_dispatches_the_same_item(self) -> None:
        """Mutation control: remove the marker guard and the refusal disappears."""
        report = _scheduler(self.db, self.pending).tick()
        self.assertFalse(report.deploy_pending)
        self.assertEqual(report.dispatched, (self.item.id,))
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.RUNNING)

    def test_merge_repair_queueing_still_runs_under_the_fence(self) -> None:
        _write_pending(self.pending)
        sched = _scheduler(self.db, self.pending)
        with mock.patch.object(sched, "_merge_queue_pass") as merge_pass:
            report = sched.tick()
        self.assertTrue(report.deploy_pending)
        merge_pass.assert_called_once()

    def test_pause_control_still_fences_merge_queueing(self) -> None:
        sched = _scheduler(self.db, self.pending)
        sched.pause(actor="operator", reason="maintenance")
        with mock.patch.object(sched, "_merge_queue_pass") as merge_pass:
            report = sched.tick()
        self.assertTrue(report.paused)
        merge_pass.assert_not_called()

    def test_malformed_marker_fails_closed_with_the_error_named(self) -> None:
        self.pending.write_text("{broken", encoding="utf-8")
        report = _scheduler(self.db, self.pending).tick()
        self.assertTrue(report.deploy_pending)
        self.assertIn(DEPLOY_PENDING_FILE_NAME, report.deploy_error)
        self.assertEqual(report.skipped_reasons, {self.item.id: "deploy_pending"})
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.QUEUED)

    def test_control_absent_marker_is_not_an_error(self) -> None:
        report = _scheduler(self.db, self.pending).tick()
        self.assertFalse(report.deploy_pending)
        self.assertEqual(report.deploy_error, "")
        self.assertEqual(report.dispatched, (self.item.id,))


class DeployHealthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.item = self.db.create_item(
            kind=ItemKind.MODEL, title="Old queued work", stage=Stage.FIT_ASSESSMENT
        )
        self.db._conn().execute(
            "UPDATE items SET updated_at = ? WHERE id = ?",
            ("2026-12-06T10:00:00.000000Z", self.item.id),
        )

    def test_deploy_pending_is_never_counted_as_starvation(self) -> None:
        fence = DeployFence(
            pending=True,
            deployed_head=DEPLOYED,
            main_head=MAIN,
            detected_at="2026-12-08T00:00:00Z",
        )
        snap = health.snapshot(self.db, now=time.time() + 100000.0, deploy_fence=fence)
        waits = {row["item_id"]: row for row in snap["waiting_items"]}
        self.assertEqual(waits[self.item.id]["reason"], "deploy_pending")
        self.assertFalse(waits[self.item.id]["starved"])
        self.assertEqual(snap["starved_items"], [])
        self.assertEqual(snap["deploy"]["deployed_head"], DEPLOYED)

    def test_control_the_same_old_item_starves_without_the_fence(self) -> None:
        """Mutation control: the no-starvation assertion can fail on the same input."""
        snap = health.snapshot(self.db, now=time.time() + 100000.0)
        waits = {row["item_id"]: row for row in snap["waiting_items"]}
        self.assertEqual(waits[self.item.id]["reason"], "waiting_for_free_slot")
        self.assertTrue(waits[self.item.id]["starved"])
        self.assertEqual(
            [row["item_id"] for row in snap["starved_items"]], [self.item.id]
        )

    def test_malformed_marker_makes_health_unhealthy_and_names_the_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / DEPLOY_PENDING_FILE_NAME
            bad.write_text("{broken", encoding="utf-8")
            snap = health.snapshot(self.db, deploy_fence=read_deploy_pending(bad))
        self.assertTrue(snap["unhealthy"])
        self.assertIn("deploy fence error", snap["banner"])
        self.assertIn(DEPLOY_PENDING_FILE_NAME, snap["banner"])

    def test_control_a_valid_marker_is_not_unhealthy(self) -> None:
        fence = DeployFence(
            pending=True,
            deployed_head=DEPLOYED,
            main_head=MAIN,
            detected_at="2026-12-08T00:00:00Z",
        )
        snap = health.snapshot(self.db, deploy_fence=fence)
        self.assertFalse(snap["unhealthy"])
        self.assertIn(
            f"update pending: deployed {DEPLOYED[:12]}, main {MAIN[:12]}",
            snap["banner"],
        )


class ApiSurfaceTests(unittest.TestCase):
    def test_status_and_health_carry_the_pending_heads(self) -> None:
        from autofactory.api import FactoryAPI

        with tempfile.TemporaryDirectory() as td:
            pending = Path(td) / DEPLOY_PENDING_FILE_NAME
            _write_pending(pending)
            db = FactoryDB(":memory:")
            db.initialize()
            self.addCleanup(db.close)
            api = FactoryAPI(db, scheduler=_scheduler(db, pending))
            status = api.get_status()
            self.assertEqual(status["deploy"]["deployed_head"], DEPLOYED)
            health_snap = api.get_health()
            self.assertIn(
                f"update pending: deployed {DEPLOYED[:12]}, main {MAIN[:12]}",
                health_snap["banner"],
            )


class SystemdUnitTests(unittest.TestCase):
    def test_timer_is_hourly_and_runs_the_check_command(self) -> None:
        timer = (PROJECT_ROOT / "systemd" / "autofactory-deploy-check.timer").read_text()
        service = (PROJECT_ROOT / "systemd" / "autofactory-deploy-check.service").read_text()
        self.assertIn("OnCalendar=hourly", timer)
        self.assertIn("WantedBy=timers.target", timer)
        self.assertIn("autofactory deploy check", service)
        self.assertIn("WorkingDirectory=%h/.local/share/autofactory/code", service)


if __name__ == "__main__":
    unittest.main()
