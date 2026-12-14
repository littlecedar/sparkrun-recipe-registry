"""Intake policy: promotion order, budget caps, dedupe, refusals and the negative control."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from autofactory.db import FactoryDB
from autofactory.intake import (
    INTAKE_ACTOR,
    PROMOTION_EVENT,
    IntakePolicy,
    run_intake,
)
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.scheduler import FactoryScheduler


class IntakeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.db = FactoryDB(root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def policy(self, **changes) -> IntakePolicy:
        settings = {"enabled": True, "min_age_s": 0.0}
        settings.update(changes)
        return IntakePolicy(**settings)

    def candidate(self, title: str, **kwargs):
        options = {
            "kind": ItemKind.MODEL,
            "title": title,
            "track": Track.DISCOVERY,
            "stage": Stage.INTAKE_NEW,
            "status": ItemStatus.QUEUED,
            "source": "discovery",
        }
        options.update(kwargs)
        return self.db.create_item(**options)

    def run_pass(self, policy: IntakePolicy, **kwargs):
        return run_intake(self.db, policy, repo_dir=self.repo, **kwargs)


class PromotionTests(IntakeTestCase):
    def test_promotes_in_priority_tier_then_creation_order(self) -> None:
        late = self.candidate("late low tier", model_repo="org/late", priority_tier=10)
        first = self.candidate("first high tier", model_repo="org/first", priority_tier=1)
        second = self.candidate("second high tier", model_repo="org/second", priority_tier=1)

        report = self.run_pass(self.policy(per_tick=3))

        self.assertEqual(report.promoted, [first.id, second.id, late.id])
        self.assertEqual(self.db.get_item(first.id).stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(self.db.get_item(first.id).status, ItemStatus.QUEUED)

    def test_promotion_records_spec_intake_with_actor_and_reason(self) -> None:
        item = self.candidate("recorded", model_repo="org/recorded")

        self.run_pass(self.policy(per_tick=1))

        stored = self.db.get_item(item.id)
        intake = stored.spec["intake"]
        self.assertEqual(intake["decision"], "promoted")
        self.assertEqual(intake["actor"], INTAKE_ACTOR)
        self.assertEqual(intake["target_stage"], Stage.FIT_ASSESSMENT.value)
        self.assertEqual(intake["promoted_from"], Stage.INTAKE_NEW.value)
        self.assertTrue(intake["promoted_at"])
        self.assertEqual(intake["history"][-1]["decision"], "promoted")
        events = self.db.list_recent_events(event_type=PROMOTION_EVENT)
        self.assertEqual([event.entity_id for event in events], [item.id])

    def test_promoted_item_reaches_dispatch_and_its_stage_run_is_created(self) -> None:
        item = self.candidate("dispatched", model_repo="org/dispatched")
        seen: list[str] = []

        def handler(running):
            seen.append(running.id)
            self.db.create_stage_run(
                item_id=running.id, stage=running.stage, attempt=1, runner_kind="omp"
            )

        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: handler},
            dispatch_slots_fn=lambda: 4,
            intake=self.policy(per_tick=1),
            intake_repo_dir=self.repo,
        )
        report = scheduler.tick(max_dispatches=2)

        self.assertEqual(report.intake["promoted"], [item.id])
        self.assertEqual(seen, [item.id])
        self.assertEqual(report.dispatched, (item.id,))
        self.assertEqual(self.db.get_item(item.id).stage, Stage.FIT_ASSESSMENT)
        runs = self.db.list_stage_runs(item_id=item.id)
        self.assertEqual([run.stage for run in runs], [Stage.FIT_ASSESSMENT])
        self.assertEqual(report.intake["promoted_today"], 1)


class BudgetCapTests(IntakeTestCase):
    def test_per_tick_cap_holds_the_rest_of_the_queue(self) -> None:
        items = [self.candidate(f"c{i}", model_repo=f"org/c{i}") for i in range(4)]

        report = self.run_pass(self.policy(per_tick=2, per_day=20))

        self.assertEqual(len(report.promoted), 2)
        self.assertEqual(
            report.refused, {items[2].id: "per_tick", items[3].id: "per_tick"}
        )
        self.assertEqual(self.db.get_item(items[2].id).stage, Stage.INTAKE_NEW)

    def test_per_day_cap_spans_ticks(self) -> None:
        items = [self.candidate(f"d{i}", model_repo=f"org/d{i}") for i in range(5)]
        policy = self.policy(per_tick=2, per_day=3)

        first = self.run_pass(policy)
        second = self.run_pass(policy)
        third = self.run_pass(policy)

        self.assertEqual(first.promoted, [items[0].id, items[1].id])
        self.assertEqual(second.promoted, [items[2].id])
        self.assertEqual(third.promoted, [])
        self.assertIn("daily_cap", third.counts)
        self.assertIn(third.refused[items[3].id], {"daily_cap"})
        self.assertEqual(
            self.db.get_item(items[3].id).spec["intake"]["reason"], "daily_cap"
        )

    def test_max_in_flight_bounds_open_promoted_items(self) -> None:
        items = [self.candidate(f"f{i}", model_repo=f"org/f{i}") for i in range(3)]

        report = self.run_pass(self.policy(per_tick=5, per_day=10, max_in_flight=1))

        self.assertEqual(report.promoted, [items[0].id])
        self.assertEqual(report.in_flight, 1)
        self.assertEqual(report.refused[items[1].id], "in_flight_cap")
        self.assertEqual(report.refused[items[2].id], "in_flight_cap")

    def test_identical_refusal_is_not_rewritten(self) -> None:
        items = [self.candidate(f"r{i}", model_repo=f"org/r{i}") for i in range(3)]
        policy = self.policy(per_tick=1, per_day=1)

        self.run_pass(policy)
        versions = {item.id: self.db.get_item(item.id).version for item in items[1:]}
        second = self.run_pass(policy)

        self.assertEqual(second.promoted, [])
        self.assertEqual(
            {item.id: self.db.get_item(item.id).version for item in items[1:]}, versions
        )


class DedupeTests(IntakeTestCase):
    def test_duplicate_subjects_promote_only_the_highest_ranked(self) -> None:
        first = self.candidate("first", model_repo="Org/Dup")
        second = self.candidate("second", model_repo="org/dup")

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [first.id])
        self.assertEqual(report.refused[second.id], f"duplicate:{first.id}")
        self.assertEqual(self.db.get_item(second.id).stage, Stage.INTAKE_NEW)

    def test_live_item_outside_discovery_owns_the_subject(self) -> None:
        owner = self.db.create_item(
            kind=ItemKind.MODEL,
            title="already moving",
            model_repo="org/taken",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        dupe = self.candidate("late candidate", model_repo="org/taken")

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [])
        self.assertEqual(report.refused[dupe.id], f"duplicate:{owner.id}")


class RefusalTests(IntakeTestCase):
    def test_kinds_filter_leaves_other_kinds_in_place(self) -> None:
        model = self.candidate("a model", model_repo="org/model")
        runtime = self.candidate("a runtime", kind=ItemKind.RUNTIME)

        report = self.run_pass(self.policy(per_tick=5, kinds=("runtime",)))

        self.assertEqual(report.promoted, [runtime.id])
        self.assertEqual(report.refused[model.id], "kind_not_selected")

    def test_repin_cards_are_refused_by_source(self) -> None:
        missing = self.candidate(
            "repin missing", kind=ItemKind.REPIN, recipe_path="recipes/x/gone.yaml"
        )
        present = self.candidate(
            "repin present", kind=ItemKind.REPIN, recipe_path="recipes/x/live.yaml"
        )
        (self.repo / "recipes" / "x").mkdir(parents=True)
        (self.repo / "recipes" / "x" / "live.yaml").write_text("recipe: {}\n", encoding="utf-8")

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [])
        self.assertEqual(report.refused[missing.id], "source_not_selected")
        self.assertEqual(report.refused[present.id], "source_not_selected")

    def test_node_capacity_refuses_a_shape_the_fleet_cannot_hold(self) -> None:
        too_big = self.candidate("six nodes", model_repo="org/big", node_cost=6)
        fits = self.candidate("four nodes", model_repo="org/fits", node_cost=4)

        report = self.run_pass(self.policy(per_tick=5), usable_nodes=5)

        self.assertEqual(report.promoted, [fits.id])
        self.assertEqual(report.refused[too_big.id], "node_capacity")

    def test_budget_stop_and_track_limit_refuse(self) -> None:
        item = self.candidate("budget", model_repo="org/budget")

        stopped = self.run_pass(
            self.policy(per_tick=5), budget={"status": "stop", "scopes": {}}
        )
        spent = self.run_pass(
            self.policy(per_tick=5),
            budget={
                "status": "warn",
                "scopes": {"track:production": {"spent_usd": 2.0, "limit_usd": 1.0}},
            },
        )

        self.assertEqual(stopped.refused[item.id], "spend_stop")
        self.assertEqual(spent.refused[item.id], "spend_limit")

    def test_deploy_pending_support_item_is_held(self) -> None:
        waiting = self.candidate(
            "waiting for deploy",
            model_repo="org/deploy",
            spec={
                "support": {
                    "deploy_required": {
                        "requested_at": "2026-12-10T06:06:21Z",
                        "deploy_head": "abc123",
                    }
                }
            },
        )

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [])
        self.assertEqual(report.refused[waiting.id], "deploy_pending")

    def test_maintenance_cards_never_enter_through_intake(self) -> None:
        repair = self.candidate(
            "merge repair",
            kind=ItemKind.MAINTENANCE,
            spec={"merge_fix": {"pr_number": 7}},
        )
        support_card = self.candidate("support money", kind=ItemKind.MAINTENANCE)

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [])
        # Intake admits only model, runtime and combo discovery proposals, even
        # when the config's kinds names maintenance.
        self.assertEqual(report.refused[repair.id], "source_not_selected")
        self.assertEqual(report.refused[support_card.id], "source_not_selected")

    def test_too_young_waits_for_min_age(self) -> None:
        item = self.candidate("fresh", model_repo="org/fresh")

        refused = self.run_pass(self.policy(min_age_s=3600, per_tick=5))
        promoted = self.run_pass(
            self.policy(min_age_s=3600, per_tick=5), now=time.time() + 3601
        )

        self.assertEqual(refused.refused[item.id], "too_young")
        self.assertEqual(promoted.promoted, [item.id])


class DisabledPolicyTests(IntakeTestCase):
    def _snapshot(self):
        conn = self.db._conn()
        items = [tuple(row) for row in conn.execute("SELECT * FROM items ORDER BY id")]
        events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        runs = conn.execute("SELECT COUNT(*) FROM stage_runs").fetchone()[0]
        return items, events, runs

    def test_disabled_policy_moves_nothing_and_leaves_the_queue_byte_identical(self) -> None:
        self.candidate("one", model_repo="org/one")
        self.candidate("two", model_repo="org/two", node_cost=4)
        before = self._snapshot()

        scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.FIT_ASSESSMENT: lambda item: None},
            dispatch_slots_fn=lambda: 4,
            intake=IntakePolicy(enabled=False),
            intake_repo_dir=self.repo,
        )
        report = scheduler.tick(max_dispatches=4)
        self.assertEqual(report.intake["enabled"], False)
        self.assertEqual(report.intake["promoted"], [])

        self.assertEqual(self._snapshot(), before)

    def test_disabled_policy_is_a_no_op_without_a_tick(self) -> None:
        item = self.candidate("one", model_repo="org/one")

        report = run_intake(self.db, IntakePolicy(enabled=False), repo_dir=self.repo)

        self.assertFalse(report.enabled)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.INTAKE_NEW)
        self.assertNotIn("intake", self.db.get_item(item.id).spec)


if __name__ == "__main__":
    unittest.main()
