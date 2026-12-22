"""Headless tests for the optional Textual queue viewer (``autofactory tui``).

Skipped unless the ``tui`` extra is installed (``textual`` importable). The app
drives the real HTTP API through ``FactoryTestServer``; no pytest, no network.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory import resolver
from autofactory.api import FactoryAPI
from autofactory.autonomy import AutonomyStore
from autofactory.budgets import BudgetStore
from autofactory.cli import CLIError, FactoryClient
from autofactory.db import FactoryDB
from autofactory.limits import CapsView
from autofactory.models import (
    GateType,
    ItemKind,
    ItemStatus,
    LeasePurpose,
    NodeRole,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.roles import ROLE_STAGES, ROLE_TRACKS, RolesStore
from autofactory.scheduler import FactoryScheduler, REQUIRED_PIPELINE_STAGES
from autofactory.stagepolicy import StagePolicyStore
from tests.support import FactoryTestServer

try:
    import textual  # noqa: F401

    from textual.widgets import DataTable, Input, RichLog, Select, Static

    HAVE_TEXTUAL = True
except ImportError:  # the tui extra is optional
    HAVE_TEXTUAL = False

if HAVE_TEXTUAL:
    from autofactory.tui import (
        AutonomyScreen,
        ConfirmScreen,
        DetailScreen,
        DiscoveryScreen,
        FactoryTui,
        LimitsScreen,
        LogScreen,
        ReceiptScreen,
        RolesScreen,
        age_text,
        cap_changes,
        clean,
        group_items,
        human_wait_reason,
    )

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MARKERS = ("ZQXBLOCKERONE", "ZQXBLOCKERTWO", "ZQXBLOCKERTHREE")


def _plain(cell: object) -> str:
    return getattr(cell, "plain", str(cell))


def _closed_url() -> str:
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


@unittest.skipUnless(HAVE_TEXTUAL, "install autofactory[tui]")
class TuiHelperTests(unittest.TestCase):
    def test_clean_strips_control_characters_and_newlines(self) -> None:
        self.assertEqual(clean("a\x1b[31mb\x00c\r\nd"), "a[31mbc d")

    def test_age_text_scales_and_handles_garbage(self) -> None:
        stamp = "2026-01-01T00:00:00Z"
        base = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        self.assertEqual(age_text(stamp, now=base), "0s")
        self.assertEqual(age_text(stamp, now=base + 42), "42s")
        self.assertEqual(age_text(stamp, now=base + 600), "10m")
        self.assertEqual(age_text(stamp, now=base + 3 * 3600 + 600), "3h 10m")
        self.assertEqual(age_text("not a date"), "")
        self.assertEqual(age_text(""), "")

    def test_human_wait_reason_tokens(self) -> None:
        titles = {"item-a": "Alpha", "item-b": "Beta"}
        self.assertEqual(human_wait_reason("scheduler_paused"), "the scheduler is paused")
        self.assertEqual(
            human_wait_reason("blocked_by:item-a,item-b", titles), "blocked by Alpha, Beta"
        )
        self.assertEqual(
            human_wait_reason("waiting_behind:item-b", titles), "waiting behind Beta"
        )
        self.assertEqual(human_wait_reason("waiting_for_free_slot"), "waiting for a free worker slot")
        self.assertEqual(human_wait_reason("retry_backoff:120s"), "retry backoff, 120s left")
        self.assertEqual(
            human_wait_reason("unresolved_gate:gate-79e462e4e88b"),
            "waiting on your decision — the card below has it",
        )
        self.assertNotIn("79e462e4e88b", human_wait_reason("unresolved_gate:gate-79e462e4e88b"))
        self.assertEqual(human_wait_reason(""), "")

    def test_group_items_order_and_terminal_exclusion(self) -> None:
        items = [
            {"id": "1", "status": "queued", "stage": "fit_assessment"},
            {"id": "2", "status": "awaiting_approval", "stage": "fit_assessment"},
            {"id": "3", "status": "running", "stage": "pre_production"},
            {"id": "4", "status": "parked", "stage": "fit_assessment"},
            {"id": "5", "status": "queued", "stage": "intake_new"},
            {"id": "6", "status": "done", "stage": "done"},
            {"id": "7", "status": "retired", "stage": "retired"},
        ]
        groups = group_items(items)
        self.assertEqual(
            [label for label, _members in groups],
            ["Needs you", "Running", "Queued", "Held", "Discovery hold"],
        )
        self.assertEqual([member["id"] for _label, members in groups for member in members],
                         ["2", "3", "1", "4", "5"])

    def test_cap_changes_reads_effective_values(self) -> None:
        report = {
            "max_parallel_runs": 4,
            "tracks": {"production": 4, "support": 2},
            "file_limits": {"stages": {"authoring": 2}},
        }
        before = {"stages": {"authoring": 2}}
        after = {"max_parallel_runs": 6, "stages": {"authoring": 2}}
        changes = cap_changes(report, before, after)
        self.assertEqual(changes, ["Overall: 4 → 6"])
        self.assertEqual(cap_changes(report, before, before), [])


# One dropdown per setting the roles registry defines: the global default, one
# stream default per track, and one per stage. Derived, never pinned, so a new
# stage cannot silently stop the screen from mounting it.
ROLE_SELECTS = 1 + len(ROLE_TRACKS) + len(ROLE_STAGES)


@unittest.skipUnless(HAVE_TEXTUAL, "install autofactory[tui]")
class TuiAppTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.limits_path = self.root / "budget.json"
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda item: None) for stage in REQUIRED_PIPELINE_STAGES},
            caps_view=CapsView(
                BudgetStore(self.limits_path, max_cap=8),
                default_global_total=4,
                default_support_cap=2,
                max_cap=8,
            ),
            autonomy_store=AutonomyStore(self.root / "gate-autonomy.json"),
        )
        self.roles_path = self.root / "omp-roles.json"
        self.roles_store = RolesStore(
            self.roles_path,
            omp=SimpleNamespace(
                binary="omp",
                default_model="",
                stages={},
                configured_models=frozenset(),
            ),
        )
        self.roles_store._catalog = {
            "slots": [
                {"slot": "@plan", "model": "m/plan"},
                {"slot": "@task", "model": "m/task"},
            ],
            "fetched_at": "2026-01-01T00:00:00Z",
            "fetched_epoch": 1.0,
            "error": None,
        }
        self.db.ensure_scheduled_task(
            "discovery", "Discovery", interval_s=86400, timeout_s=1800, at_hour="02:00"
        )
        self.stage_policies = StagePolicyStore(
            self.root / "stage-policies.json",
            audit=lambda event, actor, payload: self.db.append_event(
                "stage_policies", "document", event, actor=actor, payload=payload
            ),
        )
        self.api = FactoryAPI(
            self.db,
            scheduler=self.scheduler,
            roles_store=self.roles_store,
            stage_policies=self.stage_policies,
            schedules_dir=self.root,
            budget_store=BudgetStore(
                self.root / "evict-budget.json",
                cfg=SimpleNamespace(
                    resolver=SimpleNamespace(turn_cost_usd=5.0, turn_time_s=4 * 3600)
                ),
            ),
        )
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    @contextlib.asynccontextmanager
    async def _running(self, size=(80, 24), base_url: str | None = None):
        app = FactoryTui(base_url or self.srv.base_url, db_path=self.db.db_path)
        async with app.run_test(size=size) as pilot:
            yield app, pilot

    async def wait_for(self, pilot, predicate, timeout: float = 8.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            await pilot.pause(0.05)
            try:
                if predicate():
                    return
            except Exception:
                continue
        self.fail("condition not met before the timeout")

    # ---- fixtures ----
    def _item(self, title: str, **kwargs):
        return self.db.create_item(
            kind=ItemKind.MODEL, title=title, stage=Stage.FIT_ASSESSMENT, **kwargs
        )

    def _running_item(self, title: str):
        item = self.db.create_item(
            kind=ItemKind.MODEL, title=title, stage=Stage.PRE_PRODUCTION
        )
        return self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )

    def _rows(self, table: DataTable) -> list[list[str]]:
        return [[_plain(cell) for cell in table.get_row_at(i)] for i in range(table.row_count)]

    def _events(self, event_type: str) -> list:
        return [
            event
            for event in self.db.list_recent_events(limit=100)
            if event.event_type == event_type
        ]

    # ---- tests ----
    async def test_initial_render_groups_items_in_order_and_hides_terminal(self) -> None:
        self._item("Alpha awaiting", status=ItemStatus.AWAITING_APPROVAL)
        self._running_item("Beta running")
        self._item("Gamma queued")
        self._item("Delta parked", status=ItemStatus.PARKED)
        self.db.create_item(
            kind=ItemKind.MODEL, title="Epsilon discovery", track=Track.DISCOVERY,
            source="discovery",
        )
        self.db.create_item(
            kind=ItemKind.MODEL, title="Zeta done", stage=Stage.DONE, status=ItemStatus.DONE
        )
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count == 10)
            table = app.screen.query_one(DataTable)
            self.assertEqual(len(table.columns), 4)
            rows = self._rows(table)
            labels = [row[0] for row in rows]
            self.assertEqual(
                labels,
                [
                    "Needs you (1)",
                    "waiting for approval",
                    "Running (1)",
                    "running",
                    "Queued (1)",
                    "queued",
                    "Held (1)",
                    "paused",
                    "Discovery hold (1)",
                    "queued",
                ],
            )
            titles = [row[2] for index, row in enumerate(rows) if index % 2 == 1]
            self.assertEqual(
                titles, ["Alpha awaiting", "Beta running", "Gamma queued", "Delta parked", "Epsilon discovery"]
            )
            self.assertNotIn("Zeta done", json.dumps(rows))

    async def test_update_pending_renders_one_line_from_the_status_key(self) -> None:
        deployed, target = "a" * 40, "b" * 40
        (self.root / "deploy-state.json").write_text(
            json.dumps({"deployed_head": deployed, "recorded_at": "2026-12-11T00:00:00Z"}),
            encoding="utf-8",
        )
        (self.root / "deploy-remote-main.json").write_text(
            json.dumps({"main_head": target, "checked_at": "2026-12-11T00:00:00Z"}),
            encoding="utf-8",
        )
        self._item("Work")
        line = f"update pending: {deployed[:12]} → {target[:12]}"
        async with self._running(size=(80, 24)) as (app, pilot):
            health = app.screen.query_one("#health")
            await self.wait_for(pilot, lambda: line in health.content.plain)
            self.assertEqual(health.content.plain.count(line), 1)
            # The header is one clipped row; the indicator must be visible in
            # the drawn cells, not merely present in the widget's content.
            self.assertIn(line, health.render_line(0).text)

    async def test_update_pending_clears_after_deploy_and_ignores_a_stale_banner(self) -> None:
        deployed, target = "a" * 40, "b" * 40
        state = self.root / "deploy-state.json"
        remote = self.root / "deploy-remote-main.json"
        state.write_text(
            json.dumps({"deployed_head": deployed, "recorded_at": "2026-12-11T00:00:00Z"}),
            encoding="utf-8",
        )
        remote.write_text(
            json.dumps(
                {
                    "main_head": target,
                    "checked_at": "2026-12-11T00:00:00Z",
                    "deployed_head": deployed,
                    "pending": True,
                }
            ),
            encoding="utf-8",
        )
        self._item("Work")
        line = f"update pending: {deployed[:12]} → {target[:12]}"
        async with self._running(size=(80, 24)) as (app, pilot):
            health = app.screen.query_one("#health")
            await self.wait_for(pilot, lambda: line in health.render_line(0).text)
            # The deploy script records the activated head and removes the
            # pending marker and cached remote head.
            state.write_text(
                json.dumps(
                    {"deployed_head": target, "recorded_at": "2026-12-11T00:00:00Z"}
                ),
                encoding="utf-8",
            )
            remote.unlink()
            (self.root / "deploy-pending.json").unlink(missing_ok=True)
            app.refresh_status()
            app.refresh_health()
            await self.wait_for(pilot, lambda: line not in health.content.plain)
            app._apply_health(
                {"banner": f"{line}; 3 item(s) parked at the attempt bound"}
            )
            await pilot.pause()
            self.assertNotIn("update pending", health.render_line(0).text)
            self.assertIn("3 item(s) parked at the attempt bound", health.content.plain)

    async def test_navigation_moves_the_cursor_and_enter_opens_detail(self) -> None:
        self._item("First item")
        self._item("Second item")
        async with self._running() as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 3)
            table = queue.query_one(DataTable)
            self.assertEqual(table.cursor_row, 0)
            await pilot.press("j")
            await pilot.press("j")
            self.assertEqual(table.cursor_row, 2)
            await pilot.press("k")
            self.assertEqual(table.cursor_row, 1)
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            body = app.screen.query_one("#detail-body").content.plain
            self.assertIn("First item", body)
            self.assertIn("production · fit check · queued", body)
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: app.screen is queue)

    async def test_autonomy_screen_groups_classes_and_toggles_one_live(self) -> None:
        self._item("Work")
        autonomy_path = self.root / "gate-autonomy.json"
        async with self._running(size=(120, 40)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count >= 1)
            held = self.db.create_item(
                kind=ItemKind.MODEL,
                title="Ambiguity holding",
                stage=Stage.INCLUSION_ASSESSMENT,
                status=ItemStatus.AWAITING_APPROVAL,
            )
            self.db.open_gate(
                held.id, GateType.SHIP_OR_RETIRE, "no recommendation", pause_item=False
            )
            await pilot.press("a")
            await self.wait_for(pilot, lambda: isinstance(app.screen, AutonomyScreen))
            table = app.screen.query_one("#autonomy-table", DataTable)
            flat = json.dumps(self._rows(table))
            for group in ("Gate types", "Other switches", "Low risk", "Medium risk", "High risk"):
                self.assertIn(group, flat)
            self.assertIn("Container build", flat)
            self.assertIn("runs approved container image builds", flat)
            self.assertIn("class:licence", flat)
            model = {row["key"]: row for row in app.screen.rows if row is not None}
            self.assertEqual(model["class:licence"]["label"], "License")
            self.assertFalse(model["class:licence"]["on"])
            self.assertTrue(model["class:licence"]["executable"])
            self.assertFalse(model["class:ambiguity"]["executable"])
            self.assertIn("not executable", flat)
            self.assertEqual(model["class:ambiguity"]["held_count"], 1)
            self.assertEqual(model["class:ambiguity"]["held_titles"], ["Ambiguity holding"])

            index = next(
                i
                for i, row in enumerate(app.screen.rows)
                if row is not None and row["key"] == "class:licence"
            )
            table.move_cursor(row=index)
            await pilot.press("enter")
            await self.wait_for(
                pilot,
                lambda: autonomy_path.exists()
                and json.loads(autonomy_path.read_text())
                .get("decision_classes", {})
                .get("licence")
                is True,
            )
            await self.wait_for(
                pilot,
                lambda: next(
                    row
                    for row in app.screen.rows
                    if row is not None and row["key"] == "class:licence"
                )["on"]
                is True,
            )
            self.assertIn(
                "Saved", app.screen.query_one("#autonomy-status").content.plain
            )
        updated = self._events("gate.autonomy_updated")
        self.assertEqual([event.actor for event in updated], ["tui"])
        self.assertEqual(updated[-1].payload["decision_class"], "licence")

    async def test_roles_screen_mounts_every_setting_and_saves_one_merged_put(self) -> None:
        self.roles_path.write_text(json.dumps({"default": "@task"}), encoding="utf-8")
        self._item("Work")
        async with self._running(size=(140, 48)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count >= 1)
            with mock.patch.object(
                app.client, "request", wraps=app.client.request
            ) as request:
                await pilot.press("m")
                await self.wait_for(pilot, lambda: isinstance(app.screen, RolesScreen))
                await self.wait_for(pilot, lambda: len(app.screen.query(Select)) == ROLE_SELECTS)
                screen = app.screen
                authoring = screen.query_one("#role-stage-authoring", Select)
                prompts = [prompt for prompt, _value in authoring._options]
                self.assertEqual(prompts[0], "inherit")
                self.assertIn("@task — m/task", prompts)
                self.assertIn("@plan — m/plan", prompts)
                self.assertEqual(screen.query_one("#role-default", Select).value, "@task")
                authoring.value = "@plan"
                await pilot.pause()
                await pilot.press("ctrl+s")
                await self.wait_for(
                    pilot,
                    lambda: any(
                        call.args[:2] == ("PUT", "/api/roles")
                        for call in request.call_args_list
                    ),
                )
            puts = [
                call
                for call in request.call_args_list
                if call.args[:2] == ("PUT", "/api/roles")
            ]
            self.assertEqual(len(puts), 1)
            self.assertEqual(
                puts[0].kwargs["body"]["roles"],
                {"default": "@task", "stage": {"authoring": "@plan"}},
            )
        report = self.roles_store.report()
        self.assertEqual(report["choices"]["default"], "@task")
        self.assertEqual(report["choices"]["stage"]["authoring"], "@plan")

    async def test_roles_refresh_issues_one_post(self) -> None:
        self._item("Work")
        self.roles_store.refresh_catalog = lambda: self.roles_store.catalog()
        async with self._running(size=(140, 48)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count >= 1)
            with mock.patch.object(
                app.client, "request", wraps=app.client.request
            ) as request:
                await pilot.press("m")
                await self.wait_for(pilot, lambda: isinstance(app.screen, RolesScreen))
                await self.wait_for(pilot, lambda: len(app.screen.query(Select)) == ROLE_SELECTS)
                await pilot.press("ctrl+r")
                await self.wait_for(
                    pilot,
                    lambda: any(
                        call.args[:2] == ("POST", "/api/roles/refresh")
                        for call in request.call_args_list
                    ),
                )
                await pilot.pause()
            posts = [
                call
                for call in request.call_args_list
                if call.args[:2] == ("POST", "/api/roles/refresh")
            ]
            self.assertEqual(len(posts), 1)

    async def test_roles_screen_shows_file_and_catalog_errors(self) -> None:
        self.roles_path.write_text("{not json", encoding="utf-8")
        self.roles_store._catalog["slots"] = []
        self.roles_store._catalog["error"] = "RuntimeError: boom"
        self._item("Work")
        async with self._running(size=(140, 48)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count >= 1)
            await pilot.press("m")
            await self.wait_for(pilot, lambda: isinstance(app.screen, RolesScreen))
            errors = app.screen.query_one("#roles-errors", Static).content.plain
            self.assertIn("omp-roles.json", errors)
            self.assertIn("RuntimeError: boom", errors)

    async def test_pending_decision_opens_with_what_why_and_the_action(self) -> None:
        item = self._item("t100 arm64 build")
        self.db.open_gate(
            item.id,
            "asset_acquisition",
            "t100 build gate",
            gate_id="gate-t100-build",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "cost_usd": 0.0,
                "duration_h": 0.75,
                "why": "Approve the exact build: Execute the approved arm64 image build",
                "items": [
                    {
                        "kind": "build",
                        "summary": (
                            "Execute the approved arm64 image build on a GB10 node "
                            "(arm64/sm_121a) from a checkout of the PR #18 head: "
                            "docker build --platform linux/arm64"
                        ),
                    }
                ],
            },
        )
        # A second gate keeps this one from being the item's last blocker.
        self.db.open_gate(item.id, "post_fit", "t100 fit gate", gate_id="gate-t100-fit")
        async with self._running(size=(120, 40)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count == 2)
            await pilot.press("j")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            body = app.screen.query_one("#detail-body").content.plain
        labels = [
            "What this decides",
            "Why it needs you",
            "If you approve",
            "Risk of approving",
            "If you decline",
            "Expiry",
            "Item",
        ]
        positions = [body.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions), body)
        # The decision block comes before the stage bars and facts.
        self.assertLess(body.index("What this decides"), body.index("0 of 5 stages done"))
        self.assertIn("No agent may commit fleet resources on its own", body)
        self.assertIn("docker build --platform linux/arm64", body)
        self.assertIn("no new spending · 0.75 h of fleet time", body)
        self.assertIn("A failed build still costs the fleet time", body)
        self.assertIn(f"{self.srv.base_url}/board/items/{item.id}/detail/", body)
        # No gate ids and no payload JSON on the first screen.
        for noise in ("gate-t100-build", "gate-t100-fit", "gate_type", "{"):
            self.assertNotIn(noise, body)

    async def test_pause_confirmation_sends_nothing_on_no_and_pauses_on_yes(self) -> None:
        self._item("Work")
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count == 2)
            await pilot.press("p")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            text = app.screen.query_one("#confirm-box").children[0].content.plain
            self.assertIn("Pause scheduling?", text)
            self.assertIn("Running work finishes", text)
            await pilot.press("n")
            await pilot.pause(0.2)
            self.assertFalse(self.scheduler.paused)
            self.assertEqual(self._events("scheduler.paused"), [])

            await pilot.press("p")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            await pilot.press("y")
            await self.wait_for(pilot, lambda: self.scheduler.paused)
            paused = self._events("scheduler.paused")
            self.assertEqual([event.actor for event in paused], ["tui"])

    async def test_resume_from_the_tui_mints_its_own_one_time_intent(self) -> None:
        self._item("Work")
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count == 2)
            await pilot.press("p")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            await pilot.press("y")
            await self.wait_for(pilot, lambda: self.scheduler.paused)

            await pilot.press("p")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            text = app.screen.query_one("#confirm-box").children[0].content.plain
            self.assertIn("Resume scheduling?", text)
            await pilot.press("y")
            await self.wait_for(pilot, lambda: not self.scheduler.paused)
        resumed = self._events("scheduler.resumed")
        self.assertEqual([event.actor for event in resumed], ["tui"])
        rows = self.db._conn().execute(
            "SELECT actor, source, used_at FROM resume_intents"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actor"], rows[0]["source"]), ("tui", "tui"))
        self.assertTrue(rows[0]["used_at"])

    async def test_limits_save_preserves_untouched_keys_and_shows_400_detail(self) -> None:
        self._item("Work")
        self.limits_path.write_text(
            json.dumps({"caps": {"stages": {"authoring": 2}}}), encoding="utf-8"
        )
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count > 0)
            await pilot.press("c")
            await self.wait_for(pilot, lambda: isinstance(app.screen, LimitsScreen))
            screen = app.screen
            table = screen.query_one(DataTable)
            self.assertEqual(table.row_count, 19)
            self.assertEqual(self._rows(table)[0][:2], ["Overall", "4"])
            self.assertEqual(self._rows(table)[0][3], "config default")
            self.assertEqual(self._rows(table)[1][:2], ["Merge repairs", "unlimited"])
            self.assertEqual(self._rows(table)[1][3], "config default")
            self.assertEqual(self._rows(table)[2][:2], ["Merge lane", "unlimited"])
            self.assertEqual(self._rows(table)[2][3], "config default")
            fit = table.get_row_index("stages:fit_assessment")
            self.assertEqual(self._rows(table)[fit][:2], ["Stage: fit check", "no cap"])

            await pilot.press("plus")
            await pilot.pause(0.1)
            self.assertEqual(self._rows(table)[0][:2], ["Overall", "5"])
            await pilot.press("s")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            confirm = app.screen.query_one("#confirm-box").children[0].content.plain
            self.assertIn("Overall: 4 → 5", confirm)
            self.assertIn("next scheduler tick", confirm)
            await pilot.press("y")
            await self.wait_for(
                pilot, lambda: json.loads(self.limits_path.read_text())["caps"].get("max_parallel_runs") == 5
            )
            written = json.loads(self.limits_path.read_text())["caps"]
            self.assertEqual(written["stages"], {"authoring": 2})
            audit = self._events("scheduler.limits_updated")
            self.assertEqual([event.actor for event in audit], ["tui"])
            self.assertIn("Saved", screen.query_one("#limits-status").content.plain)
            self.assertIs(app.screen, screen)

            # The repair lever round-trips through the save path too: unlimited
            # first becomes 1, then 2, and the confirm speaks the words.
            table.move_cursor(row=1)
            await pilot.press("plus")
            await pilot.pause(0.1)
            self.assertEqual(self._rows(table)[1][:2], ["Merge repairs", "1"])
            await pilot.press("plus")
            await pilot.pause(0.1)
            self.assertEqual(self._rows(table)[1][:2], ["Merge repairs", "2"])
            await pilot.press("s")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            confirm = app.screen.query_one("#confirm-box").children[0].content.plain
            self.assertIn("Merge repairs: unlimited → 2", confirm)
            await pilot.press("y")
            await self.wait_for(
                pilot,
                lambda: json.loads(self.limits_path.read_text())["caps"].get("merge_repair") == 2,
            )
            self.assertEqual(
                json.loads(self.limits_path.read_text())["caps"]["stages"], {"authoring": 2}
            )

            # The merge-lane lever round-trips too: unlimited becomes 1 in the file.
            table.move_cursor(row=2)
            await pilot.press("plus")
            await pilot.pause(0.1)
            self.assertEqual(self._rows(table)[2][:2], ["Merge lane", "1"])
            await pilot.press("s")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            confirm = app.screen.query_one("#confirm-box").children[0].content.plain
            self.assertIn("Merge lane: unlimited → 1", confirm)
            await pilot.press("y")
            await self.wait_for(
                pilot,
                lambda: json.loads(self.limits_path.read_text())["caps"].get("merge_lane_cap") == 1,
            )

            # A cap above the daemon's ceiling is refused by the API, naming it.
            table.move_cursor(row=table.get_row_index("stages:fit_assessment"))
            await pilot.press("enter")
            await pilot.press("9")
            await pilot.press("enter")
            await pilot.pause(0.1)
            self.assertEqual(self._rows(table)[fit][:2], ["Stage: fit check", "9"])
            await pilot.press("s")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            await pilot.press("y")
            await self.wait_for(pilot, lambda: screen.error_text != "")
            status = screen.query_one("#limits-status").content.plain
            self.assertIn("Error: stages.fit_assessment must be <= 8", status)
            self.assertNotIn("{", status)
            self.assertIs(app.screen, screen)
            self.assertEqual(
                json.loads(self.limits_path.read_text())["caps"]["stages"],
                {"authoring": 2},
            )

    async def test_limits_screen_shows_the_discovery_track_and_its_stages(self) -> None:
        self._item("Work")
        self.stage_policies.write(
            {
                "intake_new": {
                    "enabled": True,
                    "per_tick": 3,
                    "per_day": 12,
                    "max_in_flight": 2,
                }
            }
        )
        self.db.create_item(
            kind=ItemKind.MODEL,
            title="Held candidate",
            stage=Stage.INTAKE_NEW,
            track=Track.DISCOVERY,
        )
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count > 0)
            await pilot.press("c")
            await self.wait_for(pilot, lambda: isinstance(app.screen, LimitsScreen))
            screen = app.screen
            table = screen.query_one(DataTable)
            rows = self._rows(table)

            track = rows[table.get_row_index("tracks:discovery")]
            self.assertEqual(track[:2], ["Track: discovery", "4 (inert)"])
            self.assertEqual(track[3], "follows overall")
            scout = rows[table.get_row_index("discovery:scout")]
            self.assertEqual(scout[:2], ["Stage: scout", "daily 02:00"])
            self.assertEqual(scout[3], "discovery screen (d)")
            intake = rows[table.get_row_index("discovery:intake_new")]
            self.assertEqual(
                intake[:2], ["Stage: new candidate", "3/tick · 12/day · 2 in flight"]
            )
            self.assertEqual(intake[2], "1")
            repin = rows[table.get_row_index("discovery:intake_repin")]
            self.assertEqual(repin[:2], ["Stage: pin refresh", "budget-driven"])
            self.assertIn("press d", screen.query_one("#limits-head").content.plain)

            # A read-only row refuses the edit and says where the setting lives.
            table.move_cursor(row=table.get_row_index("discovery:scout"))
            await pilot.press("plus")
            await pilot.pause(0.1)
            self.assertEqual(
                self._rows(table)[table.get_row_index("discovery:scout")][:2],
                ["Stage: scout", "daily 02:00"],
            )
            self.assertIn("discovery screen", screen.query_one("#limits-status").content.plain)

            # d opens the one screen that edits the discovery stages.
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            self.assertEqual(app.screen.query_one(DataTable).row_count, 3)

    async def test_log_screen_follows_appends_and_handles_reset(self) -> None:
        item = self._item("Log item")
        log_path = self.root / "run.log"
        log_path.write_text("first line\n", encoding="utf-8")
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
            run_id="run-log-1",
            log_path=str(log_path),
        )
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count == 2)
            app.screen.query_one(DataTable).move_cursor(row=1)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: isinstance(app.screen, LogScreen))
            log = app.screen.query_one(RichLog)
            await self.wait_for(pilot, lambda: any("first line" in line.text for line in log.lines))
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write("second line\n")
            await self.wait_for(
                pilot, lambda: any("second line" in line.text for line in log.lines)
            )
            log_path.write_text("reset line\n", encoding="utf-8")
            await self.wait_for(
                pilot, lambda: any("reset line" in line.text for line in log.lines)
            )
            lines = [line.text for line in log.lines]
            self.assertIn("── log reset ──", lines)
            self.assertNotIn("second line", lines)

    # ---- boot log sources ----
    def _perf_run(self, run_id: str = "run-boot-1") -> tuple[Any, Path]:
        """A performance stage run whose live stream lands in ``legs/<label>``."""
        item = self._item("Boot log item")
        receipt = self.root / "receipts" / item.id / run_id
        receipt.mkdir(parents=True)
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
            run_id=run_id,
            log_path=str(receipt / "run.log"),
        )
        return item, receipt

    async def _open_log(self, app, pilot) -> LogScreen:
        await self.wait_for(
            pilot, lambda: app.screen.query_one(DataTable).row_count == 2
        )
        app.screen.query_one(DataTable).move_cursor(row=1)
        await pilot.press("l")
        await self.wait_for(pilot, lambda: isinstance(app.screen, LogScreen))
        return app.screen

    async def test_log_screen_opens_a_perf_run_on_its_boot_log(self) -> None:
        _item, receipt = self._perf_run()
        boot = receipt / "legs" / "a1" / "run.log"
        boot.parent.mkdir(parents=True)
        boot.write_text("serve: model loaded\n", encoding="utf-8")
        (receipt / "run.log").write_text("", encoding="utf-8")
        async with self._running(size=(120, 30)) as (app, pilot):
            screen = await self._open_log(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(
                pilot, lambda: any("model loaded" in line.text for line in log.lines)
            )
            self.assertEqual(screen.source, "boot:a1")
            head = screen.query_one("#log-head").content.plain
            self.assertIn("boot log a1", head)
            self.assertNotIn("absent", head)

    async def test_log_screen_cycles_sources_and_reports_absent_ones(self) -> None:
        _item, receipt = self._perf_run("run-boot-cycle")
        leg = receipt / "legs" / "a1"
        leg.mkdir(parents=True)
        (leg / "run.log").write_text("boot line\n", encoding="utf-8")
        (leg / "serve-live-node-a.log").write_text("serve line\n", encoding="utf-8")
        async with self._running(size=(120, 30)) as (app, pilot):
            screen = await self._open_log(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(pilot, lambda: len(screen.sources) == 5)
            self.assertEqual(screen.source, "boot:a1")
            seen = [screen.source]
            for _ in range(4):
                await pilot.press("t")
                await pilot.pause(0.05)
                seen.append(screen.source)
            self.assertEqual(
                seen,
                [
                    "boot:a1",
                    "serve:a1:node-a",
                    "launch:a1",
                    "watchdog:a1",
                    "transcript",
                ],
            )
            # The absent sources say so in the head and in the pane, never blank.
            head = screen.query_one("#log-head").content.plain
            self.assertIn("(absent)", head)
            self.assertIn(
                "waiting for stage transcript",
                "\n".join(line.text for line in log.lines),
            )
            # A present source is reachable again by cycling.
            await pilot.press("t")
            await self.wait_for(
                pilot, lambda: any("boot line" in line.text for line in log.lines)
            )
            self.assertEqual(screen.source, "boot:a1")

    async def test_log_screen_tails_a_growing_boot_log_and_holds_a_scrolled_view(self) -> None:
        _item, receipt = self._perf_run("run-boot-grow")
        boot = receipt / "legs" / "a1" / "run.log"
        boot.parent.mkdir(parents=True)
        boot.write_text("".join(f"boot {i:03d}\n" for i in range(200)), encoding="utf-8")
        async with self._running(size=(100, 24)) as (app, pilot):
            screen = await self._open_log(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(pilot, lambda: len(log.lines) >= 200)
            await pilot.pause(0.3)
            self.assertEqual(screen.source, "boot:a1")
            self.assertTrue(screen._following())
            with boot.open("a", encoding="utf-8") as handle:
                handle.write("appended live\n")
            await self.wait_for(
                pilot, lambda: any("appended live" in line.text for line in log.lines)
            )
            await pilot.pause(0.3)
            self.assertEqual(log.scroll_y, log.max_scroll_y)

            for _ in range(5):
                await pilot.press("k")
            await pilot.pause(0.2)
            scrolled = log.scroll_y
            self.assertLess(scrolled, log.max_scroll_y)
            self.assertFalse(screen._following())
            with boot.open("a", encoding="utf-8") as handle:
                handle.write("appended while scrolled\n")
            await self.wait_for(
                pilot,
                lambda: any("appended while scrolled" in line.text for line in log.lines),
            )
            await pilot.pause(0.3)
            self.assertAlmostEqual(log.scroll_y, scrolled, delta=0.5)
            self.assertFalse(screen._following())

    async def test_log_screen_waits_for_a_boot_log_with_run_and_node(self) -> None:
        item, receipt = self._perf_run("run-boot-wait")
        self.db.upsert_node("node-a", NodeRole.HEAD)
        self.db.create_lease(
            holder=f"perf:{item.id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-a"],
            item_id=item.id,
            expires_at=time.time() + 3600,
            reason="test boot",
        )
        async with self._running(size=(120, 30)) as (app, pilot):
            screen = await self._open_log(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(
                pilot,
                lambda: any("waiting for boot log" in line.text for line in log.lines),
            )
            waiting = "\n".join(line.text for line in log.lines)
            self.assertIn("run-boot-wait", waiting)
            self.assertIn("node-a", waiting)
            # The boot log appears while the screen waits: the pane adopts it.
            boot = receipt / "legs" / "a1" / "run.log"
            boot.parent.mkdir(parents=True)
            boot.write_text("boot appears\n", encoding="utf-8")
            await self.wait_for(
                pilot, lambda: any("boot appears" in line.text for line in log.lines)
            )
            self.assertEqual(screen.source, "boot:a1")

    # ---- position across a refresh ----
    def _long_log(self, lines: int = 200, name: str = "long.log") -> Path:
        item = self._item("Long log item")
        log_path = self.root / name
        log_path.write_text("".join(f"line {i:03d}\n" for i in range(lines)), encoding="utf-8")
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
            run_id="run-long",
            log_path=str(log_path),
        )
        return log_path

    async def _open_long_log(self, app, pilot, log_path: Path, lines: int = 200):
        queue = app.screen
        await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 2)
        queue.query_one(DataTable).move_cursor(row=1)
        await pilot.press("l")
        await self.wait_for(pilot, lambda: isinstance(app.screen, LogScreen))
        log = app.screen.query_one(RichLog)
        await self.wait_for(pilot, lambda: len(log.lines) >= lines)
        await pilot.pause(0.3)
        return app.screen, log

    async def test_log_screen_keeps_the_reader_position_when_the_tail_grows(self) -> None:
        log_path = self._long_log()
        async with self._running() as (app, pilot):
            screen, log = await self._open_long_log(app, pilot, log_path)
            self.assertTrue(screen._following())
            for _ in range(5):
                await pilot.press("k")
            await pilot.pause(0.2)
            scrolled = log.scroll_y
            self.assertLess(scrolled, log.max_scroll_y)
            self.assertFalse(screen._following())

            with log_path.open("a", encoding="utf-8") as handle:
                handle.write("appended while scrolled\n")
            await self.wait_for(
                pilot,
                lambda: any("appended while scrolled" in line.text for line in log.lines),
            )
            await pilot.pause(0.3)
            # The refresh appended the line without moving the reader's view.
            self.assertAlmostEqual(log.scroll_y, scrolled, delta=0.5)
            self.assertFalse(screen._following())

            # f means "follow the tail now": one press resumes from the end.
            await pilot.press("f")
            await pilot.pause(0.2)
            self.assertTrue(screen._following())
            self.assertGreaterEqual(log.scroll_y, log.max_scroll_y - 0.5)

    async def test_log_scroll_control_the_old_follow_rule_loses_the_position(self) -> None:
        """Control: without the at-the-end guard, one append throws the view away."""
        log_path = self._long_log(name="control.log")
        async with self._running() as (app, pilot):
            screen, log = await self._open_long_log(app, pilot, log_path)
            for _ in range(5):
                await pilot.press("k")
            await pilot.pause(0.2)
            scrolled = log.scroll_y
            self.assertLess(scrolled, log.max_scroll_y)

            with mock.patch.object(LogScreen, "_following", lambda self: self.follow):
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write("appended under the old rule\n")
                await self.wait_for(
                    pilot,
                    lambda: any("appended under the old rule" in line.text for line in log.lines),
                )
                await pilot.pause(0.3)
            self.assertGreater(log.scroll_y, scrolled + 0.5)

    async def test_limits_repaint_keeps_the_cursor_on_the_same_cap(self) -> None:
        self._item("Work")
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query_one(DataTable).row_count > 0)
            await pilot.press("c")
            await self.wait_for(pilot, lambda: isinstance(app.screen, LimitsScreen))
            table = app.screen.query_one(DataTable)
            before = self._rows(table)
            table.move_cursor(row=3)
            await pilot.press("plus")
            await pilot.pause(0.1)
            self.assertEqual(table.cursor_row, 3)
            # The second press must land on the same cap; a cursor reset would raise
            # Overall (row 0) instead and leave row 3 one step short.
            await pilot.press("plus")
            await pilot.pause(0.1)
            after = self._rows(table)
            self.assertEqual(table.cursor_row, 3)
            self.assertEqual(int(after[3][1]), int(before[3][1]) + 2)
            self.assertEqual(after[0][1], before[0][1])

    # ---- discovery track ----
    async def test_discovery_screen_toggles_and_saves_a_stage_through_the_api(self) -> None:
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query(DataTable) != [])
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            screen = app.screen
            table = screen.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 3)
            table.move_cursor(row=1)  # intake_new
            await pilot.press("t")
            await pilot.press("s")
            await self.wait_for(
                pilot, lambda: self.stage_policies.policies().intake_new.enabled
            )
            await self.wait_for(
                pilot, lambda: "Saved" in screen.query_one("#track-status").content.plain
            )
            audit = self._events("stage_policies.updated")
            self.assertEqual(audit[-1].actor, "tui")
            self.assertEqual(audit[-1].payload["after"]["intake_new"]["enabled"], True)

    async def test_discovery_screen_edits_the_scout_schedule(self) -> None:
        async with self._running() as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query(DataTable) != [])
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            table = app.screen.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 3)
            table.move_cursor(row=0)  # scout
            await pilot.press("t")
            await pilot.press("s")
            await self.wait_for(
                pilot,
                lambda: self.db.get_scheduled_task("discovery").enabled is False,
            )

    async def test_discovery_screen_edits_per_day_and_saves_it(self) -> None:
        async with self._running(size=(120, 30)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query(DataTable) != [])
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            screen = app.screen
            table = screen.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 3)
            table.move_cursor(row=1, column=table.get_column_index("per_day"))
            await pilot.press("e")
            screen.query_one("#track-input", Input).value = "5"
            await pilot.press("enter")
            await pilot.press("s")
            await self.wait_for(
                pilot, lambda: self.stage_policies.policies().intake_new.per_day == 5
            )
            after = self._events("stage_policies.updated")[-1].payload["after"]
            self.assertEqual(after["intake_new"]["per_day"], 5)
            # The other stage is untouched, not reset by this stage's save.
            self.assertEqual(after["intake_repin"]["per_day"], 0)

    async def test_discovery_screen_edits_the_intake_cadence(self) -> None:
        async with self._running(size=(120, 30)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query(DataTable) != [])
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            screen = app.screen
            table = screen.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 3)
            table.move_cursor(row=1, column=table.get_column_index("cadence"))
            await pilot.press("e")
            screen.query_one("#track-input", Input).value = "600"
            await pilot.press("enter")
            await pilot.press("s")
            await self.wait_for(
                pilot, lambda: self.stage_policies.policies().intake_new.min_interval_s == 600.0
            )

    async def test_discovery_screen_refuses_a_negative_cap(self) -> None:
        async with self._running(size=(120, 30)) as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query(DataTable) != [])
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            screen = app.screen
            table = screen.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 3)
            table.move_cursor(row=1, column=table.get_column_index("per_day"))
            await pilot.press("e")
            screen.query_one("#track-input", Input).value = "-1"
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: bool(screen.error_text))
            self.assertIn(
                "at least", screen.query_one("#track-status").content.plain
            )
            await pilot.press("s")
            await pilot.pause(0.3)
            self.assertEqual(self.stage_policies.policies().intake_new.per_day, 8)
            self.assertEqual(self._events("stage_policies.updated"), [])

    async def test_discovery_screen_is_read_only_without_the_api(self) -> None:
        async with self._running(base_url="http://127.0.0.1:1") as (app, pilot):
            await self.wait_for(pilot, lambda: app.screen.query(DataTable) != [])
            await pilot.press("d")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DiscoveryScreen))
            screen = app.screen
            self.assertEqual(screen.payload, {})
            await self.wait_for(
                pilot,
                lambda: "read-only"
                in screen.query_one("#track-status").content.plain,
            )

    # ---- receipts view ----
    def _heartbeat(self, mono: float, *, tail: str = "attached", serve: str = "alive",
                   node: str = "up") -> dict:
        stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        return {
            "v": 1,
            "t": stamp.replace("+00:00", "Z"),
            "mono": mono,
            "run": "run-receipt",
            "task": "t1",
            "tail": tail,
            "src": "serve:198.51.100.31",
            "sources": [
                {"src": "serve:198.51.100.31", "bytes": 40, "lines": 2, "off": 40,
                 "age_s": 2.0, "at_t": stamp.replace("+00:00", "Z")}
            ],
            "node": node,
            "node_ev": {"src": "cluster_status", "ts": stamp, "reachable": node == "up", "detail": ""},
            "ctr": "up",
            "serve": serve,
            "exit": None,
            "rotated": 0,
            "state": tail,
        }

    def _receipt(self, name: str, *, lines: int = 40, frames: int = 2,
                 serve: str = "alive") -> Path:
        receipt = self.root / "receipts" / "item-1" / name
        receipt.mkdir(parents=True)
        (receipt / "run.log").write_text(
            "".join(
                f"2026-12-09T12:00:00.000Z [serve:198.51.100.31] line {index:03d}\n"
                for index in range(lines)
            ),
            encoding="utf-8",
        )
        with (receipt / "run.heartbeat.jsonl").open("w", encoding="utf-8") as handle:
            for index in range(frames):
                handle.write(json.dumps(self._heartbeat(1.0 + index, serve=serve)) + "\n")
        return receipt

    async def _open_receipts(self, app, pilot) -> ReceiptScreen:
        await pilot.pause(0.2)
        await pilot.press("L")
        await self.wait_for(pilot, lambda: isinstance(app.screen, ReceiptScreen))
        return app.screen

    async def test_receipts_screen_lists_each_run_with_the_verdict_of_its_evidence(self) -> None:
        app = FactoryTui(self.srv.base_url, [self.root / "receipts"])
        async with app.run_test(size=(100, 30)) as pilot:
            # A slow app startup must not age the fixture heartbeat past the
            # verdict's three-interval freshness window before the view reads it.
            self._receipt("run-quiet")
            bare = self.root / "receipts" / "item-2" / "run-noheartbeat"
            bare.mkdir(parents=True)
            (bare / "run.log").write_text("only a line\n", encoding="utf-8")
            screen = await self._open_receipts(app, pilot)
            await self.wait_for(pilot, lambda: screen.query_one(DataTable).row_count == 2)
            rows = {row[0]: row for row in self._rows(screen.query_one(DataTable))}
            self.assertEqual(rows["run-quiet"][1], "quiet")
            self.assertEqual(rows["run-noheartbeat"][1], "unresolvable")
            state = screen.query_one("#receipt-state").content.plain
            self.assertIn("quiet", state)
            self.assertIn("ctr up", state)
            self.assertIn("serve alive", state)
            self.assertIn("node up", state)
            self.assertIn("probe 2s", state)

    async def test_receipts_screen_keeps_the_offset_when_the_log_grows(self) -> None:
        receipt = self._receipt("run-long", lines=200)
        app = FactoryTui(self.srv.base_url, [self.root / "receipts"])
        async with app.run_test(size=(100, 24)) as pilot:
            screen = await self._open_receipts(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(pilot, lambda: len(log.lines) >= 200)
            await pilot.pause(0.3)
            self.assertEqual(log.scroll_y, log.max_scroll_y)
            await pilot.press("b")
            await pilot.pause(0.2)
            scrolled = log.scroll_y
            self.assertLess(scrolled, log.max_scroll_y)
            with (receipt / "run.log").open("a", encoding="utf-8") as handle:
                handle.write("appended to the receipt\n")
            await self.wait_for(
                pilot,
                lambda: any("appended to the receipt" in line.text for line in log.lines),
            )
            await pilot.pause(0.3)
            self.assertAlmostEqual(log.scroll_y, scrolled, delta=0.5)

    async def test_receipts_offset_control_the_old_follow_rule_moves_the_reader(self) -> None:
        """Control: with the at-the-end guard reverted, one append moves the reader."""
        receipt = self._receipt("run-control", lines=200)
        app = FactoryTui(self.srv.base_url, [self.root / "receipts"])
        async with app.run_test(size=(100, 24)) as pilot:
            screen = await self._open_receipts(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(pilot, lambda: len(log.lines) >= 200)
            await pilot.pause(0.3)
            await pilot.press("b")
            await pilot.pause(0.2)
            scrolled = log.scroll_y
            self.assertLess(scrolled, log.max_scroll_y)
            with mock.patch("autofactory.tui.at_the_end", lambda log: True):
                with (receipt / "run.log").open("a", encoding="utf-8") as handle:
                    handle.write("appended under the old rule\n")
                await self.wait_for(
                    pilot,
                    lambda: any("appended under the old rule" in line.text for line in log.lines),
                )
                await pilot.pause(0.3)
            self.assertGreater(log.scroll_y, scrolled + 0.5)

    async def test_receipts_screen_rereads_a_rewritten_log(self) -> None:
        receipt = self._receipt("run-rotated")
        app = FactoryTui(self.srv.base_url, [self.root / "receipts"])
        async with app.run_test(size=(100, 24)) as pilot:
            screen = await self._open_receipts(app, pilot)
            log = screen.query_one(RichLog)
            await self.wait_for(
                pilot, lambda: any("line 000" in line.text for line in log.lines)
            )
            (receipt / "run.log").write_text(
                "fresh first line\nfresh second line\n", encoding="utf-8"
            )
            await pilot.press("r")
            await self.wait_for(
                pilot, lambda: any("fresh second line" in line.text for line in log.lines)
            )
            text = "\n".join(line.text for line in log.lines)
            self.assertNotIn("line 000", text)

    async def test_offline_shows_the_unreachable_line_without_raising(self) -> None:
        async with self._running(base_url=_closed_url()) as (app, pilot):
            await self.wait_for(
                pilot,
                lambda: "Cannot reach autofactoryd"
                in app.screen.query_one("#health").content.plain,
            )
            self.assertTrue(app.offline)
            self.assertTrue(app.error_text.startswith("Cannot reach autofactoryd at http://"))

    async def test_external_payloads_never_render_as_json_or_blobs(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Marker item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.AWAITING_APPROVAL,
            spec={"blob": MARKERS[0]},
            fit={"blob": MARKERS[1]},
            inclusion={"blob": MARKERS[2]},
        )
        self.db.open_gate(
            item.id,
            GateType.POST_FIT,
            "Needs a decision",
            details={"blob": MARKERS[0]},
            pause_item=False,
        )
        log_path = self.root / "marker.log"
        log_path.write_text("a plain log line\n", encoding="utf-8")
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
            run_id="run-marker",
            log_path=str(log_path),
        )
        self.db.finish_stage_run("run-marker", status="finished", output={"blob": MARKERS[1]})
        async with self._running(size=(120, 30)) as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 2)
            table = queue.query_one(DataTable)
            self.assertEqual(len(table.columns), 6)
            texts = [cell for row in self._rows(table) for cell in row]
            texts.append(queue.query_one("#health").content.plain)
            table.move_cursor(row=1)
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            texts.append(app.screen.query_one("#detail-body").content.plain)
            await pilot.press("escape")
            await self.wait_for(pilot, lambda: app.screen is queue)
            table.move_cursor(row=1)
            await pilot.press("l")
            await self.wait_for(pilot, lambda: isinstance(app.screen, LogScreen))
            log = app.screen.query_one(RichLog)
            await self.wait_for(pilot, lambda: any("plain log line" in line.text for line in log.lines))
            texts.extend(line.text for line in log.lines)
            blob = "\n".join(texts)
            for marker in MARKERS:
                self.assertNotIn(marker, blob)
            for token in ('{"', "{'", "None", "True", "False"):
                self.assertNotIn(token, blob)


    async def test_a_title_change_repaints_without_moving_the_cursor_or_view(self) -> None:
        items = [self._item(f"Item {index:02d}") for index in range(30)]
        async with self._running(size=(100, 16)) as (app, pilot):
            queue = app.screen
            table = queue.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 31)
            # Settle the cursor's own scroll before choosing a viewport, so the
            # recorded values are exactly what the operator left on screen.
            table.move_cursor(row=20)
            await pilot.pause()
            table.scroll_to(y=8, animate=False, immediate=True)
            await pilot.pause()
            cursor = queue.current_item_id()
            top = table.scroll_y
            self.assertEqual(top, 8)
            self.assertTrue(cursor)
            self.db.update_item(items[0].id, title="Renamed item")
            await pilot.press("r")
            await self.wait_for(
                pilot,
                lambda: any("Renamed item" in row for row in self._rows(table)),
            )
            self.assertEqual(queue.current_item_id(), cursor)
            self.assertEqual(table.scroll_y, top)

    async def test_an_appended_item_keeps_the_cursor_and_the_top_row(self) -> None:
        for index in range(30):
            self._item(f"Item {index:02d}")
        async with self._running(size=(100, 16)) as (app, pilot):
            queue = app.screen
            table = queue.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 31)
            table.move_cursor(row=20)
            await pilot.pause()
            table.scroll_to(y=8, animate=False, immediate=True)
            await pilot.pause()
            cursor = queue.current_item_id()
            top = table.scroll_y
            self.assertEqual(top, 8)
            self._item("Appended item")
            await pilot.press("r")
            await self.wait_for(pilot, lambda: table.row_count == 32)
            self.assertEqual(queue.current_item_id(), cursor)
            self.assertEqual(table.scroll_y, top)

    async def test_ticks_pause_under_a_modal_and_resume_with_one_fetch(self) -> None:
        self._item("Work")
        async with self._running() as (app, pilot):
            queue = app.screen
            table = queue.query_one(DataTable)
            await self.wait_for(pilot, lambda: table.row_count == 2)
            with mock.patch.object(
                app.client, "request", wraps=app.client.request
            ) as request:
                def item_fetches() -> list:
                    return [
                        call
                        for call in request.call_args_list
                        if call.args[:2] == ("GET", "/api/items")
                    ]

                table.move_cursor(row=1)
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
                await pilot.pause(2.3)
                await pilot.pause(2.3)
                self.assertEqual(item_fetches(), [])
                # A due tick would race the resume; park the schedule so the
                # only possible fetch is the one resume forces.
                app._next_poll = {
                    group: time.monotonic() + 300.0
                    for group in ("items", "health", "status", "limits")
                }
                await pilot.press("escape")
                await self.wait_for(pilot, lambda: app.screen is queue)
                await self.wait_for(pilot, lambda: len(item_fetches()) == 1)
                self.assertEqual(len(item_fetches()), 1)

    async def test_one_endpoint_failure_survives_another_endpoints_success(self) -> None:
        self._item("Work")
        async with self._running() as (app, pilot):
            await self.wait_for(
                pilot, lambda: app.screen.query_one(DataTable).row_count == 2
            )
            app._fail("limits", CLIError("HTTP 500", status=500))
            app._succeed("items")
            await pilot.pause()
            self.assertIn("HTTP 500", app.error_text)
            self.assertIn("HTTP 500", app.screen.query_one("#health").content.plain)
            app._items_ok_at = time.monotonic() - 11.0
            app._succeed("limits")
            await pilot.pause()
            head = app.screen.query_one("#health").content.plain
            self.assertNotIn("HTTP 500", head)
            self.assertIn("queue stale ", head)

    async def test_two_item_snapshots_keep_the_same_id_order(self) -> None:
        created = [self._item(f"Item {index}") for index in range(6)]
        client = FactoryClient(self.srv.base_url)
        first = [str(row["id"]) for row in client.request("GET", "/api/items")["items"]]
        second = [str(row["id"]) for row in client.request("GET", "/api/items")["items"]]
        self.assertEqual(first, second)
        self.assertEqual(first, [item.id for item in created])

    async def test_evict_confirm_creates_case_and_parks(self) -> None:
        item = self._item("Evict me")
        async with self._running() as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 2)
            await pilot.press("j")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            await pilot.press("e")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            message = app.screen.message
            case_id = resolver.case_id_for(f"operator:{item.id}")
            self.assertIn("Evict me", message)
            self.assertIn(f"case: {case_id} (new)", message)
            self.assertIn("resolver turn ceiling: $5.00 and 4h00m per turn", message)
            await pilot.press("y")
            await self.wait_for(pilot, lambda: app.screen is queue)
            await self.wait_for(
                pilot,
                lambda: [it for it in self.db.list_items() if resolver.is_case(it)],
            )
            parked = self.db.get_item(item.id)
            self.assertIs(parked.status, ItemStatus.PARKED)
            cases = [it for it in self.db.list_items() if resolver.is_case(it)]
            self.assertEqual([case.id for case in cases], [case_id])
            self.assertEqual(resolver.case_spec(cases[0])["key"], f"operator:{item.id}")
            self.assertEqual(
                parked.spec["resolver_evict"]["case_item_id"], case_id
            )
            events = self._events("resolver.evicted")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["case_item_id"], case_id)
            self.assertIn(case_id, queue.note)

    async def test_evict_cancel_changes_nothing(self) -> None:
        item = self._item("Keep me")
        async with self._running() as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 2)
            await pilot.press("j")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            before = self.db.get_item(item.id)
            before_items = [it.to_dict() for it in self.db.list_items()]
            before_events = [
                event.to_dict() for event in self.db.list_recent_events(limit=1000)
            ]
            await pilot.press("e")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            await pilot.press("n")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            await pilot.pause(0.3)
            self.assertEqual(self.db.get_item(item.id), before)
            self.assertEqual(
                [it.to_dict() for it in self.db.list_items()], before_items
            )
            self.assertEqual(
                [event.to_dict() for event in self.db.list_recent_events(limit=1000)],
                before_events,
            )

    async def test_evict_refuses_running_item(self) -> None:
        item = self._running_item("Running now")
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PRE_PRODUCTION,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_id="run-tui-evict",
            actor="test",
        )
        async with self._running() as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 2)
            await pilot.press("j")
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: isinstance(app.screen, DetailScreen))
            await pilot.press("e")
            await self.wait_for(pilot, lambda: app.screen is queue and queue.note)
            self.assertEqual(self.db.get_item(item.id).status, ItemStatus.RUNNING)
            self.assertEqual(
                [it for it in self.db.list_items() if resolver.is_case(it)], []
            )
            self.assertIn("run-tui-evict", queue.note)

    async def test_queue_evict_confirm_creates_case_and_parks(self) -> None:
        item = self._item("Evict from the queue")
        async with self._running() as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 2)
            await pilot.press("j")
            await pilot.press("e")
            await self.wait_for(pilot, lambda: isinstance(app.screen, ConfirmScreen))
            message = app.screen.message
            case_id = resolver.case_id_for(f"operator:{item.id}")
            self.assertIn("Evict from the queue", message)
            self.assertIn(f"case: {case_id} (new)", message)
            await pilot.press("y")
            await self.wait_for(pilot, lambda: app.screen is queue)
            await self.wait_for(
                pilot,
                lambda: [it for it in self.db.list_items() if resolver.is_case(it)],
            )
            self.assertIs(self.db.get_item(item.id).status, ItemStatus.PARKED)
            self.assertIn(case_id, queue.note)

    async def test_queue_evict_on_empty_queue_is_noop(self) -> None:
        async with self._running() as (app, pilot):
            queue = app.screen
            await self.wait_for(pilot, lambda: queue.query_one(DataTable).row_count == 0)
            await pilot.press("e")
            await pilot.pause(0.3)
            self.assertIs(app.screen, queue)
            self.assertEqual(queue.note, "")
            self.assertEqual(self.db.list_items(), [])


@unittest.skipUnless(HAVE_TEXTUAL, "install autofactory[tui]")
class ScreenPreComposeTests(unittest.TestCase):
    """A snapshot callback can land while a screen is on the stack but before its
    compose has run. The render methods must be no-ops then, not raise NoMatches;
    on_mount renders the same state once the children exist."""

    def test_the_queue_screen_renders_nothing_before_compose(self) -> None:
        from autofactory.tui import QueueScreen

        screen = QueueScreen()
        with mock.patch.object(QueueScreen, "is_attached", new=True):
            screen.render_queue()
            screen.refresh_chrome()

    def test_the_limits_screen_renders_nothing_before_compose(self) -> None:
        from autofactory.tui import LimitsScreen

        screen = LimitsScreen({"file_limits": {}})
        screen.render_rows()


class TuiCliTests(unittest.TestCase):
    def test_missing_extra_exits_two_with_both_commands(self) -> None:
        result = subprocess.run(
            [sys.executable, "-S", "-B", "-m", "autofactory.cli", "tui"],
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("uv sync --extra web --extra tui", result.stderr)
        self.assertIn(
            "uv run --extra web --extra tui bin/autofactory tui",
            result.stderr,
        )
        self.assertNotIn("uv sync --extra tui", result.stderr)
        self.assertNotIn("interactive terminal", result.stderr)


@unittest.skipUnless(HAVE_TEXTUAL, "install autofactory[tui]")
class TuiTtyTests(unittest.TestCase):
    def test_piped_stdio_exits_two_without_hanging(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "-m", "autofactory.cli", "tui"],
            cwd=str(PROJECT_ROOT),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("needs an interactive terminal", result.stderr)



class TuiLauncherTests(unittest.TestCase):
    """`bin/autofactory-tui`: executable, POSIX shebang, passthrough, fast path."""

    SCRIPT = PROJECT_ROOT / "bin" / "autofactory-tui"

    def _run(self, argv, probe_rc, tui_rc=0):
        """Run the launcher against stubbed python3/uv; return (result, argv lines)."""
        root = Path(tempfile.mkdtemp())
        stub = root / "bin"
        stub.mkdir()
        log = root / "argv.log"
        (stub / "python3").write_text(
            "#!/bin/sh\n"
            f"printf 'python3 %s\\n' \"$*\" >> '{log}'\n"
            'case " $* " in\n'
            f'  *" -c "*) exit {probe_rc} ;;\n'
            f'  *" -m autofactory.cli "*) exit {tui_rc} ;;\n'
            "esac\n"
            "exit 0\n"
        )
        (stub / "uv").write_text(
            "#!/bin/sh\n"
            f"printf 'uv %s\\n' \"$*\" >> '{log}'\n"
            "exit 0\n"
        )
        for name in ("python3", "uv"):
            (stub / name).chmod(0o755)
        env = dict(os.environ, PATH=f"{stub}{os.pathsep}{os.environ['PATH']}")
        result = subprocess.run(
            [str(self.SCRIPT), *argv], cwd=str(root), env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=30, check=False,
        )
        lines = log.read_text().splitlines() if log.exists() else []
        return result, lines

    def test_script_is_executable_with_a_posix_shebang(self) -> None:
        self.assertTrue(os.access(self.SCRIPT, os.X_OK), "not executable")
        self.assertEqual(self.SCRIPT.read_text().splitlines()[0], "#!/bin/sh")

    def test_fallback_execs_uv_with_every_passthrough_arg(self) -> None:
        args = ["--url", "http://127.0.0.1:9999", "--help"]
        result, lines = self._run(args, probe_rc=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(lines and lines[-1].startswith("uv run --project "), lines)
        last = lines[-1]
        self.assertIn("--extra web --extra tui", last)
        self.assertIn(f"{PROJECT_ROOT}/bin/autofactory tui", last)
        self.assertTrue(last.endswith(" ".join(args)), last)

    def test_import_probe_fast_path_is_preferred_when_it_succeeds(self) -> None:
        result, lines = self._run(["--help"], probe_rc=0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(lines), 2, lines)  # probe, then the exec'd interpreter
        self.assertIn("python3 -B -c import textual; import autofactory", lines[0])
        self.assertEqual(lines[1], "python3 -B -m autofactory.cli tui --help")
        self.assertFalse(any(line.startswith("uv ") for line in lines), lines)

    def test_fast_path_failure_names_the_uv_fallback_once(self) -> None:
        result, lines = self._run(["--help"], probe_rc=0, tui_rc=1)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("retry with: uv run --project ", result.stderr)
        self.assertIn("--extra web --extra tui", result.stderr)
        self.assertEqual(result.stderr.count("retry with:"), 1, result.stderr)
        self.assertFalse(any(line.startswith("uv ") for line in lines), lines)


if __name__ == "__main__":
    unittest.main()
