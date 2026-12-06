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

    def test_run_seconds_excludes_interrupted_and_caps_at_budget(self) -> None:
        interrupted = self._run(
            stage=Stage.DISCOVERY, seconds=172800, status="interrupted"
        )
        self.assertEqual(estimates.run_seconds(interrupted), 0.0)
        short = self._run(stage=Stage.DISCOVERY, seconds=600)
        self.assertEqual(estimates.run_seconds(short), 600.0)
        long = self._run(stage=Stage.DISCOVERY, seconds=10000)
        self.assertEqual(estimates.run_seconds(long), 1800.0)
        unbudgeted = self._run(stage=Stage.DONE, seconds=10000)
        self.assertEqual(estimates.run_seconds(unbudgeted), 10000.0)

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
        self.assertAlmostEqual(totals["remaining_budget_usd"], 4.9)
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
