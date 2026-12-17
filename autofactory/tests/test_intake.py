"""Intake policy: promotion order, budget caps, dedupe, refusals and the negative control."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from autofactory.db import FactoryDB
from autofactory.discovery_screen import screen_candidate
from autofactory.intake import (
    INTAKE_ACTOR,
    PROMOTION_EVENT,
    RETIREMENT_EVENT,
    ROUTING_EVENT,
    IntakePolicy,
    decline,
    run_intake,
)
from autofactory.models import ItemKind, ItemStatus, Stage, Track
from autofactory.pipeline.discovery import collect_refused_keys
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

    def test_parked_and_gate_held_promoted_items_do_not_fill_in_flight(self) -> None:
        from autofactory.models import GateType

        promoted = {"intake": {"promoted_at": "2026-12-01T00:00:00Z"}}
        self.db.create_item(
            kind=ItemKind.MODEL,
            title="parked",
            track=Track.PRODUCTION,
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.PARKED,
            spec=promoted,
            actor="test",
        )
        gated = self.db.create_item(
            kind=ItemKind.MODEL,
            title="gate held",
            track=Track.PRODUCTION,
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            spec=promoted,
            actor="test",
        )
        self.db.open_gate(
            gated.id,
            GateType.FAILURE_TRIAGE,
            "technical failure",
            details={"support_class": "technical"},
            pause_item=False,
        )
        candidate = self.candidate("next", model_repo="org/next")
        report = self.run_pass(self.policy(per_tick=1, per_day=12, max_in_flight=1))
        self.assertEqual(report.promoted, [candidate.id])
        self.assertEqual(report.in_flight, 1)

    def test_queue_waits_surface_the_stored_intake_refusal(self) -> None:
        from autofactory import health

        items = [self.candidate(f"w{i}", model_repo=f"org/w{i}") for i in range(2)]
        self.run_pass(self.policy(per_tick=1, per_day=10))
        waits = {wait.item_id: wait for wait in health.queue_waits(self.db)}
        self.assertEqual(waits[items[1].id].reason, "per_tick")
        paused = {wait.item_id: wait for wait in health.queue_waits(self.db, paused=True)}
        self.assertEqual(paused[items[1].id].reason, "per_tick")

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

    def test_a_discovery_card_of_a_kind_with_no_lane_is_retired(self) -> None:
        # A re-pin card waits at intake_repin; one found at intake_new has no
        # holding lane, so the pass closes it with the reason instead of refusing it.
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
        self.assertNotIn(missing.id, report.refused)
        self.assertNotIn(present.id, report.refused)
        self.assertEqual(sorted(report.retired), sorted([missing.id, present.id]))
        for item_id in (missing.id, present.id):
            stored = self.db.get_item(item_id)
            self.assertEqual(stored.stage, Stage.RETIRED)
            self.assertEqual(stored.status, ItemStatus.RETIRED)
            self.assertEqual(stored.spec["intake"]["decision"], "retired")
            self.assertEqual(stored.spec["intake"]["reason"], "kind_not_supported")
            self.assertIn("has no holding lane", stored.spec["intake"]["detail"])
        events = self.db.list_recent_events(event_type=RETIREMENT_EVENT)
        self.assertEqual(sorted(event.entity_id for event in events), sorted([missing.id, present.id]))
        self.assertEqual(events[0].payload["reason"], "kind_not_supported")

    def test_a_maintenance_source_card_moves_to_support_backlog(self) -> None:
        # A non-discovery source can never promote out of intake_new; its work is
        # kept, so the card moves to the support backlog instead of being retired.
        card = self.candidate("quant child", model_repo="org/child", source="maintenance")

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [])
        self.assertEqual(report.routed, [card.id])
        self.assertEqual(report.retired, [])
        self.assertNotIn(card.id, report.refused)
        stored = self.db.get_item(card.id)
        self.assertEqual(stored.track, Track.SUPPORT)
        self.assertEqual(stored.stage, Stage.BACKLOG)
        self.assertEqual(stored.status, ItemStatus.QUEUED)
        self.assertEqual(stored.spec["intake"]["decision"], "routed")
        self.assertEqual(stored.spec["intake"]["reason"], "source_not_selected")
        self.assertEqual(stored.spec["intake"]["target_stage"], Stage.BACKLOG.value)
        events = self.db.list_recent_events(event_type=ROUTING_EVENT)
        self.assertEqual([event.entity_id for event in events], [card.id])
        self.assertEqual(events[0].payload["reason"], "source_not_selected")
        self.assertEqual(events[0].payload["to_stage"], Stage.BACKLOG.value)

    def test_no_maintenance_source_card_is_left_at_intake_new(self) -> None:
        cards = [
            self.candidate(f"quant child {index}", model_repo=f"org/child-{index}",
                           source="maintenance")
            for index in range(3)
        ]

        self.run_pass(self.policy(per_tick=5))

        left = [
            item for item in self.db.list_items()
            if item.stage is Stage.INTAKE_NEW and item.source.value != "discovery"
        ]
        self.assertEqual(left, [])
        for card in cards:
            stored = self.db.get_item(card.id)
            self.assertEqual((stored.track, stored.stage), (Track.SUPPORT, Stage.BACKLOG))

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
        # when the config's kinds names maintenance: the rest retire with the reason.
        self.assertEqual(sorted(report.retired), sorted([repair.id, support_card.id]))
        self.assertNotIn(repair.id, report.refused)
        self.assertNotIn(support_card.id, report.refused)
        for item_id in (repair.id, support_card.id):
            stored = self.db.get_item(item_id)
            self.assertEqual(stored.stage, Stage.RETIRED)
            self.assertEqual(stored.spec["intake"]["reason"], "kind_not_supported")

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


class DeclineTests(IntakeTestCase):
    """The operator decline path retires a hold card and hard-refuses re-offers."""

    def test_operator_decline_retires_and_blocks_reoffering(self) -> None:
        card = self.candidate(
            "Declined candidate",
            model_repo="org/declined",
            spec={
                "source": "discovery",
                "source_urls": ["https://huggingface.co/org/declined"],
            },
        )

        updated = decline(
            self.db,
            card,
            reason="duplicate of an existing arm",
            actor="operator",
        )

        self.assertEqual((updated.stage, updated.status), (Stage.RETIRED, ItemStatus.RETIRED))
        intake = updated.spec["intake"]
        self.assertEqual(intake["decision"], "retired")
        self.assertEqual(intake["reason"], "operator_declined")
        self.assertEqual(intake["detail"], "duplicate of an existing arm")
        self.assertEqual(intake["actor"], "operator")
        rows = self.db.list_discovery_refusals()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["key"], "org/declined")
        self.assertEqual(rows[0]["reason"], "operator_declined")
        self.assertEqual(rows[0]["detail"], "duplicate of an existing arm")
        refused = collect_refused_keys(self.db)
        verdict = screen_candidate(
            {"title": "Declined candidate", "kind": "model", "model_repo": "org/declined"},
            arms=(),
            items=(),
            refused=refused,
        )
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "previously_refused")
        events = [
            e
            for e in self.db.list_events(entity_type="discovery", entity_id=card.id, limit=100)
            if e.event_type == "discovery.operator_declined"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "operator")
        self.assertEqual(events[0].payload["key"], "org/declined")

        # A later identical card is screened out by the intake pass, never promoted.
        again = self.candidate("Declined candidate again", model_repo="org/declined")
        report = self.run_pass(self.policy(per_tick=5))
        self.assertEqual(report.promoted, [])
        self.assertEqual(report.screened_out, [again.id])
        self.assertIsNone(self.db.get_item(again.id))
        self.assertEqual(len(self.db.list_discovery_refusals()), 1)

    def test_operator_decline_requires_a_reason(self) -> None:
        card = self.candidate("Needs reason", model_repo="org/needs-reason")
        with self.assertRaises(ValueError):
            decline(self.db, card, reason="   ", actor="operator")

    def test_decline_rejects_non_discovery_holding_cards(self) -> None:
        card = self.candidate(
            "Maintenance pin hold",
            kind=ItemKind.REPIN,
            stage=Stage.INTAKE_REPIN,
            source="maintenance",
            model_repo="org/maint-pin",
        )
        with self.assertRaises(ValueError):
            decline(self.db, card, reason="not a discovery candidate", actor="operator")
        self.assertEqual(self.db.list_discovery_refusals(), [])
        stored = self.db.get_item(card.id)
        self.assertEqual((stored.stage, stored.status), (Stage.INTAKE_REPIN, ItemStatus.QUEUED))


class StageAndScreeningTests(IntakeTestCase):
    """The pass reads only its own stage, and a screening refusal is terminal."""

    def _write_recipe(self, model: str) -> None:
        path = self.repo / "recipes" / "qwen4" / "live.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"model: {model}\nserved_model_name: {model.lower()}\n", encoding="utf-8"
        )

    def test_only_intake_new_cards_are_read(self) -> None:
        candidate = self.candidate("new candidate", model_repo="org/new")
        pin = self.db.create_item(
            kind=ItemKind.REPIN,
            title="re-pin candidate",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
            source="discovery",
            model_repo="org/pin",
        )

        report = self.run_pass(self.policy(per_tick=5, kinds=("model", "repin")))

        self.assertEqual(report.promoted, [candidate.id])
        self.assertEqual(self.db.get_item(pin.id).stage, Stage.INTAKE_REPIN)

    def test_a_screening_refusal_is_logged_deleted_and_not_reoffered(self) -> None:
        self._write_recipe("Org/Live-4B")
        card = self.candidate("duplicate", model_repo="org/live-4b")

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.screened_out, [card.id])
        self.assertIsNone(self.db.get_item(card.id))
        rows = self.db.list_discovery_refusals()
        self.assertEqual([row["reason"] for row in rows], ["already_published"])
        self.assertEqual(rows[0]["key"], "org/live-4b")
        events = [
            event
            for event in self.db.list_events(entity_type="discovery")
            if event.event_type == "discovery.screened_out"
        ]
        self.assertEqual([event.entity_id for event in events], [card.id])

        # The identical card is refused again (never promoted), and the log keeps
        # one row for the key instead of growing a second.
        again = self.candidate("duplicate again", model_repo="org/live-4b")
        report = self.run_pass(self.policy(per_tick=5))
        self.assertEqual(report.promoted, [])
        self.assertEqual(report.screened_out, [again.id])
        self.assertIsNone(self.db.get_item(again.id))
        self.assertEqual(len(self.db.list_discovery_refusals()), 1)

    def test_an_accepted_supersede_link_lets_the_card_through(self) -> None:
        self._write_recipe("Org/Live-4B")
        card = self.candidate(
            "replacement",
            model_repo="org/live-4b",
            spec={
                "source": "discovery",
                "supersedes": {
                    "recipe_path": "recipes/qwen4/live.yaml",
                    "served_model_name": "org/live-4b",
                    "why": "the nvfp4 arm replaces the bf16 one",
                },
            },
        )

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [card.id])
        self.assertEqual(report.screened_out, [])
        self.assertEqual(self.db.get_item(card.id).stage, Stage.FIT_ASSESSMENT)

    def test_an_accepted_link_lands_a_newer_checkpoint_card(self) -> None:
        path = self.repo / "recipes" / "ds4" / "flash-1017.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "model: deepseek-ai/DeepSeek-V4.1-Flash-1017\n"
            "served_model_name: deepseek-v4.1-flash\n",
            encoding="utf-8",
        )
        card = self.candidate(
            "DeepSeek-V4.1-Flash-1214",
            model_repo="deepseek-ai/DeepSeek-V4.1-Flash-1214",
            spec={
                "source": "discovery",
                "quantization": "mxfp4",
                "why_not_duplicate": "a later official build of the shipped family",
                "quality": {
                    "score": 25,
                    "band": "caution",
                    "signals": [
                        {"code": "claim_without_evidence", "weight": 25, "detail": "x"}
                    ],
                },
                "supersedes": {
                    "recipe_path": "recipes/ds4/flash-1017.yaml",
                    "served_model_name": "deepseek-v4.1-flash",
                    "why": "a later official build of the same family",
                },
            },
        )

        report = self.run_pass(self.policy(per_tick=5))

        self.assertEqual(report.promoted, [card.id])
        self.assertEqual(report.screened_out, [])
