"""Operator-curated Discovery sources: validation, persistence, API, sweep context, prompt rule."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
import urllib.request

from autofactory import discovery_sources
from autofactory.api import FactoryAPI
from autofactory.db import FactoryDB
from autofactory.discovery_sources import (
    DiscoverySourcesError,
    MAX_QUERY_LENGTH,
    MAX_SOURCES,
    add_source,
    describe,
    load_sources,
    normalize_source,
    remove_source,
)
from autofactory.models import NotFoundError
from autofactory.omp_runner import OmpRunResult, load_stage_prompt
from autofactory.pipeline.discovery import run_discovery_sweep
from tests.support import FactoryTestServer


class _CapturingOmp:
    """Minimal OmpRunner stand-in that records the stage input block."""

    def __init__(self) -> None:
        self.calls = 0
        self.context_block = ""

    def run_stage(self, stage: str, **kwargs: object) -> OmpRunResult:
        self.calls += 1
        self.context_block = str(kwargs["context_block"])
        return OmpRunResult(ok=True, stage=stage, returncode=0, payload={"candidates": []})


class DiscoverySourcesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.path = self.root / discovery_sources.DISCOVERY_SOURCES_FILE_NAME
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _assert_rejected(self, kind: str, value: str, needle: str) -> None:
        with self.assertRaises(DiscoverySourcesError) as ctx:
            add_source(self.db, self.path, kind, value)
        self.assertIn(needle, str(ctx.exception))
        self.assertFalse(self.path.exists(), "a rejected lead must not create the file")

    def test_validation_rejects_bad_leads(self) -> None:
        self._assert_rejected("url", "ftp://example.com/x", "absolute http(s)")
        self._assert_rejected("url", "https://", "absolute http(s)")
        self._assert_rejected("url", "https://example.com/" + "a" * 500, "at most 500")
        self._assert_rejected("query", "   ", "non-empty")
        self._assert_rejected("query", "x" * (MAX_QUERY_LENGTH + 1), "at most 200")
        self._assert_rejected("page", "anything", "kind must be")

    def test_normalization_boundaries(self) -> None:
        self.assertEqual(normalize_source("query", "  qwen   3  nvfp4 "), ("query", "qwen 3 nvfp4"))
        self.assertEqual(normalize_source("query", "x" * MAX_QUERY_LENGTH)[1], "x" * MAX_QUERY_LENGTH)
        self.assertEqual(
            normalize_source("url", "HTTPS://Example.COM/Path?q=1"),
            ("url", "https://example.com/Path?q=1"),
        )
        exact_url = "https://example.com/" + "a" * (500 - len("https://example.com/"))
        self.assertEqual(normalize_source("url", exact_url)[1], exact_url)

    def test_persistence_round_trip_and_audit(self) -> None:
        url = add_source(self.db, self.path, "url", "https://huggingface.co/org/model")
        query = add_source(self.db, self.path, "query", "nvfp4 llama.cpp")

        document = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(document["version"], 1)
        self.assertEqual(
            [row["value"] for row in document["sources"]],
            ["https://huggingface.co/org/model", "nvfp4 llama.cpp"],
        )
        self.assertEqual(load_sources(self.path), document["sources"])
        self.assertEqual(len(url["id"]), 12)
        self.assertEqual(url["added_by"], "operator")
        self.assertTrue(url["added_at"])
        self.assertNotEqual(url["id"], query["id"])
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())

        events = [
            event
            for event in self.db.list_events(entity_type="discovery")
            if event.event_type == "discovery.sources_updated"
        ]
        self.assertEqual([event.payload["action"] for event in events], ["added", "added"])
        self.assertEqual(events[0].actor, "operator")
        self.assertEqual(events[0].payload["kind"], "url")
        self.assertEqual(events[0].payload["value"], "https://huggingface.co/org/model")
        self.assertEqual(events[1].payload["kind"], "query")

    def test_duplicate_and_cap(self) -> None:
        add_source(self.db, self.path, "url", "https://huggingface.co/org/model")
        with self.assertRaises(DiscoverySourcesError) as ctx:
            add_source(self.db, self.path, "url", "HTTPS://HUGGINGFACE.CO/org/model")
        self.assertIn("already listed", str(ctx.exception))

        add_source(self.db, self.path, "query", "NVFP4   LLM")
        with self.assertRaises(DiscoverySourcesError) as ctx:
            add_source(self.db, self.path, "query", "nvfp4 llm")
        self.assertIn("already listed", str(ctx.exception))

        for index in range(MAX_SOURCES - 2):
            add_source(self.db, self.path, "query", f"lead {index}")
        self.assertEqual(len(load_sources(self.path)), MAX_SOURCES)
        with self.assertRaises(DiscoverySourcesError) as ctx:
            add_source(self.db, self.path, "query", "one lead too many")
        self.assertIn("full", str(ctx.exception))
        self.assertEqual(len(load_sources(self.path)), MAX_SOURCES)

    def test_malformed_file_is_surfaced_and_never_overwritten(self) -> None:
        bad_documents = [
            "{not json",
            json.dumps([]),
            json.dumps({"version": 2, "sources": []}),
            json.dumps({"version": 1, "sources": {}}),
            json.dumps({"version": 1, "sources": [{"kind": "url", "value": "https://example.com"}]}),
            json.dumps(
                {
                    "version": 1,
                    "sources": [
                        {"id": "a", "kind": "query", "value": "same"},
                        {"id": "b", "kind": "query", "value": "SAME"},
                    ],
                }
            ),
            json.dumps(
                {
                    "version": 1,
                    "sources": [{"id": "a", "kind": "url", "value": "ftp://example.com"}],
                }
            ),
        ]
        for text in bad_documents:
            with self.subTest(text=text[:60]):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaises(DiscoverySourcesError):
                    load_sources(self.path)
                with self.assertRaises(DiscoverySourcesError):
                    add_source(self.db, self.path, "query", "new lead")
                self.assertEqual(self.path.read_text(encoding="utf-8"), text)
                report = describe(self.path)
                self.assertEqual(report["file"], str(self.path))
                self.assertEqual(report["sources"], [])
                self.assertTrue(report["file_error"])

    def test_remove_round_trip_and_unknown_id(self) -> None:
        record = add_source(self.db, self.path, "query", "nvfp4 llama.cpp")
        removed = remove_source(self.db, self.path, record["id"])
        self.assertEqual(removed["id"], record["id"])
        self.assertEqual(load_sources(self.path), [])
        with self.assertRaises(NotFoundError):
            remove_source(self.db, self.path, record["id"])
        events = [
            event
            for event in self.db.list_events(entity_type="discovery")
            if event.event_type == "discovery.sources_updated"
        ]
        self.assertEqual([event.payload["action"] for event in events], ["added", "removed"])


class DiscoverySourcesApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()
        self.api = FactoryAPI(self.db)
        self.srv = FactoryTestServer(self.api).start(background=True)

    def tearDown(self) -> None:
        self.srv.stop()
        self.db.close()
        self._td.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, str]:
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

    def test_sources_api_crud_and_errors(self) -> None:
        status, raw = self._req("GET", "/api/discovery/sources")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(
            body["file"], str(self.root / discovery_sources.DISCOVERY_SOURCES_FILE_NAME)
        )
        self.assertIsNone(body["file_error"])
        self.assertEqual(body["sources"], [])

        status, raw = self._req(
            "POST",
            "/api/discovery/sources",
            {"kind": "url", "value": "https://huggingface.co/org/fresh"},
        )
        self.assertEqual(status, 201)
        source = json.loads(raw)["source"]
        self.assertEqual(source["kind"], "url")
        self.assertEqual(source["value"], "https://huggingface.co/org/fresh")
        self.assertEqual(source["added_by"], "operator")
        self.assertEqual(len(source["id"]), 12)

        status, raw = self._req("GET", "/api/discovery/sources")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["sources"], [source])

        status, raw = self._req(
            "POST",
            "/api/discovery/sources",
            {"kind": "url", "value": "https://huggingface.co/org/fresh"},
        )
        self.assertEqual(status, 400)
        self.assertIn("already listed", json.loads(raw)["detail"])

        status, raw = self._req(
            "POST", "/api/discovery/sources", {"kind": "url", "value": "ftp://example.com/x"}
        )
        self.assertEqual(status, 400)
        self.assertIn("absolute http(s)", json.loads(raw)["detail"])

        status, raw = self._req(
            "POST", "/api/discovery/sources", {"kind": "query", "value": "  "}
        )
        self.assertEqual(status, 400)
        self.assertIn("non-empty", json.loads(raw)["detail"])

        status, raw = self._req(
            "POST",
            "/api/discovery/sources",
            {"kind": "query", "value": "x" * (MAX_QUERY_LENGTH + 1)},
        )
        self.assertEqual(status, 400)
        self.assertIn("at most 200", json.loads(raw)["detail"])

        status, raw = self._req(
            "DELETE", "/api/discovery/sources", {"id": "does-not-exist"}
        )
        self.assertEqual(status, 404)
        self.assertIn("unknown discovery source", json.loads(raw)["detail"])

        status, raw = self._req("DELETE", "/api/discovery/sources", {"id": source["id"]})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)["removed"])
        status, raw = self._req("GET", "/api/discovery/sources")
        self.assertEqual(json.loads(raw)["sources"], [])

        events = [
            event
            for event in self.db.list_events(entity_type="discovery")
            if event.event_type == "discovery.sources_updated"
        ]
        self.assertEqual([event.payload["action"] for event in events], ["added", "removed"])

    def test_malformed_file_surfaces_in_get_and_blocks_writes(self) -> None:
        path = self.root / discovery_sources.DISCOVERY_SOURCES_FILE_NAME
        path.write_text("{not json", encoding="utf-8")
        status, raw = self._req("GET", "/api/discovery/sources")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["sources"], [])
        self.assertIn("discovery-sources.json", body["file_error"])

        status, raw = self._req(
            "POST", "/api/discovery/sources", {"kind": "query", "value": "anything"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(path.read_text(encoding="utf-8"), "{not json")


class DiscoverySweepSourcesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.path = self.root / discovery_sources.DISCOVERY_SOURCES_FILE_NAME
        self.db = FactoryDB(self.root / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _sweep(self, omp: _CapturingOmp, sources_path: Path | None):
        return run_discovery_sweep(
            self.db,
            omp,  # type: ignore[arg-type]
            repo_dir=self.root,
            transcript_dir=self.root / "t",
            run_id="disc-src",
            sources_path=sources_path,
        )

    def test_sweep_context_carries_operator_sources(self) -> None:
        add_source(self.db, self.path, "url", "https://huggingface.co/org/new-model")
        add_source(self.db, self.path, "query", "nvfp4 llama.cpp")
        omp = _CapturingOmp()
        result = self._sweep(omp, self.path)
        self.assertTrue(result.ok)
        self.assertEqual(omp.calls, 1)
        context = json.loads(omp.context_block)
        self.assertEqual(
            context["sources"],
            {
                "urls": ["https://huggingface.co/org/new-model"],
                "queries": ["nvfp4 llama.cpp"],
            },
        )
        self.assertEqual(context["existing_models_count"], 0)

    def test_sweep_context_is_unchanged_without_sources(self) -> None:
        for sources_path in (self.path, None):
            with self.subTest(sources_path=sources_path):
                omp = _CapturingOmp()
                result = self._sweep(omp, sources_path)
                self.assertTrue(result.ok)
                self.assertEqual(
                    set(json.loads(omp.context_block)),
                    {
                        "existing_models_count",
                        "existing_models",
                        "census",
                        "live_arms",
                        "focus_hint",
                        "mode",
                        "operator_request",
                        "operator_urls",
                    },
                )

    def test_sweep_fails_closed_on_malformed_sources(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        omp = _CapturingOmp()
        result = self._sweep(omp, self.path)
        self.assertFalse(result.ok)
        self.assertIn("discovery_sources", result.error)
        self.assertEqual(omp.calls, 0)


class DiscoveryPromptTests(unittest.TestCase):
    def test_prompt_carries_the_source_lead_rule(self) -> None:
        prompt = load_stage_prompt("discovery")
        self.assertIn("operator-curated `sources` block", prompt)
        self.assertIn("read every listed URL", prompt)
        self.assertIn("run every listed search query", prompt)
        self.assertIn("look beyond them only if budget remains", prompt)
        self.assertIn("no-duplicates rule still applies", prompt)


if __name__ == "__main__":
    unittest.main()
