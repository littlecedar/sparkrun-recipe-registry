# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guards for tools/fleet-fence.py -- the operator's fence, and the refusals around it.

Run:
    uv run python -B -m unittest tests.test_fleet_fence -v

Stdlib only, no cluster.  A fake Temporal API (stdlib `http.server` on port 0) answers
`GET /api/fleet`, `POST /api/fences` and `DELETE /api/fences/<id>` from a per-test state
dict, so these cases pin the exact request the tool sends and prove it never writes local
state itself.

What is pinned:

* `fence` refuses an unknown node and a missing workload/reason before any write, then
  `POST /api/fences` with the API's own node ids, workload, reason and actor;
* a recipe or production fence posts Temporal's `kind=permanent`; a plain workload is
  `normal`, so ordinary release needs no `--force`;
* an environment-provisioned operator token travels as `X-Autofactory-Operator`; no token
  sends none (Temporal has no operator-token store -- recorded gap);
* `release` refuses a subset of a multi-host fence and a permanent fence without `--force`,
  then `DELETE /api/fences/<id>` with the audit reason and `force`;
* a non-2xx, unreachable or unconfigured API is a refusal (2) -- the negative control
  proves a failed write adds no fence and leaves the checkout untouched;
* `cutover` refuses with the Temporal capability gap rather than sending a PATCH;
* `check` is 3 for a fenced node, 0 for a free one, 2 when the API cannot be read;
* `list` reports the API's fences and leases plus the window lock and the fleet file, one
  row per node with the state every scheduler sees.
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
                 actor: str = "tester", kind: str | None = None) -> dict:
    return {
        "id": f"fence-{'-'.join(nodes)}",
        "kind": kind or ("permanent" if workload.lower().startswith("production") else "normal"),
        "node_ids": nodes,
        "deploy": False,
        "workload": workload,
        "reason": reason,
        "actor": actor,
        "created_at": STAMP,
        "created_epoch": 0.0,
        "removed_at": "",
        "removed_by": "",
        "remove_reason": "",
        "updated_at": STAMP,
    }


def seed(fences: list[dict] | None = None, leases: list[dict] | None = None) -> dict:
    return {"nodes": [{"node_id": f"node-{octet}"} for octet in range(30, 35)],
            "leases": leases or [], "fences": fences or [], "fence_audit_log": []}


