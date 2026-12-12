# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guards for tools/fleet-fence.py -- the operator's fence, and the refusals around it.

Run:
    uv run python -B -m unittest tests.test_fleet_fence -v

Stdlib only, no cluster.  A fake `autofactoryd` (stdlib `http.server` on port 0) answers
`GET /api/fleet`, `POST /api/fences` and `DELETE /api/fences` from a per-test state dict, so
these cases pin the exact request the tool sends and prove it never writes local state itself.

What is pinned:

* `fence` refuses an unknown node and a missing workload/reason before any write, then
  `POST /api/fences` with the daemon's own node ids, workload, reason and actor;
* `fence` sends the minted `X-Autofactory-Operator` token from a human terminal and no token
  from a piped session, so the daemon records operator-class or agent-class intent;
* `release` refuses a subset of a multi-host fence and a `production` fence without `--force`,
  then `DELETE /api/fences` with the exact node set; the audit reason and `force` travel;
* a daemon that answers non-2xx, is unreachable, or is not configured at all is a refusal (2) —
  the negative control proves a failed write adds no fence and leaves the checkout untouched;
* `check` is 3 for a fenced node, 0 for a free one, 2 when the daemon cannot be read;
* `list` reports the daemon's fences and leases plus the window lock and the fleet file, one row
  per node with the state every scheduler sees.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "fleet-fence.py"


