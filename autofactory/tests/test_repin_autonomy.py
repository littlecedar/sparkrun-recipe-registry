"""Re-pin autonomy: the ship card's evidence gate and its refusal vocabulary."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autofactory import repin
from autofactory.autonomy import (
    DECISION_CLASSES,
    AutonomyStore,
    decision_class,
    default_decision_classes,
    resolve_owner_gates,
)
from autofactory.db import FactoryDB
from autofactory.models import GateStatus, GateType, ItemKind, ItemStatus, Stage

OLD_REF = (
    "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40"
    "@sha256:" + "54" * 32
)
NEW_REF = (
    "ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40"
    "@sha256:" + "e0" * 32
)
NEW_DIGEST = "sha256:" + "e0" * 32


def _cell(concurrency: int, tg: float) -> dict[str, object]:
    return {
        "concurrency": concurrency,
        "decode_measurable": True,
        "decode_reason": "",
        "pp_reason": "",
        "pp_ts_mean": 2142.8,
        "samples": 5,
        "tg_ts_mean": tg,
        "tg_ts_median": tg,
    }


class RepinEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.store = AutonomyStore(Path(self._td.name) / "gate-autonomy.json")

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    # -- fixtures: the shapes the producers actually write -------------------

    def _item(self, *, pin: bool = True) -> object:
        spec = {}
        if pin:
            spec = {
                "source": "updates",
                "updates": {
                    "key": "abc123",
                    "deterministic": {
                        "check": "A",
                        "check_class": "A:container-newer-release",
                        "update_kind": "pin",
                        "proposed_change": {
                            "field": "container",
                            "from": OLD_REF,
                            "to": NEW_REF,
                        },
                    },
                },
                "repin": {
                    "pin": {"field": "container", "from": OLD_REF, "to": NEW_REF},
                    "trigger": {
                        "kind": "improvement",
                        "ref": "receipt-baseline",
                        "reason": "operator asks whether the new pin serves faster",
                    },
                },
            }
        return self.db.create_item(
            kind=ItemKind.REPIN,
            title="container pin drift",
            recipe_path="recipes/3d/arm.yaml",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            spec=spec,
        )

    def _receipt(self, item_id: str, **kwargs: object):
        base = {
            "item_id": item_id,
            "recipe_path": "recipes/3d/arm.yaml",
            "hosts": ("n1",),
            "boot_verdict": "healthy",
            "receipt_dir": "/receipts/x",
            "image_digest": NEW_DIGEST,
        }
        base.update(kwargs)
        return self.db.create_receipt(**base)

    def _banded_quality(self, score: float = 0.75, band: float = 0.70) -> dict:
        return {
            "axes": {
                "house": {
                    "axis": "house",
                    "score": score,
                    "passed": 3,
                    "total": 4,
                    "band": band,
                }
            }
        }

    def _paired_candidate(self, baseline_id: str, tg: float = 106.0) -> dict:
        return {
            "cells": [_cell(1, tg)],
            "paired_baseline": {
                "receipt_id": baseline_id,
                "design": "abba",
                "cell": 1,
                "tolerance_pct": 5.0,
            },
        }

    def _fully_evidenced(self, *, pin: bool = True):
        item = self._item(pin=pin)
        baseline = self._receipt(
            item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]}
        )
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id),
            quality=self._banded_quality(),
        )
        self._receipt(item.id, measured=False)  # newest: the boot receipt
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Inclusion recommendation=ship",
            details={"recommendation": "ship"},
        )
        return item, gate

    def _resolve(self, *, class_on: bool) -> dict:
        policy = self.store.resolve()
        classes = self.store.resolve_classes()
        classes[repin.REPIN_CLASS] = class_on
        return resolve_owner_gates(self.db, policy, classes)

    def _skip_reason(self, gate_id: str) -> str:
        events = self.db.list_recent_events(
            entity_type="gate",
            entity_id=gate_id,
            event_type="gate.auto_resolve_skipped",
        )
        return str(events[-1].payload.get("reason") or "") if events else ""

    # -- the switch ----------------------------------------------------------

    def test_class_is_on_by_default_and_named_with_the_others(self) -> None:
        self.assertIn(repin.REPIN_CLASS, DECISION_CLASSES)
        self.assertTrue(default_decision_classes()[repin.REPIN_CLASS])
        self.assertTrue(DECISION_CLASSES[repin.REPIN_CLASS]["executable"])
        self.assertIn("trigger", DECISION_CLASSES[repin.REPIN_CLASS]["note"])

    def test_producer_records_the_evidence_and_the_class_is_derived(self) -> None:
        _, gate = self._fully_evidenced()
        block = gate.details["repin"]
        self.assertEqual(block["pin"]["from"], OLD_REF)
        self.assertEqual(block["pin"]["to"], NEW_REF)
        self.assertTrue(block["boot_receipt"])
        self.assertEqual(block["quality"]["cell"], "house")
        self.assertEqual(decision_class(gate), repin.REPIN_CLASS)

    def test_retire_recommendation_keeps_the_ship_or_retire_class(self) -> None:
        item = self._item()
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Inclusion recommendation=retire",
            details={"recommendation": "retire"},
        )
        self.assertEqual(decision_class(gate), "ship_or_retire")

    # -- the four required scenarios ----------------------------------------

    def test_class_off_pends_even_when_fully_evidenced(self) -> None:
        _, gate = self._fully_evidenced()
        report = self._resolve(class_on=False)
        self.assertEqual(report["resolved"], [])
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(self._skip_reason(gate.id), "")

    def test_class_on_and_evidenced_approves(self) -> None:
        _, gate = self._fully_evidenced()
        report = self._resolve(class_on=True)
        self.assertEqual([row["class"] for row in report["resolved"]], [repin.REPIN_CLASS])
        resolved = self.db.get_gate(gate.id)
        self.assertEqual(resolved.status.value, "approved")
        self.assertEqual(resolved.details["repin"]["performance"]["design"], "abba")

    def _assert_rejected(self, gate, code: str) -> None:
        """One refusal: the gate is REJECTED with its code and the item retires."""
        report = self._resolve(class_on=True)
        self.assertEqual([row["decision"] for row in report["resolved"]], ["rejected"])
        resolved = self.db.get_gate(gate.id)
        self.assertEqual(resolved.status, GateStatus.REJECTED)
        self.assertEqual(resolved.details["repin"]["refusal"]["code"], code)
        self.assertIn(code, resolved.decision_note)
        self.assertEqual(self.db.get_item(gate.item_id).stage, Stage.RETIRED)

    def test_class_on_and_missing_boot_receipt_is_rejected(self) -> None:
        item = self._item()
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship",
            details={"recommendation": "ship"},
        )
        self._assert_rejected(gate, repin.MISSING_BOOT_RECEIPT)

    def test_class_on_and_missing_pin_diff_is_rejected(self) -> None:
        item, gate = self._fully_evidenced(pin=False)
        self._assert_rejected(gate, repin.NO_TRIGGER)

    # -- one test per refusal reason ---------------------------------------

    def test_boot_unhealthy_refuses(self) -> None:
        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]})
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id),
            quality=self._banded_quality(),
        )
        self._receipt(item.id, measured=False, boot_verdict="unhealthy")
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self._assert_rejected(gate, repin.BOOT_UNHEALTHY)

    def test_boot_receipt_without_the_new_pin_refuses(self) -> None:
        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]})
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id),
            quality=self._banded_quality(),
        )
        # The newest receipt is a healthy serve of the *old* pin.
        self._receipt(item.id, measured=False, image_digest="sha256:" + "11" * 32)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self._assert_rejected(gate, repin.BOOT_UNHEALTHY)

    def test_missing_quality_cell_refuses(self) -> None:
        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]})
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id),
            quality={"axes": {"house": {"axis": "house", "score": 0.9, "total": 4}}},
        )
        self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self._assert_rejected(gate, repin.MISSING_QUALITY_CELL)

    def test_quality_regression_refuses(self) -> None:
        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]})
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id),
            quality=self._banded_quality(score=0.60, band=0.70),
        )
        self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self._assert_rejected(gate, repin.QUALITY_REGRESSION)

    def test_no_quality_cell_stated_by_the_lane_approves(self) -> None:
        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]})
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id),
            quality={"not_applicable": "embedding-only arm", "recorded_by": "lane"},
        )
        self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self.assertEqual(
            [row["class"] for row in self._resolve(class_on=True)["resolved"]],
            [repin.REPIN_CLASS],
        )
        self.assertEqual(self.db.get_gate(gate.id).status.value, "approved")

    def test_missing_paired_baseline_refuses_a_cross_window_comparison(self) -> None:
        item = self._item()
        self._receipt(
            item.id,
            measured=True,
            throughput={"cells": [_cell(1, 98.0)]},
            quality=self._banded_quality(),
        )
        self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self._assert_rejected(gate, repin.MISSING_PAIRED_BASELINE)

    def test_decision_arms_pair_on_their_req_per_sec_ladder(self) -> None:
        def _rate(rps: float) -> list[dict[str, object]]:
            return [
                {
                    "concurrency": 1,
                    "requests": 4,
                    "succeeded": 4,
                    "correct": 4,
                    "failed": 0,
                    "wall_s": 4.0 / rps,
                    "req_per_sec": rps,
                    "accuracy": 1.0,
                }
            ]

        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": _rate(9.5)})
        self._receipt(
            item.id,
            measured=True,
            throughput={
                "cells": _rate(10.1),
                "paired_baseline": {
                    "receipt_id": baseline.id,
                    "design": "abba",
                    "cell": 1,
                    "tolerance_pct": 5.0,
                },
            },
            quality={
                "not_applicable": "lane decision has no eval quality axes",
                "recorded_by": "perf",
            },
        )
        self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self.assertEqual(
            [row["class"] for row in self._resolve(class_on=True)["resolved"]],
            [repin.REPIN_CLASS],
        )
        self.assertEqual(self.db.get_gate(gate.id).status.value, "approved")

        # Negative control: 8.0 req/s is below 9.5 - 5%.
        item2 = self._item()
        baseline2 = self._receipt(item2.id, measured=True, throughput={"cells": _rate(9.5)})
        self._receipt(
            item2.id,
            measured=True,
            throughput={
                "cells": _rate(8.0),
                "paired_baseline": {
                    "receipt_id": baseline2.id,
                    "design": "abba",
                    "cell": 1,
                    "tolerance_pct": 5.0,
                },
            },
            quality={
                "not_applicable": "lane decision has no eval quality axes",
                "recorded_by": "perf",
            },
        )
        self._receipt(item2.id, measured=False)
        gate2 = self.db.open_gate(
            item2.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        report = self._resolve(class_on=True)
        self.assertEqual([row["gate_id"] for row in report["resolved"]], [gate2.id])
        resolved = self.db.get_gate(gate2.id)
        self.assertEqual(resolved.status, GateStatus.REJECTED)
        self.assertEqual(
            resolved.details["repin"]["refusal"]["code"], repin.NO_MEASURABLE_IMPROVEMENT
        )
        self.assertIn("short of", resolved.details["repin"]["refusal"]["detail"])

    def test_performance_regression_refuses(self) -> None:
        item = self._item()
        baseline = self._receipt(item.id, measured=True, throughput={"cells": [_cell(1, 100.0)]})
        self._receipt(
            item.id,
            measured=True,
            throughput=self._paired_candidate(baseline.id, tg=80.0),
            quality=self._banded_quality(),
        )
        self._receipt(item.id, measured=False)
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, "ship", details={"recommendation": "ship"}
        )
        self._assert_rejected(gate, repin.NO_MEASURABLE_IMPROVEMENT)


if __name__ == "__main__":
    unittest.main()
