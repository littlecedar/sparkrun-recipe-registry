"""One budget report, three surfaces: identical rows, labels and sources.

The web page, the terminal screen and the CLI printer all render
``budgetpage.rows`` over one ``BudgetStore.report()``. This module renders the
same fixture report through all three and asserts the ``(label, stored,
effective, source)`` tuples match, so the surfaces cannot drift apart.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import tempfile
import unittest

from autofactory import budgetpage, waits
from autofactory.budgets import BudgetStore, BudgetsError
from autofactory.cli import _print_budgets
from autofactory.db import FactoryDB

HAVE_DJANGO = importlib.util.find_spec("django") is not None
HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None
EMPTY = "—"
WEB_ROW = re.compile(
    r'data-field="[^"]*" data-label="(?P<label>[^"]*)" '
    r'data-value="(?P<value>[^"]*)" data-effective="(?P<effective>[^"]*)" '
    r'data-source="(?P<source>[^"]*)"'
)
CLI_ROW = re.compile(
    r"^  (?P<label>.+?)  stored (?P<value>\S+)  "
    r"effective (?P<effective>\S+)  from (?P<source>\S+)$"
)


def _tuple(value: str, effective: str, source: str, label: str) -> tuple[str, str, str, str]:
    return (
        label,
        "" if value == EMPTY else value,
        "" if effective == EMPTY else effective,
        "" if source == EMPTY else source,
    )


def _fixture(tmp: Path) -> dict:
    """A report with a factory row, a stream override and a step override."""
    store = BudgetStore(tmp / "budget.json")
    store.update(
        {
            "total_usd": 25.0,
            "levels": {
                "factory": {"allowed_h": 10.0, "allowed_usd": 4.0},
                "stream": {"support": {"allowed_h": 5.0, "allowed_usd": 2.0}},
                "step": {"authoring": {"max_cost_usd": 1.5, "max_time_s": 1200}},
            },
        },
        actor="test",
    )
    return store.report()


def _web_rows(tmp: Path) -> list[tuple[str, str, str, str]]:
    from django.test import Client, override_settings

    from autofactory.api import FactoryAPI
    from autofactory.webdjango import services

    db = FactoryDB(tmp / "factory.db")
    db.initialize()
    api = FactoryAPI(db, budget_store=BudgetStore(tmp / "budget.json"))
    old = os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
    services.configure(api)
    try:
        with override_settings(ALLOWED_HOSTS=["testserver"]):
            page = Client().get("/board/budget/").content.decode("utf-8")
    finally:
        services.reset()
        if old is not None:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = old
        db.close()
    return [
        _tuple(match["value"], match["effective"], match["source"], match["label"])
        for match in WEB_ROW.finditer(page)
    ]


def _cli_rows(report: dict) -> list[tuple[str, str, str, str]]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        _print_budgets(report)
    rows = []
    for line in out.getvalue().splitlines():
        match = CLI_ROW.match(line)
        if match:
            rows.append(
                _tuple(
                    match["value"],
                    match["effective"],
                    match["source"],
                    match["label"],
                )
            )
    return rows


@unittest.skipUnless(HAVE_TEXTUAL, "install autofactory[tui]")
class TuiBudgetRowsTest(unittest.IsolatedAsyncioTestCase):
    async def test_the_tui_screen_draws_the_same_rows(self) -> None:
        from textual.app import App

        from autofactory.tui import BudgetsScreen

        with tempfile.TemporaryDirectory() as tmp:
            report = _fixture(Path(tmp))

        class _Host(App[None]):
            def compose(self):
                return iter(())

        app = _Host()
        async with app.run_test(size=(120, 40)) as pilot:
            app.push_screen(BudgetsScreen(report))
            await pilot.pause(0.2)
            screen = app.screen
            table = screen.query_one("DataTable")
            rows = []
            for index in range(table.row_count):
                cells = [
                    getattr(cell, "plain", str(cell))
                    for cell in table.get_row_at(index)
                ]
                if not cells[3]:
                    continue  # a section header row
                rows.append(_tuple(cells[1], cells[2], cells[3], cells[0]))
        self.assertTrue(rows)
        self.assertEqual(rows, _cli_rows(report))


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class BudgetSurfaceDriftTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.test_webdjango import _ensure_django

        _ensure_django()

    def test_zero_stage_cap_renders_disabled_with_provenance(self) -> None:
        from autofactory import budgetpage

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            store = BudgetStore(path)
            store.update(
                {"caps": {"stages": {"performance_assessment": 0}}}, actor="tui"
            )
            report = store.report()
        rows = [
            row
            for section in budgetpage.rows(report)
            for row in section["rows"]
            if row["effective"] == "disabled"
        ]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["value"], "0")
        self.assertIn("Performance", row["label"])
        self.assertTrue(row["source"].startswith("budget:tui@"))
        self.assertIn("Disabled", row["note"])

    def test_one_report_renders_identically_on_all_three_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = _fixture(Path(tmp))
            cli = _cli_rows(report)
            self.assertIn(("Card allowance (hours)", "10.0", "10.0", "factory"), cli)
            self.assertIn(
                ("Technical support stream (hours)", "5.0", "5.0", "stream:support"),
                cli,
            )
            self.assertIn(("Production stream (hours)", "", "10.0", "factory"), cli)
            self.assertIn(
                ("Authoring — money per turn (USD)", "1.5", "1.5", "step:authoring"),
                cli,
            )
            web = _web_rows(Path(tmp))
        self.assertEqual(web, cli)


class WaitBudgetRowsTests(unittest.TestCase):
    def test_waits_rows_round_trip_and_validate_unknown_or_non_numeric(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BudgetStore(Path(tmp) / "budget.json")
            store.update(
                {
                    "waits": {
                        "durations": {
                            "owner_question": 3600,
                            "parked": 100 * 3600,
                        }
                    }
                },
                actor="operator",
            )
            report = store.report()
            rows = {
                row["field"]: row
                for section in budgetpage.rows(report)
                for row in section["rows"]
            }
            self.assertIn("waits.durations.owner_question", rows)
            self.assertEqual(rows["waits.durations.owner_question"]["effective"], "3600.0")
            self.assertEqual(rows["waits.durations.owner_question"]["source"], "override")
            self.assertEqual(
                rows["waits.durations.parked"]["effective"], str(float(100 * 3600))
            )
            fields = {field: row["value"] for field, row in rows.items()}
            parsed = budgetpage.document(fields)
            self.assertEqual(parsed["waits"]["durations"]["owner_question"], 3600.0)
            self.assertEqual(
                parsed["waits"]["durations"]["parked"], float(100 * 3600)
            )
            store.update(parsed, actor="operator")
            self.assertEqual(store.wait_durations()["parked"], 100 * 3600)

            with self.assertRaises(ValueError):
                budgetpage.document({"waits.durations.unknown_state": "10"})
            with self.assertRaises(ValueError):
                budgetpage.document({"waits.durations.owner_question": "soon"})
            with self.assertRaises(BudgetsError):
                store.update(
                    {"waits": {"durations": {"unknown_state": 10}}},
                    actor="operator",
                )
            with self.assertRaises(BudgetsError):
                store.update(
                    {"waits": {"durations": {"owner_question": "soon"}}},
                    actor="operator",
                )
            self.assertEqual(
                set(store.report()["document"]["waits"]["durations"]),
                set(waits.DEFAULT_DURATIONS),
            )

            from autofactory.api import FactoryAPI

            db = FactoryDB(":memory:")
            db.initialize()
            try:
                api = FactoryAPI(db, budget_store=store)
                response = api.handle(
                    "PUT",
                    "/api/budget",
                    {
                        "waits": {"durations": {"owner_question": 80 * 3600}},
                        "actor": "operator",
                    },
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    store.wait_durations()["owner_question"], 80 * 3600
                )
                audits = [
                    event
                    for event in db.list_recent_events(
                        event_type="budget.updated", limit=20
                    )
                    if event.event_type == "budget.updated"
                ]
                self.assertEqual(len(audits), 1)
                self.assertIn(
                    "owner_question",
                    audits[0].payload["after"]["waits"]["explicit"],
                )
                rejected = api.handle(
                    "PUT",
                    "/api/budget",
                    {
                        "waits": {"durations": {"owner_question": "soon"}},
                        "actor": "operator",
                    },
                )
                self.assertEqual(rejected.status, 400)
                self.assertEqual(
                    store.wait_durations()["owner_question"], 80 * 3600
                )
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
