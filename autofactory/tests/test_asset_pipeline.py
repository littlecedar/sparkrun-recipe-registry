"""Asset acquisition pipeline: schema, dedup, lifecycle, rejection, scheduler, reporting."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from autofactory import daily, gates, storage
from autofactory.api import FactoryAPI
from autofactory.autonomy import AutonomyStore, GatePolicySnapshot
from autofactory.db import FactoryDB, SCHEMA_VERSION
from autofactory.leases import LeaseManager
from autofactory.limits import SchedulerLimits
from autofactory.models import (
    AssetAcquisitionError,
    GateStatus,
    GateType,
    ItemKind,
    ItemStatus,
    Stage,
    Track,
)
import autofactory.pipeline.support as support_mod
from autofactory.pipeline.asset import (
    MissingAssetIdentity,
    build_key,
    build_requirement_identity,
    download_key,
    ensure_asset_for_consumer,
    missing_asset_from_preflight,
    resolve_download_size,
    run_asset_stage,
    validate_build_requirement,
)
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.runtime import make_head_asset_acquirer
from autofactory.ssh import SSHResult
from autofactory.scheduler import (
    FactoryScheduler,
    active_run_counts,
    order_dispatch_candidates,
    rank_queued_items,
)
from tests.support import make_test_fleet_config
from tests.test_db import _V32_ITEMS_DDL, _V32_STAGE_RUNS_DDL

REVISION = "a" * 40


def _checker(states):
    """A checker returning each provided AssetCheckResult in order."""
    queue = list(states)

    def _check(_item):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return _check


def _missing(summary="head snapshot missing"):
    return AssetCheckResult(
        True,
        False,
        summary,
        details={"snapshot_status": "missing", "model_repo": "Org/Model", "model_revision": REVISION},
    )


def _ok():
    return AssetCheckResult(
        False,
        False,
        "head snapshot ok",
        details={"snapshot_status": "ok"},
    )


class AssetKeyAndPreflightTests(unittest.TestCase):
    def test_download_key_normalizes_tier_and_requires_revision(self) -> None:
        self.assertEqual(
            download_key("Org/Model:Mix-15.7G", REVISION),
            f"download:Org/Model@{REVISION}",
        )
        with self.assertRaises(MissingAssetIdentity):
            download_key("Org/Model", "")
        with self.assertRaises(MissingAssetIdentity):
            download_key("", REVISION)

    def test_build_key_is_content_addressed_and_canonical(self) -> None:
        requirement = {
            "kind": "build",
            "package": "demo-image",
            "dockerfile": "recipes/x/Dockerfile",
            "tag": "v1",
            "recipe_path": "recipes/x/arm.yaml",
            "summary": "build it",
        }
        first = build_key(requirement)
        same = build_key({**requirement, "summary": "different prose"})
        same_again = build_key(dict(requirement))
        different = build_key({**requirement, "tag": "v2"})
        self.assertEqual(first, same)
        self.assertEqual(first, same_again)
        self.assertNotEqual(first, different)
        self.assertTrue(first.startswith("build:"))
        self.assertEqual(first.count(":"), 1)

    def test_missing_asset_from_preflight_only_for_downloadable_snapshots(self) -> None:
        def result(status: str, preflight_status: str, snaps: list[str]):
            return SimpleNamespace(
                status=status,
                preflight=SimpleNamespace(
                    status=preflight_status,
                    snapshots=[SimpleNamespace(status=s, ok=s == "ok") for s in snaps],
                ),
            )

        self.assertTrue(
            missing_asset_from_preflight(result("preflight_failed", "cache_unhealthy", ["missing"]))
        )
        self.assertTrue(
            missing_asset_from_preflight(result("preflight_failed", "cache_unhealthy", ["corrupt"]))
        )
        self.assertFalse(
            missing_asset_from_preflight(
                result("preflight_failed", "cache_unhealthy", ["pool_unhealthy"])
            )
        )
        self.assertFalse(missing_asset_from_preflight(result("healthy", "ok", [])))

    def test_resolve_download_size_uses_hf_metadata_and_fails_closed(self) -> None:
        seen: list[tuple[str, str]] = []

        def inspector(model_repo: str, revision: str):
            seen.append((model_repo, revision))
            return SimpleNamespace(total_size_bytes=1234, used_storage_bytes=9999)

        self.assertEqual(
            resolve_download_size("Org/Model:mxfp4", REVISION, inspector), 1234
        )
        self.assertEqual(seen, [("Org/Model", REVISION)])
        self.assertEqual(
            resolve_download_size(
                "Org/Model",
                REVISION,
                lambda _repo, _rev: SimpleNamespace(
                    total_size_bytes=True, used_storage_bytes=5678
                ),
            ),
            5678,
        )

        def boom(_repo: str, _rev: str):
            raise RuntimeError("HF metadata unavailable")

        self.assertIsNone(resolve_download_size("Org/Model", REVISION, boom))
        self.assertIsNone(
            resolve_download_size(
                "Org/Model",
                REVISION,
                lambda _repo, _rev: SimpleNamespace(
                    total_size_bytes=0, used_storage_bytes=None
                ),
            )
        )
        self.assertIsNone(resolve_download_size("Org/Model", REVISION, None))
        self.assertIsNone(resolve_download_size("", REVISION, inspector))


class AssetRequirementIdentityTests(unittest.TestCase):
    """Content-addressed asset admission: validation, dedupe, legacy reuse."""

    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        (self.root / "recipes" / "ds4").mkdir(parents=True)
        (self.root / "recipes" / "ds4" / "arm.yaml").write_text(
            "model: deepseek-ai/DeepSeek-V4.1-Flash-1214\nruntime: vllm\n",
            encoding="utf-8",
        )
        (self.root / "recipes" / "ds4" / "Dockerfile.vllm").write_text(
            "FROM scratch\n", encoding="utf-8"
        )
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _requirement(self, **overrides: object) -> dict:
        requirement = {
            "kind": "build",
            "package": "littlecedar-llamacpp",
            "dockerfile": "recipes/ds4/Dockerfile.vllm",
            "tag": "vllm-test",
            "recipe_path": "recipes/ds4/arm.yaml",
            "build_args": {"MODEL_NAME": "deepseek-ai/DeepSeek-V4.1-Flash-1214"},
        }
        requirement.update(overrides)
        return requirement

    def _consumer(self, title: str = "Consumer", **fields: object):
        data = {
            "kind": ItemKind.MODEL,
            "title": title,
            "stage": Stage.PRE_PRODUCTION,
            "status": ItemStatus.QUEUED,
        }
        data.update(fields)
        return self.db.create_item(**data)

    def test_recipe_path_must_exist_or_be_declared_new(self) -> None:
        consumer = self._consumer("Recipe path consumer")
        missing = self._requirement(recipe_path="recipes/ds4/missing.yaml")
        with self.assertRaises(Exception) as raised:
            ensure_asset_for_consumer(
                self.db,
                consumer,
                kind="build",
                requirements=[missing],
                actor="test",
                repo_dir=self.root,
            )
        self.assertIn("does not exist", str(raised.exception))
        self.assertEqual(self.db.list_items(kind=ItemKind.ASSET), [])

        declared = self._requirement(
            recipe_path="recipes/ds4/missing.yaml", new_recipe=True
        )
        ensured = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="build",
            requirements=[declared],
            actor="test",
            repo_dir=self.root,
        )
        self.assertTrue(ensured.created)
        self.assertEqual(
            ensured.asset.spec["asset"]["requirement_key"],
            build_key(declared, repo_dir=self.root),
        )

    def test_duplicate_fit_payload_is_rejected_for_missing_path_and_mismatches(self) -> None:
        consumer = self._consumer(
            "weightless-steer GLP v3 vLLM plugin with DeepSeek-V4.1-Flash-1214 GLP-L40 vector",
            model_repo="",
            runtime_name="vllm",
            spec={
                "source_urls": [
                    "https://github.com/msuiche/weightless",
                    "https://weightle.ss/",
                    "https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40",
                ],
                "rationale": "1214 GLP-L40 vector",
                "existing_recipe": "recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml",
            },
        )
        bad = self._requirement(
            tag="vllm-glp-steer",
            recipe_path="recipes/ds4/deepseek-v4.1-flash-1017-vllm-weightless.yaml",
            build_args={
                "MODEL_NAME": "deepseek-ai/DeepSeek-V4.1-Flash",
                "WEIGHTLESS_STEER_PATH": "/vectors/glp-v3.gguf",
            },
        )
        with self.assertRaises(Exception) as raised:
            ensure_asset_for_consumer(
                self.db,
                consumer,
                kind="build",
                requirements=[bad],
                actor="test",
                repo_dir=self.root,
            )
        self.assertIn("does not exist", str(raised.exception))

        # Even when the recipe path exists, checkpoint/vector contradictions refuse it.
        bad_path = self.root / bad["recipe_path"]
        bad_path.write_text("model: deepseek-ai/DeepSeek-V4.1-Flash-1017\n", encoding="utf-8")
        with self.assertRaises(Exception) as mismatch:
            ensure_asset_for_consumer(
                self.db,
                consumer,
                kind="build",
                requirements=[bad],
                actor="test",
                repo_dir=self.root,
            )
        message = str(mismatch.exception)
        self.assertTrue(
            "checkpoint mismatch" in message or "build arg MODEL_NAME" in message,
            message,
        )
        self.assertEqual(self.db.list_items(kind=ItemKind.ASSET), [])

    def test_preprod_rejects_invalid_duplicate_fit_without_creating_an_asset(self) -> None:
        item = self._consumer(
            "weightless-steer GLP v3 vLLM plugin with DeepSeek-V4.1-Flash-1214 GLP-L40 vector",
            model_repo="",
            runtime_name="vllm",
            spec={
                "source_urls": [
                    "https://github.com/msuiche/weightless",
                    "https://weightle.ss/",
                    "https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40",
                ],
                "rationale": "1214 GLP-L40 vector",
                "existing_recipe": "recipes/ds4/deepseek-v4.1-flash-1017-aneda-tp4-1m-oea.yaml",
            },
        )
        bad = self._requirement(
            tag="vllm-glp-steer",
            recipe_path="recipes/ds4/deepseek-v4.1-flash-1017-vllm-weightless.yaml",
            build_args={
                "MODEL_NAME": "deepseek-ai/DeepSeek-V4.1-Flash",
                "WEIGHTLESS_STEER_PATH": "/vectors/glp-v3.gguf",
            },
        )
        result = run_preprod_stage(
            self.db,
            None,  # type: ignore[arg-type]
            self.db.get_item(item.id),
            source_repo=self.root,
            workspaces_root=self.root / "workspaces",
            transcript_dir=self.root / "transcript",
            asset_checker=lambda _item: AssetCheckResult(
                needs_download=False,
                needs_container_build=True,
                details={"build": bad},
            ),
            actor="test",
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.exec_status, "invalid_build_requirement")
        self.assertEqual(result.error_class, "ContainerBuildError")
        self.assertEqual(self.db.list_items(kind=ItemKind.ASSET), [])
    def test_preprod_defers_declared_new_build_requirement(self) -> None:
        """A fit declaring new_recipe:true defers build admission until after authoring."""
        import subprocess

        item = self._consumer(
            "Cyber-Frost EXL3 vLLM arm",
            model_repo="Mia-AiLab/Cyber-Frost-35B-EXL3-16GB",
            model_revision="914f7cdc0c3fb365809c3186b3d2234442fe4e6c",
            runtime_name="vllm",
            fit={
                "needs_download": False,
                "needs_container_build": True,
                "container_build": {
                    "package": "littlecedar-vllm",
                    "dockerfile": "recipes/cybersec/Dockerfile.vllm-exl3",
                    "tag": "vllm-exl3",
                    "recipe_path": "recipes/cybersec/cyber-frost-35b-exl3-vllm.yaml",
                    "new_recipe": True,
                    "build_args": {
                        "MODEL_NAME": "Mia-AiLab/Cyber-Frost-35B-EXL3-16GB"
                    },
                },
            },
        )
        # Set up a minimal git repo so the workspace clone succeeds.
        bare = self.root / "origin.git"
        bare.mkdir()
        subprocess.run(
            ["git", "init", "--bare", "-b", "main"],
            cwd=bare, check=True, capture_output=True,
        )
        src = self.root / "source"
        subprocess.run(
            ["git", "clone", str(bare), str(src)],
            cwd=self.root, check=True, capture_output=True,
        )
        (src / "README.md").write_text("# test\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=src, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "init"],
            cwd=src, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "push", "-u", "origin", "main"],
            cwd=src, check=True, capture_output=True,
        )

        omp = mock.Mock()
        omp.transcript_path.return_value = self.root / "transcript" / "t.jsonl"
        omp.run_stage.return_value = SimpleNamespace(
            ok=False,
            error_class="TestError",
            error_detail="intentional test failure",
            cost_usd=0.0,
            tokens_in=0,
            tokens_out=0,
            model="test",
            provider="test",
            transcript_path=str(self.root / "transcript" / "t.jsonl"),
        )
        result = run_preprod_stage(
            self.db,
            omp,
            self.db.get_item(item.id),
            source_repo=src,
            workspaces_root=self.root / "workspaces",
            transcript_dir=self.root / "transcript",
            asset_checker=lambda _item: AssetCheckResult(
                needs_download=False,
                needs_container_build=True,
                details={},
            ),
            actor="test",
        )
        # The declared-new recipe must NOT be rejected at admission time with
        # invalid_build_requirement. The omp failure is expected.
        self.assertNotEqual(result.exec_status, "invalid_build_requirement")
        self.assertEqual(self.db.list_items(kind=ItemKind.ASSET), [])

    def test_vector_and_runtime_mismatches_are_rejected(self) -> None:
        consumer = self._consumer(
            "GLP-L40 steering plugin with DeepSeek-V4.1-Flash-1214",
            runtime_name="vllm",
            spec={
                "rationale": "GLP-L40 vector",
                "source_urls": [
                    "https://huggingface.co/msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40"
                ],
            },
        )
        wrong_vector = self._requirement(
            build_args={
                "MODEL_NAME": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
                "WEIGHTLESS_STEER_PATH": "/vectors/glp-v3.gguf",
            }
        )
        with self.assertRaises(Exception) as vector_raised:
            validate_build_requirement(wrong_vector, consumer, repo_dir=self.root)
        self.assertIn("vector", str(vector_raised.exception).lower())

        wrong_runtime = self._requirement(
            recipe_path="recipes/ds4/arm.yaml",
            build_args={"MODEL_NAME": "deepseek-ai/DeepSeek-V4.1-Flash-1214"},
        )
        consumer = self.db.update_item(
            consumer.id,
            expected_version=consumer.version,
            runtime_name="sglang",
            actor="test",
        )
        with self.assertRaises(Exception) as runtime_raised:
            validate_build_requirement(wrong_runtime, consumer, repo_dir=self.root)
        self.assertIn("runtime", str(runtime_raised.exception).lower())

    def test_content_addressed_dedupe_across_consumers_and_support_cards(self) -> None:
        requirement = self._requirement()
        first = self._consumer("Build consumer")
        support = self._consumer(
            "Technical support: Build container image for Build consumer",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
        )
        ensured = ensure_asset_for_consumer(
            self.db,
            first,
            kind="build",
            requirements=[requirement],
            actor="test",
            repo_dir=self.root,
        )
        attached = ensure_asset_for_consumer(
            self.db,
            support,
            kind="build",
            requirements=[requirement],
            actor="test",
            repo_dir=self.root,
        )
        self.assertTrue(ensured.created)
        self.assertFalse(attached.created)
        self.assertEqual(attached.asset.id, ensured.asset.id)
        cards = self.db.list_items(kind=ItemKind.ASSET)
        self.assertEqual(len(cards), 1)
        self.assertEqual(
            sorted(self.db.get_blocked(ensured.asset.id)),
            sorted([first.id, support.id]),
        )
        self.assertTrue(
            ensured.asset.spec["asset"]["key"].startswith("build:")
        )
        self.assertEqual(
            ensured.asset.spec["asset"]["key"].count(":"), 1
        )

    def test_legacy_consumer_prefixed_key_is_reused_by_requirement_digest(self) -> None:
        requirement = self._requirement(tag="legacy-tag")
        identity = build_requirement_identity(requirement, repo_dir=self.root)
        legacy_key = f"build:item-old-consumer:{identity['base_digest']}"
        legacy = self.db.create_item(
            kind=ItemKind.ASSET,
            title="Legacy build card",
            spec={
                "asset": {
                    "key": legacy_key,
                    "kind": "build",
                    "requirements": [requirement],
                    "consumer_item_id": "item-old-consumer",
                },
                "no_pr_reason": "asset acquisition; no repository change",
            },
        )
        consumer = self._consumer("New consumer")
        ensured = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="build",
            requirements=[requirement],
            actor="test",
            repo_dir=self.root,
        )
        self.assertFalse(ensured.created)
        self.assertEqual(ensured.asset.id, legacy.id)
        self.assertEqual(self.db.get_blockers(consumer.id), [legacy.id])
        self.assertEqual(len(self.db.list_items(kind=ItemKind.ASSET)), 1)

    def test_done_asset_result_is_reused_across_consumers(self) -> None:
        requirement = self._requirement(tag="done-tag")
        first = self._consumer("Done consumer")
        asset = ensure_asset_for_consumer(
            self.db,
            first,
            kind="build",
            requirements=[requirement],
            actor="test",
            repo_dir=self.root,
        ).asset
        asset = self.db.transition_item(
            asset.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        with tempfile.TemporaryDirectory() as td:
            store = AutonomyStore(Path(td) / "gate-autonomy.json")
            self.db.gate_creation_policy = lambda: GatePolicySnapshot(
                store.resolve(), store.resolve_classes(), None
            )
            result = run_asset_stage(
                self.db,
                self.db.get_item(asset.id),
                asset_checker=None,
                asset_acquirer=lambda item, info: [
                    {"package": "littlecedar-llamacpp", "digest": "sha256:" + "d" * 64}
                ],
                actor="test",
            )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(self.db.get_item(asset.id).stage, Stage.DONE)

        second = self._consumer("Second done consumer")
        reused = ensure_asset_for_consumer(
            self.db,
            second,
            kind="build",
            requirements=[requirement],
            actor="test",
            repo_dir=self.root,
        )
        self.assertTrue(reused.satisfied)
        self.assertEqual(reused.asset.id, asset.id)
        self.assertEqual(self.db.get_blockers(second.id), [asset.id])
        self.assertEqual(len(self.db.list_items(kind=ItemKind.ASSET)), 1)


class AssetSchemaAndDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _consumer(self, title="Consumer") -> object:
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title=title,
            model_repo="Org/Model",
            model_revision=REVISION,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )

    def test_schema_37_and_live_asset_unique_index(self) -> None:
        conn = self.db._conn()
        row = conn.execute(
            "SELECT description FROM schema_migrations WHERE version = 37"
        ).fetchone()
        assert row is not None
        index = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_items_live_asset_key'"
        ).fetchone()
        assert index is not None

        one = self._consumer("one")
        two = self._consumer("two")
        key = download_key("Org/Model", REVISION)
        first, created = self.db.ensure_asset_acquisition(
            one.id,
            key=key,
            title="Download checkpoint",
            spec={"asset": {"key": key, "kind": "download"}},
            model_repo="Org/Model",
            model_revision=REVISION,
        )
        self.assertTrue(created)
        same, created_again = self.db.ensure_asset_acquisition(
            two.id,
            key=key,
            title="Duplicate",
            spec={"asset": {"key": key, "kind": "download"}},
        )
        self.assertFalse(created_again)
        self.assertEqual(same.id, first.id)
        self.assertEqual(sorted(self.db.get_blocked(first.id)), sorted([one.id, two.id]))
        self.assertEqual(self.db.get_blockers(one.id), [first.id])
        self.assertEqual(self.db.get_blockers(two.id), [first.id])
        # A second live card for the same key violates the partial unique index.
        with self.assertRaises(Exception):
            self.db.create_item(
                kind=ItemKind.ASSET,
                title="Duplicate live",
                spec={"asset": {"key": key, "kind": "download"}},
            )
        self.assertEqual(
            len(
                [
                    event
                    for event in self.db.list_events(entity_id=one.id)
                    if event.event_type == "asset.acquisition_required"
                ]
            ),
            1,
        )
        self.assertEqual(
            len(
                [
                    event
                    for event in self.db.list_events(entity_id=first.id)
                    if event.event_type == "asset.acquisition_linked"
                ]
            ),
            2,
        )
        # Retiring the card frees the key for a new live card.
        self.db.transition_item(
            first.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        self.db.transition_item(
            first.id,
            to_stage=Stage.RETIRED,
            to_status=ItemStatus.RETIRED,
            expected_status=ItemStatus.RUNNING,
            reason="test retire",
        )
        replacement, created_third = self.db.ensure_asset_acquisition(
            one.id,
            key=key,
            title="Replacement",
            spec={"asset": {"key": key, "kind": "download"}},
        )
        self.assertTrue(created_third)
        self.assertNotEqual(replacement.id, first.id)

    def test_download_asset_carries_consumer_checkpoint_size(self) -> None:
        sized = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Sized consumer",
            model_repo="Org/Model",
            model_revision=REVISION,
            fit={"hf_checkpoint": {"total_size_bytes": 12345}},
        )
        ensured = ensure_asset_for_consumer(
            self.db,
            sized,
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        )
        self.assertEqual(
            ensured.asset.spec["asset"]["total_size_bytes"], 12345
        )

    def test_asset_spec_done_guard(self) -> None:
        item = self.db.create_item(
            kind=ItemKind.ASSET,
            title="No reason card",
            spec={"asset": {"key": "download:x@y", "kind": "download"}},
        )
        self.assertEqual(item.stage, Stage.ASSET_ACQUISITION)
        self.db.transition_item(item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED)
        with self.assertRaises(Exception):
            self.db.transition_item(
                item.id,
                to_stage=Stage.DONE,
                to_status=ItemStatus.DONE,
                expected_status=ItemStatus.RUNNING,
                reason="no reason",
            )
        consumer = self._consumer()
        live = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        ).asset
        self.assertEqual(live.spec["no_pr_reason"], "asset acquisition; no repository change")

    def test_v36_database_migrates_items_and_stage_runs_to_schema_37(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "v36.db"
            raw = sqlite3.connect(str(path))
            try:
                raw.execute(_V32_ITEMS_DDL)
                raw.execute(_V32_STAGE_RUNS_DDL)
                raw.execute(
                    "INSERT INTO items (id, kind, title, source, stage, status, spec_json, "
                    "created_at, updated_at) VALUES "
                    "('v36-model', 'model', 'Old model', 'operator', 'fit_assessment', "
                    "'queued', '{}', '2026-12-01T00:00:00.000000Z', "
                    "'2026-12-01T00:00:00.000000Z')"
                )
                raw.commit()
            finally:
                raw.close()
            migrated = FactoryDB(path)
            migrated.initialize()
            try:
                self.assertEqual(SCHEMA_VERSION, 40)
                self.assertEqual(migrated.pragma_info()["schema_version"], 40)
                self.assertEqual(
                    migrated._conn()
                    .execute("SELECT MAX(version) FROM schema_migrations")
                    .fetchone()[0],
                    40,
                )
                asset = migrated.create_item(
                    kind=ItemKind.ASSET,
                    title="Acquired card",
                    spec={"asset": {"key": "download:x@y", "kind": "download"}},
                )
                self.assertEqual(asset.stage, Stage.ASSET_ACQUISITION)
                run = migrated.create_stage_run(
                    item_id=asset.id,
                    stage=Stage.ASSET_ACQUISITION,
                    attempt=1,
                    runner_kind="ssh_exec",
                )
                self.assertEqual(run.stage, Stage.ASSET_ACQUISITION)
                index = migrated._conn().execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND name='idx_items_live_asset_key'"
                ).fetchone()
                assert index is not None
                self.assertEqual(migrated.get_item("v36-model").title, "Old model")
            finally:
                migrated.close()


class AssetStageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        consumer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Consumer",
            model_repo="Org/Model",
            model_revision=REVISION,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        self.consumer = consumer
        ensured = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            snapshot_path="/mnt/beegfs/huggingface/hub/models--Org--Model/snapshots/" + REVISION,
            actor="test",
        )
        self.asset = ensured.asset
        self.asset = self.db.transition_item(
            self.asset.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )

    def tearDown(self) -> None:
        self.db.close()

    def _enable_autonomy(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        path = Path(self._td.name) / "gate-autonomy.json"
        store = AutonomyStore(path)
        self.db.gate_creation_policy = lambda: GatePolicySnapshot(
            store.resolve(), store.resolve_classes(), None
        )
        self.addCleanup(self._td.cleanup)

    def _run(self, **kwargs):
        return run_asset_stage(
            self.db,
            self.db.get_item(self.asset.id),
            actor="test",
            **kwargs,
        )

    def test_probe_ok_completes_card_without_gate_or_acquire(self) -> None:
        acquirer = mock.Mock(side_effect=AssertionError("acquire must not run"))
        result = self._run(asset_checker=_checker([_ok()]), asset_acquirer=acquirer)
        self.assertTrue(result.ok)
        done = self.db.get_item(self.asset.id)
        self.assertEqual((done.stage, done.status), (Stage.DONE, ItemStatus.DONE))
        self.assertTrue(done.shipped_at)
        acquirer.assert_not_called()
        self.assertEqual(self.db.list_gates(item_id=self.asset.id), [])
        events = [e.event_type for e in self.db.list_events(entity_id=self.asset.id)]
        self.assertIn("asset.probe", events)
        self.assertIn("asset.acquired", events)
        self.assertNotIn(
            "asset.acquired",
            [e.event_type for e in self.db.list_events(entity_id=self.consumer.id)],
        )

    def test_pending_owner_gate_lives_on_asset_card(self) -> None:
        result = self._run(asset_checker=_checker([_missing()]))
        self.assertTrue(result.ok)
        assert result.gate is not None
        self.assertIs(result.gate.gate_type, GateType.ASSET_ACQUISITION)
        self.assertEqual(result.gate.item_id, self.asset.id)
        self.assertIs(result.gate.status, GateStatus.PENDING)
        details = result.gate.details
        self.assertEqual(details["boundary"], "spend")
        self.assertEqual(details["decision_kind"], "download")
        self.assertTrue(details["requirements"])
        self.assertTrue(details["items"])
        self.assertTrue(details["question"])
        self.assertEqual(self.db.get_item(self.asset.id).status, ItemStatus.AWAITING_APPROVAL)
        self.assertEqual(self.db.list_gates(item_id=self.consumer.id), [])

        # Owner approves; the next dispatch acquires and verifies before done.
        stage, status = gates.default_transition(
            GateType.ASSET_ACQUISITION, GateStatus.APPROVED
        )
        self.db.resolve_gate(
            result.gate.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_stage=stage,
            next_item_status=status,
        )
        self.db.transition_item(
            self.asset.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        acquired: list[str] = []
        result2 = self._run(
            asset_checker=_checker([_missing(), _ok()]),
            asset_acquirer=lambda item, info: acquired.append(item.id),
        )
        self.assertTrue(result2.ok)
        self.assertEqual(acquired, [self.asset.id])
        self.assertEqual(self.db.get_item(self.asset.id).stage, Stage.DONE)

    def test_autonomy_auto_approval_records_approval_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "gate-autonomy.json"
            store = AutonomyStore(path)
            self.db.gate_creation_policy = lambda: GatePolicySnapshot(
                store.resolve(), store.resolve_classes(), None
            )
            acquired: list[str] = []
            result = self._run(
                asset_checker=_checker([_missing(), _ok()]),
                asset_acquirer=lambda item, info: acquired.append(item.id),
            )
        self.assertTrue(result.ok)
        self.assertEqual(self.db.list_gates(item_id=self.asset.id), [])
        self.assertEqual(acquired, [self.asset.id])
        self.assertEqual(self.db.get_item(self.asset.id).stage, Stage.DONE)
        events = [
            e
            for e in self.db.list_events(entity_id=self.asset.id)
            if e.event_type == "asset.approval"
        ]
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].payload["autonomy"])

    def test_download_auth_failure_opens_license_gate_with_redaction(self) -> None:
        self._enable_autonomy()

        def deny(_item, _info):
            raise AssetAcquisitionError(
                "hf download failed: 403 Client Error: Forbidden",
                returncode=255,
                detail=(
                    "hf download failed: 403 Client Error: Forbidden for url: "
                    "https://huggingface.co/Org/Model?token=super-secret\n"
                    "Authorization: Bearer super-secret"
                ),
            )

        result = self._run(asset_checker=_checker([_missing()]), asset_acquirer=deny)
        self.assertTrue(result.ok)
        assert result.gate is not None
        self.assertIs(result.gate.gate_type, GateType.LICENSE_UNLOCK)
        self.assertEqual(result.gate.item_id, self.asset.id)
        self.assertEqual(result.gate.details["signature"], "http-403")
        self.assertEqual(result.gate.details["model_repo"], "Org/Model")
        self.assertEqual(result.gate.details["model_revision"], REVISION)
        self.assertEqual(
            result.gate.details["model_card_url"], "https://huggingface.co/Org/Model"
        )
        self.assertNotIn("super-secret", result.gate.details["signature_detail"])
        self.assertNotIn("super-secret", result.gate.details["license_notes"])
        self.assertEqual(
            self.db.list_gates(item_id=self.asset.id, gate_type=GateType.FAILURE_TRIAGE),
            [],
        )

    def test_transient_failures_retry_then_exhaust_to_technical_gate(self) -> None:
        self._enable_autonomy()

        def deny(_item, _info):
            raise AssetAcquisitionError(
                "500 Server Error", returncode=1, detail="500 Server Error"
            )

        clock = lambda: 1000.0
        result = self._run(
            asset_checker=_checker([_missing()]),
            asset_acquirer=deny,
            max_retries=3,
            clock=clock,
        )
        self.assertTrue(result.ok)
        current = self.db.get_item(self.asset.id)
        self.assertEqual((current.stage, current.status), (Stage.ASSET_ACQUISITION, ItemStatus.QUEUED))
        self.assertEqual(current.retry_count, 1)
        self.assertEqual(current.next_retry_at, 1060.0)
        self.assertEqual(self.db.list_gates(item_id=self.asset.id), [])
        run = self.db.list_stage_runs(item_id=self.asset.id)[-1]
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error_class, "asset_retry")

        # Exhaustion on the final attempt opens a technical failure_triage gate.
        current = self.db.update_item(
            current.id,
            expected_version=current.version,
            retry_count=2,
            actor="test",
        )
        current = self.db.transition_item(
            current.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
            expected_version=current.version,
            actor="test",
        )
        result2 = self._run(
            asset_checker=_checker([_missing()]),
            asset_acquirer=deny,
            max_retries=3,
            clock=clock,
        )
        self.assertTrue(result2.ok)
        assert result2.gate is not None
        self.assertIs(result2.gate.gate_type, GateType.FAILURE_TRIAGE)
        self.assertEqual(result2.gate.item_id, self.asset.id)
        self.assertEqual(result2.gate.status, GateStatus.DEFERRED)
        self.assertEqual(result2.gate.details["asset_key"], self.asset.spec["asset"]["key"])
        self.assertIs(self.db.get_item(self.asset.id).status, ItemStatus.BLOCKED)
        self.assertIs(self.db.get_item(self.consumer.id).status, ItemStatus.QUEUED)

    def test_owner_rejection_opens_one_deduped_root_cause_gate_per_live_consumer(self) -> None:
        second = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Second consumer",
            model_repo="Org/Model",
            model_revision=REVISION,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        ensure_asset_for_consumer(
            self.db,
            second,
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        )
        result = self._run(asset_checker=_checker([_missing()]))
        assert result.gate is not None
        stage, status = gates.rejection_transition(self.db, result.gate)
        self.db.resolve_gate(
            result.gate.id,
            GateStatus.REJECTED,
            actor="operator",
            note="license denied by legal",
            next_item_stage=stage,
            next_item_status=status,
        )
        retired = self.db.get_item(self.asset.id)
        self.assertEqual((retired.stage, retired.status), (Stage.RETIRED, ItemStatus.RETIRED))

        ensured = ensure_asset_for_consumer(
            self.db,
            self.db.get_item(self.consumer.id),
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        )
        self.assertTrue(ensured.rejected)
        self.assertIsNone(self.db.find_live_asset_item(self.asset.spec["asset"]["key"]))
        for consumer_id in (self.consumer.id, second.id):
            consumer_gates = [
                gate
                for gate in self.db.list_gates(item_id=consumer_id)
                if gate.gate_type is GateType.FAILURE_TRIAGE
            ]
            self.assertEqual(len(consumer_gates), 1)
            gate = consumer_gates[0]
            self.assertIs(gate.status, GateStatus.PENDING)
            self.assertEqual(gates.classify_gate(gate), "owner")
            self.assertEqual(gate.details["asset_item_id"], self.asset.id)
            self.assertEqual(gate.details["rejected_kind"], "download")
            self.assertIn(self.asset.spec["asset"]["key"], gate.details["root_cause"])
            self.assertIn(self.asset.id, gate.details["root_cause"])
            self.assertIn("license denied by legal", gate.details["root_cause"])
            self.assertIs(
                self.db.get_item(consumer_id).status, ItemStatus.AWAITING_APPROVAL
            )
        # A repeated ensure never duplicates the owner gate or recreates the card.
        ensure_asset_for_consumer(
            self.db,
            self.db.get_item(self.consumer.id),
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        )
        self.assertEqual(
            len(
                [
                    gate
                    for gate in self.db.list_gates(item_id=self.consumer.id)
                    if gate.gate_type is GateType.FAILURE_TRIAGE
                ]
            ),
            1,
        )
        self.assertEqual(
            [it for it in self.db.list_items(kind=ItemKind.ASSET) if it.stage is not Stage.RETIRED],
            [],
        )

    def test_fit_kind_less_container_build_stamps_kind_in_fit_runtime_and_asset(self) -> None:
        from autofactory.pipeline.asset import build_requirements_for_asset
        from autofactory.runtime import build_requirements

        kindless = {
            "package": "littlecedar-llamacpp",
            "dockerfile": "recipes/ds4/Dockerfile.vllm",
            "tag": "vllm-glp-steer",
            "recipe_path": "recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml",
            "build_args": {
                "MODEL_NAME": "deepseek-ai/DeepSeek-V4.1-Flash-1214",
                "WEIGHTLESS_STEER_PATH": "/vectors/glp-l40.gguf",
            },
        }
        consumer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Kindless fit consumer",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
            fit={"needs_container_build": True, "container_build": kindless},
        )
        fit_reqs = build_requirements_for_asset(
            SimpleNamespace(needs_container_build=True, details={}), consumer
        )
        self.assertEqual(fit_reqs[0]["kind"], "build")
        runtime_reqs = build_requirements(
            AssetCheckResult(needs_download=False, needs_container_build=True), consumer
        )
        self.assertEqual(runtime_reqs[0]["kind"], "build")
        ensured = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="build",
            requirements=[kindless],
            actor="test",
        )
        self.assertEqual(
            ensured.asset.spec["asset"]["requirements"][0]["kind"], "build"
        )

    def test_legacy_kindless_build_card_reaches_acquirer(self) -> None:
        self._enable_autonomy()
        requirement = {
            "package": "littlecedar-llamacpp",
            "dockerfile": "recipes/ds4/Dockerfile.vllm",
            "tag": "vllm-glp-steer",
            "recipe_path": "recipes/ds4/deepseek-v4.1-flash-1017-vllm-weightless.yaml",
        }
        key = "build:legacy-kindless:" + "a" * 40
        asset, _ = self.db.ensure_asset_acquisition(
            self.consumer.id,
            key=key,
            title="Legacy kind-less build card",
            spec={
                "asset": {
                    "key": key,
                    "kind": "build",
                    "requirements": [requirement],
                    "consumer_item_id": self.consumer.id,
                },
                "no_pr_reason": "asset acquisition; no repository change",
            },
            actor="test",
        )
        asset = self.db.transition_item(
            asset.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        acquired = []
        result = run_asset_stage(
            self.db,
            self.db.get_item(asset.id),
            asset_checker=None,
            asset_acquirer=lambda item, info: acquired.append(info)
            or [{"package": "littlecedar-llamacpp", "digest": "sha256:" + "c" * 64}],
            actor="test",
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(acquired), 1)
        self.assertTrue(acquired[0].needs_container_build)
        self.assertEqual(
            acquired[0].details["requirements"][0]["kind"], "build"
        )
        self.assertEqual(self.db.get_item(asset.id).stage, Stage.DONE)

    def test_build_card_runs_builder_and_dedups_per_consumer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "gate-autonomy.json"
            store = AutonomyStore(path)
            self.db.gate_creation_policy = lambda: GatePolicySnapshot(
                store.resolve(), store.resolve_classes(), None
            )
        requirement = {
            "kind": "build",
            "package": "demo-image",
            "dockerfile": "recipes/x/Dockerfile",
            "tag": "v1",
            "recipe_path": "recipes/x/arm.yaml",
            "summary": "build it",
        }
        consumer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Build consumer",
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        ensured = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="build",
            requirements=[requirement],
            actor="test",
        )
        build = ensured.asset
        self.assertEqual(build.kind, ItemKind.ASSET)
        self.assertEqual(build.spec["asset"]["kind"], "build")
        self.assertEqual(build.spec["asset"]["consumer_item_id"], consumer.id)
        # Content-addressed dedup: the same requirement reuses one live card
        # across consumers instead of spawning a per-consumer duplicate.
        again = ensure_asset_for_consumer(
            self.db, consumer, kind="build", requirements=[requirement], actor="test"
        )
        self.assertEqual(again.asset.id, build.id)
        other = self.db.create_item(
            kind=ItemKind.MODEL, title="Other build consumer"
        )
        other_card = ensure_asset_for_consumer(
            self.db, other, kind="build", requirements=[requirement], actor="test"
        )
        self.assertEqual(other_card.asset.id, build.id)
        self.assertFalse(other_card.created)
        self.assertEqual(
            sorted(self.db.get_blocked(build.id)), sorted([consumer.id, other.id])
        )

        build = self.db.transition_item(
            build.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        digest = "sha256:" + "b" * 64
        result = run_asset_stage(
            self.db,
            self.db.get_item(build.id),
            asset_checker=None,
            asset_acquirer=lambda item, info: [{"package": "demo-image", "digest": digest}],
            actor="test",
        )
        self.assertTrue(result.ok)
        done = self.db.get_item(build.id)
        self.assertEqual(done.stage, Stage.DONE)
        self.assertEqual(done.spec["asset"]["result"]["builds"][0]["digest"], digest)
        # Done consumer-bound build is satisfied on the next preprod hook.
        satisfied = ensure_asset_for_consumer(
            self.db, consumer, kind="build", requirements=[requirement], actor="test"
        )
        self.assertTrue(satisfied.satisfied)
        self.assertEqual(satisfied.asset.id, build.id)

    def test_runtime_build_acquirer_uses_consumer_checkout_and_pins(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "state" / "workspaces").mkdir(parents=True)
            (root / "state" / "receipts").mkdir(parents=True)
            (root / "repo").mkdir()
            paths = SimpleNamespace(
                repo_dir=root / "repo",
                state_dir=root / "state",
                workspaces_dir=root / "state" / "workspaces",
                receipts_dir=root / "state" / "receipts",
            )
            cfg = SimpleNamespace(
                app=SimpleNamespace(
                    paths=paths,
                    sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
                    github=SimpleNamespace(gh_binary="gh"),
                ),
                fleet=make_test_fleet_config(),
            )
            requirement = {
                "kind": "build",
                "package": "demo-image",
                "dockerfile": "Dockerfile",
                "tag": "v1",
                "recipe_path": "recipes/x/arm.yaml",
            }
            consumer = self.db.create_item(
                kind=ItemKind.MODEL, title="Build consumer", stage=Stage.PRE_PRODUCTION
            )
            asset = ensure_asset_for_consumer(
                self.db, consumer, kind="build", requirements=[requirement], actor="test"
            ).asset
            digest = "sha256:" + "c" * 64
            calls = []

            class _Builder:
                def build(self, item, spec, *, source_dir, workspace, actor):
                    calls.append((item.id, spec.package, actor))
                    return SimpleNamespace(
                        digest=digest,
                        node_id="node-31",
                        reused=False,
                        log_path="/tmp/build.log",
                        receipt_id="rcpt-1",
                        pinned_paths=("recipes/x/arm.yaml",),
                        pin_commit="f" * 40,
                    )

            class _Workspace:
                def __init__(self) -> None:
                    self.path = root / "checkout"
                    self.path.mkdir()
                    self.cleaned = False

                def cleanup(self) -> None:
                    self.cleaned = True

            workspace = _Workspace()
            acquirer = make_head_asset_acquirer(
                cfg,
                mock.Mock(),
                db=self.db,
                lease_manager=LeaseManager(self.db, make_test_fleet_config()),
                builder=_Builder(),
                checkout=lambda item: workspace,
            )
            info = AssetCheckResult(
                False,
                True,
                details={"requirements": [requirement], "build": requirement},
            )
            evidence = acquirer(asset, info)
        self.assertEqual(calls, [(consumer.id, "demo-image", "asset-acquirer")])
        self.assertEqual(evidence[0]["digest"], digest)
        self.assertTrue(workspace.cleaned)
        events = self.db.list_recent_events(
            entity_type="item", entity_id=asset.id, event_type="asset.container_build"
        )
        self.assertEqual(events[-1].payload["digest"], digest)


    def test_runtime_build_acquirer_reuses_support_workspace_without_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            support_workspace = root / "support-workspace"
            support_workspace.mkdir()
            paths = SimpleNamespace(
                repo_dir=root / "repo",
                state_dir=root / "state",
                workspaces_dir=root / "state" / "workspaces",
                receipts_dir=root / "state" / "receipts",
            )
            cfg = SimpleNamespace(
                app=SimpleNamespace(
                    paths=paths,
                    sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
                    github=SimpleNamespace(gh_binary="gh"),
                ),
                fleet=make_test_fleet_config(),
            )
            requirement = {
                "kind": "build",
                "package": "demo-image",
                "dockerfile": "Dockerfile",
                "tag": "v1",
                "recipe_path": "recipes/x/arm.yaml",
            }
            consumer = self.db.create_item(
                kind=ItemKind.MODEL,
                title="Support build consumer",
                track=Track.SUPPORT,
                stage=Stage.VERIFYING,
                spec={"support": {"workspace_path": str(support_workspace)}},
            )
            asset = ensure_asset_for_consumer(
                self.db, consumer, kind="build", requirements=[requirement], actor="test"
            ).asset
            seen = {}

            class _Builder:
                def build(self, item, spec, *, source_dir, workspace, actor):
                    seen.update(
                        item_id=item.id,
                        source_dir=Path(source_dir),
                        workspace_path=Path(workspace.path),
                        actor=actor,
                    )
                    return SimpleNamespace(
                        digest="sha256:" + "e" * 64,
                        node_id="node-31",
                        reused=False,
                        log_path="/tmp/build.log",
                        receipt_id="rcpt-1",
                        pinned_paths=(),
                        pin_commit="",
                    )

            acquirer = make_head_asset_acquirer(
                cfg,
                mock.Mock(),
                db=self.db,
                lease_manager=LeaseManager(self.db, make_test_fleet_config()),
                builder=_Builder(),
                checkout=lambda item: (_ for _ in ()).throw(
                    AssertionError("support build cloned a new checkout")
                ),
            )
            info = AssetCheckResult(
                False,
                True,
                details={"requirements": [requirement], "build": requirement},
            )
            acquirer(asset, info)
            self.assertEqual(seen["item_id"], consumer.id)
            self.assertEqual(seen["source_dir"], support_workspace)
            self.assertEqual(seen["workspace_path"], support_workspace)
            self.assertTrue(support_workspace.is_dir())

    def test_runtime_build_acquirer_reuses_production_workspace(self) -> None:
        """A production consumer with spec.workspace_path builds from the retained workspace."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prod_workspace = root / "prod-workspace"
            prod_workspace.mkdir()
            paths = SimpleNamespace(
                repo_dir=root / "repo",
                state_dir=root / "state",
                workspaces_dir=root / "state" / "workspaces",
                receipts_dir=root / "state" / "receipts",
            )
            cfg = SimpleNamespace(
                app=SimpleNamespace(
                    paths=paths,
                    sparkrun=SimpleNamespace(binary="sparkrun", home_override=None),
                    github=SimpleNamespace(gh_binary="gh"),
                ),
                fleet=make_test_fleet_config(),
            )
            requirement = {
                "kind": "build",
                "package": "demo-image",
                "dockerfile": "Dockerfile",
                "tag": "v1",
                "recipe_path": "recipes/x/arm.yaml",
            }
            consumer = self.db.create_item(
                kind=ItemKind.MODEL,
                title="Production build consumer",
                track=Track.PRODUCTION,
                stage=Stage.PERFORMANCE_ASSESSMENT,
                spec={"workspace_path": str(prod_workspace)},
            )
            asset = ensure_asset_for_consumer(
                self.db, consumer, kind="build", requirements=[requirement], actor="test"
            ).asset
            seen = {}

            class _Builder:
                def build(self, item, spec, *, source_dir, workspace, actor):
                    seen.update(
                        item_id=item.id,
                        source_dir=Path(source_dir),
                        workspace_path=Path(workspace.path),
                        actor=actor,
                    )
                    return SimpleNamespace(
                        digest="sha256:" + "e" * 64,
                        node_id="node-31",
                        reused=False,
                        log_path="/tmp/build.log",
                        receipt_id="rcpt-1",
                        pinned_paths=(),
                        pin_commit="",
                    )

            acquirer = make_head_asset_acquirer(
                cfg,
                mock.Mock(),
                db=self.db,
                lease_manager=LeaseManager(self.db, make_test_fleet_config()),
                builder=_Builder(),
                checkout=lambda item: (_ for _ in ()).throw(
                    AssertionError("production build cloned a new checkout")
                ),
            )
            info = AssetCheckResult(
                False,
                True,
                details={"requirements": [requirement], "build": requirement},
            )
            acquirer(asset, info)
            self.assertEqual(seen["item_id"], consumer.id)
            self.assertEqual(seen["source_dir"], prod_workspace)
            self.assertEqual(seen["workspace_path"], prod_workspace)
            self.assertTrue(prod_workspace.is_dir())


