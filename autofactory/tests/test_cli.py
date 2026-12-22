"""CLI feature-parity tests against a live FactoryTestServer."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from autofactory import __version__
from autofactory.api import FactoryAPI
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.leases import LeaseManager
from autofactory.budgets import BudgetStore
from autofactory.limits import CapsView
from autofactory.models import GateStatus, GateType, ItemKind, ItemStatus, Stage
from autofactory.scheduler import FactoryScheduler, REQUIRED_PIPELINE_STAGES
from autofactory.stagepolicy import StagePolicyStore
from tests.support import FactoryTestServer, make_test_fleet_config


BIN_PATH = Path(__file__).resolve().parents[1] / "bin" / "autofactory"


class AutonomyOutputTests(unittest.TestCase):
    def test_an_ignored_key_is_named_in_the_autonomy_table(self) -> None:
        from autofactory.cli import _print_autonomy

        view = {
            "available": True,
            "file_error": "",
            "ignored_keys": ["quantum_class"],
            "rows": [],
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _print_autonomy(view)
        text = buf.getvalue()
        self.assertIn("ignored policy keys: quantum_class", text)
        self.assertIn("upgrade the daemon", text)

    def test_a_known_only_view_prints_no_ignored_line(self) -> None:
        from autofactory.cli import _print_autonomy

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _print_autonomy({"available": True, "file_error": "", "ignored_keys": [], "rows": []})
        self.assertNotIn("ignored policy keys", buf.getvalue())


class CLIParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self._old_config_dir = os.environ.get("AUTOFACTORY_CONFIG_DIR")
        # A resume intent is minted from the daemon host's own config/database,
        # never over HTTP; point the CLI at this test's state dir.
        repo = Path(self._td.name) / "repo"
        repo.mkdir()
        config_dir = Path(self._td.name) / "config"
        config_dir.mkdir()
        (config_dir / "config.toml").write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\n'
            f'state_dir = "{Path(self._td.name).as_posix()}"\n',
            encoding="utf-8",
        )
        os.environ["AUTOFACTORY_CONFIG_DIR"] = str(config_dir)
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.sched = FactoryScheduler(
            self.db,
            stage_handlers={stage: lambda _item: None for stage in REQUIRED_PIPELINE_STAGES},
            caps_view=CapsView(
                BudgetStore(Path(self._td.name) / "budget.json"),
                default_global_total=4,
                default_support_cap=2,
            ),
        )
        self.stage_policies = StagePolicyStore(
            Path(self._td.name) / "stage-policies.json",
            audit=lambda event, actor, payload: self.db.append_event(
                "stage_policies", "document", event, actor=actor, payload=payload
            ),
        )
        self.api = FactoryAPI(
            self.db,
            lease_manager=self.lm,
            scheduler=self.sched,
            stage_policies=self.stage_policies,
            discovery_trigger=lambda context="", mode="sweep": {
                "focus_hint": context,
                "mode": mode,
            },
        )
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()
        if self._old_config_dir is None:
            os.environ.pop("AUTOFACTORY_CONFIG_DIR", None)
        else:
            os.environ["AUTOFACTORY_CONFIG_DIR"] = self._old_config_dir

    def _run_cli(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.srv.base_url, "--json", *args])
        return rc, buf.getvalue()

    def _run_cli_text(self, *args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.srv.base_url, *args])
        return rc, buf.getvalue()

    def test_scheduler_resume_mints_one_intent_in_the_terminal(self) -> None:
        self.assertEqual(self._run_cli("scheduler", "pause")[0], 0)
        self.assertTrue(self.sched.paused)
        with mock.patch("autofactory.cli._interactive_terminal", return_value=True):
            rc, out = self._run_cli("scheduler", "resume")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.sched.paused)
        rows = self.db._conn().execute(
            "SELECT actor, source, used_at FROM resume_intents"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actor"], rows[0]["source"]), ("operator", "cli"))
        self.assertTrue(rows[0]["used_at"])

    def test_scheduler_resume_grant_mints_for_an_agent_without_resuming(self) -> None:
        import json
        import time

        self.assertEqual(self._run_cli("scheduler", "pause")[0], 0)
        with mock.patch("autofactory.cli._interactive_terminal", return_value=True):
            rc, out = self._run_cli(
                "scheduler",
                "resume",
                "--grant",
                "--instruction",
                "resume after the roles/fleet batch",
            )
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.sched.paused)
        grant = json.loads(out)
        self.assertTrue(grant["grant_id"])
        self.assertEqual(grant["instruction"], "resume after the roles/fleet batch")
        self.assertEqual((grant["actor"], grant["source"]), ("operator", "cli"))
        self.assertGreater(grant["expires_at"] - time.time(), 11 * 3600)
        row = self.db._conn().execute(
            "SELECT actor, source, used_at, grant_id, instruction FROM resume_intents"
        ).fetchone()
        self.assertEqual((row["actor"], row["source"]), ("operator", "cli"))
        self.assertEqual(row["used_at"], "")
        self.assertEqual(row["grant_id"], grant["grant_id"])
        self.assertEqual(row["instruction"], "resume after the roles/fleet batch")
        with mock.patch("autofactory.cli._interactive_terminal", return_value=False):
            rc, out = self._run_cli("scheduler", "resume", "--intent", grant["token"])
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.sched.paused)

    def test_track_show_and_set_round_trip(self) -> None:
        rc, out = self._run_cli("track", "show")
        self.assertEqual(rc, 0, out)
        self.assertIn("intake_new", out)
        self.assertIn("intake_repin", out)
        rc, out = self._run_cli(
            "track", "set", "intake_new", "--enabled", "--per-tick", "2", "--kinds", "model"
        )
        self.assertEqual(rc, 0, out)
        policy = self.stage_policies.policies()
        self.assertTrue(policy.intake_new.enabled)
        self.assertEqual(policy.intake_new.per_tick, 2)
        self.assertEqual(policy.intake_new.kinds, ("model",))
        self.assertTrue(policy.intake_repin.enabled)
        events = self.db.list_recent_events(event_type="stage_policies.updated", limit=5)
        self.assertEqual(events[-1].actor, "cli")
        rc, out = self._run_cli("track", "show", "--json")
        self.assertEqual(rc, 0, out)
        payload = json.loads(out)
        stages = {row["stage"]: row for row in payload["stages"]}
        self.assertTrue(stages["intake_new"]["enabled"])
        self.assertEqual(stages["intake_new"]["per_tick"], 2)

    def test_track_set_refuses_kinds_for_repin_and_an_empty_edit(self) -> None:
        rc, out = self._run_cli("track", "set", "intake_repin", "--kinds", "model")
        self.assertEqual(rc, 1)
        rc, out = self._run_cli("track", "set", "intake_new")
        self.assertEqual(rc, 1)
        # The API still owns validation: a zero per-tick is its 400, surfaced here.
        rc, out = self._run_cli("track", "set", "intake_new", "--per-tick", "0")
        self.assertEqual(rc, 1)

    def test_cli_error_carries_status_and_plain_detail(self) -> None:
        from autofactory.cli import CLIError, FactoryClient

        client = FactoryClient(self.srv.base_url)
        with self.assertRaises(CLIError) as ctx:
            client.request(
                "PUT",
                "/api/scheduler/limits",
                body={"limits": {"stages": {"bogus": 1}}},
            )
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn("unknown stage", ctx.exception.detail)
        self.assertNotIn("{", ctx.exception.detail)
        self.assertTrue(str(ctx.exception).startswith("HTTP 400: "))

    def test_gates_selfresolve_defaults_to_dry_run_then_applies(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Legacy Strategy Gate",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: benchmark instrument mismatch",
            details={
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "what next?",
            },
        )
        rc, out = self._run_cli("gates", "selfresolve")
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["technical"], 1)
        self.assertEqual(report["reclassified"], 0)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)

        rc, out = self._run_cli("gates", "selfresolve", "--apply")
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["reclassified"], 1)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)
        self.assertEqual(len(self.db.list_items(track="support")), 1)

    def test_cli_full_operator_parity_with_rest_api(self) -> None:
        # status & scheduler pause/resume
        rc, out = self._run_cli("status")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["total_items"], 0)

        self.assertEqual(self._run_cli("scheduler", "pause")[0], 0)
        self.assertTrue(self.sched.paused)
        paused = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.paused",
            limit=10,
        )
        self.assertEqual(paused[-1].actor, "cli")
        self.assertEqual(paused[-1].payload["source"], "cli")
        # A resume needs a token minted on a terminal; a piped CLI has none, and
        # the old human-actor flag is gone from `resume` entirely.
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = cli_main(["--url", self.srv.base_url, "--json", "scheduler", "resume"])
        self.assertNotEqual(rc, 0)
        self.assertIn("interactive terminal", err.getvalue())
        self.assertTrue(self.sched.paused)
        with self.assertRaises(SystemExit):
            self._run_cli("scheduler", "resume", "--actor", "operator")
        with mock.patch("autofactory.cli._interactive_terminal", return_value=True):
            self.assertEqual(self._run_cli("scheduler", "resume")[0], 0)
        self.assertFalse(self.sched.paused)
        resumed = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.resumed",
            limit=10,
        )
        self.assertEqual(resumed[-1].actor, "operator")
        self.assertEqual(resumed[-1].payload["source"], "cli")

        # queue add, list, show, priority, deps, park, retry
        rc, out1 = self._run_cli("queue", "add", "--title", "CLI Model A", "--model-repo", "org/a")
        self.assertEqual(rc, 0)
        id_a = json.loads(out1)["item"]["id"]
        rc, out2 = self._run_cli("queue", "add", "--title", "CLI Model B", "--model-repo", "org/b")
        self.assertEqual(rc, 0)
        id_b = json.loads(out2)["item"]["id"]

        self.assertEqual(self._run_cli("queue", "priority", id_a, "2")[0], 0)
        self.assertEqual(self._run_cli("queue", "deps", "add", id_a, id_b)[0], 0)
        rc, g_out = self._run_cli("graph")
        self.assertEqual(rc, 0)
        graph = json.loads(g_out)
        self.assertEqual(len([e for e in graph["edges"] if e.get("kind") == "blocker"]), 1)
        self.assertEqual(self._run_cli("queue", "deps", "rm", id_a, id_b)[0], 0)

        rc, out_c = self._run_cli("queue", "add", "--title", "CLI Maint", "--source", "maintenance")
        self.assertEqual(rc, 0)
        id_c = json.loads(out_c)["item"]["id"]
        self.assertEqual(json.loads(out_c)["item"]["source"], "maintenance")
        self.assertEqual(self._run_cli("queue", "reassess", id_c, "--source", "operator")[0], 0)
        rc, shown = self._run_cli("queue", "show", id_c)
        self.assertEqual(json.loads(shown)["item"]["source"], "operator")

        # gates list/show/approve
        gate = self.db.open_gate(id_a, GateType.POST_FIT, summary="cli fit approval")
        rc, gl = self._run_cli("gates", "list", "--status", "pending")
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(gl)["gates"]), 1)
        self.assertEqual(self._run_cli("gates", "approve", gate.id, "--note", "lgtm")[0], 0)

        # fleet reserve/release/fence/unfence
        with mock.patch("autofactory.cli._interactive_terminal", return_value=True):
            rc, r_out = self._run_cli(
                "fleet", "reserve", "node-31", "--holder", "cli-op", "--ttl", "600"
            )
        self.assertEqual(rc, 0)
        lease_id = json.loads(r_out)["lease"]["id"]
        rc, s_out = self._run_cli("fleet", "status")
        self.assertEqual(rc, 0)
        status_fleet = json.loads(s_out)
        cli_reservations = [
            row for row in status_fleet["reservations"] if row["holder"] == "cli-op"
        ]
        self.assertEqual(cli_reservations[0]["priority_class"], "operator")
        tokens = self.db._conn().execute(
            "SELECT actor, source, used_at FROM operator_tokens"
        ).fetchall()
        self.assertEqual(len(tokens), 1)
        self.assertEqual((tokens[0]["actor"], tokens[0]["source"]), ("operator", "cli"))
        self.assertTrue(tokens[0]["used_at"])
        self.assertEqual(self._run_cli("fleet", "release", lease_id)[0], 0)

        # A piped (agent) session cannot mint operator priority.
        with mock.patch("autofactory.cli._interactive_terminal", return_value=False):
            rc, a_out = self._run_cli(
                "fleet", "reserve", "node-33", "--holder", "piped-op", "--ttl", "600"
            )
        self.assertEqual(rc, 0, a_out)
        self.assertEqual(json.loads(a_out)["reservation"]["priority_class"], "agent")
        rows = self.db._conn().execute("SELECT origin FROM reservations").fetchall()
        self.assertEqual([row["origin"] for row in rows], ["operator", "agent"])
        tokens = self.db._conn().execute(
            "SELECT token FROM operator_tokens WHERE used_at = ''"
        ).fetchall()
        self.assertEqual(tokens, [])

        rc, f_out = self._run_cli("fleet", "fence", "node-35", "--workload", "production-x", "--reason", "prod")
        self.assertEqual(rc, 0)
        fence_id = json.loads(f_out)["fence"]["id"]
        self.assertEqual(
            self._run_cli("fleet", "unfence", "--lease-id", fence_id, "--reason", "done", "--force")[0],
            0,
        )

        # fleet gap add/list/cancel: recurrence flags become the API's own body
        from datetime import datetime, timedelta, timezone

        rc, spec_out = self._run_cli(
            "fleet",
            "fence",
            "node-34",
            "--workload",
            "production-gap",
            "--reason",
            "gap host",
            "--workload-kind",
            "sparkrun",
            "--workload-name",
            "prod-serve",
            "--workload-stop",
            "stop-serve",
            "--workload-gone-check",
            "true",
            "--workload-start",
            "start-serve",
            "--workload-healthy-check",
            "true",
        )
        self.assertEqual(rc, 0, spec_out)
        gap_fence = json.loads(spec_out)["fence"]["id"]
        rc, e_out = self._run_cli(
            "fleet",
            "fence-edit",
            gap_fence,
            "--name",
            "@littlecedar/knapcio-tp4",
            "--start-command",
            "start-serve --cluster WOPR",
            "--healthy-check",
            "sparkrun status | grep -qF -- @littlecedar/knapcio-tp4",
            "--reason",
            "correct the recorded workload",
        )
        self.assertEqual(rc, 0, e_out)
        edited = json.loads(e_out)["fence"]["workload_spec"]
        self.assertEqual(edited["name"], "@littlecedar/knapcio-tp4")
        self.assertEqual(edited["start"], "start-serve --cluster WOPR")
        self.assertEqual(
            edited["healthy_check"],
            "sparkrun status | grep -qF -- @littlecedar/knapcio-tp4",
        )
        self.assertEqual(self.db.get_lease(gap_fence).workload_spec["stop"], "stop-serve")
        anchor = datetime.now(timezone.utc).replace(hour=22, minute=0, second=0, microsecond=0)
        day = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[anchor.weekday()]
        rc, g_out = self._run_cli(
            "fleet",
            "gap",
            "add",
            "--fence",
            gap_fence,
            "--start",
            anchor.isoformat(),
            "--end",
            (anchor + timedelta(hours=8)).isoformat(),
            "--days",
            day,
            "--from",
            "22:00",
            "--to",
            "06:00",
            "--tz",
            "UTC",
            "--until",
            (anchor + timedelta(days=7)).isoformat(),
            "--reason",
            "cli recurrence",
        )
        self.assertEqual(rc, 0, g_out)
        gap = json.loads(g_out)["gap"]
        self.assertEqual(gap["weekdays"], [anchor.weekday()])
        self.assertEqual(gap["recur_start"], "22:00")
        self.assertEqual(gap["recur_end"], "06:00")
        self.assertEqual(gap["timezone"], "UTC")
        self.assertAlmostEqual(gap["start_at"], anchor.timestamp(), places=3)
        self.assertEqual(gap["creator"], "operator")

        rc, l_out = self._run_cli("fleet", "gap", "list")
        self.assertEqual(rc, 0, l_out)
        listed = json.loads(l_out)
        self.assertEqual([row["id"] for row in listed["gaps"]], [gap["id"]])
        self.assertEqual([row["action"] for row in listed["gap_audit_log"]], ["created"])

        rc, c_out = self._run_cli("fleet", "gap", "cancel", gap["id"], "--reason", "storm")
        self.assertEqual(rc, 0, c_out)
        self.assertEqual(json.loads(c_out)["gap"]["cancel_reason"], "storm")
        self.assertEqual(
            self._run_cli("fleet", "unfence", "--lease-id", gap_fence, "--reason", "done", "--force")[0],
            0,
        )

        # discover, receipts, pr, export
        self.assertEqual(self._run_cli("discover")[0], 0)
        self.assertEqual(self._run_cli("receipts", "list")[0], 0)
        self.assertEqual(self._run_cli("pr", "status")[0], 0)
        rc, md = self._run_cli("export", "--format", "md")
        self.assertEqual(rc, 0)
        self.assertIn("CLI Model A", md)

    def test_queue_track_support_advance_and_reassess(self) -> None:
        rc, out = self._run_cli("queue", "add", "--title", "Support work", "--track", "support")
        self.assertEqual(rc, 0)
        item = json.loads(out)["item"]
        self.assertEqual((item["track"], item["stage"]), ("support", "backlog"))

        rc, listed = self._run_cli("queue", "list", "--track", "support")
        self.assertEqual(rc, 0)
        self.assertEqual([i["id"] for i in json.loads(listed)["items"]], [item["id"]])

        rc, out = self._run_cli("queue", "advance", item["id"], "--reason", "start research")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["item"]["stage"], "researching")

        rc, out = self._run_cli(
            "queue",
            "reassess",
            item["id"],
            "--track",
            "production",
            "--stage",
            "fit_assessment",
            "--reason",
            "promote to production",
        )
        self.assertEqual(rc, 0)
        moved = json.loads(out)["item"]
        self.assertEqual(
            (moved["track"], moved["stage"], moved["status"]),
            ("production", "fit_assessment", "queued"),
        )

    def test_queue_promote_advances_discovery_item(self) -> None:
        item = self.db.create_item(
            kind="model", title="Discovery candidate", track="discovery", source="discovery"
        )
        self.assertEqual(item.stage.value, "intake_new")

        rc, out = self._run_cli("queue", "promote", item.id, "--reason", "operator pick")
        self.assertEqual(rc, 0, out)
        promoted = json.loads(out)["item"]
        self.assertEqual(promoted["stage"], "fit_assessment")
        self.assertEqual(promoted["status"], "queued")

    def test_discover_streams_progress_and_summary(self) -> None:
        run_id = "disc-stream-1"
        focus = "vision models"

        def trigger(context: str = "", mode: str = "sweep") -> dict:
            queued = self.db.append_event(
                "discovery", run_id, "discovery.queued", actor="discovery", payload={"focus_hint": context}
            )
            self.db.append_event(
                "discovery", run_id, "discovery.started", actor="discovery", payload={"focus_hint": context}
            )
            self.db.append_event(
                "discovery", run_id, "discovery.progress", actor="discovery", payload={"line": "scanning org/a"}
            )
            self.db.append_event(
                "discovery", run_id, "discovery.progress", actor="discovery", payload={"line": "scanning org/b"}
            )
            self.db.append_event(
                "discovery",
                run_id,
                "discovery.finished",
                actor="discovery",
                payload={
                    "ok": True,
                    "discovered": ["item-1"],
                    "skipped_duplicates": ["dup-1"],
                    "cost_usd": 0.5,
                    "transcript_path": "/tmp/disc.log",
                    "error": "",
                },
            )
            return {"queued": True, "run_id": run_id, "event_id": queued.id, "focus_hint": context}

        self.api._discovery_trigger = trigger
        rc, out = self._run_cli_text("discover", "--focus", focus)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"discovery run {run_id} queued (focus: {focus})", out)
        self.assertIn("discovery sweep started", out)
        self.assertIn("scanning org/a", out)
        self.assertIn("scanning org/b", out)
        self.assertIn("discovery finished: ok=True, discovered=1, skipped=1, rejected=0, cost=$0.5", out)
        self.assertLess(out.index("scanning org/a"), out.index("discovery finished:"))

    def test_discover_finished_not_ok_exits_nonzero(self) -> None:
        run_id = "disc-fail-1"

        def trigger(context: str = "", mode: str = "sweep") -> dict:
            queued = self.db.append_event(
                "discovery", run_id, "discovery.queued", actor="discovery", payload={"focus_hint": context}
            )
            self.db.append_event(
                "discovery",
                run_id,
                "discovery.finished",
                actor="discovery",
                payload={
                    "ok": False,
                    "discovered": [],
                    "skipped_duplicates": [],
                    "cost_usd": 0.0,
                    "transcript_path": "",
                    "error": "sweep aborted",
                },
            )
            return {"queued": True, "run_id": run_id, "event_id": queued.id, "focus_hint": context}

        self.api._discovery_trigger = trigger
        rc, out = self._run_cli_text("discover")
        self.assertEqual(rc, 1, out)
        self.assertIn("discovery finished: ok=False", out)

    def test_bin_wrapper_executes_from_any_cwd(self) -> None:
        proc = subprocess.run(
            [str(BIN_PATH), "--url", self.srv.base_url, "--json", "status"],
            cwd="/tmp",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("total_items", json.loads(proc.stdout))

    def test_unwired_runtime_reports_not_ready_and_refuses_resume(self) -> None:
        scheduler = FactoryScheduler(self.db, initially_paused=True)
        api = FactoryAPI(self.db, scheduler=scheduler)

        status = api.handle("GET", "/api/status").body
        self.assertEqual(status["version"], __version__)
        self.assertFalse(status["pipeline_ready"])
        self.assertFalse(status["discovery_ready"])
        self.assertEqual(
            status["missing_stage_handlers"],
            [stage.value for stage in REQUIRED_PIPELINE_STAGES],
        )

        resumed = api.handle("POST", "/api/scheduler/resume", {})
        self.assertEqual(resumed.status, 409)
        self.assertTrue(scheduler.paused)
        self.assertIn("missing stage handlers", resumed.body["detail"])

        discovery = api.handle("POST", "/api/discovery/run", {})
        self.assertEqual(discovery.status, 503)
        self.assertEqual(discovery.body["error"], "discovery_not_configured")


class BudgetBackfillCLITests(unittest.TestCase):
    def _config(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        state = root / "state"
        state.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        (cfg_dir / "config.toml").write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
            encoding="utf-8",
        )
        (cfg_dir / "fleet.toml").write_text(
            f"""\
