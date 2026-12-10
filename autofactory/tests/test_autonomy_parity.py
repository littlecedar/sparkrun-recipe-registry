"""One autonomy view model, three surfaces: web board, TUI row model, CLI JSON.

The fixture is one DB plus one ``gate-autonomy.json``. Every surface must show
the same key set, effective values, labels and live holding counts; the negative
control flips one class through the CLI and proves all three move together.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import unittest

from autofactory.api import FactoryAPI
from autofactory.autonomy import AutonomyStore
from autofactory.cli import main as cli_main
from autofactory.db import FactoryDB
from autofactory.models import GateType, ItemKind, ItemStatus, Stage
from autofactory.scheduler import FactoryScheduler
from tests.support import FactoryTestServer

HAVE_DJANGO = importlib.util.find_spec("django") is not None
try:
    import textual  # noqa: F401

    HAVE_TEXTUAL = True
except ImportError:  # the tui extra is optional
    HAVE_TEXTUAL = False

if HAVE_TEXTUAL:
    from textual.widgets import DataTable

    from autofactory.tui import AutonomyScreen, FactoryTui


def _plain(cell: object) -> str:
    return getattr(cell, "plain", str(cell))


@unittest.skipUnless(
    HAVE_DJANGO and HAVE_TEXTUAL, "install autofactory[web,tui]"
)
class AutonomyParityTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        from tests.test_webdjango import _ensure_django

        _ensure_django()

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.path = self.root / "gate-autonomy.json"
        # One file to prove the effective values come from the loader, not a default.
        self.path.write_text(
            json.dumps(
                {
                    "auto_approve": {"failure_triage": False},
                    "decision_classes": {"container_build": False},
                }
            ),
            encoding="utf-8",
        )
        self.store = AutonomyStore(self.path)
        self.scheduler = FactoryScheduler(
            self.db, autonomy_store=self.store
        )
        self.api = FactoryAPI(self.db, scheduler=self.scheduler)
        self.srv = FactoryTestServer(self.api).start(background=True)

        # A gated class with holdings: two license decisions waiting.
        for title in ("Licensed arm A", "Licensed arm B"):
            item = self.db.create_item(
                kind=ItemKind.MODEL, title=title, stage=Stage.FIT_ASSESSMENT
            )
            self.db.open_gate(
                item.id,
                GateType.LICENSE_UNLOCK,
                f"accept terms for {title}",
                details={"question": "Accept the license?"},
            )
        # The non-executable class, holding one card a person must read.
        ambiguous = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Ambiguous card",
            stage=Stage.INCLUSION_ASSESSMENT,
        )
        self.db.open_gate(
            ambiguous.id, GateType.SHIP_OR_RETIRE, "no recommendation yet"
        )
        # A gate on the failure_triage master proves the file's type switch is live.
        triage = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Retry me",
            stage=Stage.AUTHORING,
            status=ItemStatus.AWAITING_APPROVAL,
            track="support",
        )
        self.db.open_gate(
            triage.id,
            GateType.FAILURE_TRIAGE,
            "retry the stage",
            details={"boundary": "failure", "on_approval": "retry the stage"},
            pause_item=False,
        )

        from autofactory.webdjango import services

        services.configure(self.api)
        self.addCleanup(services.reset)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    # ---- surfaces ----
    def _cli_overview(self) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.srv.base_url, "--json", "autonomy"])
        self.assertEqual(rc, 0)
        return json.loads(buf.getvalue())

    def _web_rows(self) -> dict[str, dict]:
        from autofactory.webdjango import views as board_views

        panel = board_views._autonomy_panel()
        self.assertTrue(panel["available"])
        rows = list(panel.get("rows") or [])
        for group in panel.get("class_groups") or []:
            rows.extend(group["rows"])
        return {row["key"]: row for row in rows}

    def _rendered_web_keys(self) -> set[str]:
        from django.test import Client, override_settings

        with override_settings(ALLOWED_HOSTS=["testserver"]):
            body = Client().get("/board/gates/").content.decode("utf-8")
        return set(re.findall(r'data-autonomy-key="([a-z_]+:[a-z_]+)"', body))

    async def _wait(self, pilot, predicate, timeout: float = 8.0) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            await pilot.pause(0.05)
            try:
                if predicate():
                    return
            except Exception:  # noqa: BLE001 - the widget tree settles asynchronously
                continue
        self.fail("condition not met before the timeout")

    @contextlib.asynccontextmanager
    async def _tui(self):
        from textual.widgets import DataTable as TuiTable

        app = FactoryTui(self.srv.base_url)
        async with app.run_test(size=(140, 45)) as pilot:
            await pilot.pause(0.2)
            await pilot.press("a")
            await self._wait(
                pilot,
                lambda: isinstance(app.screen, AutonomyScreen)
                and bool(app.screen.rows),
            )
            yield app, pilot, app.screen.query_one("#autonomy-table", TuiTable)

    async def _tui_snapshot(self) -> tuple[dict[str, dict], dict[str, list[str]]]:
        async with self._tui() as (app, _pilot, table):
            screen = app.screen
            rows = {row["key"]: row for row in screen.rows if row is not None}
            cells = {
                row["key"]: [_plain(cell) for cell in table.get_row_at(index)]
                for index, row in enumerate(screen.rows)
                if row is not None
            }
            return rows, cells

    def _assert_parity(
        self, cli: dict[str, dict], web: dict[str, dict], tui: dict[str, dict]
    ) -> None:
        self.assertEqual(set(cli), set(web))
        self.assertEqual(set(web), set(tui))
        for key in (
            "gate_type:post_fit",
            "gate_type:license_unlock",
            "gate_type:ship_or_retire",
            "gate_type:asset_acquisition",
            "gate_type:failure_triage",
            "switch:pr_merge",
            "class:licence",
            "class:ambiguity",
        ):
            self.assertIn(key, cli)
        for key in cli:
            for field in (
                "kind",
                "label",
                "on",
                "executable",
                "held_count",
                "held_titles",
            ):
                self.assertEqual(cli[key][field], web[key][field], f"{key}.{field}")
                self.assertEqual(web[key][field], tui[key][field], f"{key}.{field}")

    # ---- the test that matters ----
    async def test_three_surfaces_read_one_view_model(self) -> None:
        cli = {row["key"]: row for row in self._cli_overview()["rows"]}
        web = self._web_rows()
        tui, cells = await self._tui_snapshot()
        self._assert_parity(cli, web, tui)

        # The template renders every row key, not just the classes.
        self.assertTrue(set(web) <= self._rendered_web_keys())

        # One gated class with holdings and one non-executable class, as rendered.
        licence = cli["class:licence"]
        self.assertEqual(licence["label"], "License")
        self.assertFalse(licence["on"])
        self.assertTrue(licence["executable"])
        self.assertEqual(licence["held_count"], 2)
        self.assertEqual(licence["held_titles"], ["Licensed arm A", "Licensed arm B"])
        ambiguous = cli["class:ambiguity"]
        self.assertEqual(ambiguous["label"], "Not auto-approvable")
        self.assertFalse(ambiguous["executable"])
        self.assertEqual(ambiguous["held_count"], 1)
        self.assertEqual(ambiguous["held_titles"], ["Ambiguous card"])
        # The file's own override, not the default, is what every surface reads.
        self.assertFalse(cli["class:container_build"]["on"])
        self.assertFalse(cli["gate_type:failure_triage"]["on"])

        # The TUI actually draws the holdings column from the row model.
        self.assertEqual(cells["class:licence"][4], "2")
        self.assertIn("License", cells["class:licence"][0])
        self.assertEqual(cells["class:licence"][3], "off")

    async def test_negative_control_flipping_one_key_moves_all_three(self) -> None:
        before_cli = {row["key"]: row for row in self._cli_overview()["rows"]}
        self.assertFalse(before_cli["class:licence"]["on"])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                [
                    "--url",
                    self.srv.base_url,
                    "--json",
                    "autonomy",
                    "set",
                    "class:licence",
                    "on",
                ]
            )
        self.assertEqual(rc, 0)
        flipped = json.loads(buf.getvalue())
        self.assertTrue(
            next(row for row in flipped["rows"] if row["key"] == "class:licence")["on"]
        )

        cli = {row["key"]: row for row in self._cli_overview()["rows"]}
        web = self._web_rows()
        tui, _cells = await self._tui_snapshot()
        self._assert_parity(cli, web, tui)
        for surface, rows in (("cli", cli), ("web", web), ("tui", tui)):
            self.assertTrue(rows["class:licence"]["on"], surface)
            self.assertEqual(rows["class:licence"]["held_count"], 2, surface)
        stored = json.loads(self.path.read_text())
        self.assertTrue(stored["decision_classes"]["licence"])

    async def test_non_executable_and_unknown_keys_are_refused(self) -> None:
        for key in ("class:ambiguity", "class:not_a_class"):
            with self.subTest(key=key):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(
                    io.StringIO()
                ):
                    rc = cli_main(
                        [
                            "--url",
                            self.srv.base_url,
                            "--json",
                            "autonomy",
                            "set",
                            key,
                            "on",
                        ]
                    )
                self.assertEqual(rc, 1)
                self.assertIn("error:", stderr.getvalue())
        stored = json.loads(self.path.read_text())
        self.assertNotIn("ambiguity", stored.get("decision_classes", {}))

    async def test_plain_text_cli_shows_labels_and_holdings(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.srv.base_url, "autonomy"])
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        for needle in (
            "class:licence",
            "License",
            "2 held",
            "Licensed arm A",
            "class:ambiguity",
            "Not auto-approvable",
            "not executable",
            "gate_type:post_fit",
            "switch:pr_merge",
        ):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
