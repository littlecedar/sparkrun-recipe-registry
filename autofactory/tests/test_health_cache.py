"""The request path's health read: the last snapshot the supervisor published."""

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
        def sweep(**_: object) -> dict:
            self.sweeps += 1
            return dict(SNAPSHOT)

        self.rt.health_snapshot = sweep  # type: ignore[method-assign]

    def _prime(self) -> None:
        self.rt.refresh_health_cache()

    def test_expired_snapshot_does_not_sweep(self) -> None:
        self.cfg.app.server = ServerConfig(health_cache_s=0.01)
        self._stub_sweep()
        self._prime()
        self.assertEqual(self.sweeps, 1)
        time.sleep(0.05)
        first = self.rt.health_snapshot_cached()
        second = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 1)
        self.assertEqual(first["computed_at"], second["computed_at"])
        self.assertGreater(first["cache_age_s"], 0.01)

    def test_background_refresh_updates_the_served_snapshot(self) -> None:
        self._stub_sweep()
        self._prime()
        primed = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 1)
        # The scheduler's health hook publishes the snapshot it just swept.
        self.rt.supervise_stalls()
        self.assertEqual(self.sweeps, 2)
        served = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 2)
        self.assertNotEqual(served["computed_at"], primed["computed_at"])
        self.assertEqual(served["computed_at"], self.rt._health_computed_wall)

    def test_concurrent_forced_sweeps_share_one_sweep(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def sweep(**_: object) -> dict:
            self.sweeps += 1
            started.set()
            self.assertTrue(release.wait(5.0))
            return dict(SNAPSHOT)

        self.rt.health_snapshot = sweep  # type: ignore[method-assign]
        results: list[dict] = []

        def call() -> None:
            results.append(self.rt.health_snapshot_cached(fresh=True))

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
        self._prime()
        first = self.rt.health_snapshot_cached()
        time.sleep(0.02)
        second = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 1)
        self.assertEqual(first["computed_at"], second["computed_at"])
        self.assertTrue(second["computed_at_iso"].endswith("Z"))
        self.assertGreater(second["cache_age_s"], first["cache_age_s"])

    def test_fresh_bypasses_the_ttl(self) -> None:
        self._stub_sweep()
        self._prime()
        primed = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 1)
        rebuilt = self.rt.health_snapshot_cached(fresh=True)
        self.assertEqual(self.sweeps, 2)
        self.assertNotEqual(rebuilt["computed_at"], primed["computed_at"])
        self.assertTrue(rebuilt["computed_at_iso"].endswith("Z"))
        reused = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 2)
        self.assertEqual(reused["computed_at"], rebuilt["computed_at"])

    def test_cached_and_fresh_snapshots_carry_the_same_fields(self) -> None:
        self._stub_sweep()
        self._prime()
        cached = self.rt.health_snapshot_cached()
        fresh = self.rt.health_snapshot_cached(fresh=True)
        self.assertEqual(set(cached), set(fresh))
        self.assertEqual(set(cached), set(SNAPSHOT) | VOLATILE)
        for key in set(cached) - VOLATILE:
            self.assertEqual(cached[key], fresh[key])

    def test_startup_primes_the_cache_once(self) -> None:
        self._stub_sweep()
        self.rt.start_background_loops(scheduler_interval_s=0, probe_interval_s=0)
        self.assertEqual(self.sweeps, 1)
        self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 1)

    def test_never_primed_cache_serves_a_full_placeholder(self) -> None:
        real = self.rt.health_snapshot()
        self._stub_sweep()
        cold = self.rt.health_snapshot_cached()
        self.assertEqual(self.sweeps, 0)
        self.assertIsNone(cold["computed_at"])
        self.assertIsNone(cold["computed_at_iso"])
        self.assertIsNone(cold["cache_age_s"])
        self.assertEqual(cold["banner"], "health snapshot not yet computed")
        self.assertEqual(set(cold), set(real) | VOLATILE | {"worktree"})
        api = FactoryAPI(self.db, health_provider=self.rt.health_snapshot_cached)
        self.assertEqual(api.handle("GET", "/api/status").status, 200)
        self.assertEqual(api.handle("GET", "/api/health").status, 200)
        self.assertEqual(self.sweeps, 0)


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
