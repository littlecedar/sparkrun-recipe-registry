"""API and SSE tests for api.py through the stdlib FactoryTestServer fixture."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock
import urllib.error
import urllib.request

from autofactory.api import FactoryAPI
from autofactory import fenceworkload, gates, resolver
from autofactory.autonomy import AutonomyStore
from autofactory.db import FactoryDB
from autofactory.fleet import ReapResult, StopTaskResult
from autofactory.leases import LeaseManager, reservation_priority
from autofactory.models import GateStatus, GateType, ItemKind, ItemSource, ItemStatus, LeasePurpose, Stage, Track
from autofactory.scheduler import REQUIRED_PIPELINE_STAGES, FactoryScheduler
from autofactory.stagepolicy import StagePolicyStore
from autofactory.watch import repairs as watch_repairs
from tests.support import FactoryTestServer, FakeSSHTransport, make_test_fleet_config


class APIServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.sched = FactoryScheduler(self.db)
        self.api = FactoryAPI(self.db, lease_manager=self.lm, scheduler=self.sched)
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        sent = {"Content-Type": "application/json"} if data is not None else {}
        sent.update(headers or {})
        req = urllib.request.Request(f"{self.srv.base_url}{path}", data=data, headers=sent, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def _reserve(self, body: dict | None = None, headers: dict | None = None) -> dict:
        request = {"node_ids": ["node-31"], "holder": "cli-op", "ttl_s": 600.0}
        request.update(body or {})
        status, out = self._req("POST", "/api/leases", request, headers=headers)
        self.assertEqual(status, 201, out)
        return json.loads(out)

    def _origin_events(self) -> list:
        return self.db.list_recent_events(
            entity_type="lease",
            event_type="lease.operator_refused",
            limit=10,
        )

    def test_a_plain_loopback_reserve_is_an_agent_hold(self) -> None:
        payload = self._reserve()

        self.assertEqual(payload["reservation"]["origin"], "agent")
        self.assertEqual(payload["reservation"]["priority_class"], "agent")
        self.assertEqual(self._origin_events(), [])

    def test_a_claimed_operator_origin_without_a_token_is_refused_and_audited(self) -> None:
        payload = self._reserve({"origin": "operator", "actor": "sneaky"})

        self.assertEqual(payload["reservation"]["origin"], "agent")
        self.assertEqual(payload["reservation"]["priority_class"], "agent")
        events = self._origin_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "sneaky")
        self.assertEqual(events[0].payload["claimed_origin"], "operator")
        self.assertEqual(events[0].payload["token_state"], "missing")
        self.assertEqual(events[0].payload["node_ids"], ["node-31"])

    def test_a_minted_operator_token_earns_operator_priority(self) -> None:
        token = self.db.mint_operator_token(actor="operator", source="cli")["token"]
        payload = self._reserve(headers={"X-Autofactory-Operator": token})

        self.assertEqual(payload["reservation"]["origin"], "operator")
        self.assertEqual(payload["reservation"]["priority_class"], "operator")
        self.assertEqual(self._origin_events(), [])

    def test_a_spent_token_is_refused_and_audited(self) -> None:
        token = self.db.mint_operator_token(actor="operator", source="cli")["token"]
        self._reserve(headers={"X-Autofactory-Operator": token})
        payload = self._reserve(headers={"X-Autofactory-Operator": token})

        self.assertEqual(payload["reservation"]["origin"], "agent")
        refusal = self._origin_events()[-1]
        self.assertEqual(refusal.payload["token_state"], "used")

    def test_an_operator_hold_still_outranks_an_agent_window(self) -> None:
        token = self.db.mint_operator_token(actor="operator", source="cli")["token"]
        agent = self._reserve({"holder": "agent-op"})["reservation"]
        operator = self._reserve(
            {"holder": "human", "node_ids": ["node-32"]},
            headers={"X-Autofactory-Operator": token},
        )["reservation"]

        self.assertLess(
            reservation_priority(self.db.get_reservation(operator["id"])),
            reservation_priority(self.db.get_reservation(agent["id"])),
        )

    def test_scheduler_pause_reports_changed_and_defaults_actor_to_unknown(self) -> None:
        self._wired_scheduler(paused=False)
        status, body = self._req("POST", "/api/scheduler/pause", {})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["paused"])
        self.assertTrue(payload["changed"])
        self.assertEqual(payload["actor"], "unknown")
        self.assertEqual(payload["source"], "api")
        status, body = self._req(
            "POST", "/api/scheduler/pause", {"actor": "tui", "source": "tui"}
        )
        payload = json.loads(body)
        self.assertTrue(payload["paused"])
        self.assertFalse(payload["changed"])
        self.assertEqual(payload["actor"], "tui")
        events = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.paused",
            limit=10,
        )
        self.assertEqual([e.actor for e in events], ["unknown", "tui"])
        self.assertEqual([e.payload["source"] for e in events], ["api", "tui"])

    def test_resume_with_actor_and_no_intent_is_refused_and_audited(self) -> None:
        sched = self._wired_scheduler(paused=False)
        sched.pause(actor="agent-session", reason="worker asked", source="api")
        # The exact live incident: a worker session sent a human actor string.
        status, body = self._req(
            "POST",
            "/api/scheduler/resume",
            {"actor": "operator", "source": "viboard", "reason": "done"},
        )
        self.assertEqual(status, 403)
        payload = json.loads(body)
        self.assertEqual(payload["error"], "scheduler.resume_refused_missing_intent")
        self.assertFalse(payload["changed"])
        self.assertTrue(payload["paused"])
        self.assertTrue(sched.paused)
        self.assertIn("one-time intent", payload["detail"])
        refused = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.resume_refused",
            limit=10,
        )
        self.assertTrue(refused)
        self.assertEqual(refused[-1].actor, "operator")
        self.assertEqual(refused[-1].payload["refused_actor"], "operator")
        self.assertEqual(refused[-1].payload["source"], "viboard")
        self.assertEqual(refused[-1].payload["intent_state"], "missing")
        # A bare worker actor is refused too.
        status, _ = self._req(
            "POST", "/api/scheduler/resume", {"actor": "cli", "source": "cli"}
        )
        self.assertEqual(status, 403)
        self.assertTrue(sched.paused)

    def test_resume_consumes_the_minted_intent_and_records_its_actor(self) -> None:
        sched = self._wired_scheduler(paused=False)
        sched.pause(actor="agent-session", reason="worker asked", source="api")
        intent = sched.mint_resume_intent(
            actor="operator",
            source="web",
            instruction="resume after the roles/fleet batch",
        )["token"]
        status, body = self._req(
            "POST",
            "/api/scheduler/resume",
            # A body actor cannot override the intent's record.
            {"intent": intent, "actor": "agent-session", "source": "cli"},
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["changed"])
        self.assertFalse(payload["paused"])
        self.assertEqual(payload["actor"], "operator")
        self.assertEqual(payload["source"], "web")
        self.assertFalse(sched.paused)
        resumed = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.resumed",
            limit=10,
        )
        self.assertEqual([e.actor for e in resumed], ["operator"])
        self.assertEqual(resumed[-1].payload["consuming_actor"], "agent-session")
        self.assertEqual(resumed[-1].payload["grant_actor"], "operator")
        self.assertEqual(
            resumed[-1].payload["instruction"],
            "resume after the roles/fleet batch",
        )
        status, body = self._req(
            "POST",
            "/api/scheduler/resume",
            {"intent": sched.mint_resume_intent(actor="tui", source="tui")["token"]},
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["changed"])

    def test_reservation_can_hold_nodes_for_one_item(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="exclusive boot",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
        )
        status, body = self._req(
            "POST",
            "/api/leases",
            {
                "node_ids": ["node-30"],
                "holder": f"item:{item.id}",
                "holder_item_id": item.id,
                "ttl_s": 600,
            },
        )
        self.assertEqual(status, 201, body)
        payload = json.loads(body)
        self.assertEqual(payload["reservation"]["holder_item_id"], item.id)
        self.assertEqual(payload["reservation"]["node_ids"], ["node-30"])

    def test_reused_intent_is_refused_and_audited(self) -> None:
        sched = self._wired_scheduler(paused=False)
        sched.pause(actor="agent-session", reason="worker asked", source="api")
        intent = sched.mint_resume_intent(actor="operator", source="tui")["token"]
        status, _ = self._req("POST", "/api/scheduler/resume", {"intent": intent})
        self.assertEqual(status, 200)
        sched.pause(actor="agent-session", reason="worker again", source="api")
        status, body = self._req("POST", "/api/scheduler/resume", {"intent": intent})
        self.assertEqual(status, 403)
        self.assertEqual(
            json.loads(body)["error"], "scheduler.resume_refused_intent_used"
        )
        refused = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.resume_refused",
            limit=10,
        )
        self.assertEqual(refused[-1].payload["intent_state"], "used")
        self.assertTrue(sched.paused)

    def test_expired_intent_is_refused_and_audited(self) -> None:
        sched = self._wired_scheduler(paused=False)
        sched.pause(actor="agent-session", reason="worker asked", source="api")
        expired = self.db.mint_resume_intent(
            actor="operator", source="tui", ttl_s=-1
        )["token"]
        status, body = self._req(
            "POST", "/api/scheduler/resume", {"intent": expired}
        )
        self.assertEqual(status, 403)
        self.assertEqual(
            json.loads(body)["error"], "scheduler.resume_refused_intent_expired"
        )
        refused = self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type="scheduler.resume_refused",
            limit=10,
        )
        self.assertEqual(refused[-1].payload["intent_state"], "expired")
        self.assertTrue(sched.paused)

    def test_deploy_self_resume_lifts_only_its_own_pause(self) -> None:
        sched = self._wired_scheduler(paused=False)
        sched.pause(
            actor="autofactory-deploy", reason="drain before restart", source="api"
        )
        status, body = self._req(
            "POST",
            "/api/scheduler/resume",
            {"actor": "autofactory-deploy", "reason": "activation complete"},
        )
        self.assertEqual(status, 200)
        self.assertFalse(sched.paused)
        # It restores only its own pause: a human's pause still needs an intent.
        sched.pause(actor="operator", reason="human hold", source="tui")
        status, body = self._req(
            "POST",
            "/api/scheduler/resume",
            {"actor": "autofactory-deploy", "reason": "activation complete"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(
            json.loads(body)["error"], "scheduler.resume_refused_missing_intent"
        )
        self.assertTrue(sched.paused)

    def _wired_scheduler(self, *, paused: bool) -> FactoryScheduler:
        sched = FactoryScheduler(
            self.db,
            stage_handlers={stage: (lambda _it: None) for stage in REQUIRED_PIPELINE_STAGES},
            initially_paused=paused,
        )
        self.api.scheduler = sched
        return sched

    def test_legacy_title_renders_folded_in_graph_and_items(self) -> None:
        raw = sqlite3.connect(str(Path(self._td.name) / "factory.db"))
        try:
            raw.execute(
                "INSERT INTO items (id, track, kind, title, stage, status, created_at, updated_at) "
                "VALUES ('legacy-live', 'support', 'maintenance', ?, 'backlog', 'queued', ?, ?)",
                (
                    "Delegated support: Delegated support: Legacy arm",
                    "2026-12-07T00:00:00.000000Z",
                    "2026-12-07T00:00:00.000000Z",
                ),
            )
            raw.commit()
        finally:
            raw.close()
        graph = json.loads(self._req("GET", "/api/graph")[1])
        node = next(n for n in graph["nodes"] if n["id"] == "legacy-live")
        self.assertEqual(node["title"], "Delegated support: Legacy arm")
        items = json.loads(self._req("GET", "/api/items")[1])["items"]
        self.assertEqual(
            next(i for i in items if i["id"] == "legacy-live")["title"],
            "Delegated support: Legacy arm",
        )

    def test_reject_retires_only_the_last_blocker(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Two gates",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        first = self.db.open_gate(item.id, GateType.POST_FIT, "fit follow-up")
        second = self.db.open_gate(item.id, GateType.LICENSE_UNLOCK, "license gate")

        code, raw = self._req(
            "POST", f"/api/gates/{first.id}/reject", {"actor": "operator", "note": "no"}
        )
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual(body["gate"]["status"], GateStatus.REJECTED.value)
        self.assertEqual(body["item"]["stage"], Stage.FIT_ASSESSMENT.value)
        self.assertNotEqual(body["item"]["status"], ItemStatus.RETIRED.value)

        code, raw = self._req(
            "POST", f"/api/gates/{second.id}/reject", {"actor": "operator", "note": "no"}
        )
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual(body["item"]["stage"], Stage.RETIRED.value)
        self.assertEqual(body["item"]["status"], ItemStatus.RETIRED.value)

    def test_gate_list_joins_item_identity(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Gate Identity Model",
            model_repo="org/gate-identity",
            model_revision="c" * 40,
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            fit={"hf_checkpoint": {"license_name": "custom-gated"}},
        )
        self.db.open_gate(
            item.id,
            GateType.LICENSE_UNLOCK,
            "License approval required (gated): custom-gated",
        )
        code, raw = self._req("GET", "/api/gates?status=pending")
        self.assertEqual(code, 200)
        gates = json.loads(raw)["gates"]
        self.assertEqual(len(gates), 1)
        self.assertEqual(gates[0]["item"]["title"], "Gate Identity Model")
        self.assertEqual(gates[0]["item"]["model_repo"], "org/gate-identity")
        self.assertEqual(gates[0]["item"]["model_revision"], "c" * 40)
        self.assertEqual(gates[0]["item"]["license_name"], "custom-gated")

        repo_less = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Gate Without Repo",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(repo_less.id, GateType.LICENSE_UNLOCK, "No repo gate")
        code, raw = self._req("GET", f"/api/gates?item_id={repo_less.id}")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["gates"][0]["item"]["model_repo"], "")

    def test_active_gate_list_builds_one_payload_per_live_gate(self) -> None:
        """Resolved rows are filtered before payloads, and never change the live ones."""
        live_ids: list[str] = []
        # The resolved gate is the first row of its item, so it seeds the totals
        # cache the live gate then reads; both views must report the same numbers.
        shared = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Gate Cache Order Model",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        resolved = self.db.open_gate(shared.id, GateType.LICENSE_UNLOCK, "resolved first")
        self.db.resolve_gate(resolved.id, GateStatus.APPROVED, actor="operator")
        live_ids.append(self.db.open_gate(shared.id, GateType.POST_FIT, "live second").id)
        for n in range(3):
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Gate Resolved Only {n}",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            gate = self.db.open_gate(item.id, GateType.LICENSE_UNLOCK, f"resolved {n}")
            self.db.resolve_gate(gate.id, GateStatus.APPROVED, actor="operator")
        for n in range(2):
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title=f"Gate Live Only {n}",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )
            live_ids.append(self.db.open_gate(item.id, GateType.POST_FIT, f"live {n}").id)

        with mock.patch.object(
            FactoryAPI, "_gate_payload", autospec=True, side_effect=FactoryAPI._gate_payload
        ) as payload:
            code, raw = self._req("GET", "/api/gates?active=1")
        self.assertEqual(code, 200)
        active = json.loads(raw)["gates"]
        self.assertEqual(sorted(gate["id"] for gate in active), sorted(live_ids))
        # One payload per live gate: a payload built for a filtered row (or one
        # per row in the table) would blow this count.
        self.assertEqual(payload.call_count, len(active))
        unfiltered = {
            gate["id"]: gate for gate in json.loads(self._req("GET", "/api/gates")[1])["gates"]
        }
        for gate in active:
            for field in (
                "budget_usd",
                "estimate_h",
                "recorded_h",
                "recorded_usd",
                "remaining_budget_usd",
            ):
                self.assertEqual(gate[field], unfiltered[gate["id"]][field], (gate["id"], field))

    def test_sse_events_stream(self) -> None:
        # Create an item so there is an event to stream.
        code, raw = self._req("POST", "/api/items", {"title": "SSE Item", "model_repo": "org/sse"})
        self.assertEqual(code, 201)
        code_sse, sse_body = self._req("GET", "/api/events?once=1")
        self.assertEqual(code_sse, 200)
        self.assertIn("event: item.created", sse_body)

    def test_promote_advances_discovery_items_only(self) -> None:
        # API-created items land at fit_assessment, so promote must refuse them (400, not a silent no-op).
        code, raw = self._req("POST", "/api/items", {"title": "Fit Candidate"})
        self.assertEqual(code, 201)
        fit_item = json.loads(raw)["item"]
        self.assertEqual(fit_item["stage"], Stage.FIT_ASSESSMENT.value)
        self.assertEqual(self._req("POST", f"/api/items/{fit_item['id']}/promote", {})[0], 400)

        disc = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Discovery Candidate",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source="discovery",
        )
        code, raw = self._req("POST", f"/api/items/{disc.id}/promote", {"actor": "op", "reason": "operator pick"})
        self.assertEqual(code, 200)
        promoted = json.loads(raw)["item"]
        self.assertEqual(promoted["stage"], Stage.FIT_ASSESSMENT.value)
        self.assertEqual(promoted["status"], ItemStatus.QUEUED.value)
        self.assertEqual(self._req("POST", f"/api/items/{disc.id}/promote", {})[0], 400)
        self.assertEqual(self._req("POST", "/api/items/nope/promote", {})[0], 404)

    def test_support_items_default_to_backlog_and_filter_by_track(self) -> None:
        code, raw = self._req("POST", "/api/items", {"title": "Support research", "track": "support"})
        self.assertEqual(code, 201)
        item = json.loads(raw)["item"]
        self.assertEqual(
            (item["track"], item["stage"], item["status"]),
            ("support", "backlog", "queued"),
        )
        self.assertEqual(self._req("POST", "/api/items", {"title": "Production item"})[0], 201)

        code, raw = self._req("GET", "/api/items?track=support")
        self.assertEqual(code, 200)
        self.assertEqual([i["id"] for i in json.loads(raw)["items"]], [item["id"]])

    def test_admission_at_verifying_requires_a_boot_request(self) -> None:
        """A verifying item with no boot request would park silently; refuse it."""
        code, raw = self._req(
            "POST",
            "/api/items",
            {"title": "Bootless", "track": "support", "stage": "verifying"},
        )
        self.assertEqual(code, 400)
        self.assertIn("verification_boot", raw)

        code, raw = self._req(
            "POST",
            "/api/items",
            {
                "title": "A/B pair",
                "track": "support",
                "stage": "verifying",
                "spec": {
                    "support": {
                        "verification_boot": {
                            "node_cost": 1,
                            "legs": [
                                {"label": "control", "recipe_path": "recipes/a.yaml"},
                                {
                                    "label": "treated",
                                    "recipe_path": "recipes/a.yaml",
                                    "overrides": ["extra_args=--disable-cuda-graph"],
                                },
                            ],
                        }
                    }
                },
            },
        )
        self.assertEqual(code, 201, raw)
        item = json.loads(raw)["item"]
        self.assertEqual(item["stage"], "verifying")
        self.assertEqual(
            item["spec"]["support"]["verification_boot"]["legs"][1]["label"], "treated"
        )

    def test_troubleshooting_status_is_daemon_owned_and_stop_escalates(self) -> None:
        self.assertEqual(
            self._req("POST", "/api/items", {"title": "bad", "status": "troubleshooting"})[0],
            400,
        )
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="flaky", stage=Stage.FIT_ASSESSMENT, status=ItemStatus.QUEUED
        )
        self.assertEqual(
            self._req(
                "POST",
                f"/api/items/{item.id}/reassess",
                {"status": "troubleshooting"},
            )[0],
            400,
        )
        self.db.transition_item(item.id, to_status=ItemStatus.RUNNING)
        self.db.transition_item(item.id, to_status=ItemStatus.TROUBLESHOOTING)
        self.db.append_event(
            "item",
            item.id,
            "troubleshooting.started",
            actor="triage-agent",
            payload={"attempt": 1},
        )
        code, raw = self._req(
            "POST",
            f"/api/items/{item.id}/stop-troubleshooting",
            {"actor": "operator", "reason": "operator takes over"},
        )
        self.assertEqual(code, 200)
        body = json.loads(raw)
        # Production escalations pause in awaiting_approval (support-only invariant).
        self.assertEqual(body["item"]["status"], ItemStatus.AWAITING_APPROVAL.value)
        self.assertEqual(body["gate"]["gate_type"], GateType.FAILURE_TRIAGE.value)
        self.assertEqual(body["gate"]["details"]["origin"], "operator")
        gate_events = [
            e
            for e in self.db.list_events(entity_type="gate")
            if e.payload.get("gate_type") == "failure_triage"
        ]
        self.assertEqual(gate_events[0].actor, "operator")
        stop_events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id)
            if e.event_type == "troubleshooting.escalated"
        ]
        self.assertEqual(stop_events[0].actor, "operator")
        self.assertEqual(stop_events[0].payload["origin"], "operator")
        graph = json.loads(self._req("GET", "/api/graph")[1])
        node = next(n for n in graph["nodes"] if n["id"] == item.id)
        self.assertEqual(node["troubleshooting_attempts"], 1)
        self.assertIn("last_error_sig", node)

    def test_board_snapshot_serves_cached_reads(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Snapshot item",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        self.db.open_gate(item.id, GateType.POST_FIT, "snapshot gate")
        before_graph = json.loads(self._req("GET", "/api/graph")[1])
        before_gates = json.loads(self._req("GET", "/api/gates")[1])["gates"]
        self.api.refresh_board_snapshot()
        self.assertEqual(json.loads(self._req("GET", "/api/graph")[1]), before_graph)
        self.assertEqual(json.loads(self._req("GET", "/api/gates")[1])["gates"], before_gates)
        with (
            mock.patch.object(self.db, "list_items", side_effect=AssertionError("rebuild")),
            mock.patch.object(self.db, "list_events", side_effect=AssertionError("rebuild")),
            mock.patch.object(FactoryAPI, "_gate_payload", side_effect=AssertionError("rebuild")),
        ):
            self.assertEqual(self._req("GET", "/api/graph")[0], 200)
            self.assertEqual(self._req("GET", "/api/gates")[0], 200)

    def test_gate_decision_refresh_keeps_board_reads_off_the_db(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Snapshot decision",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(item.id, GateType.POST_FIT, "snapshot decision")
        self.assertEqual(self._req("GET", "/api/graph")[0], 200)
        code, raw = self._req(
            "POST", f"/api/gates/{gate.id}/approve", {"actor": "operator", "note": "ship it"}
        )
        self.assertEqual(code, 200, raw)

        with (
            mock.patch.object(self.db, "list_items", side_effect=AssertionError("rebuild")),
            mock.patch.object(self.db, "list_events", side_effect=AssertionError("rebuild")),
            mock.patch.object(FactoryAPI, "_gate_payload", side_effect=AssertionError("rebuild")),
        ):
            code, raw = self._req("GET", "/api/gates")
            self.assertEqual(code, 200)
            row = next(row for row in json.loads(raw)["gates"] if row["id"] == gate.id)
            self.assertEqual(row["status"], "approved")
            code, raw = self._req("GET", "/api/graph")
            self.assertEqual(code, 200)
            node = next(node for node in json.loads(raw)["nodes"] if node["id"] == item.id)
            self.assertEqual(node["pending_gates"], [])

    def test_graph_exposes_machines_drain_and_ordered_critical_path(self) -> None:
        ids = []
        for title, estimate in (("A", 1.0), ("B", 2.0), ("C", 3.0)):
            code, raw = self._req("POST", "/api/items", {"title": title, "estimate_h": estimate})
            self.assertEqual(code, 201)
            ids.append(json.loads(raw)["item"]["id"])
        for blocker, blocked in ((ids[0], ids[1]), (ids[1], ids[2])):
            code, _ = self._req("POST", "/api/dependencies", {"blocker_id": blocker, "blocked_id": blocked})
            self.assertEqual(code, 201)
        support = self.db.create_item(kind=ItemKind.MODEL, title="Support item", track="support")
        # Direct DB seeds bypass the API write path, so publish them explicitly;
        # a request never rebuilds the tick-refreshed snapshot.
        self.api.refresh_board_snapshot()

        code, raw = self._req("GET", "/api/graph")
        self.assertEqual(code, 200)
        graph = json.loads(raw)
        machines = {m["track"]: m for m in graph["machines"]}
        self.assertEqual(set(machines), {"production", "support", "discovery"})
        self.assertIn("researching", machines["support"]["states"])
        self.assertIn("intake_new", machines["discovery"]["states"])
        self.assertEqual(machines["production"]["terminal"], ["done", "retired"])
        self.assertEqual(machines["support"]["terminal"], ["done", "retired"])

        nodes = {n["id"]: n for n in graph["nodes"]}
        self.assertEqual(nodes[ids[2]]["critical_path"]["ids"], ids[:2])
        self.assertAlmostEqual(nodes[ids[2]]["critical_path"]["hours"], 6.0)
        self.assertEqual(nodes[ids[0]]["critical_path"], {"ids": [], "hours": 1.0})
        self.assertEqual(nodes[ids[2]]["drain"], {"stage": "done", "remaining_states": 4})
        self.assertEqual(nodes[ids[2]]["track"], "production")
        self.assertEqual(nodes[ids[2]]["target_lane"], "")
        self.assertEqual(nodes[support.id]["track"], "support")
        self.assertEqual(nodes[support.id]["drain"], {"stage": "done", "remaining_states": 4})

    def test_status_carries_the_discovery_track_stage_state(self) -> None:
        self.db.upsert_stage_state(
            Stage.INTAKE_NEW,
            started_at="2026-12-14T00:00:00.000000Z",
            finished_at="2026-12-14T00:00:01.000000Z",
            outcome="ok",
            detail="promoted 1",
        )

        body = self.api.handle("GET", "/api/status").body

        self.assertEqual(body["discovery_track"]["intake_new"]["last_outcome"], "ok")
        self.assertEqual(body["discovery_track"]["intake_new"]["last_detail"], "promoted 1")
        self.assertEqual(body["discovery_track"]["intake_repin"], {})

    def test_graph_readiness_states(self) -> None:
        def active(item_id: str) -> None:
            self.db.create_item(
                item_id=item_id,
                kind=ItemKind.MODEL,
                title=item_id,
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
            )

        for item_id in ("A", "B", "C", "D", "Y", "S"):
            active(item_id)
        self.db.add_dependency("A", "B")
        self.db.add_dependency("B", "C")

        # Terminal blockers resolve: done and retired both unblock their downstream card.
        self.db.create_item(
            item_id="X", kind=ItemKind.MODEL, title="X", stage=Stage.DONE, status=ItemStatus.DONE
        )
        self.db.add_dependency("X", "Y")
        self.db.create_item(
            item_id="R", kind=ItemKind.MODEL, title="R", stage=Stage.RETIRED, status=ItemStatus.RETIRED
        )
        self.db.add_dependency("R", "S")

        code, raw = self._req("GET", "/api/graph")
        self.assertEqual(code, 200)
        nodes = {n["id"]: n for n in json.loads(raw)["nodes"]}
        self.assertEqual(nodes["A"]["readiness"], "ready")
        self.assertEqual(nodes["B"]["readiness"], "blocked")
        # Negative control: C is a leaf (no downstream dependents) but its blocker is unresolved.
        self.assertEqual(nodes["C"]["readiness"], "blocked")
        self.assertEqual(nodes["D"]["readiness"], "shippable")
        self.assertEqual(nodes["Y"]["readiness"], "shippable")
        self.assertEqual(nodes["S"]["readiness"], "shippable")

    def test_advance_walks_support_items_and_refuses_production(self) -> None:
        code, raw = self._req("POST", "/api/items", {"title": "Support item", "track": "support"})
        self.assertEqual(code, 201)
        item = json.loads(raw)["item"]
        for expected in ("researching", "authoring", "verifying"):
            code, raw = self._req("POST", f"/api/items/{item['id']}/advance", {})
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw)["item"]["stage"], expected)
        code, raw = self._req(
            "POST",
            f"/api/items/{item['id']}/advance",
            {"no_pr_reason": "operator advance: no PR recorded"},
        )
        self.assertEqual(code, 200)
        done = json.loads(raw)["item"]
        self.assertEqual((done["stage"], done["status"]), ("done", "done"))
        self.assertEqual(done["spec"]["support"]["no_pr_reason"], "operator advance: no PR recorded")
        self.assertEqual(self._req("POST", f"/api/items/{item['id']}/advance", {})[0], 400)

        code, raw = self._req("POST", "/api/items", {"title": "Production item"})
        production = json.loads(raw)["item"]
        self.assertEqual(self._req("POST", f"/api/items/{production['id']}/advance", {})[0], 400)

    def test_reassess_reclassifies_tracks_and_refuses_bad_pairs(self) -> None:
        code, raw = self._req("POST", "/api/items", {"title": "Production item"})
        self.assertEqual(code, 201)
        item = json.loads(raw)["item"]
        code, raw = self._req(
            "POST",
            f"/api/items/{item['id']}/reassess",
            {"track": "support", "stage": "researching", "reason": "research track"},
        )
        self.assertEqual(code, 200)
        moved = json.loads(raw)["item"]
        self.assertEqual(
            (moved["track"], moved["stage"], moved["status"]),
            ("support", "researching", "queued"),
        )
        self.assertEqual(
            self._req(
                "POST",
                f"/api/items/{item['id']}/reassess",
                {"track": "support", "stage": "fit_assessment"},
            )[0],
            400,
        )
        code, raw = self._req(
            "POST", f"/api/items/{item['id']}/reassess", {"track": "support", "stage": "done"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["item"]["status"], "done")

    def test_graph_sources_drain_and_shipped_api(self) -> None:
        code, raw = self._req(
            "POST",
            "/api/items",
            {"title": "Discovered", "track": "discovery", "source": "discovery"},
        )
        self.assertEqual(code, 201)
        disc = json.loads(raw)["item"]
        self.assertEqual(disc["source"], "discovery")

        blocker = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Maintenance blocker",
            track="support",
            stage=Stage.RESEARCHING,
            source="maintenance",
        )
        blocked = self.db.create_item(
            kind=ItemKind.MODEL, title="Blocked arm", stage=Stage.FIT_ASSESSMENT
        )
        self.db.add_dependency(blocker.id, blocked.id)
        done = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Shipped arm",
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        raw_conn = sqlite3.connect(str(self.db.db_path))
        try:
            raw_conn.execute(
                "UPDATE items SET shipped_at = updated_at WHERE id = ?", (done.id,)
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        # Direct DB seeds bypass the API write path; publish them before reading.
        self.api.refresh_board_snapshot()
        code, raw = self._req("GET", "/api/graph")
        self.assertEqual(code, 200)
        graph = json.loads(raw)
        nodes = {n["id"]: n for n in graph["nodes"]}
        self.assertEqual(nodes["source:discovery"]["kind"], "source")
        self.assertEqual(nodes["source:discovery"]["count"], 1)
        self.assertEqual(nodes["source:operator"]["count"], 1)
        self.assertEqual(nodes["source:maintenance"]["count"], 1)
        self.assertEqual(nodes["drain:shipped"]["kind"], "drain")
        self.assertNotIn(done.id, nodes)
        self.assertEqual(graph["omitted_terminal"], 1)
        self.assertEqual(graph["item_count"], len(self.db.list_items()))
        self.assertEqual(graph["unreachable"], [])
        self.assertEqual(nodes[blocked.id]["kind"], "item")
        self.assertEqual(nodes[blocked.id]["source"], "operator")

        drain_edges = [e for e in graph["edges"] if e["blocked_id"] == "drain:shipped"]
        drain_sources = {e["blocker_id"] for e in drain_edges}
        self.assertIn(blocked.id, drain_sources)
        self.assertIn(disc["id"], drain_sources)
        self.assertNotIn(done.id, drain_sources)
        self.assertNotIn(blocker.id, drain_sources)
        for item_id in (disc["id"], blocker.id, blocked.id):
            inbound = [
                e
                for e in graph["edges"]
                if e["blocked_id"] == item_id
                and e["kind"] == "flow"
                and e["blocker_id"].startswith("source:")
            ]
            self.assertEqual(len(inbound), 1)
        self.assertTrue(
            any(
                e["blocker_id"] == blocker.id
                and e["blocked_id"] == blocked.id
                and e["kind"] == "blocker"
                for e in graph["edges"]
            )
        )

        code, raw = self._req("GET", "/api/shipped")
        self.assertEqual(code, 200)
        shipped = json.loads(raw)
        self.assertEqual(shipped["window_days"], 7)
        self.assertEqual([it["id"] for it in shipped["items"]], [done.id])
        self.assertTrue(shipped["items"][0]["shipped_at"])

        code, raw = self._req(
            "POST", f"/api/items/{blocker.id}/reassess", {"source": "discovery"}
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["item"]["source"], "discovery")
        self.assertEqual(json.loads(raw)["item"]["stage"], "researching")
        self.assertEqual(
            self._req(
                "POST",
                f"/api/items/{blocker.id}/reassess",
                {
                    "track": "support",
                    "stage": "researching",
                    "status": "queued",
                    "source": "discovery",
                },
            )[0],
            400,
        )

    def test_discovery_items_use_their_own_page_and_never_the_gate_inbox(self) -> None:
        disc = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Discovery Card",
            model_repo="org/fresh-nvfp4",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            spec={
                "source_urls": ["https://huggingface.co/org/fresh-nvfp4"],
                "quantization": "nvfp4",
                "license": "Apache-2.0",
                "rationale": "new 4-bit checkpoint",
            },
        )
        code, raw = self._req("GET", "/api/items?track=discovery")
        self.assertEqual(code, 200)
        # The page shows the two holding stages, never a retired card.
        cards = [
            it
            for it in json.loads(raw)["items"]
            if it["stage"] in {"intake_new", "intake_repin"}
        ]
        self.assertEqual([it["id"] for it in cards], [disc.id])
        self.assertEqual(cards[0]["spec"]["source_urls"], ["https://huggingface.co/org/fresh-nvfp4"])
        self.assertEqual(json.loads(self._req("GET", "/api/gates?status=pending")[1])["gates"], [])

        # Reject retires the candidate and clears it from the Discovery page.
        code, raw = self._req("POST", f"/api/items/{disc.id}/cancel", {"reason": "web-ui: discovery reject"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["item"]["stage"], Stage.RETIRED.value)
        remaining = [
            it
            for it in json.loads(self._req("GET", "/api/items?track=discovery")[1])["items"]
            if it["stage"] in {"intake_new", "intake_repin"}
        ]
        self.assertEqual(remaining, [])
        self.assertEqual(json.loads(self._req("GET", "/api/gates?status=pending")[1])["gates"], [])

    def test_sse_events_filter_by_entity_type_and_id(self) -> None:
        self.db.append_event("discovery", "disc-a", "discovery.progress", actor="discovery", payload={"line": "a"})
        self.db.append_event("discovery", "disc-b", "discovery.progress", actor="discovery", payload={"line": "b"})
        self.db.append_event("item", "item-x", "item.created", payload={"title": "x"})

        code, body = self._req("GET", "/api/events?once=1&entity_type=discovery&entity_id=disc-a")
        self.assertEqual(code, 200)
        self.assertIn("disc-a", body)
        self.assertNotIn("disc-b", body)
        self.assertNotIn("event: item.created", body)

        code, body = self._req("GET", "/api/events?once=1&entity_type=item")
        self.assertEqual(code, 200)
        self.assertIn("event: item.created", body)
        self.assertNotIn("event: discovery.progress", body)

        code, body = self._req("GET", "/api/events?once=1&entity_id=disc-b")
        self.assertEqual(code, 200)
        self.assertIn("disc-b", body)
        self.assertNotIn("disc-a", body)

    def test_full_rest_surface_and_conflict_guards(self) -> None:
        # 1. Create two items and dependency; cycle rejected with 409.
        c1, r1 = self._req("POST", "/api/items", {"title": "Item A", "estimate_h": 1.0})
        c2, r2 = self._req("POST", "/api/items", {"title": "Item B", "estimate_h": 2.0})
        self.assertEqual((c1, c2), (201, 201))
        id_a = json.loads(r1)["item"]["id"]
        id_b = json.loads(r2)["item"]["id"]

        self.assertEqual(self._req("POST", "/api/dependencies", {"blocker_id": id_a, "blocked_id": id_b})[0], 201)
        self.assertEqual(self._req("POST", "/api/dependencies", {"blocker_id": id_b, "blocked_id": id_a})[0], 409)

        # 2. Graph shows weight arithmetic and edge.
        cg, rg = self._req("GET", "/api/graph")
        self.assertEqual(cg, 200)
        g = json.loads(rg)
        blocker_edges = [e for e in g["edges"] if e.get("kind") == "blocker"]
        self.assertEqual(len(blocker_edges), 1)
        node_a = next(n for n in g["nodes"] if n["id"] == id_a)
        self.assertAlmostEqual(node_a["weight"], -1.0)

        # 3. Gate approval advances item.
        gate = self.db.open_gate(id_a, GateType.POST_FIT, summary="approve fit")
        ca, ra = self._req("POST", f"/api/gates/{gate.id}/approve", {"actor": "op", "note": "ship it"})
        self.assertEqual(ca, 200)
        self.assertEqual(json.loads(ra)["item"]["stage"], Stage.PRE_PRODUCTION.value)

        # 4. A fence holding a booked gap refuses unfence without force=True.
        cf, rf = self._req(
            "POST",
            "/api/fences",
            {
                "node_ids": ["node-35"],
                "workload": "production-agent",
                "reason": "prod",
                "workload_spec": dict(self.GAP_WORKLOAD),
            },
        )
        self.assertEqual(cf, 201)
        fence_id = json.loads(rf)["fence"]["id"]
        self.assertEqual(
            self._req(
                "POST",
                "/api/gaps",
                {
                    "fence_lease_id": fence_id,
                    "start_at": time.time() + 3600,
                    "end_at": time.time() + 7200,
                    "reason": "nightly",
                    "creator": "op",
                },
            )[0],
            201,
        )
        self.assertEqual(
            self._req("DELETE", "/api/fences", {"lease_id": fence_id, "reason": "nope", "force": False})[0],
            409,
        )
        self.assertEqual(
            self._req("DELETE", "/api/fences", {"lease_id": fence_id, "reason": "ok", "force": True})[0],
            200,
        )

        # 5. Export JSON and Markdown.
        ce_j, re_j = self._req("GET", "/api/export?format=json")
        self.assertEqual(ce_j, 200)
        self.assertIn("items", json.loads(re_j))
        ce_m, re_m = self._req("GET", "/api/export?format=md")
        self.assertEqual(ce_m, 200)
        self.assertIn("# Autofactory Snapshot", re_m)

    def test_ship_or_retire_decision_verbs(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Ship or retire",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id, GateType.SHIP_OR_RETIRE, summary="rec ship", details={"recommendation": "ship"}
        )
        code, body = self._req("POST", f"/api/gates/{gate.id}/ship", {"actor": "op", "note": "go"})
        self.assertEqual(code, 200)
        payload = json.loads(body)
        self.assertEqual(payload["gate"]["status"], "approved")
        self.assertEqual(payload["gate"]["details"]["recommendation"], "ship")
        self.assertEqual(payload["item"]["stage"], "inclusion_assessment")
        self.assertEqual(payload["item"]["status"], "queued")

        retire_item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Retire",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        retire_gate = self.db.open_gate(
            retire_item.id, GateType.SHIP_OR_RETIRE, summary="rec ship", details={"recommendation": "ship"}
        )
        code, body = self._req("POST", f"/api/gates/{retire_gate.id}/retire", {"actor": "op"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["gate"]["details"]["recommendation"], "retire")

        fit_item = self.db.create_item(
            kind=ItemKind.MODEL, title="Fit", stage=Stage.FIT_ASSESSMENT, status=ItemStatus.QUEUED
        )
        fit_gate = self.db.open_gate(fit_item.id, GateType.POST_FIT, summary="fit")
        code, _ = self._req("POST", f"/api/gates/{fit_gate.id}/ship", {"actor": "op"})
        self.assertEqual(code, 400)

    def test_spent_retest_gate_refuses_a_blind_approve(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Spent retest",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            summary="retest budget spent",
            details={"recommendation": "retest", "retest_cap_exhausted": True},
        )
        code, body = self._req("POST", f"/api/gates/{gate.id}/approve", {"actor": "agent"})
        self.assertEqual(code, 409)
        self.assertIn("ship or retire", json.loads(body)["detail"])
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        # An explicit terminal decision still closes it.
        code, body = self._req("POST", f"/api/gates/{gate.id}/retire", {"actor": "op"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["gate"]["details"]["recommendation"], "retire")

    def test_fence_routes_without_lease_manager(self) -> None:
        """A bare FactoryAPI still fences and unfences through DB primitives + audit log."""
        bare = FactoryAPI(self.db)
        created = bare.handle(
            "POST",
            "/api/fences",
            {"node_ids": ["node-34"], "workload": "qa-bare", "reason": "bare api"},
        )
        self.assertEqual(created.status, 201)
        fence_id = created.body["fence"]["id"]
        released = bare.handle(
            "DELETE", "/api/fences", {"lease_id": fence_id, "reason": "done", "force": True}
        )
        self.assertEqual(released.status, 200)
        self.assertNotEqual(self.db.get_lease(fence_id).released_at, "")

        audit = self.db.list_fence_audit_log()
        self.assertEqual([entry.action.value for entry in audit], ["fence", "unfence"])
        self.assertTrue(audit[1].forced)

        prod = bare.handle(
            "POST",
            "/api/fences",
            {
                "node_ids": ["node-33"],
                "workload": "production-bare",
                "reason": "prod",
                "workload_spec": dict(self.GAP_WORKLOAD),
            },
        )
        self.assertEqual(prod.status, 201)
        prod_id = prod.body["fence"]["id"]
        booked = bare.handle(
            "POST",
            "/api/gaps",
            {
                "fence_lease_id": prod_id,
                "start_at": time.time() + 3600,
                "end_at": time.time() + 7200,
                "reason": "nightly",
                "creator": "op",
            },
        )
        self.assertEqual(booked.status, 201)
        self.assertEqual(
            bare.handle(
                "DELETE", "/api/fences", {"lease_id": prod_id, "reason": "nope", "force": False}
            ).status,
            409,
        )
        self.assertEqual(
            bare.handle(
                "DELETE", "/api/fences", {"lease_id": prod_id, "reason": "ok", "force": True}
            ).status,
            200,
        )

        self.assertEqual(
            bare.handle("DELETE", "/api/fences", {"lease_id": "missing", "reason": "x"}).status,
            404,
        )
        manual = self.db.create_lease(
            holder="op",
            purpose="manual",
            node_ids=["node-32"],
            reason="manual",
            expires_at=time.time() + 3600,
        )
        self.assertEqual(
            bare.handle("DELETE", "/api/fences", {"lease_id": manual.id, "reason": "x"}).status,
            409,
        )
        unknown = bare.handle(
            "POST",
            "/api/fences",
            {"node_ids": ["node-99"], "workload": "qa", "reason": "t"},
        )
        self.assertEqual(unknown.status, 404)

        # The manager path reports the same refusal instead of a 500.
        code, raw = self._req(
            "POST", "/api/fences", {"node_ids": ["node-99"], "workload": "qa", "reason": "t"}
        )
        self.assertEqual(code, 404)
        self.assertIn("unknown fleet node", raw)

    def test_a_created_sparkrun_fence_derives_narrow_checks(self) -> None:
        recipe = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
        code, raw = self._req(
            "POST",
            "/api/fences",
            {
                "node_ids": ["node-34"],
                "workload": "production-serve",
                "reason": "derive checks",
                "workload_spec": {
                    "kind": "sparkrun",
                    "name": recipe,
                    "stop": f"sparkrun stop {recipe} -H host-a",
                    "start": f"sparkrun run {recipe} -H host-a",
                },
            },
        )
        self.assertEqual(code, 201, raw)
        spec = json.loads(raw)["fence"]["workload_spec"]
        self.assertEqual(
            spec["healthy_check"],
            f"sparkrun status | grep -qF -- '{recipe} '",
        )
        self.assertIn(f"grep -qF -- '{recipe} '", spec["gone_check"])
        self.assertNotIn("&& false", spec["gone_check"])

    GAP_WORKLOAD = {
        "kind": "sparkrun",
        "name": "prod-serve",
        "stop": "stop-serve",
        "gone_check": "pgrep -f serve || true",
        "start": "start-serve",
        "healthy_check": "curl -sf localhost:8000/health",
    }

    def _fence(self, *, workload_spec=None, nodes=None) -> str:
        result = self.lm.fence(
            nodes or ["node-35"],
            workload="production-serve",
            workload_spec=workload_spec,
            reason="prod",
            actor="operator",
            origin="operator",
        )
        self.assertEqual(type(result).__name__, "Lease")
        return result.id

    def test_fence_edit_changes_only_recorded_fields_and_audits_before_after(self) -> None:
        fence_id = self._fence(workload_spec=dict(self.GAP_WORKLOAD))
        before = self.db.get_lease(fence_id)
        new_name = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
        new_checks = {
            "gone_check": f"! sparkrun status | grep -qF -- {new_name}",
            "healthy_check": f"sparkrun status | grep -qF -- {new_name}",
        }
        code, raw = self._req(
            "PATCH",
            f"/api/fences/{fence_id}",
            {
                "name": new_name,
                "start_command": f"sparkrun run {new_name} --cluster WOPR",
                "stop_command": f"sparkrun stop {new_name} --cluster WOPR",
                **new_checks,
                "reason": "correct the recorded workload",
                "actor": "operator",
            },
        )
        self.assertEqual(code, 200, raw)
        fence = json.loads(raw)["fence"]
        self.assertEqual(fence["workload_spec"]["name"], new_name)
        self.assertEqual(
            fence["workload_spec"]["start"], f"sparkrun run {new_name} --cluster WOPR"
        )
        self.assertEqual(
            fence["workload_spec"]["stop"], f"sparkrun stop {new_name} --cluster WOPR"
        )
        self.assertEqual(fence["workload_spec"]["gone_check"], new_checks["gone_check"])
        self.assertEqual(
            fence["workload_spec"]["healthy_check"], new_checks["healthy_check"]
        )
        self.assertEqual(fence["workload_spec"]["kind"], before.workload_spec["kind"])
        self.assertEqual(fence["node_ids"], list(before.node_ids))
        self.assertEqual(fence["workload"], before.workload)
        self.assertEqual(fence["reason"], before.reason)
        self.assertTrue(fence["permanent"])
        self.assertEqual(fence["released_at"], "")

        entry = self.db.list_fence_audit_log()[-1]
        self.assertEqual(entry.action.value, "edit")
        self.assertEqual(entry.lease_id, fence_id)
        self.assertEqual(entry.actor, "operator")
        self.assertEqual(entry.reason, "correct the recorded workload")
        self.assertEqual(
            entry.detail["fields"],
            ["gone_check", "healthy_check", "name", "start", "stop"],
        )
        self.assertEqual(entry.detail["before"]["name"], before.workload_spec["name"])
        self.assertEqual(entry.detail["after"]["name"], new_name)
        self.assertEqual(
            entry.detail["before"]["gone_check"], before.workload_spec["gone_check"]
        )
        self.assertEqual(entry.detail["after"]["gone_check"], new_checks["gone_check"])
        self.assertEqual(
            entry.detail["after"]["healthy_check"], new_checks["healthy_check"]
        )

        code, raw = self._req("GET", f"/api/fences/{fence_id}")
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["fence"]["workload_spec"]["name"], new_name)
        listed = json.loads(self._req("GET", "/api/fences")[1])["fences"]
        self.assertEqual([row["id"] for row in listed], [fence_id])

    def test_fence_edit_refuses_placement_changes_and_bad_values(self) -> None:
        fence_id = self._fence(workload_spec=dict(self.GAP_WORKLOAD))
        refused = (
            {"node_ids": ["node-34"]},
            {"workload": "something-else"},
            {"workload_spec": self.GAP_WORKLOAD},
            {"kind": "container"},
            {"purpose": "manual"},
            {"released_at": "2026-12-12T00:00:00Z"},
        )
        for extra in refused:
            code, raw = self._req(
                "PATCH",
                f"/api/fences/{fence_id}",
                {"name": "new-name", "reason": "try", **extra},
            )
            self.assertEqual(code, 400, raw)
            detail = json.loads(raw)["detail"]
            if "node_ids" in extra:
                self.assertIn("nodes-changed", detail)
            else:
                self.assertIn(list(extra)[0], detail)
        self.assertEqual(self.db.get_lease(fence_id).workload_spec, self.GAP_WORKLOAD)

        for bad in ({"name": ""}, {"name": 7}, {"start_command": ""},
                    {"stop_command": "   "}, {"gone_check": ""}, {"healthy_check": 5}):
            code, raw = self._req(
                "PATCH", f"/api/fences/{fence_id}", {"reason": "try", **bad}
            )
            self.assertEqual(code, 400, raw)
        code, raw = self._req("PATCH", f"/api/fences/{fence_id}", {"name": "x"})
        self.assertEqual(code, 400, raw)
        self.assertIn("reason", json.loads(raw)["detail"])
        self.assertEqual(self.db.get_lease(fence_id).workload_spec, self.GAP_WORKLOAD)

        code, _ = self._req(
            "PATCH", "/api/fences/missing", {"name": "x", "reason": "try"}
        )
        self.assertEqual(code, 404)
        manual = self.db.create_lease(
            holder="op",
            purpose="manual",
            node_ids=["node-32"],
            reason="manual",
            expires_at=time.time() + 3600,
        )
        code, raw = self._req(
            "PATCH", f"/api/fences/{manual.id}", {"name": "x", "reason": "try"}
        )
        self.assertEqual(code, 409)

    def _gap_body(self, fence_id: str, **overrides: object) -> dict:
        now = time.time()
        body = {
            "fence_lease_id": fence_id,
            "start_at": now + 3600,
            "end_at": now + 7200,
            "reason": "nightly window",
            "creator": "operator",
        }
        body.update(overrides)
        return body

    def test_gap_create_list_and_cancel_round_trip(self) -> None:
        fence_id = self._fence(workload_spec=self.GAP_WORKLOAD)
        code, raw = self._req("POST", "/api/gaps", self._gap_body(fence_id))
        self.assertEqual(code, 201, raw)
        gap_id = json.loads(raw)["gap"]["id"]

        fleet = json.loads(self._req("GET", "/api/fleet")[1])
        self.assertEqual([gap["id"] for gap in fleet["gaps"]], [gap_id])
        self.assertEqual(
            [entry["action"] for entry in fleet["gap_audit_log"]], ["created"]
        )
        self.assertEqual(fleet["gap_audit_log"][0]["gap_id"], gap_id)

        code, raw = self._req("DELETE", f"/api/gaps/{gap_id}", {"reason": "storm"})
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["gap"]["cancel_reason"], "storm")
        fleet = json.loads(self._req("GET", "/api/fleet")[1])
        self.assertNotEqual(fleet["gaps"][0]["cancelled_at"], "")
        self.assertEqual(
            [entry["action"] for entry in fleet["gap_audit_log"]],
            ["created", "cancelled"],
        )

    def test_gap_without_a_recorded_workload_is_refused_with_its_reason(self) -> None:
        fence_id = self._fence()  # no typed workload record
        code, raw = self._req("POST", "/api/gaps", self._gap_body(fence_id))
        self.assertEqual(code, 400, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["detail"], "no-workload")

    def test_gap_refusals_report_the_stable_reason_not_a_500(self) -> None:
        fence_id = self._fence(workload_spec=self.GAP_WORKLOAD)
        cases = {
            "missing-window": self._gap_body(fence_id, start_at=None, end_at=None),
            "end-not-after-start": self._gap_body(
                fence_id, start_at=time.time() + 7200, end_at=time.time() + 3600
            ),
            "incomplete-recurrence": self._gap_body(fence_id, weekdays=[0]),
        }
        for reason, body in cases.items():
            code, raw = self._req("POST", "/api/gaps", body)
            self.assertEqual(code, 400, f"{reason}: {raw}")
            self.assertEqual(json.loads(raw)["detail"], reason)

    def test_logs_endpoint_returns_tail_of_configured_log(self) -> None:
        log_file = Path(self._td.name) / "autofactoryd.log"
        log_file.write_text("first\nsecond\nthird\n", encoding="utf-8")
        self.api.log_path = log_file

        code, raw = self._req("GET", "/api/logs?lines=2")
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual(body["path"], str(log_file))
        self.assertEqual(body["lines"], ["second", "third"])
        self.assertEqual(body["size"], len(log_file.read_bytes()))

    def test_unexpected_route_error_returns_500_and_logs(self) -> None:
        with mock.patch.object(self.api.db, "list_items", side_effect=RuntimeError("db exploded")):
            with self.assertLogs("autofactory", "ERROR"):
                code, raw = self._req("GET", "/api/items")
        self.assertEqual(code, 500)
        body = json.loads(raw)
        self.assertEqual(body["error"], "internal_error")
        self.assertIn("RuntimeError", body["detail"])

    def test_lane_registry_contract(self) -> None:
        repo = Path(self._td.name) / "repo"
        (repo / "recipes" / "qwen4").mkdir(parents=True)
        (repo / "recipes" / "explore").mkdir()
        sentinel = "hand-written lane doc\n"
        (repo / "recipes" / "qwen4" / "README.md").write_text(sentinel, encoding="utf-8")
        self.api.repo_dir = repo

        code, raw = self._req("GET", "/api/lanes")
        self.assertEqual(code, 200)
        lanes = json.loads(raw)["lanes"]
        self.assertIn("qwen4", lanes)
        self.assertIn("explore", lanes)

        self.assertEqual(self._req("POST", "/api/lanes", {"name": "media"})[0], 201)
        code, raw = self._req("GET", "/api/lanes")
        self.assertIn("media", json.loads(raw)["lanes"])
        scaffold = (repo / "recipes" / "media" / "README.md").read_text(encoding="utf-8")
        self.assertEqual(scaffold, "# media lane\n\n**No arm ships yet.** Arms land here as they ship.\n")

        self.assertEqual(self._req("POST", "/api/lanes", {"name": "media"})[0], 409)
        self.assertEqual((repo / "recipes" / "media" / "README.md").read_text(encoding="utf-8"), scaffold)
        # An existing lane is never re-scaffolded, whatever its README holds.
        self.assertEqual(self._req("POST", "/api/lanes", {"name": "qwen4"})[0], 409)
        self.assertEqual((repo / "recipes" / "qwen4" / "README.md").read_text(encoding="utf-8"), sentinel)
        self.assertEqual(self._req("POST", "/api/lanes", {"name": "../evil"})[0], 400)
        self.assertFalse((repo / "evil").exists())

        code, _ = self._req("POST", "/api/items", {"title": "lane item", "target_lane": "zz-lane"})
        self.assertEqual(code, 201)
        code, raw = self._req("GET", "/api/lanes")
        self.assertEqual(code, 200)
        self.assertIn("zz-lane", json.loads(raw)["lanes"])


    def _fit_item(self, title: str, **kwargs):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
            **kwargs,
        )

    def test_gate_class_filters_keep_technical_gates_out_of_the_owner_inbox(self) -> None:
        owner_item = self._fit_item("Owner Arm", estimate_h=2.0)
        owner_gate = self.db.open_gate(
            owner_item.id,
            GateType.SHIP_OR_RETIRE,
            "ship it",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship?",
            },
        )
        tech_item = self._fit_item("Tech Arm", estimate_h=1.5)
        tech_gate = gates.open_technical_gate(
            self.db,
            tech_item,
            GateType.FAILURE_TRIAGE,
            "technical failure",
            details={
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "what next?",
            },
            actor="test",
        )

        code, raw = self._req("GET", "/api/gates?status=pending&class=owner")
        self.assertEqual(code, 200)
        owner_ids = [gate["id"] for gate in json.loads(raw)["gates"]]
        self.assertEqual(owner_ids, [owner_gate.id])

        code, raw = self._req("GET", "/api/gates?class=technical&active=1")
        self.assertEqual(code, 200)
        technical = json.loads(raw)["gates"]
        self.assertEqual([gate["id"] for gate in technical], [tech_gate.id])
        payload = technical[0]
        self.assertEqual(payload["class"], "technical")
        self.assertEqual(payload["state"], "waiting")
        self.assertEqual(payload["tier"], 2)
        self.assertEqual(payload["tier_history"], [])
        self.assertIn("last_agent_update", payload)
        self.assertGreaterEqual(payload["age_s"], 0)
        self.assertEqual(payload["estimate_h"], 1.5)
        self.assertEqual(payload["recorded_h"], 0.0)
        self.assertEqual(payload["recorded_usd"], 0.0)
        self.assertGreater(payload["remaining_budget_usd"], 0.0)
        self.assertIsNone(payload["latest_receipt"])
        self.assertEqual(payload["item"]["stage"], Stage.FIT_ASSESSMENT.value)

        code, raw = self._req("GET", "/api/gates")
        self.assertEqual(
            sorted(gate["id"] for gate in json.loads(raw)["gates"]),
            sorted([owner_gate.id, tech_gate.id]),
        )
        code, raw = self._req("GET", "/api/gates?status=pending")
        self.assertEqual([gate["id"] for gate in json.loads(raw)["gates"]], [owner_gate.id])

        self.db.resolve_gate(
            owner_gate.id,
            GateStatus.APPROVED,
            actor="op",
            next_item_stage=Stage.PRE_PRODUCTION,
            next_item_status=ItemStatus.QUEUED,
        )
        code, raw = self._req("GET", "/api/gates?status=pending&class=owner")
        self.assertEqual(json.loads(raw)["gates"], [])
        code, raw = self._req("GET", "/api/gates?class=owner&include_resolved=1")
        resolved_ids = [gate["id"] for gate in json.loads(raw)["gates"]]
        self.assertIn(owner_gate.id, resolved_ids)

    def test_gates_endpoint_hides_a_pending_gate_bound_to_a_retired_item(self) -> None:
        retired_item = self._fit_item("Retired Arm")
        self.db.transition_item(
            retired_item.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="operator",
            reason="scope dropped",
        )
        # Simulate a legacy orphan the retirement sweep never saw.
        orphan = self.db.open_gate(
            retired_item.id, GateType.FAILURE_TRIAGE, "orphan escalation", pause_item=False
        )
        live_item = self._fit_item("Live Arm")
        live_gate = self.db.open_gate(live_item.id, GateType.POST_FIT, "approve fit")

        code, raw = self._req("GET", "/api/gates?status=pending")
        self.assertEqual(code, 200)
        ids = [gate["id"] for gate in json.loads(raw)["gates"]]
        self.assertNotIn(orphan.id, ids)
        self.assertIn(live_gate.id, ids)

    def test_gates_endpoint_hides_a_pending_gate_bound_to_a_retired_support(self) -> None:
        parent = self._fit_item("Parent Arm")
        retired_support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Retired Support",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.RUNNING,
        )
        self.db.transition_item(
            retired_support.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="support",
            reason="delegation escalated",
        )
        # Simulate a legacy gate whose handling still points at the dead support.
        orphan = self.db.open_gate(
            parent.id,
            GateType.FAILURE_TRIAGE,
            "legacy delegated question",
            details={
                "agent_handling": {
                    "state": "waiting",
                    "support_item_id": retired_support.id,
                }
            },
            pause_item=False,
        )
        live_support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Live Support",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.RUNNING,
        )
        live_gate = self.db.open_gate(
            parent.id,
            GateType.ASSET_ACQUISITION,
            "live delegated question",
            details={
                "agent_handling": {
                    "state": "waiting",
                    "support_item_id": live_support.id,
                }
            },
            pause_item=False,
        )

        code, raw = self._req("GET", "/api/gates?status=pending")
        self.assertEqual(code, 200)
        ids = [gate["id"] for gate in json.loads(raw)["gates"]]
        self.assertNotIn(orphan.id, ids)
        self.assertIn(live_gate.id, ids)
    def test_gate_payload_and_item_detail_carry_the_autonomy_skip_reason(self) -> None:
        item = self._fit_item("Skip Arm")
        gate = self.db.open_gate(
            item.id,
            GateType.ASSET_ACQUISITION,
            "approve the arm64 build",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "items": [{"kind": "build", "summary": "build the arm64 image"}],
            },
        )
        reason = "asset_acquisition gate carries a container build; builds are manual"
        self.db.append_event(
            "gate",
            gate.id,
            "gate.auto_resolve_skipped",
            payload={"gate_id": gate.id, "reason": reason},
        )
        code, raw = self._req("GET", f"/api/gates/{gate.id}")
        self.assertEqual(code, 200)
        payload = json.loads(raw)["gate"]
        self.assertEqual(payload["auto_resolve_skipped"], reason)
        # The TUI reads the same payload shape from the item detail route.
        code, raw = self._req("GET", f"/api/items/{item.id}")
        self.assertEqual(code, 200)
        row = json.loads(raw)["gates"][0]
        self.assertEqual(row["auto_resolve_skipped"], reason)
        self.assertEqual(row["class"], "owner")

    def test_other_delegates_an_owner_instruction(self) -> None:
        item = self._fit_item("Other Arm")
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "ship it",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship?",
            },
        )
        code, _ = self._req(
            "POST", f"/api/gates/{gate.id}/other", {"instruction": "do it"}
        )
        self.assertEqual(code, 409)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual([entry.id for entry in self.db.list_items()], [item.id])

        self.api.scheduler = FactoryScheduler(self.db, support_dispatch=True)
        code, _ = self._req("POST", f"/api/gates/{gate.id}/other", {"instruction": "  "})
        self.assertEqual(code, 400)
        code, _ = self._req(
            "POST", f"/api/gates/{gate.id}/other", {"instruction": "x" * 4001}
        )
        self.assertEqual(code, 400)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)

        code, raw = self._req(
            "POST",
            f"/api/gates/{gate.id}/other",
            {"instruction": "pin the revision and re-run", "actor": "op"},
        )
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual(body["gate"]["status"], GateStatus.DEFERRED.value)
        self.assertEqual(body["gate"]["state"], "active")
        delegated = self.db.get_item(body["delegated_item"]["id"])
        self.assertEqual(delegated.track.value, "support")
        self.assertEqual(
            delegated.spec["delegation"]["instruction"], "pin the revision and re-run"
        )
        self.assertEqual(delegated.spec["delegation"]["origin"], "owner_other")
        events = [
            event
            for event in self.db.list_events(limit=1000)
            if event.event_type == "gate.delegated"
        ]
        self.assertEqual(len(events), 1)
        code, raw = self._req(
            "POST", f"/api/gates/{gate.id}/other", {"instruction": "again"}
        )
        self.assertEqual(code, 200)
        again = json.loads(raw)
        self.assertEqual(again["support_item"]["id"], delegated.id)
        self.assertIn(
            "Operator instruction: again",
            self.db.get_item(delegated.id).spec["delegation"]["instruction"],
        )
        self.assertEqual(len(self.db.list_items()), 2)

        tech_item = self._fit_item("Another Tech Arm")
        tech_gate = gates.open_technical_gate(
            self.db,
            tech_item,
            GateType.FAILURE_TRIAGE,
            "tech failure",
            actor="test",
        )
        code, raw = self._req(
            "POST", f"/api/gates/{tech_gate.id}/other", {"instruction": "do it"}
        )
        self.assertEqual(code, 200)
        tech_body = json.loads(raw)
        tech_support = self.db.get_item(tech_body["support_item"]["id"])
        self.assertTrue(
            tech_support.spec["delegation"]["instruction"].endswith("do it")
        )
        self.assertEqual(
            tech_support.spec["delegation"]["origin"], "technical_gate"
        )
        delegated_for_gate = [
            item
            for item in self.db.list_items()
            if (item.spec.get("delegation") or {}).get("source_gate_id") == tech_gate.id
        ]
        self.assertEqual(len(delegated_for_gate), 1)
        self.assertEqual(self.db.get_gate(tech_gate.id).status, GateStatus.DEFERRED)

    def test_selfresolve_endpoint_reports_then_applies(self) -> None:
        item = self._fit_item("Legacy Gate Arm")
        gate = self.db.open_gate(
            item.id,
            GateType.FAILURE_TRIAGE,
            "Fit failed: benchmark instrument mismatch",
            details={
                "origin": "support_agent",
                "decision_kind": "strategy",
                "question": "what next?",
            },
        )
        code, raw = self._req(
            "POST", "/api/gates/selfresolve", {"dry_run": True, "actor": "op"}
        )
        self.assertEqual(code, 200)
        report = json.loads(raw)
        self.assertEqual((report["owner"], report["technical"]), (0, 1))
        self.assertEqual(report["reclassified"], 0)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(self.db.list_items(track="support"), [])

        code, raw = self._req(
            "POST", "/api/gates/selfresolve", {"dry_run": False, "actor": "op"}
        )
        self.assertEqual(code, 200)
        report = json.loads(raw)
        self.assertEqual(report["reclassified"], 1)
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.DEFERRED)
        self.assertEqual(len(self.db.list_items(track="support")), 1)

    def test_receipt_artifacts_are_served_and_traversal_is_refused(self) -> None:
        receipt_dir = Path(self._td.name) / "receipts" / "item-art" / "run-art"
        receipt_dir.mkdir(parents=True)
        (receipt_dir / "logs").mkdir()
        (receipt_dir / "receipt.json").write_text('{"verdict": "healthy"}\n', encoding="utf-8")
        (receipt_dir / "logs" / "live-arm.log").write_text("boot ok\n", encoding="utf-8")
        secret = Path(self._td.name) / "secret.txt"
        secret.write_text("do not serve\n", encoding="utf-8")
        (receipt_dir / "escape.txt").symlink_to(secret)
        (receipt_dir / "huge.txt").write_bytes(b"x" * (1024 * 1024 + 1))
        item = self._fit_item("Receipt Arm")
        receipt = self.db.create_receipt(
            item_id=item.id,
            recipe_path="recipes/explore/x.yaml",
            hosts=["node-30"],
            boot_verdict="healthy",
            receipt_dir=str(receipt_dir),
        )

        code, raw = self._req("GET", f"/api/receipts/{receipt.id}/files")
        self.assertEqual(code, 200)
        names = {entry["name"] for entry in json.loads(raw)["files"]}
        self.assertIn("receipt.json", names)
        self.assertIn("logs/live-arm.log", names)
        self.assertNotIn("escape.txt", names)

        code, raw = self._req(
            "GET",
            f"/api/receipts/{receipt.id}/file?name=logs/live-arm.log",
        )
        self.assertEqual((code, raw), (200, "boot ok\n"))
        self.assertEqual(
            self._req("GET", f"/api/receipts/{receipt.id}/file")[0], 400
        )
        self.assertEqual(
            self._req(
                "GET",
                f"/api/receipts/{receipt.id}/file?name=../../secret.txt",
            )[0],
            400,
        )
        # Mutation control for the name guard: this traversal resolves back
        # INSIDE root. Without the explicit `..` rejection it would be served.
        self.assertEqual(
            self._req(
                "GET",
                f"/api/receipts/{receipt.id}/file?name=logs/../receipt.json",
            )[0],
            400,
        )
        # Mutation control for the absolute-path guard: an absolute name is no
        # key in the directory map, so it must be refused with a reason (400),
        # never mapped to a lookup miss (404) or served.
        self.assertEqual(
            self._req(
                "GET",
                f"/api/receipts/{receipt.id}/file?name={secret}",
            )[0],
            400,
        )
        # Mutation control for the containment guard: the symlink's resolved
        # target is outside root. Without is_relative_to it would be served.
        self.assertEqual(
            self._req(
                "GET", f"/api/receipts/{receipt.id}/file?name=escape.txt"
            )[0],
            400,
        )
        self.assertEqual(
            self._req(
                "GET", f"/api/receipts/{receipt.id}/file?name=huge.txt"
            )[0],
            400,
        )
        self.assertEqual(
            self._req(
                "GET", f"/api/receipts/{receipt.id}/file?name=missing.txt"
            )[0],
            404,
        )

    def test_run_log_starts_with_a_verdict_and_caps_oversized_events(self) -> None:
        item = self._fit_item("Verdict Run")
        log_path = Path(self._td.name) / "run-failed.log"
        log_path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "tool_execution_start",
                            "toolName": "bash",
                            "args": {"command": "sparkrun recipe validate --json"},
                        }
                    ),
                    "recipe validation failed",
                    "british-spelling: non-American spelling 'licence' in support.py",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
            log_path=str(log_path),
        )
        gigantic_event = "x" * 2_000_000
        self.db.append_event(
            "stage_run",
            run.id,
            "stage_run.progress",
            actor="test",
            payload={"line": gigantic_event},
        )
        gigantic_output = "y" * 2_000_000
        self.db.finish_stage_run(
            run.id,
            status="failed",
            error_class="validation_failed",
            error_detail=(
                "recipe validation failed; british-spelling: non-American spelling "
                "'licence' in support.py; " + "boom " * 1000
            ),
            output={
                "attempts": [
                    {
                        "attempt": 1,
                        "runner": "apply",
                        "error_class": "validation_failed",
                        "error": "recipe validation failed",
                        "detail": "british-spelling: non-American spelling 'licence' in support.py",
                        "output": gigantic_output,
                        "exit_code": 1,
                        "log_path": str(log_path),
                    }
                ]
            },
            actor="test",
        )
        code, raw = self._req("GET", f"/api/runs/{run.id}/log")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertEqual(next(iter(data)), "verdict")
        verdict = data["verdict"]
        self.assertEqual(verdict["failure_class"], "validation_failed")
        self.assertTrue(
            any("british-spelling" in line for line in verdict["last_error_lines"])
        )
        self.assertLessEqual(len(verdict["last_error_lines"]), 10)
        self.assertTrue(all(len(line) <= 300 for line in verdict["last_error_lines"]))
        self.assertEqual(verdict["last_command"], "sparkrun recipe validate --json")
        self.assertEqual(verdict["exit_code"], 1)
        self.assertEqual(verdict["log_path"], str(log_path))
        self.assertTrue(verdict["recent_events"])
        self.assertTrue(
            all("type" in event and "at" in event for event in verdict["recent_events"])
        )
        oversized = [event for event in data["events"] if event["truncated"]]
        self.assertTrue(oversized)
        event = oversized[0]
        self.assertLessEqual(len(event["text"]), 800)
        self.assertTrue(event["text"].endswith("…[truncated]"))
        self.assertEqual(event["log_path"], str(log_path))
        self.assertGreater(event["omitted_chars"], 1_900_000)
        self.assertTrue(data["run"]["output"]["truncated"])
        self.assertEqual(data["run"]["output"]["log_path"], str(log_path))
        self.assertNotIn("x" * 1000, raw)
        self.assertNotIn("y" * 1000, raw)

    def test_run_log_clean_run_has_no_failure_block(self) -> None:
        item = self._fit_item("Clean Run")
        log_path = Path(self._td.name) / "run-clean.log"
        log_path.write_text("all checks passed\n", encoding="utf-8")
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
            log_path=str(log_path),
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=0.5, actor="test")
        code, raw = self._req("GET", f"/api/runs/{run.id}/log")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        self.assertEqual(next(iter(data)), "verdict")
        self.assertIsNone(data["verdict"])
        self.assertTrue(data["events"])  # started + finished, each bounded
        self.assertFalse(any(event["truncated"] for event in data["events"]))

    def test_run_log_tail_read_states_its_window_and_artifact(self) -> None:
        item = self._fit_item("Tail Window Run")
        log_path = Path(self._td.name) / "run-tail.log"
        log_path.write_text(
            "\n".join(
                json.dumps({"type": "message", "text": f"line {index} " + "x" * 80})
                for index in range(1000)
            )
            + "\n",
            encoding="utf-8",
        )
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
            log_path=str(log_path),
        )
        code, raw = self._req("GET", f"/api/runs/{run.id}/log?max_bytes=4096")
        self.assertEqual(code, 200)
        log = json.loads(raw)["log"]
        first = log.splitlines()[0]
        self.assertTrue(first.startswith("[log: last "), first)
        self.assertIn(f" of {log_path.stat().st_size} bytes", first)
        self.assertIn(str(log_path), first)
        self.assertIn("line 999", log)

    def test_run_log_tail_opens_the_boot_log_of_a_booted_stage(self) -> None:
        item = self._fit_item("Boot Log Run")
        receipt = Path(self._td.name) / "receipts" / item.id / "run-boot"
        (receipt / "legs" / "a1").mkdir(parents=True)
        (receipt / "legs" / "a1" / "run.log").write_text(
            "serve line\n", encoding="utf-8"
        )
        (receipt / "run.log").write_text("", encoding="utf-8")
        run = self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PERFORMANCE_ASSESSMENT,
            attempt=1,
            runner_kind="ssh_exec",
            log_path=str(receipt / "run.log"),
        )
        code, raw = self._req("GET", f"/api/runs/{run.id}/log")
        self.assertEqual(code, 200)
        data = json.loads(raw)
        # The stage transcript is empty; the live stream is the leg's boot log.
        self.assertEqual(data["source"], "boot:a1")
        self.assertIn("serve line", data["log"])
        self.assertEqual(
            [row["key"] for row in data["sources"]],
            ["transcript", "boot:a1", "launch:a1", "watchdog:a1"],
        )
        self.assertEqual(
            [row["present"] for row in data["sources"]], [False, True, False, False]
        )
        code, raw = self._req("GET", f"/api/runs/{run.id}/log?source=transcript")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["source"], "transcript")
        self.assertEqual(self._req("GET", f"/api/runs/{run.id}/log?source=nope")[0], 404)

    def test_graph_carries_source_and_drain_sums(self) -> None:
        operator_item = self._fit_item("Operator Arm", estimate_h=2.0)
        discovery_item = self._fit_item(
            "Discovery Arm", estimate_h=1.0, source="discovery"
        )
        run = self.db.create_stage_run(
            item_id=operator_item.id,
            stage=Stage.FIT_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
        )
        self.db.finish_stage_run(run.id, status="succeeded", cost_usd=0.5, actor="test")
        shipped = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Shipped Arm",
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.QUEUED,
            estimate_h=3.0,
        )
        shipped_run = self.db.create_stage_run(
            item_id=shipped.id,
            stage=Stage.INCLUSION_ASSESSMENT,
            attempt=1,
            runner_kind="omp",
        )
        self.db.finish_stage_run(
            shipped_run.id, status="succeeded", cost_usd=0.25, actor="test"
        )
        self.db.transition_item(
            shipped.id,
            to_stage=Stage.DONE,
            to_status=ItemStatus.DONE,
            updates={"spec": {"no_pr_reason": "test graph: no PR expected"}},
            actor="test",
        )

        code, raw = self._req("GET", "/api/graph")
        self.assertEqual(code, 200)
        graph = json.loads(raw)
        nodes = {node["id"]: node for node in graph["nodes"]}
        operator_source = nodes["source:operator"]
        self.assertEqual(operator_source["count"], 1)
        self.assertEqual(operator_source["estimate_h"], 2.0)
        self.assertAlmostEqual(operator_source["recorded_usd"], 0.5)
        self.assertIn("Est 2.0 h", operator_source["estimate"])
        discovery_source = nodes["source:discovery"]
        self.assertEqual(discovery_source["count"], 1)
        drain = nodes["drain:shipped"]
        self.assertEqual(drain["count"], 1)
        self.assertEqual(drain["estimate_h"], 3.0)
        self.assertAlmostEqual(drain["recorded_usd"], 0.25)
        self.assertEqual(drain["window_days"], 7)


    def _open_owner_gate(self, *, node_cost: int = 4, duration_h: float = 2.0):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Quartet Reservation",
            track=Track.SUPPORT,
            stage=Stage.BACKLOG,
            node_cost=node_cost,
            tp=node_cost,
        )
        gate = gates.open_gate(
            self.db,
            item.id,
            GateType.FAILURE_TRIAGE,
            f"Approve the spend for {node_cost} nodes",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "requires_owner_authority": True,
                "question": f"Approve the spend for {node_cost} nodes?",
                "duration_h": duration_h,
                "cost_usd": 0.0,
            },
        )
        return item, gate

    def test_approving_an_owner_gate_creates_no_lease(self) -> None:
        """Reservations are automatic; an approval never leases nodes."""
        item, gate = self._open_owner_gate()
        code, raw = self._req("POST", f"/api/gates/{gate.id}/approve", {"actor": "operator"})
        self.assertEqual(code, 200, raw)
        resolved = self.db.get_gate(gate.id)
        self.assertIs(resolved.status, GateStatus.APPROVED)
        self.assertEqual(self.db.list_active_leases(), [])
        fresh = self.db.get_item(item.id)
        self.assertNotIn("reservation", fresh.spec.get("support", {}))

    def test_approving_a_gate_with_a_technical_gate_open_blocks_instead_of_waiting(
        self,
    ) -> None:
        """The HTTP path must not leave awaiting_approval with no owner decision."""
        from autofactory import health

        item, gate = self._open_owner_gate()
        self.db.open_gate(
            item.id,
            GateType.UNKNOWN_EXCEPTION,
            "factory handles the download",
            details={"support_class": "technical"},
            pause_item=False,
            actor="runtime",
        )
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.AWAITING_APPROVAL)
        code, raw = self._req("POST", f"/api/gates/{gate.id}/approve", {"actor": "operator"})
        self.assertEqual(code, 200, raw)
        fresh = self.db.get_item(item.id)
        self.assertEqual((fresh.stage, fresh.status), (Stage.BACKLOG, ItemStatus.QUEUED))
        self.assertEqual(health.awaiting_without_owner_gate(self.db), [])

    def _open_option_gate(self):
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Stuck PR escalation",
            track=Track.SUPPORT,
            stage=Stage.DONE,
            status=ItemStatus.DONE,
        )
        gate = gates.open_gate(
            self.db,
            item.id,
            GateType.FAILURE_TRIAGE,
            "PR #41 is stuck",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "question": "Approve, close, or leave open?",
                "agent_options": ["approve", "reject-and-close", "reject-and-leave"],
            },
        )
        return item, gate

    def test_gate_decision_rejects_an_option_outside_agent_options(self) -> None:
        _item, gate = self._open_option_gate()
        code, raw = self._req(
            "POST",
            f"/api/gates/{gate.id}/approve",
            {"actor": "operator", "option": "reject-everything"},
        )
        self.assertEqual(code, 400, raw)
        self.assertIn("not one of", raw)
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)

    def test_gate_decision_stores_the_chosen_option(self) -> None:
        _item, gate = self._open_option_gate()
        code, raw = self._req(
            "POST",
            f"/api/gates/{gate.id}/reject",
            {"actor": "operator", "option": "reject-and-leave", "note": "leave it"},
        )
        self.assertEqual(code, 200, raw)
        resolved = self.db.get_gate(gate.id)
        self.assertIs(resolved.status, GateStatus.REJECTED)
        self.assertEqual(resolved.details["chosen_option"], "reject-and-leave")
        self.assertEqual(resolved.decision_note, "leave it")

    def test_awaiting_without_owner_gate_reads_gates_in_one_scan(self) -> None:
        from autofactory import health

        def parked(item_id: str, *, track: str = "support") -> None:
            self.db.create_item(
                kind="model",
                title=f"parked {item_id}",
                item_id=item_id,
                track=track,
                stage="backlog" if track == "support" else None,
                actor="test",
            )
            self.db._conn().execute(
                "UPDATE items SET status = 'awaiting_approval', version = version + 1 "
                "WHERE id = ?",
                (item_id,),
            )

        parked("item-parked-a")
        parked("item-parked-b")
        parked("item-parked-c")
        parked("item-parked-prod", track="production")
        self.db.open_gate(
            "item-parked-c",
            GateType.FAILURE_TRIAGE,
            "owner decision pending",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "question": "Approve the spend?",
            },
            actor="operator",
        )
        self.db._conn().execute(
            "UPDATE items SET status = 'awaiting_approval', version = version + 1 "
            "WHERE id = 'item-parked-c'"
        )

        wanted = self.db.list_items(status=ItemStatus.AWAITING_APPROVAL)
        every_gate = self.db.list_gates()

        class FakeDB:
            list_items = mock.Mock(return_value=wanted)
            list_gates = mock.Mock(return_value=every_gate)

        fake = FakeDB()
        rows = health.awaiting_without_owner_gate(fake)
        self.assertEqual(fake.list_gates.call_count, 1)
        self.assertEqual(fake.list_items.call_count, 1)
        self.assertEqual(
            sorted(row["item_id"] for row in rows),
            ["item-parked-a", "item-parked-b", "item-parked-prod"],
        )

    def test_filter_gates_resolves_items_in_one_batch(self) -> None:
        item = self.db.create_item(
            kind="model",
            title="gated item",
            item_id="item-gated",
            stage="fit_assessment",
            actor="test",
        )
        gate = self.db.open_gate(
            item.id, GateType.POST_FIT, "review the fit", actor="operator"
        )

        class FakeDB:
            def __init__(self) -> None:
                self.batches: list[set[str]] = []

            def get_items_by_id(self, ids):
                self.batches.append(set(ids))
                return {item.id: item}

            def get_item(self, item_id):
                raise AssertionError(f"per-gate item read for {item_id}")

        api = FactoryAPI(self.db)
        api.db = FakeDB()
        payload = {
            "class": "owner",
            "estimate_h": 0.0,
            "recorded_h": 0.0,
            "recorded_usd": 0.0,
            "remaining_budget_usd": 0.0,
        }
        with mock.patch.object(api, "_gate_payload", return_value=payload):
            rows = api._filter_gates(
                [gate], class_filter=None, active=True, include_resolved=False
            )
        self.assertEqual(len(rows), 1)
        self.assertEqual(api.db.batches, [{item.id}])

    def test_item_titles_route_returns_only_the_requested_ids(self) -> None:
        self.db.create_item(
            kind="model", title="wanted", item_id="item-wanted", actor="test"
        )
        self.db.create_item(
            kind="model", title="unwanted", item_id="item-unwanted", actor="test"
        )
        code, raw = self._req("GET", "/api/item-titles?ids=item-wanted")
        self.assertEqual(code, 200, raw)
        self.assertEqual(json.loads(raw)["titles"], {"item-wanted": "wanted"})


    def test_card_shows_the_capacity_hold_with_its_numbers(self) -> None:
        item = self.db.create_item(
            kind="model",
            title="Big arm",
            item_id="item-big-arm",
            stage="performance_assessment",
            status="queued",
            node_cost=4,
            actor="test",
        )
        downstream = self.db.create_item(
            kind="model", title="Downstream", item_id="item-downstream", actor="test"
        )
        self.db.add_dependency(item.id, downstream.id)
        self.db.create_lease(
            holder="bench:Mimo",
            purpose="benchmark",
            node_ids=["node-31", "node-32"],
            expires_at=time.time() + 3600,
            now=1.0,
        )
        self.api.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={Stage.PERFORMANCE_ASSESSMENT: lambda item: None},
            available_nodes_fn=lambda: 2,
        )
        self.api.scheduler.tick(max_dispatches=4)

        node = next(
            row for row in self.api.get_graph()["nodes"] if row["id"] == item.id
        )
        self.assertEqual(
            node["wait_reason"],
            "Waiting for 4 free nodes; 2 free (leases: node-31/32 bench:Mimo).",
        )

    def test_card_mutation_control_without_the_tick_decision(self) -> None:
        item = self.db.create_item(
            kind="model",
            title="Big arm",
            item_id="item-big-arm",
            stage="performance_assessment",
            status="queued",
            node_cost=4,
            actor="test",
        )
        downstream = self.db.create_item(
            kind="model", title="Downstream", item_id="item-downstream", actor="test"
        )
        self.db.add_dependency(item.id, downstream.id)
        self.db.create_lease(
            holder="bench:Mimo",
            purpose="benchmark",
            node_ids=["node-31", "node-32"],
            expires_at=time.time() + 3600,
            now=1.0,
        )
        node = next(
            row for row in self.api.get_graph()["nodes"] if row["id"] == item.id
        )
        self.assertEqual(node["wait_reason"], "Queued for the next free slot.")


    def test_reserve_queues_a_shape_reservation_and_fleet_lists_it(self) -> None:
        self.lm.acquire_nodes(
            ["node-31", "node-32"],
            holder="boot",
            purpose=LeasePurpose.MANUAL,
            ttl_s=600.0,
        )
        status, body = self._req(
            "POST",
            "/api/leases",
            {
                "holder": "alice",
                "reason": "wide hold",
                "ttl_s": 600.0,
                "node_cost": 3,
                "tp": 3,
                "count": 1,
                "origin": "operator",
            },
            headers={
                "X-Autofactory-Operator": self.db.mint_operator_token(
                    actor="operator", source="cli"
                )["token"]
            },
        )
        self.assertEqual(status, 201, body)
        payload = json.loads(body)
        self.assertEqual(payload["reservation"]["holder"], "alice")
        self.assertEqual(payload["reservation"]["node_count"], 3)
        # A CLI/board reservation with a minted token is an operator hold.
        self.assertEqual(payload["reservation"]["priority_class"], "operator")
        self.assertTrue(payload["reservation"]["lease_ids"])
        self.assertIn(payload["lease"]["id"], payload["reservation"]["lease_ids"])
        self.assertEqual(len(payload["lease"]["node_ids"]), 3)
        fleet = json.loads(self._req("GET", "/api/fleet")[1])
        self.assertEqual(
            [row["id"] for row in fleet["reservations"]],
            [payload["reservation"]["id"]],
        )

    def test_fleet_lists_a_pending_fence_and_reservation_by_class_and_blocker(self) -> None:
        for node_id in ("node-30", "node-31", "node-32", "node-33", "node-34", "node-35"):
            self.lm.acquire_nodes(
                [node_id],
                holder="worker",
                purpose=LeasePurpose.MANUAL,
                ttl_s=600.0,
            )
        status, body = self._req(
            "POST",
            "/api/leases",
            {
                "node_ids": ["node-31"],
                "holder": "operator",
                "reason": "reservation",
                "ttl_s": 600.0,
                "origin": "operator",
            },
            headers={
                "X-Autofactory-Operator": self.db.mint_operator_token(
                    actor="operator", source="cli"
                )["token"]
            },
        )
        self.assertEqual(status, 201, body)
        reservation_id = json.loads(body)["reservation"]["id"]
        status, body = self._req(
            "POST",
            "/api/fences",
            {
                "node_ids": ["node-32"],
                "workload": "production-wait",
                "reason": "fence waits for the node",
                "origin": "operator",
            },
            headers={
                "X-Autofactory-Operator": self.db.mint_operator_token(
                    actor="operator", source="cli"
                )["token"]
            },
        )
        self.assertEqual(status, 201, body)
        fenced = json.loads(body)
        self.assertIsNone(fenced["fence"])
        fence_id = fenced["reservation"]["id"]
        self.assertTrue(fenced["reservation"]["fence"])
        self.assertEqual(fenced["reservation"]["priority_class"], "operator")

        fleet = json.loads(self._req("GET", "/api/fleet")[1])
        rows = {row["id"]: row for row in fleet["reservations"]}
        self.assertEqual(rows[reservation_id]["position"], 1)
        self.assertEqual(rows[reservation_id]["priority_class"], "operator")
        self.assertEqual(rows[reservation_id]["blocking_nodes"], ["node-31"])
        self.assertEqual(rows[reservation_id]["blocked_reason"], "blocked-by:node-31:worker")
        self.assertEqual(rows[fence_id]["position"], 2)
        self.assertTrue(rows[fence_id]["fence"])
        self.assertEqual(rows[fence_id]["blocking_nodes"], ["node-32"])
        self.assertEqual(rows[fence_id]["blocked_reason"], "blocked-by:node-32:worker")


    def _reap(self, task_id: str, *, clean: bool) -> ReapResult:
        if clean:
            return ReapResult(
                found=(),
                stopped_tasks=(task_id,),
                removed=(),
                survivors=(),
                unprobeable_nodes=(),
                stop_results=(StopTaskResult(task_id, True, 0, False, "stopped"),),
            )
        return ReapResult(
            found=(("node-35", f"sparkrun_{task_id}_node_0"),),
            stopped_tasks=(),
            removed=(),
            survivors=(("node-35", f"sparkrun_{task_id}_node_0"),),
            unprobeable_nodes=(),
            stop_results=(StopTaskResult(task_id, False, 1, False, "docker daemon gone"),),
        )

    def _boot_lease(self, item_id: str, run_id: str, *, lease_id: str) -> None:
        self.db.create_lease(
            lease_id=lease_id,
            item_id=item_id,
            holder=f"perf:{item_id}",
            purpose=LeasePurpose.BENCHMARK,
            node_ids=["node-35"],
            expires_at=time.time() + 7200,
            reason="axe boot fixture",
            launch_meta={
                "run_id": f"{run_id}-b1",
                "node_ids": ["node-35"],
                "remote_recipe_path": "/home/op/stage/axe/recipes/x/arm.yaml",
                "sparkrun_task_id": "axe-task-1",
            },
            actor="test",
        )
        self.api.transport = FakeSSHTransport(self.fleet)

    def test_item_kill_requires_reason_and_retires_keeping_evidence(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Axe normal item",
            item_id="item-axe-normal",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="omp"
        )
        receipt = self.db.create_receipt(
            item_id=item.id,
            recipe_path="recipes/x/axe.yaml",
            hosts=["node-31"],
            boot_verdict="pass",
            receipt_dir=".scratch/axe-receipt",
            receipt_id="rcpt-axe-normal",
            stage_run_id=run.id,
        )
        for body in ({}, {"reason": "   "}):
            code, raw = self._req("POST", f"/api/items/{item.id}/kill", body)
            self.assertEqual(code, 400, raw)
            self.assertIn("reason is required", raw)
        code, raw = self._req(
            "POST", f"/api/items/{item.id}/kill", {"reason": "x" * 501}
        )
        self.assertEqual(code, 400, raw)
        self.assertIn("at most 500", raw)
        self.assertEqual(self.db.get_item(item.id).stage, Stage.FIT_ASSESSMENT)

        code, raw = self._req(
            "POST", f"/api/items/{item.id}/kill", {"reason": "operator no longer wants it"}
        )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["verb"], "retire")
        self.assertEqual(payload["item"]["stage"], Stage.RETIRED.value)
        self.assertEqual(payload["item"]["status"], ItemStatus.RETIRED.value)
        self.assertFalse(payload["discovery_declined"])
        self.assertEqual(payload["teardown"], [])
        # Retire keeps history and evidence: no row is deleted or cascaded.
        self.assertIsNotNone(self.db.get_stage_run(run.id))
        self.assertEqual([r.id for r in self.db.list_receipts(item_id=item.id)], [receipt.id])
        axes = self.db.list_events(entity_type="item", entity_id=item.id, limit=100)
        axe = [e for e in axes if e.event_type == "item.axe"]
        self.assertEqual(len(axe), 1)
        self.assertEqual(axe[0].actor, "operator")
        self.assertEqual(axe[0].payload["target_type"], "item")
        self.assertEqual(axe[0].payload["target_id"], item.id)
        self.assertEqual(axe[0].payload["verb"], "retire")
        self.assertEqual(axe[0].payload["reason"], "operator no longer wants it")
        code, raw = self._req(
            "POST", f"/api/items/{item.id}/kill", {"reason": "second axe"}
        )
        self.assertEqual(code, 409, raw)
        self.assertIn("already retired", raw)
        self.assertEqual(
            len(
                [
                    e
                    for e in self.db.list_events(
                        entity_type="item", entity_id=item.id, limit=100
                    )
                    if e.event_type == "item.axe"
                ]
            ),
            1,
        )

    def test_item_kill_retires_parked_support_and_discovery_hold_cards(self) -> None:
        parked = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Axe parked card",
            item_id="item-axe-parked",
            track=Track.PRODUCTION,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.PARKED,
        )
        support = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Axe support card",
            item_id="item-axe-support",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            status=ItemStatus.PARKED,
        )
        for item in (parked, support):
            code, raw = self._req(
                "POST", f"/api/items/{item.id}/kill", {"reason": "clear parked queue"}
            )
            self.assertEqual(code, 200, raw)
            stored = self.db.get_item(item.id)
            self.assertEqual((stored.stage, stored.status), (Stage.RETIRED, ItemStatus.RETIRED))

    def test_item_kill_discovery_hold_records_refusal_and_retires(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="DeepSeek-V4.1-Flash-1214-Uncensored",
            item_id="item-axe-disc",
            model_repo="OpenUncensored/DeepSeek-V4.1-Flash-1214-Uncensored",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={"source_urls": ["https://huggingface.co/OpenUncensored/DeepSeek-V4.1-Flash-1214-Uncensored"]},
        )
        code, raw = self._req(
            "POST",
            f"/api/items/{item.id}/kill",
            {"reason": "duplicate of the operator's weightless PR"},
        )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["discovery_declined"])
        stored = self.db.get_item(item.id)
        self.assertEqual(stored.stage, Stage.RETIRED)
        self.assertEqual(stored.spec["intake"]["decision"], "retired")
        self.assertEqual(stored.spec["intake"]["reason"], "operator_declined")
        self.assertEqual(stored.spec["intake"]["actor"], "operator")
        refusals = self.db.list_discovery_refusals()
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["key"], "openuncensored/deepseek-v4.1-flash-1214-uncensored")
        self.assertEqual(refusals[0]["reason"], "operator_declined")
        self.assertEqual(refusals[0]["detail"], "duplicate of the operator's weightless PR")
        self.assertEqual(refusals[0]["item_id"], item.id)
        events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id, limit=100)
            if e.event_type in {"item.intake_retired", "item.axe"}
        ]
        self.assertEqual(
            sorted(e.event_type for e in events), ["item.axe", "item.intake_retired"]
        )
        discovery_events = [
            e
            for e in self.db.list_events(entity_type="discovery", entity_id=item.id, limit=100)
            if e.event_type == "discovery.operator_declined"
        ]
        self.assertEqual(len(discovery_events), 1)

    def test_item_kill_retires_troubleshooting_card_and_voids_gates(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Axe troubleshooting card",
            item_id="item-axe-trouble",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        self.db.transition_item(
            item.id, to_status=ItemStatus.TROUBLESHOOTING, expected_status=ItemStatus.RUNNING
        )
        gate = self.db.open_gate(
            item.id, GateType.FAILURE_TRIAGE, "decide the retry", pause_item=False
        )
        code, raw = self._req(
            "POST", f"/api/items/{item.id}/kill", {"reason": "operator gives up"}
        )
        self.assertEqual(code, 200, raw)
        stored = self.db.get_item(item.id)
        self.assertEqual((stored.stage, stored.status), (Stage.RETIRED, ItemStatus.RETIRED))
        self.assertEqual(self.db.get_gate(gate.id).status, GateStatus.REJECTED)
        events = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id, limit=100)
            if e.event_type == "item.axe"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload["reason"], "operator gives up")

    def test_item_kill_non_discovery_holds_use_normal_retire_without_refusal(self) -> None:
        maintenance = self.db.create_item(
            kind=ItemKind.REPIN,
            title="Maintenance pin hold",
            item_id="item-axe-maint-repin",
            model_repo="org/maint-pin",
            recipe_path="recipes/x/arm.yaml",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_REPIN,
            status=ItemStatus.QUEUED,
            source=ItemSource.MAINTENANCE,
            spec={"source": "updates"},
        )
        operator = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Operator discovery-mode hold",
            item_id="item-axe-op-hold",
            model_repo="org/op-hold",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.OPERATOR,
            spec={"discovery_mode": "targeted"},
        )
        for item in (maintenance, operator):
            with self.subTest(item=item.id):
                code, raw = self._req(
                    "POST", f"/api/items/{item.id}/kill", {"reason": "drop the hold"}
                )
                self.assertEqual(code, 200, raw)
                payload = json.loads(raw)
                self.assertFalse(payload["discovery_declined"])
                stored = self.db.get_item(item.id)
                self.assertEqual(
                    (stored.stage, stored.status), (Stage.RETIRED, ItemStatus.RETIRED)
                )
                events = [
                    e
                    for e in self.db.list_events(
                        entity_type="item", entity_id=item.id, limit=100
                    )
                    if e.event_type == "item.axe"
                ]
                self.assertEqual(len(events), 1)
        self.assertEqual(self.db.list_discovery_refusals(), [])
        discovery_events = [
            e
            for e in self.db.list_events(entity_type="discovery", limit=100)
            if e.event_type == "discovery.operator_declined"
        ]
        self.assertEqual(discovery_events, [])

    def test_item_kill_url_only_discovery_hold_uses_candidate_identity_key(self) -> None:
        from autofactory.discovery_screen import screen_candidate

        url = "https://github.com/NVIDIA/hyperflare-inference/releases"
        item = self.db.create_item(
            kind=ItemKind.RUNTIME,
            title="Hyperflare Inference v0.7.2",
            item_id="item-axe-url-only",
            model_repo="",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={"source": "discovery", "source_urls": [url, "https://example.com/mirror"]},
        )
        code, raw = self._req(
            "POST", f"/api/items/{item.id}/kill", {"reason": "repo-less duplicate"}
        )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["discovery_declined"])
        refusals = self.db.list_discovery_refusals()
        self.assertEqual(len(refusals), 1)
        self.assertEqual(refusals[0]["key"], url.lower())
        verdict = screen_candidate(
            {
                "title": "Renamed runtime candidate",
                "kind": "runtime",
                "model_repo": "",
                "source_urls": [url],
            },
            arms=(),
            items=(),
            refused={refusals[0]["key"]},
        )
        self.assertFalse(verdict.accepted)
        self.assertEqual(verdict.reason, "previously_refused")

    def test_item_kill_merge_pr_disarms_the_armed_merge_before_retiring(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MERGE_PR,
            title="Merge PR #999",
            item_id="item-axe-merge",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        from autofactory.pipeline import merge as merge_stage

        with mock.patch.object(
            merge_stage, "retire_armed_item", return_value="GitHub auto-merge stopped"
        ) as disarm:
            code, raw = self._req(
                "POST", f"/api/items/{item.id}/kill", {"reason": "do not merge"}
            )
        self.assertEqual(code, 200, raw)
        disarm.assert_called_once()
        self.assertEqual(disarm.call_args.args[1].id, item.id)
        stored = self.db.get_item(item.id)
        self.assertEqual((stored.stage, stored.status), (Stage.RETIRED, ItemStatus.RETIRED))
        events = {
            e.event_type
            for e in self.db.list_events(entity_type="item", entity_id=item.id, limit=100)
        }
        self.assertIn("merge.auto_disabled", events)
        self.assertIn("item.axe", events)

    def test_item_kill_stops_recorded_boot_and_releases_only_when_clean(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Axe running boot",
            item_id="item-axe-boot",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._boot_lease(item.id, run.id, lease_id="lease-axe-boot")
        with mock.patch.object(
            watch_repairs, "reap_and_verify", return_value=self._reap("axe-task-1", clean=True)
        ):
            code, raw = self._req(
                "POST", f"/api/items/{item.id}/kill", {"reason": "kill stuck boot"}
            )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["teardown"][0]["clean"])
        self.assertEqual(payload["warning"], "")
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)
        self.assertNotEqual(self.db.get_lease("lease-axe-boot").released_at, "")
        axe = [
            e
            for e in self.db.list_events(entity_type="item", entity_id=item.id, limit=100)
            if e.event_type == "item.axe"
        ][-1]
        self.assertTrue(axe.payload["teardown"][0]["clean"])

    def test_item_kill_unclean_boot_stop_keeps_lease_and_warns(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Axe unclean boot",
            item_id="item-axe-unclean",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._boot_lease(item.id, run.id, lease_id="lease-axe-unclean")
        with mock.patch.object(
            watch_repairs, "reap_and_verify", return_value=self._reap("axe-task-1", clean=False)
        ):
            code, raw = self._req(
                "POST", f"/api/items/{item.id}/kill", {"reason": "try to kill stuck boot"}
            )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertFalse(payload["teardown"][0]["clean"])
        self.assertIn("orphan-lease repair", payload["warning"])
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)
        self.assertEqual(self.db.get_lease("lease-axe-unclean").released_at, "")

    def test_item_kill_leaves_manual_item_lease_held_without_boot_stop(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Axe item with manual lease",
            item_id="item-axe-manual-lease",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        lease = self.db.create_lease(
            lease_id="lease-axe-item-manual",
            item_id=item.id,
            holder="operator",
            purpose=LeasePurpose.MANUAL,
            node_ids=["node-30"],
            expires_at=time.time() + 3600,
            reason="manual item hold",
            actor="test",
        )
        with mock.patch("autofactory.api.stop_run_boot") as stop_boot:
            code, raw = self._req(
                "POST", f"/api/items/{item.id}/kill", {"reason": "retire the card"}
            )
        self.assertEqual(code, 200, raw)
        stop_boot.assert_not_called()
        payload = json.loads(raw)
        self.assertEqual(payload["teardown"], [])
        self.assertIn("no recorded sparkrun boot", payload["warning"])
        self.assertIn("Fleet page", payload["warning"])
        self.assertNotIn("orphan-lease repair", payload["warning"])
        self.assertEqual(self.db.get_lease(lease.id).released_at, "")
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)

    def test_item_kill_leaves_fence_attached_to_item_held(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Axe item with fence",
            item_id="item-axe-fence",
            stage=Stage.FIT_ASSESSMENT,
            status=ItemStatus.QUEUED,
        )
        fence = self.db.create_lease(
            lease_id="lease-axe-item-fence",
            item_id=item.id,
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-30"],
            permanent=True,
            workload="research",
            reason="fence fixture",
            actor="test",
        )
        code, raw = self._req(
            "POST", f"/api/items/{item.id}/kill", {"reason": "retire but keep fence"}
        )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertEqual(payload["teardown"], [])
        self.assertEqual(payload["warning"], "")
        self.assertEqual(self.db.get_lease(fence.id).released_at, "")
        self.assertEqual(self.db.get_item(item.id).stage, Stage.RETIRED)

    def test_lease_kill_stops_boot_and_handles_manual_fence_and_reason(self) -> None:
        manual = self.db.create_lease(
            holder="operator",
            purpose=LeasePurpose.MANUAL,
            node_ids=["node-30"],
            lease_id="lease-axe-manual",
            reason="manual fixture",
            expires_at=time.time() + 3600,
            actor="test",
        )
        code, raw = self._req("POST", "/api/leases/no-such-lease/kill", {"reason": "why"})
        self.assertEqual(code, 404, raw)
        code, raw = self._req("POST", f"/api/leases/{manual.id}/kill", {})
        self.assertEqual(code, 400, raw)
        self.assertIn("reason is required", raw)
        code, raw = self._req(
            "POST", f"/api/leases/{manual.id}/kill", {"reason": "x" * 501}
        )
        self.assertEqual(code, 400, raw)
        self.assertIn("at most 500", raw)
        code, raw = self._req(
            "POST", f"/api/leases/{manual.id}/kill", {"reason": "done with manual hold"}
        )
        self.assertEqual(code, 200, raw)
        self.assertTrue(json.loads(raw)["released"])
        self.assertNotEqual(self.db.get_lease(manual.id).released_at, "")
        self.assertFalse(json.loads(raw)["teardown"])
        manual_axes = [
            e
            for e in self.db.list_events(
                entity_type="lease", entity_id=manual.id, limit=100
            )
            if e.event_type == "lease.axe"
        ]
        self.assertEqual(len(manual_axes), 1)
        self.assertEqual(manual_axes[0].payload["verb"], "release")
        self.assertTrue(manual_axes[0].payload["released"])
        code, raw = self._req(
            "POST", f"/api/leases/{manual.id}/kill", {"reason": "repeat release"}
        )
        self.assertEqual(code, 409, raw)
        self.assertIn("already released", raw)

        item = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Lease kill boot",
            item_id="item-lease-axe",
            stage=Stage.PERFORMANCE_ASSESSMENT,
            status=ItemStatus.RUNNING,
        )
        run = self.db.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="ssh_exec"
        )
        self._boot_lease(item.id, run.id, lease_id="lease-axe-clean")
        with mock.patch.object(
            watch_repairs, "reap_and_verify", return_value=self._reap("axe-task-1", clean=True)
        ):
            code, raw = self._req(
                "POST", "/api/leases/lease-axe-clean/kill", {"reason": "stop boot"}
            )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertTrue(payload["released"])
        self.assertTrue(payload["teardown"]["clean"])
        self.assertNotEqual(self.db.get_lease("lease-axe-clean").released_at, "")
        lease_axes = [
            e
            for e in self.db.list_events(entity_type="lease", entity_id="lease-axe-clean", limit=100)
            if e.event_type == "lease.axe"
        ]
        self.assertEqual(len(lease_axes), 1)
        self.assertEqual(lease_axes[0].payload["verb"], "stop_boot_release")
        self.assertTrue(lease_axes[0].payload["released"])

        self._boot_lease(item.id, "run-axe-dirty", lease_id="lease-axe-dirty")
        with mock.patch.object(
            watch_repairs, "reap_and_verify", return_value=self._reap("axe-task-1", clean=False)
        ):
            code, raw = self._req(
                "POST", "/api/leases/lease-axe-dirty/kill", {"reason": "stop dirty boot"}
            )
        self.assertEqual(code, 200, raw)
        payload = json.loads(raw)
        self.assertFalse(payload["released"])
        self.assertFalse(payload["teardown"]["clean"])
        self.assertIn("orphan-lease repair", payload["warning"])
        self.assertEqual(self.db.get_lease("lease-axe-dirty").released_at, "")
        dirty_axes = [
            e
            for e in self.db.list_events(
                entity_type="lease", entity_id="lease-axe-dirty", limit=100
            )
            if e.event_type == "lease.axe"
        ]
        self.assertEqual(len(dirty_axes), 1)
        self.assertEqual(dirty_axes[0].payload["verb"], "stop_boot")
        self.assertFalse(dirty_axes[0].payload["released"])

        fence = self.db.create_lease(
            holder="operator",
            purpose=LeasePurpose.FENCE,
            node_ids=["node-31"],
            lease_id="lease-axe-fence",
            permanent=True,
            workload="research",
            reason="fence fixture",
        )
        code, raw = self._req(
            "POST", f"/api/leases/{fence.id}/kill", {"reason": "try axe fence"}
        )
        self.assertEqual(code, 409, raw)
        self.assertIn("permanent fence", raw)
        self.assertEqual(self.db.get_lease(fence.id).released_at, "")


class ItemEvictAPITests(unittest.TestCase):
    """The operator handoff route: preview, one case, idempotency, the 409 matrix."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.autonomy = AutonomyStore(self.root / "gate-autonomy.json")
        self.sched = FactoryScheduler(self.db, autonomy_store=self.autonomy)
        self.api = FactoryAPI(self.db, scheduler=self.sched)
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
    ) -> tuple[int, str]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        sent = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            f"{self.srv.base_url}{path}", data=data, headers=sent, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def _item(self, title: str = "Evict me", **kwargs) -> object:
        return self.db.create_item(
            kind=ItemKind.MODEL, title=title, stage=Stage.FIT_ASSESSMENT, **kwargs
        )

    def _cases(self) -> list:
        return [it for it in self.db.list_items() if resolver.is_case(it)]

    def _assert_no_handoff(self, item) -> None:
        self.assertEqual(self.db.get_item(item.id).status, item.status)
        self.assertIsNone(self.db.get_item(resolver.case_id_for(f"operator:{item.id}")))
        self.assertEqual(
            [
                event
                for event in self.db.list_recent_events(entity_type="item", limit=200)
                if event.entity_id == item.id and event.event_type == "resolver.evicted"
            ],
            [],
        )

    def test_post_creates_one_case_and_is_idempotent(self) -> None:
        item = self._item()
        status, body = self._req(
            "POST", f"/api/items/{item.id}/evict", {"actor": "tester", "reason": "diagnose it"}
        )
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        case_id = resolver.case_id_for(f"operator:{item.id}")
        self.assertEqual(payload["case"]["id"], case_id)
        self.assertTrue(payload["preview"]["allowed"])
        self.assertTrue(payload["preview"]["case_exists"])
        parked = self.db.get_item(item.id)
        self.assertIs(parked.status, ItemStatus.PARKED)
        self.assertEqual(parked.spec["resolver_evict"]["case_item_id"], case_id)
        self.assertEqual(parked.spec["resolver_evict"]["actor"], "tester")
        self.assertEqual(
            resolver.case_spec(self.db.get_item(case_id))["key"], f"operator:{item.id}"
        )
        self.assertEqual(len(self._cases()), 1)

        status, body = self._req(
            "POST", f"/api/items/{item.id}/evict", {"actor": "tester", "reason": "again"}
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["case"]["id"], case_id)
        self.assertEqual(len(self._cases()), 1)
        self.assertEqual(self.db.get_item(item.id).version, parked.version)
        events = [
            event
            for event in self.db.list_recent_events(entity_type="item", limit=200)
            if event.entity_id == item.id and event.event_type == "resolver.evicted"
        ]
        self.assertEqual(len(events), 2)
        self.assertFalse(events[0].payload["deduped"])
        self.assertTrue(events[-1].payload["deduped"])

    def test_get_preview_reports_allowed_reason_and_ceiling(self) -> None:
        item = self._item()
        status, body = self._req("GET", f"/api/items/{item.id}/evict")
        self.assertEqual(status, 200, body)
        payload = json.loads(body)
        preview = payload["preview"]
        step = self.api.budget_store.resolve_step("resolver")
        self.assertEqual(payload["item"]["id"], item.id)
        self.assertTrue(preview["allowed"])
        self.assertEqual(preview["reason"], "")
        self.assertEqual(preview["case_id"], resolver.case_id_for(f"operator:{item.id}"))
        self.assertFalse(preview["case_exists"])
        self.assertTrue(preview["resolver_enabled"])
        self.assertEqual(
            preview["turn"],
            {
                "cost_usd": float(step["max_cost_usd"]["value"]),
                "time_s": int(step["max_time_s"]["value"]),
            },
        )
        self._assert_no_handoff(item)

    def test_running_item_is_refused_and_named(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.MODEL, title="Busy", stage=Stage.PRE_PRODUCTION
        )
        item = self.db.transition_item(item.id, to_status=ItemStatus.RUNNING)
        self.db.create_stage_run(
            item_id=item.id,
            stage=Stage.PRE_PRODUCTION,
            attempt=1,
            runner_kind="omp",
            run_id="run-evict-live",
            actor="test",
        )
        status, body = self._req("POST", f"/api/items/{item.id}/evict", {})
        self.assertEqual(status, 409, body)
        self.assertIn("run-evict-live", json.loads(body)["detail"])
        self._assert_no_handoff(item)

    def test_open_gate_is_refused(self) -> None:
        item = self._item()
        gate = self.db.open_gate(item.id, GateType.FAILURE_TRIAGE, "decide", pause_item=False)
        self.assertEqual(self.db.get_gate(gate.id).resolved_at, "")
        status, body = self._req("POST", f"/api/items/{item.id}/evict", {})
        self.assertEqual(status, 409, body)
        self.assertIn(gate.id, json.loads(body)["detail"])
        self._assert_no_handoff(item)

    def test_pending_gate_with_a_resolution_stamp_is_evictable(self) -> None:
        item = self._item("Half-resolved gate")
        gate = self.db.open_gate(item.id, GateType.FAILURE_TRIAGE, "decide", pause_item=False)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE gates SET resolved_at = ? WHERE id = ?",
                ("2026-12-13T00:00:00Z", gate.id),
            )
        self.assertIs(self.db.get_gate(gate.id).status, GateStatus.PENDING)
        self.assertEqual(self.db.get_gate(gate.id).resolved_at, "2026-12-13T00:00:00Z")
        status, body = self._req("POST", f"/api/items/{item.id}/evict", {"actor": "tester"})
        self.assertEqual(status, 200, body)
        self.assertIs(self.db.get_item(item.id).status, ItemStatus.PARKED)
        self.assertEqual(len(self._cases()), 1)

    def test_resolver_case_terminal_item_and_switch_off_are_refused(self) -> None:
        case = resolver.ensure_case(
            self.db,
            {"key": "sig:backlog:ValueError:boom", "family": "", "kind": "repeat", "evidence": {}},
            repo_dir=self.root,
        )
        status, body = self._req("POST", f"/api/items/{case.id}/evict", {})
        self.assertEqual(status, 409, body)
        self.assertIn("resolver case", json.loads(body)["detail"])

        done = self.db.create_item(
            kind=ItemKind.MODEL, title="Shipped", stage=Stage.DONE, status=ItemStatus.DONE
        )
        status, body = self._req("POST", f"/api/items/{done.id}/evict", {})
        self.assertEqual(status, 409, body)
        self.assertIn("nothing to evict", json.loads(body)["detail"])

        idle = self._item("Switch off")
        self.sched.update_resolver(False, actor="test")
        try:
            status, body = self._req("POST", f"/api/items/{idle.id}/evict", {})
            self.assertEqual(status, 409, body)
            self.assertIn("switched off", json.loads(body)["detail"])
            self._assert_no_handoff(idle)
        finally:
            self.sched.update_resolver(True, actor="test")


