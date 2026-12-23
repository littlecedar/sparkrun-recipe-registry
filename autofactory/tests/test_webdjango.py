"""Django admin, board, and transport tests.

Skipped unless the optional ``web`` extra is installed (``autofactory[web]``).
No Django import happens at module scope, so the default stdlib discovery run
skips this module cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import urllib.error
import urllib.request
import warnings
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from autofactory.api import FactoryAPI
from autofactory.cli import main as cli_main
from autofactory.config import OmpConfig, SchedulerConfig
from autofactory.db import FactoryDB
from autofactory.leases import LeaseManager
from autofactory.models import (
    FenceAction,
    GateStatus,
    ItemStatus,
    LeasePurpose,
    Stage,
    SUPPORT_DISPATCH_STAGES,
)
from autofactory.runtime import FactoryRuntime
from autofactory.scheduler import FactoryScheduler, REQUIRED_PIPELINE_STAGES
from tests.support import FactoryTestServer, make_test_fleet_config

HAVE_DJANGO = importlib.util.find_spec("django") is not None
_SETTINGS_ROOT: Path | None = None

FACTORY_TABLES = {
    "items",
    "gates",
    "nodes",
    "leases",
    "receipts",
    "dependencies",
    "stage_runs",
    "lanes",
    "events",
    "schema_migrations",
    "fence_audit_log",
    "merge_lock",
    "gate_pass_cache",
    "scheduled_tasks",
}
DJANGO_TABLES = {
    "django_migrations",
    "django_content_type",
    "django_admin_log",
    "django_session",
    "auth_user",
}


def _table_names(db_path: Path) -> set[str]:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows}


def _schema_hash(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()
    return hashlib.sha256(repr(rows).encode("utf-8")).hexdigest()


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class WebdjangoAdminTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.factory_path, cls.admin_path = _ensure_django()
        cls.store = FactoryDB(cls.factory_path)
        cls.store.initialize()
        item = cls.store.create_item(
            kind="model",
            title="t8 admin test item",
            item_id="item-t8",
            stage="pre_production",
            status="running",
        )
        gate = cls.store.open_gate(
            "item-t8",
            "failure_triage",
            "t8 seeded failure triage gate",
            gate_id="gate-t8",
            actor="operator",
        )
        cls.item_id = item.id
        cls.gate_id = gate.id
        cls.schema_hash = _schema_hash(cls.factory_path)

        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from django.test import Client

        call_command("migrate", database="default", verbosity=0, interactive=False)
        get_user_model().objects.create_superuser(
            "operator", "operator@localhost", "t8-password"
        )
        cls.client = Client(SERVER_NAME="127.0.0.1")
        cls.client.force_login(get_user_model().objects.get(username="operator"))

    @classmethod
    def tearDownClass(cls) -> None:
        from django.db import connections

        for connection in connections.all():
            connection.close()
        cls.store.close()
        super().tearDownClass()

    def test_changelists_render(self) -> None:
        for model in ("item", "gate", "node", "lease", "receipt"):
            with self.subTest(model=model):
                resp = self.client.get(f"/admin/webdjango/{model}/")
                self.assertEqual(resp.status_code, 200)

    def test_gate_action_resolves_through_api(self) -> None:
        from autofactory.webdjango.models import Gate

        resp = self.client.post(
            "/admin/webdjango/gate/",
            {
                "action": "approve_gate",
                "_selected_action": [self.gate_id],
                "index": "0",
            },
        )
        self.assertEqual(resp.status_code, 302)

        gate = Gate.objects.get(pk=self.gate_id)
        self.assertEqual(gate.status, "approved")
        self.assertEqual(gate.resolved_by, "operator")
        events = [
            event
            for event in self.store.list_events(entity_type="gate", entity_id=self.gate_id)
            if event.event_type == "gate.resolved"
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].actor, "operator")
        self.assertEqual(events[0].payload["decision"], "approved")
        self.assertEqual(events[0].payload["item_id"], self.item_id)
        item = self.store.get_item(self.item_id)
        self.assertIsNotNone(item)
        self.assertEqual(item.status.value, "queued")

    def test_models_refuse_writes(self) -> None:
        from autofactory.webdjango.models import Gate

        gate = Gate.objects.get(pk=self.gate_id)
        with self.assertRaises(NotImplementedError):
            gate.save()
        with self.assertRaises(NotImplementedError):
            gate.delete()

    def test_no_factory_pollution(self) -> None:
        from django.core.management import call_command
        from django.db import DatabaseError

        factory_tables = _table_names(self.factory_path)
        admin_tables = _table_names(self.admin_path)
        self.assertFalse(factory_tables & DJANGO_TABLES)
        self.assertFalse(admin_tables & FACTORY_TABLES)
        self.assertEqual(_schema_hash(self.factory_path), self.schema_hash)

        # Negative control: the query-only factory alias refuses migrations,
        # and no migration recorder table can appear there.
        with self.assertRaises(DatabaseError):
            call_command("migrate", database="factory", verbosity=0, interactive=False)
        self.assertNotIn("django_migrations", _table_names(self.factory_path))
        self.assertEqual(_schema_hash(self.factory_path), self.schema_hash)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class WebdjangoBoardTests(unittest.TestCase):
    """t9 board pages, form actions, and the temporary graph/events endpoints."""

    def setUp(self) -> None:
        # The sources file lives in the class-wide temp state dir; start each test clean.
        (Path(self._td.name) / "discovery-sources.json").unlink(missing_ok=True)
        (Path(self._td.name) / "budget.json").unlink(missing_ok=True)
        # The board snapshot is tick-refreshed in production; these tests seed the
        # shared store directly, so start each one cold instead of inheriting the
        # rows another test published.
        self.api.invalidate_board_snapshot()

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._td = tempfile.TemporaryDirectory()
        root = Path(cls._td.name)
        cls.factory_path = root / "factory.db"
        cls.admin_path = root / "admin.db"
        cls.store = FactoryDB(cls.factory_path)
        cls.store.initialize()
        cls.fleet = make_test_fleet_config()
        cls.store.sync_nodes_from_fleet(cls.fleet)

        cls.store.create_item(
            kind="model",
            title="t9 seeded item",
            item_id="item-t9",
            stage="fit_assessment",
            status="queued",
            model_repo="org/t9-seed",
        )
        cls.store.create_item(
            kind="model",
            title="t9 discovery candidate",
            item_id="item-disc",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/t9-disc",
            spec={"source_urls": ["https://example.com/t9"], "quantization": "bf16"},
        )
        cls.store.open_gate(
            "item-t9",
            "ship_or_retire",
            "t9 seeded gate",
            gate_id="gate-t9",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship or retire?",
            },
        )
        cls.store.open_gate(
            "item-t9",
            "license_unlock",
            "t9 seeded license gate",
            gate_id="gate-t9-license",
            actor="operator",
            details={
                "license_name": "custom-gated",
                "license_status": "gated",
                "signature": "http-403",
                "signature_detail": "403 Client Error: Forbidden for url: "
                "https://huggingface.co/org/t9-seed",
            },
        )
        cls.store.create_item(
            kind="model",
            title="t9 repo-less gate item",
            item_id="item-t9-no-repo",
            stage="fit_assessment",
            status="queued",
        )
        cls.store.open_gate(
            "item-t9-no-repo",
            "license_unlock",
            "t9 repo-less license gate",
            gate_id="gate-t9-no-repo",
            actor="operator",
            details={"license_name": "other", "license_status": "unknown"},
        )
        cls.store.create_lease(
            holder="operator",
            purpose="manual",
            node_ids=["node-31"],
            lease_id="lease-t9",
            reason="t9 seeded lease",
            expires_at=time.time() + 3600,
        )
        shipped = cls.store.create_item(
            kind="model",
            title="t9 shipped item",
            item_id="item-shipped",
            track="support",
            stage="verifying",
            status="queued",
        )
        cls.store.transition_item(
            "item-shipped",
            to_stage="done",
            to_status="done",
            expected_version=shipped.version,
            updates={"spec": {"no_pr_reason": "test fixture: no PR expected"}},
            actor="operator",
            reason="seed shipped item",
        )
        cls.store.create_receipt(
            item_id="item-t9",
            recipe_path="recipes/t9/recipe.yml",
            hosts=["node-31"],
            boot_verdict="pass",
            receipt_dir=".scratch/t9",
            receipt_id="rcpt-t9",
            measured=True,
        )
        cls.store.create_receipt(
            item_id="item-t9",
            recipe_path="recipes/t9/recipe.yml",
            hosts=["node-31"],
            boot_verdict="preflight_failed",
            receipt_dir=".scratch/t9-failed",
            receipt_id="rcpt-t9-failed",
        )
        cls.store.create_item(
            kind="model",
            title="t9 drained item",
            item_id="item-drained",
            stage="done",
            status="done",
        )
        cls.store.dismiss_item("item-drained", actor="operator")
        for suffix in ("a", "b"):
            cls.store.create_receipt(
                item_id="item-drained",
                recipe_path="recipes/t9/drained.yml",
                hosts=["node-31"],
                boot_verdict="pass",
                receipt_dir=f".scratch/t9-drained-{suffix}",
                receipt_id=f"rcpt-drained-{suffix}",
                measured=True,
            )
        cls.store.create_item(
            kind="model",
            title="t9 retired item",
            item_id="item-retired",
            stage="retired",
            status="retired",
        )
        cls.store.create_receipt(
            item_id="item-retired",
            recipe_path="recipes/t9/retired.yml",
            hosts=["node-31"],
            boot_verdict="fail",
            receipt_dir=".scratch/t9-retired",
            receipt_id="rcpt-retired",
        )
        merged = cls.store.create_item(
            kind="model",
            title="t9mergedPR",
            item_id="item-pr-merged",
            stage="inclusion_assessment",
            status="queued",
        )
        cls.store.transition_item(
            "item-pr-merged",
            to_stage="done",
            to_status="done",
            expected_version=merged.version,
            updates={
                "pr_branch": "autofactory/item-pr-merged",
                "pr_url": "https://github.com/example/repo/pull/4",
                "spec": {
                    "pr_title": "Promote t9 merged arm",
                    "pr_state": "MERGED",
                    "pr_merged_at": "2026-12-05T12:00:00Z",
                },
            },
            actor="operator",
            reason="seed merged PR",
        )
        cls.store.create_item(
            kind="model",
            title="t9pendingPR",
            item_id="item-pr-pending",
            stage="fit_assessment",
            status="queued",
            pr_branch="autofactory/item-pr-pending",
            spec={
                "support": {
                    "artifacts": {
                        "paths": ["recipes/t9/pending.yml"],
                        "commit_sha": "abc123def4567890",
                        "branch": "autofactory/item-pr-pending",
                    }
                }
            },
        )
        cls.store.create_item(
            kind="model",
            title="t9 zero-diff bundle",
            item_id="item-pr-zero-diff",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="autofactory/item-pr-zero-diff",
            spec={"support": {"artifacts": {"paths": [], "commit_sha": "deadbeefcafe"}}},
        )

        cls.store.ensure_scheduled_task(
            "deploy-check",
            "Deployed code matches origin/main",
            interval_s=3600,
            timeout_s=120,
        )
        cls.lm = LeaseManager(cls.store, cls.fleet)
        cls.api = FactoryAPI(
            cls.store,
            lease_manager=cls.lm,
            schedules_dir=Path(cls._td.name),
            discovery_trigger=lambda context="", mode="sweep": {
                "queued": True,
                "run_id": "disc-t9",
                "mode": mode,
                "focus_hint": context,
            },
            review_trigger=lambda item_id, context, actor: {
                "ok": True,
                "review_ready": True,
                "item_id": item_id,
                "requested_at": "2026-12-11T00:00:00Z",
            },
        )
        cls.server = FactoryTestServer(cls.api).start(background=True)
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = cls.server.base_url
        cls._old_pr_sync = os.environ.get("AUTOFACTORY_PR_SYNC")
        # No real gh on the test box: live PR sync is opt-in per test, which
        # mocks _gh_pr_view and restores this flag afterwards.
        os.environ["AUTOFACTORY_PR_SYNC"] = "0"

        _ensure_django()
        from django.test import Client, override_settings

        from autofactory.webdjango import views as board_views

        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"], FACTORY_DB_PATH=str(cls.factory_path)
        )
        cls._override.enable()
        board_views.get_factory_api.cache_clear()
        cls.client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import views as board_views

        if board_views.get_factory_api.cache_info().currsize:
            board_views.get_factory_api().db.close()
        board_views.get_factory_api.cache_clear()
        cls._override.disable()
        if cls._old_board_url is None:
            os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        else:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = cls._old_board_url
        if cls._old_pr_sync is None:
            os.environ.pop("AUTOFACTORY_PR_SYNC", None)
        else:
            os.environ["AUTOFACTORY_PR_SYNC"] = cls._old_pr_sync
        cls.server.stop()
        cls.store.close()
        cls._td.cleanup()
        super().tearDownClass()

    def _item_payload(self, title: str) -> dict[str, str]:
        return {
            "title": title,
            "model_repo": "org/t9",
            "track": "production",
            "source": "operator",
            "target_lane": "",
            "node_cost": "1",
            "priority_tier": "10",
        }

    def test_pages_render_seeded_data(self) -> None:
        cases = [
            ("/board/", ["t9 seeded item", "item-t9"]),
            ("/board/gates/", ["t9 seeded gate", "gate-t9"]),
            ("/board/discovery/", ["t9 discovery candidate", "item-disc"]),
            ("/board/fleet/", ["node-31", "t9 seeded lease"]),
            ("/board/shipped/", ["t9 shipped item", "item-shipped"]),
            ("/board/receipts/", ["rcpt-t9", "recipes/t9/recipe.yml"]),
            ("/board/pull-requests/", ["Promote t9 merged arm", "#4"]),
            ("/board/activity/", ["activity-feed", "Factory Activity"]),
        ]
        for path, needles in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode("utf-8")
                for needle in needles:
                    self.assertIn(needle, body)

    def test_watch_page_renders_and_escalates_keys_with_slashes(self) -> None:
        from autofactory.webdjango import views

        key = "storage:admit:LibertAIDAI/DeepSeek-V4.1-Flash-1214-NVFP4"
        payload = {
            "findings": [
                {
                    "key": key,
                    "detector": "storage",
                    "severity": "warn",
                    "subject": "LibertAIDAI/DeepSeek-V4.1-Flash-1214-NVFP4",
                    "state": "open",
                    "first_seen": "2026-12-15T00:00:00Z",
                    "last_seen": "2026-12-15T01:00:00Z",
                    "action": "",
                    "action_at": "",
                    "agent_run_id": "",
                    "evidence": {"reason": "admission refused"},
                }
            ],
            "counts": {"open": 1, "warn": 1},
        }
        real_call = views._call

        def fake_call(method, path, body=None, **kwargs):
            if method == "GET" and path.startswith("/api/watch"):
                return payload
            if method == "POST" and path == "/api/watch/escalate":
                return {"key": (body or {}).get("key")}
            return real_call(method, path, body, **kwargs)

        with mock.patch.object(views, "_call", side_effect=fake_call):
            response = self.client.get("/board/watch/")
            self.assertEqual(response.status_code, 200)
            body = response.content.decode("utf-8")
            self.assertIn(f"/board/watch/{key}/escalate/", body)
            posted = self.client.post(f"/board/watch/{key}/escalate/")
            self.assertEqual(posted.status_code, 302)

    def test_board_live_returns_status_counts_and_no_page_endpoints(self) -> None:
        from autofactory.webdjango import views

        real_call = views._call
        paths: list[str] = []

        def counting(method, path, body=None, **kwargs):
            paths.append(path)
            return real_call(method, path, body, **kwargs)

        with mock.patch.object(views, "_call", side_effect=counting):
            response = self.client.get("/board/live/", {"url": "/board/"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["page"], "/board/")
        for fragment_id in (
            "sched-badge",
            "deploy-badge",
            "spend-band",
            "gate-count",
            "discovery-count",
            "support-count",
        ):
            self.assertIn(fragment_id, payload["fragments"])
        roots = {path.split("?", 1)[0] for path in paths}
        self.assertEqual(
            roots,
            {"/api/status", "/api/spend"},
            f"a /board/ live update must read status and spend only: {paths}",
        )

    def test_board_live_fragments_match_a_fresh_render(self) -> None:
        from autofactory.webdjango import views
        import re

        def normalize(fragment: str) -> str:
            fragment = re.sub(r'title="[^"]*"', 'title=""', fragment)
            return re.sub(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?", "", fragment)

        live = self.client.get("/board/live/", {"url": "/board/"}).json()["fragments"]
        fresh = self.client.get("/board/")
        self.assertEqual(fresh.status_code, 200)
        parser = views._LiveFragmentParser()
        parser.feed(fresh.content.decode("utf-8"))
        parser.close()
        for fragment_id, fragment in live.items():
            self.assertIn(fragment_id, parser.fragments)
            self.assertEqual(
                normalize(fragment),
                normalize(parser.fragments[fragment_id]),
                f"live fragment {fragment_id} diverged from the fresh page",
            )

    def test_board_live_keeps_content_page_fragments_fresh(self) -> None:
        payload = self.client.get("/board/live/", {"url": "/board/fleet/"}).json()
        self.assertIn("fleet-nodes", payload["fragments"])
        self.assertIn("node-31", payload["fragments"]["fleet-nodes"])

    def test_board_live_rejects_non_board_and_absolute_urls(self) -> None:
        for url in (
            "https://example.com/board/",
            "//example.com/board/",
            "/api/status",
            "/board/live/",
            "/board/live/?url=/board/",
            "/board/../api/status",
        ):
            response = self.client.get("/board/live/", {"url": url})
            self.assertEqual(response.status_code, 400, url)

    def test_fleet_page_resolves_card_titles_and_unknown_marker(self) -> None:
        self.store.create_reservation(
            holder="item:item-t9",
            reason="card title reservation",
            expires_at=time.time() + 3600,
            node_ids=["node-34"],
            reservation_id="res-card-known",
        )
        self.store.create_lease(
            holder="item:item-missing",
            purpose="manual",
            node_ids=["node-35"],
            lease_id="lease-card-missing",
            reason="missing card lease",
            expires_at=time.time() + 3600,
        )
        try:
            response = self.client.get("/board/fleet/")
            self.assertEqual(response.status_code, 200)
            body = response.content.decode("utf-8")
            self.assertIn("t9 seeded item", body)
            self.assertIn('href="/board/items/item-t9/detail/"', body)
            self.assertIn("item-missing", body)
            self.assertIn("unknown card", body)
        finally:
            self.store.release_lease("lease-card-missing", actor="test", reason="cleanup")
            self.store.release_reservation("res-card-known", actor="test", reason="cleanup")

    def test_fleet_page_card_lookup_is_one_batch(self) -> None:
        from autofactory.webdjango import views

        self.store.create_reservation(
            holder="item:item-t9",
            reason="card title reservation",
            expires_at=time.time() + 3600,
            node_ids=["node-34"],
            reservation_id="res-card-batch",
        )
        self.store.create_lease(
            holder="item:item-missing",
            purpose="manual",
            node_ids=["node-35"],
            lease_id="lease-card-batch",
            reason="missing card lease",
            expires_at=time.time() + 3600,
        )
        real_call = views._call
        paths: list[str] = []

        def counting(method, path, body=None, **kwargs):
            paths.append(path)
            return real_call(method, path, body, **kwargs)

        try:
            with mock.patch.object(views, "_call", side_effect=counting):
                response = self.client.get("/board/fleet/")
            self.assertEqual(response.status_code, 200)
        finally:
            self.store.release_lease("lease-card-batch", actor="test", reason="cleanup")
            self.store.release_reservation("res-card-batch", actor="test", reason="cleanup")
        item_lookups = [path for path in paths if path.startswith("/api/items")]
        title_looks = [path for path in paths if path.startswith("/api/item-titles?")]
        self.assertEqual(len(title_looks), 1)
        self.assertTrue(title_looks[0].startswith("/api/item-titles?dismissed=1&ids="))
        self.assertIn("item-t9", title_looks[0])
        self.assertIn("item-missing", title_looks[0])
        self.assertEqual(
            [path for path in item_lookups if not path.startswith("/api/items?")], []
        )

    def test_receipts_page_looks_up_only_its_own_titles(self) -> None:
        from autofactory.webdjango import views

        real_call = views._call
        paths: list[str] = []

        def counting(method, path, body=None, **kwargs):
            paths.append(path)
            return real_call(method, path, body, **kwargs)

        with mock.patch.object(views, "_call", side_effect=counting):
            response = self.client.get("/board/receipts/")
        self.assertEqual(response.status_code, 200)
        title_looks = [path for path in paths if path.startswith("/api/item-titles?ids=")]
        self.assertEqual(len(title_looks), 1)
        self.assertIn("item-t9", title_looks[0])
        self.assertNotIn("item-disc", title_looks[0])

    def test_board_render_query_counts_stay_bounded(self) -> None:
        """One render reads items/gates a handful of times, never once per row."""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        db = FactoryDB(Path(td.name) / "bounded.db")
        db.initialize()
        self.addCleanup(db.close)
        for n in range(60):
            item_id = f"item-bounded-parked-{n}"
            db.create_item(
                kind="model",
                title=f"bounded parked {n}",
                item_id=item_id,
                track="support",
                stage="backlog",
                actor="test",
            )
            db._conn().execute(
                "UPDATE items SET status = 'awaiting_approval', version = version + 1 "
                "WHERE id = ?",
                (item_id,),
            )
        for n in range(1):
            item_id = f"item-bounded-card-{n}"
            db.create_item(
                kind="model",
                title=f"bounded card {n}",
                item_id=item_id,
                stage="fit_assessment",
                actor="test",
            )
            db.open_gate(
                item_id,
                "post_fit",
                f"bounded gate {n}",
                gate_id=f"gate-bounded-{n}",
                actor="operator",
            )

        server = FactoryTestServer(FactoryAPI(db)).start(background=True)
        self.addCleanup(server.stop)
        old_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = server.base_url

        def restore() -> None:
            if old_url is None:
                os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
            else:
                os.environ["AUTOFACTORY_BOARD_API_URL"] = old_url

        self.addCleanup(restore)
        with (
            mock.patch.object(db, "list_items", wraps=db.list_items) as items_call,
            mock.patch.object(db, "list_gates", wraps=db.list_gates) as gates_call,
        ):
            self.assertEqual(self.client.get("/board/").status_code, 200)
            board_items, board_gates = items_call.call_count, gates_call.call_count
            items_call.reset_mock()
            gates_call.reset_mock()
            self.assertEqual(self.client.get("/board/receipts/").status_code, 200)
            receipt_items = items_call.call_count
            receipt_gates = gates_call.call_count

        # Measured 17 items / 20 gate reads with 61 rows: every scan is one
        # query, so a per-row read reappearing would blow this ceiling.
        self.assertLessEqual(board_items, 22)
        self.assertLessEqual(board_gates, 24)
        self.assertLessEqual(receipt_items, 22)
        self.assertLessEqual(receipt_gates, 24)

    def test_board_render_makes_one_call_per_surface(self) -> None:
        """One render makes a fixed handful of API calls, never one per item or gate."""
        from autofactory.webdjango import views

        paths: list[str] = []
        real_call = views._call

        def counting(method, path, body=None, **kwargs):
            paths.append(path)
            return real_call(method, path, body, **kwargs)

        with mock.patch.object(views, "_call", side_effect=counting):
            self.assertEqual(self.client.get("/board/").status_code, 200)
        # status, awaiting items, active gates, discovery items, spend, lanes, graph.
        self.assertLessEqual(len(paths), 7, paths)
        self.assertEqual(len(set(paths)), len(paths), paths)

    def test_board_reads_chrome_from_the_published_snapshot(self) -> None:
        """Once the tick publishes it, the board chrome is a dict read."""
        from autofactory.webdjango import services

        services.configure(self.api)
        self.addCleanup(services.reset)
        self.api.refresh_board_snapshot()
        with (
            mock.patch.object(
                self.api, "get_status", side_effect=AssertionError("status rebuilt")
            ),
            mock.patch.object(
                self.api, "get_spend", side_effect=AssertionError("spend rebuilt")
            ),
        ):
            response = self.client.get("/board/")
        self.assertEqual(response.status_code, 200)

    def test_fleet_reservation_form_renders_one_checkbox_per_node(self) -> None:
        body = self.client.get("/board/fleet/").content.decode("utf-8")
        self.assertEqual(body.count('class="node-picks"'), 2)
        self.assertNotIn('<input name="node_ids"', body)
        section = body.split("Reserve Nodes (TTL Lease)", 1)[1].split(
            "Permanent Production Fence", 1
        )[0]
        self.assertEqual(section.count('<input type="checkbox" name="node_ids"'), 6)
        for node_id in ("node-30", "node-31", "node-32", "node-33", "node-34", "node-35"):
            self.assertIn(f'value="{node_id}"', section)
        self.assertIn("held by lease-t9: t9 seeded lease", section)

        posted = self.client.post(
            "/board/leases/create/",
            {
                "node_ids": ["node-34", "node-35"],
                "holder": "operator",
                "ttl_s": "3600",
                "reason": "checkbox reservation",
                "next": "/board/fleet/",
            },
        )
        self.assertEqual(posted.status_code, 302)
        reservations = [
            reservation
            for reservation in self.store.list_reservations()
            if set(reservation.node_ids) == {"node-34", "node-35"}
        ]
        self.assertEqual(len(reservations), 1)
        for lease_id in reservations[0].lease_ids:
            self.store.release_lease(lease_id, actor="test", reason="cleanup")
        self.store.release_reservation(
            reservations[0].id, actor="test", reason="cleanup"
        )

        refused = self.client.post(
            "/board/leases/create/",
            {
                "node_ids": "node-99",
                "holder": "operator",
                "ttl_s": "3600",
                "reason": "unknown node",
            },
        )
        self.assertEqual(refused.status_code, 400)
        self.assertIn("not one of the available choices", refused.content.decode("utf-8"))

    def test_fleet_fence_form_renders_one_checkbox_per_node(self) -> None:
        body = self.client.get("/board/fleet/").content.decode("utf-8")
        section = body.split("Permanent Production Fence", 1)[1].split(
            "Active Reservations", 1
        )[0]
        self.assertEqual(section.count('<input type="checkbox" name="node_ids"'), 6)
        self.assertIn("held by lease-t9: t9 seeded lease", section)

        posted = self.client.post(
            "/board/fences/create/",
            {
                "node_ids": ["node-35"],
                "workload": "production-serve",
                "reason": "checkbox fence",
                "next": "/board/fleet/",
            },
        )
        self.assertEqual(posted.status_code, 302)
        fences = [
            lease
            for lease in self.store.list_leases(include_released=False)
            if lease.permanent and lease.node_ids == ("node-35",)
        ]
        self.assertEqual(len(fences), 1)
        self.client.post(f"/board/fences/{fences[0].id}/unfence/", {})

        refused = self.client.post(
            "/board/fences/create/",
            {"node_ids": "node-99", "workload": "production-serve", "reason": "unknown"},
        )
        self.assertEqual(refused.status_code, 400)

    def test_fleet_page_schedules_gap_and_shows_table_and_audit(self) -> None:
        workload = {
            "kind": "sparkrun",
            "name": "prod-serve",
            "stop": "stop-serve",
            "gone_check": "pgrep -f serve || true",
            "start": "start-serve",
            "healthy_check": "curl -sf localhost:8000/health",
        }
        fence = self.store.create_lease(
            holder="operator",
            purpose="fence",
            node_ids=["node-33"],
            permanent=True,
            workload="production-serve",
            workload_spec=workload,
            reason="prod fence for gaps",
        )
        start = time.time() + 3600
        gap = self.store.create_gap(
            fence_lease_id=fence.id,
            start_at=start,
            end_at=start + 3600,
            reason="nightly maintenance",
            creator="operator",
        )
        body = self.client.get("/board/fleet/").content.decode("utf-8")
        self.assertIn("Gap schedule for fence", body)
        self.assertIn(f'value="{fence.id}"', body)
        self.assertIn("Booked Gaps", body)
        self.assertIn("nightly maintenance", body)
        self.assertIn("Gap Audit", body)
        self.assertIn(f"board/gaps/{gap.id}/cancel/", body)

        lease_section_end = body.rindex("Active Leases &amp; Fences")
        self.assertLess(
            lease_section_end, body.index("Scheduled Gaps"), "gap blocks follow the lease list"
        )
        try:
            cancelled = self.client.post(
                f"/board/gaps/{gap.id}/cancel/", {"reason": "storm", "next": "/board/fleet/"}
            )
            self.assertEqual(cancelled.status_code, 302)
            self.assertEqual(self.store.get_gap(gap.id).cancel_reason, "storm")

            posted = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "start": "2030-01-01T22:00",
                    "end": "2030-01-02T06:00",
                    "reason": "form gap",
                    "next": "/board/fleet/",
                },
            )
            self.assertEqual(posted.status_code, 302)
            self.assertIn("form gap", [g.reason for g in self.store.list_gaps()])

            refused = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "start": "2030-01-01T22:00",
                    "end": "2030-01-02T06:00",
                    "reason": "second live gap",
                    "next": "/board/fleet/",
                },
            )
            self.assertEqual(refused.status_code, 400, "one live gap per fence")
        finally:
            for row in self.store.list_gaps(fence_lease_id=fence.id, include_cancelled=False):
                self.store.cancel_gap(row.id, actor="test", reason="cleanup")
            self.client.post(f"/board/fences/{fence.id}/unfence/", {})

    def test_gates_page_lists_recently_auto_approved(self) -> None:
        from autofactory.health import stuck_gates

        item = self.store.create_item(
            kind="model",
            title="auto-approved card",
            stage="inclusion_assessment",
            status="queued",
        )
        now = time.time()
        before = stuck_gates(self.store, now=now)
        self.store.append_event(
            "item",
            item.id,
            "autonomy.auto_approved",
            actor="policy",
            payload={
                "gate_type": "asset_acquisition",
                "class": "model_download",
                "decision": "approved",
                "recommendation": "download",
                "from_stage": "inclusion_assessment",
                "to_stage": "asset_acquisition",
                "to_status": "queued",
            },
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        block = body.split('id="auto-approved-heading"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Model download", block)
        self.assertIn("Build or download", block)
        self.assertIn(f'href="/board/items/{item.id}/detail/"', block)
        self.assertIn("approved (download)", block)
        self.assertEqual(stuck_gates(self.store, now=now), before)

    def test_gates_page_says_none_today_without_auto_approvals(self) -> None:
        from autofactory.webdjango import views

        with mock.patch.object(views, "_recent_auto_approved", return_value=[]):
            body = self.client.get("/board/gates/").content.decode("utf-8")
        block = body.split('id="auto-approved-heading"', 1)[1].split("</section>", 1)[0]
        self.assertIn("none today", block)

    def _gap_fence(self, *, workload_spec: dict | None = None):
        return self.store.create_lease(
            holder="operator",
            purpose="fence",
            node_ids=["node-33"],
            permanent=True,
            workload="production-serve",
            workload_spec=(
                {
                    "kind": "sparkrun",
                    "name": "prod-serve",
                    "stop": "stop-serve",
                    "gone_check": "pgrep -f serve || true",
                    "start": "start-serve",
                    "healthy_check": "curl -sf localhost:8000/health",
                }
                if workload_spec is None
                else workload_spec
            ),
            reason="gap form test fence",
        )

    def _drop_gap_fence(self, fence) -> None:
        for row in self.store.list_gaps(fence_lease_id=fence.id, include_cancelled=False):
            self.store.cancel_gap(row.id, actor="test", reason="cleanup")
        self.client.post(f"/board/fences/{fence.id}/unfence/", {})

    def test_fence_edit_form_renders_and_saves_recorded_workload(self) -> None:
        fence = self._gap_fence()
        new_name = "@littlecedar/deepseek-v4.1-flash-knapcio-tp4-1m-sglang"
        try:
            page = self.client.get("/board/fleet/").content.decode("utf-8")
            self.assertIn(
                f'<form method="post" action="/board/fences/{fence.id}/edit/">', page
            )
            self.assertIn('value="start-serve"', page)
            self.assertIn('value="stop-serve"', page)
            self.assertIn('value="prod-serve"', page)

            refused = self.client.post(
                f"/board/fences/{fence.id}/edit/",
                {
                    "name": new_name,
                    "start_command": "",
                    "stop_command": "stop-serve",
                    "gone_check": "true",
                    "healthy_check": "true",
                    "reason": "empty start",
                    "next": "/board/fleet/",
                },
            )
            self.assertEqual(refused.status_code, 400)

            posted = self.client.post(
                f"/board/fences/{fence.id}/edit/",
                {
                    "name": new_name,
                    "start_command": f"sparkrun run {new_name} --cluster WOPR",
                    "stop_command": f"sparkrun stop {new_name} --cluster WOPR",
                    "gone_check": f"! sparkrun status | grep -qF -- {new_name}",
                    "healthy_check": f"sparkrun status | grep -qF -- {new_name}",
                    "reason": "correct the recorded workload",
                    "next": "/board/fleet/",
                },
            )
            self.assertEqual(posted.status_code, 302, posted.content[:400])
            saved = self.store.get_lease(fence.id)
            self.assertEqual(saved.workload_spec["name"], new_name)
            self.assertEqual(
                saved.workload_spec["healthy_check"],
                f"sparkrun status | grep -qF -- {new_name}",
            )
            self.assertEqual(saved.node_ids, fence.node_ids)
            self.assertEqual(saved.workload, fence.workload)
            page = self.client.get(posted["Location"]).content.decode("utf-8")
            self.assertIn(f'value="{new_name}"', page)
            self.assertIn("Fence workload saved", page)
            audit = self.store.list_fence_audit_log()[-1]
            self.assertEqual(audit.action.value, "edit")
            self.assertEqual(audit.detail["after"]["name"], new_name)
        finally:
            self._drop_gap_fence(fence)

    def _posted_gap(self, fence, reason: str):
        rows = [
            gap
            for gap in self.store.list_gaps(fence_lease_id=fence.id)
            if gap.reason == reason
        ]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_gap_form_one_window_converts_in_server_zone(self) -> None:
        fence = self._gap_fence()
        zone = ZoneInfo("America/Detroit")
        try:
            posted = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "once",
                    "start": "2030-01-01T18:00",
                    "end": "2030-01-01T19:00",
                    "reason": "picker window",
                    "action": "save",
                },
            )
            self.assertEqual(posted.status_code, 302, posted.content[:400])
            gap = self._posted_gap(fence, "picker window")
            self.assertEqual(
                gap.start_at, datetime(2030, 1, 1, 18, 0, tzinfo=zone).timestamp()
            )
            self.assertEqual(
                gap.end_at, datetime(2030, 1, 1, 19, 0, tzinfo=zone).timestamp()
            )
            self.assertEqual(gap.weekdays, ())
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_dst_boundary_resolves_in_server_zone(self) -> None:
        # 2030-03-10 02:30 does not exist in America/Detroit (spring forward);
        # zoneinfo fold=0 resolves it to 03:30 EDT, not to the wall clock.
        fence = self._gap_fence()
        zone = ZoneInfo("America/Detroit")
        try:
            posted = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "once",
                    "start": "2030-03-10T01:30",
                    "end": "2030-03-10T02:30",
                    "reason": "spring forward",
                    "action": "save",
                },
            )
            self.assertEqual(posted.status_code, 302, posted.content[:400])
            gap = self._posted_gap(fence, "spring forward")
            self.assertEqual(
                gap.start_at, datetime(2030, 3, 10, 1, 30, tzinfo=zone).timestamp()
            )
            self.assertEqual(
                gap.end_at, datetime(2030, 3, 10, 3, 30, tzinfo=zone).timestamp()
            )
            self.assertNotEqual(
                gap.end_at, datetime(2030, 3, 10, 2, 30, tzinfo=timezone.utc).timestamp()
            )
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_weekly_builds_recurrence_and_anchor(self) -> None:
        fence = self._gap_fence()
        zone = ZoneInfo("America/Detroit")
        first = date(2030, 1, 15)
        anchor_day = next(
            first + timedelta(days=offset)
            for offset in range(7)
            if (first + timedelta(days=offset)).weekday() in (0, 4)
        )
        try:
            posted = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "weekly",
                    "days": ["0", "4"],
                    "start_time": "02:00",
                    "end_time": "03:00",
                    "timezone": "America/Detroit",
                    "first_date": first.isoformat(),
                    "until": "2030-02-20",
                    "reason": "weekly gap",
                    "action": "save",
                },
            )
            self.assertEqual(posted.status_code, 302, posted.content[:400])
            gap = self._posted_gap(fence, "weekly gap")
            self.assertEqual(gap.weekdays, (0, 4))
            self.assertEqual(gap.recur_start, "02:00")
            self.assertEqual(gap.recur_end, "03:00")
            self.assertEqual(gap.timezone, "America/Detroit")
            self.assertEqual(
                gap.start_at,
                datetime(
                    anchor_day.year, anchor_day.month, anchor_day.day, 2, tzinfo=zone
                ).timestamp(),
            )
            self.assertEqual(
                gap.end_at,
                datetime(
                    anchor_day.year, anchor_day.month, anchor_day.day, 3, tzinfo=zone
                ).timestamp(),
            )
            self.assertEqual(
                gap.recur_until,
                datetime(2030, 2, 20, 23, 59, 59, tzinfo=zone).timestamp(),
            )
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_next_day_window_preview_and_duration(self) -> None:
        fence = self._gap_fence()
        data = {
            "fence_lease_id": fence.id,
            "mode": "weekly",
            "days": ["0"],
            "start_time": "23:00",
            "end_time": "01:00",
            "timezone": "America/Detroit",
            "first_date": "2030-01-14",
            "reason": "overnight",
        }
        try:
            preview = self.client.post(
                "/board/gaps/create/", {**data, "action": "preview"}
            )
            self.assertEqual(preview.status_code, 200)
            body = preview.content.decode("utf-8")
            self.assertIn(
                "Every Mon 23:00–01:00 (ends next day) America/Detroit, first on 14 Jan",
                body,
            )
            self.assertIn(
                f'id="gap-day-{fence.id}-0" name="days" value="0" checked', body
            )
            self.assertEqual(
                self.store.list_gaps(fence_lease_id=fence.id), [], "preview must not save"
            )
            saved = self.client.post("/board/gaps/create/", {**data, "action": "save"})
            self.assertEqual(saved.status_code, 302, saved.content[:400])
            gap = self._posted_gap(fence, "overnight")
            self.assertEqual(gap.end_at - gap.start_at, 7200)
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_preview_matches_submitted_values(self) -> None:
        fence = self._gap_fence()
        try:
            page = self.client.get("/board/fleet/").content.decode("utf-8")
            self.assertIn("Times are read in America/Detroit, the default zone.", page)
            self.assertIn("One window,", page)
            self.assertIn('class="gap-weekly"', page)
            preview = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "once",
                    "start": "2030-01-01T18:00",
                    "end": "2030-01-01T19:00",
                    "reason": "preview only",
                    "action": "preview",
                },
            )
            self.assertEqual(preview.status_code, 200)
            body = preview.content.decode("utf-8")
            self.assertIn(
                "One window, Tue 01 Jan 18:00–19:00 America/Detroit", body
            )
            self.assertIn('name="mode" value="once" checked', body)
            self.assertIn('<option value="America/Detroit" selected>', body)
            self.assertEqual(
                self.store.list_gaps(fence_lease_id=fence.id), [], "preview must not save"
            )
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_short_window_error_lands_on_end_field(self) -> None:
        fence = self._gap_fence()
        try:
            refused = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "once",
                    "start": "2030-01-01T18:00",
                    "end": "2030-01-01T18:04",
                    "reason": "too short",
                    "action": "save",
                },
            )
            self.assertEqual(refused.status_code, 400)
            body = refused.content.decode("utf-8")
            self.assertNotIn("status-err", body, "no global banner for a field error")
            end_at = body.index('id="gap-end-')
            error_at = body.index("Error: a window must be at least 5 minutes")
            reason_at = body.index('id="gap-reason-')
            self.assertLess(end_at, error_at)
            self.assertLess(error_at, reason_at)
            self.assertEqual(self.store.list_gaps(fence_lease_id=fence.id), [])
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_one_window_ignores_recurrence_fields(self) -> None:
        fence = self._gap_fence()
        try:
            posted = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "once",
                    "start": "2030-01-01T18:00",
                    "end": "2030-01-01T19:00",
                    "days": ["0"],
                    "start_time": "02:00",
                    "end_time": "03:00",
                    "timezone": "Europe/Berlin",
                    "reason": "stray recurrence",
                    "action": "save",
                },
            )
            self.assertEqual(posted.status_code, 302, posted.content[:400])
            gap = self._posted_gap(fence, "stray recurrence")
            self.assertEqual(gap.weekdays, ())
            self.assertEqual(gap.timezone, "")
        finally:
            self._drop_gap_fence(fence)

    def test_gap_form_renders_no_workload_refusal(self) -> None:
        fence = self._gap_fence(workload_spec={})
        try:
            refused = self.client.post(
                "/board/gaps/create/",
                {
                    "fence_lease_id": fence.id,
                    "mode": "once",
                    "start": "2030-01-01T18:00",
                    "end": "2030-01-01T19:00",
                    "reason": "no workload",
                    "action": "save",
                },
            )
            self.assertEqual(refused.status_code, 400)
            self.assertIn("no-workload", refused.content.decode("utf-8"))
        finally:
            self._drop_gap_fence(fence)

    def test_api_refuses_unknown_fence_node(self) -> None:
        response = self.api.handle(
            "POST",
            "/api/fences",
            {"node_ids": ["node-99"], "workload": "x", "reason": "unknown node"},
        )
        self.assertEqual(response.status, 404)
        self.assertIn("unknown fleet node", response.body["detail"])

    def test_item_detail_and_board_axe_forms_retire_keep_history_and_require_reason(self) -> None:
        item = self.store.create_item(
            kind="model",
            title="t9 axe ui item",
            item_id="item-axe-ui",
            stage="fit_assessment",
            status="queued",
            model_repo="org/t9-axe-ui",
        )
        self.store.create_stage_run(
            item_id=item.id, stage=item.stage, attempt=1, runner_kind="omp"
        )
        page = self.client.get(f"/board/items/{item.id}/detail/").content.decode("utf-8")
        self.assertIn('action="/board/items/item-axe-ui/action/"', page)
        self.assertIn('name="action" value="kill"', page)
        self.assertIn('name="reason"', page)
        self.assertIn("Axe (retire)", page)

        refused = self.client.post(
            f"/board/items/{item.id}/action/",
            {"action": "kill", "reason": "   ", "next": "/board/"},
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.store.get_item(item.id).stage.value, "fit_assessment")

        posted = self.client.post(
            f"/board/items/{item.id}/action/",
            {"action": "kill", "reason": "axe the UI card", "next": "/board/"},
        )
        self.assertEqual(posted.status_code, 302)
        self.assertEqual(posted["Location"], "/board/")
        stored = self.store.get_item(item.id)
        self.assertEqual((stored.stage.value, stored.status.value), ("retired", "retired"))
        self.assertEqual(len(self.store.list_stage_runs(item_id=item.id)), 1)

        board = self.client.get("/board/").content.decode("utf-8")
        self.assertIn('id="axe-dialog"', board)
        self.assertIn('id="axe-reason"', board)
        self.assertIn('value="kill"', board)

    def test_discovery_axe_card_posts_decline_and_records_refusal(self) -> None:
        item = self.store.create_item(
            kind="model",
            title="t9 axe discovery candidate",
            item_id="item-axe-disc-ui",
            track="discovery",
            stage="intake_new",
            status="queued",
            source="discovery",
            model_repo="org/t9-axe-disc-ui",
        )
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        start = page.index("t9 axe discovery candidate")
        card = page[page.rindex("<article", 0, start) : page.index("</article>", start)]
        self.assertIn('action="/board/items/item-axe-disc-ui/action/"', card)
        self.assertIn('value="kill"', card)
        self.assertIn('name="reason"', card)

        refused = self.client.post(
            f"/board/items/{item.id}/action/",
            {"action": "kill", "reason": "", "next": "/board/discovery/"},
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.store.get_item(item.id).stage.value, "intake_new")

        posted = self.client.post(
            f"/board/items/{item.id}/action/",
            {"action": "kill", "reason": "operator duplicate", "next": "/board/discovery/"},
        )
        self.assertEqual(posted.status_code, 302)
        self.assertEqual(posted["Location"], "/board/discovery/")
        self.assertEqual(self.store.get_item(item.id).stage.value, "retired")
        refusals = {row["key"]: row for row in self.store.list_discovery_refusals()}
        self.assertEqual(refusals["org/t9-axe-disc-ui"]["reason"], "operator_declined")

    def test_scheduled_page_shows_cards_and_controls(self) -> None:
        self.store.set_scheduled_task_enabled("deploy-check", enabled=True, actor="test")
        page = self.client.get("/board/scheduled/").content.decode("utf-8")
        self.assertIn("Deployed code matches origin/main", page)
        self.assertIn("hourly", page)
        self.assertIn("Run now", page)
        self.assertIn("Disable", page)
        self.assertIn("/board/scheduled/deploy-check/run/", page)
        self.assertIn("/board/scheduled/deploy-check/toggle/", page)

    def test_scheduled_page_renders_a_worded_outcome_and_the_deploy_alert(self) -> None:
        self.store.set_scheduled_task_enabled("deploy-check", enabled=True, actor="test")
        self.store.finish_scheduled_task(
            "deploy-check",
            outcome="behind",
            detail="deployed aaaaaaaaaaaa is not origin/main bbbbbbbbbbbb",
            next_run_at=time.time() + 3600,
            failures=0,
            duration_s=0.2,
        )
        marker = Path(self._td.name) / "deploy-pending.json"
        marker.write_text(
            json.dumps(
                {
                    "deployed_head": "a" * 40,
                    "main_head": "b" * 40,
                    "detected_at": "2026-12-08T00:00:00.000000Z",
                }
            ),
            encoding="utf-8",
        )
        try:
            page = self.client.get("/board/scheduled/").content.decode("utf-8")
        finally:
            marker.unlink(missing_ok=True)
        self.assertIn("Behind · deploy pending", page)
        self.assertIn("role=\"alert\"", page)
        self.assertIn("origin/main", page)
        self.assertIn("aaaaaaaaaaaa", page)
        self.assertIn("bbbbbbbbbbbb", page)

    def test_scheduled_run_and_toggle_post_through(self) -> None:
        self.store.set_scheduled_task_enabled("deploy-check", enabled=True, actor="test")
        ran = self.client.post(
            "/board/scheduled/deploy-check/run/", {"next": "/board/scheduled/"}
        )
        self.assertEqual(ran.status_code, 302)
        self.assertGreater(self.store.get_scheduled_task("deploy-check").next_run_at, 0.0)
        off = self.client.post(
            "/board/scheduled/deploy-check/toggle/", {"next": "/board/scheduled/"}
        )
        self.assertEqual(off.status_code, 302)
        self.assertFalse(self.store.get_scheduled_task("deploy-check").enabled)
        on = self.client.post(
            "/board/scheduled/deploy-check/toggle/", {"next": "/board/scheduled/"}
        )
        self.assertEqual(on.status_code, 302)
        self.assertTrue(self.store.get_scheduled_task("deploy-check").enabled)

    def test_board_shows_the_update_pending_badge(self) -> None:
        from django.template.loader import render_to_string

        pending = {
            "pending": True,
            "deployed": "a" * 40,
            "target": "b" * 40,
            "source": "revision",
            "checked_at": "2026-12-08T00:00:00Z",
            "reason": "",
        }
        html = render_to_string(
            "base.html",
            {
                "page": "board",
                "scheduler_paused": False,
                "update_pending": pending,
                "status": {"deploy": None},
            },
        )
        self.assertIn("update pending: aaaaaaaaaaaa → bbbbbbbbbbbb", html)
        self.assertIn("badge warn", html)

        control = render_to_string(
            "base.html",
            {
                "page": "board",
                "update_pending": dict(pending, pending=False),
                "status": {"deploy": None},
            },
        )
        self.assertIn("hidden", control)
        self.assertNotIn("update pending", control)

        error_html = render_to_string(
            "base.html",
            {
                "page": "board",
                "update_pending": None,
                "status": {"deploy": {"error": "deploy-pending.json: broken"}},
            },
        )
        self.assertIn("deploy fence error: deploy-pending.json: broken", error_html)
        self.assertIn("badge err", error_html)

    def test_board_badge_tracks_the_api_update_pending_state(self) -> None:
        root = Path(self._td.name)
        deployed, target = "a" * 40, "b" * 40
        state = root / "deploy-state.json"
        remote = root / "deploy-remote-main.json"
        marker = root / "deploy-pending.json"

        def cleanup() -> None:
            for path in (state, remote, marker):
                path.unlink(missing_ok=True)
            self.api.invalidate_board_snapshot()

        cleanup()
        self.addCleanup(cleanup)
        line = f"update pending: {deployed[:12]} → {target[:12]}"
        state.write_text(
            json.dumps({"deployed_head": deployed, "recorded_at": "2026-12-11T00:00:00Z"}),
            encoding="utf-8",
        )
        remote.write_text(
            json.dumps(
                {
                    "main_head": target,
                    "checked_at": "2026-12-11T00:00:00Z",
                    "deployed_head": deployed,
                    "pending": True,
                }
            ),
            encoding="utf-8",
        )
        marker.write_text(
            json.dumps(
                {
                    "deployed_head": deployed,
                    "main_head": target,
                    "detected_at": "2026-12-11T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )
        self.api.invalidate_board_snapshot()
        page = self.client.get("/board/").content.decode("utf-8")
        self.assertIn(line, page)
        self.assertTrue(self.api.get_status()["update_pending"]["pending"])

        # Deploy activation records the remote head and clears marker + cache.
        state.write_text(
            json.dumps({"deployed_head": target, "recorded_at": "2026-12-11T01:00:00Z"}),
            encoding="utf-8",
        )
        remote.unlink()
        marker.unlink()
        self.api.invalidate_board_snapshot()
        page = self.client.get("/board/").content.decode("utf-8")
        self.assertNotIn("update pending", page)
        self.assertFalse(self.api.get_status()["update_pending"]["pending"])

    def test_discovery_page_owns_the_candidates_and_run_control(self) -> None:
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        inbox = self.client.get("/board/gates/").content.decode("utf-8")

        # The whole feature lives on the Discovery page.
        self.assertIn("<h2>Discovery</h2>", page)
        self.assertIn("Discovered Candidates", page)
        self.assertIn('id="discovery-section-count"', page)
        self.assertRegex(page, r'<div id="discovery-cards"[^>]*data-live')
        self.assertIn('id="discovery-log"', page)
        self.assertIn("window.factoryEvents", page)
        self.assertIn('action="/board/discovery/run/"', page)
        self.assertIn("Run Discovery", page)
        # The candidates come first: the run control and the source configuration
        # sit below them, so a decision does not start below a form.
        self.assertLess(page.index("Discovered Candidates"), page.index("Sources to mine"))
        self.assertLess(
            page.index("Discovered Candidates"),
            page.index('action="/board/discovery/run/"'),
        )
        self.assertIn('name="next" value="/board/discovery/"', page)
        # The moved card keeps its accept/reject controls, source link and copy.
        title_at = page.index("t9 discovery candidate")
        start_at = page.rindex("<article", 0, title_at)
        card = page[start_at : page.index("</article>", start_at)]
        self.assertIn("card-kicker", card)
        self.assertIn('class="badge tone-awaiting status-indicator"', card)
        self.assertIn('href="https://example.com/t9"', card)
        self.assertIn("/board/items/item-disc/action/", card)
        self.assertIn('name="next" value="/board/discovery/"', card)
        self.assertIn('value="promote"', card)
        self.assertIn('value="cancel"', card)

        # The inbox keeps gates only: no candidate section, log, run form, or ids.
        self.assertIn("Waiting on you", inbox)
        self.assertIn("Being handled by the factory", inbox)
        self.assertIn('id="gate-gate-t9"', inbox)
        self.assertNotIn("Discovered Candidates", inbox)
        self.assertNotIn('id="discovery-cards"', inbox)
        self.assertNotIn('id="discovery-log"', inbox)
        self.assertNotIn('id="discovery-section-count"', inbox)
        self.assertNotIn('action="/board/discovery/run/"', inbox)
        # Discovery page carries no gate sections.
        self.assertNotIn('id="gates-list"', page)
        self.assertNotIn("Waiting on you", page)

        # The count pill rides the Discovery link; the inbox link carries gates only.
        self.assertIn(
            '<a class="menu-item active" aria-current="page" href="/board/discovery/">Discovery '
            '<span id="discovery-count"',
            page,
        )
        self.assertIn(
            '<a class="menu-item" href="/board/gates/">Approval Inbox '
            '<span id="gate-count"',
            page,
        )
        self.assertNotIn(
            '<span id="discovery-count"', page[page.index('href="/board/gates/"') : page.index('href="/board/discovery/"')]
        )

        # Accept/reject redirects land back on the Discovery page.
        throwaway = self.store.create_item(
            kind="model",
            title="t9 redirect candidate",
            item_id="item-disc-redirect",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/t9-redirect",
        )
        accept = self.client.post(
            f"/board/items/{throwaway.id}/action/",
            {"action": "promote", "next": "/board/discovery/"},
        )
        self.assertEqual(accept.status_code, 302)
        self.assertEqual(accept["Location"], "/board/discovery/")
        self.assertEqual(self.store.get_item(throwaway.id).stage.value, "fit_assessment")

        # The same action with `Accept: application/json` settles in place: the
        # card's script relies on this reply, not on the redirect above.
        json_target = self.store.create_item(
            kind="model",
            title="t9 json accept candidate",
            item_id="item-disc-json",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/t9-json",
        )
        json_accept = self.client.post(
            f"/board/items/{json_target.id}/action/",
            {"action": "promote"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(json_accept.status_code, 200)
        self.assertEqual(json_accept.json(), {"ok": True})
        self.assertEqual(self.store.get_item(json_target.id).stage.value, "fit_assessment")

        # A blank request is refused; a prompt returns to the Discovery page.
        blank = self.client.post("/board/discovery/run/", {"next": "/board/discovery/"})
        self.assertEqual(blank.status_code, 400)
        run = self.client.post(
            "/board/discovery/run/",
            {"context": "check https://huggingface.co/org/new-model", "next": "/board/discovery/"},
        )
        self.assertEqual(run.status_code, 302)
        self.assertEqual(run["Location"], "/board/discovery/")

    def test_discovery_controls_post_to_server_rendered_urls(self) -> None:
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        forms = re.findall(r"<form\b[^>]*>", page)

        actions = []
        for form in forms:
            with self.subTest(form=form):
                self.assertNotIn("[object", form)
                match = re.search(r'\baction="([^"]*)"', form)
                self.assertIsNotNone(match, form)
                actions.append(match.group(1))
                self.assertTrue(match.group(1).startswith("/"), form)
        # Every button on the page rides one of these forms; none of them may be
        # built from a DOM element (`form.action` with a control named "action").
        self.assertIn("/board/items/item-disc/action/", actions)
        self.assertIn("/board/discovery/run/", actions)
        self.assertIn("/board/discovery/sources/add/", actions)
        self.assertIn(
            'data-action="/board/items/item-disc/action/"', page
        )

        # A lead's remove control is the other form the page can grow; audit it too.
        self.client.post(
            "/board/discovery/sources/add/",
            {"kind": "url", "value": "https://huggingface.co/org/t9-audit"},
        )
        with_sources = self.client.get("/board/discovery/").content.decode("utf-8")
        remove_forms = re.findall(r'<form\b[^>]*action="([^"]*remove/)"', with_sources)
        self.assertEqual(len(remove_forms), 1)
        self.assertTrue(remove_forms[0].startswith("/board/discovery/sources/"))
        self.assertEqual(self.client.post(remove_forms[0], {}).status_code, 302)

        # The reject control posts the card's own item endpoint and retires it.
        reject_target = self.store.create_item(
            kind="model",
            title="t9 reject candidate",
            item_id="item-disc-reject",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/t9-reject",
        )
        card_page = self.client.get("/board/discovery/").content.decode("utf-8")
        title_at = card_page.index("t9 reject candidate")
        start_at = card_page.rindex("<article", 0, title_at)
        card = card_page[start_at : card_page.index("</article>", start_at)]
        self.assertIn(
            f'action="/board/items/{reject_target.id}/action/"', card
        )
        self.assertIn('name="action" value="cancel"', card.replace("\n", " "))
        reject = self.client.post(
            f"/board/items/{reject_target.id}/action/",
            {"action": "cancel", "next": "/board/discovery/"},
        )
        self.assertEqual(reject.status_code, 302)
        self.assertEqual(reject["Location"], "/board/discovery/")
        self.assertEqual(self.store.get_item(reject_target.id).stage.value, "retired")

    def test_board_refuses_a_url_stringified_from_a_dom_element(self) -> None:
        refused = self.client.post(
            "/board/discovery/[object RadioNodeList]", {"action": "cancel"}
        )
        self.assertEqual(refused.status_code, 400)
        payload = refused.json()
        self.assertEqual(payload["error"], "control_url_not_a_string")
        self.assertIn("[object RadioNodeList]", payload["detail"])
        self.assertIn('"cancel" button', payload["detail"])
        self.assertEqual(
            self.client.get("/board/discovery/[object RadioNodeList]").status_code,
            400,
        )

    def _discovery_card(self, page: str, title: str) -> str:
        title_at = page.index(title)
        start_at = page.rindex("<article", 0, title_at)
        return page[start_at : page.index("</article>", start_at)]

    def test_discovery_card_offers_one_review_request_alongside_accept_and_reject(self) -> None:
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        card = self._discovery_card(page, "t9 discovery candidate")
        # The decision form is untouched.
        self.assertIn('action="/board/items/item-disc/action/"', card)
        self.assertIn('name="action" value="promote"', card)
        self.assertIn('name="action" value="cancel"', card)
        # The review block rides the card's own server-rendered endpoint, with a
        # labelled, capped context box and one review button.
        self.assertIn('data-action="/board/items/item-disc/action/"', card)
        self.assertIn('name="action" value="review"', card)
        self.assertIn('for="review-context-item-disc"', card)
        self.assertIn('name="context"', card)
        self.assertIn('maxlength="2000"', card)
        self.assertIn('aria-describedby="review-help-item-disc"', card)
        self.assertIn("Agent review", card)

    def test_discovery_review_posts_capped_context_once_and_redirects(self) -> None:
        from autofactory.webdjango import views

        real_call = views._call
        posts: list[tuple[str, dict]] = []

        def fake_call(method, path, body=None, **kwargs):
            if method == "POST" and path == "/api/items/item-disc/review":
                posts.append((path, body or {}))
                return {"ok": True, "review_ready": True}
            return real_call(method, path, body, **kwargs)

        with mock.patch.object(views, "_call", side_effect=fake_call):
            response = self.client.post(
                "/board/items/item-disc/action/",
                {"action": "review", "context": "x" * 2500, "next": "/board/discovery/"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/board/discovery/?review_msg=requested")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1]["context"], "x" * 2000)
        flash = self.client.get(response["Location"]).content.decode("utf-8")
        self.assertIn("Review requested", flash)

    def test_discovery_review_refusal_rerenders_the_page_with_the_error(self) -> None:
        from autofactory.webdjango import views

        real_call = views._call

        def fake_call(method, path, body=None, **kwargs):
            if method == "POST" and path == "/api/items/item-disc/review":
                raise views.BoardAPIError(409, "a review is already running for this card")
            return real_call(method, path, body, **kwargs)

        with mock.patch.object(views, "_call", side_effect=fake_call):
            response = self.client.post(
                "/board/items/item-disc/action/",
                {"action": "review", "context": "check the license", "next": "/board/discovery/"},
            )
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertIn("a review is already running for this card", body)
        self.assertIn('role="alert"', body)
        # Still the Discovery page, with its live nav count.
        self.assertIn("<h2>Discovery</h2>", body)
        self.assertIn('id="discovery-count"', body)
        self.assertIn("Discovered Candidates", body)

    def test_discovery_review_states_render_with_text_not_colour(self) -> None:
        seeded = []
        try:
            reviews = {
                "item-disc-review-running": {
                    "state": "running",
                    "requested_by": "operator",
                    "requested_at": "2026-12-11T00:00:00Z",
                },
                "item-disc-review-done": {
                    "state": "reviewed",
                    "verdict": "accepted",
                    "reason": "the license claim checked out",
                },
                "item-disc-review-failed": {
                    "state": "failed",
                    "error": "the turn timed out",
                    "count": 3,
                },
            }
            for item_id, review in reviews.items():
                self.store.create_item(
                    kind="model",
                    title=item_id,
                    item_id=item_id,
                    track="discovery",
                    stage="intake_new",
                    status="queued",
                    model_repo=f"org/{item_id}",
                    spec={"review_request": review},
                )
                seeded.append(item_id)
            page = self.client.get("/board/discovery/").content.decode("utf-8")

            running = self._discovery_card(page, "item-disc-review-running")
            self.assertIn("Running", running)
            self.assertIn("requested by operator", running)
            self.assertIn("2026-12-11 00:00", running)
            self.assertIn('value="review" disabled', running)

            reviewed = self._discovery_card(page, "item-disc-review-done")
            self.assertIn("Accepted", reviewed)
            self.assertIn("the license claim checked out", reviewed)
            self.assertNotIn('value="review" disabled', reviewed)

            failed = self._discovery_card(page, "item-disc-review-failed")
            self.assertIn("Failed", failed)
            self.assertIn("the turn timed out", failed)
            self.assertIn("failed 3 times", failed)
            self.assertIn("decide this card manually", failed)
        finally:
            for item_id in seeded:
                self.store.delete_item(item_id)

    def test_discovery_review_button_is_disabled_when_the_daemon_has_no_runner(self) -> None:
        from autofactory.webdjango import views

        real_call = views._call

        def fake_call(method, path, body=None, **kwargs):
            payload = real_call(method, path, body, **kwargs)
            if method == "GET" and path == "/api/status":
                payload = {**payload, "review_ready": False}
            return payload

        with mock.patch.object(views, "_call", side_effect=fake_call):
            page = self.client.get("/board/discovery/").content.decode("utf-8")
        card = self._discovery_card(page, "t9 discovery candidate")
        self.assertIn('value="review" disabled', card)
        self.assertIn("the daemon reports no runner for reviews", card)
        self.assertIn(
            'aria-describedby="review-help-item-disc review-unavailable-item-disc"', card
        )

    def test_review_action_refuses_a_stringified_control_url(self) -> None:
        refused = self.client.post(
            "/board/items/[object RadioNodeList]/action/", {"action": "review"}
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json()["error"], "control_url_not_a_string")

    def test_discovery_cards_use_a_three_column_grid_that_wraps(self) -> None:
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        css = b"".join(
            self.client.get("/static/app.css", streaming=True).streaming_content
        ).decode("utf-8")

        def rule(selector: str) -> str:
            start = css.index(selector + " {")
            return css[start : css.index("}", start)]

        def media(condition: str) -> str:
            start = css.index("@media (" + condition)
            depth = 0
            for index in range(start, len(css)):
                if css[index] == "{":
                    depth += 1
                elif css[index] == "}":
                    depth -= 1
                    if depth == 0:
                        return css[start : index + 1]
            raise AssertionError(f"unterminated media block {condition!r}")

        # The page loads the stylesheet that carries the grid.
        self.assertIn("/static/app.css", page)
        # Three fixed tracks at desktop widths, with no pixel floor to cap them.
        self.assertIn(
            "#discovery-cards { grid-template-columns: repeat(3, minmax(0, 1fr)); align-items: start; }",
            css,
        )
        # Cards fill their track and long ids/paths wrap instead of widening it.
        self.assertIn(
            "#discovery-cards .card { min-width: 0; overflow-wrap: anywhere; }", css
        )
        # Two tracks below 1100px, one below 720px.
        self.assertIn(
            "#discovery-cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }",
            media("max-width: 1100px"),
        )
        self.assertIn(
            "#discovery-cards { grid-template-columns: minmax(0, 1fr); }",
            media("max-width: 720px"),
        )
        # The shared grid is untouched: the fleet page still collapses its tracks.
        self.assertIn("repeat(auto-fit", rule(".node-grid"))

        # Every card sits inside the grid container.
        container = page.index('<div id="discovery-cards"')
        first_card = page.index('class="card card-discovery', container)
        self.assertLess(first_card, page.index("</section>", container))

        # The layout change filters nothing: seven candidates render seven cards.
        seeded = []
        try:
            for index in range(6):
                item_id = f"item-disc-grid-{index}"
                self.store.create_item(
                    kind="model",
                    title=f"t9 grid candidate {index}",
                    item_id=item_id,
                    track="discovery",
                    stage="intake_new",
                    status="queued",
                    model_repo=f"org/t9-grid-{index}",
                )
                seeded.append(item_id)
            page = self.client.get("/board/discovery/").content.decode("utf-8")
            waiting = self.store.list_items(stage="intake_new")
            self.assertGreaterEqual(len(waiting), 7)
            self.assertEqual(page.count('class="card card-discovery'), len(waiting))
            for item_id in seeded:
                self.assertIn(item_id, page)
        finally:
            for item_id in seeded:
                self.store.delete_item(item_id)

    def test_discovery_sources_panel_adds_and_removes_leads(self) -> None:
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        self.assertIn("Sources to mine", page)
        self.assertIn('action="/board/discovery/sources/add/"', page)
        self.assertIn("No leads yet", page)

        add = self.client.post(
            "/board/discovery/sources/add/",
            {"kind": "url", "value": "https://huggingface.co/org/fresh-nvfp4"},
        )
        self.assertEqual(add.status_code, 302)
        self.assertEqual(add["Location"], "/board/discovery/?source_msg=added")
        page = self.client.get(add["Location"]).content.decode("utf-8")
        self.assertIn("https://huggingface.co/org/fresh-nvfp4", page)
        self.assertIn("the next sweep will mine it", page)

        sources = self.api.handle("GET", "/api/discovery/sources").body["sources"]
        self.assertEqual(len(sources), 1)
        remove = self.client.post(
            f"/board/discovery/sources/{sources[0]['id']}/remove/", {}
        )
        self.assertEqual(remove.status_code, 302)
        self.assertEqual(remove["Location"], "/board/discovery/?source_msg=removed")
        page = self.client.get(remove["Location"]).content.decode("utf-8")
        self.assertNotIn("https://huggingface.co/org/fresh-nvfp4", page)
        self.assertIn("Source removed.", page)

        # An invalid scheme and a duplicate surface inline, and keep the typed value.
        bad = self.client.post(
            "/board/discovery/sources/add/", {"kind": "url", "value": "ftp://example.com/x"}
        )
        self.assertEqual(bad.status_code, 400)
        body = bad.content.decode("utf-8")
        self.assertIn("absolute http(s)", body)
        self.assertIn('value="ftp://example.com/x"', body)

        self.client.post(
            "/board/discovery/sources/add/", {"kind": "query", "value": "qwen nvfp4"}
        )
        duplicate = self.client.post(
            "/board/discovery/sources/add/", {"kind": "query", "value": "QWEN   nvfp4"}
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("already listed", duplicate.content.decode("utf-8"))

        # A malformed file is warned about and never overwritten by an add.
        path = Path(self._td.name) / "discovery-sources.json"
        path.write_text("{not json", encoding="utf-8")
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        self.assertIn("malformed and was left unchanged", page)
        refused = self.client.post(
            "/board/discovery/sources/add/", {"kind": "query", "value": "anything"}
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")

    def test_discovery_cards_name_the_shipped_or_retired_recipe(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 dedupe shipped",
            item_id="item-disc-dedupe-shipped",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/shipped",
            spec={
                "existing_recipe": "recipes/qwen4/shipped.yaml",
                "why_not_duplicate": "NVFP4 quantization; the shipped arm is BF16.",
            },
        )
        self.store.create_item(
            kind="model",
            title="t9 dedupe retired",
            item_id="item-disc-dedupe-retired",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/retired",
            spec={"previously_retired": "attic/old/retired.yaml"},
        )
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        self.assertIn("Already ships", page)
        self.assertIn("recipes/qwen4/shipped.yaml", page)
        self.assertIn(
            "why not a duplicate: NVFP4 quantization; the shipped arm is BF16.", page
        )
        self.assertIn("Previously retired", page)
        self.assertIn("attic/old/retired.yaml", page)

    def test_receipts_and_pull_requests_split_their_sections(self) -> None:
        receipts = self.client.get("/board/receipts/").content.decode("utf-8")
        prs = self.client.get("/board/pull-requests/").content.decode("utf-8")

        # Receipts page: cards and their summary only.
        self.assertIn("<h2>Receipts</h2>", receipts)
        self.assertIn("receipts (", receipts)
        self.assertIn("badge ok", receipts)
        self.assertIn("badge err", receipts)
        self.assertIn('id="receipts-list"', receipts)
        self.assertNotIn('id="prs-list"', receipts)
        self.assertNotIn("Promote t9 merged arm", receipts)
        self.assertNotIn("Branches without a pull request", receipts)
        self.assertNotIn('id="pr-refresh-status"', receipts)

        # Pull Requests page: rows, merge controls, refresh, branches.
        self.assertIn("<h2>Pull Requests</h2>", prs)
        self.assertIn('id="prs-list"', prs)
        self.assertIn('id="pr-refresh-status"', prs)
        self.assertIn("Not checked yet", prs)
        self.assertIn("Promote t9 merged arm", prs)
        self.assertIn('href="https://github.com/example/repo/pull/4"', prs)
        self.assertIn("#4", prs)
        self.assertIn("MERGED", prs)
        self.assertIn("2026-12-05 12:00", prs)
        self.assertIn("Branches without a pull request", prs)
        self.assertIn("autofactory/item-pr-pending", prs)
        self.assertIn(
            "No pull request. This branch is not merged; it needs a PR or the item must be retired.",
            prs,
        )
        self.assertNotIn("waiting on automation", prs)
        # No manual PR button: the delivery turn creates PRs, not this page.
        self.assertNotIn("Open PR", prs)
        self.assertNotIn("compare/main", prs)
        # A bundle that changed no files is not PR material.
        self.assertNotIn("autofactory/item-pr-zero-diff", prs)
        self.assertIn("1 branch changed no files", prs)
        merged_card = prs[
            prs.index("Promote t9 merged arm") - 200 : prs.index("Promote t9 merged arm") + 900
        ]
        self.assertNotIn("Open PR", merged_card)
        prs_list = prs[prs.index('id="prs-list"') : prs.index('id="branches-list"')]
        branches_list = prs[prs.index('id="branches-list"') :]
        self.assertNotIn("autofactory/item-pr-pending", prs_list)
        self.assertNotIn("card-branch", prs_list)
        self.assertIn("autofactory/item-pr-pending", branches_list)
        for banned in ("branch only", "state not cached", "STATE NOT CACHED", "BRANCH ONLY"):
            self.assertNotIn(banned.lower(), prs.lower())
        # The PR page does not carry the receipt cards.
        self.assertNotIn('id="receipts-list"', prs)
        self.assertNotIn("rcpt-t9", prs)
        self.assertNotIn("<h2>Receipts</h2>", prs)

        # Each page marks its own link active and no other.
        self.assertIn(
            '<a class="menu-item active" aria-current="page" href="/board/receipts/">Receipts</a>',
            receipts,
        )
        self.assertIn('<a class="menu-item" href="/board/pull-requests/">Pull Requests</a>', receipts)
        self.assertIn(
            '<a class="menu-item active" aria-current="page" href="/board/pull-requests/">Pull Requests</a>',
            prs,
        )
        self.assertIn('<a class="menu-item" href="/board/receipts/">Receipts</a>', prs)

    def test_receipts_hide_drained_items_by_default(self) -> None:
        page = self.client.get("/board/receipts/").content.decode("utf-8")
        # Dismissed and retired items' receipts are out of the default page.
        self.assertNotIn("rcpt-drained-a", page)
        self.assertNotIn("rcpt-drained-b", page)
        self.assertNotIn("rcpt-retired", page)
        self.assertNotIn("t9-drained-a", page)
        self.assertIn("3 drained receipts hidden", page)
        self.assertIn('href="?include_drained=1"', page)
        # An active item's receipt is always there.
        self.assertIn("rcpt-t9", page)
        self.assertIn("rcpt-t9-failed", page)

        shown = self.client.get("/board/receipts/?include_drained=1").content.decode("utf-8")
        self.assertIn("rcpt-drained-a", shown)
        self.assertIn("rcpt-drained-b", shown)
        self.assertIn("rcpt-retired", shown)
        self.assertIn("3 drained receipts shown", shown)
        self.assertIn('<a href="?">Hide drained</a>', shown)
        self.assertIn("rcpt-t9-failed", shown)

    def test_receipts_page_skips_drained_trees(self) -> None:
        """The data path never builds or reads a drained receipt's tree."""
        from autofactory.webdjango import views as board_views

        reads: list[str] = []
        real_open = open
        real_scandir = os.scandir

        def logging_open(file, *args, **kwargs):
            reads.append(str(file))
            return real_open(file, *args, **kwargs)

        def logging_scandir(path="."):
            reads.append(str(path))
            return real_scandir(path)

        with (
            mock.patch.object(
                board_views.cards, "receipt_card", wraps=board_views.cards.receipt_card
            ) as build,
            mock.patch("builtins.open", logging_open),
            mock.patch("os.scandir", logging_scandir),
        ):
            self.client.get("/board/receipts/")

        built = [str(call.args[0].get("id")) for call in build.call_args_list]
        self.assertNotIn("rcpt-drained-a", built)
        self.assertNotIn("rcpt-drained-b", built)
        self.assertNotIn("rcpt-retired", built)
        self.assertIn("rcpt-t9", built)
        self.assertFalse(
            [path for path in reads if "t9-drained" in path or "t9-retired" in path]
        )

    def test_receipts_no_hidden_line_without_drained_receipts(self) -> None:
        """A store with nothing drained renders no hidden line at all."""
        with tempfile.TemporaryDirectory() as td:
            store = FactoryDB(Path(td) / "factory.db")
            store.initialize()
            store.create_item(
                kind="model",
                title="t9 live item",
                item_id="item-live-only",
                stage="fit_assessment",
                status="queued",
            )
            store.create_receipt(
                item_id="item-live-only",
                recipe_path="recipes/t9/live.yml",
                hosts=["node-31"],
                boot_verdict="pass",
                receipt_dir=".scratch/t9-live",
                receipt_id="rcpt-live-only",
                measured=True,
            )
            server = FactoryTestServer(FactoryAPI(store)).start(background=True)
            old = os.environ.get("AUTOFACTORY_BOARD_API_URL")
            os.environ["AUTOFACTORY_BOARD_API_URL"] = server.base_url
            try:
                page = self.client.get("/board/receipts/").content.decode("utf-8")
            finally:
                if old is None:
                    os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
                else:
                    os.environ["AUTOFACTORY_BOARD_API_URL"] = old
                server.stop()
                store.close()
        self.assertIn("rcpt-live-only", page)
        self.assertNotIn("drained receipt", page)
        self.assertNotIn("0 drained", page)
        self.assertNotIn("Include drained", page)

    def test_receipt_card_renders_timeout_summary_from_terminal_throughput(self) -> None:
        from autofactory.webdjango import cards

        card = cards.receipt_card(
            {
                "id": "rcpt-timeout-ui",
                "item_id": "item-1",
                "recipe_path": "recipes/qwen4/arm.yaml",
                "hosts": ["node-31"],
                "measured": False,
                "boot_verdict": "healthy",
                "oom_verdict": "clean",
                "throughput": {
                    "ok": False,
                    "timed_out": True,
                    "terminal": True,
                    "transport_error": "ssh command timed out after 4800.0s",
                    "remote_cleanup_state": "alive",
                    "detail": "benchmark timeout; remote cleanup alive",
                },
            }
        )
        timeout = [row for row in card["summary"] if row["label"] == "Timeout"]
        self.assertEqual(len(timeout), 1)
        self.assertIn("remote cleanup alive", timeout[0]["text"])
        self.assertIn("timed out", timeout[0]["text"])

    def test_no_board_page_uses_retired_pr_wording(self) -> None:
        pages = (
            "/board/",
            "/board/gates/",
            "/board/fleet/",
            "/board/shipped/",
            "/board/receipts/",
            "/board/pull-requests/",
            "/board/discovery/",
            "/board/activity/",
            "/board/support/",
        )
        for path in pages:
            with self.subTest(path=path):
                body = self.client.get(path).content.decode("utf-8").lower()
                for banned in ("branch only", "state not cached"):
                    self.assertNotIn(banned, body)

    def test_gated_advance_of_a_support_failure_points_at_the_owner_card(self) -> None:
        from autofactory import gates as gates_mod

        item = self.store.create_item(
            kind="model",
            title="checkpoint retention audit",
            item_id="item-gated-advance",
            track="support",
            stage="researching",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, item, "failure_triage", "truncated finish payload"
        )
        # The support item's own failure self-repairs: no owner card, no block.
        self.assertEqual(gate.status.value, "approved")
        self.assertEqual(gate.details.get("outcome"), "self_repair")
        self.assertIsNone(gates_mod.support_item_for_gate(self.store, gate))
        payload = {"action": "advance", "reason": "web-ui:advance"}

        response = self.client.post(
            "/board/items/item-gated-advance/action/",
            payload,
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])

    def test_unblocked_advance_still_moves_the_item(self) -> None:
        self.store.create_item(
            kind="model",
            title="plain support advance",
            item_id="item-advance-plain",
            track="support",
            stage="researching",
            status="queued",
        )
        response = self.client.post(
            "/board/items/item-advance-plain/action/",
            {"action": "advance", "reason": "web-ui:advance"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        moved = self.store.get_item("item-advance-plain")
        self.assertEqual((moved.stage.value, moved.status.value), ("authoring", "queued"))

    def test_edgeless_item_gets_a_default_path_and_renders(self) -> None:
        self.store.create_item(
            kind="model",
            title="fresh edgeless task",
            item_id="item-edgeless-default",
            track="support",
            stage="backlog",
            status="queued",
        )
        graph = self.client.get("/board/graph/").json()
        self.assertIn("item-edgeless-default", {node["id"] for node in graph["nodes"]})
        edges = {(edge["blocker_id"], edge["blocked_id"]) for edge in graph["edges"]}
        self.assertIn(("source:operator", "item-edgeless-default"), edges)
        self.assertIn(("item-edgeless-default", "drain:shipped"), edges)
        unreachable = graph.get("unreachable") or []
        self.assertNotIn(
            "item-edgeless-default", {row.get("item_id") for row in unreachable}
        )
        self.assertEqual(unreachable, [])
        page = self.client.get("/board/").content.decode("utf-8")
        self.assertIn('id="placement-warning"', page)
        self.assertNotIn("Needs placement", page)

    def test_refused_action_reports_a_reason_never_a_silent_no_op(self) -> None:
        self.store.create_item(
            kind="model",
            title="production advance",
            item_id="item-advance-production",
            track="production",
            stage="fit_assessment",
            status="queued",
        )
        response = self.client.post(
            "/board/items/item-advance-production/action/",
            {"action": "advance", "reason": "web-ui:advance"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 400)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertNotIn("block", body)
        self.assertIn("support-only", body["detail"])

    def test_refresh_endpoint_reports_live_state_and_failures(self) -> None:
        from unittest import mock

        view = {
            "number": 4,
            "state": "OPEN",
            "title": "Promote t9 merged arm",
            "mergedAt": "",
            "closedAt": "",
        }
        urls = {
            item.pr_url
            for item in self.store.list_items()
            if item.pr_url and item.kind.value != "merge_pr"
        }
        from autofactory import api as factory_api

        factory_api._PR_VIEW_CACHE.clear()
        with mock.patch("autofactory.api._gh_pr_view", return_value=view) as gh:
            data = self.client.get("/board/receipts/refresh/").json()
        self.assertTrue(data.get("checked_at"))
        self.assertEqual(len(data["rows"]), len(urls))
        row = data["rows"][0]
        self.assertEqual((row["number"], row["state"], row["error"]), (4, "OPEN", ""))
        self.assertEqual(gh.call_count, len(urls))

        factory_api._PR_VIEW_CACHE.clear()
        with mock.patch("autofactory.api._gh_pr_view", side_effect=RuntimeError("gh auth expired")):
            failed = self.client.get("/board/receipts/refresh/").json()
        self.assertEqual(failed["rows"][0]["error"], "gh auth expired")

    def test_api_prs_exposes_cached_state_and_branch_without_pr(self) -> None:
        rows = {
            row["item_id"]: row
            for row in self.api.handle("GET", "/api/prs").body["prs"]
        }
        merged = rows["item-pr-merged"]
        self.assertTrue(merged["has_pr"])
        self.assertEqual(merged["pr_number"], 4)
        self.assertEqual(merged["pr_title"], "Promote t9 merged arm")
        self.assertEqual(merged["pr_state"], "MERGED")
        self.assertEqual(merged["merged_at"], "2026-12-05T12:00:00Z")
        self.assertEqual(merged["changed_files"], 0)
        self.assertEqual(merged["no_pr_reason"], "")
        pending = rows["item-pr-pending"]
        self.assertFalse(pending["has_pr"])
        self.assertEqual(
            (pending["pr_url"], pending["pr_state"], pending["merged_at"]), ("", "", "")
        )
        self.assertEqual(pending["changed_files"], 1)
        self.assertEqual(
            pending["no_pr_reason"],
            "No pull request. This branch is not merged; it needs a PR or the item must be retired.",
        )
        zero = rows["item-pr-zero-diff"]
        self.assertEqual(zero["changed_files"], 0)
        self.assertEqual(
            zero["no_pr_reason"], "no repository change; the receipt is the evidence"
        )

    def test_shipped_page_prefers_cached_merge_time(self) -> None:
        body = self.client.get("/board/shipped/").content.decode("utf-8")
        self.assertIn("t9mergedPR", body)
        self.assertIn("2026-12-05 12:00", body)
        self.assertIn("(PR merge)", body)

    def test_reject_states_whether_the_item_is_retired(self) -> None:
        body = self.client.get("/board/gates/").content.decode("utf-8")
        # Only the gate that is its item's last blocker carries the confirm.
        self.assertEqual(
            body.count("Rejecting this gate retires the item for good. Continue?"), 1
        )
        self.assertIn(
            "reject closes this gate and retires the item — it leaves the factory for good.",
            body,
        )
        self.assertIn("reject closes this gate only; the item stays live", body)

    def test_gate_cards_name_the_model_and_link_the_card(self) -> None:
        body = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn("org/t9-seed", body)
        self.assertIn('href="https://huggingface.co/org/t9-seed"', body)
        self.assertIn(">Model card</a>", body)
        self.assertIn('target="_blank"', body)
        self.assertIn('rel="noopener noreferrer"', body)
        self.assertIn("Download authorization", body)
        self.assertIn("http-403", body)
        self.assertIn("t9 repo-less gate item", body)
        self.assertNotIn('href="https://huggingface.co/"', body)

    def test_spend_band_and_budget_page_render_plain_values(self) -> None:
        (Path(self._td.name) / "budget.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "window": "weekly",
                    "total_usd": 50.0,
                    "node_hour_usd": 0.0,
                }
            ),
            encoding="utf-8",
        )
        page = self.client.get("/board/budget/").content.decode("utf-8")
        self.assertIn('id="spend-band"', page)
        self.assertIn("spend-graph", page)
        self.assertIn("$50.00 budget", page)
        band = page[page.index('id="spend-band"') :]
        band = band[: band.index("</div>")]
        self.assertIn("$", band)
        self.assertIn("%", band)
        self.assertIn("within budget", band)
        self.assertIn("data-live", band)
        self.assertIn("<svg", band)
        self.assertNotIn('{"version"', band)
        form = page[page.index('id="budget-form-heading"') :]
        self.assertIn('name="budget.total_usd"', form)
        self.assertIn('name="budget.pause_classes"', form)
        self.assertIn("Decision classes", page)
        gates = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn('id="spend-band"', gates)
        activity = self.client.get("/board/activity/").content.decode("utf-8")
        self.assertIn('id="spend-band"', activity)
        self.assertIn("this week", activity)
        self.assertIn("%", activity)
        self.assertIn("within budget", activity)
        self.assertIn("<svg", activity)
        self.assertIn("data-live", activity)
        self.assertIn("$50.00 budget", activity)

        # The same page carries the over-tier words, never colour alone.
        pause = self.client.post(
            "/board/budget/update/",
            {
                "budget.window": "weekly",
                "budget.total_usd": "50",
                "budget.thresholds.warn_pct": "80",
                "budget.thresholds.pause_pct": "0",
                "budget.thresholds.stop_pct": "120",
                "budget.node_hour_usd": "0",
                "budget.pause_classes": "model_download",
                "limit_scope": [],
                "limit_usd": [],
            },
        )
        self.assertEqual(pause.status_code, 303)
        saved = json.loads((Path(self._td.name) / "budget.json").read_text())
        self.assertEqual(saved["total_usd"], 50.0)
        self.assertEqual(saved["thresholds"]["pause_pct"], 0.0)
        self.assertEqual(saved["pause_classes"], ["model_download"])
        over = self.client.get("/board/budget/").content.decode("utf-8")
        self.assertIn("over budget — spend approvals paused", over)

    def test_budget_page_shows_the_budget_owned_watch_task_timeout(self) -> None:
        self.store.ensure_scheduled_task(
            "watch", "Headless board watch", interval_s=300, timeout_s=960
        )
        (Path(self._td.name) / "budget.json").write_text(
            json.dumps({"version": 1, "node_hour_usd": 3.0}), encoding="utf-8"
        )
        page = self.client.get("/board/budget/").content.decode("utf-8")
        self.assertIn("Per task", page)
        form = page[page.index("Per task") :]
        self.assertIn("Headless board watch — task timeout (s)", form)
        self.assertIn('name="budget.watch.task_timeout_s"', form)
        self.assertIn("Cost equivalent", form)
        self.assertIn("node_hour_usd 3", form)
        saved = self.client.post(
            "/board/budget/update/",
            {
                "budget.window": "",
                "budget.total_usd": "",
                "budget.node_hour_usd": "3",
                "budget.pause_classes": "",
                "budget.watch.task_timeout_s": "1200",
                "limit_scope": [],
                "limit_usd": [],
            },
        )
        self.assertEqual(saved.status_code, 303)
        document = json.loads((Path(self._td.name) / "budget.json").read_text())
        self.assertEqual(document["levels"]["watch"]["task_timeout_s"], 1200)

    def test_budget_page_renders_the_spend_history_selector_and_series(self) -> None:
        page = self.client.get("/board/budget/?range=month").content.decode("utf-8")
        self.assertIn("Spend over time", page)
        self.assertIn('class="spend-ranges"', page)
        for range_name in ("hour", "day", "week", "month", "quarter", "year"):
            self.assertIn(f'href="?range={range_name}"', page)
        self.assertIn('aria-current="page"', page)
        self.assertIn("month buckets", page)
        # Either this database has spend (bars) or the range is empty, never a blank graph.
        self.assertTrue(
            "No spend in this range." in page or 'class="spend-bar"' in page
        )
        # The header projection band is unchanged: the page graph is the history.
        self.assertIn('id="spend-band"', page)

        body = self.api.handle("GET", "/api/spend/history?range=quarter").body
        self.assertEqual(body["bucket"], "quarter")
        self.assertEqual(len(body["points"]), 8)
        default = self.api.handle("GET", "/api/spend/history").body
        self.assertEqual(default["range"], "day")
        self.assertEqual(len(default["points"]), 30)

    def test_spend_band_unconfigured_with_spend_draws_spend_only(self) -> None:
        from django.template.loader import render_to_string
        from autofactory import spend
        from autofactory.webdjango.views import SPEND_STATUS_WORDS

        db = FactoryDB(":memory:")
        db.initialize()
        self.addCleanup(db.close)
        item = db.create_item(
            kind="model", title="band", stage="fit_assessment", status="queued"
        )
        run = db.create_stage_run(
            item_id=item.id,
            stage="fit_assessment",
            attempt=1,
            runner_kind="omp",
            status="running",
        )
        db.finish_stage_run(run.id, status="succeeded", cost_usd=1.25, actor="test")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = spend.SpendBudgetStore(Path(tmp.name) / spend.SPEND_BUDGET_FILE_NAME)
        report = spend.spend_report(db, store)
        self.assertFalse(report["configured"])
        self.assertGreater(report["spent_usd"], 0)
        html = render_to_string(
            "_spend_band.html",
            {
                "spend_band": report,
                "spend_status_word": SPEND_STATUS_WORDS[report["status"]],
            },
        )
        self.assertIn('data-live="spend-band"', html)
        self.assertIn("viewBox", html)
        self.assertIn('class="spend-line"', html)
        self.assertIn("$1.25 spent", html)
        self.assertIn("$1.25 this", html)
        self.assertIn("no budget", html)
        self.assertNotIn('class="spend-budget-line"', html)
        self.assertNotIn('class="spend-projection-line"', html)

    def test_spend_band_configured_draws_the_budget_line(self) -> None:
        from django.template.loader import render_to_string
        from autofactory import spend
        from autofactory.webdjango.views import SPEND_STATUS_WORDS

        db = FactoryDB(":memory:")
        db.initialize()
        self.addCleanup(db.close)
        item = db.create_item(
            kind="model", title="band", stage="fit_assessment", status="queued"
        )
        run = db.create_stage_run(
            item_id=item.id,
            stage="fit_assessment",
            attempt=1,
            runner_kind="omp",
            status="running",
        )
        db.finish_stage_run(run.id, status="succeeded", cost_usd=1.25, actor="test")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = spend.SpendBudgetStore(Path(tmp.name) / spend.SPEND_BUDGET_FILE_NAME)
        store.update({"total_usd": 50.0}, actor="test")
        report = spend.spend_report(db, store)
        self.assertTrue(report["configured"])
        html = render_to_string(
            "_spend_band.html",
            {
                "spend_band": report,
                "spend_status_word": SPEND_STATUS_WORDS[report["status"]],
            },
        )
        self.assertIn('class="spend-line"', html)
        self.assertIn('class="spend-budget-line"', html)
        self.assertIn('d="M0,', html)
        self.assertIn("$50.00 budget", html)

    def _nav_html(self, path: str) -> str:
        body = self.client.get(path).content.decode("utf-8")
        nav = re.search(r'<nav class="tabs"[^>]*>(.*?)</nav>', body, re.S)
        self.assertIsNotNone(nav, f"no nav on {path}")
        return nav.group(1)

    def test_nav_places_every_registered_page_exactly_once(self) -> None:
        from django.urls import get_resolver, reverse

        # Derive the reader-facing roster from the URLconf, not the menu markup:
        # every page view is named board or *_page.
        page_routes = []
        for pattern in get_resolver().url_patterns:
            callback = getattr(pattern, "callback", None)
            name = getattr(callback, "__name__", "")
            if name == "board" or name.endswith("_page"):
                page_routes.append(pattern.name)
        self.assertGreaterEqual(len(page_routes), 12, page_routes)
        self.assertIn("board", page_routes)

        nav = self._nav_html("/board/gates/")
        for name in page_routes:
            href = reverse(name)
            self.assertEqual(
                nav.count(f'href="{href}"'),
                1,
                f"{name} ({href}) must appear in exactly one menu",
            )

    def test_nav_marks_the_current_page_in_summary_and_list(self) -> None:
        for path, label in (
            ("/board/gates/", "Approval Inbox"),
            ("/board/budget/", "Budget"),
            ("/board/spend/daily/", "Daily report"),
        ):
            nav = self._nav_html(path)
            active_tags = re.findall(r"<a\b[^>]*aria-current=\"page\"[^>]*>", nav)
            self.assertEqual(len(active_tags), 1, (path, active_tags))
            self.assertIn("active", active_tags[0])
            self.assertIn(
                f'href="{path}"', active_tags[0], (path, active_tags[0])
            )
            summaries = re.findall(r"<summary[^>]*>(.*?)</summary>", nav, re.S)
            self.assertTrue(
                any(label in summary for summary in summaries), (path, summaries)
            )
            self.assertTrue(
                any(
                    "active" in tag
                    for tag in re.findall(r"<summary[^>]*>", nav)
                ),
                (path, nav),
            )

    def test_nav_has_no_scripts(self) -> None:
        self.assertNotIn("<script", self._nav_html("/board/").lower())

    def test_dropdown_menu_is_styled(self) -> None:
        nav = self._nav_html("/board/gates/")
        self.assertEqual(len(re.findall(r"<a\b", nav)), 16, nav)

        css = b"".join(
            self.client.get("/static/app.css", streaming=True).streaming_content
        ).decode("utf-8")
        tab_rules = re.findall(r"\.tab[^{]*\{([^}]*)\}", css)
        self.assertTrue(any("text-decoration: none" in rule for rule in tab_rules), css)
        for rule in tab_rules:
            self.assertNotIn("underline", rule)
        self.assertRegex(css, r"\.tab\.active\s*\{[^}]*box-shadow:")
        self.assertRegex(css, r"\.menu-item\.active\s*\{[^}]*box-shadow:")
        self.assertRegex(css, r"\.menu-list\s*\{[^}]*position:")

    def _drop_money_runs(self) -> None:
        # The page-wide spend band sums every run; this test's seeded spend must
        # not leak into it once the class-shared store outlives this method.
        conn = sqlite3.connect(str(self.factory_path))
        try:
            conn.execute(
                "DELETE FROM stage_runs WHERE item_id IN ('item-money-within', 'item-money-over')"
            )
            conn.commit()
        finally:
            conn.close()

    def test_money_budget_bar_renders_exact_numbers_and_names_an_overage(self) -> None:
        from autofactory import estimates

        self.addCleanup(self._drop_money_runs)

        for item_id, title, cost in (
            ("item-money-within", "money within arm", 0.25),
            ("item-money-over", "money over arm", 999.0),
        ):
            self.store.create_item(
                kind="model",
                title=title,
                item_id=item_id,
                stage="pre_production",
                status="queued",
                track="production",
            )
            run = self.store.create_stage_run(
                item_id=item_id,
                stage="pre_production",
                attempt=1,
                runner_kind="omp",
            )
            self.store.finish_stage_run(run.id, status="succeeded", cost_usd=cost)
        allowed = estimates.budget_usd(self.store.get_item("item-money-within"))
        self.assertGreater(allowed, 0.25)
        within = self.client.get("/board/items/item-money-within/detail/").content.decode("utf-8")
        self.assertIn(f"Money used: $0.25 of ${allowed:.2f}", within)
        self.assertIn(f"${allowed - 0.25:.2f} left", within)
        self.assertIn("Within budget", within)

        over_allowed = estimates.budget_usd(self.store.get_item("item-money-over"))
        over = self.client.get("/board/items/item-money-over/detail/").content.decode("utf-8")
        self.assertIn(f"Money used: $999.00 of ${over_allowed:.2f}", over)
        self.assertIn("Over budget", over)
        self.assertIn(f"over by ${999.00 - over_allowed:.2f}", over)

        # The approval card renders the same bar from the gate payload.
        self.store.open_gate(
            "item-money-within",
            "ship_or_retire",
            "money fit gate",
            gate_id="gate-money-fit",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship?",
            },
        )
        self.store.open_gate(
            "item-money-within",
            "license_unlock",
            "money license gate",
            gate_id="gate-money-licence",
            actor="operator",
            details={"question": "accept?"},
        )
        inbox = self.client.get("/board/gates/").content.decode("utf-8")
        start = inbox.index("<article", inbox.index('id="gate-gate-money-fit"'))
        article = inbox[start : inbox.index("</article>", start)]
        self.assertIn(f"Money used: $0.25 of ${allowed:.2f}", article)
        self.assertIn("Within budget", article)

    def test_item_budget_default_round_trips_through_the_budget_page(self) -> None:
        payload = {
            "budget.window": "weekly",
            "budget.total_usd": "",
            "budget.node_hour_usd": "0",
            "budget.thresholds.warn_pct": "80",
            "budget.thresholds.pause_pct": "100",
            "budget.thresholds.stop_pct": "120",
            "budget.pause_classes": "",
            "limit_scope": [],
            "limit_usd": [],
        }
        page = self.client.get("/board/budget/").content.decode("utf-8")
        self.assertIn('name="budget.factory.allowed_h"', page)
        self.assertIn('name="budget.factory.allowed_usd"', page)
        self.assertIn('value="12.0"', page)
        self.assertIn('value="3.0"', page)

        set_response = self.client.post(
            "/board/budget/update/",
            {
                **payload,
                "budget.factory.allowed_h": "8",
                "budget.factory.allowed_usd": "5",
            },
        )
        self.assertEqual(set_response.status_code, 303)
        saved = json.loads((Path(self._td.name) / "budget.json").read_text())
        self.assertEqual(
            saved["levels"]["factory"]["allowed_h"], 8.0
        )
        self.assertEqual(saved["levels"]["factory"]["allowed_usd"], 5.0)
        page = self.client.get("/board/budget/").content.decode("utf-8")
        self.assertIn('value="8.0"', page)
        self.assertIn('value="5.0"', page)
        item = self.store.create_item(
            kind="model",
            title="budget round trip card",
            item_id="item-budget-roundtrip",
            stage="fit_assessment",
            status="queued",
        )
        self.assertEqual(item.spec["budget"]["allowed_h"], 8.0)
        self.assertEqual(item.spec["budget"]["allowed_usd"], 5.0)
        self.assertEqual(item.spec["budget"]["origin"], "factory")

        # A stream row wins over the factory row for that stream only.
        stream = self.client.post(
            "/board/budget/update/",
            {
                **payload,
                "budget.stream.production.allowed_h": "6",
                "budget.stream.production.allowed_usd": "2",
            },
        )
        self.assertEqual(stream.status_code, 303)
        production = self.store.create_item(
            kind="model",
            title="budget stream card",
            item_id="item-budget-stream",
            stage="fit_assessment",
            status="queued",
        )
        self.assertEqual(production.spec["budget"]["allowed_h"], 6.0)
        self.assertEqual(production.spec["budget"]["origin"], "stream:production")
        support = self.store.create_item(
            kind="model",
            title="budget support card",
            item_id="item-budget-stream-support",
            stage="backlog",
            status="queued",
            track="support",
        )
        self.assertEqual(support.spec["budget"]["allowed_h"], 8.0)
        self.assertEqual(support.spec["budget"]["origin"], "factory")

        # Emptying both stream fields drops the row, so the stream inherits again.
        cleared = self.client.post(
            "/board/budget/update/",
            {
                **payload,
                "budget.stream.production.allowed_h": "",
                "budget.stream.production.allowed_usd": "",
            },
        )
        self.assertEqual(cleared.status_code, 303)
        fallback = self.store.create_item(
            kind="model",
            title="budget fallback card",
            item_id="item-budget-fallback",
            stage="fit_assessment",
            status="queued",
        )
        self.assertEqual(fallback.spec["budget"]["allowed_h"], 8.0)
        self.assertEqual(fallback.spec["budget"]["allowed_usd"], 5.0)
        self.assertEqual(fallback.spec["budget"]["origin"], "factory")

        bad = self.client.post(
            "/board/budget/update/",
            {**payload, "budget.factory.allowed_h": "0"},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("levels.factory.allowed_h must be", bad.content.decode("utf-8"))

    def test_gate_cards_lead_with_plain_language_and_collapse_json(self) -> None:
        body = self.client.get("/board/gates/").content.decode("utf-8")
        start = body.index("<article", body.index('id="gate-gate-t9"'))
        article = body[start : body.index("</article>", start)]
        # 1. The first screen answers what, why, effect, risk, decline, expiry.
        primary = article.split('<details class="card-more"')[0]
        self.assertEqual(
            re.findall(r'data-decision="([a-z]+)"', primary),
            ["what", "why", "approve", "risk", "decline", "expiry", "link"],
        )
        self.assertIn("The factory recommends “ship”", primary)
        self.assertIn("changing what the registry ships needs your authority", primary)
        self.assertIn("The promotion PR merges and the item is marked done.", primary)
        self.assertIn("No deadline", primary)
        self.assertIn('/board/items/item-t9/detail/', primary)
        # No ids, payload keys or JSON on that screen.
        for noise in ("gate-t9", "gate_type", "&quot;", "{"):
            self.assertNotIn(noise, primary)
        # 2. Everything else is one collapsed disclosure.
        self.assertIn("<summary>Full context, records and payload</summary>", article)
        self.assertNotIn('<details class="card-more" open', article)
        details = article.split('<details class="card-more"', 1)[1]
        self.assertIn("What this is asking:", details)
        for label in ("Requested", "Age", "Gate state"):
            self.assertIn(f">{label}<", details)
        self.assertNotIn("Items 1 · Kind", details)
        self.assertNotIn("Merged needs", details)
        # 3. Raw json lives only inside the collapsed disclosure.
        self.assertIn('<details class="card-json"', details)
        self.assertNotIn('<details class="card-json" open', details)
        # 4. Action buttons are untouched.
        form_start = body.index('<form class="gate-form"', start)
        form = body[form_start : body.index("</form>", form_start)]
        for decision in ("ship", "retire", "other"):
            self.assertIn(f'name="decision" value="{decision}"', form)
        # 5. Status word plus colour, and an honest stage bar behind the disclosure.
        self.assertIn("tone-awaiting", article)
        self.assertIn("Owner approval needed", article)
        self.assertIn('role="progressbar"', details)
        self.assertRegex(details, r'aria-valuenow="0"')
        self.assertIn("0 of 5 stages done", details)

    def test_pending_decision_card_names_the_boundary_and_the_exact_build(self) -> None:
        self.store.create_item(
            kind="model",
            title="t100 arm64 build",
            item_id="item-t100-build",
            stage="fit_assessment",
            status="queued",
        )
        self.store.open_gate(
            "item-t100-build",
            "asset_acquisition",
            "t100 arm64 build gate",
            gate_id="gate-t100-build",
            actor="support-agent",
            details={
                "support_class": "owner",
                "boundary": "spend",
                "decision_kind": "spend",
                "requires_owner_authority": True,
                "cost_usd": 0.0,
                "duration_h": 0.75,
                "why": "Approve the exact build: Execute the approved arm64 image build",
                "on_approval": (
                    "The item resumes at its current stage with the decision recorded."
                ),
                "on_decline": "Declining leaves the work unstarted.",
                "items": [
                    {
                        "kind": "build",
                        "summary": (
                            "Execute the approved arm64 image build on a GB10 node "
                            "(arm64/sm_121a) from a checkout of the PR #18 head: "
                            "docker build --platform linux/arm64 --build-arg "
                            'BUILD_SHA="$F"'
                        ),
                    }
                ],
            },
        )
        # A second open gate keeps it from being the item's last blocker, so the
        # page-wide reject/retire count other tests pin stays unchanged.
        self.store.open_gate(
            "item-t100-build",
            "post_fit",
            "t100 fit gate",
            gate_id="gate-t100-fit",
            actor="operator",
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        start = body.index("<article", body.index('id="gate-gate-t100-build"'))
        article = body[start : body.index("</article>", start)]
        primary = article.split('<details class="card-more"')[0]
        labels = re.findall(r'data-decision="([a-z]+)"', primary)
        self.assertEqual(
            labels, ["what", "why", "approve", "risk", "decline", "expiry", "link"]
        )
        # WHAT: the arm and the exact step.
        self.assertIn("arm64 image build on a GB10 node (arm64/sm_121a)", primary)
        # WHY: the boundary, naming the concrete step the approval runs.
        self.assertIn("No agent may commit fleet resources on its own", primary)
        self.assertNotIn("no agent has the authority to take this step", primary)
        # WHAT HAPPENS: the exact command and the cost.
        self.assertIn("docker build --platform linux/arm64", primary)
        self.assertIn("no new spending · 0.75 h of fleet time", primary)
        self.assertIn("A failed build still costs the fleet time", primary)
        self.assertIn("No deadline", primary)
        self.assertIn('href="/board/items/item-t100-build/detail/"', primary)
        for noise in ("gate-t100-build", "{", "gate_type", "decision_kind"):
            self.assertNotIn(noise, primary)

    def test_decision_classes_group_by_risk_and_one_switch_flips(self) -> None:
        path = self._configure_autonomy("class-panel.json")
        body = self.client.get("/board/gates/").content.decode("utf-8")
        panel = self._autonomy_panel_html(body)
        self.assertIn("Decision classes", panel)
        for label in ("Low risk", "Medium risk", "High risk"):
            self.assertIn(label, panel)
        self.assertIn('data-decision-class="container_build"', panel)
        self.assertIn("Container build", panel)
        self.assertIn("runs approved container image builds on a fleet node", panel)
        self.assertIn('data-decision-class="licence"', panel)
        licence_start = panel.index('data-decision-class="licence"')
        licence_row = panel[licence_start : panel.index("</div>", licence_start)]
        self.assertIn(">off<", licence_row)
        self.assertIn("accepts a model license", licence_row)
        ambiguity_start = panel.index('data-decision-class="ambiguity"')
        ambiguity_row = panel[ambiguity_start : panel.index("</div>", ambiguity_start)]
        self.assertIn("Not executable automatically", ambiguity_row)
        self.assertNotIn('name="decision_class" value="ambiguity"', ambiguity_row)

        response = self.client.post(
            "/board/gates/autonomy/",
            {"next": "/board/gates/", "decision_class": "licence", "auto_approve": "true"},
        )
        self.assertEqual(response.status_code, 302)
        stored = json.loads(path.read_text())
        self.assertEqual(stored["decision_classes"], {"licence": True})
        panel = self._autonomy_panel_html(
            self.client.get("/board/gates/").content.decode("utf-8")
        )
        licence_start = panel.index('data-decision-class="licence"')
        licence_row = panel[licence_start : panel.index("</div>", licence_start)]
        self.assertIn(">on<", licence_row)

    def _clear_ambiguity_holdings(self) -> None:
        from autofactory.autonomy import decision_class

        for gate in self.store.list_gates():
            if (
                gate.status.value in {"pending", "deferred"}
                and decision_class(gate) == "ambiguity"
            ):
                self.store.resolve_gate(gate.id, GateStatus.APPROVED, actor="test")

    def test_an_unknown_class_key_is_shown_on_the_panel(self) -> None:
        path = self._configure_autonomy("ignored-class.json")
        path.write_text(
            json.dumps({"decision_classes": {"licence": True, "quantum_class": True}}),
            encoding="utf-8",
        )
        panel = self._autonomy_panel_html(
            self.client.get("/board/gates/").content.decode("utf-8")
        )
        self.assertIn("this build does not know", panel, panel)
        self.assertIn("quantum_class", panel)
        self.assertIn("upgrade the daemon", panel)
        self.assertIn('data-decision-class="licence"', panel)

    def _seed_ambiguity_card(self, n: int, **details) -> str:
        item_id = f"item-amb-{self._testMethodName}-{n}"
        self.store.create_item(
            kind="model",
            title=f"Ambiguous card {n}",
            item_id=item_id,
            stage="inclusion_assessment",
            status="awaiting_approval",
        )
        gate = self.store.open_gate(
            item_id,
            "ship_or_retire",
            f"ambiguous decision {n}",
            gate_id=f"gate-amb-{self._testMethodName}-{n}",
            actor="operator",
            details=dict(details),
        )
        return gate.id

    def _ambiguity_row(self) -> str:
        body = self.client.get("/board/budget/").content.decode("utf-8")
        panel = self._autonomy_panel_html(body)
        start = panel.index('data-decision-class="ambiguity"')
        return panel[start : panel.index("</div>", start)]

    def test_ambiguity_class_is_not_auto_approvable_and_keeps_its_key(self) -> None:
        from autofactory.autonomy import DECISION_CLASSES

        self.assertIn("ambiguity", DECISION_CLASSES)
        meta = DECISION_CLASSES["ambiguity"]
        self.assertEqual(meta["label"], "Not auto-approvable")
        self.assertFalse(meta["executable"])
        self.assertIn("no executable decision", meta["enables"])
        self.assertIn("no decision kind", meta["enables"])
        self.assertIn("no stated action on approval", meta["enables"])
        self.assertIn("person must read it", meta["note"])
        self.assertIn("nothing about it is pending on a policy", meta["note"])

    def test_ambiguity_row_lists_two_cards_and_the_count(self) -> None:
        self._configure_autonomy("ambiguity-two.json")
        self._clear_ambiguity_holdings()
        self._seed_ambiguity_card(0)
        self._seed_ambiguity_card(1)
        row = self._ambiguity_row()
        self.assertIn("Held now (2):", row)
        self.assertIn("Ambiguous card 0", row)
        self.assertIn("Ambiguous card 1", row)
        self.assertNotIn('name="decision_class" value="ambiguity"', row)

    def test_ambiguity_row_caps_three_titles_and_counts_the_rest(self) -> None:
        self._configure_autonomy("ambiguity-five.json")
        self._clear_ambiguity_holdings()
        for n in range(5):
            self._seed_ambiguity_card(n)
        row = self._ambiguity_row()
        self.assertIn("Held now (5):", row)
        for title in ("Ambiguous card 0", "Ambiguous card 1", "Ambiguous card 2"):
            self.assertIn(title, row)
        self.assertIn("and 2 more", row)
        self.assertNotIn("Ambiguous card 3", row)
        self.assertNotIn("Ambiguous card 4", row)

    def test_ambiguity_row_says_when_it_holds_nothing(self) -> None:
        self._configure_autonomy("ambiguity-none.json")
        self._clear_ambiguity_holdings()
        row = self._ambiguity_row()
        self.assertIn("No card is in this class right now.", row)

    def test_ambiguity_row_ignores_a_gate_with_a_decision_kind(self) -> None:
        self._configure_autonomy("ambiguity-kind.json")
        self._clear_ambiguity_holdings()
        self._seed_ambiguity_card(0)
        self._seed_ambiguity_card(1, decision_kind="structural_change")
        row = self._ambiguity_row()
        self.assertIn("Held now (1):", row)
        self.assertIn("Ambiguous card 0", row)
        self.assertNotIn("Ambiguous card 1", row)

    def _configure_autonomy(self, name: str = "gate-autonomy.json") -> Path:
        from autofactory.autonomy import AutonomyStore
        from autofactory.webdjango import services

        path = Path(self._td.name) / name
        store = AutonomyStore(path)
        services.configure(
            FactoryAPI(
                self.store,
                scheduler=FactoryScheduler(self.store, autonomy_store=store),
            )
        )
        self.addCleanup(services.reset)
        return path

    def _autonomy_panel_html(self, body: str) -> str:
        start = body.index('id="gate-autonomy"')
        return body[start : body.index("</section>", start)]

    def _autonomy_row_html(self, panel: str, gate_type: str) -> str:
        start = panel.index(f'data-gate-type="{gate_type}"')
        return panel[start : panel.index("</div>", start)]

    def test_gate_autonomy_panel_lists_every_owner_type(self) -> None:
        self._configure_autonomy("autonomy-panel.json")
        body = self.client.get("/board/gates/").content.decode("utf-8")
        panel = self._autonomy_panel_html(body)
        self.assertIn("Gate autonomy", panel)
        for gate_type in (
            "post_fit",
            "license_unlock",
            "asset_acquisition",
            "ship_or_retire",
            "failure_triage",
        ):
            row = self._autonomy_row_html(panel, gate_type)
            self.assertIn("resolves automatically as a policy decision", row)
            self.assertIn("Turn off", row)
            self.assertIn(f'name="gate_type" value="{gate_type}"', row)
        self.assertEqual(panel.count("resolves automatically as a policy decision"), 5)
        self.assertNotIn("waits for you", panel)
        merge = self._autonomy_row_html(panel, "pr_merge")
        self.assertIn("Merge pull requests", merge)
        self.assertIn("eligible factory PRs queue themselves for merge", merge)
        self.assertIn("Turn off", merge)
        self.assertIn('name="gate_type" value="pr_merge"', merge)
        self.assertNotIn("PRs wait for a manual merge click", panel)
        self.assertEqual(panel.count('name="gate_type" value='), 6)
        self.assertIn("The re-pin class also promotes executable re-pin cards out of Discovery", panel)
        self.assertIn("every other discovery candidate is always your decision", panel)
        # The inbox sections survive the new panel.
        self.assertIn("Waiting on you", body)
        self.assertIn("Being handled by the factory", body)

    def test_gate_autonomy_toggle_off_persists_and_keeps_other_types_on(self) -> None:
        from autofactory.autonomy import AutonomyStore

        path = self._configure_autonomy("autonomy-toggle.json")
        response = self.client.post(
            "/board/gates/autonomy/",
            {
                "gate_type": "ship_or_retire",
                "auto_approve": "false",
                "next": "/board/gates/",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"auto_approve": {"ship_or_retire": False}},
        )
        # A fresh store re-reads the file: the switch persisted, not just memory.
        report = AutonomyStore(path).report()
        self.assertFalse(report["auto_approve"]["ship_or_retire"])
        self.assertTrue(report["auto_approve"]["post_fit"])
        body = self.client.get("/board/gates/").content.decode("utf-8")
        panel = self._autonomy_panel_html(body)
        off = self._autonomy_row_html(panel, "ship_or_retire")
        self.assertIn("waits for you", off)
        self.assertIn("Turn on", off)
        for other in ("post_fit", "license_unlock", "asset_acquisition", "failure_triage"):
            self.assertIn(
                "resolves automatically as a policy decision",
                self._autonomy_row_html(panel, other),
            )
        self.assertEqual(panel.count("resolves automatically as a policy decision"), 4)
        self.assertIn(
            "eligible factory PRs queue themselves for merge",
            self._autonomy_row_html(panel, "pr_merge"),
        )
        events = [
            event.event_type
            for event in self.store.list_events(entity_type="gate", entity_id="autonomy")
        ]
        self.assertIn("gate.autonomy_updated", events)

    def test_gate_autonomy_pr_merge_toggle_persists_and_renders(self) -> None:
        from autofactory.autonomy import AutonomyStore

        path = self._configure_autonomy("autonomy-pr-merge.json")
        response = self.client.post(
            "/board/gates/autonomy/",
            {
                "gate_type": "pr_merge",
                "auto_approve": "false",
                "next": "/board/gates/",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"auto_approve": {}, "pr_merge": False},
        )
        report = AutonomyStore(path).report()
        self.assertFalse(report["pr_merge"])
        self.assertTrue(report["auto_approve"]["ship_or_retire"])
        body = self.client.get("/board/gates/").content.decode("utf-8")
        panel = self._autonomy_panel_html(body)
        row = self._autonomy_row_html(panel, "pr_merge")
        self.assertIn("PRs wait for a manual merge click", row)
        self.assertIn("Turn on", row)
        self.assertNotIn("eligible factory PRs queue themselves for merge", panel)
        # The five gate types keep their own switches and text.
        self.assertEqual(panel.count("resolves automatically as a policy decision"), 5)
        events = [
            event.event_type
            for event in self.store.list_events(entity_type="gate", entity_id="autonomy")
        ]
        self.assertIn("gate.autonomy_updated", events)

    def test_gate_autonomy_refuses_unknown_type_and_non_boolean(self) -> None:
        path = self._configure_autonomy("autonomy-refuse.json")
        refused = self.client.post(
            "/board/gates/autonomy/",
            {"gate_type": "unknown_exception", "auto_approve": "false"},
        )
        self.assertEqual(refused.status_code, 400)
        body = refused.content.decode("utf-8")
        self.assertIn("not owner-decided", body)
        self.assertIn('id="gate-autonomy"', body)
        bogus = self.client.post(
            "/board/gates/autonomy/", {"gate_type": "bogus", "auto_approve": "false"}
        )
        self.assertEqual(bogus.status_code, 400)
        self.assertIn("unknown gate type", bogus.content.decode("utf-8"))
        non_bool = self.client.post(
            "/board/gates/autonomy/", {"gate_type": "post_fit", "auto_approve": "maybe"}
        )
        self.assertEqual(non_bool.status_code, 400)
        self.assertIn(
            "auto_approve must be true or false", non_bool.content.decode("utf-8")
        )
        self.assertFalse(path.exists())

    def test_gate_autonomy_malformed_file_surfaces_error_and_panel_still_renders(
        self,
    ) -> None:
        path = self._configure_autonomy("autonomy-malformed.json")
        path.write_text('{"auto_approve": {"post_fit": tru', encoding="utf-8")
        body = self.client.get("/board/gates/").content.decode("utf-8")
        panel = self._autonomy_panel_html(body)
        self.assertIn("Policy file problem", panel)
        self.assertIn("autonomy-malformed.json", panel)
        self.assertEqual(panel.count("resolves automatically as a policy decision"), 5)
        self.assertIn(
            "eligible factory PRs queue themselves for merge",
            self._autonomy_row_html(panel, "pr_merge"),
        )
        refused = self.client.post(
            "/board/gates/autonomy/", {"gate_type": "post_fit", "auto_approve": "false"}
        )
        self.assertEqual(refused.status_code, 400)
        self.assertIn("malformed", refused.content.decode("utf-8"))

    def test_item_drawer_json_carries_the_plain_language_card(self) -> None:
        response = self.client.get(
            "/board/items/item-t9/detail/", HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        card = data["card"]
        self.assertTrue(card["ask"].startswith("Your decision"), card["ask"])
        self.assertEqual(card["progress"]["total"], 5)
        self.assertTrue(card["tone"])
        self.assertTrue(data["gate_cards"])
        for gate_card in data["gate_cards"]:
            self.assertTrue(gate_card["ask"])
            self.assertTrue(gate_card["kicker"])

    def test_item_detail_page_renders_fields_not_a_raw_json_document(self) -> None:
        response = self.client.get(
            "/board/items/item-t9/detail/", HTTP_ACCEPT="text/html"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response["Content-Type"])
        body = response.content.decode("utf-8")
        self.assertNotIn('"id": "item-t9"', body)
        self.assertIn("t9 seeded item", body)
        self.assertIn("What this is asking:", body)
        self.assertIn("Gates on this item", body)
        self.assertIn("<summary>Technical details (JSON)</summary>", body)

    def test_support_cards_state_their_status_and_progress(self) -> None:
        from autofactory import gates as gates_mod

        item = self.store.create_item(
            kind="model",
            title="tone probe support item",
            item_id="item-tone-probe",
            track="support",
            stage="verifying",
            status="queued",
        )
        gates_mod.open_technical_gate(self.store, item, "failure_triage", "tone probe")
        body = self.client.get("/board/support/").content.decode("utf-8")
        start = body.index('<h3 class="card-title">tone probe support item</h3>')
        article = body[body.rindex("<article", 0, start) : body.index("</article>", start)]
        self.assertRegex(article, r"class=\"badge [^\"]*tone-[a-z]+")
        self.assertRegex(article, r"aria-valuenow=\"75\"")
        self.assertIn("3 of 4 steps done", article)
        css = b"".join(
            self.client.get("/static/app.css", streaming=True).streaming_content
        ).decode("utf-8")
        for tone in ("running", "queued", "awaiting", "blocked", "troubleshooting", "done"):
            self.assertIn(f".card.tone-{tone} {{", css)
            self.assertIn(f".progress-fill.tone-{tone} {{", css)

    def test_board_accessibility_markup_and_json_disclosure(self) -> None:
        body = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn('id="gate-count"', body)
        self.assertRegex(body, r'id="gate-count"[^>]*role="status"')
        self.assertRegex(body, r'id="gate-count"[^>]*aria-live="polite"')
        self.assertRegex(body, r'id="gates-list"[^>]*aria-live="off"')
        self.assertRegex(body, r'<aside id="item-drawer"[^>]*role="dialog"[^>]*aria-labelledby="drawer-title"')
        self.assertRegex(body, r'class="card card-owner')
        self.assertIn("card-fields", body)
        self.assertIn("<summary>Technical details (JSON)</summary>", body)
        self.assertNotIn(">advanced<", body)
        self.assertNotIn("details_text", body)
        self.assertNotIn("raw detail JSON", body)

    def test_owner_instruction_renders_once_outside_the_json_toggle(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 instruction item",
            item_id="item-instruction",
            stage="fit_assessment",
            status="queued",
        )
        self.store.open_gate(
            "item-instruction",
            "ship_or_retire",
            "t9 instruction gate",
            gate_id="gate-instruction",
            actor="operator",
            initial_status="deferred",
            details={
                "support_class": "owner",
                "operator_instruction": "Please try the alternate image.",
                "agent_handling": {"state": "active", "tier": 1},
            },
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        article = body.split('id="handled-gates-list"', 1)[1]
        visible = re.sub(r'<details class="card-json">.*?</details>', "", article, flags=re.S)
        self.assertEqual(visible.count("Please try the alternate image."), 1)
        self.assertIn('<details class="card-json">', article)
        self.assertNotIn('<details class="card-json" open', article)

    def test_technical_tab_lists_active_deferred_gates(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 technical item",
            item_id="item-technical",
            stage="fit_assessment",
            status="queued",
        )
        gate = self.store.open_gate(
            "item-technical",
            "failure_triage",
            "t9 technical failure",
            gate_id="gate-technical",
            actor="system",
            initial_status="deferred",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": "waiting",
                    "tier": 2,
                    "started_at": "2026-12-06T09:00:00Z",
                    "updated_at": "2026-12-06T10:00:00Z",
                    "waiting_reason": "no workers available",
                },
            },
        )
        inbox = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertNotIn("gate-technical", inbox)
        support = self.client.get("/board/support/").content.decode("utf-8")
        self.assertIn("gate-technical", support)
        self.assertIn("Tier 2 · waiting", support)
        self.assertIn("Last agent update", support)
        self.assertIn("2026-12-06 10:00", support)
        self.assertIn("no workers available", support)
        self.assertRegex(support, r'class="card card-technical')
        self.assertIn("card-fields", support)
        self.assertIn("<summary>Technical details (JSON)</summary>", support)
        self.assertNotIn(">advanced<", support)

        self.store.resolve_gate(gate.id, GateStatus.APPROVED, actor="support-agent")
        support = self.client.get("/board/support/").content.decode("utf-8")
        self.assertNotIn("gate-technical", support)

    def test_support_gate_bucket_blocked_is_not_waiting_on_the_agent(self) -> None:
        for suffix, state, tier in (
            ("blocked", "blocked", 1),
            ("waiting", "waiting", 2),
            ("escalated", "escalated", 2),
        ):
            item_id = f"item-bucket-{suffix}"
            self.store.create_item(
                kind="model",
                title=f"t9 {suffix} technical gate",
                item_id=item_id,
                stage="fit_assessment",
                status="queued",
            )
            self.store.open_gate(
                item_id,
                "failure_triage",
                f"{suffix} technical failure",
                gate_id=f"bucket-{suffix}",
                actor="system",
                initial_status="deferred",
                details={
                    "support_class": "technical",
                    "agent_handling": {
                        "state": state,
                        "tier": tier,
                        "waiting_reason": "no workers available" if suffix == "waiting" else "",
                    },
                },
            )
        self._seed_tier3_support_gate(
            gate_id="bucket-tier3", item_id="item-bucket-tier3", attempts=[]
        )
        body = self.client.get("/board/support/").content.decode("utf-8")

        def section(label: str) -> str:
            pos = body.index(f">{label} <span")
            start = body.rindex("<section", 0, pos)
            return body[start : body.index("</section>", start)]

        def article(section_text: str, gate_id: str) -> str:
            start = section_text.index(f'id="gate-{gate_id}"')
            return section_text[start : section_text.index("</article>", start)]

        blocked = section("Blocked")
        blocked_card = article(blocked, "bucket-blocked")
        self.assertIn('class="card card-technical tone-blocked"', blocked_card)
        self.assertIn("Tier 1 · blocked", blocked_card)
        self.assertIn("Blocked: no agent is handling this", blocked_card)
        self.assertIn(
            "Nothing from you yet — the factory has to clear this block first.", blocked_card
        )
        self.assertNotIn("Waiting for the agent", blocked_card)
        self.assertNotIn("The factory is handling this failure itself", blocked_card)
        self.assertNotIn('id="gate-bucket-blocked"', section("Waiting on the agent"))

        waiting = section("Waiting on the agent")
        self.assertIn("Tier 2 · waiting", article(waiting, "bucket-waiting"))
        self.assertNotIn('id="gate-bucket-waiting"', blocked)

        self.assertIn('id="gate-bucket-escalated"', section("Waiting on you"))
        self.assertNotIn('id="gate-bucket-escalated"', waiting)
        self.assertIn('id="gate-bucket-tier3"', section("Technical escalations"))
        self.assertNotIn('id="gate-bucket-tier3"', waiting)

    def test_support_card_plain_language_and_action_handles(self) -> None:
        from autofactory import gates as gates_mod

        source = self.store.create_item(
            kind="repin",
            title="pin refresh from the old queue",
            item_id="item-support-plain",
            stage="pre_production",
            status="queued",
            source="maintenance",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "t pin refresh failure"
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        self.assertIn(f'id="gate-{gate.id}"', body)
        self.assertIn("What this is for:", body)
        self.assertIn("The originating task is “pin refresh from the old queue”", body)
        self.assertIn("It needs work now because: t pin refresh failure", body)
        self.assertIn("Needs:", body)
        self.assertNotIn("production track", body)
        self.assertNotIn("technical support track", body)
        self.assertIn("Waiting for the agent&#x27;s next turn", body)
        for label in ("Retry now", "Add clarification", "Cancel support", "Escalate to owner"):
            self.assertIn(label, body)
        article = body[body.index(f'id="gate-{gate.id}"') : body.index("</article>", body.index(f'id="gate-{gate.id}"'))]
        visible = article.split('<details class="card-json"')[0]
        self.assertNotIn("failure_triage", visible)
        self.assertNotIn(">deferred<", visible)
        self.assertIn("<summary>Technical details (JSON)</summary>", article)

    def test_support_tab_lists_every_support_item_with_zero_gates(self) -> None:
        from autofactory import gates as gates_mod

        for index in range(30):
            self.store.create_item(
                kind="model",
                title=f"gate-less support {index}",
                item_id=f"item-support-bulk-{index}",
                track="support",
                stage="backlog",
                status="queued",
            )
        body = self.client.get("/board/support/").content.decode("utf-8")
        for index in range(30):
            self.assertIn(f"gate-less support {index}", body)
        self.assertIn("support item(s):", body)
        self.assertIn("Queued for the next turn", body)

        # An item with a gate appears once, with gate metadata and its handles.
        source = self.store.create_item(
            kind="repin",
            title="gated support origin",
            item_id="item-support-gated-origin",
            stage="pre_production",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "gated failure"
        )
        support = gates_mod.support_item_for_gate(self.store, gate)
        self.assertIsNotNone(support)
        body = self.client.get("/board/support/").content.decode("utf-8")
        self.assertEqual(body.count(f"id=\"gate-{gate.id}\""), 1)
        article = body[body.index(f'id="gate-{gate.id}"') : body.index("</article>", body.index(f'id="gate-{gate.id}"'))]
        self.assertIn("Gate", article)
        self.assertIn("Technical failure", article)
        self.assertIn("Retry now", body)
        self.assertIn("Cancel support", body)
        self.assertIn(f'action="/board/support/{gate.id}/retry/"', body)

    def test_delegated_owner_gate_is_not_actionable_but_plain_delegate_negative_control(self) -> None:
        self.store.create_item(
            kind="model",
            title="delegated owner item",
            item_id="item-owner-delegated",
            stage="inclusion_assessment",
            status="awaiting_approval",
        )
        delegated = self.store.open_gate(
            "item-owner-delegated",
            "ship_or_retire",
            "ship or retire?",
            gate_id="gate-owner-delegated",
            actor="operator",
            initial_status="deferred",
            details={
                "agent_handling": {
                    "state": "active",
                    "tier": 1,
                    "support_item_id": "item-delegated-support",
                },
                "operator_instruction": "repair the recipe",
            },
        )
        self.store.create_item(
            kind="model",
            title="delegated support work",
            item_id="item-delegated-support",
            track="support",
            stage="backlog",
            status="queued",
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn(f'id="gate-{delegated.id}"', body)
        article = body[body.index(f'id="gate-{delegated.id}"') : body.index("</article>", body.index(f'id="gate-{delegated.id}"'))]
        self.assertNotIn("needs your decision", article.lower())
        self.assertIn("Delegated · queued (position ", article)
        self.assertIn("held by the support cap", article)
        self.assertNotIn("in flight", article)
        self.assertIn(f"gate-{delegated.id}", article)
        self.assertIn("Age", article)
        self.assertIn("A factory agent is carrying this out", article)
        self.assertNotIn(
            f'action="/board/gates/{delegated.id}/decide/"', body
        )

        # Negative control: an un-delegated owner gate still renders its actions.
        self.store.create_item(
            kind="model",
            title="plain owner item",
            item_id="item-owner-plain",
            stage="inclusion_assessment",
            status="awaiting_approval",
        )
        plain = self.store.open_gate(
            "item-owner-plain",
            "ship_or_retire",
            "plain decision?",
            gate_id="gate-owner-plain",
            actor="operator",
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        entry_start = body.index(f'id="gate-{plain.id}"')
        form_start = body.index('<form class="gate-form"', entry_start)
        section = body[form_start : body.index("</form>", form_start)]
        self.assertIn('action="/board/gates/gate-owner-plain/decide/"', section)
        self.assertIn("Owner approval needed", body[entry_start:])

    def test_support_card_handles_a_deferred_technical_gate_without_owner_prompt(self) -> None:
        from autofactory import gates as gates_mod

        source = self.store.create_item(
            kind="repin",
            title="t9 slow deploy wait",
            item_id="item-support-wait",
            stage="pre_production",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "the daemon deploy is still rolling"
        )
        support = gates_mod.support_item_for_gate(self.store, gate)
        self.assertIsNotNone(support)
        self.store.transition_item(
            support.id, to_status="awaiting_approval", actor="triage", reason="seed wait"
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        start = body.index(f'id="gate-{gate.id}"')
        article = body[start : body.index("</article>", start)]
        self.assertIn("The factory is handling this", article)
        self.assertIn("the daemon deploy is still rolling", article)
        self.assertIn("Support step", article)
        self.assertNotIn("needs your decision", article.lower())
        self.assertNotIn("approval before the next turn", article)
        self.assertNotIn("Question", article)
        self.assertNotIn("Waiting on you", article)

    def test_support_card_owner_decision_names_question_and_links_handles(self) -> None:
        from autofactory import gates as gates_mod

        source = self.store.create_item(
            kind="repin",
            title="t9 escalated wait",
            item_id="item-support-escalated",
            stage="pre_production",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "two tiers could not fix the image"
        )
        escalated = self.store.escalate_gate(
            gate.id,
            kind="operator_request",
            question="Which image should ship?",
            reason="test escalation",
            options=["retry", "retire", "approve"],
        )
        self.assertIsNotNone(gates_mod.support_item_for_gate(self.store, escalated))
        from autofactory.webdjango import cards

        card = cards.gate_card(escalated.to_dict(), "owner")
        self.assertIn("Which image should ship?", json.dumps(card))
        self.assertEqual(card["class"], "owner")

    def test_budget_card_shows_the_resolver_argument_and_resolves_ids(self) -> None:
        affected = self.store.create_item(
            kind="model",
            title="MiniCPM5-15B-A2.5B — 15B/2.5B-active MoE",
            item_id="item-resolver-affected",
            stage="performance_assessment",
            status="blocked",
        )
        case = {
            "key": "tier3:item-resolver-affected:gate-resolver-source",
            "family": "performance_assessment:technical",
            "kind": "tier3",
            "state": "iterating",
            "affected": [affected.id],
            "gate_id": "",
            "symptom": "performance_assessment for item-resolver-affected failed",
            "root_cause": (
                "item-resolver-affected was fitted before the detector landed, so its "
                "stored tool_call_parser is empty."
            ),
            "changeset": {"files": ["autofactory/autofactory/pipeline/fit.py"]},
            "iterations": [
                {
                    "n": 1,
                    "resolver_outcome": "review_disagreed",
                    "verdict": "disagree",
                    "at": "2026-12-13T10:00:00Z",
                }
            ],
            "review": {
                "verdict": "disagree",
                "model": "deepseek",
                "reason": "The patch does not entail the next attempt is healed.",
                "disagreements": ["the diff does not test the alternative"],
            },
            "review_model": "deepseek",
        }
        case_item = self.store.create_item(
            kind="maintenance",
            title="Resolver case: performance_assessment failed",
            item_id="item-resolver-case",
            track="support",
            stage="backlog",
            status="queued",
            spec={"resolver_case": case},
        )
        budget_gate = self.store.open_gate(
            case_item.id,
            "failure_triage",
            "Item budget exceeded for Resolver case",
            gate_id="gate-resolver-budget",
            actor="operator",
            details={
                "origin": "item_budget",
                "boundary": "spend",
                "question": "Extend the budget or retire the affected work?",
                "allowed_h": 4.0,
                "allowed_usd": 2.0,
            },
        )
        # The page's global "last blocker" count is shared across this class.
        self.addCleanup(
            self.store.resolve_gate,
            budget_gate.id,
            GateStatus.APPROVED,
            actor="operator",
            note="test cleanup",
        )
        self.store.create_stage_run(
            item_id=case_item.id,
            stage="backlog",
            attempt=1,
            runner_kind="omp",
            run_id="item-resolver-case-review-i1",
            log_path=str(
                Path(self._td.name)
                / "omp-resolver_review-item-resolver-case-review-1-a1.jsonl"
            ),
            actor="operator",
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        start = body.index(f'id="gate-{budget_gate.id}"')
        article = body[start : body.index("</article>", start)]
        self.assertIn(
            "Resolver case for MiniCPM5-15B-A2.5B&#x27;s performance_assessment failure "
            "(tier-3 escalation)",
            article,
        )
        self.assertIn("stored tool_call_parser is empty", article)
        self.assertIn("disagree", article)
        self.assertIn("the diff does not test the alternative", article)
        self.assertIn("pipeline/fit.py", article)
        self.assertIn("omp-resolver_review-item-resolver-case-review-1-a1.jsonl", article)
        self.assertNotIn(affected.id, article)
        self.assertNotIn("gate-resolver-source", article)

    def test_support_tab_alerts_an_approval_wait_without_an_owner_gate(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 orphan approval wait",
            item_id="item-support-orphan-approval",
            track="support",
            stage="backlog",
            status="awaiting_approval",
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        start = body.index("t9 orphan approval wait")
        article = body[start : body.index("</article>", start)]
        self.assertIn('role="alert"', article)
        self.assertIn(
            "System alert: this task is marked “waiting for approval”, but no owner decision",
            article,
        )
        self.assertNotIn("needs your decision", article.lower())

    def test_finished_support_leaves_the_support_tab_for_shipped(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 finished support work",
            item_id="item-support-finished",
            track="support",
            stage="done",
            status="done",
        )
        self.store.create_item(
            kind="model",
            title="t9 active support work",
            item_id="item-support-active",
            track="support",
            stage="backlog",
            status="queued",
        )
        support = self.client.get("/board/support/").content.decode("utf-8")
        self.assertNotIn("t9 finished support work", support)
        self.assertIn("t9 active support work", support)
        self.assertNotIn("Finished", support)
        shipped = self.client.get("/board/shipped/").content.decode("utf-8")
        self.assertIn("Completed support work", shipped)
        self.assertIn("t9 finished support work", shipped)
        self.assertIn("Finished · done", shipped)
        self.assertIn('href="/board/items/item-support-finished/detail/"', shipped)

    def test_merge_row_renders_each_state_and_drops_the_button(self) -> None:
        for number, state, extra in (
            (8, "running", {}),
            (9, "merged", {"merge_commit": "abcdef123456"}),
            (
                10,
                "blocked",
                {
                    "blocked_reason": "conflict in recipes/x.yml",
                    "fix_item_id": "item-merge-fix-10",
                },
            ),
        ):
            self.store.create_item(
                kind="model",
                title=f"t9 PR state {number}",
                item_id=f"item-pr-state-{number}",
                stage="inclusion_assessment",
                status="queued",
                pr_branch=f"factory/pr-{number}",
                pr_url=f"https://github.com/example/repo/pull/{number}",
                spec={"pr_state": "OPEN", "pr_title": f"PR state {number}"},
            )
            self.store.request_pr_merge(number)
            job = self.store.get_item(f"item-merge-pr-{number}")
            self.assertIsNotNone(job)
            self.store.update_item(
                job.id,
                spec={"merge": {**job.spec["merge"], "state": state, **extra}},
                actor="merge-worker",
            )
        merged = self.store.get_item("item-pr-merged")
        self.store.update_item(
            merged.id, spec={**merged.spec, "pr_state": "MERGED"}, actor="test"
        )
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn("merging now", body)
        self.assertIn("merged · abcdef123456", body)
        self.assertIn("merge blocked: conflict in recipes/x.yml", body)
        self.assertIn('href="/board/items/item-merge-fix-10/detail/"', body)
        for number in (8, 9, 4):
            self.assertNotIn(f'action="/board/prs/{number}/merge/"', body)
        # A blocked job offers one deliberate retry of the same job, not a new one.
        self.assertIn('action="/board/prs/10/merge/"', body)
        self.assertIn("Retry merge of PR #10", body)

    def test_blocked_merge_retry_button_requeues_the_same_job(self) -> None:
        def live(url: str) -> dict[str, str]:
            return {
                "number": int(str(url).rsplit("/", 1)[-1]),
                "state": "OPEN",
                "title": "blocked arm",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        self._live_pr_sync(live)
        self.store.create_item(
            kind="model",
            title="t9 blocked PR arm",
            item_id="item-pr-blocked-retry",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="autofactory/item-pr-blocked-retry",
            pr_url="https://github.com/example/repo/pull/11",
            spec={"pr_state": "OPEN", "pr_title": "Blocked t9 arm", "pr_base": "main"},
        )
        self.store.request_pr_merge(11)
        job = self.store.get_item("item-merge-pr-11")
        self.store.update_item(
            job.id,
            spec={
                "merge": {
                    **job.spec["merge"],
                    "state": "blocked",
                    "blocked_reason": "local gate is red",
                }
            },
            actor="merge-worker",
        )
        self.store.transition_item(
            job.id, to_status=ItemStatus.BLOCKED, expected_status=ItemStatus.QUEUED,
            actor="merge-worker",
        )

        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn("Retry merge of PR #11", body)
        response = self.client.post("/board/prs/11/merge/", {"next": "/board/pull-requests/"})
        self.assertEqual(response.status_code, 302)

        job = self.store.get_item("item-merge-pr-11")
        self.assertIs(job.status, ItemStatus.QUEUED)
        self.assertEqual(job.spec["merge"]["state"], "queued")
        self.assertEqual(job.spec["merge"]["prior_blocked_reason"], "local gate is red")
        jobs = [
            item for item in self.store.list_items()
            if item.kind.value == "merge_pr"
        ]
        self.assertEqual(len(jobs), 1, "a retry never spawns a second merge job")

    def test_open_pr_merge_button_queues_one_job(self) -> None:
        def live(url: str) -> dict[str, str]:
            return {
                "number": int(str(url).rsplit("/", 1)[-1]),
                "state": "OPEN",
                "title": "open arm",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        self._live_pr_sync(live)
        self.store.create_item(
            kind="model",
            title="t9 open PR arm",
            item_id="item-pr-open-merge",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="autofactory/item-pr-open-merge",
            pr_url="https://github.com/example/repo/pull/7",
            spec={"pr_state": "OPEN", "pr_title": "Open t9 arm", "pr_base": "main"},
        )
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn('action="/board/prs/7/merge/"', body)
        self.assertIn("Merge PR #7", body)
        for _ in range(2):
            response = self.client.post(
                "/board/prs/7/merge/", {"next": "/board/pull-requests/"}
            )
            self.assertEqual(response.status_code, 302)
        jobs = [
            item
            for item in self.store.list_items()
            if item.kind.value == "merge_pr"
            and (item.spec.get("merge") or {}).get("pr_number") == 7
        ]
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job.id, "item-merge-pr-7")
        merge = job.spec["merge"]
        self.assertEqual(
            (
                merge["head_branch"],
                merge["base_branch"],
                merge["requester"],
                merge["source_item_id"],
            ),
            ("autofactory/item-pr-open-merge", "main", "operator", "item-pr-open-merge"),
        )
        self.assertEqual(merge["state"], "queued")
        events = self.store.list_recent_events(
            limit=500,
            entity_type="item",
            entity_id=job.id,
            event_type="item.merge_requested",
        )
        self.assertEqual(len(events), 1)
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn("merge queued", body)
        self.assertRegex(body, r'<button type="button" disabled>Merge PR #7</button>')
        answer = self.api.handle("POST", "/api/prs/7/merge", {"requester": "operator"}).body
        self.assertEqual(
            (answer["ok"], answer["item_id"], answer["state"]),
            (True, "item-merge-pr-7", "queued"),
        )

    def test_open_pr_control_never_exists_for_the_operator(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "autofactory"
        files = list((root / "templates").glob("*.html")) + list(
            (root / "web" / "static").glob("*.js")
        )
        offenders = [
            str(path)
            for path in files
            if "Open PR" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [])

    def test_other_on_owner_gate_still_delegates_unchanged(self) -> None:
        self._enable_support_dispatch()
        self.store.create_item(
            kind="model",
            title="t9 owner other",
            item_id="item-other-owner",
            stage="inclusion_assessment",
            status="awaiting_approval",
        )
        gate = self.store.open_gate(
            "item-other-owner",
            "ship_or_retire",
            "ship it?",
            gate_id="gate-other-owner",
            actor="system",
        )
        answer = self.api.handle(
            "POST",
            f"/api/gates/{gate.id}/other",
            {"instruction": "repair the recipe first", "actor": "operator"},
        )
        self.assertEqual(answer.status, 200)
        self.assertIn("delegated_item", answer.body)
        delegated = self.store.get_item(answer.body["delegated_item"]["id"])
        self.assertEqual(
            delegated.spec["delegation"]["instruction"], "repair the recipe first"
        )
        refreshed = self.store.get_gate(gate.id)
        self.assertEqual(refreshed.status.value, "deferred")
        self.assertEqual(refreshed.details["agent_handling"]["state"], "active")

    def test_other_on_technical_gate_appends_to_its_support_item(self) -> None:
        from autofactory import gates as gates_mod

        self._enable_support_dispatch()
        source = self.store.create_item(
            kind="repin",
            title="t9 other technical",
            item_id="item-other-technical",
            stage="fit_assessment",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "mechanics anchor drift"
        )
        support = gates_mod.support_item_for_gate(self.store, gate)
        self.assertIsNotNone(support)
        before = {item.id for item in self.store.list_items()}
        answer = self.api.handle(
            "POST",
            f"/api/gates/{gate.id}/other",
            {
                "instruction": "re-sweep MECHANICS.md anchors against the installed build",
                "actor": "operator",
            },
        )
        self.assertEqual(answer.status, 200)
        self.assertEqual(answer.body["support_item"]["id"], support.id)
        after = {item.id for item in self.store.list_items()}
        self.assertEqual(after - before, set())
        refreshed = self.store.get_item(support.id)
        self.assertIn(
            "Operator instruction: re-sweep MECHANICS.md anchors against the installed build",
            refreshed.spec["delegation"]["instruction"],
        )
        gate_row = self.store.get_gate(gate.id)
        self.assertEqual(gate_row.details["agent_handling"]["state"], "active")
        self.assertEqual(
            gate_row.details["operator_instruction"],
            "re-sweep MECHANICS.md anchors against the installed build",
        )
        events = self.store.list_recent_events(
            limit=500,
            entity_type="gate",
            entity_id=gate.id,
            event_type="gate.instruction_appended",
        )
        self.assertEqual(len(events), 1)

    def test_other_on_technical_gate_without_support_creates_one_item(self) -> None:
        from autofactory import gates as gates_mod

        self._enable_support_dispatch()
        source = self.store.create_item(
            kind="model",
            title="t9 support own failure",
            item_id="item-other-support-source",
            track="support",
            stage="backlog",
            status="queued",
        )
        gate = self.store.open_gate(
            source.id,
            "failure_triage",
            "support item failed its own turn",
            details={"support_class": "technical", "agent_handling": {"state": "waiting", "tier": 1}},
            initial_status="deferred",
            pause_item=False,
        )
        self.assertIsNone(gates_mod.support_item_for_gate(self.store, gate))
        before = {item.id for item in self.store.list_items()}
        answer = self.api.handle(
            "POST",
            f"/api/gates/{gate.id}/other",
            {"instruction": "boot the fixture before retrying", "actor": "operator"},
        )
        self.assertEqual(answer.status, 200)
        created = {item.id for item in self.store.list_items()} - before
        self.assertEqual(len(created), 1)
        delegated = self.store.get_item(created.pop())
        self.assertEqual(delegated.track.value, "support")
        self.assertEqual(
            delegated.spec["delegation"]["instruction"], "boot the fixture before retrying"
        )
        self.assertEqual(delegated.spec["delegation"]["source_gate_id"], gate.id)
        self.assertEqual(self.store.get_gate(gate.id).status.value, "deferred")

    def test_other_on_a_resolved_gate_refuses_with_the_real_reason(self) -> None:
        from autofactory import gates as gates_mod

        source = self.store.create_item(
            kind="repin",
            title="t9 resolved other",
            item_id="item-other-resolved",
            stage="fit_assessment",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "resolved failure"
        )
        self.store.resolve_gate(
            gate.id, GateStatus.REJECTED, actor="support-agent", note="closed"
        )
        answer = self.api.handle(
            "POST",
            f"/api/gates/{gate.id}/other",
            {"instruction": "do it anyway", "actor": "operator"},
        )
        self.assertEqual(answer.status, 409)
        self.assertIn("already resolved", str(answer.body["detail"]))

    def test_board_other_button_works_on_a_technical_gate(self) -> None:
        from autofactory import gates as gates_mod

        self._enable_support_dispatch()
        source = self.store.create_item(
            kind="repin",
            title="t9 board other technical",
            item_id="item-other-board",
            stage="fit_assessment",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", "board other failure"
        )
        support = gates_mod.support_item_for_gate(self.store, gate)
        self.assertIsNotNone(support)
        body = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn('value="other"', body)
        response = self.client.post(
            f"/board/gates/{gate.id}/decide/",
            {
                "decision": "other",
                "instruction": "re-run the boot with the fixture",
                "note": "",
                "next": "/board/gates/",
            },
        )
        self.assertEqual(response.status_code, 302)
        refreshed = self.store.get_item(support.id)
        self.assertIn(
            "Operator instruction: re-run the boot with the fixture",
            refreshed.spec["delegation"]["instruction"],
        )

    def test_owner_only_instruction_guard_is_gone_from_the_tree(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent / "autofactory"
        files = (
            list(root.rglob("*.py"))
            + list((root / "templates").glob("*.html"))
            + list((root / "web" / "static").glob("*.js"))
        )
        hits = [
            str(path.relative_to(root))
            for path in files
            if "only owner gates accept an instruction" in path.read_text(
                encoding="utf-8", errors="replace"
            )
        ]
        self.assertEqual(hits, [])

    def _enable_support_dispatch(self) -> None:
        from autofactory.scheduler import FactoryScheduler

        previous = self.api.scheduler
        self.api.scheduler = FactoryScheduler(self.store, support_dispatch=True)
        self.addCleanup(setattr, self.api, "scheduler", previous)

    def _set_pr_sync_env(self, **values: float) -> None:
        names = {
            "budget": "AUTOFACTORY_PR_SYNC_BUDGET",
            "ttl": "AUTOFACTORY_PR_SYNC_TTL",
            "workers": "AUTOFACTORY_PR_SYNC_WORKERS",
        }
        saved = {name: os.environ.get(name) for name in names.values()}
        for key, value in values.items():
            os.environ[names[key]] = str(value)

        def restore() -> None:
            for name, old in saved.items():
                if old is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = old

        self.addCleanup(restore)

    def _live_pr_sync(self, view_for):
        """Enable live PR sync for one test with a mocked gh call."""
        from autofactory import api as factory_api

        def restore() -> None:
            os.environ["AUTOFACTORY_PR_SYNC"] = "0"

        os.environ["AUTOFACTORY_PR_SYNC"] = "1"
        self.addCleanup(restore)
        factory_api._PR_VIEW_CACHE.clear()
        self.addCleanup(factory_api._PR_VIEW_CACHE.clear)
        patcher = mock.patch("autofactory.api._gh_pr_view", side_effect=view_for)
        gh = patcher.start()
        self.addCleanup(patcher.stop)
        return gh

    def test_live_pr_checks_run_in_parallel_within_the_budget(self) -> None:
        import time as clock
        from autofactory import api as factory_api

        factory_api._PR_VIEW_CACHE.clear()
        self._set_pr_sync_env(budget=0.4, workers=6)

        def slow(url: str) -> dict[str, Any]:
            clock.sleep(1.5)
            return {
                "number": 1,
                "state": "OPEN",
                "title": "slow",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        gh = self._live_pr_sync(slow)
        started = clock.monotonic()
        data = self.client.get("/board/receipts/refresh/").json()
        elapsed = clock.monotonic() - started
        # Nine sequential checks would take >13 s; the budget caps the wait.
        self.assertLess(elapsed, 1.0)
        self.assertTrue(data["rows"])
        self.assertTrue(all(row["stale"] and not row["error"] for row in data["rows"]))
        self.assertEqual(gh.call_count, len(data["rows"]))
        clock.sleep(1.6)

    def test_budget_timeout_renders_persisted_state_with_its_age(self) -> None:
        import time as clock
        from datetime import datetime, timedelta, timezone
        from autofactory import api as factory_api

        self.store.create_item(
            kind="model",
            title="t9 budget timeout",
            item_id="item-pr-budget-timeout",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="factory/pr-80",
            pr_url="https://github.com/example/repo/pull/80",
            spec={
                "pr_state": "OPEN",
                "pr_title": "Budget arm",
                "pr_checked_at": (
                    datetime.now(timezone.utc) - timedelta(minutes=7)
                ).isoformat(),
            },
        )
        factory_api._PR_VIEW_CACHE.clear()
        self._set_pr_sync_env(budget=0.4, workers=6)

        def view(url: str) -> dict[str, Any]:
            if str(url).endswith("/pull/80"):
                clock.sleep(1.5)
            return {
                "number": 1,
                "state": "OPEN",
                "title": "open arm",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        self._live_pr_sync(view)
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        start = body.index('data-pr-url="https://github.com/example/repo/pull/80"')
        article = body[start : body.index("</article>", start)]
        self.assertIn("OPEN", article)
        self.assertIn("checked 7 min ago", article)
        self.assertIn("last confirmed state", article)
        self.assertIn('action="/board/prs/80/merge/"', article)
        self.assertNotIn("GitHub state check failed", body)
        clock.sleep(1.6)

    def test_second_render_within_ttl_makes_no_gh_calls(self) -> None:
        from autofactory import api as factory_api

        factory_api._PR_VIEW_CACHE.clear()
        self._set_pr_sync_env(budget=5, ttl=60, workers=6)

        def view(url: str) -> dict[str, Any]:
            return {
                "number": int(str(url).rsplit("/", 1)[-1]),
                "state": "OPEN",
                "title": "open arm",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        gh = self._live_pr_sync(view)
        self.client.get("/board/receipts/refresh/")
        first = gh.call_count
        self.assertGreater(first, 0)
        data = self.client.get("/board/receipts/refresh/").json()
        self.assertEqual(gh.call_count, first)
        self.assertFalse(any(row["stale"] for row in data["rows"]))

    def test_support_owner_gate_keyed_by_item_id_renders_the_question(self) -> None:
        item = self.store.create_item(
            kind="model",
            title="t9 support own owner gate",
            item_id="item-support-own-owner",
            track="support",
            stage="backlog",
            status="queued",
        )
        gate = self.store.open_gate(
            item.id,
            "ship_or_retire",
            "Does this arm clear the fit bar?",
            gate_id="gate-support-own-owner",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Does this arm clear the fit bar?",
            },
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        start = body.index(f'id="gate-{gate.id}"')
        article = body[start : body.index("</article>", start)]
        self.assertIn("What this decides", article)
        self.assertIn("Does this arm clear the fit bar?", article)
        self.assertNotIn("System alert", article)

    def _seed_tier3_support_gate(
        self,
        *,
        gate_id: str,
        item_id: str,
        attempts: list[dict[str, Any]],
        title: str = "picom census interleave",
    ) -> None:
        self.store.create_item(
            kind="model",
            title=title,
            item_id=item_id,
            track="support",
            stage="authoring",
            status="awaiting_approval",
        )
        self.store.open_gate(
            item_id,
            "failure_triage",
            "Technical escalation for a support turn",
            gate_id=gate_id,
            actor="system",
            details={
                "support_class": "technical",
                "question": "How should the next turn proceed?",
                "agent_handling": {"state": "escalated", "tier": 3},
                "escalation": {
                    "failure": {
                        "class": "schema_error",
                        "last_error_lines": ["support payload 'summary' exceeds 2000 characters"],
                    },
                    "attempts": attempts,
                    "need": {
                        "kind": "instruction",
                        "sentence": "An instruction that caps the answer at the schema limit would change the outcome.",
                        "options": ["retry_instruction", "park", "retire"],
                    },
                    "evidence": {"run_id": "run-support-tier3"},
                },
            },
        )

    def test_support_tier3_escalation_renders_diagnosis_not_owner_ask(self) -> None:
        self._seed_tier3_support_gate(
            gate_id="gate-support-tier3",
            item_id="item-support-tier3",
            attempts=[
                {
                    "n": [1, 2, 3],
                    "class": "schema_error",
                    "key_line": "support payload 'summary' exceeds 2000 characters",
                }
            ],
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        self.assertIn("Technical escalations", body)
        section = body[body.index("Technical escalations") :]
        section = section[: section.index("</section>")]
        self.assertIn('id="gate-gate-support-tier3"', section)
        article = section[section.index('id="gate-gate-support-tier3"') :]
        article = article[: article.index("</article>")]
        self.assertIn("Technical escalation:", article)
        for label in ("What failed", "Attempts", "What it needs"):
            self.assertIn(label, article)
        self.assertIn("3 × schema_error", article)
        self.assertIn("caps the answer at the schema limit", article)
        self.assertNotIn("No agent attempt recorded yet", article)
        self.assertNotIn("What this is for", article)
        self.assertNotIn("Needs your decision", article)
        self.assertNotIn("approve / reject / defer / other", section)
        self.assertNotIn("Waiting on you", section)
        self.assertIn('action="/board/gates/gate-support-tier3/technical/"', section)
        for label in (
            "Retry with an instruction",
            "Park with a reason",
            "Retire with a reason",
        ):
            self.assertIn(label, section)
        self.assertIn('for="instruction-gate-support-tier3"', section)
        self.assertIn('for="reason-gate-support-tier3"', section)
        self.assertNotIn(">approve<", section)
        self.assertNotIn(">defer<", section)

    def test_support_tier3_card_with_zero_attempts_says_so(self) -> None:
        self._seed_tier3_support_gate(
            gate_id="gate-support-tier3-empty",
            item_id="item-support-tier3-empty",
            attempts=[],
            title="empty response support turn",
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        start = body.index('id="gate-gate-support-tier3-empty"')
        article = body[start : body.index("</article>", start)]
        self.assertIn("No agent attempts recorded.", article)
        self.assertNotIn("No agent attempt recorded yet", article)

    def test_merged_pr_hides_the_merge_button_even_with_a_stale_open_cache(self) -> None:
        merged = self.store.get_item("item-pr-merged")
        self.store.update_item(
            merged.id,
            spec={**merged.spec, "pr_state": "OPEN"},
            actor="test",
        )

        def live(url: str) -> dict[str, str]:
            if str(url).endswith("/pull/4"):
                return {
                    "number": 4,
                    "state": "MERGED",
                    "title": "Promote t9 merged arm",
                    "mergedAt": "2026-12-05T12:00:00Z",
                    "closedAt": "",
                    "url": url,
                }
            return {
                "number": 0,
                "state": "OPEN",
                "title": "open arm",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        self._live_pr_sync(live)
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertNotIn('action="/board/prs/4/merge/"', body)
        self.assertIn("MERGED", body)
        self.assertEqual(
            self.store.get_item("item-pr-merged").spec.get("pr_state"), "MERGED"
        )

    def test_open_pr_shows_the_merge_button_even_with_a_stale_merged_cache(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 stale merged cache",
            item_id="item-pr-stale-cache",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="factory/pr-78",
            pr_url="https://github.com/example/repo/pull/78",
            spec={"pr_state": "MERGED", "pr_title": "Stale cache arm"},
        )

        def live(url: str) -> dict[str, str]:
            if str(url).endswith("/pull/4"):
                return {
                    "number": 4,
                    "state": "MERGED",
                    "title": "Promote t9 merged arm",
                    "mergedAt": "2026-12-05T12:00:00Z",
                    "closedAt": "",
                    "url": url,
                }
            return {
                "number": int(str(url).rsplit("/", 1)[-1]),
                "state": "OPEN",
                "title": "open arm",
                "mergedAt": "",
                "closedAt": "",
                "url": url,
            }

        self._live_pr_sync(live)
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn('action="/board/prs/78/merge/"', body)
        self.assertIn("Merge PR #78", body)
        self.assertEqual(
            self.store.get_item("item-pr-stale-cache").spec.get("pr_state"), "OPEN"
        )
        self.assertIn("1 merged", body)
        self.assertNotIn("unconfirmed", body)

    def test_github_unreachable_fails_closed_with_an_explicit_error(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 unreachable gh",
            item_id="item-pr-unreachable",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="factory/pr-79",
            pr_url="https://github.com/example/repo/pull/79",
            spec={"pr_state": "OPEN", "pr_title": "Unreachable arm"},
        )

        def broken(_url: str) -> dict[str, str]:
            raise RuntimeError("gh auth expired")

        self._live_pr_sync(broken)
        body = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn("GitHub state check failed", body)
        self.assertIn("gh auth expired", body)
        self.assertNotIn('class="merge-action"', body)
        self.assertNotIn('action="/board/prs/', body)
        response = self.client.post(
            "/board/prs/79/merge/", {"next": "/board/pull-requests/"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            "GitHub state check failed",
            response.content.decode("utf-8"),
        )
        jobs = [
            item
            for item in self.store.list_items()
            if item.kind.value == "merge_pr"
            and (item.spec.get("merge") or {}).get("pr_number") == 79
        ]
        self.assertEqual(jobs, [])

    def _seed_support_gate(self, item_id: str, title: str):
        from autofactory import gates as gates_mod

        source = self.store.create_item(
            kind="model",
            title=title,
            item_id=item_id,
            stage="fit_assessment",
            status="queued",
        )
        gate = gates_mod.open_technical_gate(
            self.store, source, "failure_triage", f"{title} failure"
        )
        support = gates_mod.support_item_for_gate(self.store, gate)
        self.assertIsNotNone(support)
        return gate, support

    def test_support_retry_requeues_blocked_turn_idempotently(self) -> None:
        gate, support = self._seed_support_gate("item-support-retry", "retry card")
        self.store.transition_item(
            support.id,
            to_status="blocked",
            actor="triage",
            reason="seed a blocked support turn",
            updates={"next_retry_at": time.time() + 600},
        )
        first = self.client.post(
            f"/board/support/{gate.id}/retry/", {"next": "/board/support/"}
        )
        self.assertEqual(first.status_code, 302)
        refreshed = self.store.get_item(support.id)
        self.assertEqual(refreshed.status.value, "queued")
        self.assertEqual(refreshed.next_retry_at, 0.0)
        second = self.client.post(
            f"/board/support/{gate.id}/retry/", {"next": "/board/support/"}
        )
        self.assertEqual(second.status_code, 302)
        self.assertEqual(self.store.get_item(support.id).status.value, "queued")
        events = self.store.list_recent_events(
            limit=200,
            entity_type="gate",
            entity_id=gate.id,
            event_type="gate.support_retry_requested",
        )
        self.assertGreaterEqual(len(events), 2)

    def test_support_clarify_appends_once_and_rejects_empty(self) -> None:
        gate, support = self._seed_support_gate("item-support-clarify", "clarify card")
        missing = self.client.post(
            f"/board/support/{gate.id}/clarify/", {"text": "  ", "next": "/board/support/"}
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("clarification text must be non-empty", missing.content.decode("utf-8"))
        self.assertNotIn(
            "clarification", str(self.store.get_item(support.id).spec.get("delegation") or {})
        )
        posted = self.client.post(
            f"/board/support/{gate.id}/clarify/",
            {"text": "use the v2 image", "next": "/board/support/"},
        )
        self.assertEqual(posted.status_code, 302)
        instruction = str(
            self.store.get_item(support.id).spec["delegation"].get("instruction") or ""
        )
        self.assertIn("use the v2 image", instruction)
        self.client.post(
            f"/board/support/{gate.id}/clarify/",
            {"text": "use the v2 image", "next": "/board/support/"},
        )
        again = str(
            self.store.get_item(support.id).spec["delegation"].get("instruction") or ""
        )
        self.assertEqual(again, instruction)
        self.assertEqual(again.count("use the v2 image"), 1)

    def test_support_cancel_requires_reason_and_marks_source_needs_attention(self) -> None:
        gate, support = self._seed_support_gate("item-support-cancel", "cancel card")
        missing = self.client.post(
            f"/board/support/{gate.id}/cancel/", {"reason": "", "next": "/board/support/"}
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn("a one-line reason is required", missing.content.decode("utf-8"))
        self.assertEqual(self.store.get_gate(gate.id).status, GateStatus.DEFERRED)

        cancelled = self.client.post(
            f"/board/support/{gate.id}/cancel/",
            {"reason": "recipe superseded", "next": "/board/support/"},
        )
        self.assertEqual(cancelled.status_code, 302)
        resolved = self.store.get_gate(gate.id)
        self.assertEqual(resolved.status, GateStatus.REJECTED)
        self.assertTrue(resolved.details["cancelled"])
        self.assertEqual(resolved.details["cancel_reason"], "recipe superseded")
        self.assertEqual(self.store.get_item(gate.item_id).status.value, "blocked")
        self.assertEqual(self.store.get_item(support.id).stage.value, "retired")
        again = self.client.post(
            f"/board/support/{gate.id}/cancel/",
            {"reason": "recipe superseded", "next": "/board/support/"},
        )
        self.assertEqual(again.status_code, 302)

    def test_support_escalate_creates_owner_decision_with_plain_context(self) -> None:
        gate, _support = self._seed_support_gate("item-support-escalate", "escalate card")
        posted = self.client.post(
            f"/board/support/{gate.id}/escalate/",
            {"reason": "the v2 image also fails to download", "next": "/board/support/"},
        )
        self.assertEqual(posted.status_code, 302)
        escalated = self.store.get_gate(gate.id)
        self.assertEqual(escalated.status, GateStatus.PENDING)
        self.assertEqual(escalated.details["agent_handling"]["state"], "escalated")
        self.assertIn("escalate card", escalated.details["question"])
        self.assertIn("v2 image", escalated.details["agent_reason"])
        support = self.client.get("/board/support/").content.decode("utf-8")
        self.assertIn(f'id="gate-{gate.id}"', support)
        self.assertIn("escalate card", support)

    def test_dag_node_explains_blocker_and_gate(self) -> None:
        self.store.create_item(
            kind="model",
            title="slow blocker",
            item_id="item-dag-blocker",
            stage="performance_assessment",
            status="queued",
        )
        self.store.create_item(
            kind="model",
            title="waiting follower",
            item_id="item-dag-blocked",
            stage="pre_production",
            status="queued",
        )
        self.store.add_dependency("item-dag-blocker", "item-dag-blocked", actor="operator")
        self.store.open_gate(
            "item-dag-blocker",
            "failure_triage",
            "benchmark boot failed",
            gate_id="gate-dag-blocker",
            actor="system",
            initial_status="deferred",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "waiting", "tier": 1},
            },
        )
        graph = self.client.get("/board/graph/").json()
        nodes = {node["id"]: node for node in graph["nodes"]}
        blocked = nodes["item-dag-blocked"]
        self.assertEqual(blocked["blocked_by"][0]["title"], "slow blocker")
        self.assertIn("Waiting for “slow blocker”", blocked["wait_reason"])
        self.assertIn("pre-production", blocked["card"]["status_indicator"])
        self.assertNotIn("pre_production", blocked["card"]["status_indicator"])
        self.assertFalse(
            any("item-dag-blocker" in str(note) for note in blocked["card"]["notes"])
        )
        blocker = nodes["item-dag-blocker"]
        self.assertEqual(blocker["waiting_gate"]["href"], "/board/support/#gate-gate-dag-blocker")
        self.assertIn("handling it", blocker["wait_reason"])
        self.assertEqual(
            blocker["card"]["raw"]["waiting_gate"]["id"], "gate-dag-blocker"
        )

    def test_support_actions_reject_invalid_states(self) -> None:
        gate, _support = self._seed_support_gate("item-support-invalid", "invalid card")
        self.store.resolve_gate(gate.id, GateStatus.APPROVED, actor="support-agent", note="done")
        retried = self.client.post(
            f"/board/support/{gate.id}/retry/", {"next": "/board/support/"}
        )
        self.assertEqual(retried.status_code, 400)
        self.assertIn(
            "only a gate the factory is handling can be retried",
            retried.content.decode("utf-8"),
        )
        self.assertEqual(self.store.get_gate(gate.id).status, GateStatus.APPROVED)

        self.store.create_item(
            kind="model",
            title="owner negative control",
            item_id="item-owner-negative",
            stage="inclusion_assessment",
            status="queued",
        )
        owner = self.store.open_gate(
            "item-owner-negative",
            "ship_or_retire",
            "ship or retire?",
            gate_id="gate-owner-negative",
            actor="operator",
        )
        denied = self.client.post(
            f"/board/support/{owner.id}/cancel/",
            {"reason": "not a support card", "next": "/board/support/"},
        )
        self.assertEqual(denied.status_code, 400)
        self.assertIn("only technical support cards", denied.content.decode("utf-8"))
        self.assertEqual(self.store.get_gate(owner.id).status, GateStatus.PENDING)
        self.assertEqual(
            self.store.get_item("item-owner-negative").status.value, "awaiting_approval"
        )

    def test_tier3_technical_gate_returns_to_inbox(self) -> None:
        insane = (
            "Technical escalation (capability) for t9 tier3 item: The authoring turn "
            "failed 3 times with no correctable payload (nonzero_exit). Retry it with an "
            "operator instruction, park it, or retire it."
        )
        self.store.create_item(
            kind="model",
            title="t9 tier3 item",
            item_id="item-tier3",
            stage="fit_assessment",
            status="queued",
        )
        self.store.open_gate(
            "item-tier3",
            "failure_triage",
            insane,
            gate_id="gate-tier3",
            actor="system",
            details={
                "support_class": "technical",
                "question": insane,
                "agent_handling": {"state": "escalated", "tier": 3, "updated_at": "2026-12-06T10:00:00Z"},
                "tier_history": [
                    {"tier": 1, "status": "approved", "resolved_at": "2026-12-06T09:00:00Z", "resolved_by": "support"},
                ],
                "escalation": {
                    "failure": {
                        "class": "schema_error",
                        "cause": "schema_limit",
                        "exit_code": None,
                        "last_command": "uv run python -m unittest tests.test_mechanics_cites",
                        "last_error_lines": ["support payload 'summary' exceeds 2000 characters"],
                        "signature": "authoring:schema_error",
                    },
                    "attempts": [
                        {"n": [1, 2], "class": "schema_error", "key_line": "support payload 'summary' exceeds 2000 characters", "exit_code": None},
                    ],
                    "interruptions": [
                        {"turn": 3, "cause": "daemon_shutdown", "exit_code": 143, "key_line": "[Stopped by SIGTERM]"},
                    ],
                    "tried": ["planned: re-derive every package-tree cite", "ran the authoring turn"],
                    "not_correctable_because": "The payload was rejected for length, so the same answer cannot pass.",
                    "need": {
                        "kind": "instruction",
                        "sentence": "An instruction that caps the answer at the schema limit would change the outcome.",
                        "options": ["retry_instruction", "park", "retire"],
                    },
                    "evidence": {"run_id": "run-tier3", "log_path": "/tmp/run-tier3.jsonl"},
                },
            },
        )
        inbox = self.client.get("/board/support/").content.decode("utf-8")
        entry = inbox[inbox.index('id="gate-gate-tier3"') :]
        article = entry[: entry.index("</article>")]
        entry = entry[: entry.index("</section>")]
        self.assertIn("Technical escalation: authoring payload rejected for length", article)
        for label in ("What failed", "Attempts", "What was tried", "What it needs"):
            self.assertIn(label, article)
        self.assertIn("schema_error: support payload &#x27;summary&#x27; exceeds 2000 characters", article)
        self.assertIn("Interrupted once by a daemon restart — retried free", article)
        self.assertIn("2 real attempt(s): 2 × schema_error", article)
        self.assertIn('href="/api/runs/run-tier3/log"', article)
        self.assertIn("caps the answer at the schema limit", article)
        self.assertIn('action="/board/gates/gate-tier3/technical/"', entry)
        for label in ("Retry with an instruction", "Park with a reason", "Retire with a reason"):
            self.assertIn(label, entry)
        self.assertIn('for="instruction-gate-tier3"', entry)
        self.assertIn('for="reason-gate-tier3"', entry)
        visible = article.split('<details class="card-json"')[0]
        self.assertNotIn("What this is for", visible)
        self.assertNotIn("Technical escalation (capability) for", visible)
        self.assertNotIn("Technical decision —", visible)
        self.assertNotIn("Agent question", visible)
        self.assertNotIn(">approve<", entry)
        self.assertNotIn(">defer<", entry)
        self.assertNotIn("have an agent do it", entry)
        self.assertNotIn("Retry it with an operator instruction", visible)

    def test_technical_escalation_retry_form_and_api_agree(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 t3 retry",
            item_id="item-t3-retry",
            track="support",
            stage="authoring",
            status="blocked",
        )
        self.store.open_gate(
            "item-t3-retry",
            "failure_triage",
            "Technical escalation: authoring payload rejected for length",
            gate_id="gate-t3-retry",
            actor="system",
            details={
                "support_class": "technical",
                "question": "An instruction that changes the turn would change the outcome.",
                "agent_handling": {"state": "escalated", "tier": 3},
                "escalation": {
                    "failure": {"class": "schema_error", "cause": "schema_limit", "exit_code": None},
                    "attempts": [
                        {"n": [1], "class": "schema_error", "key_line": "summary too long"}
                    ],
                    "interruptions": [],
                    "need": {
                        "kind": "instruction",
                        "sentence": "An instruction that changes the turn would change the outcome.",
                        "options": ["retry_instruction", "park", "retire"],
                    },
                },
            },
        )
        blank = self.client.post(
            f"/board/gates/gate-t3-retry/technical/",
            {"action": "retry", "instruction": "", "next": "/board/gates/"},
        )
        self.assertEqual(blank.status_code, 400)
        self.assertEqual(self.store.get_gate("gate-t3-retry").status, GateStatus.PENDING)

        retried = self.client.post(
            f"/board/gates/gate-t3-retry/technical/",
            {"action": "retry", "instruction": "Emit the JSON only.", "next": "/board/gates/"},
        )
        self.assertEqual(retried.status_code, 302)
        gate = self.store.get_gate("gate-t3-retry")
        self.assertEqual(gate.status, GateStatus.APPROVED)
        self.assertEqual(gate.details["outcome"], "retry")
        item = self.store.get_item("item-t3-retry")
        self.assertEqual(item.status.value, "queued")
        self.assertIn("Emit the JSON only.", item.spec["support"]["operator_instruction"])

        def post_api(path: str, body: dict) -> tuple[int, dict]:
            request = urllib.request.Request(
                f"{self.server.base_url}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        status_code, replay = post_api(
            "/api/gates/gate-t3-retry/technical",
            {"action": "retry", "instruction": "different"},
        )
        self.assertEqual(status_code, 200)
        self.assertTrue(replay["idempotent"])

        owner = self.store.open_gate(
            "item-t3-retry",
            "ship_or_retire",
            "t9 owner gate",
            gate_id="gate-owner-verbs",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "approve the fit?",
            },
        )
        refused_status, _refused = post_api(
            f"/api/gates/{owner.id}/technical", {"action": "park", "reason": "no"}
        )
        self.assertEqual(refused_status, 400)
        self.assertEqual(self.store.get_gate(owner.id).status, GateStatus.PENDING)

    def test_other_blank_is_rejected_and_delegation_moves_gate_out_of_inbox(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 delegate item",
            item_id="item-delegate",
            stage="fit_assessment",
            status="queued",
        )
        gate = self.store.open_gate(
            "item-delegate",
            "ship_or_retire",
            "t9 delegate gate",
            gate_id="gate-delegate",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "question": "Ship?",
            },
        )
        blank = self.client.post(
            f"/board/gates/{gate.id}/decide/",
            {"decision": "other", "instruction": "", "next": "/board/gates/"},
        )
        self.assertEqual(blank.status_code, 400)
        self.assertEqual(self.store.get_gate(gate.id).status, GateStatus.PENDING)

        disabled = self.client.post(
            f"/board/gates/{gate.id}/decide/",
            {"decision": "other", "instruction": "try the alternate image", "next": "/board/gates/"},
        )
        self.assertEqual(disabled.status_code, 400)
        self.assertEqual(self.store.get_gate(gate.id).status, GateStatus.PENDING)

        scheduler = FactoryScheduler(
            self.store,
            stage_handlers={stage: lambda _item: None for stage in REQUIRED_PIPELINE_STAGES},
            support_dispatch=True,
        )
        self.api.scheduler = scheduler
        try:
            delegated = self.client.post(
                f"/board/gates/{gate.id}/decide/",
                {"decision": "other", "instruction": "try the alternate image", "next": "/board/gates/"},
            )
        finally:
            self.api.scheduler = None
        self.assertEqual(delegated.status_code, 302)
        updated = self.store.get_gate(gate.id)
        self.assertEqual(updated.status, GateStatus.DEFERRED)
        self.assertEqual(updated.details["operator_instruction"], "try the alternate image")
        self.assertEqual(updated.details["agent_handling"]["state"], "active")
        support_item_id = updated.details["agent_handling"]["support_item_id"]
        support_item = self.store.get_item(support_item_id)
        self.assertIsNotNone(support_item)
        self.assertEqual(support_item.spec["delegation"]["source_gate_id"], gate.id)
        body = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn("Being handled by the factory", body)
        self.assertIn("Delegated · queued (position ", body)
        self.assertNotIn("in flight", body)
        self.assertIn("try the alternate image", body)


    def _seed_delegated_holder(
        self,
        gate_id: str,
        holder_status: str,
        *,
        handling_state: str = "active",
        waiting_reason: str = "",
        last_error_sig: str = "",
        stage: str = "backlog",
    ) -> None:
        self.store.create_item(
            kind="model",
            title=f"{gate_id} owner",
            item_id=f"{gate_id}-owner",
            stage="inclusion_assessment",
            status="awaiting_approval",
        )
        self.store.create_item(
            kind="model",
            title=f"{gate_id} holder",
            item_id=f"{gate_id}-holder",
            track="support",
            stage=stage,
            status=holder_status,
        )
        if last_error_sig:
            self.store.update_item(
                f"{gate_id}-holder", actor="test", last_error_sig=last_error_sig
            )
        self.store.open_gate(
            f"{gate_id}-owner",
            "ship_or_retire",
            "ship or retire?",
            gate_id=gate_id,
            actor="operator",
            initial_status="deferred",
            details={
                "agent_handling": {
                    "state": handling_state,
                    "tier": 1,
                    "support_item_id": f"{gate_id}-holder",
                    "waiting_reason": waiting_reason,
                    "updated_at": "2026-12-07T03:44:00Z",
                },
                "operator_instruction": "repair the recipe",
            },
        )

    def test_awaiting_approval_items_land_on_exactly_one_page(self) -> None:
        from autofactory.webdjango import views

        # Shape 1: a tier-3 technical escalation whose support item is retired.
        # It is Support work, never an owner decision.
        self.store.create_item(
            kind="model",
            title="placeholder kolibri",
            item_id="item-place-kolibri",
            stage="fit_assessment",
            status="awaiting_approval",
        )
        # The handler starts live and is retired after the gate exists, which is
        # the only order that exercises PR 133's retirement reconciliation: a
        # support item that ends voids the escalated gate it never answered (as
        # stale) and restores the parent out of awaiting_approval, so the item is
        # no longer an awaiting item at all and the exactly-one-page invariant
        # holds vacuously for it. Seeding it already-retired would instead hit
        # the API fail-safe, which hides the gate but leaves the item stranded.
        self.store.create_item(
            kind="maintenance",
            title="kolibri live handler",
            item_id="item-place-kolibri-handler",
            track="support",
            stage="authoring",
            status="queued",
        )
        self.store.open_gate(
            "item-place-kolibri",
            "failure_triage",
            "kolibri tier three retry",
            gate_id="gate-place-kolibri",
            pause_item=False,
            details={
                "support_class": "technical",
                "question": "Retry the authoring turn?",
                "agent_handling": {
                    "state": "escalated",
                    "tier": 3,
                    # PR 133's escalated_owner_question() reads the tier history,
                    # not just the current state: a support item that ended is
                    # reconciled from that record, so the escalation shape has to
                    # carry it for the board to bucket this as a technical item.
                    "tier_history": [
                        {"state": "escalated", "tier": 3, "at": "2026-12-09T00:00:00Z"}
                    ],
                    "support_item_id": "item-place-kolibri-handler",
                },
            },
        )
        # Retire the handler now that its gate exists: PR 133 voids the parent
        # gate as stale and restores item-place-kolibri to its stage's ready state.
        self.store.transition_item(
            "item-place-kolibri-handler",
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            actor="operator",
            reason="scope dropped",
        )

        # Shape 2: three deferred owner gates, each with a live support item.
        for n in (1, 2, 3):
            item_id = f"item-place-deferred-{n}"
            self.store.create_item(
                kind="model",
                title=f"deferred owner decision {n}",
                item_id=item_id,
                stage="fit_assessment",
                status="awaiting_approval",
            )
            self.store.create_item(
                kind="maintenance",
                title=f"live holder {n}",
                item_id=f"{item_id}-holder",
                track="support",
                stage="authoring",
                status="queued",
            )
            self.store.open_gate(
                item_id,
                "ship_or_retire",
                f"deferred decision {n}",
                gate_id=f"gate-place-deferred-{n}",
                pause_item=False,
                initial_status="deferred",
                details={
                    "support_class": "owner",
                    "agent_handling": {
                        "state": "waiting",
                        "tier": 1,
                        "support_item_id": f"{item_id}-holder",
                    },
                },
            )
        # Shape 3: two rows stranded in awaiting_approval with no gate at all
        # (the alias repair returns them to their queue; the bucket is the net).
        for n in (1, 2):
            self.store.create_item(
                kind="model",
                title=f"stranded decision {n}",
                item_id=f"item-place-stranded-{n}",
                stage="fit_assessment",
                status="awaiting_approval",
            )
        # A plain pending owner gate for the waiting bucket and its control.
        self.store.create_item(
            kind="model",
            title="owner decision waiting",
            item_id="item-place-waiting",
            stage="fit_assessment",
            status="awaiting_approval",
        )
        self.store.open_gate(
            "item-place-waiting",
            "ship_or_retire",
            "waiting decision",
            gate_id="gate-place-waiting",
            pause_item=False,
            details={"support_class": "owner"},
        )

        buckets = views._awaiting_buckets()
        placed = {
            name: {str(entry["item"].get("id")) for entry in buckets[name]}
            for name in ("waiting", "handled", "technical", "repair")
        }
        self.assertIn("item-place-waiting", placed["waiting"])
        # Shape 1 is restored out of awaiting_approval by the reconciliation, so
        # it must appear on no board section; the invariant still runs over the
        # live shapes below.
        voided = self.store.get_gate("gate-place-kolibri")
        self.assertIs(voided.status, GateStatus.REJECTED)
        self.assertTrue(voided.details.get("voided"), voided.details)
        self.assertIsNot(
            self.store.get_item("item-place-kolibri").status, ItemStatus.AWAITING_APPROVAL
        )
        for name in placed:
            self.assertNotIn("item-place-kolibri", placed[name], name)
        event_types = {(e.entity_id, e.event_type) for e in self.store.list_events()}
        self.assertIn(("gate-place-kolibri", "gate.voided"), event_types)
        self.assertIn(("item-place-kolibri", "item.transitioned"), event_types)
        for n in (1, 2, 3):
            self.assertIn(f"item-place-deferred-{n}", placed["handled"])
        for n in (1, 2):
            self.assertIn(f"item-place-stranded-{n}", placed["repair"])
        seeded = {
            "item-place-waiting",
            *(f"item-place-deferred-{n}" for n in (1, 2, 3)),
            *(f"item-place-stranded-{n}" for n in (1, 2)),
        }
        appeared = [item_id for group in placed.values() for item_id in group]
        for item_id in seeded:
            self.assertEqual(appeared.count(item_id), 1, item_id)

        inbox = self.client.get("/board/gates/").content.decode("utf-8")
        support = self.client.get("/board/support/").content.decode("utf-8")
        self.assertIn('id="gate-gate-place-waiting"', inbox)
        for n in (1, 2, 3):
            self.assertIn(f'id="gate-gate-place-deferred-{n}"', inbox)
        for n in (1, 2):
            self.assertIn(f'id="repair-item-place-stranded-{n}"', inbox)
        self.assertNotIn('id="gate-gate-place-kolibri"', support)
        for marker in (
            "gate-gate-place-deferred-1",
            "gate-gate-place-waiting",
            "repair-item-place-stranded-1",
        ):
            self.assertNotIn(marker, support if marker != "gate-gate-place-kolibri" else inbox)

        def count(body: str, element_id: str) -> int:
            match = re.search(rf'id="{element_id}"[^>]*>(\d+)<', body)
            self.assertIsNotNone(match, element_id)
            return int(match.group(1))

        self.assertEqual(
            count(inbox, "gate-count"),
            len(buckets["waiting"]) + len(buckets["handled"]) + len(buckets["repair"]),
        )
        self.assertEqual(count(support, "support-count"), len(buckets["technical"]))

        # Removing any one bucket must drop its seeded items from every page.
        for accessor, markers in (
            ("_waiting_entries", ('id="gate-gate-place-waiting"',)),
            (
                "_handled_entries",
                tuple(f'id="gate-gate-place-deferred-{n}"' for n in (1, 2, 3)),
            ),
            ("_technical_entries", ('id="gate-gate-place-kolibri"',)),
            (
                "_repair_entries",
                tuple(f'id="repair-item-place-stranded-{n}"' for n in (1, 2)),
            ),
        ):
            with mock.patch.object(views, accessor, lambda _buckets: []):
                inbox = self.client.get("/board/gates/").content.decode("utf-8")
                support = self.client.get("/board/support/").content.decode("utf-8")
            for marker in markers:
                self.assertNotIn(marker, inbox, accessor)
                self.assertNotIn(marker, support, accessor)

    def test_inbox_signposts_technical_and_repair_work(self) -> None:
        from autofactory.webdjango import views

        self.store.create_item(
            kind="model",
            title="signpost technical work",
            item_id="item-signpost-tech",
            stage="fit_assessment",
            status="queued",
        )
        self.store.open_gate(
            "item-signpost-tech",
            "failure_triage",
            "signpost technical escalation",
            gate_id="gate-signpost-tech",
            initial_status="deferred",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "blocked", "tier": 1},
            },
        )
        self.assertIs(
            self.store.get_item("item-signpost-tech").status, ItemStatus.BLOCKED
        )
        self.store.create_item(
            kind="model",
            title="signpost repair work",
            item_id="item-signpost-repair",
            stage="fit_assessment",
            status="awaiting_approval",
        )

        buckets = views._awaiting_buckets()
        technical = len(buckets["technical"])
        repair = len(buckets["repair"])
        self.assertGreaterEqual(technical, 1)
        self.assertGreaterEqual(repair, 1)
        page = self.client.get("/board/gates/").content.decode("utf-8")
        start = page.index('id="inbox-pointers"')
        pointers = page[start : page.index("</div>", start)]
        noun = "item" if technical == 1 else "items"
        self.assertIn(
            f'href="/board/support/">{technical} {noun} factory-handled on '
            "Technical Support</a>",
            pointers,
        )
        noun = "item&#x27;s" if repair == 1 else "items&#x27;"
        state = "state" if repair == 1 else "states"
        verb = "needs" if repair == 1 else "need"
        self.assertIn(
            f'href="#repair-heading">{repair} {noun} {state} {verb} repair</a>',
            pointers,
        )

        # Mutation control: with both buckets empty the pointers disappear, so a
        # dropped line (or a wrong count source) cannot pass this test.
        with mock.patch.object(
            views, "_technical_entries", lambda _buckets: []
        ), mock.patch.object(views, "_repair_entries", lambda _buckets: []):
            zero = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertNotIn('id="inbox-pointers"', zero)

    def test_budget_handle_appears_on_every_card_surface(self) -> None:
        from autofactory.webdjango import cards

        # Work DAG: the node's card carries the handle in the graph payload.
        self.store.create_item(
            kind="model",
            title="budget dag item",
            item_id="item-budget-dag",
            stage="fit_assessment",
            status="queued",
        )
        body = self.client.get("/board/").content.decode("utf-8")
        start = body.index('id="board-graph-data"')
        chunk = body[start : body.index("</script>", start)]
        payload = json.loads(chunk[chunk.index(">") + 1 :])
        nodes = {node["id"]: node for node in payload["nodes"]}
        editor = nodes["item-budget-dag"]["card"]["budget_editor"]
        self.assertEqual(editor["action"], "/board/items/item-budget-dag/budget/")
        self.assertIn("/board/items/item-budget-dag/detail/#budget-item-budget-dag", editor["href"])
        self.assertIn("Budget:", editor["label"])

        # Approval card: a pending owner gate renders the prefilled form.
        self.store.create_item(
            kind="model",
            title="budget approval item",
            item_id="item-budget-gate",
            stage="inclusion_assessment",
            status="awaiting_approval",
        )
        self.store.open_gate(
            "item-budget-gate",
            "ship_or_retire",
            "ship it?",
            gate_id="gate-budget-gate",
            actor="operator",
        )
        inbox = self.client.get("/board/gates/").content.decode("utf-8")
        self.assertIn('id="budget-item-budget-gate"', inbox)
        self.assertIn('action="/board/items/item-budget-gate/budget/"', inbox)
        from autofactory import estimates

        ceiling = estimates.item_budget(self.store.get_item("item-budget-gate"))
        self.assertIn(f'value="{ceiling["allowed_h"]:g}"', inbox)
        self.assertIn(f'value="{ceiling["allowed_usd"]:g}"', inbox)
        entry = inbox[inbox.index('id="gate-gate-budget-gate"') :]

        # Support card.
        self.store.create_item(
            kind="model",
            title="budget support item",
            item_id="item-budget-support",
            track="support",
            stage="backlog",
            status="queued",
        )
        support = self.client.get("/board/support/").content.decode("utf-8")
        self.assertIn('id="budget-item-budget-support"', support)

        # Pull request card.
        self.store.create_item(
            kind="model",
            title="budget pr item",
            item_id="item-budget-pr",
            stage="inclusion_assessment",
            status="queued",
            pr_branch="factory/item-budget-pr",
            pr_url="https://github.com/example/repo/pull/90",
            spec={"pr_state": "OPEN", "pr_title": "budget PR"},
        )
        prs = self.client.get("/board/pull-requests/").content.decode("utf-8")
        self.assertIn('id="budget-item-budget-pr"', prs)

        # Shipped card: the builder keeps the handle for live work, hides it once terminal.
        shipped = cards.shipped_card(
            {
                "id": "item-budget-shipped",
                "title": "budget shipped item",
                "stage": "inclusion_assessment",
                "status": "queued",
                "track": "production",
            },
            totals={"budget_usd": 5.0, "allowed_h": 8.0},
        )
        self.assertEqual(
            shipped["budget_editor"]["action"], "/board/items/item-budget-shipped/budget/"
        )
        closed = cards.shipped_card(
            {
                "id": "item-budget-shipped",
                "title": "budget shipped item",
                "stage": "done",
                "status": "done",
                "track": "production",
            },
            totals={"budget_usd": 5.0, "allowed_h": 8.0},
        )
        self.assertIsNone(closed["budget_editor"])

        # Every form names both fields and prefills them from the card's figures.
        for html in (entry, support, prs):
            self.assertIn('name="allowed_h"', html)
            self.assertIn('name="allowed_usd"', html)

    def test_budget_submit_round_trips_to_the_card_and_the_event(self) -> None:
        self.store.create_item(
            kind="model",
            title="budget round trip",
            item_id="item-budget-rt",
            stage="fit_assessment",
            status="queued",
        )
        response = self.client.post(
            "/board/items/item-budget-rt/budget/",
            {
                "allowed_h": "3.5",
                "allowed_usd": "2.25",
                "note": "tightened by hand",
                "next": "/board/",
            },
        )
        self.assertEqual(response.status_code, 200)
        item = self.store.get_item("item-budget-rt")
        self.assertEqual(item.spec["budget"]["allowed_h"], 3.5)
        self.assertEqual(item.spec["budget"]["allowed_usd"], 2.25)
        last = item.spec["budget"]["history"][-1]
        self.assertEqual((last["actor"], last["note"]), ("operator", "tightened by hand"))
        self.assertEqual((last["new_allowed_h"], last["new_allowed_usd"]), (3.5, 2.25))
        events = [
            event
            for event in self.store.list_recent_events(entity_type="item", entity_id="item-budget-rt")
            if event.event_type == "item.budget_set"
        ]
        self.assertTrue(events)
        payload = events[-1].payload
        self.assertEqual(
            (payload["after"]["allowed_h"], payload["after"]["allowed_usd"]), (3.5, 2.25)
        )
        self.assertEqual(
            (payload["before"]["allowed_h"], payload["before"]["allowed_usd"]), (12.0, 3.0)
        )
        self.assertEqual(events[-1].actor, "operator")

        detail = response.content.decode("utf-8")
        self.assertIn("Budget: 3.5 h · $2.25", detail)
        self.assertIn("Money used: $0.00 of $2.25", detail)
        self.assertIn('value="3.5"', detail)
        self.assertIn('value="2.25"', detail)

        # The API contract returns the card fragment with the new figures.
        api = self.api.handle(
            "POST",
            "/api/items/item-budget-rt/budget",
            {"allowed_h": 4, "allowed_usd": 0, "actor": "tester", "note": "api path"},
        )
        self.assertEqual(api.status, 200)
        budget = api.body["item"]["spec"]["budget"]
        self.assertEqual((budget["allowed_h"], budget["allowed_usd"]), (4.0, 0.0))
        self.assertEqual(api.body["item"]["id"], "item-budget-rt")

    def test_budget_invalid_values_name_the_field(self) -> None:
        self.store.create_item(
            kind="model",
            title="budget invalid",
            item_id="item-budget-bad",
            stage="fit_assessment",
            status="queued",
        )

        def api(fields: dict) -> tuple[int, str]:
            response = self.api.handle(
                "POST", "/api/items/item-budget-bad/budget", fields
            )
            return response.status, str(response.body.get("detail", ""))

        status, detail = api({"allowed_h": 0, "allowed_usd": 1})
        self.assertEqual(status, 400)
        self.assertIn("allowed_h", detail)
        status, detail = api({"allowed_h": 1, "allowed_usd": -0.01})
        self.assertEqual(status, 400)
        self.assertIn("allowed_usd", detail)
        status, detail = api({"allowed_h": "abc", "allowed_usd": 1})
        self.assertEqual(status, 400)
        self.assertIn("allowed_h", detail)
        status, detail = api({"allowed_h": "nan", "allowed_usd": 1})
        self.assertEqual(status, 400)
        self.assertIn("allowed_h", detail)
        budget = self.store.get_item("item-budget-bad").spec["budget"]
        self.assertEqual((budget["allowed_h"], budget["allowed_usd"]), (12.0, 3.0))

        # The board form shows the field-named refusal on the item card.
        response = self.client.post(
            "/board/items/item-budget-bad/budget/",
            {"allowed_h": "-2", "allowed_usd": "1"},
        )
        self.assertEqual(response.status_code, 200)
        refusal = response.content.decode("utf-8")
        self.assertIn("allowed_h", refusal)

        # A non-number never reaches the API and is named on the same card.
        response = self.client.post(
            "/board/items/item-budget-bad/budget/",
            {"allowed_h": "abc", "allowed_usd": "1"},
        )
        self.assertIn("allowed_h must be a number", response.content.decode("utf-8"))

    def test_budget_mutation_control_removes_the_write(self) -> None:
        self.store.create_item(
            kind="model",
            title="budget mutation",
            item_id="item-budget-mut",
            stage="fit_assessment",
            status="queued",
        )
        unchanged = self.store.get_item("item-budget-mut")
        with mock.patch.object(self.store, "set_item_budget", return_value=unchanged):
            response = self.client.post(
                "/board/items/item-budget-mut/budget/",
                {"allowed_h": "9", "allowed_usd": "7"},
            )
        self.assertEqual(response.status_code, 200)
        item = self.store.get_item("item-budget-mut")
        self.assertEqual(
            (item.spec["budget"]["allowed_h"], item.spec["budget"]["allowed_usd"]),
            (12.0, 3.0),
            "the round trip must depend on the write",
        )
        events = [
            event
            for event in self.store.list_recent_events(entity_type="item", entity_id="item-budget-mut")
            if event.event_type == "item.budget_set"
        ]
        self.assertEqual(events, [])

    def _delegated_article(self, gate_id: str) -> tuple[str, str]:
        body = self.client.get("/board/gates/").content.decode("utf-8")
        marker = f'id="gate-{gate_id}"'
        start = body.index(marker)
        return body, body[start : body.index("</article>", start)]

    def test_delegated_label_tracks_the_holder_state_not_the_support_id(self) -> None:
        self._seed_delegated_holder("gate-holder-running", "running")
        self._seed_delegated_holder(
            "gate-holder-blocked", "blocked", last_error_sig="image pull failed"
        )
        self._seed_delegated_holder("gate-holder-done", "done", stage="done")
        self._seed_delegated_holder(
            "gate-holder-waiting",
            "queued",
            handling_state="waiting",
            waiting_reason="waiting for the daemon deploy",
        )
        for gate_id, expected in (
            ("gate-holder-running", "Delegated · running since "),
            ("gate-holder-blocked", "Delegated · blocked: image pull failed"),
            ("gate-holder-done", "Delegated · done"),
            ("gate-holder-waiting", "Delegated · waiting for the daemon deploy"),
        ):
            _body, article = self._delegated_article(gate_id)
            self.assertIn(expected, article)
            self.assertNotIn("in flight", article)
            self.assertIn(f"gate-{gate_id}", article)
            self.assertIn("Age", article)
        _body, waiting = self._delegated_article("gate-holder-waiting")
        self.assertNotIn("Delegated · queued", waiting)

    def _seed_delegated_support_state(
        self,
        tag: str,
        *,
        item_status: str,
        handling_state: str,
        holder_status: str = "queued",
        holder_error: str = "",
        last_update: str = "",
        waiting_reason: str = "",
        stage: str = "authoring",
        holder_stage: str = "authoring",
    ) -> str:
        title = f"delegated state {tag}"
        self.store.create_item(
            kind="model",
            title=title,
            item_id=f"item-delegated-state-{tag}",
            track="support",
            stage=stage,
            status=item_status,
            spec={
                "delegation": {
                    "gate_type": "ship_or_retire",
                    "origin": "owner_other",
                    "source_gate_id": "gate-source",
                    "source_item_id": "item-source",
                    "tier": 2,
                }
            },
        )
        self.store.create_item(
            kind="model",
            title=f"delegated holder {tag}",
            item_id=f"item-delegated-holder-{tag}",
            track="support",
            stage=holder_stage,
            status=holder_status,
        )
        if holder_error:
            self.store.update_item(
                f"item-delegated-holder-{tag}", actor="test", last_error_sig=holder_error
            )
        updates = (
            [{"at": "2026-12-07T03:44:00Z", "stage": "verifying", "tier": 2, "text": last_update}]
            if last_update
            else []
        )
        self.store.open_gate(
            f"item-delegated-state-{tag}",
            "failure_triage",
            f"verifying failed for {title}",
            gate_id=f"gate-delegated-state-{tag}",
            actor="system",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": handling_state,
                    "tier": 2,
                    "support_item_id": f"item-delegated-holder-{tag}",
                    "waiting_reason": waiting_reason,
                    "updated_at": "2026-12-07T03:44:00Z",
                },
                "agent_updates": updates,
            },
        )
        return title

    def _support_badge(self, tag: str) -> tuple[str, str]:
        import re

        body = self.client.get("/board/support/").content.decode("utf-8")
        wanted = f"delegated state {tag}"
        for article in re.findall(r"<article.*?</article>", body, re.S):
            title = re.search(r'card-title">([^<]+)</h3>', article)
            if title and title.group(1).strip() == wanted:
                badge = re.search(r'status-indicator">([^<]+)</span>', article)
                self.assertIsNotNone(badge)
                return article, badge.group(1).strip()
        self.fail(f"no support card titled {wanted}")

    def _support_status_sentence(self, tag: str) -> tuple[str, str]:
        import re

        article, badge = self._support_badge(tag)
        status = re.search(
            r'card-state"><strong>Status:</strong> (.*?)</p>', article, re.S
        )
        self.assertIsNotNone(status)
        return badge, " ".join(status.group(1).split())

    def test_long_holder_reason_reads_as_one_clean_sentence(self) -> None:
        import re

        reason = (
            "verifying failed for Technical support: Mistral-Multimodal-Embed-1B: "
            "author a transformers script arm for the custom-code dual encoder: "
            "boot_verdict=preflight_failed, oom_verdict=unknown (triage escalation: agent)"
        )
        title = "clean sentence holder"
        self.store.create_item(
            kind="model",
            title=title,
            item_id="item-clean-sentence-holder",
            track="support",
            stage="verifying",
            status="blocked",
        )
        self.store.open_gate(
            "item-clean-sentence-holder",
            "failure_triage",
            reason,
            gate_id="gate-clean-sentence",
            actor="system",
            details={
                "support_class": "technical",
                "agent_handling": {
                    "state": "waiting",
                    "tier": 2,
                    "waiting_reason": reason,
                },
            },
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        article = next(
            block
            for block in re.findall(r"<article.*?</article>", body, re.S)
            if re.search(rf'card-title">{re.escape(title)}<', block)
        )
        status = re.search(r'card-state"><strong>Status:</strong> (.*?)</p>', article, re.S)
        self.assertIsNotNone(status)
        sentence = " ".join(status.group(1).split())
        self.assertTrue(
            sentence.startswith(
                "The factory is handling this support task on the verification step; "
                "the holder is blocked; reason:"
            ),
            sentence,
        )
        self.assertNotIn("it is waiting for", sentence)
        self.assertNotIn("waiting for verifying failed", sentence)
        self.assertTrue(sentence.endswith("…"))
        self.assertIn("verifying failed for Technical support", sentence)

    def test_cleared_handling_state_renders_the_real_badge(self) -> None:
        self._seed_delegated_support_state(
            "cleared",
            item_status="blocked",
            handling_state="",
            holder_status="queued",
            last_update="verifying | waiting for the daemon deploy",
        )
        article, badge = self._support_badge("cleared")
        self.assertTrue(badge.startswith("Queued · position "), badge)
        self.assertNotIn("Waiting", badge)
        self.assertIn("Last attempt:", article)
        import re

        status = re.search(
            r'card-state"><strong>Status:</strong> (.*?)</p>', article, re.S
        )
        self.assertIsNotNone(status)
        self.assertNotIn("waiting for the daemon deploy", status.group(1))

    def test_badge_and_sentence_agree_and_never_claim_unrun_work(self) -> None:
        import re

        self._seed_delegated_support_state(
            "invariant-queued",
            item_status="queued",
            handling_state="active",
            holder_status="queued",
        )
        long_reason = (
            "verifying failed for Technical support: Mistral-Multimodal-Embed-1B: "
            "author a transformers script arm for the custom-code dual encoder: "
            "boot_verdict=preflight_failed, oom_verdict=unknown (triage escalation: agent)"
        )
        title = "invariant technical holder"
        self.store.create_item(
            kind="model",
            title=title,
            item_id="item-invariant-technical-holder",
            track="support",
            stage="verifying",
            status="blocked",
        )
        self.store.open_gate(
            "item-invariant-technical-holder",
            "failure_triage",
            long_reason,
            gate_id="gate-invariant-technical",
            actor="system",
            details={
                "support_class": "technical",
                "agent_handling": {"state": "waiting", "tier": 2},
            },
        )
        body = self.client.get("/board/support/").content.decode("utf-8")

        def article_for(card_title: str) -> tuple[str, str, str]:
            block = next(
                item
                for item in re.findall(r"<article.*?</article>", body, re.S)
                if re.search(rf'card-title">{re.escape(card_title)}<', item)
            )
            badge = re.search(r'status-indicator">([^<]+)</span>', block)
            status = re.search(
                r'card-state"><strong>Status:</strong> (.*?)</p>', block, re.S
            )
            self.assertIsNotNone(badge)
            self.assertIsNotNone(status)
            return badge.group(1).strip(), " ".join(status.group(1).split()), block

        queued_badge, queued_sentence, queued_block = article_for(
            "delegated state invariant-queued"
        )
        self.assertTrue(queued_badge.startswith("Queued · position "), queued_badge)
        self.assertIn("queued", queued_sentence.lower())
        self.assertNotIn("working", queued_sentence.lower())
        self.assertNotIn("working now", queued_block)
        self.assertIn("Needs:", queued_block)
        technical_badge, technical_sentence, technical_block = article_for(title)
        self.assertTrue(technical_badge.startswith("Blocked"), technical_badge)
        self.assertIn("blocked", technical_sentence.lower())
        self.assertNotIn("working", technical_sentence.lower())
        self.assertNotIn("working now", technical_block)
        self.assertIn("Needs: its own technical escalation to clear.", technical_block)
        self.assertNotIn("it is waiting for", technical_sentence)
        self.assertTrue(technical_sentence.endswith("…"))

        self.store.create_item(
            kind="model",
            title="running holder",
            item_id="item-running-holder",
            track="support",
            stage="verifying",
            status="running",
        )
        self.store.create_stage_run(
            item_id="item-running-holder",
            stage="verifying",
            attempt=1,
            runner_kind="omp",
            run_id="run-running-holder",
        )
        body = self.client.get("/board/support/").content.decode("utf-8")
        _, _, running_block = article_for("running holder")
        self.assertIn("the agent is working on this now", running_block)

    def test_delegated_support_badge_follows_handling_state(self) -> None:
        waiting = self._seed_delegated_support_state(
            "waiting",
            item_status="blocked",
            handling_state="waiting",
            last_update="verifying | waiting for the daemon deploy",
        )
        running = self._seed_delegated_support_state(
            "running", item_status="queued", handling_state="active", holder_status="running"
        )
        blocked = self._seed_delegated_support_state(
            "blocked",
            item_status="blocked",
            handling_state="active",
            holder_status="blocked",
            holder_error="preflight failed on port 8010",
        )
        done = self._seed_delegated_support_state(
            "done",
            item_status="blocked",
            handling_state="active",
            holder_status="done",
            holder_stage="done",
        )
        queued = self._seed_delegated_support_state(
            "queued", item_status="queued", handling_state="active", holder_status="queued"
        )
        article, badge = self._support_badge("waiting")
        self.assertEqual(badge, "Waiting · the daemon deploy")
        self.assertNotIn("Blocked", badge)
        self.assertNotIn("in flight", article)
        self.assertNotIn("Blocked · blocked", article)
        self.assertIn(">Status<", article)
        self.assertIn("blocked", article)  # raw status stays in the detail table
        _article, badge = self._support_badge("running")
        self.assertTrue(badge.startswith("Running · since "))
        _article, badge = self._support_badge("blocked")
        self.assertEqual(badge, "Blocked · preflight failed on port 8010")
        _article, badge = self._support_badge("done")
        self.assertEqual(badge, "Done")
        _article, badge = self._support_badge("queued")
        self.assertTrue(badge.startswith("Queued · position "))

    def test_troubleshooting_lane_and_stop_action(self) -> None:
        self.store.create_item(
            kind="model",
            title="t9 triage item",
            item_id="item-triage",
            stage="fit_assessment",
            status="queued",
        )
        self.store.transition_item(
            "item-triage", to_status="running", expected_status="queued"
        )
        self.store.transition_item(
            "item-triage", to_status="troubleshooting", expected_status="running"
        )
        self.store.append_event(
            "item",
            "item-triage",
            "troubleshooting.started",
            actor="triage-agent",
            payload={"attempt": 1},
        )
        graph = self.client.get("/board/graph/").json()
        node = next(n for n in graph["nodes"] if n["id"] == "item-triage")
        self.assertEqual(node["status"], "troubleshooting")
        self.assertEqual(node["troubleshooting_attempts"], 1)

        response = self.client.post(
            "/board/items/item-triage/action/",
            {"action": "stop-troubleshooting", "reason": "operator takes over"},
        )
        self.assertEqual(response.status_code, 302)
        gate = self.store.list_gates(item_id="item-triage")[0]
        self.assertEqual(gate.details["origin"], "operator")
        from autofactory.webdjango import cards

        card = cards.gate_card(gate.to_dict(), "owner")
        by_label = {row["label"]: row["value"] for row in card["fields"]}
        self.assertEqual(by_label.get("Requested by"), "you")
        self.assertIn("operator takes over", json.dumps(card))

    def test_graph_json_matches_api(self) -> None:
        response = self.client.get("/board/graph/")
        self.assertEqual(response.status_code, 200)
        graph = response.json()
        api_graph = self.api.get_graph()
        self.assertEqual(
            [node["id"] for node in api_graph["nodes"]],
            sorted(node["id"] for node in api_graph["nodes"]),
        )
        self.assertEqual(
            [(e["blocker_id"], e["blocked_id"], e["kind"]) for e in api_graph["edges"]],
            sorted((e["blocker_id"], e["blocked_id"], e["kind"]) for e in api_graph["edges"]),
        )
        self.assertEqual(graph["edges"], api_graph["edges"])
        for node in graph["nodes"]:
            self.assertIn("card", node)
            self.assertEqual(node["card"]["title"] or node["id"], node["card"]["title"] or node["id"])
        stripped = [{key: value for key, value in node.items() if key != "card"} for node in graph["nodes"]]
        self.assertEqual(stripped, api_graph["nodes"])

    def test_decorating_the_graph_copies_nodes_instead_of_mutating_the_snapshot(self) -> None:
        from autofactory.webdjango.views import _decorate_graph

        graph = self.api.get_graph()
        decorated = _decorate_graph(graph)
        self.assertIsNot(decorated, graph)
        self.assertTrue(decorated["nodes"])
        for node in decorated["nodes"]:
            self.assertIn("card", node)
        for node in self.api.get_graph()["nodes"]:
            self.assertNotIn("card", node)

    def test_board_embeds_readiness_and_serves_state_css(self) -> None:
        body = self.client.get("/board/").content.decode("utf-8")
        match = re.search(
            r'<script id="board-graph-data" type="application/json">(.*?)</script>', body, re.S
        )
        self.assertIsNotNone(match)
        graph = json.loads(match.group(1))
        item_nodes = [node for node in graph["nodes"] if node.get("kind") == "item"]
        self.assertTrue(item_nodes)
        for node in item_nodes:
            self.assertIn(node["readiness"], {"blocked", "ready", "shippable", "shipped"})

        css = b"".join(
            self.client.get("/static/app.css", streaming=True).streaming_content
        ).decode("utf-8")
        for state in ("blocked", "ready", "shippable", "shipped"):
            self.assertIn(f'.graph-node[data-work-state="{state}"] .graph-state-bar', css)
        self.assertRegex(css, r"\.graph-box\s*\{[^}]*max-height:")

    def test_item_create_valid_and_blank(self) -> None:
        before = {item.id for item in self.store.list_items()}
        response = self.client.post(
            "/board/items/create/", self._item_payload("t9 created item")
        )
        self.assertEqual(response.status_code, 302)
        created = [item for item in self.store.list_items() if item.title == "t9 created item"]
        self.assertEqual(len(created), 1)
        self.assertNotIn(created[0].id, before)

        blank = self.client.post(
            "/board/items/create/", self._item_payload("   ")
        )
        self.assertEqual(blank.status_code, 400)
        self.assertFalse(
            [item for item in self.store.list_items() if not item.title.strip()]
        )

    def test_gate_approve(self) -> None:
        item = self.store.create_item(
            kind="model",
            title="t9 gate item",
            item_id="item-gate",
            stage="fit_assessment",
            status="queued",
        )
        gate = self.store.open_gate(
            item.id, "post_fit", "t9 approve gate", gate_id="gate-approve", actor="operator"
        )
        response = self.client.post(
            f"/board/gates/{gate.id}/decide/",
            {"decision": "approve", "note": "t9 ok", "next": "/board/gates/"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.store.get_gate(gate.id).status, GateStatus.APPROVED)

    def test_ship_or_retire_gate_labels_and_decisions(self) -> None:
        item = self.store.create_item(
            kind="model",
            title="t9 ship-retire item",
            item_id="item-ship-retire",
            stage="inclusion_assessment",
            status="queued",
        )
        gate = self.store.open_gate(
            item.id,
            "ship_or_retire",
            "t9 ship or retire gate",
            gate_id="gate-ship-retire",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "cutover",
                "decision_kind": "cutover",
                "recommendation": "ship",
                "summary": "fast",
                "question": "Ship or retire?",
            },
        )
        other = self.store.create_item(
            kind="model",
            title="t9 license item",
            item_id="item-post-fit-label",
            stage="fit_assessment",
            status="queued",
        )
        self.store.open_gate(
            other.id,
            "license_unlock",
            "t9 license label gate",
            gate_id="gate-post-fit-label",
            actor="operator",
            details={
                "support_class": "owner",
                "boundary": "license",
                "decision_kind": "license",
                "question": "Accept the license?",
            },
        )
        body = self.client.get("/board/gates/").content.decode("utf-8")
        cards = body.split('<article class="card ')
        ship_card = next(card for card in cards if "t9 ship or retire gate" in card)
        self.assertIn(">ship<", ship_card)
        self.assertIn(">retire<", ship_card)
        # Negative control: the pre-change template rendered these three.
        for label in ("approve", "reject", "defer"):
            self.assertNotIn(f">{label}<", ship_card)
        fit_card = next(card for card in cards if "t9 license label gate" in card)
        for label in ("approve", "reject", "defer"):
            self.assertIn(f">{label}<", fit_card)

        response = self.client.post(
            f"/board/gates/{gate.id}/decide/",
            {"decision": "ship", "note": "t9 ship", "next": "/board/gates/"},
        )
        self.assertEqual(response.status_code, 302)
        resolved = self.store.get_gate(gate.id)
        self.assertEqual(resolved.status, GateStatus.APPROVED)
        self.assertEqual(resolved.details["recommendation"], "ship")
        queued = self.store.get_item(item.id)
        self.assertEqual(queued.stage.value, "inclusion_assessment")
        self.assertEqual(queued.status.value, "queued")

        retire_item = self.store.create_item(
            kind="model",
            title="t9 retire item",
            item_id="item-retire",
            stage="inclusion_assessment",
            status="queued",
        )
        retire_gate = self.store.open_gate(
            retire_item.id,
            "ship_or_retire",
            "t9 retire gate",
            gate_id="gate-retire",
            actor="operator",
            details={"recommendation": "ship", "summary": "slow"},
        )
        response = self.client.post(
            f"/board/gates/{retire_gate.id}/decide/",
            {"decision": "retire", "next": "/board/gates/"},
        )
        self.assertEqual(response.status_code, 302)
        retired = self.store.get_gate(retire_gate.id)
        self.assertEqual(retired.status, GateStatus.APPROVED)
        self.assertEqual(retired.details["recommendation"], "retire")

    def test_lease_reserve_release_and_fence_control(self) -> None:
        reserve = self.client.post(
            "/board/leases/create/",
            {
                "node_ids": "node-33",
                "holder": "t9",
                "ttl_s": "3600",
                "reason": "t9 reserve",
                "next": "/board/fleet/",
            },
        )
        self.assertEqual(reserve.status_code, 302)
        leases = [
            lease
            for lease in self.store.list_leases(include_released=False)
            if not lease.permanent and "node-33" in lease.node_ids
        ]
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0].origin, "operator")
        reservation = next(
            row for row in self.store.list_reservations()
            if "node-33" in row.node_ids
        )
        self.assertEqual(reservation.origin, "operator")
        release = self.client.post(
            f"/board/leases/{leases[0].id}/release/", {"reason": "t9 release"}
        )
        self.assertEqual(release.status_code, 302)
        self.assertNotEqual(self.store.get_lease(leases[0].id).released_at, "")

        fence = self.client.post(
            "/board/fences/create/",
            {
                "node_ids": "node-32",
                "workload": "production-serve",
                "reason": "t9 fence",
                "next": "/board/fleet/",
            },
        )
        self.assertEqual(fence.status_code, 302)
        fenced = [
            lease
            for lease in self.store.list_leases(include_released=False)
            if lease.permanent and "node-32" in lease.node_ids
        ]
        self.assertEqual(len(fenced), 1)
        self.assertEqual(fenced[0].origin, "operator")
        self.assertEqual(
            self.store._conn().execute(
                "SELECT COUNT(*) FROM operator_tokens WHERE used_at = ''"
            ).fetchone()[0],
            0,
            "every web-minted operator token was consumed",
        )

        denied = self.client.post(
            "/board/leases/create/",
            {"node_ids": "node-32", "holder": "t9", "ttl_s": "3600", "reason": "t9 denied"},
        )
        self.assertEqual(denied.status_code, 400)
        self.assertIn("fenced", denied.content.decode("utf-8"))
        self.assertFalse(
            [
                lease
                for lease in self.store.list_leases(include_released=False)
                if not lease.permanent and "node-32" in lease.node_ids
            ]
        )

        unfence = self.client.post(f"/board/fences/{fenced[0].id}/unfence/", {})
        self.assertEqual(unfence.status_code, 302)
        self.assertNotEqual(self.store.get_lease(fenced[0].id).released_at, "")

    def test_csrf_enforced(self) -> None:
        from django.test import Client

        response = Client(enforce_csrf_checks=True).post(
            "/board/items/create/", self._item_payload("t9 csrf item")
        )
        self.assertEqual(response.status_code, 403)

    @staticmethod
    def _stream_body(response) -> str:
        content = response.streaming_content
        if hasattr(content, "__aiter__"):

            async def _drain(iterator) -> bytes:
                return b"".join([chunk async for chunk in iterator])

            return asyncio.run(_drain(content)).decode("utf-8")
        return b"".join(content).decode("utf-8")

    def test_events_once_frame(self) -> None:
        events = self.store.list_events(limit=1000)
        after = events[-1].id if events else 0
        created = self.client.post(
            "/board/items/create/", self._item_payload("t9 event item")
        )
        self.assertEqual(created.status_code, 302)
        response = self.client.get(
            f"/board/events/?once=1&after_id={after}", streaming=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn('"event_type": "item.created"', self._stream_body(response))

    def test_board_events_fresh_stream_skips_history(self) -> None:
        # A page load sends no cursor; replaying the whole log made every
        # navigation re-fetch the page and graph for events it discards.
        response = self.client.get("/board/events/?once=1", streaming=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._stream_body(response), ": connected\n\n")

    def test_root_lands_on_the_board(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/board/")

    def test_static_assets_from_finders(self) -> None:
        from django.conf import settings as django_settings

        self.assertTrue(django_settings.WHITENOISE_USE_FINDERS)
        self.assertFalse(getattr(django_settings, "STATIC_ROOT", None))
        for asset in (
            "/static/app.css",
            "/static/graph.js",
            "/static/board-dagr.js",
            "/static/live-view.js",
            "/static/vendor/dagr/dagr-graph/dist/index.js",
            "/static/vendor/dagr/dagr-layout/dist/index.js",
        ):
            with self.subTest(asset=asset):
                response = self.client.get(asset, streaming=True)
                self.assertEqual(response.status_code, 200)
                self.assertGreater(len(b"".join(response.streaming_content)), 0)
        # The stdlib UI shell is gone; nothing in the served tree may resurrect it.
        for deleted in ("/static/app.js", "/static/index.html"):
            with self.subTest(deleted=deleted):
                self.assertEqual(self.client.get(deleted).status_code, 404)
        for probe in ("/static/../settings.py", "/static/%2e%2e/settings.py"):
            with self.subTest(probe=probe):
                self.assertIn(self.client.get(probe).status_code, {400, 403, 404})


    def test_an_unknown_board_route_answers_json_instead_of_a_page(self) -> None:
        response = self.client.post("/board/this-route-does-not-exist/", {})
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response["Content-Type"].startswith("application/json"))
        payload = response.json()
        self.assertEqual(payload["error"], "route_not_found")
        self.assertIn("POST /board/this-route-does-not-exist/", payload["detail"])
        self.assertIn("deployed_head", payload)
        self.assertIn("different build", payload["hint"])

    def test_an_existing_board_route_keeps_its_page_answer(self) -> None:
        response = self.client.get("/board/discovery/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response["Content-Type"])

    def test_the_discovery_handler_names_the_request_url_on_a_non_json_answer(self) -> None:
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        self.assertIn("non-JSON body", page)
        self.assertIn("form.action", page)
        self.assertIn(
            "this board is from a different build than the server; reload", page
        )

    def test_a_build_stamp_mismatch_renders_the_banner_and_a_match_hides_it(self) -> None:
        stale = self.client.get("/board/", HTTP_X_BOARD_BUILD="deadbeef")
        html = stale.content.decode("utf-8")
        self.assertIn("page build deadbeef, server build", html)
        server = stale["X-Board-Build"]
        self.assertTrue(server)
        current = self.client.get("/board/", HTTP_X_BOARD_BUILD=server)
        body = current.content.decode("utf-8")
        self.assertNotIn("page build deadbeef", body)
        self.assertIn('id="build-mismatch-badge"', body)


FIXED_ISO = "2026-01-01T00:00:00.000000Z"
FIXED_TIME = 1767225600.0
SHIPPED_ISO = "2099-01-01T00:00:00.000000Z"

# The 40-endpoint contract (docs/ARCHITECTURE.md operator surface parity), with
# (method, path, JSON body, seed a dependency, is an SSE route).
PARITY_ROUTES = [
    ("GET", "/api/status", None, False, False),
    ("GET", "/api/events/recent", None, False, False),
    ("POST", "/api/events/prune", {"dry_run": True, "progress_days": 1}, False, False),
    ("GET", "/api/events?once=1", None, False, True),
    ("GET", "/api/items", None, False, False),
    ("POST", "/api/items", {"title": "parity item", "model_repo": "org/parity"}, False, False),
    ("GET", "/api/items/item-a", None, False, False),
    ("PATCH", "/api/items/item-a", {"priority_tier": 3}, False, False),
    ("POST", "/api/items/item-a/retry", {}, False, False),
    ("POST", "/api/items/item-a/park", {}, False, False),
    ("POST", "/api/items/item-a/cancel", {}, False, False),
    ("POST", "/api/items/item-a/retest", {}, False, False),
    ("POST", "/api/items/support-a/advance", {}, False, False),
    (
        "POST",
        "/api/items/item-a/reassess",
        {"track": "support", "stage": "researching"},
        False,
        False,
    ),
    ("POST", "/api/items/disc-a/promote", {}, False, False),
    ("GET", "/api/shipped", None, False, False),
    ("GET", "/api/storage", None, False, False),
    ("GET", "/api/lanes", None, False, False),
    ("POST", "/api/lanes", {"name": "parity-lane"}, False, False),
    ("GET", "/api/graph", None, False, False),
    (
        "POST",
        "/api/dependencies",
        {"blocker_id": "item-b", "blocked_id": "item-a"},
        False,
        False,
    ),
    (
        "DELETE",
        "/api/dependencies",
        {"blocker_id": "item-b", "blocked_id": "item-a"},
        True,
        False,
    ),
    ("GET", "/api/gates", None, False, False),
    ("GET", "/api/gates/gate-a", None, False, False),
    ("POST", "/api/gates/gate-a/approve", {"actor": "operator"}, False, False),
    ("POST", "/api/gates/gate-a/reject", {"actor": "operator"}, False, False),
    ("POST", "/api/gates/gate-a/defer", {"actor": "operator"}, False, False),
    ("GET", "/api/fleet", None, False, False),
    ("POST", "/api/fleet/probe", {}, False, False),
    (
        "POST",
        "/api/leases",
        {"node_ids": ["node-33"], "holder": "parity", "ttl_s": 600, "reason": "parity"},
        False,
        False,
    ),
    ("DELETE", "/api/leases/lease-a", {"reason": "parity release"}, False, False),
    (
        "POST",
        "/api/fences",
        {"node_ids": ["node-34"], "workload": "parity", "reason": "parity fence"},
        False,
        False,
    ),
    (
        "DELETE",
        "/api/fences",
        {"lease_id": "fence-a", "reason": "parity unfence", "force": True},
        False,
        False,
    ),
    ("GET", "/api/receipts", None, False, False),
    ("GET", "/api/receipts/rcpt-a", None, False, False),
    ("GET", "/api/runs/run-a/log", None, False, False),
    ("POST", "/api/discovery/run", {"focus_hint": "parity"}, False, False),
    ("POST", "/api/scheduler/pause", {}, False, False),
    ("POST", "/api/scheduler/resume", {}, False, False),
    ("GET", "/api/logs", None, False, False),
    ("GET", "/api/logs/stream?lines=2&once=1", None, False, True),
    ("GET", "/api/prs", None, False, False),
    ("GET", "/api/export?format=md", None, False, False),
]



def _ensure_django() -> tuple[Path, Path]:
    """Configure Django once with stable temp DBs; return ``(factory_db, admin_db)``."""
    global _SETTINGS_ROOT
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "autofactory.webdjango.settings")
    from django.conf import settings as django_settings

    if not django_settings.configured:
        if _SETTINGS_ROOT is None:
            _SETTINGS_ROOT = Path(tempfile.mkdtemp(prefix="autofactory-webdjango-"))
        factory = _SETTINGS_ROOT / "factory.db"
        if not factory.is_file():
            db = FactoryDB(factory)
            db.initialize()
            db.close()
        os.environ["AUTOFACTORY_FACTORY_DB"] = str(factory)
        os.environ["AUTOFACTORY_ADMIN_DB"] = str(_SETTINGS_ROOT / "admin.db")
    import django

    django.setup()
    return Path(django_settings.FACTORY_DB_PATH), Path(django_settings.ADMIN_DB_PATH)


def _copy_db(source: Path, target: Path) -> None:
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


class _FrozenDateTime(datetime):
    """``datetime.now()`` at ``FIXED_TIME``.

    ``estimates`` projects open-run active clocks at ``datetime.now()``, which
    ``mock.patch("time.time")`` does not reach; two evaluations inside one
    frozen block would otherwise differ by the real milliseconds between them.
    """

    @classmethod
    def now(cls, tz=None):
        moment = datetime.fromtimestamp(FIXED_TIME, timezone.utc)
        return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)


@contextlib.contextmanager
def frozen_clock():
    patches = [
        mock.patch("autofactory.db.utc_now_iso", return_value=FIXED_ISO),
        mock.patch("autofactory.api.utc_now_iso", return_value=FIXED_ISO),
        mock.patch("autofactory.fleet.utc_now_iso", return_value=FIXED_ISO),
        mock.patch("autofactory.estimates.datetime", _FrozenDateTime),
        mock.patch("autofactory.db._new_id", side_effect=lambda prefix: f"{prefix}-fixed"),
        mock.patch("time.time", return_value=FIXED_TIME),
    ]
    for patch in patches:
        patch.start()
    try:
        yield
    finally:
        for patch in reversed(patches):
            patch.stop()


def _build_api(db: FactoryDB, *, log_path: Path) -> FactoryAPI:
    fleet = make_test_fleet_config()
    return FactoryAPI(
        db,
        lease_manager=LeaseManager(db, fleet, clock=lambda: FIXED_TIME),
        scheduler=FactoryScheduler(
            db,
            stage_handlers={stage: lambda _item: None for stage in REQUIRED_PIPELINE_STAGES},
        ),
        discovery_trigger=lambda focus: {
            "queued": True,
            "run_id": "disc-fixed",
            "event_id": 1,
            "focus_hint": focus,
        },
        log_path=log_path,
    )


def _seed_rows(db: FactoryDB, *, log_path: Path, dependency: bool) -> None:
    db.sync_nodes_from_fleet(make_test_fleet_config())
    db.create_lane("explore", actor="operator")
    db.create_item(
        kind="model",
        title="Parity item A",
        item_id="item-a",
        stage="fit_assessment",
        status="queued",
        model_repo="org/a",
    )
    db.create_item(
        kind="model",
        title="Parity item B",
        item_id="item-b",
        stage="fit_assessment",
        status="queued",
        model_repo="org/b",
        pr_branch="factory/item-b",
        pr_url="https://example.com/pr/1",
    )
    db.create_item(
        kind="model",
        title="Gate item",
        item_id="item-gate",
        stage="fit_assessment",
        status="queued",
    )
    db.create_item(
        kind="model",
        title="Support item",
        item_id="support-a",
        track="support",
        stage="researching",
        status="queued",
    )
    db.create_item(
        kind="model",
        title="Discovery item",
        item_id="disc-a",
        track="discovery",
        stage="intake_new",
        status="queued",
        source="discovery",
    )
    db.create_item(
        kind="model",
        title="Done item",
        item_id="item-done",
        stage="done",
        status="done",
    )
    conn = sqlite3.connect(db.db_path)
    try:
        conn.execute("UPDATE items SET shipped_at = ? WHERE id = 'item-done'", (SHIPPED_ISO,))
        conn.commit()
    finally:
        conn.close()
    db.open_gate("item-gate", "post_fit", "Parity gate", gate_id="gate-a", actor="operator")
    db.create_lease(
        holder="operator",
        purpose="manual",
        node_ids=["node-31"],
        lease_id="lease-a",
        reason="parity lease",
        expires_at=FIXED_TIME + 3600,
    )
    db.create_lease(
        holder="operator",
        purpose="fence",
        node_ids=["node-32"],
        lease_id="fence-a",
        permanent=True,
        workload="parity",
        reason="parity fence",
    )
    db.create_receipt(
        item_id="item-a",
        recipe_path="recipes/parity/recipe.yaml",
        hosts=["node-31"],
        boot_verdict="pass",
        receipt_dir=".scratch/parity",
        receipt_id="rcpt-a",
        measured=True,
    )
    db.create_stage_run(
        item_id="item-a",
        stage="fit_assessment",
        attempt=1,
        runner_kind="omp",
        run_id="run-a",
        log_path=str(log_path),
    )
    if dependency:
        db.add_dependency("item-b", "item-a")


def _seed_template(path: Path, *, log_path: Path, dependency: bool) -> None:
    db = FactoryDB(path)
    db.initialize()
    try:
        with frozen_clock():
            _seed_rows(db, log_path=log_path, dependency=dependency)
    finally:
        db.close()


class LiveDjangoServer:
    """Uvicorn on an ephemeral port, with the t10 lifespan wrapper active."""

    def __init__(self, app) -> None:
        import uvicorn

        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
        )
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> "LiveDjangoServer":
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 15.0
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.02)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10.0)
            self._thread = None


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class RouteParityTests(unittest.TestCase):
    """Every JSON endpoint returns the stdlib ``FactoryAPI`` bytes through ``api_view``."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._td = tempfile.TemporaryDirectory()
        cls.root = Path(cls._td.name)
        cls.log_path = cls.root / "autofactoryd.log"
        cls.log_path.write_text("line one\nline two\n", encoding="utf-8")
        _ensure_django()
        from django.test import override_settings

        cls._override = override_settings(ALLOWED_HOSTS=["testserver"])
        cls._override.enable()
        cls.templates = {}
        for dependency in (False, True):
            path = cls.root / f"template-{int(dependency)}.db"
            _seed_template(path, log_path=cls.log_path, dependency=dependency)
            cls.templates[dependency] = path

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        services.reset()
        cls._override.disable()
        cls._td.cleanup()
        super().tearDownClass()

    def setUp(self) -> None:
        from django.test import Client

        self.client = Client()

    def _stack(self, index: int, dependency: bool):
        path_a = self.root / f"row-{index}-a.db"
        path_b = self.root / f"row-{index}-b.db"
        _copy_db(self.templates[dependency], path_a)
        _copy_db(self.templates[dependency], path_b)
        db_a = FactoryDB(path_a)
        db_b = FactoryDB(path_b)
        return db_a, _build_api(db_a, log_path=self.log_path), db_b, _build_api(
            db_b, log_path=self.log_path
        )

    def test_all_40_routes_match_factory_api(self) -> None:
        from django.urls import resolve

        from autofactory.webdjango import services, views

        self.assertEqual(len(PARITY_ROUTES), 43)
        compared = 0
        for index, (method, path, body, dependency, is_sse) in enumerate(PARITY_ROUTES):
            with self.subTest(route=f"{method} {path}"):
                if is_sse:
                    self.assertIn(
                        resolve(path.split("?")[0]).func, {views.sse_events, views.logs_sse}
                    )
                    continue
                db_a, api_a, db_b, api_b = self._stack(index, dependency)
                services.configure(api_b)
                try:
                    with frozen_clock():
                        direct = api_a.handle(method, path, body)
                        kwargs = {}
                        if body is not None:
                            kwargs = {
                                "data": json.dumps(body),
                                "content_type": "application/json",
                            }
                        response = self.client.generic(method, path, **kwargs)
                    self.assertEqual(response.status_code, direct.status)
                    self.assertEqual(response.headers["Content-Type"], direct.content_type)
                    if path == "/api/status":
                        # open_fds/fd_soft_limit are process-local telemetry.
                        actual = json.loads(response.content)
                        expected = json.loads(direct.encode())
                        for key in ("open_fds", "fd_soft_limit"):
                            actual.pop(key, None)
                            expected.pop(key, None)
                        for payload in (actual, expected):
                            update = payload.get("update_pending")
                            if isinstance(update, dict):
                                update.pop("checked_at", None)
                        self.assertEqual(actual, expected)
                    else:
                        self.assertEqual(response.content, direct.encode())
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    compared += 1
                finally:
                    db_a.close()
                    db_b.close()
                    services.reset()
        self.assertEqual(compared, 41)

    def test_the_frozen_clock_reaches_the_estimates_clock(self) -> None:
        """The parity bytes must not depend on real milliseconds.

        An open run's active budget comes from its clock row, projected at
        ``estimates.datetime.now()``. ``frozen_clock`` pins that module and the
        seeded row gives the skewed clock a baseline to project from. This test
        proves both halves: the frozen instant is what the module sees, and the
        graph bytes really do move with that clock (so the parity assertion is
        not vacuous).
        """
        from autofactory import estimates

        with frozen_clock():
            first = estimates.datetime.now(timezone.utc)
            second = estimates.datetime.now(timezone.utc)
        self.assertEqual(first, second, "estimates.datetime.now is not frozen")
        self.assertEqual(first.timestamp(), FIXED_TIME)

        class Skewed(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = datetime.fromtimestamp(FIXED_TIME + 3600, timezone.utc)
                return moment.astimezone(tz) if tz else moment.replace(tzinfo=None)

        db_a, api_a, db_b, api_b = self._stack(91, False)
        try:
            # Open runs now count active seconds from their clock row, not wall
            # time. Seed the row at the frozen instant so the skewed estimates
            # clock projects active time from that baseline.
            from autofactory import active_time

            active_time.sync_open_runs(db_a, now=FIXED_TIME, eligible=True)
            with frozen_clock():
                frozen_bytes = api_a.handle("GET", "/api/graph").body
                # The graph is a published snapshot, so rebuild it under the
                # skewed clock before reading it back.
                with mock.patch("autofactory.estimates.datetime", Skewed):
                    api_a.refresh_board_snapshot()
                    skewed_bytes = api_a.handle("GET", "/api/graph").body
            self.assertNotEqual(
                frozen_bytes, skewed_bytes,
                "the graph bytes do not move with the estimates clock; the parity "
                "assertion would pass even if the freeze were missing",
            )
        finally:
            db_a.close()
            db_b.close()

    def test_bad_json_and_unknown_route_match_stdlib_bytes(self) -> None:
        from autofactory.webdjango import services

        db, api, stdlib_db, stdlib_api = self._stack(90, False)
        services.configure(api)
        server = FactoryTestServer(stdlib_api).start(background=True)
        try:
            with frozen_clock():
                request = urllib.request.Request(
                    f"{server.base_url}/api/items",
                    data=b"{",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(request, timeout=10) as response:
                        stdlib_body = response.read()
                        stdlib_status = response.status
                except urllib.error.HTTPError as exc:
                    stdlib_body = exc.read()
                    stdlib_status = exc.code
                django_response = self.client.generic(
                    "POST", "/api/items", data="{", content_type="application/json"
                )
                self.assertEqual(django_response.status_code, stdlib_status)
                self.assertEqual(django_response.content, stdlib_body)
                self.assertEqual(django_response.headers["Cache-Control"], "no-store")

                direct = stdlib_api.handle("GET", "/api/nope")
                response = self.client.get("/api/nope")
                self.assertEqual(response.status_code, direct.status)
                self.assertEqual(response.content, direct.encode())
        finally:
            server.stop()
            db.close()
            stdlib_db.close()
            services.reset()

    def test_api_posts_are_csrf_exempt(self) -> None:
        from django.test import Client

        from autofactory.webdjango import services

        db, api, other_db, _other_api = self._stack(92, False)
        services.configure(api)
        try:
            client = Client(enforce_csrf_checks=True)
            with frozen_clock():
                response = client.post(
                    "/api/items",
                    data=json.dumps({"title": "csrf-exempt item"}),
                    content_type="application/json",
                )
            self.assertEqual(response.status_code, 201)
            created = [item for item in db.list_items() if item.title == "csrf-exempt item"]
            self.assertEqual(len(created), 1)
        finally:
            db.close()
            other_db.close()
            services.reset()

    def test_conflict_route_matches(self) -> None:
        from autofactory.webdjango import services

        db_a, api_a, db_b, api_b = self._stack(91, True)
        services.configure(api_b)
        try:
            with frozen_clock():
                direct = api_a.handle(
                    "POST",
                    "/api/dependencies",
                    {"blocker_id": "item-a", "blocked_id": "item-b"},
                )
                response = self.client.generic(
                    "POST",
                    "/api/dependencies",
                    data=json.dumps({"blocker_id": "item-a", "blocked_id": "item-b"}),
                    content_type="application/json",
                )
            self.assertEqual(direct.status, 409)
            self.assertEqual(response.status_code, direct.status)
            self.assertEqual(response.content, direct.encode())
        finally:
            db_a.close()
            db_b.close()
            services.reset()


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class HealthzTests(unittest.TestCase):
    """``/healthz`` answers from the daemon runtime, never a bare settings-DB API."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._td = tempfile.TemporaryDirectory()
        cls.root = Path(cls._td.name)
        cls.repo_dir = cls.root / "repo"
        cls.repo_dir.mkdir()
        cls.store = FactoryDB(cls.root / "configured.db")
        cls.store.initialize()
        cls.settings_store = FactoryDB(cls.root / "settings.db")
        cls.settings_store.initialize()
        for index in range(3):
            cls.settings_store.create_item(
                kind="model",
                title=f"settings decoy {index}",
                item_id=f"item-settings-{index}",
                track="discovery",
                stage="intake_new",
                status="queued",
            )
        cls.scheduler = FactoryScheduler(
            cls.store,
            stage_handlers={stage: (lambda _item: None) for stage in REQUIRED_PIPELINE_STAGES},
            support_dispatch=True,
            support_handlers={stage: (lambda _item: None) for stage in SUPPORT_DISPATCH_STAGES},
        )
        cls.api = FactoryAPI(
            cls.store,
            scheduler=cls.scheduler,
            discovery_trigger=lambda focus: {"queued": True, "focus_hint": focus},
            repo_dir=cls.repo_dir,
            log_path=cls.root / "daemon.log",
        )
        _ensure_django()
        from django.test import Client, override_settings

        from autofactory.webdjango import views
        from autofactory.webdjango.asgi import create_application

        # The server's own wiring: one configured runtime, then Django on top of it.
        cls.app = create_application(api=cls.api)
        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"],
            FACTORY_DB_PATH=str(cls.root / "settings.db"),
        )
        cls._override.enable()
        views.get_factory_api.cache_clear()
        cls.client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services, views

        services.reset()
        views.get_factory_api.cache_clear()
        cls._override.disable()
        cls.store.close()
        cls.settings_store.close()
        cls._td.cleanup()
        super().tearDownClass()

    def test_healthz_reports_the_configured_runtime(self) -> None:
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        health = response.json()
        status = self.api.get_status()
        self.assertEqual(set(health), set(status))
        volatile = {"generated_at", "open_fds", "fd_soft_limit"}

        def stable(payload: dict) -> dict:
            out = {key: value for key, value in payload.items() if key not in volatile}
            update = out.get("update_pending")
            if isinstance(update, dict):
                out["update_pending"] = {
                    key: value for key, value in update.items() if key != "checked_at"
                }
            return out

        self.assertEqual(stable(health), stable(status))
        self.assertTrue(health["pipeline_ready"])
        self.assertEqual(health["missing_stage_handlers"], [])
        self.assertTrue(health["support_dispatch"])
        self.assertEqual(health["missing_support_handlers"], [])
        self.assertTrue(health["discovery_ready"])
        self.assertEqual(health["worktree"]["path"], str(self.repo_dir))
        # The settings DB holds three decoy items; only the runtime store may answer.
        self.assertEqual(health["total_items"], 0)

    def test_healthz_cannot_answer_without_a_configured_runtime(self) -> None:
        from django.test import Client, override_settings

        from autofactory.webdjango import services, views

        services.reset()
        views.get_factory_api.cache_clear()
        try:
            with override_settings(
                ALLOWED_HOSTS=["testserver"],
                FACTORY_DB_PATH=str(self.root / "absent.db"),
            ):
                response = Client(raise_request_exception=False).get("/healthz")
            self.assertEqual(response.status_code, 500)
        finally:
            services.configure(self.api)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class SseParityTests(unittest.TestCase):
    """Live uvicorn frames must equal the stdlib fixture's, byte for byte."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._td = tempfile.TemporaryDirectory()
        cls.root = Path(cls._td.name)
        cls.factory_path = cls.root / "factory.db"
        cls.log_path = cls.root / "autofactoryd.log"
        cls.log_path.write_text("first\nsecond\nthird\nfourth\n", encoding="utf-8")
        cls.db = FactoryDB(cls.factory_path)
        cls.db.initialize()
        cls.db.sync_nodes_from_fleet(make_test_fleet_config())
        cls.api = FactoryAPI(cls.db, log_path=cls.log_path)
        with frozen_clock():
            cls.db.append_event(
                "discovery",
                "disc-a",
                "discovery.started",
                actor="discovery",
                payload={"focus_hint": "vision"},
            )
            cls.db.append_event(
                "discovery",
                "disc-a",
                "discovery.progress",
                actor="discovery",
                payload={"line": "scanning"},
            )
            cls.db.append_event("item", "item-x", "item.created", payload={"title": "x"})
        cls.events = cls.db.list_events(limit=100)
        _ensure_django()
        from autofactory.webdjango.asgi import create_application

        cls.stdlib = FactoryTestServer(cls.api).start(background=True)
        cls.django = LiveDjangoServer(create_application(api=cls.api)).start()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        cls.django.stop()
        cls.stdlib.stop()
        services.reset()
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def _fetch(self, base: str, path: str, *, headers=None) -> tuple[int, bytes]:
        request = urllib.request.Request(f"{base}{path}", headers=headers or {})
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, response.read()

    def test_event_frames_and_message_tick_match(self) -> None:
        path = "/api/events?once=1&after_id=0"
        stdlib = self._fetch(self.stdlib.base_url, path)
        django = self._fetch(self.django.base_url, path)
        self.assertEqual(stdlib, django)
        status, body = django
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(b": connected\n\n"))
        # The class's store is live: an earlier test may have appended an event.
        events = self.api.db.list_events(limit=100)
        self.assertEqual(body.count(b"event: message\n"), len(events))
        first = events[0]
        self.assertIn(
            f"id: {first.id}\nevent: {first.event_type}\ndata: ".encode(), body
        )
        self.assertIn(
            f'"id": {first.id}, "type": "{first.event_type}"'.encode(), body
        )

    def test_last_event_id_header_and_filters_match(self) -> None:
        first = self.events[0]
        cases = [
            (f"/api/events?once=1&after_id={first.id}", None),
            ("/api/events?once=1&entity_type=discovery", None),
            ("/api/events?once=1&entity_type=discovery&entity_id=disc-a", None),
            ("/api/events?once=1", {"Last-Event-ID": str(first.id)}),
        ]
        for path, headers in cases:
            with self.subTest(path=path, headers=headers):
                self.assertEqual(
                    self._fetch(self.stdlib.base_url, path, headers=headers),
                    self._fetch(self.django.base_url, path, headers=headers),
                )
        _, filtered = self._fetch(
            self.django.base_url, "/api/events?once=1&entity_type=discovery"
        )
        self.assertNotIn(b"event: item.created", filtered)

    def test_once_with_no_new_events_is_heartbeat_only(self) -> None:
        path = f"/api/events?once=1&after_id={self.api.db.latest_event_id()}"
        stdlib = self._fetch(self.stdlib.base_url, path)
        django = self._fetch(self.django.base_url, path)
        self.assertEqual(stdlib, django)
        self.assertEqual(django[1], b": connected\n\n")

    def test_board_events_streams_promptly_under_asgi(self) -> None:
        # A sync generator would be drained by Django's ``sync_to_async(list)``
        # and deliver zero bytes here; the async view must flush as it goes.
        self.api.db.append_event(
            "item", "sse-live", "item.created", payload={"live": True}
        )
        request = urllib.request.Request(
            f"{self.django.base_url}/board/events/?after_id=0"
        )
        body = b""
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                line = response.readline()
                if not line:
                    break
                body += line
                if b": connected" in body and b"data: " in body:
                    break
        self.assertIn(b": connected\n\n", body)
        self.assertIn(b"\ndata: ", body)

    def test_logs_stream_named_frames_and_clamp_match(self) -> None:
        for query in ("lines=2", "lines=0", "lines=999999", "lines=abc"):
            with self.subTest(query=query):
                path = f"/api/logs/stream?once=1&{query}"
                stdlib = self._fetch(self.stdlib.base_url, path)
                django = self._fetch(self.django.base_url, path)
                self.assertEqual(stdlib, django)
                self.assertIn(b"event: log", django[1])
                self.assertNotIn(b"event: message", django[1])


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class AsgiStreamingWarningTests(unittest.TestCase):
    """No streaming route may reach Django's ASGI handler with a sync iterator.

    ``/static/`` is answered by WhiteNoise with a blocking ``FileResponse``;
    before the fix Django mapped it with "StreamingHttpResponse must consume
    synchronous iterators" once per process. The SSE routes are async generators.
    """

    SYNC_WARNING = "must consume synchronous iterators"

    @classmethod
    def setUpClass(cls) -> None:
        from django.test import override_settings

        from autofactory.webdjango import services

        super().setUpClass()
        _ensure_django()
        cls._td = tempfile.TemporaryDirectory()
        root = Path(cls._td.name)
        cls.db = FactoryDB(root / "factory.db")
        cls.db.initialize()
        cls.log_path = root / "daemon.log"
        cls.log_path.write_text("first\n", encoding="utf-8")
        services.configure(FactoryAPI(cls.db, log_path=cls.log_path))
        cls._override = override_settings(ALLOWED_HOSTS=["testserver"])
        cls._override.enable()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        cls._override.disable()
        services.reset()
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def _drive(self, cases):
        from django.core.handlers.asgi import ASGIHandler

        async def request(handler, path: str, query: bytes):
            sent: list[dict] = []
            calls = {"n": 0}

            async def receive():
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"type": "http.request", "body": b"", "more_body": False}
                await asyncio.Event().wait()  # cancelled when the response ends

            async def send(message: dict) -> None:
                sent.append(message)

            scope = {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "path": path,
                "raw_path": (path + (f"?{query.decode()}" if query else "")).encode(),
                "query_string": query,
                "headers": [(b"host", b"testserver")],
                "server": ("testserver", 80),
                "client": ("127.0.0.1", 12345),
                "scheme": "http",
            }
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                await handler(scope, receive, send)
            start = next(m for m in sent if m["type"] == "http.response.start")
            body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
            messages = [
                str(w.message)
                for w in caught
                if "StreamingHttpResponse" in str(w.message)
            ]
            headers = {key.lower(): value for key, value in start["headers"]}
            return start["status"], headers, body, messages

        async def drive():
            handler = ASGIHandler()
            return [
                (path, await request(handler, path, query)) for path, query in cases
            ]

        return asyncio.run(drive())

    def test_streaming_routes_stay_async_in_asgi_mode(self) -> None:
        cases = [
            ("/board/events/", b"once=1", b"text/event-stream", b": connected"),
            ("/api/events", b"once=1", b"text/event-stream", b": connected"),
            ("/api/logs/stream", b"lines=1&once=1", b"text/event-stream", b"event: log"),
            ("/static/app.css", b"", b"text/css", None),
        ]
        for path, (status, headers, body, messages) in self._drive(
            [(path, query) for path, query, _, _ in cases]
        ):
            with self.subTest(path=path):
                expected = next(c for c in cases if c[0] == path)
                self.assertEqual(status, 200)
                self.assertIn(expected[2], headers[b"content-type"])
                self.assertGreater(len(body), 0)
                if expected[3] is not None:
                    self.assertIn(expected[3], body)
                self.assertEqual([m for m in messages if self.SYNC_WARNING in m], [])

    def test_static_route_warns_without_the_middleware(self) -> None:
        """The pre-fix shape: the same request through the same handler warns."""
        from django.conf import settings as django_settings
        from django.test import override_settings

        without = [
            entry
            for entry in django_settings.MIDDLEWARE
            if not entry.endswith("AsyncStreamingMiddleware")
        ]
        self.assertEqual(len(without), len(django_settings.MIDDLEWARE) - 1)
        with override_settings(MIDDLEWARE=without):
            (_, (status, _, body, messages)) = self._drive([("/static/app.css", b"")])[0]
        self.assertEqual(status, 200)
        self.assertGreater(len(body), 0)
        self.assertTrue(
            any(self.SYNC_WARNING in message for message in messages),
            "removing the middleware must restore the sync-iterator warning",
        )

    def test_negative_control_sync_iterator_warns(self) -> None:
        from django.core.handlers.asgi import ASGIHandler
        from django.http import StreamingHttpResponse

        def blocking():
            yield b"chunk"

        async def drive():
            sent: list[dict] = []

            async def send(message: dict) -> None:
                sent.append(message)

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                await ASGIHandler().send_response(StreamingHttpResponse(blocking()), send)
            return sent, [str(w.message) for w in caught]

        sent, messages = asyncio.run(drive())
        self.assertTrue(
            any(self.SYNC_WARNING in message for message in messages),
            "a synchronous streaming iterator must still reproduce the ASGI warning",
        )
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        self.assertEqual(body, b"chunk")


def _runtime_cfg(tmp: Path):
    paths = SimpleNamespace(
        repo_dir=tmp / "repo",
        state_dir=tmp / "state",
        sessions_dir=tmp / "state" / "sessions",
        workspaces_dir=tmp / "state" / "workspaces",
        receipts_dir=tmp / "state" / "receipts",
    )
    omp = OmpConfig(binary="omp", default_model="@task", stages={})
    app = SimpleNamespace(
        paths=paths,
        omp=omp,
        scheduler=SchedulerConfig(max_parallel_runs=1, discovery_interval_s=0.0),
        sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
        github=SimpleNamespace(gh_binary="gh"),
    )
    return SimpleNamespace(app=app, fleet=make_test_fleet_config())


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class LifespanTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.factory_path = self.root / "factory.db"
        self.db = FactoryDB(self.factory_path)
        self.db.initialize()
        self.db.sync_nodes_from_fleet(make_test_fleet_config())
        _ensure_django()
        self.runtime = FactoryRuntime(
            cfg=_runtime_cfg(self.root),
            db=self.db,
            transport=mock.Mock(),
            lease_manager=mock.Mock(),
            omp=mock.Mock(),
            executor=mock.Mock(),
        )

    def tearDown(self) -> None:
        from autofactory.webdjango import services

        self.runtime.shutdown()
        services.reset()
        self.db.close()
        self._td.cleanup()

    def test_lifespan_starts_one_scheduler_and_shutdown_joins(self) -> None:
        from autofactory.webdjango.asgi import create_application

        app = create_application(
            api=FactoryAPI(self.db),
            runtime=self.runtime,
            scheduler_interval_s=0.05,
            probe_interval_s=0.0,
        )

        async def scenario():
            queue: asyncio.Queue = asyncio.Queue()
            sent: list[dict] = []

            async def receive():
                return await queue.get()

            async def send(message):
                sent.append(message)

            task = asyncio.create_task(app({"type": "lifespan"}, receive, send))
            await queue.put({"type": "lifespan.startup"})
            while not sent:
                await asyncio.sleep(0.01)
            first = [t for t in threading.enumerate() if t.name == "autofactory-scheduler"]
            await queue.put({"type": "lifespan.startup"})
            while len(sent) < 2:
                await asyncio.sleep(0.01)
            second = [t for t in threading.enumerate() if t.name == "autofactory-scheduler"]
            await queue.put({"type": "lifespan.shutdown"})
            await task
            after = [t for t in threading.enumerate() if t.name == "autofactory-scheduler"]
            return [m["type"] for m in sent], len(first), len(second), len(after)

        messages, first, second, after = asyncio.run(scenario())
        self.assertEqual(
            messages,
            [
                "lifespan.startup.complete",
                "lifespan.startup.complete",
                "lifespan.shutdown.complete",
            ],
        )
        self.assertEqual((first, second, after), (1, 1, 0))

    def test_appconfig_ready_starts_no_loop_thread(self) -> None:
        script = (
            "import django; django.setup(); import threading; "
            "print(sorted(t.name for t in threading.enumerate()))"
        )
        env = {
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "autofactory.webdjango.settings",
            "AUTOFACTORY_FACTORY_DB": str(self.factory_path),
            "AUTOFACTORY_ADMIN_DB": str(self.root / "admin.db"),
        }
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("autofactory-scheduler", proc.stdout)
        self.assertNotIn("autofactory-prober", proc.stdout)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class ServeWiringTests(unittest.TestCase):
    """``cli.py serve`` hands uvicorn the ASGI app and starts one loop set via lifespan."""

    def test_serve_runs_asgi_app_and_starts_loops_once(self) -> None:
        # asgi.py configures Django settings at import; give settings a temp DB first
        # (the sibling classes' mechanism) so no real ~/.config/autofactory is read.
        _ensure_django()
        from autofactory.webdjango.asgi import LifespanApp

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "config.toml").write_text(
                f"[paths]\nrepo_dir = \"{repo.as_posix()}\"\n"
                f"state_dir = \"{(root / 'state').as_posix()}\"\n",
                encoding="utf-8",
            )
            (cfg_dir / "fleet.toml").write_text(
                "[cluster]\nname = \"WOPR\"\nssh_user = \"operator\"\n"
                "head_node_id = \"node-30\"\nbeegfs_mount = \"/mnt/beegfs\"\n\n"
                "[[nodes]]\nnode_id = \"node-30\"\nhost = \"198.51.100.30\"\nrole = \"head\"\n",
                encoding="utf-8",
            )
            runtime = mock.Mock()
            runtime.startup_recovery.return_value = []
            captured: dict = {}

            def fake_run(server, sockets=None) -> None:
                captured["server"] = server
                app = server.config.app
                captured["app"] = app

                async def scenario() -> None:
                    queue: asyncio.Queue = asyncio.Queue()
                    sent: list[dict] = []

                    async def receive():
                        return await queue.get()

                    async def send(message):
                        sent.append(message)

                    task = asyncio.create_task(app({"type": "lifespan"}, receive, send))
                    await queue.put({"type": "lifespan.startup"})
                    while len(sent) < 1:
                        await asyncio.sleep(0.01)
                    await queue.put({"type": "lifespan.shutdown"})
                    await task
                    captured["messages"] = [m["type"] for m in sent]

                asyncio.run(scenario())

            with mock.patch.dict(os.environ), mock.patch.object(
                FactoryRuntime, "from_config", return_value=runtime
            ), mock.patch("uvicorn.Server.run", fake_run):
                rc = cli_main(["serve", "--config-dir", str(cfg_dir)])

        self.assertEqual(rc, 0)
        self.assertIsInstance(captured["app"], LifespanApp)
        self.assertEqual(
            captured["messages"],
            ["lifespan.startup.complete", "lifespan.shutdown.complete"],
        )
        self.assertEqual(runtime.start_background_loops.call_count, 1)
        self.assertEqual(runtime.stop_background_loops.call_count, 1)
        runtime.shutdown.assert_called_once()
        config = captured["server"].config
        self.assertEqual((config.host, config.port), ("127.0.0.1", 8420))
        self.assertIsNone(config.log_config)
        self.assertFalse(config.access_log)
        self.assertEqual(config.timeout_graceful_shutdown, 5)
        # The signal hook flags the runtime before uvicorn records the exit.
        captured["server"].handle_exit(15, None)
        self.assertTrue(runtime.begin_shutdown.called)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class CliTransportTests(unittest.TestCase):
    """The CLI's SSE consumers speak to the Django transport unchanged."""

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._td = tempfile.TemporaryDirectory()
        cls.root = Path(cls._td.name)
        cls.factory_path = cls.root / "factory.db"
        cls.log_path = cls.root / "autofactoryd.log"
        cls.log_path.write_text("first\nsecond\nthird\n", encoding="utf-8")
        cls.db = FactoryDB(cls.factory_path)
        cls.db.initialize()
        cls.db.sync_nodes_from_fleet(make_test_fleet_config())
        cls.api = FactoryAPI(
            cls.db,
            scheduler=FactoryScheduler(
                cls.db,
                stage_handlers={
                    stage: lambda _item: None for stage in REQUIRED_PIPELINE_STAGES
                },
            ),
            discovery_trigger=cls._trigger,
            log_path=cls.log_path,
        )
        _ensure_django()
        from autofactory.webdjango.asgi import create_application

        cls.server = LiveDjangoServer(create_application(api=cls.api)).start()

    @classmethod
    def _trigger(cls, context: str = "", mode: str = "sweep") -> dict:
        queued = cls.db.append_event(
            "discovery", "disc-cli", "discovery.queued", actor="discovery", payload={"focus_hint": context}
        )
        cls.db.append_event(
            "discovery", "disc-cli", "discovery.started", actor="discovery", payload={"focus_hint": context}
        )
        cls.db.append_event(
            "discovery",
            "disc-cli",
            "discovery.progress",
            actor="discovery",
            payload={"line": "scanning org/a"},
        )
        cls.db.append_event(
            "discovery",
            "disc-cli",
            "discovery.finished",
            actor="discovery",
            payload={
                "ok": True,
                "discovered": [],
                "skipped_duplicates": [],
                "cost_usd": 0.0,
                "transcript_path": "",
                "error": "",
            },
        )
        return {
            "queued": True,
            "run_id": "disc-cli",
            "event_id": queued.id,
            "mode": mode,
            "focus_hint": context,
        }

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        cls.server.stop()
        services.reset()
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def _first_line(self, args: list[str]) -> str:
        proc = subprocess.Popen(
            [sys.executable, "-m", "autofactory.cli", "--url", self.server.base_url, *args],
            cwd=Path(__file__).resolve().parents[1],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 15.0)
            self.assertTrue(ready, f"{args} produced no frame")
            return proc.stdout.readline()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def test_status_watch_streams_live_events(self) -> None:
        self.assertIn(": connected", self._first_line(["status", "--watch"]))

    def test_logs_follow_streams_named_log_frames(self) -> None:
        self.assertEqual(
            self._first_line(["logs", "--follow", "--lines", "2"]).strip(), "second"
        )

    def test_discover_prints_progress_once_and_exits_zero(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.server.base_url, "discover", "--focus", "vision"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertEqual(out.count("scanning org/a"), 1)
        self.assertIn("discovery finished: ok=True", out)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class BoardFenceInProcessTests(unittest.TestCase):
    """Board fence/unfence actions run on the daemon's configured API.

    Regression: ``_call`` used to fall back to a LeaseManager-less FactoryAPI even
    under ``autofactory serve``, so every fence action raised AttributeError.
    """

    @classmethod
    def setUpClass(cls) -> None:
        _ensure_django()
        from django.test import Client, override_settings

        from autofactory.webdjango import services

        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "factory.db"
        cls.db = FactoryDB(cls.db_path)
        cls.db.initialize()
        cls.fleet = make_test_fleet_config()
        cls.db.sync_nodes_from_fleet(cls.fleet)
        cls.api = FactoryAPI(cls.db, lease_manager=LeaseManager(cls.db, cls.fleet))
        services.configure(cls.api)
        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"], FACTORY_DB_PATH=str(cls.db_path)
        )
        cls._override.enable()
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = ""
        cls.client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        services.reset()
        cls._override.disable()
        if cls._old_board_url is None:
            os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        else:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = cls._old_board_url
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def _fence_on(self, node_id: str):
        fences = [
            lease
            for lease in self.db.list_active_leases()
            if lease.purpose is LeasePurpose.FENCE and node_id in lease.node_ids
        ]
        self.assertEqual(len(fences), 1)
        return fences[0]

    def test_board_fence_round_trip(self) -> None:
        created = self.client.post(
            "/board/fences/create/",
            {"node_ids": "node-33", "workload": "qa-test", "reason": "board round trip"},
        )
        self.assertEqual(created.status_code, 302)
        fence = self._fence_on("node-33")
        page = self.client.get("/board/fleet/").content.decode("utf-8")
        self.assertIn(fence.id, page)
        self.assertIn("qa-test", page)
        # No repo_dir on this bare API, so the catalog cannot answer: the menu
        # reports it and the create submit is disabled rather than guessed.
        self.assertIn("Recipe catalog unavailable", page)
        self.assertIn("disabled", page)
        self.assertEqual(self.db.list_fence_audit_log()[-1].action, FenceAction.FENCE)

        released = self.client.post(f"/board/fences/{fence.id}/unfence/", {})
        self.assertEqual(released.status_code, 302)
        self.assertNotEqual(self.db.get_lease(fence.id).released_at, "")
        entry = self.db.list_fence_audit_log()[-1]
        self.assertEqual(entry.action, FenceAction.UNFENCE)
        self.assertEqual(entry.node_ids, ("node-33",))
        self.assertFalse(entry.forced, "a plain command fence needs no confirmation")
        self.assertNotIn(fence.id, self.client.get("/board/fleet/").content.decode("utf-8"))

    def test_board_lease_kill_releases_manual_lease_and_requires_reason(self) -> None:
        lease = self.db.create_lease(
            holder="operator",
            purpose=LeasePurpose.MANUAL,
            node_ids=["node-30"],
            lease_id="lease-axe-board",
            reason="board axe fixture",
            expires_at=time.time() + 3600,
            actor="test",
        )
        page = self.client.get("/board/fleet/").content.decode("utf-8")
        self.assertIn('action="/board/leases/lease-axe-board/kill/"', page)
        self.assertIn("Axe (release)", page)

        refused = self.client.post(
            f"/board/leases/{lease.id}/kill/", {"reason": "   "}
        )
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(self.db.get_lease(lease.id).released_at, "")

        killed = self.client.post(
            f"/board/leases/{lease.id}/kill/",
            {"reason": "board axe", "next": "/board/fleet/"},
        )
        self.assertEqual(killed.status_code, 302)
        self.assertEqual(killed["Location"], "/board/fleet/")
        self.assertNotEqual(self.db.get_lease(lease.id).released_at, "")

    def test_a_command_fence_unfences_without_force(self) -> None:
        created = self.client.post(
            "/board/fences/create/",
            {"node_ids": "node-32", "workload": "production-serve", "reason": "prod"},
        )
        self.assertEqual(created.status_code, 302)
        fence = self._fence_on("node-32")
        released = self.client.post(f"/board/fences/{fence.id}/unfence/", {})
        self.assertEqual(released.status_code, 302)
        entry = self.db.list_fence_audit_log()[-1]
        self.assertEqual(entry.action, FenceAction.UNFENCE)
        self.assertFalse(entry.forced, "the label alone is never evidence")

    def test_an_offsite_next_is_refused_and_a_board_path_round_trips(self) -> None:
        ids: dict[str, str] = {}
        for node in ("node-31", "node-34"):
            created = self.client.post(
                "/board/fences/create/",
                {"node_ids": node, "workload": "qa-next", "reason": "redirect probe"},
            )
            self.assertEqual(created.status_code, 302)
            ids[node] = self._fence_on(node).id
        offsite = self.client.post(
            f"/board/fences/{ids['node-31']}/unfence/",
            {"next": "https://evil.example/steal"},
        )
        self.assertEqual(offsite.status_code, 302)
        self.assertEqual(offsite["Location"], "/board/fleet/")
        self.assertNotEqual(self.db.get_lease(ids["node-31"]).released_at, "")
        local = self.client.post(
            f"/board/fences/{ids['node-34']}/unfence/",
            {"next": "/board/gates/"},
        )
        self.assertEqual(local.status_code, 302)
        self.assertEqual(local["Location"], "/board/gates/")
        self.assertNotEqual(self.db.get_lease(ids["node-34"]).released_at, "")

    def test_unknown_node_and_fence_refusals(self) -> None:
        created = self.client.post(
            "/board/fences/create/",
            {"node_ids": "node-99", "workload": "qa", "reason": "t"},
        )
        self.assertEqual(created.status_code, 400)
        self.assertIn(
            "not one of the available choices", created.content.decode("utf-8")
        )
        self.assertFalse([le for le in self.db.list_leases() if "node-99" in le.node_ids])

        missing = self.client.post("/board/fences/does-not-exist/unfence/", {})
        self.assertEqual(missing.status_code, 400)
        self.assertIn("fence not found", missing.content.decode("utf-8"))


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class SchedulerWebToggleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        _ensure_django()

    def _request(self, *, user):
        from django.test import RequestFactory

        request = RequestFactory().post(
            "/board/scheduler/toggle/", {"reason": "audit reason"}
        )
        request.META["REMOTE_ADDR"] = "198.51.100.7"
        request.META["HTTP_USER_AGENT"] = "audit-test-agent/1.0"
        request.user = user
        return request

    def test_toggle_posts_reason_and_client(self) -> None:
        from unittest import mock

        from autofactory.webdjango import views

        calls = []

        def fake_call(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            return {"scheduler_paused": False} if path == "/api/status" else {}

        user = mock.Mock()
        user.is_authenticated = True
        user.get_username.return_value = "alice"
        with mock.patch.object(views, "_call", side_effect=fake_call):
            response = views.scheduler_toggle(self._request(user=user))
        self.assertEqual(response.status_code, 302)
        posts = [call for call in calls if call[0] == "POST"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], "/api/scheduler/pause")
        self.assertEqual(
            posts[0][2],
            {
                "actor": "web-ui",
                "source": "web",
                "reason": "audit reason",
                "client": {
                    "remote_addr": "198.51.100.7",
                    "user_agent": "audit-test-agent/1.0",
                    "user": "alice",
                },
            },
        )

    def test_toggle_requires_reason_and_makes_no_api_call(self) -> None:
        from unittest import mock

        from django.contrib.auth.models import AnonymousUser
        from django.http import HttpResponse

        from autofactory.webdjango import views

        calls = []

        def fake_call(method, path, body=None, **kwargs):
            calls.append((method, path))
            return {}

        def fake_board(request, **kwargs):
            return HttpResponse(status=kwargs.get("status", 200))

        request = self._request(user=AnonymousUser())
        request.POST = request.POST.copy()
        request.POST["reason"] = "   "
        with mock.patch.object(views, "_call", side_effect=fake_call), mock.patch.object(
            views, "_render_board", side_effect=fake_board
        ):
            response = views.scheduler_toggle(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(calls, [])

    def test_anonymous_toggle_records_empty_user(self) -> None:
        from unittest import mock

        from django.contrib.auth.models import AnonymousUser

        from autofactory.webdjango import views

        calls = []

        def fake_call(method, path, body=None, **kwargs):
            calls.append((method, path, body))
            return {"scheduler_paused": False} if path == "/api/status" else {}

        with mock.patch.object(views, "_call", side_effect=fake_call):
            views.scheduler_toggle(self._request(user=AnonymousUser()))
        posts = [call for call in calls if call[0] == "POST"]
        self.assertEqual(posts[0][2]["client"]["user"], "")

    def test_badge_title_names_actor_reason_time_and_client(self) -> None:
        from autofactory.webdjango import views

        title = views._scheduler_badge_title(
            {
                "scheduler": {
                    "last_change": {
                        "action": "pause",
                        "actor": "web-ui",
                        "source": "web",
                        "reason": "audit reason",
                        "at": "2026-12-09T02:24:45Z",
                        "client": {
                            "remote_addr": "198.51.100.7",
                            "user_agent": "audit-test-agent/1.0",
                            "user": "alice",
                        },
                    }
                }
            }
        )
        self.assertIn("Last pause: web-ui via web at 2026-12-09 02:24 UTC", title)
        self.assertIn("reason: audit reason", title)
        self.assertIn("198.51.100.7", title)
        self.assertIn("audit-test-agent/1.0", title)
        self.assertIn("user alice", title)


class SchedulerAuditAPITests(unittest.TestCase):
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

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(
            f"{self.srv.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_pause_without_reason_defaults_unknown_and_echoes_client(self) -> None:
        client = {
            "remote_addr": "198.51.100.7",
            "user_agent": "audit-test-agent/1.0",
            "user": "alice",
        }
        status, raw = self._req(
            "POST",
            "/api/scheduler/pause",
            {"actor": "tui", "source": "tui", "client": client},
        )
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertEqual(body["reason"], "unknown")
        self.assertEqual(body["client"], client)
        status, raw = self._req("GET", "/api/status")
        self.assertEqual(status, 200, raw)
        snapshot = json.loads(raw)
        self.assertTrue(snapshot["scheduler"]["paused"])
        self.assertEqual(snapshot["scheduler"]["last_change"]["action"], "pause")
        self.assertEqual(snapshot["scheduler"]["last_change"]["client"], client)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class SchedulerWebAuditWiredTests(unittest.TestCase):
    """The board toggle drives a real scheduler and records the audit trail.

    Unlike ``SchedulerWebToggleTests`` (which stubs ``views._call``), this class
    wires the in-process API to a real ``FactoryScheduler`` with a tmp state
    file, so the event payload and persisted state are observed end to end.
    """

    @classmethod
    def setUpClass(cls) -> None:
        _ensure_django()
        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from django.test import Client, override_settings

        from autofactory.webdjango import views

        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "factory.db"
        bootstrap = FactoryDB(cls.db_path)
        bootstrap.initialize()
        bootstrap.close()
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = ""
        cls._old_pr_sync = os.environ.get("AUTOFACTORY_PR_SYNC")
        os.environ["AUTOFACTORY_PR_SYNC"] = "0"
        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"], FACTORY_DB_PATH=str(cls.db_path)
        )
        cls._override.enable()
        views.get_factory_api.cache_clear()
        call_command("migrate", database="default", verbosity=0, interactive=False)
        cls.user, _ = get_user_model().objects.get_or_create(username="audit-web")
        cls.client = Client()
        cls.client.force_login(cls.user)
        cls.anon_client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services, views

        views.get_factory_api.cache_clear()
        services.reset()
        cls._override.disable()
        if cls._old_board_url is None:
            os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        else:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = cls._old_board_url
        if cls._old_pr_sync is None:
            os.environ.pop("AUTOFACTORY_PR_SYNC", None)
        else:
            os.environ["AUTOFACTORY_PR_SYNC"] = cls._old_pr_sync
        cls._td.cleanup()
        super().tearDownClass()

    def setUp(self) -> None:
        from autofactory.webdjango import services, views

        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.fleet = make_test_fleet_config()
        self.db.sync_nodes_from_fleet(self.fleet)
        self.lm = LeaseManager(self.db, self.fleet)
        self.state_path = Path(self._td.name) / f"{self._testMethodName}.json"
        self.scheduler = FactoryScheduler(
            self.db,
            stage_handlers={
                stage: (lambda _item: None) for stage in REQUIRED_PIPELINE_STAGES
            },
            state_path=self.state_path,
        )
        self.api = FactoryAPI(self.db, lease_manager=self.lm, scheduler=self.scheduler)
        services.configure(self.api)
        views.get_factory_api.cache_clear()

    def tearDown(self) -> None:
        self.db.close()

    def _events(self, event_type: str) -> list:
        return self.db.list_recent_events(
            entity_type="scheduler",
            entity_id="scheduler",
            event_type=event_type,
            limit=50,
        )

    def _toggle(self, *, reason: str, client=None):
        return (client or self.client).post(
            "/board/scheduler/toggle/",
            {"reason": reason},
            HTTP_USER_AGENT="audit-test-agent/1.0",
            REMOTE_ADDR="198.51.100.7",
        )

    def test_web_pause_records_reason_and_client_in_event_and_state(self) -> None:
        response = self._toggle(reason="audit reason")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.scheduler.paused)
        client = {
            "remote_addr": "198.51.100.7",
            "user_agent": "audit-test-agent/1.0",
            "user": "audit-web",
        }
        paused = self._events("scheduler.paused")
        self.assertTrue(paused)
        self.assertEqual(paused[0].payload["reason"], "audit reason")
        self.assertEqual(paused[0].payload["client"], client)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(state["paused"])
        self.assertEqual(state["actor"], "web-ui")
        self.assertEqual(state["source"], "web")
        self.assertTrue(state["at"])
        self.assertEqual(state["reason"], "audit reason")
        self.assertEqual(state["client"], client)
        self.assertEqual(state["last_change"]["action"], "pause")

    def test_web_resume_records_reason_and_client_in_event_and_state(self) -> None:
        self.scheduler.pause(actor="operator", reason="seed", source="cli")
        response = self._toggle(reason="audit resume")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.scheduler.paused)
        client = {
            "remote_addr": "198.51.100.7",
            "user_agent": "audit-test-agent/1.0",
            "user": "audit-web",
        }
        resumed = self._events("scheduler.resumed")
        self.assertTrue(resumed)
        self.assertEqual(resumed[0].payload["reason"], "audit resume")
        self.assertEqual(resumed[0].payload["client"], client)
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertFalse(state["paused"])
        self.assertEqual(state["reason"], "audit resume")
        self.assertEqual(state["client"], client)
        self.assertEqual(state["last_change"]["action"], "resume")

    def test_board_resume_mints_a_one_time_intent_not_an_actor(self) -> None:
        self.scheduler.pause(actor="agent-session", reason="worker hold", source="cli")
        response = self._toggle(reason="board resume")
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.scheduler.paused)
        rows = self.db._conn().execute(
            "SELECT actor, source, used_at FROM resume_intents"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["actor"], rows[0]["source"]), ("web-ui", "web"))
        self.assertTrue(rows[0]["used_at"])
        resumed = self._events("scheduler.resumed")
        self.assertEqual([event.actor for event in resumed], ["web-ui"])

    def test_anonymous_web_toggle_never_guesses_a_user(self) -> None:
        response = self._toggle(reason="anonymous reason", client=self.anon_client)
        self.assertEqual(response.status_code, 302)
        paused = self._events("scheduler.paused")
        self.assertTrue(paused)
        self.assertEqual(paused[0].payload["client"]["user"], "")

    def test_missing_and_blank_reason_record_nothing(self) -> None:
        responses = [
            self.client.post(
                "/board/scheduler/toggle/",
                {},
                HTTP_USER_AGENT="audit-test-agent/1.0",
                REMOTE_ADDR="198.51.100.7",
            ),
            self.client.post(
                "/board/scheduler/toggle/",
                {"reason": "   "},
                HTTP_USER_AGENT="audit-test-agent/1.0",
                REMOTE_ADDR="198.51.100.7",
            ),
        ]
        self.assertEqual([r.status_code for r in responses], [400, 400])
        self.assertEqual(self._events("scheduler.paused"), [])
        self.assertEqual(self._events("scheduler.resumed"), [])
        self.assertFalse(self.scheduler.paused)
        self.assertFalse(self.state_path.exists())

    def test_board_badge_names_actor_reason_time_and_client_after_toggle(self) -> None:
        self.assertEqual(self._toggle(reason="audit reason").status_code, 302)
        page = self.client.get("/board/").content.decode("utf-8")
        self.assertIn('id="sched-badge"', page)
        self.assertIn("Last pause: web-ui via web at ", page)
        self.assertIn("reason: audit reason", page)
        self.assertIn("198.51.100.7", page)
        self.assertIn("audit-test-agent/1.0", page)
        self.assertIn("user audit-web", page)
        self.assertRegex(page, r"at \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC")


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class RolesPageTests(unittest.TestCase):
    """``/board/roles/``: three sections, one select per row, save and refresh."""

    @classmethod
    def setUpClass(cls) -> None:
        _ensure_django()
        from django.test import Client, override_settings

        from autofactory import roles as roles_mod
        from autofactory.webdjango import services

        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "factory.db"
        cls.db = FactoryDB(cls.db_path)
        cls.db.initialize()
        cls.roles_path = Path(cls._td.name) / "omp-roles.json"
        cls.catalog = {
            "slots": [
                {"slot": "@plan", "model": "m/plan"},
                {"slot": "@task", "model": "m/task"},
            ],
            "stale": False,
            "error": None,
            "fetched_at": "2026-01-01T00:00:00Z",
        }
        omp = SimpleNamespace(
            binary="omp",
            default_model="@task",
            stages={"resolver_review": SimpleNamespace(model="@plan")},
            configured_models=frozenset(),
            configured_budgets=frozenset(),
        )
        cls.roles_store = roles_mod.RolesStore(cls.roles_path, omp=omp)
        cls.roles_store._catalog = {
            "slots": cls.catalog["slots"],
            "fetched_at": cls.catalog["fetched_at"],
            "fetched_epoch": 1.0,
            "error": None,
        }
        cls.api = FactoryAPI(cls.db, roles_store=cls.roles_store)
        services.configure(cls.api)
        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"], FACTORY_DB_PATH=str(cls.db_path)
        )
        cls._override.enable()
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = ""
        cls.client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        services.reset()
        cls._override.disable()
        if cls._old_board_url is None:
            os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        else:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = cls._old_board_url
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def setUp(self) -> None:
        self.roles_path.unlink(missing_ok=True)

    def _select(self, page: str, field: str) -> str:
        match = re.search(
            rf'<select name="role\.{re.escape(field)}" required>(.*?)</select>',
            page,
            re.S,
        )
        self.assertIsNotNone(match, field)
        return match.group(1)

    def test_page_renders_three_sections_and_every_row_select(self) -> None:
        page = self.client.get("/board/roles/").content.decode("utf-8")
        self.assertEqual(page.count("<select"), 18, page)
        self.assertIn("production stream", page)
        self.assertIn("technical support stream", page)
        self.assertIn("Shared, no stream", page)
        self.assertIn("@task — m/task", page)
        self.assertIn("@plan — m/plan", page)
        self.assertIn(">inherit<", page)
        self.assertIn("This page overrides", page)
        self.assertIn("/board/roles/refresh/", page)
        names = re.findall(r'<select name="([^"]+)" required>', page)
        self.assertEqual(len(names), 18, page)
        self.assertTrue(all(name.startswith("role.") for name in names), names)
        # A required select rejects the empty placeholder a browser also needs.
        self.assertNotIn('<option value=""', page)
        self.assertIn('<option value="inherit"', page)
        self.assertIn("Slot catalog checked 2026-01-01T00:00:00Z.", page)

    def test_inherit_option_posts_and_clears_the_row(self) -> None:
        self.client.post("/board/roles/save/", {"role.default": "@task"})
        response = self.client.post(
            "/board/roles/save/", {"role.default": "inherit"}, follow=True
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("default", self.roles_store.report()["choices"])
        self.assertIn(
            '<option value="inherit" selected>',
            self._select(response.content.decode("utf-8"), "default"),
        )

    def test_save_redirects_and_the_next_get_shows_the_saved_choice(self) -> None:
        response = self.client.post("/board/roles/save/", {"role.default": "@task"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response["Location"], "/board/roles/")
        page = self.client.get("/board/roles/").content.decode("utf-8")
        self.assertIn('<option value="@task" selected>', self._select(page, "default"))

    def test_track_and_step_choices_round_trip(self) -> None:
        response = self.client.post(
            "/board/roles/save/",
            {
                "role.track.production": "@plan",
                "role.stage.authoring": "@task",
            },
        )
        self.assertEqual(response.status_code, 303)
        report = self.roles_store.report()
        self.assertEqual(report["choices"]["track"]["production"], "@plan")
        self.assertEqual(report["choices"]["stage"]["authoring"], "@task")
        page = self.client.get("/board/roles/").content.decode("utf-8")
        self.assertIn(
            '<option value="@plan" selected>', self._select(page, "track.production")
        )
        self.assertIn(
            '<option value="@task" selected>', self._select(page, "stage.authoring")
        )

    def test_invalid_value_rerenders_with_the_input_and_a_row_error(self) -> None:
        response = self.client.post(
            "/board/roles/save/",
            {"role.default": "inherit", "role.stage.authoring": "@bogus"},
        )
        self.assertEqual(response.status_code, 400)
        page = response.content.decode("utf-8")
        self.assertIn(
            '<option value="@bogus" selected>',
            self._select(page, "stage.authoring"),
        )
        self.assertIn("not a listed slot; pick one or inherit", page)
        self.assertIn("unknown slot", page)
        self.assertEqual(self.roles_store.report()["choices"], {})

    def test_refresh_posts_once(self) -> None:
        calls = []
        self.roles_store.refresh_catalog = lambda: calls.append(1) or self.catalog
        response = self.client.post("/board/roles/refresh/")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(len(calls), 1)

    def test_refresh_redirects_and_shows_the_new_catalog_stamp(self) -> None:
        with (
            mock.patch.dict(
                self.roles_store._catalog,
                {"fetched_at": "2026-02-02T00:00:00Z", "fetched_epoch": 2.0},
            ),
            mock.patch.object(
                self.roles_store, "refresh_catalog", self.roles_store.catalog
            ),
        ):
            response = self.client.post("/board/roles/refresh/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.redirect_chain[-1][1], 303)
        self.assertIn(
            "Slot catalog checked 2026-02-02T00:00:00Z.",
            response.content.decode("utf-8"),
        )

    def test_budget_banner_shows_when_unconfigured(self) -> None:
        page = self.client.get("/board/roles/").content.decode("utf-8")
        self.assertIn("shipped ceilings", page)
        self.assertIn("not unlimited", page)

    def test_budget_banner_hides_when_configured(self) -> None:
        from autofactory.webdjango import services

        api = FactoryAPI(self.db, roles_store=self.roles_store, budgets_configured=True)
        services.configure(api)
        try:
            page = self.client.get("/board/roles/").content.decode("utf-8")
        finally:
            services.configure(self.api)
        self.assertNotIn("shipped ceilings", page)


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class DiscoveryTrackPageTests(unittest.TestCase):
    """``/board/discovery/``: the three stage cards, depths, the form, the refusal log."""

    @classmethod
    def setUpClass(cls) -> None:
        _ensure_django()
        from django.test import Client, override_settings

        from autofactory.stagepolicy import StagePolicyStore
        from autofactory.webdjango import services

        cls._td = tempfile.TemporaryDirectory()
        cls.db_path = Path(cls._td.name) / "factory.db"
        cls.db = FactoryDB(cls.db_path)
        cls.db.initialize()
        cls.db.ensure_scheduled_task(
            "discovery", "Discovery", interval_s=86400, timeout_s=1800, at_hour="02:00"
        )
        cls.store = StagePolicyStore(
            Path(cls._td.name) / "stage-policies.json",
            audit=lambda event, actor, payload: cls.db.append_event(
                "stage_policies", "document", event, actor=actor, payload=payload
            ),
        )
        cls.store.ensure_seed()
        cls.api = FactoryAPI(cls.db, stage_policies=cls.store)
        services.configure(cls.api)
        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"], FACTORY_DB_PATH=str(cls.db_path)
        )
        cls._override.enable()
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = ""
        cls.client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services

        services.reset()
        cls._override.disable()
        if cls._old_board_url is None:
            os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        else:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = cls._old_board_url
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def test_the_panel_renders_three_stages_depths_and_the_refusal_log(self) -> None:
        self.db.create_item(
            kind="model",
            title="Waiting candidate",
            item_id="item-track-waiting",
            track="discovery",
            stage="intake_new",
            status="queued",
            model_repo="org/track-waiting",
            spec={"intake": {"decision": "refused", "reason": "too_young"}},
        )
        self.db.record_discovery_refusal(
            "org/screened", kind="model", title="Screened card", reason="already_published"
        )
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        for text in (
            "Discovery track",
            "Scout · discovery sweep",
            "Intake · new candidates",
            "Intake · re-pins",
            "Save policy",
            "Save schedule",
            "screened-out card",
            "org/screened",
            "already_published",
            "Intake: waiting — too_young",
        ):
            self.assertIn(text, page)
        self.assertEqual(page.count("Save policy"), 2)

    def test_the_form_writes_one_stage_through_the_api(self) -> None:
        response = self.client.post(
            "/board/discovery/track/",
            {
                "stage": "intake_new",
                "enabled": "on",
                "min_interval_s": "300",
                "per_tick": "2",
                "per_day": "8",
                "max_in_flight": "8",
                "min_age_s": "3600",
                "kinds": ["model"],
            },
        )
        self.assertEqual(response.status_code, 302)
        policy = self.store.policies()
        self.assertTrue(policy.intake_new.enabled)
        self.assertEqual(policy.intake_new.per_tick, 2)
        self.assertEqual(policy.intake_new.kinds, ("model",))
        events = self.db.list_recent_events(event_type="stage_policies.updated", limit=5)
        self.assertEqual(events[-1].actor, "web-ui")

    def test_an_invalid_policy_is_a_400_with_the_api_detail(self) -> None:
        response = self.client.post(
            "/board/discovery/track/",
            {
                "stage": "intake_new",
                "min_interval_s": "300",
                "per_tick": "0",
                "per_day": "8",
                "max_in_flight": "8",
                "min_age_s": "3600",
                "kinds": ["model"],
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("per_tick", response.content.decode("utf-8"))

    def test_the_form_round_trips_a_changed_per_day_for_both_stages(self) -> None:
        response = self.client.post(
            "/board/discovery/track/",
            {
                "stage": "intake_new",
                "enabled": "on",
                "min_interval_s": "300",
                "per_tick": "2",
                "per_day": "5",
                "max_in_flight": "6",
                "min_age_s": "1800",
                "kinds": ["model"],
            },
        )
        self.assertEqual(response.status_code, 302)
        response = self.client.post(
            "/board/discovery/track/",
            {
                "stage": "intake_repin",
                "enabled": "on",
                "min_interval_s": "60",
                "per_tick": "1",
                "per_day": "3",
                "max_in_flight": "2",
            },
        )
        self.assertEqual(response.status_code, 302)
        policy = self.store.policies()
        self.assertEqual(policy.intake_new.per_day, 5)
        self.assertEqual(policy.intake_new.min_age_s, 1800.0)
        self.assertEqual(policy.intake_repin.limits.per_day, 3)
        events = self.db.list_recent_events(event_type="stage_policies.updated", limit=5)
        self.assertEqual(events[-1].payload["after"]["intake_repin"]["per_day"], 3)
        # The panel renders the stored values, so the next edit starts from them.
        page = self.client.get("/board/discovery/").content.decode("utf-8")
        self.assertIn('name="per_day" value="5"', page)
        self.assertIn('name="per_day" value="3"', page)

    def test_a_negative_per_day_is_refused_and_shown(self) -> None:
        before = self.store.policies().intake_new.per_day
        response = self.client.post(
            "/board/discovery/track/",
            {"stage": "intake_new", "per_day": "-1"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("per_day", response.content.decode("utf-8"))
        self.assertEqual(self.store.policies().intake_new.per_day, before)

    def test_the_scheduled_page_labels_the_scout_row_and_links_the_panel(self) -> None:
        page = self.client.get("/board/scheduled/").content.decode("utf-8")
        self.assertIn("scout stage of the", page)
        self.assertIn("/board/discovery/", page)


def _undeclared_object_assignments(script: str) -> list[str]:
    """Names a module script assigns an object literal without declaring them.

    A ``<script type="module">`` is strict mode, so such an assignment throws a
    ReferenceError where it stands. #524 shipped one (``body = {...}`` where
    ``let payload`` was meant, and the only ``body`` was a ``const`` in a block
    that had already closed), so select/deselect never posted. This walks the
    brace structure, so a declaration in a closed sibling block does not count;
    strings and comments are skipped and a ``.name`` is a property, not a target.
    """
    identifier = re.compile(r"[A-Za-z_$][\w$]*")
    declaration = re.compile(r"\s*([A-Za-z_$][\w$]*)")
    scopes: list[set[str]] = [set()]
    undeclared: list[str] = []
    index = 0
    previous = ""
    while index < len(script):
        char = script[index]
        if char in "\"'`":
            index += 1
            while index < len(script) and script[index] != char:
                index += 2 if script[index] == "\\" else 1
            index += 1
            previous = char
            continue
        if script.startswith("//", index):
            newline = script.find("\n", index)
            index = len(script) if newline == -1 else newline + 1
            continue
        if script.startswith("/*", index):
            close = script.find("*/", index)
            index = len(script) if close == -1 else close + 2
            continue
        if char == "{":
            scopes.append(set())
            index += 1
            previous = char
            continue
        if char == "}":
            if len(scopes) > 1:
                scopes.pop()
            index += 1
            previous = char
            continue
        match = identifier.match(script, index)
        if match is None:
            previous = char
            index += 1
            continue
        word = match.group(0)
        index = match.end()
        if word in ("let", "const", "var", "function"):
            declared = declaration.match(script, index)
            if declared is not None:
                scopes[-1].add(declared.group(1))
            previous = word
            continue
        rest = index
        while rest < len(script) and script[rest] in " \t":
            rest += 1
        value = rest + 1
        while value < len(script) and script[value] in " \t":
            value += 1
        if (
            previous != "."
            and script.startswith("=", rest)
            and not script.startswith(("==", "=>"), rest)
            and script.startswith("{", value)
            and not any(word in scope for scope in scopes)
        ):
            undeclared.append(word)
        previous = word
    return undeclared


def _retirement_document() -> dict:
    """The ranked document ``tools/retire-select.py --json`` would print.

    Three qwen3 arms with one held (so the tool vetoes it out of the ranked
    list) and a one-arm explore lane whose only arm is held: the page's two
    edge cases, without the live fleet or the hf cache.
    """
    return {
        "schema": 1,
        "now": "2026-12-15T00:00:00Z",
        "digest": "fixture-digest",
        "lanes": [
            {
                "lane": "explore",
                "arms": 1,
                "scored": 0,
                "score": 0.0,
                "retires": [],
                "skipped": ["recipes/explore/zz-probe.yaml"],
                "reclaimable_gb": 0.0,
                "whole": False,
                "partial": False,
            },
            {
                "lane": "qwen3",
                "arms": 3,
                "scored": 2,
                "score": 71.5,
                "retires": ["recipes/qwen3/a.yaml", "recipes/qwen3/b.yaml"],
                "skipped": ["recipes/qwen3/c.yaml"],
                "reclaimable_gb": 120.0,
                "whole": True,
                "partial": True,
            },
        ],
        "arms": [
            {
                "path": "recipes/qwen3/a.yaml",
                "lane": "qwen3",
                "score": 71.5,
                "model_gb": 60.0,
                "family": "Qwen3-8B",
                "verdict": "healthy",
                "evidence_at": "2026-12-01T00:00:00Z",
            },
            {
                "path": "recipes/qwen3/b.yaml",
                "lane": "qwen3",
                "score": 64.0,
                "model_gb": 60.0,
                "family": "Qwen3-8B",
                "verdict": "failed",
                "evidence_at": "2026-11-01T00:00:00Z",
            },
        ],
    }


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class RetirementLanesTests(unittest.TestCase):
    """The Lanes and Arms page and the retirement hold/select surface.

    The ranked document is injected: the real one comes from
    ``tools/retire-select.py`` over the live fleet and cache, and the page must
    be provable without either. The choices live in the test's own DB, so the
    hold/select round-trip is the real store.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory()
        root = Path(cls._td.name)
        cls.db = FactoryDB(root / "factory.db")
        cls.db.initialize()
        cls.api = FactoryAPI(cls.db, retirement_provider=_retirement_document)
        cls.server = FactoryTestServer(cls.api).start(background=True)
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = cls.server.base_url
        _ensure_django()
        from django.test import Client, override_settings

        from autofactory.webdjango import services, views as board_views

        # /api/ dispatches to the configured in-process API; the page's _call
        # proxy reaches the same object over the test server.
        services.configure(cls.api)
        cls._override = override_settings(
            ALLOWED_HOSTS=["testserver"], FACTORY_DB_PATH=str(root / "factory.db")
        )
        cls._override.enable()
        board_views.get_factory_api.cache_clear()
        cls.client = Client()

    @classmethod
    def tearDownClass(cls) -> None:
        from autofactory.webdjango import services, views as board_views

        if board_views.get_factory_api.cache_info().currsize:
            board_views.get_factory_api().db.close()
        board_views.get_factory_api.cache_clear()
        services.reset()
        cls._override.disable()
        if cls._old_board_url is None:
            os.environ.pop("AUTOFACTORY_BOARD_API_URL", None)
        else:
            os.environ["AUTOFACTORY_BOARD_API_URL"] = cls._old_board_url
        cls.server.stop()
        cls.db.close()
        cls._td.cleanup()
        super().tearDownClass()

    def setUp(self) -> None:
        # Choices are the class's one mutable store; every test starts clean.
        for row in self.db.list_retirement_choices():
            if row["hold"]:
                self.db.set_retirement_hold(row["target_kind"], row["target"], False)
            if row["selected_at"]:
                self.db.select_retirement(row["target_kind"], row["target"], False)
        self.api.invalidate_board_snapshot()

    def _post(self, path: str, body: dict):
        return self.client.post(
            path, data=json.dumps(body), content_type="application/json"
        )

    def _rows(self) -> dict:
        response = self.client.get("/api/lanes/arms")
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _page(self) -> str:
        response = self.client.get("/board/lanes/")
        self.assertEqual(response.status_code, 200)
        return response.content.decode("utf-8")

    def _button(self, page: str, kind: str, target: str, action: str = "select") -> str:
        match = re.search(
            r'<button[^>]*data-retirement="%s"[^>]*data-kind="%s"[^>]*data-target="%s"[^>]*>'
            % (action, kind, re.escape(target)),
            page,
        )
        self.assertIsNotNone(match, (kind, target, action))
        return match.group(0)

    def test_the_page_renders_the_ranked_tables(self) -> None:
        page = self._page()
        for needle in (
            "Lanes and Arms",
            "qwen3",
            "recipes/qwen3/a.yaml",
            "71.5",
            "healthy",
            "Qwen3-8B",
            "60.0",
        ):
            self.assertIn(needle, page)

    def test_the_page_is_one_sortable_filtered_table(self) -> None:
        page = self._page()
        self.assertEqual(page.count("<table"), 1)
        self.assertEqual(page.count("<tbody>"), 1)
        # Every lane and every ranked arm is a row of the same table, and each
        # row keeps the fields the two sectioned tables used to show.
        self.assertEqual(page.count('class="retirement-row"'), 4)
        self.assertIn('<label for="retirement-filter">Filter</label>', page)
        self.assertIn('aria-controls="retirement-table"', page)
        for key in (
            "lane",
            "target",
            "status",
            "verdict",
            "age",
            "gb",
            "activity",
            "score",
            "detail",
        ):
            self.assertIn('data-sort-key="%s" aria-sort="none"' % key, page)
        # Age is measured against the document's own now: 14 days for the
        # 2026-12-01 receipt and 44 for the 2026-11-01 one.
        self.assertIn(">14 d</td>", page)
        self.assertIn(">44 d</td>", page)
        self.assertIn("3 arms, 2 scored · 2 retire · 1 held/skipped", page)

    def test_every_button_is_described(self) -> None:
        page = self._page()
        self.assertIn("What the buttons do", page)
        for needle in (
            "adds every arm this lane would retire",
            "adds the arm to the current retirement batch",
            "vetoes the lane or arm",
            "no button here moves or deletes a file",
        ):
            self.assertIn(needle, page)
        for kind, target, action in (
            ("lane", "qwen3", "select"),
            ("lane", "qwen3", "hold"),
            ("arm", "recipes/qwen3/a.yaml", "select"),
            ("arm", "recipes/qwen3/a.yaml", "hold"),
        ):
            self.assertIn("title=", self._button(page, kind, target, action))

    def test_the_select_branch_posts_payload_from_a_declared_name(self) -> None:
        scripts = re.findall(
            r'<script type="module">(.*?)</script>', self._page(), re.S
        )
        script = next(
            (block for block in scripts if "data-retirement" in block), ""
        )
        self.assertIn("payload = {target_kind: kind, target, selected, note};", script)
        self.assertEqual(_undeclared_object_assignments(script), [])
        # The checker is not vacuous: the shipped bug is what it must flag.
        self.assertEqual(
            _undeclared_object_assignments(
                "if (a) { const body = 1; } f(() => { body = {x: 1}; });"
            ),
            ["body"],
        )

    def test_hold_and_select_round_trip(self) -> None:
        held = "recipes/qwen3/c.yaml"
        response = self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": held, "hold": True},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["choice"]["hold"], 1)
        row = next(r for r in self._rows()["arms"] if r["path"] == held)
        self.assertTrue(row["hold"])
        self.assertEqual(row["verdict"], "held")

        self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": held, "hold": False},
        )
        self.assertFalse(any(r["path"] == held for r in self._rows()["arms"]))

        arm = "recipes/qwen3/a.yaml"
        response = self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm, "selected": True},
        )
        self.assertEqual(response.status_code, 200)
        choice = response.json()["choice"]
        self.assertTrue(choice["selected_at"])
        self.assertTrue(choice["batch_id"])
        row = next(r for r in self._rows()["arms"] if r["path"] == arm)
        self.assertTrue(row["selected"])
        self.assertEqual(row["batch_id"], choice["batch_id"])

        self.assertEqual(
            self._post(
                "/api/retirement/select",
                {"target_kind": "lane", "target": "qwen3", "selected": True},
            ).status_code,
            400,
        )
        self.assertEqual(
            self._post(
                "/api/retirement/select",
                {
                    "target_kind": "lane",
                    "target": "qwen3",
                    "selected": True,
                    "note": "the probes go first",
                },
            ).status_code,
            200,
        )

        self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm, "selected": False},
        )
        row = next(r for r in self._rows()["arms"] if r["path"] == arm)
        self.assertFalse(row["selected"])

        # The CLI is the same three routes; hold and select go through it too.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(
                cli_main(["--url", self.server.base_url, "--json", "retire", "hold", "arm", arm]),
                0,
            )
        self.assertEqual(json.loads(buf.getvalue())["choice"]["hold"], 1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(
                cli_main(
                    ["--url", self.server.base_url, "--json", "retire", "hold", "arm", arm, "--release"]
                ),
                0,
            )
        self.assertEqual(json.loads(buf.getvalue())["choice"]["hold"], 0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(
                cli_main(
                    ["--url", self.server.base_url, "--json", "retire", "select", "lane", "qwen3", "--note", "the probes go first"]
                ),
                0,
            )
        self.assertTrue(json.loads(buf.getvalue())["choice"]["selected_at"])

    def test_a_lane_selection_reports_what_it_skips(self) -> None:
        self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": "recipes/qwen3/c.yaml", "hold": True},
        )
        self._post(
            "/api/retirement/select",
            {
                "target_kind": "lane",
                "target": "qwen3",
                "selected": True,
                "note": "retire the two dead probes",
            },
        )
        self.assertIn("2 of 3 arms, 1 held/skipped", self._page())

    def test_a_lane_hold_disables_the_lane_select(self) -> None:
        self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": "recipes/explore/zz-probe.yaml", "hold": True},
        )
        self.assertIn("disabled", self._button(self._page(), "lane", "explore"))
        self.assertNotIn("disabled", self._button(self._page(), "lane", "qwen3"))
        self._post(
            "/api/retirement/hold",
            {"target_kind": "lane", "target": "qwen3", "hold": True},
        )
        self.assertIn("disabled", self._button(self._page(), "lane", "qwen3"))

    def test_a_held_arm_disables_its_select(self) -> None:
        held = "recipes/qwen3/c.yaml"
        self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": held, "hold": True},
        )
        self.assertIn("disabled", self._button(self._page(), "arm", held))
        self.assertNotIn(
            "disabled", self._button(self._page(), "arm", "recipes/qwen3/a.yaml")
        )

    def test_retire_list_matches_the_lanes_arms_row_for_row(self) -> None:
        self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": "recipes/qwen3/c.yaml", "hold": True},
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--url", self.server.base_url, "--json", "retire", "list"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue()), self._rows())

    def test_select_queues_one_durable_card_and_syncs_then_cancels(self) -> None:
        from autofactory.retirement import batch_items

        arm_a = "recipes/qwen3/a.yaml"
        arm_b = "recipes/qwen3/b.yaml"
        first = self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm_a, "selected": True},
        )
        self.assertEqual(first.status_code, 200)
        body = first.json()
        batch_id = body["choice"]["batch_id"]
        self.assertTrue(batch_id)
        self.assertEqual(body["retirement"]["status"], "created")
        card_id = body["retirement"]["card_id"]
        cards = batch_items(self.db, batch_id)
        self.assertEqual([card.id for card in cards], [card_id])
        card = cards[0]
        self.assertEqual(card.stage.value, "backlog")
        self.assertEqual(card.status.value, "queued")
        self.assertEqual(
            [t["path"] for t in card.spec["retirement_batch"]["targets"]], [arm_a]
        )
        self.assertIn(arm_a, card.spec["support"]["operator_instruction"])
        self.assertIn("one board card", self._page())

        second = self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm_b, "selected": True},
        )
        self.assertEqual(second.json()["retirement"]["status"], "pending")
        self.assertEqual(second.json()["retirement"]["card_id"], card_id)
        self.assertTrue(second.json()["retirement"]["synced"])
        cards = batch_items(self.db, batch_id)
        self.assertEqual(len(cards), 1)
        self.assertEqual(
            [t["path"] for t in cards[0].spec["retirement_batch"]["targets"]],
            [arm_a, arm_b],
        )

        held = self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": arm_a, "hold": True},
        )
        self.assertEqual(held.json()["retirement"]["status"], "pending")
        card = self.db.get_item(card_id)
        self.assertEqual(
            [t["path"] for t in card.spec["retirement_batch"]["targets"]], [arm_b]
        )
        self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": arm_a, "hold": False},
        )

        self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm_a, "selected": False},
        )
        last = self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm_b, "selected": False},
        )
        self.assertEqual(last.json()["retirement"]["status"], "cancelled")
        card = self.db.get_item(card_id)
        self.assertEqual(card.status.value, "retired")

    def test_hold_on_the_only_selected_arm_cancels_the_card_and_keeps_selection(self) -> None:
        from autofactory.retirement import batch_items

        arm = "recipes/qwen3/a.yaml"
        created = self._post(
            "/api/retirement/select",
            {"target_kind": "arm", "target": arm, "selected": True},
        ).json()
        batch_id = created["choice"]["batch_id"]
        card_id = created["retirement"]["card_id"]
        held = self._post(
            "/api/retirement/hold",
            {"target_kind": "arm", "target": arm, "hold": True},
        )
        self.assertEqual(held.status_code, 200)
        self.assertEqual(held.json()["retirement"]["status"], "cancelled")
        self.assertEqual(self.db.get_item(card_id).status.value, "retired")
        self.assertEqual(len(batch_items(self.db, batch_id)), 1)
        # The selection survives the hold.
        row = next(r for r in self._rows()["arms"] if r["path"] == arm)
        self.assertTrue(row["selected"])
        self.assertTrue(row["hold"])


if __name__ == "__main__":
    unittest.main()
