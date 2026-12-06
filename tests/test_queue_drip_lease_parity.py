"""A scheduler lease refuses the drip exactly like a declared window, and for the same reason.

Measured 2026-11-07: these cases once read `tools/queue-drip.py`'s *real* `LOCK_PATHS`, so the
window this checkout legitimately declared made every one of them refuse with rc 3 before their
own lease logic ran. The isolation belongs in the tests rather than in the tool: a lock is a
promise to other sessions and the tool is right to stop for it. What these cases pin is the parity
that isolation would otherwise hide -- a leased host is withheld from the planner with no lock in
sight, and a fleet whose every node is leased refuses with rc 3 and the holder's own reason, never
with an empty plan. Since the campaign retired, the lease source is autofactoryd's `GET /api/fleet`
and a fake daemon serves it.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "queue_drip_parity", Path(__file__).resolve().parent.parent / "tools" / "queue-drip.py")
drip = importlib.util.module_from_spec(_spec)
sys.modules["queue_drip_parity"] = drip
_spec.loader.exec_module(drip)


def config(tmp: str, body: str) -> Path:
    path = Path(tmp) / "fleet.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def serve(test: unittest.TestCase, leases: list[dict]) -> str:
    """A fake autofactoryd answering `GET /api/fleet` with `leases`; returns its base URL."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            raw = json.dumps({"nodes": [], "leases": leases,
                              "fence_audit_log": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def lease(hosts, holder: str = "w1", expires_in: float = 600) -> list[dict]:
    return [{"id": "arm@1", "holder": holder, "purpose": "lease", "permanent": False,
             "node_ids": list(hosts), "expires_at": time.time() + expires_in}]


class LeaseParity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        # No real lock: these cases are about the lease gate, and a checkout may be declaring a
        # window while a scheduler holds hosts -- exactly the state this file was written in.
        self.lock = self.dir / "fleet-window.lock"
        original_lock_paths = drip.LOCK_PATHS
        self.addCleanup(setattr, drip, "LOCK_PATHS", original_lock_paths)
        drip.LOCK_PATHS = (self.lock,)
        original_ledger = drip.LEDGER
        self.addCleanup(setattr, drip, "LEDGER", original_ledger)
        drip.LEDGER = self.dir / "fleet-leases.json"
        self.planned = []
        original_plan = drip.plan_pass

        def fake_plan(cfg, busy=frozenset(), nodes=None):
            self.planned.append(list(nodes or []))
            return []

        self.addCleanup(setattr, drip, "plan_pass", original_plan)
        drip.plan_pass = fake_plan

    def run_drip(self, research: str, url: str = "", *extra: str):
        cfg = config(self.tmp.name, research)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = drip.main(["--config", str(cfg), "--state", str(self.dir / "state.json"),
                            "--factory-url", url, "--once", "--dry-run", *extra])
        return rc, out.getvalue()

    def test_every_node_leased_refuses_just_as_a_declared_window_does(self):
        rc, _out = self.run_drip("research:\n  - node-a\n")
        self.assertEqual((rc, self.planned[-1]), (0, ["node-a"]), "baseline: a free node is planned")

        self.lock.write_text("session: someone\n", encoding="utf-8")
        rc_lock, out_lock = self.run_drip("research:\n  - node-a\n")
        self.lock.unlink()
        before = len(self.planned)

        url = serve(self, lease(["node-a"]))
        rc_lease, out_lease = self.run_drip("research:\n  - node-a\n", url)

        self.assertEqual((rc_lock, rc_lease), (3, 3), "a lease refuses like a lock, not with a plan")
        self.assertIn("open-ended", out_lock)
        self.assertIn("every node this session may use is held", out_lease)
        self.assertIn("lease arm@1 held by w1", out_lease)
        self.assertNotIn("lease", out_lock, "the lock names itself and no scheduler")
        self.assertEqual(len(self.planned), before, "a refused fleet is never handed to the planner")

    def test_a_leased_host_never_reaches_the_planner(self):
        url = serve(self, lease(["node-a"]))
        rc, out = self.run_drip("research:\n  - node-a\n  - node-c\n", url)
        self.assertEqual(rc, 0)
        self.assertEqual(self.planned[-1], ["node-c"], "the leased host must not be offered")
        self.assertIn("lease arm@1 held by w1", out)


if __name__ == "__main__":
    unittest.main()
