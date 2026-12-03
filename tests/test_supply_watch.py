"""Guards for tools/supply-watch.py: size the bootable line against the claimable fleet.

Run: python3 -m unittest tests.test_supply_watch
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "supply-watch.py"


def _load():
    spec = importlib.util.spec_from_file_location("supply_watch", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["supply_watch"] = module
    spec.loader.exec_module(module)
    return module


sw = _load()


def row(tid, state="backlogged", **over):
    base = {"id": tid, "title": tid, "estimate_h": 2.0, "state": state, "node_cost": "single",
            "model": "", "notes": "n", "provenance": "p", "blocks": [], "blocked_by": []}
    base.update(over)
    return base


class Decision(unittest.TestCase):
    def test_eligible_requires_cost_shape_and_provenance(self):
        self.assertTrue(sw.eligible(row("a")))
        for over in ({"estimate_h": 0.0}, {"node_cost": ""}, {"provenance": ""}):
            self.assertFalse(sw.eligible(row("a", **over)), over)

    def test_lightest_rows_are_promoted_until_the_fleet_is_covered(self):
        tasks = [row("heavy", estimate_h=9.0), row("light", estimate_h=1.0, node_cost="pair"),
                 row("mid", estimate_h=2.0)]
        picked = sw.promote_plan(tasks, claimable=2)
        self.assertEqual([t["id"] for t in picked], ["light"])

    def test_preparing_rows_count_so_a_second_run_promotes_nothing(self):
        tasks = [row("a", state="authoring", claimed_by="repair", claimed_at="x")]
        self.assertEqual(sw.promote_plan(tasks, claimable=1), [])

    def test_bootable_queued_rows_count(self):
        tasks = [row("q", state="queued", recipe="recipes/lane/a.yaml", tp=1,
                     evidence="receipts/q.md")]
        self.assertEqual(sw.promote_plan(tasks, claimable=1), [])


class Cli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        (self.repo / "tools").mkdir()
        (self.repo / "mad-science").mkdir()
        (self.repo / ".local").mkdir()
        for name in ("task-queue.py", "queue-drip.py"):
            shutil.copy(ROOT / "tools" / name, self.repo / "tools" / name)
        self.queue = self.repo / "mad-science" / "queue.json"
        self.fleet = self.repo / ".local" / "fleet.yaml"
        self.fleet.write_text("research:\n  - host-a\n  - host-b\n", encoding="utf-8")
        self.ledger = self.repo / ".local" / "fleet-leases.json"
        self.ledger.write_text('{"leases": [], "fenced": []}\n', encoding="utf-8")
        self.bin = self.repo / "bin"
        self.bin.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text('#!/bin/sh\ncase "$*" in\n'
                       '  *red@host-a*) printf "abc123\\n---\\n1\\n" ;;\n'
                       '  *red@host-b*) printf "\\n---\\n2\\n" ;;\n'
                       'esac\nexit 0\n')
        ssh.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}")

    def write(self, *rows):
        self.queue.write_text(json.dumps({"priority_models": [], "tasks": list(rows)}),
                              encoding="utf-8")

    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-B", str(TOOL), "--repo", str(self.repo),
                               "--file", str(self.queue), "--fleet", str(self.fleet),
                               "--ledger", str(self.ledger),
                               "--campaign-env", str(self.repo / "none.env"), *args],
                              env=self.env, capture_output=True, text=True)

    def test_a_busy_host_is_not_claimable_and_promotion_is_idempotent(self):
        self.write(row("a"), row("b"))
        dry = self.run_tool("--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("would promote a", dry.stdout)
        self.assertEqual(json.loads(self.queue.read_text())["tasks"][0]["state"], "backlogged")
        first = self.run_tool()
        self.assertEqual(first.returncode, 0, first.stderr)
        tasks = json.loads(self.queue.read_text())["tasks"]
        self.assertEqual(tasks[0]["state"], "authoring")
        self.assertEqual(tasks[0]["claimed_by"], "supply-watch")
        self.assertEqual(tasks[1]["state"], "backlogged", "one claimable host, one promotion")
        second = self.run_tool()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("nothing to promote", second.stdout)

    def test_a_host_with_only_exited_containers_is_claimable(self):
        self.write(row("a"), row("b"))
        dry = self.run_tool("--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("host-free: host-b (2 stopped container(s) ignored)", dry.stdout)

    def test_a_host_with_a_running_container_is_not_claimable(self):
        self.write(row("a"))
        dry = self.run_tool("--dry-run")
        self.assertIn("host-a carries 1 running container(s)", dry.stdout + dry.stderr)

    def test_an_unreadable_fleet_promotes_nothing(self):
        self.write(row("a"))
        self.fleet.write_text("research: you-should-not-parse-this\n", encoding="utf-8")
        proc = self.run_tool()
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(self.queue.read_text())["tasks"][0]["state"], "backlogged")
