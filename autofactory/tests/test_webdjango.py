"""Django admin sidecar tests.

Skipped unless the optional ``web`` extra is installed (``autofactory[web]``).
No Django import happens at module scope, so the default stdlib discovery run
skips this module cleanly.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.leases import LeaseManager
from autofactory.models import GateStatus
from autofactory.server import AutofactoryServer
from tests.support import make_test_fleet_config

HAVE_DJANGO = importlib.util.find_spec("django") is not None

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
        cls._td = tempfile.TemporaryDirectory()
        root = Path(cls._td.name)
        cls.factory_path = root / "factory.db"
        cls.admin_path = root / "admin.db"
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

        os.environ["AUTOFACTORY_FACTORY_DB"] = str(cls.factory_path)
        os.environ["AUTOFACTORY_ADMIN_DB"] = str(cls.admin_path)
        os.environ["DJANGO_SETTINGS_MODULE"] = "autofactory.webdjango.settings"

        import django

        django.setup()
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
        cls._td.cleanup()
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
            stage="discovery",
            status="queued",
            model_repo="org/t9-disc",
            spec={"source_urls": ["https://example.com/t9"], "quantization": "bf16"},
        )
        cls.store.open_gate(
            "item-t9",
            "post_fit",
            "t9 seeded gate",
            gate_id="gate-t9",
            actor="operator",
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

        cls.lm = LeaseManager(cls.store, cls.fleet)
        cls.api = FactoryAPI(cls.store, lease_manager=cls.lm)
        cls.server = AutofactoryServer(cls.api, host="127.0.0.1", port=0).start(background=True)
        cls._old_board_url = os.environ.get("AUTOFACTORY_BOARD_API_URL")
        os.environ["AUTOFACTORY_BOARD_API_URL"] = cls.server.base_url

        from django.conf import settings as django_settings

        if not django_settings.configured:
            os.environ["AUTOFACTORY_FACTORY_DB"] = str(cls.factory_path)
            os.environ["AUTOFACTORY_ADMIN_DB"] = str(cls.admin_path)
            os.environ["DJANGO_SETTINGS_MODULE"] = "autofactory.webdjango.settings"
        import django

        django.setup()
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
            ("/board/", ["t9 seeded item", "t9 discovery candidate", "item-t9"]),
            ("/board/gates/", ["t9 seeded gate", "gate-t9"]),
            ("/board/fleet/", ["node-31", "t9 seeded lease"]),
            ("/board/shipped/", ["t9 shipped item", "item-shipped"]),
            ("/board/receipts/", ["rcpt-t9", "recipes/t9/recipe.yml"]),
        ]
        for path, needles in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode("utf-8")
                for needle in needles:
                    self.assertIn(needle, body)

    def test_graph_json_matches_api(self) -> None:
        response = self.client.get("/board/graph/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), self.api.get_graph())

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
        body = b"".join(response.streaming_content).decode("utf-8")
        self.assertIn('"event_type": "item.created"', body)

    def test_static_assets_from_finders(self) -> None:
        for asset in ("/static/app.css", "/static/board-dagr.js"):
            with self.subTest(asset=asset):
                response = self.client.get(asset, streaming=True)
                self.assertEqual(response.status_code, 200)
                self.assertGreater(len(b"".join(response.streaming_content)), 0)


if __name__ == "__main__":
    unittest.main()