def _load():
    spec = importlib.util.spec_from_file_location("fleet_fence", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["fleet_fence"] = module  # dash-named tool convention
    spec.loader.exec_module(module)
    return module


src = _load()

STAMP = "2026-12-02T00:00:00Z"


def fence_record(nodes: list[str], workload: str = "eval", reason: str = "why",
                 holder: str = "tester") -> dict:
    return {"id": f"lease-{'-'.join(nodes)}", "holder": holder, "purpose": "fence",
            "node_ids": nodes, "permanent": True, "workload": workload, "reason": reason,
            "acquired_at": STAMP, "expires_at": None}


def seed(leases: list[dict] | None = None) -> dict:
    return {"nodes": [{"node_id": f"node-{octet}"} for octet in range(30, 35)],
            "leases": leases or [], "fence_audit_log": []}


class FakeFactory:
    """A one-endpoint autofactoryd: state in memory, every request logged."""

    def __init__(self, state: dict):
        self.state = state
        self.calls: list[tuple[str, str, dict | None]] = []
        self.operator_headers: list[str | None] = []
        self.fail = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _reply(self, code: int, body: dict):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                outer.calls.append(("GET", self.path, None))
                if outer.fail:
                    return self._reply(outer.fail, {"detail": "daemon down"})
                self._reply(200, outer.state)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append(("POST", self.path, body))
                outer.operator_headers.append(self.headers.get("X-Autofactory-Operator"))
                if outer.fail:
                    return self._reply(outer.fail, {"detail": "daemon down"})
                record = fence_record(body["node_ids"], body["workload"], body["reason"],
                                      body["actor"])
                outer.state["leases"].append(record)
                outer.state["fence_audit_log"].append({"action": "fence", **record})
                self._reply(201, {"fence": record})

            def do_DELETE(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append(("DELETE", self.path, body))
                if outer.fail:
                    return self._reply(outer.fail, {"detail": "daemon down"})
                wanted = sorted(body["node_ids"])
                gone = [lease for lease in outer.state["leases"]
                        if lease.get("purpose") == "fence"
                        and sorted(lease["node_ids"]) == wanted]
                outer.state["leases"] = [lease for lease in outer.state["leases"]
                                         if lease not in gone]
                self._reply(200, {"fence": gone[0] if gone else {}})

            def do_PATCH(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.calls.append(("PATCH", self.path, body))
                if outer.fail:
                    return self._reply(outer.fail, {"detail": "daemon down"})
                lease_id = unquote(self.path.rsplit("/", 1)[-1])
                found = next((lease for lease in outer.state["leases"]
                              if lease.get("id") == lease_id), None)
                if found is None:
                    return self._reply(404, {"detail": "fence not found"})
                spec = dict(found.get("workload_spec") or {})
                for field in ("name", "start_command", "stop_command",
                              "gone_check", "healthy_check"):
                    if field in body:
                        spec[field.removesuffix("_command")] = body[field]
                found["workload_spec"] = spec
                outer.state["fence_audit_log"].append(
                    {"action": "edit", "id": lease_id, "reason": body["reason"]})
                self._reply(200, {"fence": found})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Fence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.fleet = self.dir / "fleet.yaml"
        self.fleet.write_text("research:\n  - 192.0.2.30\n  - 192.0.2.31\n", encoding="utf-8")
        self._fleet_file = src.FLEET
        self.addCleanup(setattr, src, "FLEET", self._fleet_file)
        src.FLEET = self.fleet
        # The checkout's own window lock would otherwise name real hosts.
        self._locks = src.WINDOW_LOCKS
        self.addCleanup(setattr, src, "WINDOW_LOCKS", self._locks)
        src.WINDOW_LOCKS = ()
        self.factory = self.serve(seed())
        # The environment must not decide where a write goes behind the test's back.
        patcher = mock.patch.dict(os.environ, {"AUTOFACTORY_URL": "",
                                               "AUTOFACTORY_BOARD_API_URL": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, state: dict) -> FakeFactory:
        factory = FakeFactory(state)
        self.addCleanup(factory.close)
        return factory

    # --- helpers -------------------------------------------------------------------------

    def tool(self, *argv: str, url: str | None = None):
        """Run the tool; `url` defaults to the fake daemon, `""` passes no `--url` at all."""
        args = [*argv, "--fleet", str(self.fleet), "--by", "tester"]
        if url is None:
            url = self.factory.url
        if url:
            args += ["--url", url]
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = src.main(args)
        return rc, out.getvalue(), err.getvalue()

    # --- fence ---------------------------------------------------------------------------

    def test_fence_posts_the_daemons_own_node_ids(self):
        rc, out, err = self.tool("fence", ".30", "node-31", "--for", "tp4-eval",
                                 "--reason", "owner window")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.factory.calls,
                         [("GET", "/api/fleet", None),
                          ("POST", "/api/fences",
                           {"node_ids": ["node-30", "node-31"], "workload": "tp4-eval",
                            "reason": "owner window", "actor": "tester"})])
        self.assertEqual(self.factory.state["fence_audit_log"][0]["action"], "fence")
        self.assertIn("fenced node-30,node-31", out)
        self.assertEqual(list(self.dir.rglob("*.json")), [],
                         "the tool writes no local state file")

    def test_fence_on_a_terminal_spends_an_operator_token(self):
        """A human terminal mints the same token the CLI spends, and sends it once."""
        with mock.patch.object(src, "mint_operator_token", return_value="tok-1"):
            rc, out, err = self.tool("fence", "node-30", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.factory.operator_headers, ["tok-1"])
        self.assertIn("operator-class", out)

    def test_fence_without_a_terminal_sends_no_token(self):
        """An agent session is agent-class: no token, and the body claims nothing."""
        rc, out, err = self.tool("fence", "node-30", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.factory.operator_headers, [None])
        self.assertIn("agent-class", out)

    def test_fence_refuses_an_unknown_node_before_any_write(self):
        """Negative control: nothing is attempted for a host no fleet source names."""
        rc, _, err = self.tool("fence", "node-z", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 2)
        self.assertEqual([call for call in self.factory.calls if call[0] != "GET"], [])
        self.assertIn("node-z", err)
        self.assertIn("known:", err)

    def test_fence_accepts_a_host_only_the_window_lock_names(self):
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-32\nwindow=open\n", encoding="utf-8")
        src.WINDOW_LOCKS = (lock,)
        rc, _, err = self.tool("fence", "node-32", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.factory.state["leases"][0]["node_ids"], ["node-32"])

    def test_fence_refuses_a_missing_workload_or_reason(self):
        for args in (("fence", "node-30", "--for", "", "--reason", "y"),
                     ("fence", "node-30", "--for", "x", "--reason", " ")):
            rc, _, err = self.tool(*args)
            self.assertEqual(rc, 2, args)
            self.assertIn("records what it is for", err)
        self.assertEqual(self.factory.state["leases"], [])

    # --- the daemon as the only state ----------------------------------------------------

    def test_a_failed_write_is_a_refusal_and_adds_no_fence(self):
        """Negative control: a non-2xx POST must not read as success nor touch local state."""
        self.factory.fail = 500
        rc, _, err = self.tool("fence", "node-30", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 2)
        self.assertIn("HTTP 500", err)
        self.assertEqual(self.factory.state["leases"], [])
        self.assertEqual(list(self.dir.rglob("*.json")), [])

    def test_an_unreachable_daemon_refuses_every_command(self):
        self.factory.close()
        self.factory = None
        url = "http://127.0.0.1:1"
        for argv in (("fence", "node-30", "--for", "x", "--reason", "y"),
                     ("release", "node-30"), ("list",), ("check", "node-30")):
            rc, _, err = self.tool(*argv, url=url)
            self.assertEqual(rc, 2, argv)
            self.assertIn("GET http", err)

    def test_no_configured_endpoint_refuses_rather_than_guessing(self):
        rc, _, err = self.tool("fence", "node-30", "--for", "x", "--reason", "y", url="")
        self.assertEqual(rc, 2)
        self.assertIn("AUTOFACTORY_URL", err)
        self.assertEqual([call for call in self.factory.calls if call[0] != "GET"], [])

    # --- edit ----------------------------------------------------------------------------

    def test_edit_patches_only_the_named_command_fields(self):
        record = fence_record(["node-31"], workload="production-serve")
        record["workload_spec"] = {"kind": "serve", "name": "production-serve",
                                   "start": "serve", "stop": "serve stop"}
        self.factory.state["leases"].append(record)
        before_files = sorted(path.name for path in self.dir.iterdir())
        rc, out, err = self.tool("edit", record["id"], "--reason", "append --cluster WOPR",
                                 "--start", "serve --cluster WOPR")
        self.assertEqual(rc, 0, err)
        self.assertEqual(
            [(method, path) for method, path, _ in self.factory.calls],
            [("GET", "/api/fleet"), ("PATCH", f"/api/fences/{record['id']}"),
             ("GET", "/api/fleet")],
        )
        body = self.factory.calls[1][2]
        self.assertEqual(body, {"reason": "append --cluster WOPR", "actor": "tester",
                                "start_command": "serve --cluster WOPR"})
        live = next(lease for lease in self.factory.state["leases"]
                    if lease["id"] == record["id"])
        self.assertEqual(live["workload_spec"]["start"], "serve --cluster WOPR")
        self.assertEqual(live["workload_spec"]["stop"], "serve stop")
        self.assertEqual(live["node_ids"], ["node-31"])
        self.assertIn("serve --cluster WOPR", out)
        self.assertEqual(sorted(path.name for path in self.dir.iterdir()), before_files)

    def test_edit_refuses_an_empty_edit_before_any_write(self):
        record = fence_record(["node-31"])
        self.factory.state["leases"].append(record)
        rc, _out, err = self.tool("edit", record["id"], "--reason", "why")
        self.assertEqual(rc, 2)
        self.assertIn("at least one", err)
        self.assertEqual([call for call in self.factory.calls if call[0] != "GET"], [])

    def test_edit_refuses_a_fence_the_daemon_does_not_have(self):
        rc, _out, err = self.tool("edit", "lease-missing", "--reason", "why",
                                  "--start", "serve")
        self.assertEqual(rc, 2)
        self.assertIn("no fence", err)
        self.assertEqual(self.factory.calls, [("GET", "/api/fleet", None)])

    # --- release -------------------------------------------------------------------------

    def test_release_deletes_the_exact_node_set(self):
        self.factory.state["leases"] = [fence_record(["node-30", "node-31"]),
                                        fence_record(["node-32"], workload="other")]
        rc, out, err = self.tool("release", "node-30", "node-31", "--reason", "done")
        self.assertEqual(rc, 0, err)
        self.assertIn(
                         ("DELETE", "/api/fences",
                          {"node_ids": ["node-30", "node-31"], "actor": "tester",
                           "reason": "done", "force": False}),
                         self.factory.calls)
        self.assertEqual([lease["node_ids"] for lease in self.factory.state["leases"]],
                         [["node-32"]])
        self.assertIn("released node-30,node-31", out)

    def test_release_refuses_a_subset_of_a_multi_host_fence(self):
        """Negative control: naming one rank must not open a fence another session declared."""
        self.factory.state["leases"] = [fence_record(["node-30", "node-31"])]
        rc, _, err = self.tool("release", "node-30")
        self.assertEqual(rc, 2)
        self.assertEqual([call for call in self.factory.calls if call[0] != "GET"], [])
        self.assertIn("no fence covers exactly node-30", err)

    def test_release_names_when_nothing_is_fenced(self):
        rc, _, err = self.tool("release", "node-30")
        self.assertEqual(rc, 2)
        self.assertIn("nothing is fenced", err)

    def test_release_refuses_a_production_fence_without_force(self):
        self.factory.state["leases"] = [fence_record(["node-30"], "production Aneda serve",
                                                     "serve online")]
        rc, _, err = self.tool("release", "node-30")
        self.assertEqual(rc, 2)
        self.assertEqual([call for call in self.factory.calls if call[0] != "GET"], [])
        self.assertIn("production", err)
        self.assertIn("--force", err)

    def test_release_passes_force_through(self):
        self.factory.state["leases"] = [fence_record(["node-30"], "production Aneda serve",
                                                     "serve online")]
        rc, _, err = self.tool("release", "node-30", "--force")
        self.assertEqual(rc, 0, err)
        deletes = [body for method, _, body in self.factory.calls if method == "DELETE"]
        self.assertTrue(deletes[0]["force"])
        self.assertEqual(self.factory.state["leases"], [])

    def test_release_reports_each_node_state_after_the_write(self):
        self.factory.state["leases"] = [fence_record(["node-30"])]
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-30\nwindow=open\nreason=drain\n",
                        encoding="utf-8")
        src.WINDOW_LOCKS = (lock,)
        rc, out, _ = self.tool("release", "node-30")
        self.assertEqual(rc, 0)
        self.assertIn("node-30: window", out)

    # --- check ---------------------------------------------------------------------------

    def test_check_exits_3_only_when_a_named_node_is_fenced(self):
        self.assertEqual(self.tool("check", "node-30")[0], 0)
        self.factory.state["leases"] = [fence_record(["node-30"])]
        self.assertEqual(self.tool("check", "node-31")[0], 0)
        rc, out, _ = self.tool("check", "node-31", "node-30")
        self.assertEqual(rc, 3)
        self.assertIn("fenced node-30", out)

    def test_check_fails_closed_on_a_malformed_fleet_document(self):
        self.factory.state = {"nodes": [], "leases": {}}
        rc, _, err = self.tool("check", "node-30")
        self.assertEqual(rc, 2)
        self.assertIn("no `leases` list", err)

    # --- list ----------------------------------------------------------------------------

    def test_list_reports_each_state_from_the_daemons_records(self):
        self.factory.state["leases"] = [
            fence_record(["node-30"]),
            fence_record(["node-31"], "production Aneda serve", "serve", "operator"),
            {"id": "live", "holder": "peer", "purpose": "manual", "node_ids": ["node-32"],
             "permanent": False, "acquired_at": STAMP, "expires_at": 4102444800},
        ]
        lock = self.dir / "fleet-window.lock"
        lock.write_text("session=peer\nhosts=node-33\nwindow-end=2099-01-01T00:00:00Z\n"
                        "declared_at=2026-12-02T00:00:00Z\nreason=drain\n", encoding="utf-8")
        src.WINDOW_LOCKS = (lock,)
        rc, out, err = self.tool("list", "--nodes", "node-34")
        self.assertEqual(rc, 0, err)
        rows = {line.split()[0]: line for line in out.splitlines()[1:]}
        self.assertEqual(set(rows), {"node-30", "node-31", "node-32", "node-33", "node-34"})
        self.assertIn("fenced", rows["node-30"])
        self.assertIn("tester", rows["node-30"])
        self.assertIn("production", rows["node-31"])
        self.assertIn("lease", rows["node-32"])
        self.assertIn("peer", rows["node-32"])
        self.assertIn("window", rows["node-33"])
        self.assertIn("drain", rows["node-33"])
        self.assertIn("free", rows["node-34"])


if __name__ == "__main__":
    unittest.main()