class AssetDownloadSizeTests(unittest.TestCase):
    """Size comes from HF metadata when a support card has no fit checkpoint."""

    class _PoolTransport:
        def __init__(self) -> None:
            self.fleet_config = make_test_fleet_config()

        def run_head(self, command: str, *, timeout: float = 60.0, stdin_text=None):
            if "df -B1 --output=used" in command:
                return SSHResult("head", command, 0, "1000\n", "")
            return SSHResult("head", command, 0, "", "")

    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.addCleanup(self._td.cleanup)
        self.addCleanup(self.db.close)
        (self.root / "storage-budget.json").write_text(
            json.dumps(
                {
                    "cap_bytes": 10_000_000,
                    "buffer_bytes": 1000,
                    "mount": str(self.root),
                    "probe_host": "node-30",
                    "node_target_path": "/srv/beegfs/storage",
                    "node_floor_free_bytes": 1000,
                    "sentinel": ".local/share/autofactory/storage-blocked.json",
                    "preauthorized": [],
                }
            ),
            encoding="utf-8",
        )
        self.cfg = SimpleNamespace(
            app=SimpleNamespace(paths=SimpleNamespace(repo_dir=self.root)),
            fleet=make_test_fleet_config(),
        )
        store = AutonomyStore(self.root / "gate-autonomy.json")
        self.db.gate_creation_policy = lambda: GatePolicySnapshot(
            store.resolve(), store.resolve_classes(), None
        )
        self.db.append_storage_entry(
            kind="free",
            bytes=1_000_000,
            models=1,
            subject="scratch-seed",
            receipt="scratch-seed",
            actor="test",
        )

    def _support_asset(self):
        recipe = self.root / "arm.yaml"
        recipe.write_text(
            f"model: Org/Model\nmodel_revision: {REVISION}\n", encoding="utf-8"
        )
        support = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Support verifying card",
            track=Track.SUPPORT,
            stage=Stage.VERIFYING,
        )
        support = self.db.transition_item(
            support.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        outcome = support_mod._waiting_asset_outcome(
            self.db,
            self.cfg,
            support,
            recipe_file=recipe,
            asset_probe=lambda _repo, _rev: SimpleNamespace(ok=False, status="missing"),
            actor="support",
        )
        assert outcome is not None
        asset = self.db.get_item(outcome.asset_item_id)
        assert asset is not None
        return support, asset

    def _admit(self):
        transport = self._PoolTransport()

        def admit(item, info):
            return storage.admit_item(
                self.db, item, info, cfg=self.cfg, transport=transport
            )

        return admit

    def test_support_card_with_empty_fit_resolves_size_and_admits(self) -> None:
        support, asset = self._support_asset()
        self.assertEqual(asset.fit, {})
        self.assertNotIn("total_size_bytes", asset.spec["asset"])
        asset = self.db.transition_item(
            asset.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        acquired: list[tuple[str, str]] = []
        result = run_asset_stage(
            self.db,
            asset,
            asset_checker=_checker([_missing(), _ok()]),
            storage_admitter=self._admit(),
            asset_acquirer=lambda item, info: acquired.append(
                (item.id, str((info.details or {}).get("model_repo") or ""))
            ),
            size_resolver=lambda repo, rev: (
                424_242 if (repo, rev) == ("Org/Model", REVISION) else None
            ),
            actor="test",
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.exec_status, "asset_done")
        done = self.db.get_item(asset.id)
        self.assertEqual((done.stage, done.status), (Stage.DONE, ItemStatus.DONE))
        self.assertEqual(done.spec["asset"]["total_size_bytes"], 424_242)
        self.assertEqual(acquired, [(asset.id, "Org/Model")])
        admitted = self.db.get_storage_entry(
            kind="admit", subject="Org/Model", receipt=asset.id
        )
        assert admitted is not None
        self.assertEqual(admitted.bytes, 424_242)
        self.assertEqual(admitted.models, 1)
        self.assertEqual(self.db.get_item(support.id).status, ItemStatus.QUEUED)

    def test_support_card_unknown_size_fails_closed_at_storage(self) -> None:
        _support, asset = self._support_asset()
        asset = self.db.transition_item(
            asset.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        acquired: list[str] = []
        result = run_asset_stage(
            self.db,
            asset,
            asset_checker=_checker([_missing()]),
            storage_admitter=self._admit(),
            asset_acquirer=lambda item, _info: acquired.append(item.id),
            size_resolver=lambda _repo, _rev: None,
            actor="test",
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.exec_status, "asset_failed")
        self.assertIn("storage-refused: size-unknown", result.error)
        blocked = self.db.get_item(asset.id)
        self.assertEqual(blocked.status, ItemStatus.BLOCKED)
        self.assertNotIn("total_size_bytes", blocked.spec["asset"])
        self.assertEqual(acquired, [])
        self.assertIsNone(
            self.db.get_storage_entry(
                kind="admit", subject="Org/Model", receipt=asset.id
            )
        )

    def test_preprod_fit_size_is_used_without_the_resolver(self) -> None:
        consumer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Preprod consumer",
            model_repo="Org/Model",
            model_revision=REVISION,
            stage=Stage.PRE_PRODUCTION,
            fit={"hf_checkpoint": {"total_size_bytes": 7_777}},
        )
        asset = ensure_asset_for_consumer(
            self.db,
            consumer,
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        ).asset
        self.assertEqual(asset.spec["asset"]["total_size_bytes"], 7_777)
        asset = self.db.transition_item(
            asset.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        admitted: list[int | None] = []
        acquired: list[str] = []

        def forbidden_resolver(_repo: str, _rev: str) -> int | None:
            raise AssertionError("preprod fit size must not call the HF resolver")

        result = run_asset_stage(
            self.db,
            asset,
            asset_checker=_checker([_missing(), _ok()]),
            storage_admitter=lambda item, _info: admitted.append(
                item.spec["asset"].get("total_size_bytes")
            ),
            asset_acquirer=lambda item, _info: acquired.append(item.id),
            size_resolver=forbidden_resolver,
            actor="test",
        )
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.exec_status, "asset_done")
        self.assertEqual(admitted, [7_777])
        self.assertEqual(acquired, [asset.id])


class AssetSchedulerAndReportingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.consumer = self.db.create_item(
            kind=ItemKind.MODEL,
            title="Consumer",
            model_repo="Org/Model",
            model_revision=REVISION,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.QUEUED,
        )
        self.asset = ensure_asset_for_consumer(
            self.db,
            self.consumer,
            kind="download",
            model_repo="Org/Model",
            model_revision=REVISION,
            actor="test",
        ).asset

    def tearDown(self) -> None:
        self.db.close()

    def test_consumer_is_blocked_by_asset_and_resumes_after_done(self) -> None:
        ranked, skipped = rank_queued_items(self.db)
        self.assertEqual([entry.item.id for entry in ranked], [self.asset.id])
        self.assertEqual(skipped[self.consumer.id], f"blocked_by:{self.asset.id}")

        calls: list[str] = []

        def asset_handler(item):
            calls.append(f"asset:{item.id}")
            self.db.transition_item(
                item.id,
                to_stage=Stage.DONE,
                to_status=ItemStatus.DONE,
                expected_stage=Stage.ASSET_ACQUISITION,
                expected_status=ItemStatus.RUNNING,
                reason="acquired",
            )

        def consumer_handler(item):
            calls.append(f"consumer:{item.id}")

        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                Stage.ASSET_ACQUISITION: asset_handler,
                Stage.PRE_PRODUCTION: consumer_handler,
            },
            dispatch_slots_fn=lambda: 4,
            clock=lambda: time.time() + 10.0,
        )
        tick1 = sched.tick(max_dispatches=4)
        self.assertEqual(list(tick1.dispatched), [self.asset.id])
        self.assertEqual(calls, [f"asset:{self.asset.id}"])
        tick2 = sched.tick(max_dispatches=4)
        self.assertEqual(list(tick2.dispatched), [self.consumer.id])
        self.assertEqual(calls[-1], f"consumer:{self.consumer.id}")

    def test_asset_is_exempt_from_spend_and_caps_but_globally_capped(self) -> None:
        second = ensure_asset_for_consumer(
            self.db,
            self.db.create_item(
                kind=ItemKind.MODEL,
                title="Second",
                model_repo="Org/Other",
                model_revision=REVISION,
                stage=Stage.PRE_PRODUCTION,
            ),
            kind="download",
            model_repo="Org/Other",
            model_revision=REVISION,
            actor="test",
        ).asset
        limits = SchedulerLimits(
            global_total=1,
            tracks={"production": 0, "support": 0, "discovery": 0},
            stages={"asset_acquisition": 0},
        )
        caps = mock.Mock()
        caps.resolve.return_value = limits
        calls: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                Stage.ASSET_ACQUISITION: lambda it: calls.append(it.id),
                Stage.PRE_PRODUCTION: lambda it: calls.append(it.id),
            },
            caps_view=caps,
            dispatch_slots_fn=lambda: 4,
        )
        sched.budget_state = lambda: {
            "status": "stop",
            "scopes": {"track:production": {"spent_usd": 100.0, "limit_usd": 1.0}},
        }
        # Direct cap check: asset returns "" even with every cap at zero/stop.
        self.assertEqual(
            sched._limit_skip(
                Track.PRODUCTION,
                self.asset,
                limits,
                stage_active={"asset_acquisition": 99},
                track_active={"production": 99},
                trouble_active=99,
                budget=sched.budget_state(),
            ),
            "",
        )
        ordinary = self.db.create_item(
            kind=ItemKind.MODEL, title="Ordinary", stage=Stage.FIT_ASSESSMENT
        )
        self.assertEqual(
            sched._limit_skip(
                Track.PRODUCTION,
                ordinary,
                limits,
                stage_active={},
                track_active={},
                trouble_active=0,
                budget=sched.budget_state(),
            ),
            "at_spend_budget",
        )
        report = sched.tick(max_dispatches=4)
        self.assertEqual(len(report.dispatched), 1)
        self.assertIn(report.dispatched[0], {self.asset.id, second.id})
        self.assertEqual(len(calls), 1)
        stage_counts, track_counts, total, *_rest = active_run_counts(self.db)
        self.assertEqual(stage_counts.get("asset_acquisition", 0), 0)
        self.assertEqual(track_counts.get("production", 0), 0)
        self.assertEqual(total, 1)

    def test_asset_cards_order_in_mechanical_prefix(self) -> None:
        ordinary = self.db.create_item(
            kind=ItemKind.MODEL, title="Ordinary", stage=Stage.FIT_ASSESSMENT
        )
        order: list[str] = []
        sched = FactoryScheduler(
            self.db,
            stage_handlers={
                Stage.ASSET_ACQUISITION: lambda it: order.append(it.id),
                Stage.FIT_ASSESSMENT: lambda it: order.append(it.id),
            },
            dispatch_slots_fn=lambda: 4,
        )
        report = sched.tick(max_dispatches=4)
        # Mechanical prefix places the asset before ordinary production work,
        # independent of dispatch order within the sequence.
        self.assertIn(self.asset.id, report.dispatched)
        self.assertIn(ordinary.id, report.dispatched)
        self.assertEqual(order[0], self.asset.id)

    def test_done_asset_counts_in_shipped_and_daily_ships(self) -> None:
        from autofactory.pipeline.asset import run_asset_stage

        self.db.transition_item(
            self.asset.id,
            to_status=ItemStatus.RUNNING,
            expected_status=ItemStatus.QUEUED,
        )
        run_asset_stage(
            self.db,
            self.db.get_item(self.asset.id),
            asset_checker=lambda _item: AssetCheckResult(
                False, False, "ok", details={"snapshot_status": "ok"}
            ),
            actor="test",
        )
        done = self.db.get_item(self.asset.id)
        self.assertEqual(done.stage, Stage.DONE)
        shipped = [item.id for item in self.db.list_shipped(within_days=1.0)]
        self.assertIn(done.id, shipped)
        self.assertGreaterEqual(self.db.count_shipped(within_days=1.0), 1)
        start = (datetime.now(timezone.utc) - timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        end = (datetime.now(timezone.utc) + timedelta(days=1)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        rows = daily._ships([done], start, end)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "asset")
        self.assertEqual(rows[0]["item_id"], done.id)
        self.assertFalse(rows[0]["cached"])

    def test_graph_links_asset_to_consumer_and_drain(self) -> None:
        graph = FactoryAPI(self.db).handle("GET", "/api/graph").body
        node_ids = {node["id"] for node in graph["nodes"]}
        self.assertIn(self.asset.id, node_ids)
        self.assertIn(self.consumer.id, node_ids)
        edges = {(edge["blocker_id"], edge["blocked_id"]) for edge in graph["edges"]}
        self.assertIn((self.asset.id, self.consumer.id), edges)
        self.assertIn((self.consumer.id, "drain:shipped"), edges)


class AssetApiLabelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.api = FactoryAPI(self.db)

    def tearDown(self) -> None:
        self.db.close()

    def test_post_asset_defaults_stage_and_validates_spec(self) -> None:
        response = self.api.handle(
            "POST",
            "/api/items",
            {
                "kind": "asset",
                "title": "Download Org/Model",
                "model_repo": "Org/Model",
                "model_revision": REVISION,
                "spec": {
                    "asset": {
                        "kind": "download",
                        "model_repo": "Org/Model",
                        "model_revision": REVISION,
                    }
                },
            },
        )
        self.assertEqual(response.status, 201)
        item = self.db.get_item(response.body["item"]["id"])
        self.assertEqual(item.stage, Stage.ASSET_ACQUISITION)
        self.assertEqual(
            item.spec["asset"]["key"], f"download:Org/Model@{REVISION}"
        )
        self.assertEqual(
            item.spec["no_pr_reason"], "asset acquisition; no repository change"
        )
        bad = self.api.handle(
            "POST",
            "/api/items",
            {
                "kind": "asset",
                "title": "Bad key",
                "spec": {
                    "asset": {
                        "kind": "download",
                        "key": "download:other@x",
                        "model_repo": "Org/Model",
                        "model_revision": REVISION,
                    }
                },
            },
        )
        self.assertGreaterEqual(bad.status, 400)
