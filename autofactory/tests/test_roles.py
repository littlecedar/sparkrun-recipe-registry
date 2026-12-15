"""Roles file: roster guard, validation, six-layer resolution, store, API."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.omp_runner import DEFAULT_STAGE_SPECS
from autofactory.roles import (
    GLOBAL_ONLY,
    ROLE_TRACKS,
    RolesError,
    RolesStore,
    parse_roles,
    resolve_roles,
)


def _omp(**overrides):
    values = {
        "binary": "omp",
        "default_model": "@task",
        "stages": {"resolver_review": SimpleNamespace(model="@plan")},
        "configured_models": frozenset(),
        "configured_budgets": frozenset(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class RosterTests(unittest.TestCase):
    def test_roster_covers_every_stage_exactly_once(self) -> None:
        members = [*sum(ROLE_TRACKS.values(), ()), *GLOBAL_ONLY]
        self.assertEqual(sorted(members), sorted(DEFAULT_STAGE_SPECS))
        self.assertEqual(len(members), len(set(members)))
        self.assertEqual(len(members), 15)
        self.assertIn("discovery_review", GLOBAL_ONLY)
        self.assertIn("discovery_screen_review", GLOBAL_ONLY)


class ParseRolesTests(unittest.TestCase):
    def test_unknown_names_are_refused_by_name(self) -> None:
        with self.assertRaisesRegex(RolesError, "unknown roles key"):
            parse_roles({"bogus": 1})
        with self.assertRaisesRegex(RolesError, "unknown role stream 'bogus'"):
            parse_roles({"track": {"bogus": "@task"}})
        with self.assertRaisesRegex(RolesError, "unknown role step 'bogus'"):
            parse_roles({"stage": {"bogus": "@task"}})

    def test_empty_and_unknown_slots_are_refused(self) -> None:
        with self.assertRaisesRegex(RolesError, "must be a non-empty slot"):
            parse_roles({"default": "  "})
        with self.assertRaisesRegex(RolesError, "unknown slot '@nope'"):
            parse_roles({"default": "@nope"}, slots={"@task"})


class ResolveRolesTests(unittest.TestCase):
    def test_file_layers_outrank_config(self) -> None:
        choices = {
            "default": "@tiny",
            "track": {"support": "@smol"},
            "stage": {"fit": "@vision"},
        }
        resolved = resolve_roles(choices, _omp())
        self.assertEqual(resolved["fit"].model, "@vision")
        self.assertEqual(resolved["fit"].source, "stage")
        self.assertEqual(resolved["backlog"].model, "@smol")
        self.assertEqual(resolved["backlog"].source, "track")
        self.assertEqual(resolved["resolver"].model, "@tiny")
        self.assertEqual(resolved["resolver"].source, "default")

    def test_config_pin_and_code_exception_beat_the_config_default(self) -> None:
        omp = _omp(
            stages={
                "fit": SimpleNamespace(model="@opus"),
                "resolver_review": SimpleNamespace(model="@plan"),
            },
            configured_models=frozenset({"fit"}),
        )
        resolved = resolve_roles({}, omp)
        self.assertEqual(resolved["fit"].model, "@opus")
        self.assertEqual(resolved["fit"].source, "config")
        self.assertEqual(resolved["resolver_review"].model, "@plan")
        self.assertEqual(resolved["resolver_review"].source, "config")
        self.assertEqual(resolved["discovery"].model, "@task")
        self.assertEqual(resolved["discovery"].source, "config_default")

    def test_the_reviewer_inherits_the_global_default(self) -> None:
        resolved = resolve_roles({"default": "@tiny"}, _omp())
        self.assertEqual(resolved["resolver_review"].model, "@tiny")
        self.assertEqual(resolved["resolver_review"].source, "default")

    def test_every_layer_empty_means_no_model(self) -> None:
        resolved = resolve_roles({}, _omp(default_model="", stages={}))
        self.assertEqual(resolved["discovery"].model, "")
        self.assertEqual(resolved["discovery"].source, "none")
        # The reviewer keeps its code exception; only a screen choice outranks it.
        self.assertEqual(resolved["resolver_review"].model, "@plan")


class RolesStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.path = self.tmp / "omp-roles.json"
        self.store = RolesStore(self.path, omp=_omp())

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_write_is_immediate_and_resolved(self) -> None:
        report = self.store.write(
            {
                "default": "@tiny",
                "stage": {"fit": "@vision", "resolver_review": "@plan"},
            }
        )
        self.assertEqual(report["choices"]["default"], "@tiny")
        self.assertEqual(report["stages"]["fit"]["slot"], "@vision")
        self.assertEqual(report["stages"]["backlog"]["slot"], "@tiny")
        self.assertEqual(json.loads(self.path.read_text())["default"], "@tiny")

    def test_malformed_file_keeps_the_last_good_choices(self) -> None:
        self.store.write({"default": "@tiny", "stage": {"resolver_review": "@plan"}})
        self.path.write_text("{not json", encoding="utf-8")
        report = self.store.report()
        self.assertEqual(report["choices"]["default"], "@tiny")
        self.assertIn("omp-roles.json", report["file_error"])

    def test_same_slot_pair_saves(self) -> None:
        report = self.store.write({"default": "@plan"})
        self.assertEqual(report["stages"]["resolver"]["slot"], "@plan")
        self.assertEqual(report["stages"]["resolver_review"]["slot"], "@plan")
        self.assertEqual(self.store.resolve_stage("resolver_review").model, "@plan")

    def test_conversation_cap_round_trips(self) -> None:
        report = self.store.write({"conversation_max_bytes": 16_384})
        self.assertEqual(report["conversation_max_bytes"], 16_384)
        self.assertEqual(report["choices"]["conversation_max_bytes"], 16_384)
        self.assertEqual(self.store.conversation_max_bytes(), 16_384)
        self.assertEqual(
            json.loads(self.path.read_text())["conversation_max_bytes"], 16_384
        )

    def test_below_floor_cap_is_refused_and_stores_nothing(self) -> None:
        with self.assertRaisesRegex(RolesError, "between 16384 and 16777216"):
            self.store.write({"conversation_max_bytes": 4096})
        self.assertFalse(self.path.exists())
        self.assertEqual(self.store.conversation_max_bytes(), 262_144)

    def test_absent_cap_reports_the_default(self) -> None:
        self.store.write({"default": "@tiny"})
        self.assertEqual(self.store.report()["conversation_max_bytes"], 262_144)
        self.assertEqual(self.store.conversation_max_bytes(), 262_144)

    def test_refresh_catalog_reads_omp_slots(self) -> None:
        script = self.tmp / "omp"
        script.write_text(
            "#!/bin/sh\nprintf '%s' '{\"value\": {\"task\": \"m/task\", \"plan\": \"m/plan\"}}'\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        store = RolesStore(
            self.path, omp=_omp(binary=str(script))
        )
        self.assertTrue(store.catalog()["stale"])
        catalog = store.refresh_catalog()
        self.assertEqual(
            catalog["slots"],
            [
                {"slot": "@plan", "model": "m/plan"},
                {"slot": "@task", "model": "m/task"},
            ],
        )
        self.assertFalse(catalog["stale"])
        self.assertIsNone(catalog["error"])

    def test_failed_refresh_is_surfaced_and_saving_still_works(self) -> None:
        store = RolesStore(self.path, omp=_omp(binary=str(self.tmp / "missing-omp")))
        catalog = store.refresh_catalog()
        self.assertEqual(catalog["slots"], [])
        self.assertIn("error", catalog)
        self.assertTrue(catalog["error"])
        store.write({"default": "@tiny", "stage": {"resolver_review": "@plan"}})
        self.assertEqual(store.report()["choices"]["default"], "@tiny")


class ReviewerIndependenceTests(unittest.TestCase):
    """Independence is a separate agent session, not a separate model."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "omp-roles.json"
        self.omp = _omp(
            stages={
                "resolver": SimpleNamespace(model="@task"),
                "resolver_review": SimpleNamespace(model="@plan"),
            }
        )
        self.store = RolesStore(self.path, omp=self.omp)

    def test_the_same_slot_for_both_steps_saves_and_resolves(self) -> None:
        report = self.store.write(
            {"stage": {"resolver": "@task", "resolver_review": "@task"}}
        )
        self.assertEqual(report["stages"]["resolver"]["slot"], "@task")
        self.assertEqual(report["stages"]["resolver_review"]["slot"], "@task")
        self.assertEqual(self.store.resolve_stage("resolver_review").model, "@task")

    def test_a_global_default_equal_to_the_reviewer_saves(self) -> None:
        report = self.store.write({"default": "@plan"})
        self.assertEqual(report["stages"]["resolver"]["slot"], "@plan")
        self.assertEqual(report["stages"]["resolver_review"]["slot"], "@plan")

    def test_a_global_default_plus_a_reviewer_pin_resolves_each(self) -> None:
        report = self.store.write(
            {"default": "@tiny", "stage": {"resolver_review": "@plan"}}
        )
        self.assertEqual(report["stages"]["resolver"]["slot"], "@tiny")
        self.assertEqual(report["stages"]["resolver_review"]["slot"], "@plan")


class RolesAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.store = RolesStore(self.tmp / "omp-roles.json", omp=_omp())
        self.api = FactoryAPI(self.db, roles_store=self.store)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_get_put_and_one_event(self) -> None:
        response = self.api.handle("GET", "/api/roles")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["file"], str(self.store.path))
        response = self.api.handle(
            "PUT",
            "/api/roles",
            {
                "roles": {"default": "@tiny", "stage": {"resolver_review": "@plan"}},
                "actor": "tester",
            },
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["stages"]["backlog"]["slot"], "@tiny")
        events = self.db.list_events(entity_type="roles")
        self.assertEqual([event.event_type for event in events], ["roles.updated"])
        self.assertEqual(events[0].actor, "tester")

    def test_bad_write_is_a_readable_400(self) -> None:
        response = self.api.handle(
            "PUT", "/api/roles", {"roles": {"stage": {"bogus": "@task"}}}
        )
        self.assertEqual(response.status, 400)
        self.assertIn("unknown role step 'bogus'", response.body["detail"])

    def test_absent_store_is_a_409(self) -> None:
        bare = FactoryAPI(self.db)
        self.assertEqual(bare.handle("GET", "/api/roles").status, 409)
        self.assertEqual(
            bare.handle("PUT", "/api/roles", {"roles": {}}).status, 409
        )
        self.assertEqual(bare.handle("POST", "/api/roles/refresh", {}).status, 409)

    def test_status_reports_whether_budgets_are_written(self) -> None:
        self.assertFalse(self.api.get_status()["budgets_configured"])
        configured = FactoryAPI(self.db, budgets_configured=True)
        self.assertTrue(configured.get_status()["budgets_configured"])
