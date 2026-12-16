"""The one budget document: seeding, precedence, migration and the row model."""

from __future__ import annotations

import inspect
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from autofactory import budgetpage, budgets
from autofactory.budgets import (
    BudgetStore,
    BudgetsError,
    apply_levels,
    migrate_cards,
    parse_budgets,
    seed_document,
)
from autofactory.config import OMP_STAGE_DEFAULTS, _RESOLVER_KEYS, ResolverConfig
from autofactory.db import FactoryDB
from autofactory.omp_runner import OmpRunner
from autofactory.spend import SPEND_BUDGET_FILE_NAME


def _cfg(**overrides):
    values = {
        "omp": SimpleNamespace(stages={}),
        "watch": SimpleNamespace(
            decisions=SimpleNamespace(
                timeout_s=900, budget_usd=0.25, pass_budget_usd=1.0
            )
        ),
        "resolver": SimpleNamespace(turn_cost_usd=5.0, turn_time_s=14400),
        "budget": SimpleNamespace(item_allowed_h=12.0, item_allowed_usd=3.0),
        "scheduler": SimpleNamespace(pool_capacity=64, max_parallel_runs=4),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class SeedTests(unittest.TestCase):
    def test_seed_reproduces_todays_numbers(self) -> None:
        document = seed_document(_cfg(), None)
        self.assertEqual(
            (document["levels"]["factory"]["allowed_h"], document["levels"]["factory"]["allowed_usd"]),
            (12.0, 3.0),
        )
        for stage, (cost, seconds) in OMP_STAGE_DEFAULTS.items():
            if stage in {"resolver", "resolver_review"}:
                continue  # the [resolver] pair wins over the inert stage keys
            row = document["levels"]["step"][stage]
            self.assertEqual(row["max_cost_usd"], float(cost))
            self.assertEqual(row["max_time_s"], int(seconds))
        # [resolver] wins over the inert [omp.stages.resolver*] keys.
        self.assertEqual(
            document["levels"]["step"]["resolver"],
            {"max_cost_usd": 5.0, "max_time_s": 14400},
        )
        self.assertEqual(
            document["levels"]["step"]["resolver_review"],
            {"max_cost_usd": 5.0, "max_time_s": 14400},
        )
        self.assertEqual(
            document["levels"]["watch"],
            {
                "timeout_s": 900,
                "task_timeout_s": 960,
                "budget_usd": 0.25,
                "pass_budget_usd": 1.0,
            },
        )
        self.assertIsNone(document["total_usd"])

    def test_seed_reads_the_legacy_spend_and_limits_files_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            (state / SPEND_BUDGET_FILE_NAME).write_text(
                json.dumps(
                    {
                        "window": "daily",
                        "total_usd": 40.0,
                        "item_default_budget": {"allowed_h": 7.0, "allowed_usd": 1.5},
                        "limits": {"track:support": 12.0},
                    }
                ),
                encoding="utf-8",
            )
            (state / "scheduler-limits.json").write_text(
                json.dumps({"max_parallel_runs": 9, "tracks": {"support": 3}}),
                encoding="utf-8",
            )
            document = seed_document(_cfg(), state)
            self.assertEqual(document["window"], "daily")
            self.assertEqual(document["total_usd"], 40.0)
            self.assertEqual(document["limits"], {"track:support": 12.0})
            self.assertEqual(
                (document["levels"]["factory"]["allowed_h"], document["levels"]["factory"]["allowed_usd"]),
                (7.0, 1.5),
            )
            self.assertEqual(document["caps"]["max_parallel_runs"], 9)
            self.assertEqual(document["caps"]["tracks"], {"support": 3})

    def test_seeding_is_once_and_a_later_config_edit_moves_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            cfg = _cfg()
            store = BudgetStore(path, cfg=cfg)
            first = store.report()
            self.assertEqual(first["file_error"], None)
            self.assertTrue(path.is_file())
            self.assertEqual(first["document"]["levels"]["step"]["authoring"]["max_cost_usd"], 2.0)

            cfg.omp.stages = {
                "authoring": SimpleNamespace(model="", max_cost_usd=99.0, max_time_s=60)
            }
            cfg.budget.item_allowed_h = 48.0
            again = BudgetStore(path, cfg=cfg).report()
            self.assertEqual(again["document"]["levels"]["step"]["authoring"]["max_cost_usd"], 2.0)
            self.assertEqual(again["document"]["levels"]["factory"]["allowed_h"], 12.0)


class WatchTaskTimeoutTests(unittest.TestCase):
    """The watch row's enforced limit is budget-owned and outlives the pass."""

    def test_the_seed_sets_the_task_timeout_above_the_pass_limit(self) -> None:
        document = seed_document(_cfg(), None)
        watch = document["levels"]["watch"]
        self.assertEqual((watch["timeout_s"], watch["task_timeout_s"]), (900, 960))

    def test_a_task_timeout_below_the_pass_plus_the_margin_is_refused(self) -> None:
        document = seed_document(_cfg(), None)
        levels = {
            **document["levels"],
            "watch": {**document["levels"]["watch"], "task_timeout_s": 930},
        }
        with self.assertRaisesRegex(BudgetsError, "task_timeout_s"):
            parse_budgets({**document, "levels": levels})

    def test_the_document_round_trips_through_the_one_write_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BudgetStore(Path(tmp) / "budget.json", cfg=_cfg())
            fields = {
                row["field"]: row["value"]
                for section in budgetpage.rows(store.report())
                for row in section["rows"]
                if row["field"]
            }
            fields["watch.task_timeout_s"] = "1200"
            store.update(budgetpage.document(fields), actor="test")
            self.assertEqual(store.resolve_watch()["task_timeout_s"]["value"], 1200)
            # A pass limit raised past the stored task timeout is refused.
            fields["watch.task_timeout_s"] = "930"
            with self.assertRaisesRegex(BudgetsError, "task_timeout_s"):
                store.update(budgetpage.document(fields), actor="test")

    def test_the_rows_show_each_scheduled_task_timeout_and_its_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BudgetStore(Path(tmp) / "budget.json", cfg=_cfg())
            report = store.report()
            report["scheduled"] = [
                {"name": "watch", "title": "Headless board watch", "timeout_s": 960},
                {
                    "name": "deploy-check",
                    "title": "Deployed code matches origin/main",
                    "timeout_s": 120,
                },
            ]
            sections = {row["key"]: row for row in budgetpage.rows(report)}
            tasks = {
                row["label"]: row for row in sections["per-task"]["rows"]
            }
            watch = tasks["Headless board watch — task timeout (s)"]
            self.assertEqual(watch["field"], "watch.task_timeout_s")
            self.assertEqual(watch["value"], "960")
            self.assertEqual(watch["effective"], "960")
            self.assertIn("Cost equivalent", watch["note"])
            self.assertIn("0 nodes", watch["note"])
            other = tasks["Deployed code matches origin/main — task timeout (s)"]
            self.assertEqual(other["field"], "")
            self.assertEqual(other["effective"], "120")
            # A report without scheduled rows has no per-task section at all.
            self.assertNotIn(
                "per-task", {row["key"] for row in budgetpage.rows(store.report())}
            )


class RetestBudgetTests(unittest.TestCase):
    def test_the_shipped_row_is_one_and_the_accessor_names_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BudgetStore(Path(tmp) / "budget.json", cfg=_cfg())
            self.assertEqual(
                store.retest_allowance(),
                {"value": 1, "source": "levels.retest.per_item"},
            )
            rows = {
                row["field"]: row
                for section in budgetpage.rows(store.report())
                for row in section["rows"]
            }
            self.assertEqual(rows["retest.per_item"]["effective"], "1")
            store.update(budgetpage.document({"retest.per_item": "2"}), actor="test")
            self.assertEqual(store.retest_allowance()["value"], 2)
            store.update(budgetpage.document({"retest.per_item": "0"}), actor="test")
            self.assertEqual(store.retest_allowance()["value"], 0)
            self.assertEqual(store.document()["levels"]["retest"]["per_item"], 0)

    def test_a_negative_or_non_integer_row_is_refused(self) -> None:
        with self.assertRaises(BudgetsError):
            parse_budgets({"levels": {"retest": {"per_item": -1}}})
        with self.assertRaises(BudgetsError):
            parse_budgets({"levels": {"retest": {"per_item": 1.5}}})
        with self.assertRaises(BudgetsError):
            parse_budgets({"levels": {"retest": {"other": 1}}})


class ParseTests(unittest.TestCase):
    def test_unknown_keys_and_bad_rows_are_refused(self) -> None:
        with self.assertRaises(BudgetsError):
            parse_budgets({"nope": 1})
        with self.assertRaises(BudgetsError):
            parse_budgets({"levels": {"step": {"authoring": {"max_cost_usd": 1.0}}}})
        with self.assertRaises(BudgetsError):
            parse_budgets({"levels": {"stream": {"support": {"allowed_h": 1.0}}}})
        with self.assertRaises(BudgetsError):
            parse_budgets({"levels": {"watch": {"budget_usd": 2.0, "pass_budget_usd": 1.0}}})

    def test_item_default_budget_is_accepted_as_a_factory_alias(self) -> None:
        document = parse_budgets(
            {"item_default_budget": {"allowed_h": 5.0, "allowed_usd": 2.0}}
        )
        self.assertEqual(document["levels"]["factory"]["allowed_h"], 5.0)
        self.assertEqual(document["levels"]["factory"]["allowed_usd"], 2.0)
        self.assertNotIn("item_default_budget", document)


class StoreTests(unittest.TestCase):
    def _store(self, tmp: str) -> BudgetStore:
        return BudgetStore(Path(tmp) / "budget.json", cfg=_cfg())

    def test_precedence_is_card_then_stream_then_factory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            store.update(
                {
                    "levels": {
                        "stream": {
                            "support": {
                                "allowed_h": 6.0,
                                "allowed_usd": 2.0,
                                "turn_usd": 0.5,
                                "turn_time_s": 600,
                            }
                        }
                    }
                }
            )
            card = store.resolve_card("support", None)
            self.assertEqual(card["allowed_h"], {"value": 6.0, "source": "stream:support"})
            self.assertEqual(card["allowed_usd"], {"value": 2.0, "source": "stream:support"})
            explicit = store.resolve_card(
                "support", {"allowed_h": 1.5, "allowed_usd": 0.5, "origin": "card"}
            )
            self.assertEqual(explicit["allowed_h"], {"value": 1.5, "source": "card"})
            inherited = store.resolve_card(
                "support", {"allowed_h": 4.0, "allowed_usd": 1.0, "origin": "stream:support"}
            )
            self.assertEqual(inherited["allowed_h"], {"value": 4.0, "source": "stream:support"})
            self.assertEqual(
                store.resolve_card("production", None)["allowed_h"],
                {"value": 12.0, "source": "factory"},
            )
            # A step with no row falls to its stream's turn pair, then the factory.
            document = store.document()
            del document["levels"]["step"]["backlog"]
            store.write(document)
            self.assertEqual(
                store.resolve_step("backlog")["max_cost_usd"],
                {"value": 0.5, "source": "stream:support"},
            )

    def test_malformed_file_keeps_the_last_good_document_and_refuses_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "budget.json"
            store = BudgetStore(path, cfg=_cfg())
            good = store.document()
            path.write_text("{not json", encoding="utf-8")
            report = store.report()
            self.assertIsNotNone(report["file_error"])
            self.assertEqual(report["document"], good)
            with self.assertRaises(BudgetsError):
                store.update({"total_usd": 10.0})
            self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_writes_bump_revision_and_round_trip_the_row_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            before = store.report()
            fields = {
                row["field"]: row["value"]
                for section in budgetpage.rows(before)
                for row in section["rows"]
            }
            store.update(budgetpage.document(fields), actor="test")
            after = store.report()
            self.assertEqual(after["document"]["revision"], before["document"]["revision"] + 1)
            self.assertEqual(budgetpage.rows(after), budgetpage.rows(before))

            edited = dict(fields)
            edited["total_usd"] = "25.5"
            edited["stream.support.allowed_h"] = "6"
            edited["stream.support.allowed_usd"] = "2"
            edited["step.authoring.max_cost_usd"] = "1.25"
            store.update(budgetpage.document(edited), actor="test")
            rows = {
                row["field"]: row
                for section in budgetpage.rows(store.report())
                for row in section["rows"]
            }
            self.assertEqual(rows["total_usd"]["value"], "25.5")
            self.assertEqual(rows["stream.support.allowed_h"]["value"], "6.0")
            self.assertEqual(rows["stream.support.allowed_h"]["source"], "stream:support")
            self.assertEqual(rows["stream.production.allowed_h"]["source"], "factory")
            self.assertEqual(rows["step.authoring.max_cost_usd"]["effective"], "1.25")

            # Clearing both stream fields drops the pair and inherits again.
            cleared = dict(edited)
            cleared["stream.support.allowed_h"] = ""
            cleared["stream.support.allowed_usd"] = ""
            store.update(budgetpage.document(cleared), actor="test")
            rows = {
                row["field"]: row
                for section in budgetpage.rows(store.report())
                for row in section["rows"]
            }
            self.assertEqual(rows["stream.support.allowed_h"]["value"], "")
            self.assertEqual(rows["stream.support.allowed_h"]["source"], "factory")

    def test_a_failed_push_down_is_audited_and_keeps_the_write(self) -> None:
        audits: list[tuple[str, dict]] = []

        def boom(document: dict) -> None:
            raise RuntimeError("cascade down")

        with tempfile.TemporaryDirectory() as tmp:
            store = BudgetStore(
                Path(tmp) / "budget.json",
                cfg=_cfg(),
                audit=lambda event, payload: audits.append((event, payload)),
                on_write=boom,
            )
            with self.assertLogs("autofactory.budgets", level="ERROR"):
                store.update({"total_usd": 10.0})
            # The operator's edit is valid: it persisted, with a new revision.
            self.assertEqual(store.document()["total_usd"], 10.0)
            self.assertEqual(store.document()["revision"], 1)
            self.assertEqual(audits[-1][0], "budget.pushdown_failed")
            self.assertEqual(audits[-1][1]["revision"], 1)
            self.assertIn("cascade down", audits[-1][1]["error"])

    def test_update_audits_actor_revision_and_changed_caps(self) -> None:
        audits: list[tuple[str, dict]] = []
        with tempfile.TemporaryDirectory() as tmp:
            store = BudgetStore(
                Path(tmp) / "budget.json",
                cfg=_cfg(),
                audit=lambda event, payload: audits.append((event, payload)),
            )
            store.update({"total_usd": 5.0}, actor="tester")
            store.update(
                {"caps": {"stages": {"performance_assessment": 0}}}, actor="tui"
            )
        updates = [payload for event, payload in audits if event == "budget.updated"]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[-1]["actor"], "tui")
        self.assertEqual(updates[-1]["revision"], 2)
        self.assertIn("stages.performance_assessment", updates[-1]["changed_caps"])
        self.assertEqual(updates[0]["changed_caps"], [])

    def test_report_resolves_every_stream_and_step(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = self._store(tmp).report()
            self.assertEqual(set(report["resolved"]["stream"]), {"production", "support"})
            self.assertEqual(set(report["resolved"]["step"]), set(OMP_STAGE_DEFAULTS))
            for row in report["resolved"]["step"].values():
                self.assertEqual(row["max_cost_usd"]["source"], row["max_time_s"]["source"])
                self.assertTrue(row["max_cost_usd"]["source"].startswith("step:"))


class TurnCountSweepTests(unittest.TestCase):
    def test_no_turn_count_key_anywhere(self) -> None:
        self.assertFalse(hasattr(ResolverConfig(), "turn_start"))
        self.assertFalse(hasattr(ResolverConfig(), "turn_growth"))
        self.assertFalse(hasattr(ResolverConfig(), "turn_cap"))
        self.assertEqual(
            {key for key in _RESOLVER_KEYS if key.startswith("turn_")},
            {"turn_cost_usd", "turn_time_s"},
        )
        for spec in OMP_STAGE_DEFAULTS.values():
            self.assertEqual(len(spec), 2)
        self.assertNotIn("max_turns", inspect.signature(OmpRunner.run_stage).parameters)
        from autofactory import resolver

        self.assertFalse(hasattr(resolver, "turn_limits"))
        self.assertFalse(hasattr(resolver, "TURN_ALLOWANCE_START"))


class MigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = BudgetStore(Path(self.tmp.name) / "budget.json", cfg=_cfg())
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.addCleanup(self.db.close)

    def _legacy_card(self, title: str, *, note: str = "", support: bool = False):
        from autofactory.models import ItemKind, Track

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            track=Track.SUPPORT if support else Track.PRODUCTION,
            actor="test",
        )
        if note:
            item = self.db.set_item_budget(
                item.id, allowed_h=9.0, allowed_usd=2.0, actor="operator", note=note
            )
        spec = dict(item.spec)
        budget = dict(spec["budget"])
        budget.pop("origin", None)
        spec["budget"] = budget
        return self.db.update_item(item.id, expected_version=item.version, actor="test", spec=spec)

    def _budget(self, item_id: str) -> dict:
        return dict(self.db.require_item(item_id).spec["budget"])

    def test_copied_in_defaults_inherit_and_operator_edits_pin(self) -> None:
        created = self._legacy_card("Created by the factory")
        backfilled = self._legacy_card("Backfilled", note="budget backfill", support=True)
        edited = self._legacy_card("Operator edit", note="raise for a retry")

        report = migrate_cards(self.db, self.store)
        self.assertEqual(report, {"changed": 2, "pinned": 1, "skipped": 0})
        self.assertEqual(self._budget(created.id)["origin"], "factory")
        self.assertEqual(self._budget(backfilled.id)["origin"], "factory")
        self.assertEqual(self._budget(edited.id)["origin"], "card")

        # A stream change moves the inherited support card only.
        self.store.update(
            {
                "levels": {
                    "stream": {"support": {"allowed_h": 6.0, "allowed_usd": 2.0}}
                }
            }
        )
        moved = apply_levels(self.db, self.store)
        self.assertGreaterEqual(moved["changed"], 1)
        self.assertEqual(
            (self._budget(backfilled.id)["allowed_h"], self._budget(backfilled.id)["allowed_usd"]),
            (6.0, 2.0),
        )
        self.assertEqual(self._budget(backfilled.id)["origin"], "stream:support")
        self.assertEqual(self._budget(created.id)["allowed_h"], 12.0)
        self.assertEqual(
            (self._budget(edited.id)["allowed_h"], self._budget(edited.id)["allowed_usd"]),
            (9.0, 2.0),
        )
        self.assertEqual(self._budget(edited.id)["origin"], "card")

        # A second pass is a no-op, and a second migration changes nothing.
        self.assertEqual(apply_levels(self.db, self.store)["changed"], 0)
        self.assertEqual(
            migrate_cards(self.db, self.store), {"changed": 0, "pinned": 0, "skipped": 3}
        )

    def test_create_item_records_the_origin_the_provider_supplied(self) -> None:
        self.db.item_budget_provider = lambda track: {
            "origin": "stream:support",
            "allowed_h": 6.0,
            "allowed_usd": 2.0,
        }
        from autofactory.models import ItemKind, Track

        item = self.db.create_item(kind=ItemKind.MODEL, title="x", track=Track.SUPPORT)
        self.assertEqual(item.spec["budget"]["origin"], "stream:support")
        self.assertEqual(item.spec["budget"]["allowed_h"], 6.0)

    def test_an_explicit_spec_pair_is_pinned_as_a_card(self) -> None:
        from autofactory.models import ItemKind

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="explicit",
            spec={"budget": {"allowed_h": 2.0, "allowed_usd": 0.5}},
        )
        self.assertEqual(item.spec["budget"]["origin"], "card")


if __name__ == "__main__":
    unittest.main()
