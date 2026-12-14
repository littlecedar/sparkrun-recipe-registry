"""Fence keepalive: probe, case, restart, guards, recovery.

The fake transport answers the recorded workload, so the real handler, the real
SQLite store and the real resolver dedupe are exercised; nothing touches a
cluster.

Run:
    uv run --project autofactory --frozen --extra web python -B -m unittest \
        discover -s autofactory/tests -t autofactory
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from autofactory import resolver
from autofactory.config import PathsConfig
from autofactory.db import FactoryDB
from autofactory.models import ItemStatus, LeasePurpose, Stage, Track
from autofactory.scheduled import ScheduledContext, handler_registry
from autofactory.ssh import SSHResult
from tests.support import FakeSSHTransport, make_test_fleet_config

HEALTH = "curl -fsS http://127.0.0.1:8000/v1/models"
STOP = "docker stop spark-serve"
START = "docker start spark-serve"
GONE = "docker ps -q -f name=spark-serve"
WORKLOAD = {
    "kind": "container",
    "name": "spark-serve",
    "stop": STOP,
    "gone_check": GONE,
    "start": START,
    "healthy_check": HEALTH,
}
NODE = "node-31"


class Endpoint:
    """One in-memory serve: up/down, counted stop/start, a scripted start rc."""

    def __init__(self):
        self.up = False
        self.starts = 0
        self.stops = 0
        self.start_rc = 0

    def __call__(self, node, command, stdin_text):
        if command == HEALTH:
            return SSHResult(
                node.host, command, 0 if self.up else 7, "",
                "" if self.up else "curl: (7) Failed to connect",
            )
        if command == STOP:
            self.stops += 1
            self.up = False
            return SSHResult(node.host, command, 0, "", "")
        if command == START:
            self.starts += 1
            if self.start_rc == 0:
                self.up = True
            return SSHResult(
                node.host, command, self.start_rc, "",
                "" if self.start_rc == 0 else "cannot start",
            )
        return None


class KeepaliveBase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.transport = FakeSSHTransport(self.fleet)
        self.sim = Endpoint()
        self.transport.add_handler(self.sim)
        self.fence = self.db.create_lease(
            lease_id="fence-aneda",
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=[NODE],
            permanent=True,
            workload="aneda-oea",
            workload_spec=WORKLOAD,
            reason="production serve",
            now=100.0,
        )
        self.clock = 1000.0
        self.paused = False
        self.ctx = ScheduledContext(
            db=self.db,
            state_dir=self.root / "state",
            repo_dir=self.root / "repo",
            remote="origin",
            base_branch="main",
            deployed_head="",
            origin_tip=lambda: "",
            worktree=lambda: {},
            clock=lambda: self.clock,
            paused=lambda: self.paused,
            transport=self.transport,
            cfg=SimpleNamespace(
                app=SimpleNamespace(
                    paths=PathsConfig(
                        repo_dir=self.root / "repo", state_dir=self.root / "state"
                    )
                )
            ),
        )
        self.pass_ = handler_registry()["fence-keepalive"]

    def tearDown(self):
        self._td.cleanup()

    @property
    def case(self):
        return self.db.get_item(resolver.case_id_for(f"fence:{self.fence.id}:health"))


class Healthy(KeepaliveBase):
    def test_a_healthy_endpoint_files_nothing_and_starts_nothing(self):
        self.sim.up = True
        result = self.pass_(self.ctx)
        self.assertEqual(result.outcome, "ok")
        self.assertEqual(self.sim.starts, 0)
        self.assertEqual(self.sim.stops, 0)
        self.assertIsNone(self.case)


class Restart(KeepaliveBase):
    def test_one_failure_files_one_case_and_one_start_then_recovery_closes_it(self):
        self.sim.up = False
        self.pass_(self.ctx)
        self.assertEqual(self.sim.stops, 1)
        self.assertEqual(self.sim.starts, 1)
        case = self.case
        self.assertIsNotNone(case)
        self.assertEqual(case.track, Track.SUPPORT)
        evidence = case.spec["resolver_case"]["evidence"][0]
        self.assertEqual(evidence["probe"]["rc"], 7)
        self.assertIn("bundle", evidence)
        self.clock += 60
        self.pass_(self.ctx)
        self.assertEqual(self.sim.starts, 1)
        self.assertEqual(self.db.get_item(case.id).stage, Stage.RETIRED)

    def test_a_second_tick_while_a_start_is_in_flight_starts_nothing(self):
        self.sim.up = False
        state = {
            "fences": {
                self.fence.id: {
                    "inflight_at": self.clock - 10,
                    "attempts": [],
                    "next_at": 0.0,
                    "blocked": "",
                    "case": "",
                }
            }
        }
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        (self.root / "state" / "fence-keepalive.json").write_text(json.dumps(state))
        self.pass_(self.ctx)
        self.assertEqual(self.sim.starts, 0)
        self.assertEqual(self.sim.stops, 0)

    def test_three_failed_starts_block_the_case_and_a_recovery_closes_it(self):
        self.sim.up = False
        self.sim.start_rc = 1
        for delay in (0.0, 61.0, 301.0, 901.0):
            self.clock += delay
            self.pass_(self.ctx)
        self.assertEqual(self.sim.starts, 3)
        case = self.db.get_item(self.case.id)
        self.assertEqual(case.status, ItemStatus.BLOCKED)
        self.clock += 901
        self.pass_(self.ctx)
        self.assertEqual(self.sim.starts, 3)
        self.sim.up = True
        self.sim.start_rc = 0
        self.clock += 60
        self.pass_(self.ctx)
        self.assertEqual(self.db.get_item(case.id).stage, Stage.RETIRED)

    def test_the_queue_pause_blocks_a_restart(self):
        self.sim.up = False
        self.paused = True
        self.pass_(self.ctx)
        self.assertEqual(self.sim.starts, 0)
        self.assertIsNotNone(self.case)


if __name__ == "__main__":
    unittest.main()
