"""Item envelope overage: one owner-held spend gate only for a genuine overage."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory import estimates, gates
from autofactory.autonomy import AutonomyStore, resolve_owner_gates
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    RunnerKind,
    Stage,
    Track,
)
from autofactory.runtime import FactoryRuntime
from tests.test_runtime import _cfg

_RUN_SEQ = 0


def _item(
    db: FactoryDB,
    stage: Stage,
    *,
    track: Track = Track.PRODUCTION,
    kind: ItemKind = ItemKind.MODEL,
    title: str = "budget item",
):
    return db.create_item(
        kind=kind, title=title, stage=stage, status=ItemStatus.QUEUED, track=track
    )


def _run(
    db: FactoryDB,
    item,
    *,
    stage: Stage,
    started: str,
    finished: str,
    cost: float = 0.0,
):
    global _RUN_SEQ
    _RUN_SEQ += 1
    run_id = f"budget-run-{_RUN_SEQ}"
    db._conn().execute(
        "INSERT INTO stage_runs (id, item_id, stage, attempt, runner_kind, run_kind, "
        "status, started_at, finished_at, cost_usd) "
        "VALUES (?, ?, ?, 1, 'omp', 'stage', 'succeeded', ?, ?, ?)",
        (run_id, item.id, stage.value, started, finished, cost),
    )
    return db.get_stage_run(run_id)


class ItemBudgetGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.rt = FactoryRuntime(
            cfg=_cfg(self.tmp),
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def _budget_gates(self, item):
        return [
            gate
            for gate in self.db.list_gates(item_id=item.id)
            if str((gate.details or {}).get("origin") or "") == "item_budget"
        ]

    def test_within_budget_never_raises_across_repeated_stages(self) -> None:
        item = _item(self.db, Stage.FIT_ASSESSMENT)
        for index in range(3):
            _run(
                self.db,
                item,
                stage=Stage.FIT_ASSESSMENT,
                started=f"2026-12-01T0{index}:00:00.000000Z",
                finished=f"2026-12-01T0{index}:30:00.000000Z",
                cost=0.5,
            )
            self.rt._settle(
                item, SimpleNamespace(ok=True, deferred=False, exec_status="")
            )
        self.assertEqual(self._budget_gates(item), [])
        events = [
            event.event_type
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
        ]
        self.assertNotIn("item.budget_overage", events)

    def test_money_overage_raises_with_exact_numbers(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=2.5,
        )
        _run(
            self.db,
            item,
            stage=Stage.INCLUSION_ASSESSMENT,
            started="2026-12-01T01:00:00.000000Z",
            finished="2026-12-01T01:10:00.000000Z",
            cost=3.0,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gates_opened = self._budget_gates(item)
        self.assertEqual(len(gates_opened), 1)
        gate = gates_opened[0]
        self.assertIs(gate.gate_type, GateType.FAILURE_TRIAGE)
        self.assertIs(gate.status, GateStatus.PENDING)
        details = gate.details
        self.assertEqual(details["boundary"], "spend")
        self.assertEqual(details["decision_kind"], "spend")
        self.assertAlmostEqual(details["measured_usd"], 5.5)
        self.assertAlmostEqual(details["allowed_usd"], 5.25)
        self.assertAlmostEqual(details["over_usd"], 0.25)
        self.assertAlmostEqual(details["over_h"], 0.0)
        self.assertAlmostEqual(details["extension_usd"], 1.0)
        self.assertAlmostEqual(details["extension_h"], 0.5)
        self.assertEqual(details["waiting_stage"], "inclusion_assessment")
        self.assertAlmostEqual(details["cost_usd"], 1.0)
        self.assertIn("$5.50 of $5.25", gate.summary)
        self.assertTrue(details["extension_buys"])
        self.assertTrue(details["on_approval"])
        updated = self.db.get_item(item.id)
        self.assertIs(updated.status, ItemStatus.AWAITING_APPROVAL)

    def test_time_overage_raises(self) -> None:
        item = _item(self.db, Stage.FIT_ASSESSMENT)
        for index in range(5):
            _run(
                self.db,
                item,
                stage=Stage.FIT_ASSESSMENT,
                started=f"2026-12-01T0{index}:00:00.000000Z",
                finished=f"2026-12-01T0{index}:30:00.000000Z",
                cost=0.1,
            )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gates_opened = self._budget_gates(item)
        self.assertEqual(len(gates_opened), 1)
        details = gates_opened[0].details
        self.assertAlmostEqual(details["measured_h"], 2.5)
        self.assertAlmostEqual(details["allowed_h"], 2.0)
        self.assertAlmostEqual(details["over_h"], 0.5)
        self.assertAlmostEqual(details["over_usd"], 0.0)
        self.assertAlmostEqual(details["extension_h"], 0.5)
        self.assertIn(" h of ", gates_opened[0].summary)

    def test_both_exceeded_raises_one_gate_naming_both(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:30:00.000000Z",
            cost=5.5,
        )
        for index in range(5):
            _run(
                self.db,
                item,
                stage=Stage.FIT_ASSESSMENT,
                started=f"2026-12-01T0{index + 1}:00:00.000000Z",
                finished=f"2026-12-01T0{index + 1}:30:00.000000Z",
                cost=0.0,
            )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gates_opened = self._budget_gates(item)
        self.assertEqual(len(gates_opened), 1)
        details = gates_opened[0].details
        self.assertGreater(details["over_usd"], 0)
        self.assertGreater(details["over_h"], 0)
        self.assertIn("$", gates_opened[0].summary)
        self.assertIn(" h of ", gates_opened[0].summary)

    def test_approve_extends_once_and_suppresses_the_repeat(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=8.0,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gate = self._budget_gates(item)[0]
        next_stage, next_status = gates.default_transition(
            gate.gate_type, GateStatus.APPROVED
        )
        self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_stage=next_stage,
            next_item_status=next_status,
        )
        updated = self.db.get_item(item.id)
        self.assertIs(updated.status, ItemStatus.QUEUED)
        budget = updated.spec["budget"]
        self.assertAlmostEqual(budget["usd_extension"], 1.0)
        self.assertAlmostEqual(budget["h_extension"], 0.5)
        self.assertEqual(budget["history"][-1]["gate_id"], gate.id)
        self.assertEqual(budget["answered"]["decision"], "approved")
        self.assertAlmostEqual(estimates.remaining_budget_usd(updated, 8.0), 0.0)
        # Measured has not grown since the answer, so the same overage is not
        # asked again even though the bounded extension does not cover it all.
        self.rt._settle(
            updated, SimpleNamespace(ok=True, deferred=False, exec_status="")
        )
        self.assertEqual(len(self._budget_gates(item)), 1)
        # A later turn that spends again past the extended envelope asks again.
        _run(
            self.db,
            item,
            stage=Stage.INCLUSION_ASSESSMENT,
            started="2026-12-01T02:00:00.000000Z",
            finished="2026-12-01T02:05:00.000000Z",
            cost=1.0,
        )
        updated = self.db.get_item(item.id)
        self.rt._settle(
            updated, SimpleNamespace(ok=True, deferred=False, exec_status="")
        )
        self.assertEqual(len(self._budget_gates(item)), 2)

    def test_decline_retires_and_does_not_re_raise(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=5.5,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gate = self._budget_gates(item)[0]
        next_stage, next_status = gates.rejection_transition(self.db, gate)
        self.db.resolve_gate(
            gate.id,
            GateStatus.REJECTED,
            actor="operator",
            next_item_stage=next_stage,
            next_item_status=next_status,
        )
        updated = self.db.get_item(item.id)
        self.assertIs(updated.status, ItemStatus.RETIRED)
        self.assertEqual(updated.spec["budget"]["answered"]["decision"], "rejected")
        events = [
            event.event_type
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
        ]
        self.assertIn("item.budget_declined", events)
        self.assertNotIn("item.budget_extended", events)

    def test_no_duplicate_while_pending(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=5.5,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        self.assertEqual(len(self._budget_gates(item)), 1)
        # While the gate is pending the item is awaiting approval; a second
        # settle must not even attempt another ask.
        with mock.patch.object(gates, "open_budget_overage_gate") as opener:
            self.rt._settle(
                self.db.get_item(item.id),
                SimpleNamespace(ok=True, deferred=False, exec_status=""),
            )
            opener.assert_not_called()
        self.assertEqual(len(self._budget_gates(item)), 1)
        raises = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.budget_overage"
        ]
        self.assertEqual(len(raises), 1)

    def test_resolver_never_auto_approves_the_overage_gate(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=5.5,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gate = self._budget_gates(item)[0]
        store = AutonomyStore(self.tmp / "gate-autonomy.json")
        report = resolve_owner_gates(
            self.db, store.resolve(), store.resolve_classes()
        )
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        reasons = [row["reason"] for row in report["skipped"]]
        self.assertIn("item budget overage is the operator's decision", reasons)
        # Repeated passes record the stable skip once.
        resolve_owner_gates(self.db, store.resolve(), store.resolve_classes())
        skips = [
            event
            for event in self.db.list_recent_events(entity_type="gate", entity_id=gate.id)
            if event.event_type == "gate.auto_resolve_skipped"
        ]
        self.assertEqual(len(skips), 1)

    def test_settle_wires_the_check_to_the_stage_transition(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=5.5,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        self.assertEqual(len(self._budget_gates(item)), 1)
        # A terminal item never earns the ask.
        done = self.db.create_item(
            kind=ItemKind.MODEL,
            title="finished",
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        _run(
            self.db,
            done,
            stage=Stage.INCLUSION_ASSESSMENT,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=9.0,
        )
        self.rt._settle(done, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        self.assertEqual(self._budget_gates(done), [])


if __name__ == "__main__":
    unittest.main()