[cluster]
name = "WOPR"
ssh_user = "operator"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"
""",
            encoding="utf-8",
        )
        return cfg_dir

    def test_backfill_sets_the_default_once_and_records_the_prior_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            db = FactoryDB(root / "state" / "factory.db")
            db.initialize()
            item = db.create_item(
                kind="model",
                title="legacy card",
                stage="fit_assessment",
                status="queued",
            )
            db.update_item(item.id, spec={})
            db.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_main(
                    ["budget", "backfill", "--apply", "--config-dir", str(cfg_dir)]
                )
            self.assertEqual(code, 0)
            self.assertIn("set 1", out.getvalue())
            db = FactoryDB(root / "state" / "factory.db")
            db.initialize()
            budget = db.get_item(item.id).spec["budget"]
            self.assertEqual(budget["allowed_h"], 12.0)
            self.assertEqual(budget["allowed_usd"], 3.0)
            self.assertIsNone(budget["history"][-1]["prior_allowed_h"])
            db.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_main(
                    ["budget", "backfill", "--apply", "--config-dir", str(cfg_dir)]
                )
            self.assertEqual(code, 0)
            self.assertIn("set 0", out.getvalue())


if __name__ == "__main__":
    unittest.main()


class NewLoggingCliParserTests(unittest.TestCase):
    def test_logging_parsers_accept_documented_forms(self) -> None:
        from autofactory.cli import build_parser

        parser = build_parser()
        tail = parser.parse_args(["logs", "tail", "abc123", "--follow"])
        self.assertEqual((tail.sub, tail.target, tail.follow), ("tail", "abc123", True))
        run = parser.parse_args(["runs", "log", "run-abc", "--format", "progress", "--follow"])
        self.assertEqual((run.runs_cmd, run.log_format, run.follow), ("log", "progress", True))
        events = parser.parse_args(["events", "recent", "--event-type", "stage_run.progress"])
        self.assertEqual(events.ev_cmd, "recent")
        prune = parser.parse_args(["events", "prune", "--yes", "--dry-run"])
        self.assertTrue(prune.yes and prune.dry_run)
        boot = parser.parse_args(["logs", "tail", "--run-id", "run-abc"])
        self.assertEqual(boot.run_id, "run-abc")
        daemon = parser.parse_args(["logs-daemon", "--port", "8422"])
        self.assertEqual(daemon.port, 8422)

    def test_tui_url_accepts_both_placements(self) -> None:
        import os

        from autofactory.cli import DEFAULT_API_URL, build_parser

        parser = build_parser()
        root = parser.parse_args(["--url", "http://probe:9", "tui"])
        sub = parser.parse_args(["tui", "--url", "http://probe:9"])
        self.assertEqual((root.cmd, root.url), ("tui", "http://probe:9"))
        self.assertEqual((sub.cmd, sub.url), ("tui", "http://probe:9"))
        both = parser.parse_args(["--url", "http://root:1", "tui", "--url", "http://sub:1"])
        self.assertEqual(both.url, "http://sub:1")
        default = parser.parse_args(["tui"])
        self.assertEqual(default.url, os.environ.get("AUTOFACTORY_URL", DEFAULT_API_URL))


class DeployUpdateCLITests(unittest.TestCase):
    """`deploy update` gates on the revision check and shells out to the deploy script."""

    def _config(self, root: Path) -> Path:
        repo = root / "repo"
        (repo / "autofactory" / "bin").mkdir(parents=True)
        state = root / "state"
        state.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        (cfg_dir / "config.toml").write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
            encoding="utf-8",
        )
        (cfg_dir / "fleet.toml").write_text(
            "[cluster]\nname = \"WOPR\"\nssh_user = \"operator\"\n"
            "head_node_id = \"node-30\"\nbeegfs_mount = \"/mnt/beegfs\"\n\n"
            "[[nodes]]\nnode_id = \"node-30\"\nhost = \"198.51.100.30\"\nrole = \"head\"\n",
            encoding="utf-8",
        )
        return cfg_dir

    def _state(self, root: Path, head: str = "a" * 40) -> None:
        (root / "state" / "deploy-state.json").write_text(
            json.dumps({"deployed_head": head, "recorded_at": "2026-12-11T00:00:00Z"}),
            encoding="utf-8",
        )

    def _pending(self, root: Path, *, main_head: str = "b" * 40) -> Path:
        pending = root / "state" / "deploy-pending.json"
        pending.write_text(
            json.dumps(
                {
                    "deployed_head": "a" * 40,
                    "main_head": main_head,
                    "detected_at": "2026-12-11T00:00:00.000000Z",
                }
            ),
            encoding="utf-8",
        )
        return pending

    def _stub(self, root: Path, record: Path, exit_code: int) -> Path:
        stub = root / "repo" / "autofactory" / "bin" / "autofactory-deploy"
        stub.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record.as_posix()}"\nexit {exit_code}\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return stub

    def _run(self, cfg_dir: Path, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main(["deploy", "update", *extra, "--config-dir", str(cfg_dir)])
        return code, out.getvalue()

    def test_no_revision_evidence_exits_nonzero_and_names_the_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            code, out = self._run(cfg_dir)
            self.assertNotEqual(code, 0)
            self.assertIn("cannot prove", out)
            self.assertIn("deploy-state.json", out)

    def test_dry_run_prints_the_pair_from_the_marker_and_does_not_invoke_the_script(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            self._pending(root, main_head="c" * 40)
            record = root / "argv.txt"
            self._stub(root, record, 0)
            code, out = self._run(cfg_dir, "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn(f"deployed {'a' * 12}, main {'c' * 12}", out)
            self.assertIn("using the deploy marker", out)
            self.assertIn("autofactory.service", out)
            self.assertFalse(record.exists(), "dry-run invoked the deploy script")

    def test_dry_run_prints_the_pair_when_only_the_revision_is_ahead(self) -> None:
        """The marker is not required: a moved origin/main is enough."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            self._state(root, "a" * 40)
            record = root / "argv.txt"
            self._stub(root, record, 0)
            with mock.patch("autofactory.deploy.remote_main_head", return_value="d" * 40):
                code, out = self._run(cfg_dir, "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn(f"deploy update: pending (deployed {'a' * 12}, main {'d' * 12})", out)
            self.assertFalse(record.exists())

    def test_equal_revisions_refuse_and_name_both(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            self._state(root, "d" * 40)
            with mock.patch("autofactory.deploy.remote_main_head", return_value="d" * 40):
                code, out = self._run(cfg_dir)
            self.assertEqual(code, 2)
            self.assertIn(f"no pending deploy (deployed {'d' * 12}, main {'d' * 12})", out)

    def test_happy_path_invokes_apply_and_propagates_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            self._state(root, "a" * 40)
            record = root / "argv.txt"
            self._stub(root, record, 7)
            with mock.patch("autofactory.deploy.remote_main_head", return_value="e" * 40):
                code, out = self._run(cfg_dir)
            self.assertEqual(code, 7)
            self.assertIn(f"applying {'e' * 40}", out)
            self.assertEqual(record.read_text(encoding="utf-8").split(), ["--apply"])


class MergeRecoveryCLITests(unittest.TestCase):
    def _config(self, root: Path) -> Path:
        repo = root / "repo"
        (repo / "autofactory").mkdir(parents=True)
        state = root / "state"
        state.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        (cfg_dir / "config.toml").write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
            encoding="utf-8",
        )
        (cfg_dir / "fleet.toml").write_text(
            "[cluster]\nname = \"WOPR\"\nssh_user = \"operator\"\n"
            "head_node_id = \"node-30\"\nbeegfs_mount = \"/mnt/beegfs\"\n\n"
            "[[nodes]]\nnode_id = \"node-30\"\nhost = \"198.51.100.30\"\nrole = \"head\"\n",
            encoding="utf-8",
        )
        return cfg_dir

    def _seed(self, state: Path):
        db = FactoryDB(state / "factory.db")
        db.initialize()
        owner = db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Owner of PR #7",
            item_id="owner-7",
            track="support",
            stage=Stage.DONE,
            status=ItemStatus.DONE,
            pr_branch="autofactory/owner-7",
            pr_url="https://github.com/example/repo/pull/7",
            actor="test",
        )
        db.upsert_pull_request_state(
            "example/repo",
            7,
            state="closed",
            head_branch=owner.pr_branch,
            head_sha="a" * 40,
            item_id=owner.id,
        )
        db.append_event(
            "pr",
            "7",
            "pr.conflict_verdict",
            actor="test",
            payload={
                "pr_number": 7,
                "owner_item_id": owner.id,
                "merge_item_id": "item-merge-pr-7",
                "conditions": ["wait_deadline"],
                "blocked_reason": "local gate is red",
                "verified_conflict": False,
            },
        )
        count = len(db.list_events(entity_type="pr", entity_id="7", limit=100))
        db.close()
        return count

    def _run(self, cfg_dir: Path, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli_main([*args, "--config-dir", str(cfg_dir)])
        return code, out.getvalue()

    def test_parser_accepts_audit_and_explicit_recover(self) -> None:
        from autofactory.cli import build_parser

        parser = build_parser()
        audit = parser.parse_args(["merge-recovery", "audit", "--json"])
        self.assertEqual((audit.mr_cmd, audit.as_json), ("audit", True))
        recover = parser.parse_args(
            ["merge-recovery", "recover", "--pr", "7", "--dry-run", "--json"]
        )
        self.assertEqual(
            (recover.mr_cmd, recover.pr, recover.dry_run, recover.as_json),
            ("recover", 7, True, True),
        )

    def test_audit_json_is_read_only_and_reports_landing_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            before = self._seed(root / "state")
            code, out = self._run(cfg_dir, "merge-recovery", "audit", "--json")
            self.assertEqual(code, 0, out)
            audit = json.loads(out)
            self.assertTrue(audit["read_only"])
            self.assertEqual(audit["count"], 1)
            self.assertEqual(audit["records"][0]["pr_number"], 7)
            self.assertTrue(audit["records"][0]["needs_recovery"])
            self.assertTrue(audit["landing_dry_run"]["unlanded"])
            db = FactoryDB(root / "state" / "factory.db")
            try:
                item = db.get_item("owner-7")
                self.assertIs(item.status, ItemStatus.DONE)
                self.assertEqual(
                    len(db.list_events(entity_type="pr", entity_id="7", limit=100)),
                    before,
                )
            finally:
                db.close()

    def test_recover_cli_dispatches_explicit_pr_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = self._config(root)
            self._seed(root / "state")
            fake = {
                "ok": True,
                "pr_number": 7,
                "new_pr_number": 97,
                "new_pr_url": "https://github.com/example/repo/pull/97",
            }
            with mock.patch(
                "autofactory.recovery.recover_closed_pr", return_value=fake
            ) as recover:
                code, out = self._run(
                    cfg_dir, "merge-recovery", "recover", "--pr", "7", "--json"
                )
            self.assertEqual(code, 0, out)
            payload = json.loads(out)
            self.assertEqual(payload["new_pr_number"], 97)
            recover.assert_called_once()
            args, kwargs = recover.call_args
            self.assertEqual(args[1], 7)
            self.assertEqual(kwargs["repo_dir"], root / "repo")
            self.assertEqual(kwargs["state_dir"], root / "state")
            self.assertEqual(kwargs["actor"], "operator")
