"""Item allowance: an overage extends inside the ceiling or ends the card, never a gate."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory import estimates, gates
from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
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


class _Steps:
    """A levels document stand-in: one step row, so the ceiling is known."""

    def __init__(self, hours: float, usd: float = 0.0):
        self.hours = hours
        self.usd = usd

    def resolve_step(self, stage: str):
        return {
            "max_cost_usd": {"value": self.usd, "source": "test"},
            "max_time_s": {"value": self.hours * 3600.0, "source": "test"},
        }


class ItemBudgetTests(unittest.TestCase):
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

    def _events(self, item, event_type: str):
        return [
            event
            for event in self.db.list_recent_events(entity_type="item", entity_id=item.id)
            if event.event_type == event_type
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

    def test_overage_inside_the_ceiling_extends_and_records_the_grant(self) -> None:
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T01:12:00.000000Z",
            cost=0.5,
        )
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        updated = self.db.get_item(item.id)
        self.assertIs(updated.status, ItemStatus.QUEUED)
        budget = updated.spec["budget"]
        step_usd, step_s, _stage = estimates.next_stage_budget(item, self.rt.budget_store)
        # The grant covers the measured 1.2h plus the waiting step's declared time.
        self.assertAlmostEqual(1.0 + budget["h_extension"], 1.2 + step_s / 3600.0, places=3)
        self.assertEqual(budget["usd_extension"], 0.0)
        # Never a gate: the item is not awaiting approval for its own budget.
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        extended = self._events(item, "item.budget_extended")
        self.assertEqual(len(extended), 1)
        self.assertTrue(extended[0].payload["automatic"])
        self.assertAlmostEqual(
            extended[0].payload["extension_h"], 1.2 + step_s / 3600.0 - 1.0, places=3
        )
        self.assertEqual(self._events(item, "item.budget_overage"), [])

    def test_overage_past_the_ceiling_retires_with_a_recorded_verdict(self) -> None:
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T03:00:00.000000Z",
            cost=0.5,
        )
        # The ceiling is the 1.0h allowance plus the track's declared steps; 3.0h
        # plus the next step is past it.
        ceiling = estimates.item_ceiling(item, self.rt.budget_store)
        _usd, step_s, _stage = estimates.next_stage_budget(item, self.rt.budget_store)
        self.assertGreater(3.0 + step_s / 3600.0, ceiling["ceiling_h"])
        self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        retired = self.db.get_item(item.id)
        self.assertEqual((retired.stage, retired.status), (Stage.RETIRED, ItemStatus.RETIRED))
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        verdicts = self._events(item, "item.budget_exhausted")
        self.assertEqual(len(verdicts), 1)
        payload = verdicts[0].payload
        self.assertAlmostEqual(payload["measured_h"], 3.0)
        self.assertAlmostEqual(payload["ceiling_h"], ceiling["ceiling_h"])
        self.assertIn("ceiling", payload["reason"])
        self.assertEqual(self._events(item, "item.budget_extended"), [])

    def test_the_ceiling_follows_the_live_step_rows(self) -> None:
        """Raising the levels step row turns the same overage into an extension."""
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T03:00:00.000000Z",
            cost=0.5,
        )
        wide = _Steps(hours=5.0)
        # allowance 1.0h + three declared production steps (5.0h each)
        self.assertAlmostEqual(estimates.item_ceiling(item, wide)["ceiling_h"], 16.0)
        overage = estimates.budget_overage(self.db, item, store=wide)
        settled = gates.settle_budget_overage(
            self.db, item, overage, store=wide, actor="test"
        )
        self.assertEqual(settled["action"], "extended")
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)

    def test_within_budget_never_extends_or_asks(self) -> None:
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
        self.assertEqual(self.db.list_gates(item_id=item.id), [])
        self.assertEqual(self._events(item, "item.budget_extended"), [])
        self.assertEqual(self._events(item, "item.budget_exhausted"), [])

    def test_terminal_item_never_earns_a_budget_settlement(self) -> None:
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
        self.assertIs(self.db.get_item(done.id).status, ItemStatus.DONE)
        self.assertEqual(self._events(done, "item.budget_exhausted"), [])

    def test_mutation_control_a_raised_ceiling_extends_what_retires(self) -> None:
        """With the ceiling check removed (ceiling huge), the same card extends."""
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T03:00:00.000000Z",
            cost=0.5,
        )
        huge = {"ceiling_usd": 1e6, "ceiling_h": 1e6}
        with mock.patch.object(estimates, "item_ceiling", return_value=huge):
            self.rt._settle(item, SimpleNamespace(ok=True, deferred=False, exec_status=""))
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        self.assertEqual(len(self._events(item, "item.budget_extended")), 1)
        self.assertEqual(self._events(item, "item.budget_exhausted"), [])

    def test_legacy_item_budget_gate_settles_and_leaves_the_inbox(self) -> None:
        """A pending legacy overage card is extended or retired, then voided."""
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T01:12:00.000000Z",
            cost=0.5,
        )
        legacy = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Item budget exceeded for legacy card",
            details={
                "stage": item.stage.value,
                "origin": "item_budget",
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "Approve a bounded extension?",
            },
            actor="runtime",
            pause_item=True,
        )
        self.assertIs(legacy.status, GateStatus.PENDING)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        report = gates.reconcile_gate_lifecycle(self.db, dry_run=False, actor="test")
        rows = [row for row in report["budget"] if row["gate_id"] == legacy.id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "extended")
        self.assertIs(self.db.get_gate(legacy.id).status, GateStatus.REJECTED)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.QUEUED)
        budget = self.db.get_item(item.id).spec["budget"]
        self.assertGreater(budget["h_extension"], 0.0)
        # Idempotent: the card is gone, a second pass writes nothing new.
        again = gates.reconcile_gate_lifecycle(self.db, dry_run=False, actor="test")
        self.assertEqual([row for row in again["budget"] if row["gate_id"] == legacy.id], [])

    def test_legacy_item_budget_gate_past_the_ceiling_retires(self) -> None:
        item = _item(
            self.db,
            Stage.INCLUSION_ASSESSMENT,
            spec={"budget": {"allowed_h": 1.0, "allowed_usd": 3.0}},
        )
        _run(
            self.db,
            item,
            stage=Stage.PRE_PRODUCTION,
            started="2026-12-01T00:00:00.000000Z",
            finished="2026-12-01T03:00:00.000000Z",
            cost=0.5,
        )
        legacy = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Item budget exceeded for legacy card",
            details={
                "stage": item.stage.value,
                "origin": "item_budget",
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "Approve a bounded extension?",
            },
            actor="runtime",
            pause_item=True,
        )
        report = gates.reconcile_gate_lifecycle(self.db, dry_run=False, actor="test")
        rows = [row for row in report["budget"] if row["gate_id"] == legacy.id]
        self.assertEqual(rows[0]["action"], "retired")
        self.assertEqual(
            (self.db.get_item(item.id).stage, self.db.get_item(item.id).status),
            (Stage.RETIRED, ItemStatus.RETIRED),
        )
        self.assertIs(self.db.get_gate(legacy.id).status, GateStatus.REJECTED)
        self.assertEqual(len(self._events(item, "item.budget_exhausted")), 1)

    def test_api_budget_write_is_the_item_allowance(self) -> None:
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


if __name__ == "__main__":
    unittest.main()
