"""Automatic re-pin ingestion: promotion from Discovery under the repin class."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.intake import IntakePolicy
from autofactory.trackpolicy import RepinPolicy, TrackPolicies
from autofactory.models import (
    GateStatus,
    GateType,
    HOLDING_STAGES,
    ItemKind,
    ItemStatus,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.pipeline.updates import land_findings
from autofactory.repin import DEFAULT_REPIN_LIMITS, RepinLimits
from autofactory.repin_ingest import promote_repin_discovery
from autofactory.spend import SpendBudgetStore

OLD_REF = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "54" * 32
NEW_A = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "e1" * 32
NEW_B = "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40@sha256:" + "e2" * 32
NOW = 1_797_000_000.0
# A configured operator budget with ample room: promotion is budget-driven, so
# every test that expects a promotion passes one.
BUDGET = {"configured": True, "status": "within", "total_usd": 1000.0, "spent_usd": 0.0}


class IngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.repo = Path(self._td.name)
        (self.repo / "recipes" / "qwen4").mkdir(parents=True)
        (self.repo / "recipes" / "qwen4" / "a.yaml").write_text("model: org/m\n")
        (self.repo / "recipes" / "qwen4" / "b.yaml").write_text("model: org/m\n")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _card(
        self,
        item_id: str,
        *,
        new: str = NEW_A,
        recipe: str = "recipes/qwen4/a.yaml",
        severity: str = "high",
        as_of: str = "2026-12-01T00:00:00Z",
        preparation: str = "",
        created_at: str = "2026-12-01T00:00:00Z",
    ):
        spec = {
            "updates": {
                "severity": severity,
                "key": item_id[-4:],
                "deterministic": {
                    "check_class": "A:container-newer-release",
                    "proposed_change": {"field": "container", "from": OLD_REF, "to": new},
                },
                "evidence": [{"as_of": as_of}],
            },
            "repin": {
                "pin": {"field": "container", "from": OLD_REF, "to": new},
                "trigger": {
                    "kind": "improvement",
                    "ref": "receipt-baseline",
                    "reason": "the paired cell is expected to clear the threshold",
                },
            },
        }
        if preparation:
            # The real ingest writes this card with no resolved diff at all.
            spec["repin"] = {"preparation": preparation}
            spec["updates"]["deterministic"].pop("proposed_change", None)
        item = self.db.create_item(
            item_id=item_id,
            kind=ItemKind.REPIN,
            title=f"re-pin {item_id}",
            recipe_path=recipe,
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
            source="maintenance",
            spec=spec,
        )
        self.db.transition_item(
            item.id,
            to_status=ItemStatus.QUEUED,
            expected_version=item.version,
            actor="test",
        )
        return self.db.get_item(item.id)

    def _promote(
        self,
        *,
        enabled: bool = True,
        nodes: int = 4,
        now: float = NOW,
        validator=None,
        limits=None,
        budget=BUDGET,
        retest_allowance: int | None = None,
    ):
        return promote_repin_discovery(
            self.db,
            enabled=enabled,
            repo_dir=self.repo,
            available_nodes=lambda: nodes,
            recipe_validator=validator,
            limits=limits,
            budget=budget,
            retest_allowance=retest_allowance,
            now=now,
        )

    def _refusal(self, item_id: str, code: str) -> bool:
        item = self.db.get_item(item_id)
        block = item.spec.get("repin") if isinstance(item.spec, dict) else {}
        return str((block or {}).get("refusal", {}).get("code") or "") == code

    def test_class_off_promotes_nothing(self) -> None:
        self._card("item-off")
        report = self._promote(enabled=False)
        self.assertEqual(report["promoted"], [])
        self.assertEqual(self.db.get_item("item-off").stage, Stage.INTAKE_REPIN)
        self.assertEqual(
            self.db.list_recent_events(event_type="item.repin_promoted"), []
        )

    def test_promotes_to_fit_assessment_oldest_stale_pin_first(self) -> None:
        pins = {name: NEW_A[:-2] + suffix for name, suffix in (("new", "0a"), ("old", "0b"), ("mid", "0c"))}
        self._card("item-new", new=pins["new"], as_of="2026-12-09T00:00:00Z")
        self._card("item-old", new=pins["old"], as_of="2026-11-01T00:00:00Z")
        self._card("item-mid", new=pins["mid"], as_of="2026-12-01T00:00:00Z")
        report = self._promote()
        # No ceiling ships: one tick promotes every card the budget covers, in
        # oldest-stale-pin order.
        self.assertEqual(
            [row["item_id"] for row in report["promoted"]],
            ["item-old", "item-mid", "item-new"],
        )
        self.assertNotIn("linked", report)
        self.assertTrue(report["limits"]["budget_driven"])
        self.assertIsNone(report["limits"]["per_day"]["value"])
        self.assertEqual(self.db.get_item("item-old").stage, Stage.FIT_ASSESSMENT)
        events = self.db.list_recent_events(event_type="item.repin_promoted")
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0].payload["pin"]["to"], pins["old"])

    def test_severity_breaks_a_tie_before_age(self) -> None:
        self._card("item-low", new=NEW_A[:-2] + "0a", severity="low", as_of="2026-11-01T00:00:00Z")
        self._card("item-high", new=NEW_A[:-2] + "0b", severity="high", as_of="2026-12-09T00:00:00Z")
        report = self._promote()
        self.assertEqual(
            [row["item_id"] for row in report["promoted"]], ["item-high", "item-low"]
        )

    def test_dedupe_against_an_open_item_for_the_same_pin(self) -> None:
        self._card("item-dup")
        self.db.create_item(
            item_id="item-running",
            kind=ItemKind.REPIN,
            title="already measuring this pin",
            recipe_path="recipes/qwen4/a.yaml",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec={"repin": {"pin": {"field": "container", "from": OLD_REF, "to": NEW_A}}},
        )
        report = self._promote()
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-dup", "duplicate_pin"))

    def test_cap_in_flight_refuses_without_promoting(self) -> None:
        self._card("item-waiting")
        for index in range(2):
            self.db.create_item(
                item_id=f"item-flight-{index}",
                kind=ItemKind.REPIN,
                title="in flight",
                recipe_path=f"recipes/qwen4/b{index}.yaml",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.RUNNING,
                spec={"repin": {"pin": {"field": "container", "from": OLD_REF, "to": NEW_B + str(index)}}},
            )
        report = self._promote(limits=RepinLimits(max_in_flight=2))
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-waiting", "cap_in_flight"))

    def test_promotion_past_four_a_day_when_the_budget_remains(self) -> None:
        for index in range(6):
            self._card(f"item-day-{index}", new=NEW_A[:-2] + f"{index:02d}")
        report = self._promote()
        self.assertEqual(len(report["promoted"]), 6)
        self.assertEqual(report["limits"]["budget"]["remaining_usd"], 1000.0)

    def test_promotion_stops_when_the_remaining_budget_cannot_cover_the_item(self) -> None:
        self._card("item-spent")
        report = self._promote(budget={**BUDGET, "spent_usd": 1000.0})
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-spent", "budget_exhausted"))
        refusal = self.db.get_item("item-spent").spec["repin"]["refusal"]
        self.assertEqual(refusal["remaining_usd"], 0.0)
        self.assertIn("$0.00", refusal["detail"])

    def test_an_unknown_remaining_budget_never_promotes(self) -> None:
        self._card("item-unbudgeted")
        report = self._promote(budget={})
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-unbudgeted", "budget_exhausted"))
        refusal = self.db.get_item("item-unbudgeted").spec["repin"]["refusal"]
        self.assertIsNone(refusal["remaining_usd"])
        self.assertIn("unknown", refusal["detail"])

    def test_budget_exceeded_refuses(self) -> None:
        self._card("item-budget")
        run = self.db.create_stage_run(
            item_id="item-budget",
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=99.0, actor="test")
        report = self._promote()
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-budget", "budget_exceeded"))

    def test_nodes_unavailable_refuses_rather_than_spending_a_doomed_boot(self) -> None:
        self._card("item-nodes")
        report = self._promote(nodes=0)
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-nodes", "nodes_unavailable"))

    def test_a_pinless_legacy_card_is_refused_with_needs_agent(self) -> None:
        # The ingest no longer creates such a card (it retires the finding), so a
        # live one is legacy work: it keeps its code on the card, never deleted.
        self._card("item-agent", preparation="agent_resolves_pin")
        report = self._promote()
        self.assertEqual(report["promoted"], [])
        self.assertEqual(report["refused"], [{"item_id": "item-agent", "code": "needs_agent"}])
        item = self.db.get_item("item-agent")
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        refusal = item.spec["repin"]["refusal"]
        self.assertEqual(refusal["code"], "needs_agent")
        self.assertIn("no resolved old -> new pin", refusal["detail"])

    def test_a_missing_recipe_refuses(self) -> None:
        self._card("item-gone", recipe="recipes/qwen4/gone.yaml")
        report = self._promote()
        self.assertEqual(report["promoted"], [])
        self.assertTrue(self._refusal("item-gone", "recipe_missing"))

    def test_a_recipe_that_fails_validation_is_recorded_with_its_location(self) -> None:
        self._card("item-invalid")
        finding = SimpleNamespace(
            severity="error",
            code="british-spelling",
            path="recipes/qwen4/a.yaml",
            line=24,
            summary="non-American spelling 'license' in recipes/qwen4/a.yaml:24",
        )
        report = self._promote(validator=lambda rel: [finding])
        self.assertEqual(report["promoted"], [])
        self.assertEqual(
            report["refused"],
            [{"item_id": "item-invalid", "code": "validation_failed", "error_code": "british-spelling"}],
        )
        item = self.db.get_item("item-invalid")
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        refusal = item.spec["repin"]["refusal"]
        self.assertEqual(refusal["code"], "validation_failed")
        self.assertEqual(refusal["error_code"], "british-spelling")
        self.assertEqual(refusal["path"], "recipes/qwen4/a.yaml")
        self.assertEqual(refusal["line"], 24)

    def test_an_unavailable_validator_keeps_waiting(self) -> None:
        self._card("item-no-validator")

        def broken(rel):
            raise RuntimeError("sparkrun is not installed")

        report = self._promote(validator=broken)
        self.assertEqual(
            report["refused"],
            [{"item_id": "item-no-validator", "code": "validation_failed",
              "error_code": "validate-unavailable"}],
        )
        self.assertEqual(self.db.get_item("item-no-validator").stage, Stage.INTAKE_REPIN)

    def test_a_valid_recipe_is_promoted_through_the_same_screen(self) -> None:
        self._card("item-valid")
        report = self._promote(validator=lambda rel: [])
        self.assertEqual([row["item_id"] for row in report["promoted"]], ["item-valid"])
        promoted = self.db.get_item("item-valid")
        self.assertEqual(promoted.stage, Stage.FIT_ASSESSMENT)
        # A solo card is measured on its own, so it carries no group block.
        self.assertNotIn("group", promoted.spec["repin"])

    def test_a_refused_card_does_not_consume_the_promotion_slot(self) -> None:
        self._card("item-old-invalid", as_of="2026-11-01T00:00:00Z")
        self._card("item-new-valid", recipe="recipes/qwen4/b.yaml", as_of="2026-12-01T00:00:00Z")
        finding = SimpleNamespace(
            severity="error",
            code="british-spelling",
            path="recipes/qwen4/a.yaml",
            line=24,
            summary="non-American spelling 'license'",
        )
        report = self._promote(
            validator=lambda rel: [finding] if rel == "recipes/qwen4/a.yaml" else []
        )
        self.assertEqual([row["item_id"] for row in report["promoted"]], ["item-new-valid"])
        self.assertEqual(self.db.get_item("item-old-invalid").stage, Stage.INTAKE_REPIN)

    def test_without_a_validator_the_invalid_card_is_promoted(self) -> None:
        self._card("item-legacy")
        report = self._promote()
        self.assertEqual([row["item_id"] for row in report["promoted"]], ["item-legacy"])

    def test_cards_on_one_pin_each_get_their_own_promotion(self) -> None:
        (self.repo / "recipes" / "qwen4" / "c.yaml").write_text("model: org/m\n")
        self._card("item-aaaa", recipe="recipes/qwen4/a.yaml")
        self._card("item-bbbb", recipe="recipes/qwen4/b.yaml", created_at="2026-12-02T00:00:00Z")
        self._card("item-cccc", recipe="recipes/qwen4/c.yaml", created_at="2026-12-03T00:00:00Z")
        report = self._promote()
        # No card inherits another card's boot: every card is its own measurement.
        self.assertEqual(
            [row["item_id"] for row in report["promoted"]],
            ["item-aaaa", "item-bbbb", "item-cccc"],
        )
        self.assertNotIn("linked", report)
        for item_id in ("item-aaaa", "item-bbbb", "item-cccc"):
            item = self.db.get_item(item_id)
            self.assertEqual(item.stage, Stage.FIT_ASSESSMENT)
            self.assertNotIn("group", item.spec["repin"])
        self.assertEqual(len(self.db.list_recent_events(event_type="item.repin_promoted")), 3)
        self.assertEqual(self.db.list_recent_events(event_type="item.repin_linked"), [])

    def test_a_later_card_on_a_measured_pin_promotes_on_its_own(self) -> None:
        self._card("item-aaaa")
        self._promote()
        self._card("item-bbbb", recipe="recipes/qwen4/b.yaml")
        report = self._promote(now=NOW + 60)
        self.assertEqual(
            [row["item_id"] for row in report["promoted"]], ["item-bbbb"]
        )
        self.assertEqual(self.db.get_item("item-bbbb").stage, Stage.FIT_ASSESSMENT)

    def test_a_card_on_a_different_pin_promotes_too(self) -> None:
        self._card("item-aaaa")
        self._card("item-bbbb", recipe="recipes/qwen4/b.yaml", new=NEW_B)
        report = self._promote()
        self.assertEqual(
            [row["item_id"] for row in report["promoted"]], ["item-aaaa", "item-bbbb"]
        )

    def test_a_grouped_card_with_no_receipt_is_requeued_exactly_once(self) -> None:
        self._card("item-owner")
        source = self._card("item-grouped")
        pin = source.spec["repin"]["pin"]
        item = self.db.create_item(
            item_id="item-grouped-inclusion",
            kind=ItemKind.REPIN,
            title="re-pin grouped",
            recipe_path="recipes/qwen4/b.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.QUEUED,
            source="maintenance",
            spec={
                "updates": source.spec["updates"],
                "repin": {"pin": pin, "group": {"owner": "item-owner", "pin": pin}},
            },
        )
        # A ship gate opened before the link was removed is stale: the requeue
        # voids it instead of deadlocking on a decision nobody can make.
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        self.assertEqual(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        report = self._promote()
        self.assertEqual(report["requeued"], [item.id])
        voided = self.db.get_gate(gate.id)
        self.assertEqual(voided.status, GateStatus.REJECTED)
        self.assertTrue(voided.details.get("voided"))
        requeued = self.db.get_item(item.id)
        self.assertEqual(requeued.stage, Stage.FIT_ASSESSMENT)
        self.assertNotIn("group", requeued.spec["repin"])
        self.assertEqual(requeued.spec["repin"]["former_group"]["owner"], "item-owner")
        # The group is gone, so a second pass has nothing to requeue.
        self.assertEqual(self._promote(now=NOW + 60)["requeued"], [])

    def test_retest_budget_spent_refuses_a_second_boot_of_the_pin(self) -> None:
        card = self._card("item-spent")
        self.db.create_stage_run(
            item_id=card.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
            actor="test",
        )
        report = self._promote(retest_allowance=1)
        self.assertEqual(report["promoted"], [])
        self.assertEqual(report["refused"][0]["code"], "retest_budget_spent")
        refusal = self.db.get_item("item-spent").spec["repin"]["refusal"]
        self.assertEqual(refusal["code"], "retest_budget_spent")
        self.assertIn("levels.retest.per_item", refusal["detail"])

    def test_a_zero_allowance_refuses_the_first_boot(self) -> None:
        self._card("item-fresh")
        report = self._promote(retest_allowance=0)
        self.assertEqual(report["promoted"], [])
        self.assertEqual(report["refused"][0]["code"], "retest_budget_spent")

    def test_a_nonzero_allowance_lets_a_fresh_card_through(self) -> None:
        self._card("item-fresh")
        report = self._promote(retest_allowance=1)
        self.assertEqual([row["item_id"] for row in report["promoted"]], ["item-fresh"])

    def test_a_limits_override_admits_more_than_one_measurement_a_tick(self) -> None:
        self._card("item-aaaa")
        self._card("item-bbbb", recipe="recipes/qwen4/b.yaml", new=NEW_B)
        report = self._promote(limits=RepinLimits(per_tick=2))
        self.assertEqual(
            [row["item_id"] for row in report["promoted"]], ["item-aaaa", "item-bbbb"]
        )
        self.assertEqual(
            report["limits"]["per_tick"], {"value": 2, "source": "default"}
        )

    def test_a_refusal_names_the_binding_ceiling_its_value_and_source(self) -> None:
        limits = RepinLimits(per_day=1, sources={"per_day": "file"})
        self._card("item-aaaa")
        self._promote(limits=limits)
        self._card("item-bbbb", recipe="recipes/qwen4/b.yaml", new=NEW_B)
        report = self._promote(limits=limits, now=NOW + 60)
        self.assertEqual(
            report["refused"],
            [
                {
                    "item_id": "item-bbbb",
                    "code": "cap_in_flight",
                    "ceiling": "per_day",
                    "value": 1,
                    "source": "file",
                }
            ],
        )
        refusal = self.db.get_item("item-bbbb").spec["repin"]["refusal"]
        self.assertEqual(refusal["ceiling"], "per_day")
        self.assertEqual(refusal["source"], "file")
        self.assertIn("per_day=1 (file)", refusal["detail"])

    def test_an_in_flight_override_binds_by_name(self) -> None:
        for index in range(1):
            self.db.create_item(
                item_id=f"item-flight-{index}",
                kind=ItemKind.REPIN,
                title="in flight",
                recipe_path="recipes/qwen4/b.yaml",
                stage=Stage.PERFORMANCE_ASSESSMENT,
                status=ItemStatus.RUNNING,
                spec={"repin": {"pin": {"field": "container", "from": OLD_REF, "to": NEW_A}}},
            )
        self._card("item-waiting", new=NEW_B)
        report = self._promote(limits=RepinLimits(max_in_flight=1))
        row = report["refused"][0]
        self.assertEqual((row["ceiling"], row["value"], row["source"]), ("max_in_flight", 1, "default"))

    def test_land_findings_carries_the_declaration_without_triggering(self) -> None:
        finding = {
            "key": "k-sec",
            "finding_id": "k-sec",
            "check": "A",
            "check_class": "A:container-newer-release",
            "recipe_path": "recipes/qwen4/a.yaml",
            "update_kind": "pin",
            "severity": "high",
            "evidence": {"pinned": OLD_REF, "observed": NEW_A, "as_of": "2026-12-09T00:00:00Z"},
            "proposed_change": {"field": "container", "from": OLD_REF, "to": NEW_A},
            "security": {"cves": ["CVE-2024-1111"]},
            "reason": "newer digest",
        }
        landed = land_findings(self.db, [finding], report_run_id="r1", repo_dir=self.repo)
        # A declared CVE widens a band; it never creates a proposal.
        self.assertEqual(landed.landed, ())
        self.assertEqual(landed.skipped[0]["reason"], "no trigger")
        self.assertEqual(self.db.list_items(), [])

    def test_a_feed_security_trigger_lands_a_repin_card(self) -> None:
        finding = {
            "key": "k-sec",
            "finding_id": "k-sec",
            "check": "A",
            "check_class": "A:container-newer-release",
            "recipe_path": "recipes/qwen4/a.yaml",
            "update_kind": "pin",
            "severity": "high",
            "evidence": {"pinned": OLD_REF, "observed": NEW_A, "as_of": "2026-12-09T00:00:00Z"},
            "proposed_change": {"field": "container", "from": OLD_REF, "to": NEW_A},
            "security_trigger": {"cves": ["CVE-2024-1111"], "reason": "advisory feed"},
            "reason": "security fix",
        }
        landed = land_findings(self.db, [finding], report_run_id="r1", repo_dir=self.repo)
        item = self.db.get_item(landed.landed[0])
        self.assertEqual(item.spec["repin"]["trigger"]["kind"], "security")
        self.assertEqual(item.spec["repin"]["trigger"]["ref"], ["CVE-2024-1111"])

    def test_a_repair_finding_lands_and_is_promoted(self) -> None:
        finding = {
            "key": "k1",
            "finding_id": "k1",
            "check": "B",
            "check_class": "B:model-unresolvable",
            "recipe_path": "recipes/qwen4/a.yaml",
            "update_kind": "pin",
            "severity": "high",
            "evidence": {"pinned": OLD_REF, "observed": NEW_A, "as_of": "2026-12-09T00:00:00Z"},
            "proposed_change": {"field": "container", "from": OLD_REF, "to": NEW_A},
            "reason": "the pinned ref no longer resolves",
        }
        landed = land_findings(self.db, [finding], report_run_id="r1", repo_dir=self.repo)
        report = self._promote()
        self.assertEqual([row["item_id"] for row in report["promoted"]], list(landed.landed))
        item = self.db.get_item(landed.landed[0])
        self.assertEqual(item.stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(item.spec["repin"]["pin"]["to"], NEW_A)
        self.assertEqual(item.spec["repin"]["trigger"]["kind"], "repair")
        self.assertEqual(item.spec["repin"]["promoted_by"], "repin-ingest")

    def test_a_mod_script_pin_finding_routes_to_support_backlog(self) -> None:
        finding = {
            "key": "k-mod",
            "finding_id": "k-mod",
            "check": "B",
            "check_class": "B:model-unresolvable",
            "recipe_path": "recipes/media/mods/ltx-25-launcher/run.sh",
            "update_kind": "pin",
            "severity": "normal",
            "evidence": {"pinned": OLD_REF, "observed": NEW_A, "as_of": "2026-12-09T00:00:00Z"},
            "proposed_change": {"field": "MODEL_REVISION", "from": OLD_REF, "to": NEW_A},
            "reason": "the pinned ref no longer resolves",
        }
        landed = land_findings(self.db, [finding], report_run_id="r1", repo_dir=self.repo)
        self.assertEqual(landed.routed, landed.landed)
        item = self.db.get_item(landed.landed[0])
        self.assertEqual((item.track, item.stage), (Track.SUPPORT, Stage.BACKLOG))
        self.assertIs(item.status, ItemStatus.QUEUED)
        self.assertIn("not a recipe YAML", item.spec["updates"]["routed"]["reason"])
        report = self._promote()
        self.assertEqual(report["promoted"], [])


class SchedulerWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        from autofactory.autonomy import AutonomyStore
        from autofactory.scheduler import FactoryScheduler

        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.repo = root / "repo"
        (self.repo / "recipes" / "qwen4").mkdir(parents=True)
        (self.repo / "recipes" / "qwen4" / "a.yaml").write_text("model: org/m\n")
        self.store = AutonomyStore(root / "gate-autonomy.json")
        # Promotion is budget-driven: the tick reads this store's remaining money.
        self.budget = SpendBudgetStore(root / "spend-budget.json")
        self.budget.update({"total_usd": 1000.0})
        self.scheduler = FactoryScheduler(
            self.db,
            autonomy_store=self.store,
            repo_dir=self.repo,
            available_nodes_fn=lambda: 4,
            initially_paused=False,
            spend_store=self.budget,
        )
        self.db.create_item(
            item_id="item-wire",
            kind=ItemKind.REPIN,
            title="wire",
            recipe_path="recipes/qwen4/a.yaml",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
            spec={
                "updates": {"severity": "high", "evidence": [{"as_of": "2026-12-01T00:00:00Z"}]},
                "repin": {
                    "pin": {"field": "container", "from": OLD_REF, "to": NEW_A},
                    "trigger": {"kind": "improvement", "ref": "receipt", "reason": "paired win"},
                },
            },
        )

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def test_the_tick_carries_the_configured_ceilings(self) -> None:
        from autofactory.scheduler import FactoryScheduler

        self.assertIs(self.scheduler.repin_limits, DEFAULT_REPIN_LIMITS)
        self.store.update_class("repin", True)
        self.db.create_item(
            item_id="item-wire-2",
            kind=ItemKind.REPIN,
            title="wire 2",
            recipe_path="recipes/qwen4/a.yaml",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
            spec={
                "updates": {"severity": "high", "evidence": [{"as_of": "2026-12-02T00:00:00Z"}]},
                "repin": {
                    "pin": {"field": "container", "from": OLD_REF, "to": NEW_A[:-2] + "0f"},
                    "trigger": {"kind": "improvement", "ref": "receipt", "reason": "paired win"},
                },
            },
        )
        scheduler = FactoryScheduler(
            self.db,
            autonomy_store=self.store,
            repo_dir=self.repo,
            available_nodes_fn=lambda: 4,
            initially_paused=False,
            spend_store=self.budget,
            repin_limits=RepinLimits(per_tick=2, sources={"per_tick": "env"}),
        )
        self.assertEqual(scheduler.repin_limits.source("per_tick"), "env")
        scheduler.tick()
        self.assertEqual(self.db.get_item("item-wire").stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(self.db.get_item("item-wire-2").stage, Stage.FIT_ASSESSMENT)

    def test_tick_never_reads_the_autonomy_class(self) -> None:
        # The class seeds the store once, at creation; a scheduler without a store
        # source runs the shipped default, so flipping the class changes nothing.
        self.store.update_class("repin", False)
        self.scheduler.tick()
        self.assertEqual(self.db.get_item("item-wire").stage, Stage.FIT_ASSESSMENT)

    def _policy_scheduler(self, *, intake_new=None, repin=None):
        from autofactory.scheduler import FactoryScheduler

        return FactoryScheduler(
            self.db,
            autonomy_store=self.store,
            repo_dir=self.repo,
            available_nodes_fn=lambda: 4,
            initially_paused=False,
            spend_store=self.budget,
            track_policies=TrackPolicies(
                intake_new=intake_new or IntakePolicy(enabled=False),
                intake_repin=repin or RepinPolicy(enabled=True),
            ),
        )

    def test_the_policy_switch_gates_the_pass_not_the_class(self) -> None:
        self.store.update_class("repin", False)  # the class is audit-only now

        self._policy_scheduler().tick()

        self.assertEqual(self.db.get_item("item-wire").stage, Stage.FIT_ASSESSMENT)

    def test_a_disabled_policy_leaves_cards_queued_even_with_the_class_on(self) -> None:
        self.store.update_class("repin", True)

        self._policy_scheduler(repin=RepinPolicy(enabled=False)).tick()

        self.assertEqual(self.db.get_item("item-wire").stage, Stage.INTAKE_REPIN)

    def test_the_repin_pass_ignores_the_intake_new_queue(self) -> None:
        self.db.create_item(
            item_id="item-new",
            kind=ItemKind.MODEL,
            title="new candidate",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source="discovery",
            model_repo="org/new",
            spec={"source": "discovery"},
        )

        self._policy_scheduler(intake_new=IntakePolicy(enabled=False)).tick()

        self.assertEqual(self.db.get_item("item-new").stage, Stage.INTAKE_NEW)
        self.assertEqual(self.db.get_item("item-wire").stage, Stage.FIT_ASSESSMENT)

    def test_the_intake_new_pass_ignores_the_repin_queue(self) -> None:
        self.db.create_item(
            item_id="item-new",
            kind=ItemKind.MODEL,
            title="new candidate",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source="discovery",
            model_repo="org/new",
            spec={"source": "discovery"},
        )

        self._policy_scheduler(
            intake_new=IntakePolicy(enabled=True, min_age_s=0.0),
            repin=RepinPolicy(enabled=False),
        ).tick()

        self.assertEqual(self.db.get_item("item-new").stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(self.db.get_item("item-wire").stage, Stage.INTAKE_REPIN)

    def test_the_pass_records_its_stage_state(self) -> None:
        self._policy_scheduler().tick()

        state = self.db.get_stage_state(Stage.INTAKE_REPIN)
        self.assertIsNotNone(state)
        self.assertEqual(state["last_outcome"], "ok")
        self.assertIn("promoted 1", state["last_detail"])

    def test_a_tick_with_unknown_budget_promotes_nothing(self) -> None:
        self.store.update_class("repin", True)
        self.budget.update({"total_usd": None})
        self.scheduler.tick()
        item = self.db.get_item("item-wire")
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        self.assertEqual(item.spec["repin"]["refusal"]["code"], "budget_exhausted")


class ReconcileTests(unittest.TestCase):
    """The policy applied to live cards: infer, ship, or retire, every disposition."""

    DIGEST = "sha256:" + "e1" * 32

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.repo = Path(self._td.name)
        (self.repo / "recipes" / "qwen4").mkdir(parents=True)
        (self.repo / "recipes" / "qwen4" / "a.yaml").write_text("model: org/m\n")
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _card(self, item_id: str = "item-reconcile", *, stage: Stage = Stage.INTAKE_REPIN,
              status: ItemStatus = ItemStatus.QUEUED, trigger: dict | None = None,
              pin: bool = True):
        spec: dict = {"repin": {"pin": {"field": "container", "from": OLD_REF, "to": NEW_A}}}
        if not pin:
            spec["repin"].pop("pin")
        if trigger:
            spec["repin"]["trigger"] = trigger
        return self.db.create_item(
            item_id=item_id,
            kind=ItemKind.REPIN,
            title="re-pin",
            recipe_path="recipes/qwen4/a.yaml",
            # A card still in the holding queue lives on the discovery track;
            # one already in the pipeline is production work.
            track=Track.DISCOVERY if stage in HOLDING_STAGES else Track.PRODUCTION,
            stage=stage,
            status=status,
            spec=spec,
        )

    def _receipt(self, item_id: str, **kwargs):
        base = {
            "item_id": item_id,
            "recipe_path": "recipes/qwen4/a.yaml",
            "hosts": ("n1",),
            "boot_verdict": "healthy",
            "receipt_dir": "/receipts/x",
            "image_digest": self.DIGEST,
        }
        base.update(kwargs)
        return self.db.create_receipt(**base)

    def _measured_pair(self, item_id: str, candidate: float = 106.0) -> None:
        baseline = self._receipt(
            item_id, measured=True,
            throughput={"cells": [{"concurrency": 1, "tg_ts_mean": 100.0, "samples": 3}]},
        )
        self._receipt(
            item_id, measured=True,
            throughput={
                "cells": [{"concurrency": 1, "tg_ts_mean": candidate, "samples": 3}],
                "paired_baseline": {
                    "receipt_id": baseline.id, "design": "abba", "cell": 1,
                    "tolerance_pct": 5.0,
                },
            },
            quality={"axes": {"house": {"score": 0.75, "band": 0.70}}},
        )
        self._receipt(item_id, measured=False)

    def test_dry_run_records_dispositions_and_writes_nothing(self) -> None:
        self._card()
        report = reconcile_untriaged(self.db, apply=False, now=NOW)
        self.assertFalse(report["applied"])
        self.assertEqual(report["dispositions"][0]["disposition"], "retired")
        item = self.db.get_item("item-reconcile")
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)
        self.assertNotIn("outcome", item.spec["repin"])
        self.assertEqual(self.db.list_recent_events(event_type="item.repin_not_required"), [])

    def test_an_untriggered_queued_card_retires_with_its_code(self) -> None:
        self._card()
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(report["dispositions"][0]["disposition"], "retired")
        item = self.db.get_item("item-reconcile")
        self.assertEqual(item.stage, Stage.RETIRED)
        self.assertEqual(item.spec["repin"]["outcome"]["code"], "no_trigger")
        events = self.db.list_recent_events(event_type="item.repin_not_required")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["code"], "no_trigger")

    def test_an_inferred_six_percent_improvement_ships_a_gated_card(self) -> None:
        item = self._card(stage=Stage.INCLUSION_ASSESSMENT, status=ItemStatus.RUNNING)
        self._measured_pair(item.id)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"},
            pause_item=True,
        )
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(
            [row["disposition"] for row in report["dispositions"]],
            ["trigger_inferred", "ship"],
        )
        refreshed = self.db.get_item(item.id)
        self.assertEqual(refreshed.spec["repin"]["trigger"]["kind"], "improvement")
        self.assertIn("clears the 5%", refreshed.spec["repin"]["trigger"]["reason"])
        note = refreshed.spec["repin"]["outcome"]["note"]
        self.assertTrue(note.startswith("+6.00% at c1, above the 5% threshold"), note)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.APPROVED)
        self.assertEqual(self.db.get_gate(gate.id).details["recommendation"], "ship")
        # A second tick re-reports the disposition without rewriting the card.
        version = refreshed.version
        second = reconcile_untriaged(self.db, apply=True, now=NOW + 60)
        self.assertEqual(second["dispositions"][-1]["disposition"], "kept_measurement")
        self.assertEqual(self.db.get_item(item.id).version, version)

    def test_a_repair_card_is_left_to_measure(self) -> None:
        finding = {
            "key": "k-repair", "finding_id": "k-repair", "check": "B",
            "check_class": "B:model-unresolvable", "recipe_path": "recipes/qwen4/a.yaml",
            "update_kind": "pin", "severity": "high",
            "evidence": {"pinned": OLD_REF, "observed": NEW_A, "as_of": "2026-12-09T00:00:00Z"},
            "proposed_change": {"field": "container", "from": OLD_REF, "to": NEW_A},
            "reason": "the pinned ref no longer resolves",
        }
        landed = land_findings(self.db, [finding], report_run_id="r1", repo_dir=self.repo)
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(report["dispositions"][0]["disposition"], "incomplete")
        item = self.db.get_item(landed.landed[0])
        self.assertEqual(item.stage, Stage.INTAKE_REPIN)

    def test_mod_script_card_with_validation_refusal_routes_to_support_backlog(self) -> None:
        path = "recipes/media/mods/ltx-25-launcher/run.sh"
        item = self.db.create_item(
            item_id="item-mod-repin",
            kind=ItemKind.REPIN,
            title="B: mod pin",
            recipe_path=path,
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
            source="maintenance",
            spec={
                "repin": {
                    "pin": {"field": "MODEL_REVISION", "from": "a" * 40, "to": "b" * 40},
                    "trigger": {
                        "kind": "repair",
                        "ref": "b47c4706189b",
                        "reason": "B:model-unresolvable: the pinned ref no longer resolves",
                    },
                    "refusal": {
                        "code": "validation_failed",
                        "detail": f"validate-empty-output at {path}:0",
                        "error_code": "validate-empty-output",
                        "path": path,
                        "line": 0,
                    },
                },
                "updates": {"deterministic": {"check_class": "B:model-unresolvable"}},
            },
        )
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(
            [(row["disposition"], row.get("code")) for row in report["dispositions"]],
            [("routed", "not_a_recipe")],
        )
        routed = self.db.get_item(item.id)
        self.assertEqual((routed.track, routed.stage), (Track.SUPPORT, Stage.BACKLOG))
        self.assertIs(routed.status, ItemStatus.QUEUED)
        self.assertEqual(routed.spec["intake"]["reason"], "not_a_recipe")
        self.assertIn("not a recipe YAML", routed.spec["intake"]["detail"])
        second = reconcile_untriaged(self.db, apply=True, now=NOW + 60)
        self.assertEqual(second["dispositions"], [])

    def test_pinless_legacy_card_routes_once_to_support_backlog(self) -> None:
        self._card("item-pinless", pin=False, trigger={
            "kind": "improvement", "ref": "receipt-baseline",
            "reason": "the paired cell is expected to clear the threshold",
        })
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(
            [(row["disposition"], row.get("code")) for row in report["dispositions"]],
            [("routed", "needs_agent")],
        )
        item = self.db.get_item("item-pinless")
        self.assertEqual((item.track, item.stage), (Track.SUPPORT, Stage.BACKLOG))
        self.assertIs(item.status, ItemStatus.QUEUED)
        self.assertEqual(item.spec["intake"]["decision"], "routed")
        self.assertEqual(item.spec["intake"]["reason"], "needs_agent")
        self.assertNotIn("outcome", item.spec["repin"])
        events = [
            event
            for event in self.db.list_recent_events(
                entity_type="item", entity_id="item-pinless"
            )
            if event.event_type == "item.intake_routed"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "needs_agent")
        second = reconcile_untriaged(self.db, apply=True, now=NOW + 60)
        self.assertEqual(second["dispositions"], [])

    def test_pinless_legacy_kept_card_retires_on_budget_overrun(self) -> None:
        self._card("item-pinless-budget", pin=False, trigger={
            "kind": "improvement", "ref": "receipt-baseline",
            "reason": "the paired cell is expected to clear the threshold",
        })
        reconcile_untriaged(self.db, apply=True, now=NOW)
        kept = self.db.get_item("item-pinless-budget")
        spec = dict(kept.spec)
        spec["budget"] = {"allowed_usd": 1.0, "allowed_h": 24.0}
        self.db.update_item(
            kept.id, expected_version=kept.version, spec=spec, actor="test"
        )
        run = self.db.create_stage_run(
            item_id=kept.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=2.0, actor="test")
        report = reconcile_untriaged(self.db, apply=True, now=NOW + 60)
        self.assertEqual(
            [(row["disposition"], row.get("code")) for row in report["dispositions"]],
            [("retired", "budget_exceeded")],
        )
        retired = self.db.get_item(kept.id)
        self.assertEqual((retired.track, retired.stage), (Track.SUPPORT, Stage.RETIRED))
        self.assertEqual(retired.spec["repin"]["outcome"]["verdict"], "retire")
        self.assertEqual(retired.spec["repin"]["outcome"]["code"], "budget_exceeded")

    def test_a_delegated_support_card_is_not_retired_for_a_missing_trigger(self) -> None:
        item = self.db.create_item(
            item_id="item-delegated",
            kind=ItemKind.REPIN,
            title="Technical support: re-pin",
            recipe_path="recipes/qwen4/a.yaml",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            source="maintenance",
            spec={"delegation": {"source_item_id": "item-source", "tier": 1}},
        )
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(report["dispositions"], [])
        refreshed = self.db.get_item(item.id)
        self.assertEqual(
            (refreshed.stage, refreshed.status),
            (Stage.BACKLOG, ItemStatus.QUEUED),
        )

    def test_a_delegated_support_card_still_retires_on_budget_overrun(self) -> None:
        item = self.db.create_item(
            item_id="item-delegated-budget",
            kind=ItemKind.REPIN,
            title="Technical support: re-pin",
            recipe_path="recipes/qwen4/a.yaml",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            status=ItemStatus.QUEUED,
            source="maintenance",
            spec={
                "delegation": {"source_item_id": "item-source", "tier": 1},
                "budget": {"allowed_usd": 1.0, "allowed_h": 24.0},
            },
        )
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=2.0, actor="test")
        report = reconcile_untriaged(self.db, apply=True, now=NOW)
        self.assertEqual(
            [(row["disposition"], row.get("code")) for row in report["dispositions"]],
            [("retired", "budget_exceeded")],
        )
        retired = self.db.get_item(item.id)
        self.assertEqual((retired.stage, retired.status), (Stage.RETIRED, ItemStatus.RETIRED))

    def test_reconcile_is_idempotent(self) -> None:
        self._card()
        first = reconcile_untriaged(self.db, apply=True, now=NOW)
        second = reconcile_untriaged(self.db, apply=True, now=NOW + 60)
        self.assertEqual(len(first["dispositions"]), 1)
        self.assertEqual(second["dispositions"], [])
        events = self.db.list_recent_events(event_type="item.repin_not_required")
        self.assertEqual(len(events), 1)


def reconcile_untriaged(*args, **kwargs):
    from autofactory.repin_ingest import reconcile_untriaged as _impl

    return _impl(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