class FakeFactory:
    """A one-endpoint Temporal API: state in memory, every request logged."""

    def __init__(self, state: dict):
        self.state = state
        self.calls: list[tuple[str, str, dict | None]] = []
        self.operator_headers: list[str | None] = []
        self.fail = 0
        self.fail_delete = 0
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

            def _body(self) -> dict:
                return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

            def do_GET(self):
                outer.calls.append(("GET", self.path, None))
                if outer.fail:
                    return self._reply(outer.fail, {"detail": "api down"})
                self._reply(200, outer.state)

            def do_POST(self):
                body = self._body()
                outer.calls.append(("POST", self.path, body))
                outer.operator_headers.append(self.headers.get("X-Autofactory-Operator"))
                if outer.fail:
                    return self._reply(outer.fail, {"detail": "api down"})
                if self.path != "/api/fences":
                    return self._reply(404, {"detail": "unknown endpoint"})
                workload = str(body.get("workload") or body.get("recipe") or "")
                record = fence_record(
                    body["node_ids"],
                    workload,
                    body["reason"],
                    body["actor"],
                    body.get("kind") or ("permanent" if body.get("permanent") else "normal"),
                )
                outer.state["fences"].append(record)
                outer.state["fence_audit_log"].append({"action": "fence", **record})
                self._reply(201, {"fence": record})

            def do_DELETE(self):
                body = self._body()
                outer.calls.append(("DELETE", self.path, body))
                if outer.fail or outer.fail_delete:
                    code = outer.fail or outer.fail_delete
                    detail = ("permanent fence requires confirm_permanent=True"
                              if code == 409 else "api down")
                    return self._reply(code, {"error": "FenceConfirmationError", "detail": detail})
                if not self.path.startswith("/api/fences/"):
                    return self._reply(404, {"detail": "unknown endpoint"})
                fence_id = self.path.rsplit("/", 1)[-1]
                match = next((fence for fence in outer.state["fences"]
                              if fence.get("id") == fence_id), None)
                if match is None:
                    return self._reply(404, {"detail": f"fence not found: {fence_id!r}"})
                if match.get("kind") == "permanent" and not body.get("force"):
                    return self._reply(
                        409,
                        {"error": "FenceConfirmationError",
                         "detail": "permanent fence requires confirm_permanent=True"},
                    )
                outer.state["fences"] = [fence for fence in outer.state["fences"]
                                         if fence.get("id") != fence_id]
                removed = dict(match, removed_at=STAMP, removed_by=body.get("actor", ""),
                               remove_reason=body.get("reason", ""))
                self._reply(200, {"fence": removed})

            def do_PATCH(self):
                body = self._body()
                outer.calls.append(("PATCH", self.path, body))
                self._reply(404, {"detail": "unknown endpoint"})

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
        patcher = mock.patch.dict(os.environ, {
            "AUTOFACTORY_TEMPORAL_URL": "",
            "AUTOFACTORY_URL": "",
            "AUTOFACTORY_BOARD_API_URL": "",
            "AUTOFACTORY_TEMPORAL_OPERATOR_TOKEN": "",
            "AUTOFACTORY_OPERATOR_TOKEN": "",
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, state: dict) -> FakeFactory:
        factory = FakeFactory(state)
        self.addCleanup(factory.close)
        return factory

    # --- helpers -------------------------------------------------------------------------

    def tool(self, *argv: str, url: str | None = None):
        """Run the tool; `url` defaults to the fake API, `""` passes no `--url` at all."""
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

    def test_fence_posts_the_apis_own_node_ids(self):
        rc, out, err = self.tool("fence", ".30", "node-31", "--for", "tp4-eval",
                                 "--reason", "owner window")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.factory.calls,
                         [("GET", "/api/fleet", None),
                          ("POST", "/api/fences",
                           {"node_ids": ["node-30", "node-31"], "kind": "normal",
                            "workload": "tp4-eval", "reason": "owner window",
                            "actor": "tester"})])
        self.assertEqual(self.factory.state["fence_audit_log"][0]["action"], "fence")
        self.assertIn("fenced node-30,node-31", out)
        self.assertEqual(list(self.dir.rglob("*.json")), [],
                         "the tool writes no local state file")

    def test_a_production_workload_fence_is_permanent(self):
        rc, _, err = self.tool("fence", "node-30", "--for", "production Aneda serve",
                               "--reason", "serve online")
        self.assertEqual(rc, 0, err)
        posts = [body for method, _, body in self.factory.calls if method == "POST"]
        self.assertEqual(posts[0]["kind"], "permanent")

    def test_fence_with_a_token_sends_the_operator_header(self):
        """An environment token travels as the legacy header (Temporal ignores it -- gap)."""
        with mock.patch.dict(os.environ, {"AUTOFACTORY_TEMPORAL_OPERATOR_TOKEN": "tok-1"}):
            rc, out, err = self.tool("fence", "node-30", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.factory.operator_headers, ["tok-1"])
        self.assertIn("operator-class", out)

    def test_fence_without_a_token_is_agent_class(self):
        """No token -> agent-class, and the body claims nothing."""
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
        self.assertEqual(self.factory.state["fences"][0]["node_ids"], ["node-32"])

    def test_fence_refuses_a_missing_workload_or_reason(self):
        for args in (("fence", "node-30", "--for", "", "--reason", "y"),
                     ("fence", "node-30", "--for", "x", "--reason", " ")):
            rc, _, err = self.tool(*args)
            self.assertEqual(rc, 2, args)
            self.assertIn("records what it is for", err)
        self.assertEqual(self.factory.state["fences"], [])

    # --- the API as the only state -------------------------------------------------------

    def test_a_failed_write_is_a_refusal_and_adds_no_fence(self):
        """Negative control: a non-2xx POST must not read as success nor touch local state."""
        self.factory.fail = 500
        rc, _, err = self.tool("fence", "node-30", "--for", "x", "--reason", "y")
        self.assertEqual(rc, 2)
        self.assertIn("HTTP 500", err)
        self.assertEqual(self.factory.state["fences"], [])
        self.assertEqual(list(self.dir.rglob("*.json")), [])

    def test_an_unreachable_api_refuses_every_command(self):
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

    # --- release -------------------------------------------------------------------------

    def test_release_deletes_the_exact_node_set(self):
        self.factory.state["fences"] = [fence_record(["node-30", "node-31"]),
                                        fence_record(["node-32"], workload="other")]
        rc, out, err = self.tool("release", "node-30", "node-31", "--reason", "done")
        self.assertEqual(rc, 0, err)
        self.assertIn(
                         ("DELETE", "/api/fences/fence-node-30-node-31",
                          {"actor": "tester", "reason": "done", "force": False}),
                         self.factory.calls)
        self.assertEqual([fence["node_ids"] for fence in self.factory.state["fences"]],
                         [["node-32"]])
        self.assertIn("released node-30,node-31", out)

    def test_release_refuses_a_subset_of_a_multi_host_fence(self):
        """Negative control: naming one rank must not open a fence another session declared."""
        self.factory.state["fences"] = [fence_record(["node-30", "node-31"])]
        rc, _, err = self.tool("release", "node-30")
        self.assertEqual(rc, 2)
        self.assertEqual([call for call in self.factory.calls if call[0] != "GET"], [])
        self.assertIn("no fence covers exactly node-30", err)

    def test_release_names_when_nothing_is_fenced(self):
        rc, _, err = self.tool("release", "node-30")
        self.assertEqual(rc, 2)
        self.assertIn("nothing is fenced", err)

    def test_release_surfaces_the_apis_forced_refusal_verbatim(self):
        self.factory.state["fences"] = [fence_record(["node-30"], "production Aneda serve",
                                                     "serve online")]
        self.factory.fail_delete = 409
        rc, _, err = self.tool("release", "node-30")
        self.assertEqual(rc, 2)
        self.assertIn("permanent fence requires confirm_permanent=True", err)
        deletes = [body for method, _, body in self.factory.calls if method == "DELETE"]
        self.assertFalse(deletes[0]["force"], "no local rule invents --force")

    def test_fence_with_recipe_stores_the_recipe_ref_as_workload(self):
        rc, _, err = self.tool("fence", "node-30", "--recipe",
                               "@littlecedar/arm", "--cluster", "WOPR",
                               "--reason", "shipped serve")
        self.assertEqual(rc, 0, err)
        posts = [body for method, _, body in self.factory.calls if method == "POST"]
        self.assertEqual(posts[0]["workload"], "@littlecedar/arm")
        self.assertEqual(posts[0]["kind"], "permanent")
        self.assertNotIn("recipe", posts[0])
        self.assertNotIn("cluster", posts[0])
        self.assertIn("cluster", err)

    def test_cutover_refuses_the_temporal_capability_gap(self):
        rc, _, err = self.tool("cutover", "lease-node-30", "--recipe",
                               "@littlecedar/arm2", "--cluster", "WOPR",
                               "--now", "--reason", "repinned")
        self.assertEqual(rc, 2)
        self.assertIn("cutover is unavailable", err)
        self.assertEqual([call for call in self.factory.calls if call[0] == "PATCH"], [])

    def test_release_passes_force_through(self):
        self.factory.state["fences"] = [fence_record(["node-30"], "production Aneda serve",
                                                     "serve online")]
        rc, _, err = self.tool("release", "node-30", "--force")
        self.assertEqual(rc, 0, err)
        deletes = [body for method, _, body in self.factory.calls if method == "DELETE"]
        self.assertTrue(deletes[0]["force"])
        self.assertEqual(self.factory.state["fences"], [])

    def test_release_reports_each_node_state_after_the_write(self):
        self.factory.state["fences"] = [fence_record(["node-30"])]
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
        self.factory.state["fences"] = [fence_record(["node-30"])]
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

    def test_list_reports_each_state_from_the_apis_records(self):
        self.factory.state["fences"] = [
            fence_record(["node-30"]),
            fence_record(["node-31"], "production Aneda serve", "serve", "operator"),
        ]
        self.factory.state["leases"] = [
            {"id": "live", "holder": "peer", "purpose": "manual", "node_ids": ["node-32"],
             "acquired_at": STAMP, "expires_at": 4102444800, "released_at": ""},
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
