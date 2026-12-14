"""Item allowance: every card carries its own budget and only a genuine overage asks."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory import estimates, gates
from autofactory.api import FactoryAPI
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
    spec: dict | None = None,
    status: ItemStatus = ItemStatus.QUEUED,
):
    return db.create_item(
        kind=kind,
        title=title,
        stage=stage,
        status=status,
        track=track,
        spec=spec,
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

    def test_new_item_gets_the_default_allowance_for_every_kind(self) -> None:
        rows = (
            (ItemKind.MODEL, Track.DISCOVERY, Stage.INTAKE_NEW),
            (ItemKind.MODEL, Track.SUPPORT, Stage.BACKLOG),
            (ItemKind.MERGE_PR, Track.SUPPORT, Stage.BACKLOG),
        )
        for kind, track, stage in rows:
            item = _item(self.db, stage, track=track, kind=kind, title=f"{kind.value} card")
            budget = item.spec["budget"]
            self.assertEqual(budget["allowed_h"], 12.0)
            self.assertEqual(budget["allowed_usd"], 3.0)

    def test_explicit_spec_budget_wins_over_the_default(self) -> None:
        item = _item(
            self.db,
            Stage.FIT_ASSESSMENT,
            spec={"budget": {"allowed_h": 40.0, "allowed_usd": 10.0}},
        )
        budget = item.spec["budget"]
        self.assertEqual(budget["allowed_h"], 40.0)
        self.assertEqual(budget["allowed_usd"], 10.0)

    def test_config_default_and_live_document_feed_creation(self) -> None:
        db = FactoryDB(
            ":memory:",
            item_budget_defaults={"allowed_h": 6.0, "allowed_usd": 2.0},
        )
        self.addCleanup(db.close)
        db.initialize()
        first = db.create_item(kind="model", title="config default")
        self.assertEqual(first.spec["budget"]["allowed_h"], 6.0)
        self.assertEqual(first.spec["budget"]["allowed_usd"], 2.0)
        db.item_budget_provider = lambda: {"allowed_h": 8.0, "allowed_usd": 5.0}
        second = db.create_item(kind="model", title="document default")
        self.assertEqual(second.spec["budget"]["allowed_h"], 8.0)
        self.assertEqual(second.spec["budget"]["allowed_usd"], 5.0)

    def test_no_explicit_budget_falls_back_to_the_derived_base(self) -> None:
        production = _item(self.db, Stage.FIT_ASSESSMENT)
        production = self.db.update_item(production.id, spec={})
        # The production ladder's derived base is its four pipeline stages.
        self.assertAlmostEqual(estimates.budget_usd(production), 4.25)
        self.assertAlmostEqual(estimates.time_envelope_s(production), 5400.0)
        support = _item(self.db, Stage.BACKLOG, track=Track.SUPPORT)
        support = self.db.update_item(support.id, spec={})
        self.assertAlmostEqual(estimates.budget_usd(support), 3.75)
        self.assertAlmostEqual(estimates.time_envelope_s(support), 7200.0)

    def test_money_overage_uses_the_item_ceiling(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=3.5,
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
        self.assertAlmostEqual(details["measured_usd"], 3.5)
        self.assertAlmostEqual(details["allowed_usd"], 3.0)
        self.assertAlmostEqual(details["over_usd"], 0.5)
        self.assertAlmostEqual(details["over_h"], 0.0)
        self.assertAlmostEqual(details["extension_usd"], 1.0)
        self.assertAlmostEqual(details["extension_h"], 0.5)
        self.assertEqual(details["waiting_stage"], "inclusion_assessment")
        self.assertAlmostEqual(details["cost_usd"], 1.0)
        self.assertIn("$3.50 of $3.00", gate.summary)
        self.assertTrue(details["extension_buys"])
        self.assertTrue(details["on_approval"])
        updated = self.db.get_item(item.id)
        self.assertIs(updated.status, ItemStatus.AWAITING_APPROVAL)

    def test_explicit_budget_below_the_derived_base_is_the_ceiling(self) -> None:
        # The production stage base sums to $5.25; an explicit $3 must still win.
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 12.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=3.01,
        )
        self.assertAlmostEqual(estimates.budget_usd(item), 3.0)
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gate = self._budget_gates(item)[0]
        self.assertAlmostEqual(gate.details["allowed_usd"], 3.0)
        self.assertAlmostEqual(gate.details["over_usd"], 0.01)

    def test_time_overage_uses_the_item_ceiling(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.FIT_ASSESSMENT,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T06:00:00.000000Z",
            cost=0.1,
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T06:00:00.000000Z",
            finished="2026-12-01T12:30:00.000000Z",
            cost=0.1,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gates_opened = self._budget_gates(item)
        self.assertEqual(len(gates_opened), 1)
        details = gates_opened[0].details
        self.assertAlmostEqual(details["measured_h"], 12.5)
        self.assertAlmostEqual(details["allowed_h"], 12.0)
        self.assertAlmostEqual(details["over_h"], 0.5)
        self.assertAlmostEqual(details["over_usd"], 0.0)
        self.assertAlmostEqual(details["extension_h"], 0.5)
        self.assertIn(" h of ", gates_opened[0].summary)

    def test_both_exceeded_raises_one_gate_naming_both(self) -> None:
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        _run(
            self.db,
            item,
            stage=Stage.FIT_ASSESSMENT,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T13:00:00.000000Z",
            cost=4.0,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gates_opened = self._budget_gates(item)
        self.assertEqual(len(gates_opened), 1)
        details = gates_opened[0].details
        self.assertAlmostEqual(details["measured_usd"], 4.0)
        self.assertAlmostEqual(details["allowed_usd"], 3.0)
        self.assertGreater(details["over_usd"], 0)
        self.assertGreater(details["over_h"], 0)
        self.assertIn("$", gates_opened[0].summary)
        self.assertIn(" h of ", gates_opened[0].summary)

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
        self.assertEqual(budget["allowed_usd"], 3.0)
        self.assertEqual(budget["allowed_h"], 12.0)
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
            cost=4.0,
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
            cost=4.0,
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
            cost=4.0,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gate = self._budget_gates(item)[0]
        store = AutonomyStore(self.tmp / "gate-autonomy.json")
        report = resolve_owner_gates(self.db, store.resolve(), store.resolve_classes())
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
            cost=4.0,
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

    def test_api_budget_write_is_the_gate_ceiling(self) -> None:
        api = FactoryAPI(self.db, state_dir=self.tmp)
        item = _item(self.db, Stage.INCLUSION_ASSESSMENT)
        response = api.handle(
            "POST",
            f"/api/items/{item.id}/budget",
            {
                "allowed_h": 3.0,
                "allowed_usd": 1.0,
                "actor": "operator",
                "note": "tight card",
            },
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["item"]["spec"]["budget"]["allowed_h"], 3.0)
        self.assertEqual(response.body["item"]["spec"]["budget"]["allowed_usd"], 1.0)
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == "item.budget_set"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "operator")
        self.assertEqual(events[0].payload["before"]["allowed_usd"], 3.0)
        self.assertEqual(events[0].payload["after"]["allowed_usd"], 1.0)
        self.assertEqual(events[0].payload["note"], "tight card")
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T00:10:00.000000Z",
            cost=1.01,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        gate = self._budget_gates(item)[0]
        self.assertAlmostEqual(gate.details["allowed_usd"], 1.0)
        self.assertAlmostEqual(gate.details["allowed_h"], 3.0)

    def test_api_budget_write_rejects_a_bad_field_and_keeps_the_old_pair(self) -> None:
        api = FactoryAPI(self.db, state_dir=self.tmp)
        item = _item(self.db, Stage.FIT_ASSESSMENT)
        for payload, field in (
            ({"allowed_h": 0, "allowed_usd": 1}, "allowed_h"),
            ({"allowed_h": 4, "allowed_usd": -1}, "allowed_usd"),
        ):
            response = api.handle(
                "POST", f"/api/items/{item.id}/budget", {**payload, "actor": "operator"}
            )
            self.assertEqual(response.status, 400)
            self.assertIn(field, response.body["detail"])
        self.assertEqual(self.db.get_item(item.id).spec["budget"]["allowed_h"], 12.0)
        self.assertEqual(self.db.get_item(item.id).spec["budget"]["allowed_usd"], 3.0)


if __name__ == "__main__":
    unittest.main()