class DiscoveryReviewAPITests(unittest.TestCase):
    """The one endpoint the Discovery card posts to, plus its readiness flag."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.db = FactoryDB(Path(self._td.name) / "factory.db")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.sched = FactoryScheduler(self.db)
        self.calls: list[tuple[str, str, str]] = []

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _trigger(self, item_id: str, context: str, actor: str) -> dict:
        self.calls.append((item_id, context, actor))
        return {"item_id": item_id, "requested_at": "2026-01-01T00:00:00Z"}

    def _api(self, trigger: object = None) -> FactoryAPI:
        # None means the wired trigger; any other value (including False) is used.
        review = self._trigger if trigger is None else trigger
        return FactoryAPI(
            self.db,
            lease_manager=self.lm,
            scheduler=self.sched,
            review_trigger=review,
        )

    def _bare_api(self) -> FactoryAPI:
        return FactoryAPI(self.db, lease_manager=self.lm, scheduler=self.sched)

    def _card(self):
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="review me",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            status=ItemStatus.QUEUED,
            source=ItemSource.DISCOVERY,
            spec={"source": "discovery", "rationale": "why"},
        )

    def test_review_endpoint_acknowledges_with_202(self) -> None:
        card = self._card()
        resp = self._api().handle(
            "POST", f"/api/items/{card.id}/review", {"context": "why this one?"}
        )
        self.assertEqual(resp.status, 202)
        self.assertTrue(resp.body["ok"])
        self.assertTrue(resp.body["review_ready"])
        self.assertEqual(self.calls, [(card.id, "why this one?", "operator")])

    def test_a_refused_request_is_a_non_2xx_with_a_plain_error(self) -> None:
        card = self._card()

        def refuse(*_args: object) -> dict:
            raise ValueError("a review requested by alice is still running")

        resp = self._api(trigger=refuse).handle(
            "POST", f"/api/items/{card.id}/review", {"context": ""}
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("still running", resp.body["error"])

    def test_status_reports_review_ready_only_when_a_runner_is_wired(self) -> None:
        bare = self._bare_api().handle("GET", "/api/status").body
        self.assertFalse(bare["review_ready"])
        self.assertFalse(bare["discovery_ready"])
        wired = self._api().handle("GET", "/api/status").body
        self.assertTrue(wired["review_ready"])

    def test_the_card_payload_carries_review_ready(self) -> None:
        card = self._card()
        row = next(
            item
            for item in self._api().handle("GET", "/api/items?track=discovery").body["items"]
            if item["id"] == card.id
        )
        self.assertTrue(row["review_ready"])
        bare = next(
            item
            for item in self._bare_api()
            .handle("GET", "/api/items?track=discovery")
            .body["items"]
            if item["id"] == card.id
        )
        self.assertFalse(bare["review_ready"])
        resp = self._bare_api().handle(
            "POST", f"/api/items/{card.id}/review", {"context": ""}
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("no Discovery review runner", resp.body["error"])



CLONE = "/home/op/.cache/sparkrun/registries/littlecedar"


class RecipeFenceAPITests(unittest.TestCase):
    """The shipped-recipe menu, the cutover write, and the derived gate payload."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "recipes" / "lane").mkdir(parents=True)
        self.payload = b"name: arm\nimage: x@sha256:abc\n"
        (self.root / "recipes" / "lane" / "arm.yaml").write_bytes(self.payload)
        self.revision = hashlib.sha256(self.payload).hexdigest()
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.cutovers: list[str] = []
        self.api = FactoryAPI(
            self.db,
            lease_manager=self.lm,
            repo_dir=self.root,
            gap_cutover=lambda lease_id: self.cutovers.append(lease_id) or {"ok": True},
        )
        fenceworkload.clear_catalog_cache()

    def tearDown(self) -> None:
        fenceworkload.clear_catalog_cache()
        self.db.close()
        self._td.cleanup()

    def _catalog(self, rows, *, rc: int = 0, stderr: str = ""):
        def run(argv, cwd):
            return rc, json.dumps(rows), stderr

        return mock.patch("autofactory.fenceworkload._run_sparkrun", run)

    def _row(self, name: str, path: str, file: str = "") -> dict:
        return {
            "name": name,
            "file": file or path.rsplit("/", 1)[-1][: -len(".yaml")],
            "path": f"{CLONE}/{path}",
            "model": "org/model",
            "description": name,
            "runtime": "sglang",
            "min_nodes": 1,
            "tp": 1,
        }

    def _fence(
        self, *, recipe: bool = True, spec: dict | None = None, node: str = "node-34"
    ) -> str:
        body: dict = {"node_ids": [node], "reason": "shipped serve"}
        if recipe:
            with self._catalog([self._row("@littlecedar/arm", "recipes/lane/arm.yaml")]):
                resp = self.api.handle(
                    "POST",
                    "/api/fences",
                    body | {"recipe": "@littlecedar/arm", "cluster": "WOPR"},
                )
        else:
            resp = self.api.handle(
                "POST", "/api/fences", body | {"workload": "cmd-serve", "workload_spec": spec}
            )
        self.assertEqual(resp.status, 201, resp.body)
        return resp.body["fence"]["id"]

    def test_the_menu_is_sparkruns_filtered_catalog(self) -> None:
        rows = [
            self._row("@littlecedar/arm", "recipes/lane/arm.yaml"),
            self._row("@littlecedar/zz-hidden", "recipes/lane/zz-hidden.yaml"),
            self._row("@other/arm", "recipes/lane/arm.yaml"),
        ]
        with self._catalog(rows):
            resp = self.api.handle("GET", "/api/recipes")
        self.assertEqual(resp.status, 200)
        self.assertEqual([r["name"] for r in resp.body["recipes"]], ["@littlecedar/arm"])
        self.assertEqual(resp.body["recipes"][0]["path"], "recipes/lane/arm.yaml")

    def test_a_catalog_failure_is_a_400_with_sparkruns_detail(self) -> None:
        for rc, stdout, stderr in ((2, "", "registry missing"), (0, "not json", ""), (0, "[]", "")):
            def run(argv, cwd, _rc=rc, _stdout=stdout, _stderr=stderr):
                return _rc, _stdout, _stderr

            fenceworkload.clear_catalog_cache()
            with mock.patch("autofactory.fenceworkload._run_sparkrun", run):
                resp = self.api.handle("GET", "/api/recipes")
            self.assertEqual(resp.status, 400, resp.body)
            self.assertEqual(resp.body["error"], "catalog-unavailable")

    def test_a_recipe_fence_stores_the_path_and_revision_not_commands(self) -> None:
        fence_id = self._fence()
        spec = self.db.get_lease(fence_id).workload_spec
        self.assertEqual(spec["recipe"], "recipes/lane/arm.yaml")
        self.assertEqual(spec["recipe_revision"], self.revision)
        self.assertEqual(spec["name"], "@littlecedar/arm")
        for command in ("stop", "start", "gone_check", "healthy_check"):
            self.assertNotIn(command, spec)

    def test_a_recipe_absent_from_the_listing_is_refused(self) -> None:
        (self.root / "recipes" / "lane" / "other.yaml").write_bytes(b"name: other\n")
        with self._catalog([self._row("@littlecedar/other", "recipes/lane/other.yaml")]):
            resp = self.api.handle(
                "POST",
                "/api/fences",
                {
                    "node_ids": ["node-34"],
                    "reason": "x",
                    "recipe": "@littlecedar/arm",
                    "cluster": "WOPR",
                },
            )
        self.assertEqual(resp.status, 400, resp.body)
        self.assertIn("recipe-not-listed", resp.body["detail"])

    def test_a_recipe_change_is_a_cutover_and_never_moves_nodes(self) -> None:
        fence_id = self._fence()
        moved = self.api.handle(
            "PATCH", f"/api/fences/{fence_id}", {"node_ids": ["node-35"], "reason": "x"}
        )
        self.assertEqual(moved.status, 400)
        self.assertIn("nodes-changed", moved.body["detail"])

        (self.root / "recipes" / "lane" / "arm2.yaml").write_bytes(b"name: arm2\n")
        with self._catalog(
            [
                self._row("@littlecedar/arm", "recipes/lane/arm.yaml"),
                self._row("@littlecedar/arm2", "recipes/lane/arm2.yaml"),
            ]
        ):
            resp = self.api.handle(
                "PATCH",
                f"/api/fences/{fence_id}",
                {
                    "recipe": "@littlecedar/arm2",
                    "cluster": "WOPR",
                    "apply": "next_gap",
                    "reason": "repinned",
                },
            )
        self.assertEqual(resp.status, 200, resp.body)
        lease = self.db.get_lease(fence_id)
        self.assertEqual(lease.workload_spec["recipe"], "recipes/lane/arm.yaml")
        self.assertEqual(lease.pending_cutover["recipe"], "recipes/lane/arm2.yaml")
        self.assertEqual(self.cutovers, [], "an edit never restarts the serve inline")

    def test_apply_now_without_a_replacement_is_refused(self) -> None:
        fence_id = self._fence()
        resp = self.api.handle(
            "PATCH", f"/api/fences/{fence_id}", {"apply": "now", "reason": "x"}
        )
        self.assertEqual(resp.status, 400, resp.body)
        self.assertIn("replacement-required", resp.body["detail"])
        self.assertEqual(self.cutovers, [])

    def test_apply_now_uses_the_recorded_replacement(self) -> None:
        fence_id = self._fence()
        (self.root / "recipes" / "lane" / "arm2.yaml").write_bytes(b"name: arm2\n")
        with self._catalog(
            [self._row("@littlecedar/arm2", "recipes/lane/arm2.yaml")]
        ):
            resp = self.api.handle(
                "PATCH",
                f"/api/fences/{fence_id}",
                {
                    "recipe": "@littlecedar/arm2",
                    "cluster": "WOPR",
                    "apply": "now",
                    "reason": "repinned",
                },
            )
        self.assertEqual(resp.status, 200, resp.body)
        self.assertEqual(self.cutovers, [fence_id])
        self.assertIn("cutover", resp.body)

    def test_the_fleet_payload_carries_the_gate_and_removal_guard(self) -> None:
        fence_id = self._fence()
        fence = next(
            row for row in self.api.get_fleet()["leases"] if row["id"] == fence_id
        )
        self.assertTrue(fence["recipe_status"]["ok"])
        self.assertTrue(fence["removal_needs_confirmation"])
        self.assertEqual(fence["pending_cutover"], {})

        (self.root / "recipes" / "lane" / "arm.yaml").write_bytes(self.payload + b"# x\n")
        fence = next(
            row for row in self.api.get_fleet()["leases"] if row["id"] == fence_id
        )
        self.assertFalse(fence["recipe_status"]["ok"])
        self.assertEqual(fence["recipe_status"]["gate"], "RECIPE IN FENCE WILL BE REPLACED")

        plain = self._fence(
            recipe=False,
            node="node-35",
            spec={
                "kind": "container",
                "name": "cmd-serve",
                "stop": "docker stop cmd-serve",
                "gone_check": "docker ps -q -f name=cmd-serve",
                "start": "docker start cmd-serve",
                "healthy_check": "curl -fsS http://127.0.0.1:8000/healthz",
            },
        )
        row = next(row for row in self.api.get_fleet()["leases"] if row["id"] == plain)
        self.assertFalse(row["removal_needs_confirmation"])
        self.assertIsNone(row["recipe_status"])

    def test_a_recipe_without_a_cluster_is_refused(self) -> None:
        with self._catalog([self._row("@littlecedar/arm", "recipes/lane/arm.yaml")]):
            created = self.api.handle(
                "POST",
                "/api/fences",
                {"node_ids": ["node-34"], "reason": "x", "recipe": "@littlecedar/arm"},
            )
        self.assertEqual(created.status, 400, created.body)
        self.assertIn("cluster-missing", created.body["detail"])
        self.assertEqual(
            [le for le in self.db.list_active_leases() if le.purpose is LeasePurpose.FENCE],
            [],
        )

    def test_a_recipe_and_a_workload_spec_together_are_refused(self) -> None:
        with self._catalog([self._row("@littlecedar/arm", "recipes/lane/arm.yaml")]):
            resp = self.api.handle(
                "POST",
                "/api/fences",
                {
                    "node_ids": ["node-34"],
                    "reason": "x",
                    "recipe": "@littlecedar/arm",
                    "cluster": "WOPR",
                    "workload_spec": {"kind": "container", "name": "x"},
                },
            )
        self.assertEqual(resp.status, 400, resp.body)
        self.assertIn("recipe-mixed", resp.body["detail"])


