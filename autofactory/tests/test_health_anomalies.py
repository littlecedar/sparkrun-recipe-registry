"""Systemic resolver candidates only count current, matching failures."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
import unittest

from autofactory import health
from autofactory.db import FactoryDB
from autofactory.models import ItemKind, ItemStatus, RunnerKind, Stage, Track


class SystemicCandidateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="health-anomaly-test-"))
        self.db = FactoryDB(str(self.tmp / "factory.db"))
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self, *, stage: Stage, status: ItemStatus, title: str) -> str:
        return self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title=title,
            track=Track.SUPPORT,
            stage=stage,
            status=status,
        ).id

    def _failed_run(self, item_id: str, detail: str) -> None:
        run = self.db.create_stage_run(
            item_id=item_id,
            stage=Stage.VERIFYING,
            attempt=1,
            runner_kind=RunnerKind.SSH_EXEC,
        )
        self.db.finish_stage_run(
            run.id,
            status="failed",
            error_class="boot_failed",
            error_detail=detail,
        )

    def _succeeded_run(self, item_id: str) -> None:
        run = self.db.create_stage_run(
            item_id=item_id,
            stage=Stage.VERIFYING,
            attempt=2,
            runner_kind=RunnerKind.OMP,
        )
        self.db.finish_stage_run(run.id, status="succeeded")

    def _systemic(self) -> list[dict]:
        return [
            candidate
            for candidate in health.resolver_candidates(self.db, now=time.time())
            if candidate["kind"] == "systemic"
        ]

    def test_terminal_and_resolved_failures_do_not_form_a_systemic_case(self) -> None:
        done = self._item(
            stage=Stage.DONE, status=ItemStatus.DONE, title="Finished recipe"
        )
        resolved = self._item(
            stage=Stage.VERIFYING,
            status=ItemStatus.QUEUED,
            title="Recovered recipe",
        )
        detail = (
            "boot_verdict=preflight_failed, oom_verdict=unknown: "
            "BeeGFS snapshot preflight failed: node-30 missing"
        )
        self._failed_run(done, detail)
        self._failed_run(resolved, detail)
        self._succeeded_run(resolved)
        self.assertEqual(self._systemic(), [])

    def test_distinct_failure_details_do_not_share_one_systemic_case(self) -> None:
        first = self._item(
            stage=Stage.VERIFYING, status=ItemStatus.QUEUED, title="First recipe"
        )
        second = self._item(
            stage=Stage.VERIFYING, status=ItemStatus.QUEUED, title="Second recipe"
        )
        self._failed_run(
            first,
            "boot_verdict=preflight_failed, oom_verdict=unknown: "
            "BeeGFS snapshot preflight failed: node-30 missing",
        )
        self._failed_run(
            second,
            "boot_verdict=dead, oom_verdict=unknown: "
            "watchdog verdict=dead: RuntimeError",
        )
        self.assertEqual(self._systemic(), [])

    def test_two_active_items_with_one_failure_form_one_systemic_case(self) -> None:
        first = self._item(
            stage=Stage.VERIFYING, status=ItemStatus.QUEUED, title="First recipe"
        )
        second = self._item(
            stage=Stage.VERIFYING, status=ItemStatus.QUEUED, title="Second recipe"
        )
        detail = (
            "boot_verdict=preflight_failed, oom_verdict=unknown: "
            "BeeGFS snapshot preflight failed: node-30 missing"
        )
        self._failed_run(first, detail)
        self._failed_run(second, detail)
        systemic = self._systemic()
        self.assertEqual(len(systemic), 1)
        self.assertEqual(set(systemic[0]["evidence"]["item_ids"]), {first, second})


if __name__ == "__main__":
    unittest.main()
