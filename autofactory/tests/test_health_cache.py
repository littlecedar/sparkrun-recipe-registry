"""The request path's health read: one sweep shared for ``[server].health_cache_s``."""

from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from autofactory.api import FactoryAPI
from autofactory.config import OmpConfig, OmpStageBudget, SchedulerConfig, ServerConfig
from autofactory.db import FactoryDB
from autofactory.runtime import FactoryRuntime
from tests.support import make_test_fleet_config

SNAPSHOT = {
    "unhealthy": False,
    "banner": "",
    "queue": {"support_depth": 0, "depth_alert": False},
    "reservations": [],
    "blocking": [],
    "stalled_runs": [],
    "silent_runs": [],
    "starved_items": [],
    "not_yet_admitted_items": [],
    "parked_items": [],
    "stuck_gates": [],
    "worktree": {"state": "clean", "count": 0},
}
VOLATILE = {"computed_at", "computed_at_iso", "cache_age_s"}


def _cfg(tmp: Path, *, health_cache_s: float = 5.0) -> SimpleNamespace:
    paths = SimpleNamespace(
        repo_dir=tmp / "repo",
        state_dir=tmp / "state",
        sessions_dir=tmp / "state" / "sessions",
        workspaces_dir=tmp / "state" / "workspaces",
        receipts_dir=tmp / "state" / "receipts",
    )
    omp = OmpConfig(
        binary="omp",
        default_model="@task",
        stages={"fit": OmpStageBudget(model="@task", max_cost_usd=0.25, max_time_s=42)},
    )
    app = SimpleNamespace(
        paths=paths,
        omp=omp,
        server=ServerConfig(health_cache_s=health_cache_s),
        scheduler=SchedulerConfig(max_parallel_runs=2, discovery_interval_s=0.0),
        sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
        github=SimpleNamespace(gh_binary="gh"),
    )
    return SimpleNamespace(app=app, fleet=make_test_fleet_config())


class HealthCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.cfg = _cfg(self.tmp)
        self.db.sync_nodes_from_fleet(self.cfg.fleet)
        self.rt = FactoryRuntime(
            cfg=self.cfg,
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )
        self.sweeps = 0

    def tearDown(self) -> None:
        self.rt.shutdown()
        self.db.close()
        self._tmp.cleanup()

    def _stub_sweep(self) -> None:
        def sweep() -> dict:
            self.sweeps += 1
            return dict(SNAPSHOT)

        self.rt.health_snapshot = sweep  # type: ignore[method-assign]

    def test_second_call_inside_ttl_reuses_the_sweep(self) -> None:
        self._stub_sweep()
        self.rt.health_snapshot_cached()
        self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 1)

    def test_concurrent_callers_share_one_sweep(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def sweep() -> dict:
            self.sweeps += 1
            started.set()
            self.assertTrue(release.wait(5.0))
            return dict(SNAPSHOT)

        self.rt.health_snapshot = sweep  # type: ignore[method-assign]
        results: list[dict] = []

        def call() -> None:
            results.append(self.rt.health_snapshot_cached())

        first = threading.Thread(target=call)
        first.start()
        self.assertTrue(started.wait(5.0))
        second = threading.Thread(target=call)
        second.start()
        # The sweep is still held, so the second caller can only be waiting.
        time.sleep(0.1)
        self.assertIsNotNone(self.rt._health_sweep)
        self.assertIsNone(self.rt._health_snap)
        release.set()
        first.join(5.0)
        second.join(5.0)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(self.sweeps, 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["computed_at"], results[1]["computed_at"])

    def test_cached_snapshot_carries_its_age(self) -> None:
        self._stub_sweep()
        first = self.rt.health_snapshot_cached()
        time.sleep(0.02)
        second = self.rt.health_snapshot_cached()
        self.assertEqual(first["computed_at"], second["computed_at"])
        self.assertTrue(second["computed_at_iso"].endswith("Z"))
        self.assertGreater(second["cache_age_s"], first["cache_age_s"])

    def test_fresh_bypasses_the_ttl(self) -> None:
        self._stub_sweep()
        self.rt.health_snapshot_cached()
        rebuilt = self.rt.health_snapshot_cached(fresh=True)
        self.assertEqual(self.sweeps, 2)
        self.assertTrue(rebuilt["computed_at_iso"].endswith("Z"))

    def test_cached_and_fresh_snapshots_carry_the_same_fields(self) -> None:
        self._stub_sweep()
        cached = self.rt.health_snapshot_cached()
        fresh = self.rt.health_snapshot_cached(fresh=True)
        self.assertEqual(set(cached), set(fresh))
        self.assertEqual(set(cached), set(SNAPSHOT) | VOLATILE)
        for key in set(cached) - VOLATILE:
            self.assertEqual(cached[key], fresh[key])


class HealthRouteTests(unittest.TestCase):
    """``?fresh=1`` reaches the cached provider; the default read does not."""

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.calls: list[bool] = []
        self.snapshot = dict(SNAPSHOT)

        def provider(*, fresh: bool = False) -> dict:
            self.calls.append(fresh)
            return dict(self.snapshot, computed_at=7.0, cache_age_s=0.0)

        self.api = FactoryAPI(self.db, health_provider=provider)

    def tearDown(self) -> None:
        self.db.close()

    def test_default_read_is_shared_and_fresh_recomputes(self) -> None:
        self.assertEqual(self.api.handle("GET", "/api/health").body["computed_at"], 7.0)
        self.assertEqual(self.calls, [False])
        self.assertEqual(self.api.handle("GET", "/api/health?fresh=1").status, 200)
        self.assertEqual(self.calls, [False, True])

    def test_status_carries_the_snapshot_stamp_and_honours_fresh(self) -> None:
        status = self.api.handle("GET", "/api/status").body
        self.assertEqual(status["health"]["computed_at"], 7.0)
        self.assertEqual(status["health"]["cache_age_s"], 0.0)
        self.api.handle("GET", "/api/status?fresh=1")
        self.assertEqual(self.calls, [False, True])


if __name__ == "__main__":
    unittest.main()