class RepinProposalAPI(unittest.TestCase):
    """A re-pin enters through the trigger gate; propose is its operator path."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        (self.root / "recipes" / "x").mkdir(parents=True)
        (self.root / "recipes" / "x" / "a.yaml").write_text("model: org/m\n")
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.api = FactoryAPI(self.db, repo_dir=self.root)

    def _propose(self, **overrides: object):
        body = {
            "recipe_path": "recipes/x/a.yaml",
            "field": "container",
            "from": "ns/img:t@sha256:" + "0" * 64,
            "to": "ns/img:t@sha256:" + "1" * 64,
            "kind": "improvement",
            "ref": ["rcpt-baseline"],
            "reason": "the paired cell is expected to clear the threshold",
        }
        body.update(overrides)
        return self.api.handle("POST", "/api/repin/propose", body)

    def test_an_untriggered_repin_item_is_400(self) -> None:
        resp = self.api.handle(
            "POST", "/api/items",
            {"kind": "repin", "title": "pin drift", "recipe_path": "recipes/x/a.yaml", "spec": {}},
        )
        self.assertEqual(resp.status, 400)
        self.assertIn("trigger", resp.body["detail"])
        self.assertEqual(self.db.list_items(), [])

    def test_propose_creates_a_triggered_operator_card(self) -> None:
        resp = self._propose()
        self.assertEqual(resp.status, 201, resp.body)
        item = self.db.get_item(resp.body["item"]["id"])
        self.assertEqual(item.kind, ItemKind.REPIN)
        self.assertEqual(item.source, ItemSource.OPERATOR)
        self.assertEqual(item.stage, Stage.FIT_ASSESSMENT)
        self.assertEqual(item.spec["repin"]["trigger"]["kind"], "improvement")
        self.assertEqual(item.spec["repin"]["pin"]["to"], "ns/img:t@sha256:" + "1" * 64)

    def test_propose_refuses_a_malformed_security_ref(self) -> None:
        resp = self._propose(kind="security", ref=["not-a-cve"])
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.db.list_items(), [])

    def test_the_cli_parser_carries_the_propose_fields(self) -> None:
        from autofactory import cli

        args = cli.build_parser().parse_args([
            "repin", "propose", "--recipe", "recipes/x/a.yaml",
            "--from", "a@sha256:" + "0" * 64, "--to", "a@sha256:" + "1" * 64,
            "--kind", "operator", "--ref", "https://example.invalid/notes",
            "--reason", "release notes name a perf fix",
        ])
        self.assertEqual(args.cmd, "repin")
        self.assertEqual(args.r_cmd, "propose")
        self.assertEqual(args.ref, ["https://example.invalid/notes"])

    def test_the_cli_parser_defaults_reconcile_to_dry_run(self) -> None:
        from autofactory import cli

        args = cli.build_parser().parse_args(["repin", "reconcile"])
        self.assertFalse(args.apply)


if __name__ == "__main__":
    unittest.main()


class DiscoveryTrackAPITests(unittest.TestCase):
    """``/api/discovery/track``: three stages, one store write, one audit event."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.addCleanup(self.db.close)
        self.db.ensure_scheduled_task(
            "discovery", "Discovery", interval_s=86400, timeout_s=1800, at_hour="02:00"
        )
        self.store = StagePolicyStore(
            self.root / "stage-policies.json",
            audit=lambda event, actor, payload: self.db.append_event(
                "stage_policies", "document", event, actor=actor, payload=payload
            ),
        )
        self.api = FactoryAPI(self.db, stage_policies=self.store)

    def test_get_lists_three_stages_with_state_and_depth(self) -> None:
        self.db.create_item(
            kind=ItemKind.MODEL,
            title="Waiting candidate",
            track=Track.DISCOVERY,
            stage=Stage.INTAKE_NEW,
            source="discovery",
        )
        self.db.upsert_stage_state(
            Stage.INTAKE_NEW,
            started_at="2026-12-14T01:00:00Z",
            finished_at="2026-12-14T01:00:01Z",
            outcome="ok",
            detail="promoted 1, refused 0, screened out 0",
        )
        resp = self.api.handle("GET", "/api/discovery/track")
        self.assertEqual(resp.status, 200, resp.body)
        stages = {row["stage"]: row for row in resp.body["stages"]}
        self.assertEqual(set(stages), {"scout", "intake_new", "intake_repin"})
        self.assertTrue(stages["scout"]["enabled"])
        self.assertEqual(stages["scout"]["at_hour"], "02:00")
        self.assertEqual(stages["intake_new"]["depth"], 1)
        self.assertEqual(stages["intake_new"]["last_outcome"], "ok")
        self.assertFalse(stages["intake_new"]["enabled"])
        self.assertTrue(stages["intake_repin"]["enabled"])
        self.assertEqual(resp.body["file"], str(self.root / "stage-policies.json"))

    def test_put_round_trips_one_stage_and_audits(self) -> None:
        resp = self.api.handle(
            "PUT",
            "/api/discovery/track",
            {"actor": "web-ui", "stage": "intake_new", "policy": {"enabled": True, "per_tick": 2}},
        )
        self.assertEqual(resp.status, 200, resp.body)
        stages = {row["stage"]: row for row in resp.body["stages"]}
        self.assertTrue(stages["intake_new"]["enabled"])
        self.assertEqual(stages["intake_new"]["per_tick"], 2)
        self.assertTrue(stages["intake_repin"]["enabled"])
        self.assertEqual(self.store.policies().intake_new.per_tick, 2)
        events = self.db.list_recent_events(event_type="stage_policies.updated", limit=5)
        self.assertEqual([event.actor for event in events], ["web-ui"])

    def test_put_refuses_the_scout_unknown_stages_and_bad_values(self) -> None:
        for body in (
            {"stage": "scout", "policy": {"enabled": False}},
            {"stage": "bogus", "policy": {}},
            {"stage": "intake_new", "policy": {"per_tick": 0}},
            {"stage": "intake_repin", "policy": {"per_day": -1}},
            {"stage": "intake_new"},
        ):
            with self.subTest(body=body):
                resp = self.api.handle("PUT", "/api/discovery/track", body)
                self.assertEqual(resp.status, 400, resp.body)
        self.assertIn("scheduled-tasks/update", self.api.handle(
            "PUT", "/api/discovery/track", {"stage": "scout", "policy": {}}
        ).body["detail"])
        self.assertFalse(self.store.policies().intake_new.enabled)

    def test_put_without_a_store_is_409(self) -> None:
        api = FactoryAPI(self.db)
        resp = api.handle(
            "PUT",
            "/api/discovery/track",
            {"stage": "intake_new", "policy": {"enabled": True}},
        )
        self.assertEqual(resp.status, 409)
        # GET still answers from code defaults and the live rows.
        self.assertEqual(api.handle("GET", "/api/discovery/track").status, 200)
