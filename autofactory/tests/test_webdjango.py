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
import unittest

from autofactory.db import FactoryDB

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


if __name__ == "__main__":
    unittest.main()
