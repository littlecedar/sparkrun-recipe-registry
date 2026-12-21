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
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from autofactory import health
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.deploy import (
    DEPLOY_IN_PROGRESS_FILE_NAME,
    DEPLOY_PENDING_FILE_NAME,
    DEPLOY_REMOTE_FILE_NAME,
    DEPLOY_STATE_FILE_NAME,
    DeployCheckError,
    DeployFence,
    UpdatePending,
    check_deploy_pending,
    read_deploy_pending,
    read_deploy_state,
    update_pending,
)
from autofactory.models import ItemKind, ItemStatus, Stage
from autofactory.scheduler import REQUIRED_PIPELINE_STAGES, FactoryScheduler

DEPLOYED = "a" * 40
MAIN = "b" * 40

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
    def _runner(
        head: str = MAIN,
        *,
        returncode: int = 0,
        changed: tuple[str, ...] = ("autofactory/autofactory/deploy.py",),
        ahead: bool = True,
    ):
        def runner(argv, **_kwargs):
            args = list(argv)
            if returncode != 0:
                return SimpleNamespace(
                    returncode=returncode, stdout="", stderr="ls-remote boom"
                )
            if "ls-remote" in args:
                return SimpleNamespace(
                    returncode=0, stdout=f"{head}\trefs/heads/main\n", stderr=""
                )
            if "merge-base" in args:
                return SimpleNamespace(
                    returncode=0 if ahead else 1, stdout="", stderr=""
                )
            if "diff" in args:
                return SimpleNamespace(
                    returncode=0,
                    stdout="".join(f"{path}\n" for path in changed),
                    stderr="",
                )
            if "fetch" in args:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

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

    def test_a_live_deploy_window_leaves_the_marker_untouched(self) -> None:
        self._state(DEPLOYED)  # main has moved: an unguarded check would raise
        pending = self.state / DEPLOY_PENDING_FILE_NAME
        _write_pending(pending)
        before = pending.read_text(encoding="utf-8")
        (self.state / DEPLOY_IN_PROGRESS_FILE_NAME).write_text(
            json.dumps({"pid": 1}),  # init is alive on every host
            encoding="utf-8",
        )

        def boom(*_args, **_kwargs):
            raise AssertionError("a live window must not run git")

        fence = check_deploy_pending(self.state, self.repo, runner=boom)
        self.assertTrue(fence.pending)
        self.assertEqual(pending.read_text(encoding="utf-8"), before)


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
        self.assertEqual(report.fenced, "deploy_pending")
        self.assertEqual(report.skipped_reasons, {self.item.id: "deploy_pending"})
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.QUEUED)

    def test_control_without_the_marker_dispatches_the_same_item(self) -> None:
        """Mutation control: remove the marker guard and the refusal disappears."""
        report = _scheduler(self.db, self.pending).tick()
        self.assertEqual(report.fenced, "")
        self.assertEqual(report.dispatched, (self.item.id,))
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.RUNNING)

    def test_merge_repair_queueing_is_fenced_too(self) -> None:
        _write_pending(self.pending)
        sched = _scheduler(self.db, self.pending)
        with mock.patch.object(sched, "_merge_queue_pass") as merge_pass:
            report = sched.tick()
        self.assertEqual(report.fenced, "deploy_pending")
        merge_pass.assert_not_called()

    def test_pause_control_still_fences_merge_queueing(self) -> None:
        sched = _scheduler(self.db, self.pending)
        sched.pause(actor="operator", reason="maintenance")
        with mock.patch.object(sched, "_merge_queue_pass") as merge_pass:
            report = sched.tick()
        self.assertTrue(report.paused)
        merge_pass.assert_not_called()

    def test_a_paused_factory_dispatches_nothing_during_a_deploy_window(self) -> None:
        (self.pending.parent / DEPLOY_IN_PROGRESS_FILE_NAME).write_text(
            json.dumps({"pid": 1}), encoding="utf-8"
        )
        sched = _scheduler(self.db, self.pending)
        sched.pause(actor="tui", reason="queue viewer", source="tui")
        report = sched.tick()
        self.assertTrue(report.paused)
        self.assertEqual(report.dispatched, ())
        self.assertEqual(report.support_dispatched, ())
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.QUEUED)
        self.assertTrue(sched.paused)
        self.assertEqual(sched.pause_identity["actor"], "tui")

    def test_malformed_marker_fails_closed_with_the_error_named(self) -> None:
        self.pending.write_text("{broken", encoding="utf-8")
        report = _scheduler(self.db, self.pending).tick()
        self.assertEqual(report.fenced, "deploy_pending")
        self.assertIn(DEPLOY_PENDING_FILE_NAME, read_deploy_pending(self.pending).error)
        self.assertEqual(report.skipped_reasons, {self.item.id: "deploy_pending"})
        self.assertEqual(self.db.get_item(self.item.id).status, ItemStatus.QUEUED)

    def test_control_absent_marker_is_not_an_error(self) -> None:
        report = _scheduler(self.db, self.pending).tick()
        self.assertEqual(report.fenced, "")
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

    def test_a_pending_update_is_unhealthy_and_bannered(self) -> None:
        update = UpdatePending(
            pending=True,
            deployed=DEPLOYED,
            target=MAIN,
            source="revision",
            checked_at="2026-12-11T00:00:00Z",
        )
        snap = health.snapshot(self.db, update_pending=update.to_dict())
        self.assertTrue(snap["unhealthy"], "a pending deploy is an operator action, not a healthy state")
        self.assertIn(
            f"update pending: {DEPLOYED[:12]} → {MAIN[:12]}",
            snap["banner"],
        )

    def test_control_a_valid_marker_alone_does_not_claim_a_pending_update(self) -> None:
        """Mutation control: the pending note comes from the revision check, not the marker."""
        fence = DeployFence(
            pending=True,
            deployed_head=DEPLOYED,
            main_head=MAIN,
            detected_at="2026-12-08T00:00:00Z",
        )
        snap = health.snapshot(self.db, deploy_fence=fence)
        self.assertTrue(snap["unhealthy"])
        self.assertNotIn("update pending:", snap["banner"])


class UpdatePendingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.state = self.root / "state"
        self.state.mkdir()

    def _state(self, head: str = DEPLOYED) -> None:
        (self.state / DEPLOY_STATE_FILE_NAME).write_text(
            json.dumps({"deployed_head": head, "recorded_at": "2026-12-08T00:00:00Z"}),
            encoding="utf-8",
        )

    def _cache(self, head: str = MAIN, checked_at: str = "2026-12-11T00:00:00Z") -> None:
        (self.state / DEPLOY_REMOTE_FILE_NAME).write_text(
            json.dumps({"main_head": head, "checked_at": checked_at}),
            encoding="utf-8",
        )

    def test_marker_absent_and_main_ahead_is_pending_by_revision(self) -> None:
        self._state(DEPLOYED)
        result = update_pending(
            self.state,
            self.root / "repo",
            runner=DeployCheckTests._runner(MAIN),
        )
        self.assertTrue(result.pending)
        self.assertEqual((result.deployed, result.target), (DEPLOYED, MAIN))
        self.assertEqual(result.source, "revision")
        self.assertFalse((self.state / DEPLOY_PENDING_FILE_NAME).exists())
        self.assertEqual(read_deploy_pending(self.state / DEPLOY_PENDING_FILE_NAME).pending, False)

    def test_equal_revisions_are_not_pending_even_with_a_marker(self) -> None:
        self._state(MAIN)
        _write_pending(self.state / DEPLOY_PENDING_FILE_NAME)
        result = update_pending(
            self.state,
            self.root / "repo",
            runner=DeployCheckTests._runner(MAIN),
        )
        self.assertFalse(result.pending)
        self.assertEqual(result.source, "revision")

    def test_cached_read_never_fetches(self) -> None:
        self._state(DEPLOYED)
        self._cache(MAIN, checked_at="2026-12-11T06:00:00Z")

        def boom(*_args, **_kwargs):
            raise AssertionError("a cached read must not run git")

        result = update_pending(self.state, self.root / "repo", refresh=False, runner=boom)
        self.assertTrue(result.pending)
        self.assertEqual(result.source, "revision")
        self.assertEqual(result.checked_at, "2026-12-11T06:00:00Z")

    def test_rolled_back_remote_is_not_a_backwards_update_or_fence(self) -> None:
        self._state(DEPLOYED)

        def runner(argv, **_kwargs):
            args = list(argv)
            if "ls-remote" in args:
                return SimpleNamespace(
                    returncode=0, stdout=f"{MAIN}\trefs/heads/main\n", stderr=""
                )
            if "merge-base" in args:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        result = update_pending(self.state, self.root / "repo", runner=runner)
        self.assertFalse(result.pending, "a behind origin/main is not an update")
        self.assertEqual(result.source, "revision")
        self.assertIn("behind the deployed head", result.reason)
        pending = self.state / DEPLOY_PENDING_FILE_NAME
        _write_pending(pending)
        fence = check_deploy_pending(self.state, self.root / "repo", runner=runner)
        self.assertFalse(fence.pending)
        self.assertFalse(pending.exists(), "the stale marker survived a behind check")

    def test_fetch_failure_reports_none_with_a_reason(self) -> None:
        self._state(DEPLOYED)

        def boom(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(["git", "ls-remote"], 15.0)

        result = update_pending(self.state, self.root / "repo", runner=boom)
        self.assertFalse(result.pending)
        self.assertEqual(result.source, "none")
        self.assertIn("timed out", result.reason)

    def test_fetch_failure_honours_the_marker_as_a_secondary_hint(self) -> None:
        self._state(DEPLOYED)
        _write_pending(self.state / DEPLOY_PENDING_FILE_NAME)
        result = update_pending(
            self.state,
            self.root / "repo",
            runner=DeployCheckTests._runner(returncode=1),
        )
        self.assertTrue(result.pending)
        self.assertEqual(result.source, "marker")
        self.assertEqual((result.deployed, result.target), (DEPLOYED, MAIN))
        self.assertIn("ls-remote failed", result.reason)

    def test_missing_state_and_cache_report_none_with_the_state_error(self) -> None:
        result = update_pending(self.state, self.root / "repo", refresh=False)
        self.assertFalse(result.pending)
        self.assertEqual(result.source, "none")
        self.assertIn(DEPLOY_STATE_FILE_NAME, result.reason)

    def test_cached_read_keeps_the_live_rolled_back_verdict(self) -> None:
        self._state(DEPLOYED)

        def runner(argv, **_kwargs):
            args = list(argv)
            if "ls-remote" in args:
                return SimpleNamespace(
                    returncode=0, stdout=f"{MAIN}\trefs/heads/main\n", stderr=""
                )
            if "merge-base" in args:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            raise AssertionError(f"unexpected git call: {args}")

        live = update_pending(self.state, self.root / "repo", runner=runner)
        self.assertFalse(live.pending)
        cached = update_pending(self.state, self.root / "repo", refresh=False)
        self.assertFalse(cached.pending, "the cached read lost the ahead/behind verdict")
        self.assertEqual(cached.source, "revision")
        self.assertIn("behind the deployed head", cached.reason)

    def test_stale_cached_head_is_not_claimed_as_a_pending_update(self) -> None:
        self._state(MAIN)
        (self.state / DEPLOY_REMOTE_FILE_NAME).write_text(
            json.dumps(
                {
                    "main_head": MAIN,
                    "checked_at": "2026-12-11T06:00:00Z",
                    "deployed_head": DEPLOYED,
                    "pending": True,
                }
            ),
            encoding="utf-8",
        )
        result = update_pending(self.state, self.root / "repo", refresh=False)
        self.assertFalse(result.pending)
        self.assertEqual(result.source, "none")
        self.assertIn("read against deployed", result.reason)

    def test_docs_only_advance_clears_pending_and_keeps_code_identity(self) -> None:
        self._state(DEPLOYED)
        _write_pending(self.state / DEPLOY_PENDING_FILE_NAME)
        runner = DeployCheckTests._runner(
            MAIN,
            changed=(
                "README.md",
                "recipes/explore/example.yaml",
                "mad-science/NOTES.md",
            ),
        )
        result = update_pending(self.state, self.root / "repo", runner=runner)
        self.assertFalse(result.pending)
        self.assertEqual((result.deployed, result.target), (DEPLOYED, MAIN))
        self.assertEqual(result.source, "revision")
        self.assertIn("no deploy-relevant changes", result.reason)
        cache = json.loads(
            (self.state / DEPLOY_REMOTE_FILE_NAME).read_text(encoding="utf-8")
        )
        self.assertEqual(cache["deployed_head"], DEPLOYED)
        self.assertEqual(cache["main_head"], MAIN)
        self.assertIs(cache["pending"], False)
        self.assertIn("no deploy-relevant changes", cache["reason"])
        self.assertEqual(
            read_deploy_state(self.state / DEPLOY_STATE_FILE_NAME),
            DEPLOYED,
            "the true deployed code identity must remain recorded",
        )
        fence = check_deploy_pending(self.state, self.root / "repo", runner=runner)
        self.assertFalse(fence.pending)
        self.assertFalse((self.state / DEPLOY_PENDING_FILE_NAME).exists())
        self.assertEqual(
            read_deploy_state(self.state / DEPLOY_STATE_FILE_NAME), DEPLOYED
        )
        cached = update_pending(self.state, self.root / "repo", refresh=False)
        self.assertFalse(cached.pending)
        self.assertEqual((cached.deployed, cached.target), (DEPLOYED, MAIN))

    def test_deploy_paths_trigger_pending(self) -> None:
        self._state(DEPLOYED)
        for path in (
            "autofactory/autofactory/selfdeploy.py",
            "autofactory/bin/autofactory-deploy",
            "autofactory/systemd/autofactory.service",
            "autofactory/pyproject.toml",
            "autofactory/uv.lock",
        ):
            with self.subTest(path=path):
                result = update_pending(
                    self.state,
                    self.root / "repo",
                    runner=DeployCheckTests._runner(MAIN, changed=(path,)),
                )
                self.assertTrue(result.pending)
                self.assertEqual((result.deployed, result.target), (DEPLOYED, MAIN))
                self.assertEqual(result.source, "revision")

    def test_unprovable_change_scope_fails_closed(self) -> None:
        self._state(DEPLOYED)

        def runner(argv, **_kwargs):
            args = list(argv)
            if "ls-remote" in args:
                return SimpleNamespace(
                    returncode=0, stdout=f"{MAIN}\trefs/heads/main\n", stderr=""
                )
            if "merge-base" in args:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if "diff" in args:
                return SimpleNamespace(returncode=128, stdout="", stderr="bad object")
            if "fetch" in args:
                return SimpleNamespace(returncode=128, stdout="", stderr="fetch failed")
            raise AssertionError(f"unexpected git call: {args}")

        result = update_pending(self.state, self.root / "repo", runner=runner)
        self.assertTrue(result.pending)
        self.assertEqual(result.source, "revision")
        self.assertIn("could not prove deploy-relevant changes", result.reason)

    def test_real_git_changed_paths_cover_fetch_and_docs_only_skip(self) -> None:
        origin = self.root / "origin.git"
        work = self.root / "work"
        fresh = self.root / "fresh"
        subprocess.run(
            ["git", "init", "--quiet", "--bare", "--initial-branch=main", str(origin)],
            check=True,
        )
        subprocess.run(["git", "clone", "--quiet", str(origin), str(work)], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@local")):
            subprocess.run(["git", "-C", str(work), "config", key, value], check=True)
        (work / "autofactory" / "autofactory").mkdir(parents=True)
        (work / "autofactory" / "autofactory" / "code.py").write_text(
            "x = 1\n", encoding="utf-8"
        )
        (work / "README.md").write_text("readme\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(work), "commit", "--quiet", "-m", "initial"], check=True
        )
        subprocess.run(
            ["git", "-C", str(work), "push", "--quiet", "-u", "origin", "main"],
            check=True,
        )
        deployed = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(["git", "clone", "--quiet", str(origin), str(fresh)], check=True)
        self._state(deployed)
        (work / "README.md").write_text("updated docs\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
        subprocess.run(
            ["git", "-C", str(work), "commit", "--quiet", "-m", "docs"], check=True
        )
        subprocess.run(["git", "-C", str(work), "push", "--quiet", "origin", "main"], check=True)
        docs = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        docs_result = update_pending(self.state, fresh, refresh=True)
        self.assertFalse(docs_result.pending)
        self.assertEqual((docs_result.deployed, docs_result.target), (deployed, docs))
        self.assertIn("no deploy-relevant changes", docs_result.reason)
        (work / "autofactory" / "autofactory" / "code.py").write_text(
            "x = 2\n", encoding="utf-8"
        )
        subprocess.run(
            ["git", "-C", str(work), "add", "autofactory/autofactory/code.py"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "commit", "--quiet", "-m", "code"], check=True
        )
        subprocess.run(["git", "-C", str(work), "push", "--quiet", "origin", "main"], check=True)
        code = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        code_result = update_pending(self.state, fresh, refresh=True)
        self.assertTrue(code_result.pending)
        self.assertEqual((code_result.deployed, code_result.target), (deployed, code))

    def test_deploy_clears_the_pending_pair(self) -> None:
        self._state(DEPLOYED)
        self._cache(MAIN)
        self.assertFalse((self.state / DEPLOY_PENDING_FILE_NAME).exists())
        _write_pending(self.state / DEPLOY_PENDING_FILE_NAME)
        pending = update_pending(self.state, self.root / "repo", refresh=False)
        self.assertTrue(pending.pending)
        # The deploy script records the activated head and removes the marker
        # and cached remote head; the request path must agree with the live UI.
        self._state(MAIN)
        (self.state / DEPLOY_PENDING_FILE_NAME).unlink()
        (self.state / DEPLOY_REMOTE_FILE_NAME).unlink()
        after = update_pending(self.state, self.root / "repo", refresh=False)
        self.assertFalse(after.pending)
        self.assertEqual(after.source, "none")
        self.assertNotIn("update pending", after.reason)


class ApiSurfaceTests(unittest.TestCase):
    def test_status_carries_update_pending_heads(self) -> None:
        from autofactory.api import FactoryAPI

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            (state / DEPLOY_STATE_FILE_NAME).write_text(
                json.dumps({"deployed_head": DEPLOYED, "recorded_at": "now"}),
                encoding="utf-8",
            )
            (state / DEPLOY_REMOTE_FILE_NAME).write_text(
                json.dumps({"main_head": MAIN, "checked_at": "2026-12-11T00:00:00Z"}),
                encoding="utf-8",
            )
            db = FactoryDB(":memory:")
            db.initialize()
            self.addCleanup(db.close)
            api = FactoryAPI(db, scheduler=_scheduler(db, state / DEPLOY_PENDING_FILE_NAME), state_dir=state)
            status = api.get_status()
            self.assertTrue(status["update_pending"]["pending"])
            self.assertEqual(
                (status["update_pending"]["deployed"], status["update_pending"]["target"]),
                (DEPLOYED, MAIN),
            )
            health_snap = api.get_health()
            self.assertIn(
                f"update pending: {DEPLOYED[:12]} → {MAIN[:12]}",
                health_snap["banner"],
            )

    def test_status_reads_the_deploy_files_not_a_stale_health_snapshot(self) -> None:
        from autofactory.api import FactoryAPI

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = root / "state"
            state.mkdir()
            db = FactoryDB(":memory:")
            db.initialize()
            self.addCleanup(db.close)
            stale = health.snapshot(
                db,
                update_pending=UpdatePending(
                    pending=True,
                    deployed=DEPLOYED,
                    target=MAIN,
                    source="revision",
                ).to_dict(),
            )

            def provider(*, fresh: bool = False) -> dict:
                return dict(stale)

            api = FactoryAPI(
                db,
                scheduler=_scheduler(db, state / DEPLOY_PENDING_FILE_NAME),
                state_dir=state,
                health_provider=provider,
            )
            (state / DEPLOY_STATE_FILE_NAME).write_text(
                json.dumps({"deployed_head": MAIN, "recorded_at": "now"}),
                encoding="utf-8",
            )
            (state / DEPLOY_REMOTE_FILE_NAME).write_text(
                json.dumps(
                    {
                        "main_head": MAIN,
                        "checked_at": "now",
                        "deployed_head": MAIN,
                        "pending": False,
                    }
                ),
                encoding="utf-8",
            )
            self.assertFalse(api.get_status()["update_pending"]["pending"])
            self.assertTrue(api.get_health()["update_pending"]["pending"])

            stale["update_pending"] = UpdatePending(
                pending=False, deployed=MAIN, target=MAIN, source="revision"
            ).to_dict()
            (state / DEPLOY_STATE_FILE_NAME).write_text(
                json.dumps({"deployed_head": DEPLOYED, "recorded_at": "now"}),
                encoding="utf-8",
            )
            (state / DEPLOY_REMOTE_FILE_NAME).write_text(
                json.dumps(
                    {
                        "main_head": MAIN,
                        "checked_at": "now",
                        "deployed_head": DEPLOYED,
                        "pending": True,
                    }
                ),
                encoding="utf-8",
            )
            self.assertTrue(api.get_status()["update_pending"]["pending"])


if __name__ == "__main__":
    unittest.main()
