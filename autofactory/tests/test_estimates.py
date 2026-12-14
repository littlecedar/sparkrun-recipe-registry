"""Estimates: recorded hours/cost with interrupted runs excluded and budgets capped."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from autofactory import estimates
from autofactory.models import RunnerKind, Stage, StageRun, Track


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class _RunDB:
    def __init__(self, runs: list[StageRun]) -> None:
        self.runs = runs

    def list_stage_runs(self, *, item_id: str | None = None) -> list[StageRun]:
        return list(self.runs)


class EstimateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def _run(
        self,
        *,
        stage: Stage,
        seconds: float,
        status: str = "succeeded",
        cost: float = 0.0,
    ) -> StageRun:
        return StageRun(
            id=f"run-{seconds}-{status}",
            item_id="item-1",
            stage=stage,
            attempt=1,
            runner_kind=RunnerKind.OMP,
            run_kind="stage",
            status=status,
            started_at=_iso(self.start),
            finished_at="" if status == "running" else _iso(
                self.start + timedelta(seconds=seconds)
            ),
            cost_usd=cost,
        )

    def test_run_seconds_excludes_interrupted_and_never_caps_elapsed(self) -> None:
        interrupted = self._run(
            stage=Stage.DISCOVERY, seconds=172800, status="interrupted"
        )
        self.assertEqual(estimates.run_seconds(interrupted), 0.0)
        short = self._run(stage=Stage.DISCOVERY, seconds=600)
        self.assertEqual(estimates.run_seconds(short), 600.0)
        # The card's own allowance bounds time; a per-stage cap would make a
        # 12 h budget unreachable when every stage is measured at 30 minutes.
        long = self._run(stage=Stage.DISCOVERY, seconds=10000)
        self.assertEqual(estimates.run_seconds(long), 10000.0)

    def test_the_budget_store_feeds_the_derived_allowance(self) -> None:
        class Store:
            def resolve_step(self, stage: str):
                return {
                    "max_cost_usd": {"value": 10.0, "source": f"step:{stage}"},
                    "max_time_s": {"value": 3600, "source": f"step:{stage}"},
                }

        item = SimpleNamespace(id="item-1", track=Track.SUPPORT, spec={})
        self.assertEqual(estimates.budget_usd(item), 3.75)
        self.assertEqual(estimates.budget_usd(item, Store()), 40.0)
        self.assertEqual(estimates.time_envelope_s(item, Store()), 4 * 3600.0)
        usd, seconds, stage = estimates.next_stage_budget(
            SimpleNamespace(track=Track.SUPPORT, stage=Stage.AUTHORING), Store()
        )
        self.assertEqual((usd, seconds, stage), (10.0, 3600.0, Stage.AUTHORING))

    def test_item_budget_prefers_the_explicit_spec_pair(self) -> None:
        item = SimpleNamespace(
            id="item-1",
            track=Track.PRODUCTION,
            spec={"budget": {"allowed_h": 3.0, "allowed_usd": 1.0}},
        )
        self.assertEqual(
            estimates.item_budget(item), {"allowed_usd": 1.0, "allowed_h": 3.0}
        )
        self.assertEqual(estimates.budget_usd(item), 1.0)
        self.assertEqual(estimates.time_envelope_s(item), 3 * 3600.0)

    def test_item_budget_falls_back_to_the_derived_track_base(self) -> None:
        production = SimpleNamespace(id="item-1", track=Track.PRODUCTION, spec={})
        support = SimpleNamespace(id="item-2", track=Track.SUPPORT, spec={})
        self.assertEqual(
            estimates.item_budget(production),
            # The production ladder no longer carries the discovery review step;
            # a promoted card's remaining work is the four pipeline stages.
            {"allowed_usd": 4.25, "allowed_h": 1.5},
        )
        self.assertEqual(
            estimates.item_budget(support),
            {"allowed_usd": 3.75, "allowed_h": 2.0},
        )

    def test_default_backfill_planner_restores_replaced_extensions(self) -> None:
        bulk = SimpleNamespace(
            id="item-1",
            track=Track.SUPPORT,
            spec={
                "budget": {
                    "h_extension": 10.0,
                    "usd_extension": 0.0,
                    "history": [
                        {"prior_h_extension": 0.5, "prior_usd_extension": 0.75}
                    ],
                }
            },
        )
        self.assertEqual(
            estimates.default_budget_backfill(bulk, 12.0, 3.0),
            {
                "allowed_h": 12.0,
                "allowed_usd": 3.0,
                "h_extension": 0.5,
                "usd_extension": 0.75,
            },
        )
        settled = SimpleNamespace(
            spec={
                "budget": {
                    "allowed_h": 12.0,
                    "allowed_usd": 3.0,
                    "h_extension": 0.5,
                    "usd_extension": 0.75,
                    "history": [
                        {
                            "allowed_h": 12.0,
                            "allowed_usd": 3.0,
                            "new_allowed_h": 12.0,
                            "new_allowed_usd": 3.0,
                            "new_h_extension": 0.5,
                            "new_usd_extension": 0.75,
                        }
                    ],
                }
            }
        )
        self.assertIsNone(estimates.default_budget_backfill(settled, 12.0, 3.0))
        # A later gate approval is newer history: the pair is settled and the
        # approved extension stays, so there is nothing to write.
        approved = SimpleNamespace(
            spec={
                "budget": {
                    "allowed_h": 12.0,
                    "allowed_usd": 3.0,
                    "history": [{"gate_id": "gate-1", "usd": 0.5, "h": 0.25}],
                }
            }
        )
        self.assertIsNone(estimates.default_budget_backfill(approved, 12.0, 3.0))

    def test_item_totals_and_remaining_budget(self) -> None:
        runs = [
            self._run(stage=Stage.DISCOVERY, seconds=600, cost=0.25),
            self._run(stage=Stage.FIT_ASSESSMENT, seconds=1200, cost=0.10),
            self._run(stage=Stage.DISCOVERY, seconds=90000, status="interrupted"),
        ]
        item = SimpleNamespace(id="item-1", estimate_h=2.5, track=Track.PRODUCTION)
        totals = estimates.item_totals(_RunDB(runs), item)
        self.assertEqual(totals["estimate_h"], 2.5)
        self.assertEqual(totals["recorded_h"], 0.5)
        self.assertEqual(totals["recorded_usd"], 0.35)
        # Production envelope: 1.0 + 0.75 + 2.5 + 1.0 (+0 performance) = 5.25.
        self.assertAlmostEqual(totals["remaining_budget_usd"], 3.9)
        self.assertEqual(totals["runs"], 3)

    def test_sum_totals_and_estimate_line(self) -> None:
        sums = estimates.sum_totals(
            [
                {"estimate_h": 1.0, "recorded_h": 0.25, "recorded_usd": 0.5},
                {"estimate_h": 3.0, "recorded_h": 0.75, "recorded_usd": 1.5},
            ]
        )
        self.assertEqual(
            sums,
            {"count": 2, "estimate_h": 4.0, "recorded_h": 1.0, "recorded_usd": 2.0},
        )
        line = estimates.estimate_line({**sums, "remaining_budget_usd": 3.0})
        self.assertIn("Est 4.0 h", line)
        self.assertIn("recorded 1.00 h", line)
        self.assertIn("$2.00 spent", line)
        self.assertIn("$3.00 left", line)


if __name__ == "__main__":
    unittest.main()
