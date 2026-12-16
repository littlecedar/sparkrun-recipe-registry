"""The pool cap: policy, the append-only ledger, admission, the warden and its surfaces.

Each test is one control the plan promises: every refusal reason, whole-row
oldest-first pairing, replay idempotence, the once-only pre-authorized admit,
the warden's threshold sequence (18.1e12 / 20.1e12 / 19.1e12 / 19.0e12 /
17.9e12), the per-node floor with image attribution, README drift, and the
page/API/CLI round-trip.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from autofactory import storage
from autofactory.db import FactoryDB
from autofactory.ssh import SSHResult
from tests.support import make_test_fleet_config

HAVE_DJANGO = importlib.util.find_spec("django") is not None

POLICY = {
    "cap_bytes": 20_000_000_000_000,
    "buffer_bytes": 1_000_000_000_000,
    "mount": "/mnt/beegfs",
    "probe_host": "node-30",
    "node_target_path": "/srv/beegfs/storage",
    "node_floor_free_bytes": 53_687_091_200,
    "sentinel": ".local/share/autofactory/storage-blocked.json",
    "preauthorized": [],
}
TARGET = 19_000_000_000_000


class PoolTransport:
    """A pool whose head ``df``, per-node ``df`` and ``docker images`` are programmable.

    Head file commands (``cat`` / ``rm`` / the sentinel writer) run under a
    temporary ``$HOME``, so the atomic write is exercised for real.
    """

    def __init__(self, *, used: int = 1_000_000_000_000) -> None:
        self.fleet_config = make_test_fleet_config()
        self.used = used
        self.node_free: dict[str, int] = {}
        self.images: dict[str, list[str]] = {}
        self.fail = False
        self.calls: list[tuple[str, str]] = []
        self._home = tempfile.TemporaryDirectory(prefix="pool-home-")
        self.home = Path(self._home.name)

    def close(self) -> None:
        self._home.cleanup()

    def run(self, node, command: str, *, timeout: float = 30.0, stdin_text=None) -> SSHResult:
        node_id = node if isinstance(node, str) else node.node_id
        self.calls.append((node_id, command))
        if self.fail:
            return SSHResult(node_id, command, 255, "", "", transport_error="unreachable")
        if "df -B1 --output=avail" in command:
            return SSHResult(
                node_id, command, 0, f"{self.node_free.get(node_id, 10**12)}\n", ""
            )
        if command.startswith("docker images"):
            lines = self.images.get(node_id, [])
            return SSHResult(
                node_id, command, 0, "\n".join(lines) + ("\n" if lines else ""), ""
            )
        return SSHResult(node_id, command, 0, "", "")

    def run_head(self, command: str, *, timeout: float = 60.0, stdin_text=None) -> SSHResult:
        self.calls.append(("head", command))
        if self.fail:
            return SSHResult("head", command, 255, "", "", transport_error="unreachable")
        if "df -B1 --output=used" in command:
            return SSHResult("head", command, 0, f"{self.used}\n", "")
        completed = subprocess.run(
            ["sh", "-c", command],
            env={**os.environ, "HOME": str(self.home)},
            capture_output=True,
            text=True,
        )
        return SSHResult(
            "head", command, completed.returncode, completed.stdout, completed.stderr
        )

    def sentinel_path(self) -> Path:
        return self.home / POLICY["sentinel"]


class StorageCase(unittest.TestCase):
    def setUp(self) -> None:
        self._root = tempfile.TemporaryDirectory(prefix="storage-root-")
        self.root = Path(self._root.name)
        self._write_policy()
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self.transport = PoolTransport()
        self.addCleanup(self.transport.close)
        self.addCleanup(self._root.cleanup)
        self.addCleanup(self.db.close)

    def _write_policy(self, **overrides) -> None:
        data = {**POLICY, **overrides}
        (self.root / storage.POLICY_FILE).write_text(json.dumps(data), encoding="utf-8")

    def _admit(self, *, subject: str, size: int | None, receipt: str, **kwargs):
        return storage.admit(
            self.db,
            subject=subject,
            size_bytes=size,
            receipt=receipt,
            transport=self.transport,
            repo_dir=self.root,
            **kwargs,
        )

    def _free(self, *, subject: str, bytes: int, receipt: str, models: int = 0, when: str | None = None):
        return self.db.append_storage_entry(
            kind="free",
            bytes=bytes,
            models=models,
            subject=subject,
            receipt=receipt,
            now_iso=when,
        )

    def _warden(self, *, repo_dir: Path | None = None):
        return storage.warden(
            self.db,
            cfg=None,
            transport=self.transport,
            clock=lambda: 1_764_000_000.0,
            repo_dir=repo_dir or self.root,
        )

    def _finding(self, key: str):
        return self.db.get_watch_finding(key)

    def _track(self) -> None:
        """Put the temp root under git so `git grep` sees its files, as the head's clone does."""
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)


class PolicyTests(StorageCase):
    def test_the_file_supplies_every_key(self) -> None:
        policy = storage.load_policy(self.root, db=self.db)
        self.assertEqual(policy.cap_bytes, POLICY["cap_bytes"])
        self.assertEqual(policy.target_bytes, TARGET)
        self.assertEqual(policy.preauthorized, ())
        self.assertEqual(policy.source, str(self.root / storage.POLICY_FILE))

    def test_defaults_apply_when_the_file_is_absent(self) -> None:
        policy = storage.load_policy(self.root / "missing", db=self.db)
        self.assertEqual(policy.cap_bytes, 20_000_000_000_000)
        self.assertEqual(policy.target_bytes, 19_000_000_000_000)
        self.assertEqual(policy.source, "defaults")

    def test_a_factory_override_wins_and_opens_one_disagreement(self) -> None:
        policy = storage.load_policy(
            self.root, factory={"cap_bytes": 21_000_000_000_000}, db=self.db
        )
        self.assertEqual(policy.cap_bytes, 21_000_000_000_000)
        finding = self._finding(storage.FINDING_POLICY)
        self.assertIsNotNone(finding)
        self.assertEqual(finding.state, "open")
        self.assertEqual(
            finding.evidence["keys"]["cap_bytes"],
            {"file": POLICY["cap_bytes"], "factory": 21_000_000_000_000},
        )
        storage.load_policy(self.root, db=self.db)
        self.assertEqual(self._finding(storage.FINDING_POLICY).state, "closed")

    def test_a_malformed_file_refuses(self) -> None:
        (self.root / storage.POLICY_FILE).write_text("{not json", encoding="utf-8")
        with self.assertRaises(storage.PolicyError):
            storage.load_policy(self.root, db=self.db)

    def test_an_absolute_sentinel_refuses(self) -> None:
        self._write_policy(sentinel="/tmp/blocked.json")
        with self.assertRaises(storage.PolicyError):
            storage.load_policy(self.root, db=self.db)


class LedgerTests(StorageCase):
    def test_a_replay_returns_the_first_row_and_writes_nothing(self) -> None:
        first = self._free(subject="org/old", bytes=100, receipt="retire:a@1", models=1)
        second = self._free(subject="org/old", bytes=100, receipt="retire:a@1", models=1)
        self.assertEqual(first.id, second.id)
        self.assertEqual(len(self.db.list_storage_entries(limit=None)), 1)
        self.assertEqual(len(self.db.list_events(entity_id=first.id)), 1)

    def test_a_free_row_needs_a_receipt(self) -> None:
        with self.assertRaises(ValueError):
            storage.free(self.db, subject="org/old", bytes=10, receipt="  ")

    def test_unpaired_totals_and_summary(self) -> None:
        self._free(subject="org/a", bytes=100, receipt="retire:a@1", models=1)
        self._free(subject="org/b", bytes=50, receipt="retire:b@1")
        credit = self.db.unpaired_freed()
        self.assertEqual(credit, {"rows": 2, "bytes": 150, "models": 1})
        summary = self.db.storage_summary()
        self.assertEqual(summary["free_rows"], 2)
        self.assertEqual(summary["freed_bytes"], 150)
        self.assertEqual(summary["unpaired_bytes"], 150)

    def test_consume_credit_takes_whole_rows_oldest_first(self) -> None:
        first = self._free(
            subject="org/a", bytes=100, receipt="retire:a@1", when="2026-12-01T00:00:00Z"
        )
        second = self._free(
            subject="org/b", bytes=100, receipt="retire:b@1", when="2026-12-02T00:00:00Z"
        )
        admit = self.db.append_storage_entry(
            kind="admit", bytes=90, subject="org/new", receipt="item-1"
        )
        paired = self.db.consume_credit(admit.id, bytes=90, models=0)
        self.assertEqual(paired, [first.id])
        self.assertEqual(self.db.get_storage_entry(
            kind="free", subject="org/a", receipt="retire:a@1"
        ).paired_id, admit.id)
        self.assertEqual(self.db.get_storage_entry(
            kind="free", subject="org/b", receipt="retire:b@1"
        ).paired_id, "")
        admit2 = self.db.append_storage_entry(
            kind="admit", bytes=10, subject="org/new2", receipt="item-2"
        )
        self.assertEqual(self.db.consume_credit(admit2.id, bytes=10, models=0), [second.id])

    def test_consume_credit_refuses_an_unknown_admit(self) -> None:
        self._free(subject="org/a", bytes=100, receipt="retire:a@1")
        with self.assertRaises(Exception):
            self.db.consume_credit("storage-missing", bytes=10, models=0)


class AdmitTests(StorageCase):
    def test_size_unknown_refuses(self) -> None:
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=None, receipt="item-1")
        self.assertEqual(caught.exception.reason, "size-unknown")
        finding = self._finding("storage:admit:org/new")
        self.assertEqual(finding.state, "open")
        self.assertEqual(finding.evidence["reason"], "size-unknown")

    def test_the_over_cap_finding_blocks_before_measuring(self) -> None:
        self.db.upsert_watch_finding(
            key=storage.FINDING_OVER_CAP,
            detector="storage",
            severity="critical",
            subject="pool",
            evidence={},
            state="open",
        )
        self.transport.used = 1
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=10, receipt="item-1")
        self.assertEqual(caught.exception.reason, "storage-blocked")

    def test_over_budget_names_the_shortfall(self) -> None:
        self.transport.used = TARGET - 5
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=10, receipt="item-1")
        self.assertEqual(caught.exception.reason, "over-budget")
        self.assertEqual(caught.exception.evidence["shortfall_bytes"], 5)
        self.assertIn("storage free", caught.exception.detail)

    def test_an_unmeasurable_pool_refuses(self) -> None:
        self.transport.fail = True
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=10, receipt="item-1")
        self.assertEqual(caught.exception.reason, "unmeasurable")

    def test_an_invalid_policy_refuses(self) -> None:
        (self.root / storage.POLICY_FILE).write_text("{bad", encoding="utf-8")
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=10, receipt="item-1")
        self.assertEqual(caught.exception.reason, "policy-invalid")

    def test_unpaired_bytes_refuses(self) -> None:
        self._free(subject="org/old", bytes=100, receipt="retire:old@1", models=1)
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=500, receipt="item-1")
        self.assertEqual(caught.exception.reason, "unpaired-bytes")

    def test_unpaired_models_refuses_a_new_repo(self) -> None:
        self._free(subject="org/old", bytes=10_000, receipt="retire:old@1", models=0)
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/new", size=500, receipt="item-1")
        self.assertEqual(caught.exception.reason, "unpaired-models")

    def test_a_paired_admit_stamps_the_rows_it_consumed(self) -> None:
        free_row = self._free(
            subject="org/old", bytes=10_000, receipt="retire:old@1", models=1
        )
        entry = self._admit(subject="org/new", size=500, receipt="item-1")
        self.assertEqual(entry.kind, "admit")
        self.assertEqual(entry.bytes, 500)
        self.assertEqual(entry.models, 1)
        self.assertEqual(entry.note, "")
        self.assertEqual(
            self.db.get_storage_entry(
                kind="free", subject="org/old", receipt="retire:old@1"
            ).paired_id,
            entry.id,
        )
        self.assertIsNotNone(free_row)

    def test_a_replay_consumes_nothing_even_over_cap(self) -> None:
        self._free(subject="org/old", bytes=10_000, receipt="retire:old@1", models=1)
        first = self._admit(subject="org/new", size=500, receipt="item-1")
        self.transport.used = 25_000_000_000_000
        replay = self._admit(subject="org/new", size=500, receipt="item-1")
        self.assertEqual(first.id, replay.id)
        self.assertEqual(
            len([e for e in self.db.list_storage_entries(limit=None) if e.kind == "admit"]),
            1,
        )

    def test_a_preauthorized_subject_skips_pairing_once(self) -> None:
        self._write_policy(preauthorized=["org/pre"])
        first = self._admit(subject="org/pre", size=500, receipt="item-1")
        self.assertEqual(first.note, "preauthorized")
        self.assertEqual(first.paired_id, "")
        self.assertEqual(first.models, 1)
        with self.assertRaises(storage.StorageRefused) as caught:
            self._admit(subject="org/pre", size=500, receipt="item-2")
        self.assertEqual(caught.exception.reason, "unpaired-bytes")
        self._free(subject="org/old", bytes=600, receipt="retire:old@1", models=1)
        second = self._admit(subject="org/pre", size=500, receipt="item-2")
        self.assertEqual(second.note, "")
        self.assertEqual(second.models, 0)
        self.assertEqual(
            self.db.get_storage_entry(
                kind="free", subject="org/old", receipt="retire:old@1"
            ).paired_id,
            second.id,
        )

    def test_admit_item_takes_the_fit_size_then_the_hub_size(self) -> None:
        self._free(subject="org/old", bytes=10_000, receipt="retire:old@1", models=1)
        item = self.db.create_item(
            kind="model",
            title="sized",
            model_repo="org/sized",
            fit={
                "hf_checkpoint": {
                    "total_size_bytes": None,
                    "used_storage_bytes": 700,
                }
            },
        )
        entry = storage.admit_item(
            self.db,
            item,
            None,
            cfg=_cfg(self.root),
            transport=self.transport,
        )
        self.assertEqual(entry.bytes, 700)
        self.assertEqual(entry.subject, "org/sized")
        self.assertEqual(entry.receipt, item.id)
        # A second item whose fit carries no size refuses rather than guessing.
        unsized = self.db.create_item(
            kind="model",
            title="unsized",
            model_repo="org/unsized",
            fit={"hf_checkpoint": {}},
        )
        with self.assertRaises(storage.StorageRefused) as caught:
            storage.admit_item(
                self.db, unsized, None, cfg=_cfg(self.root), transport=self.transport
            )
        self.assertEqual(caught.exception.reason, "size-unknown")


class WardenTests(StorageCase):
    def test_the_threshold_sequence(self) -> None:
        self.transport.used = 18_100_000_000_000
        report = self._warden()
        self.assertEqual(report["pool_status"], "warn")
        self.assertEqual(self._finding(storage.FINDING_USAGE).state, "open")
        self.assertIsNone(self._finding(storage.FINDING_OVER_CAP))
        self.assertFalse(self.transport.sentinel_path().exists())

        self.transport.used = 20_100_000_000_000
        report = self._warden()
        self.assertEqual(report["pool_status"], "over-cap")
        critical = self._finding(storage.FINDING_OVER_CAP)
        self.assertEqual(critical.state, "open")
        self.assertEqual(critical.severity, "critical")
        sentinel = json.loads(self.transport.sentinel_path().read_text(encoding="utf-8"))
        self.assertEqual(sentinel["measured_used"], 20_100_000_000_000)
        self.assertEqual(sentinel["cap"], 20_000_000_000_000)
        self.assertEqual(sentinel["target"], TARGET)
        self.assertIn("freeing", sentinel)
        since = sentinel["since"]
        self.assertTrue(since)

        self.transport.used = 20_200_000_000_000
        self._warden()
        again = json.loads(self.transport.sentinel_path().read_text(encoding="utf-8"))
        self.assertEqual(again["since"], since)
        self.assertEqual(again["measured_used"], 20_200_000_000_000)

        self.transport.used = 19_100_000_000_000
        self._warden()
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "open")
        self.assertTrue(self.transport.sentinel_path().exists())
        self.assertEqual(self._finding(storage.FINDING_USAGE).state, "open")

        self.transport.used = TARGET
        self._warden()
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "closed")
        self.assertFalse(self.transport.sentinel_path().exists())
        self.assertEqual(self._finding(storage.FINDING_USAGE).state, "open")

        self.transport.used = 17_900_000_000_000
        self._warden()
        self.assertEqual(self._finding(storage.FINDING_USAGE).state, "closed")

    def test_an_unprobeable_pool_changes_nothing(self) -> None:
        self.transport.used = 20_100_000_000_000
        self._warden()
        self.transport.fail = True
        report = self._warden()
        self.assertTrue(report["errors"])
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "open")
        self.assertTrue(self.transport.sentinel_path().exists())

    def test_a_node_below_its_floor_names_every_image(self) -> None:
        self.transport.used = 18_500_000_000_000
        self.transport.node_free["node-33"] = 34_000_000_000
        self.transport.images["node-33"] = [
            "ghcr.io/littlecedar/tracked:1|sha256:1|10GB|[\"sha256:aaa\"]",
            "ghcr.io/other/unref:2|sha256:2|20GB|[\"sha256:bbb\"]",
            "local/build:3|sha256:3|4GB|[]",
        ]
        recipes = self.root / "recipes" / "lane"
        recipes.mkdir(parents=True)
        (recipes / "tracked.yaml").write_text(
            "container: ghcr.io/littlecedar/tracked:1@sha256:aaa\n", encoding="utf-8"
        )
        self._track()
        report = self._warden()
        node = next(row for row in report["nodes"] if row["node_id"] == "node-33")
        self.assertTrue(node["below_floor"])
        finding = self._finding("storage:node-floor:node-33")
        self.assertEqual(finding.state, "open")
        images = {entry["ref"]: entry for entry in finding.evidence["images"]}
        self.assertEqual(images["ghcr.io/littlecedar/tracked:1"]["class"], "tracked")
        self.assertEqual(
            images["ghcr.io/littlecedar/tracked:1"]["evidence"],
            "recipes/lane/tracked.yaml:1",
        )
        self.assertEqual(images["ghcr.io/other/unref:2"]["class"], "unreferenced")
        self.assertEqual(
            images["ghcr.io/other/unref:2"]["evidence"], storage.NO_REFERENCE
        )
        self.assertEqual(images["local/build:3"]["class"], "no digest")
        self.assertEqual(finding.evidence["unreferenced_gb"], 20.0)
        self.assertEqual(finding.evidence["unattributed_gb"], 4.0)
        self.assertIn("ghcr.io/other/unref:2", finding.evidence["freeing"])

        self.transport.node_free["node-33"] = 200_000_000_000
        self._warden()
        self.assertEqual(self._finding("storage:node-floor:node-33").state, "closed")

    def test_a_prose_citation_in_the_tracked_tree_marks_an_image_tracked(self) -> None:
        """A README's `repo:tag` protects an image as a `container:` pin does (AGENTS.md)."""
        self.transport.used = 18_500_000_000_000
        self.transport.node_free["node-33"] = 34_000_000_000
        self.transport.images["node-33"] = [
            'ghcr.io/littlecedar/prose:1|sha256:4|10GB|'
            '["ghcr.io/littlecedar/prose:1@sha256:ccc"]',
            'ghcr.io/littlecedar/gone:1|sha256:5|5GB|'
            '["ghcr.io/littlecedar/gone:1@sha256:ddd"]',
        ]
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "README.md").write_text(
            "Pull `ghcr.io/littlecedar/prose:1` before the run.\n", encoding="utf-8"
        )
        self._track()
        self._warden()
        images = {
            entry["ref"]: entry
            for entry in self._finding("storage:node-floor:node-33").evidence["images"]
        }
        self.assertEqual(images["ghcr.io/littlecedar/prose:1"]["class"], "tracked")
        self.assertEqual(
            images["ghcr.io/littlecedar/prose:1"]["evidence"], "tools/README.md:1"
        )
        self.assertEqual(images["ghcr.io/littlecedar/gone:1"]["class"], "unreferenced")
        self.assertEqual(
            images["ghcr.io/littlecedar/gone:1"]["evidence"], storage.NO_REFERENCE
        )

    @contextlib.contextmanager
    def _without_git(self):
        """A PATH shim holding the tools the head path needs, but no git."""
        shim = Path(tempfile.mkdtemp(prefix="no-git-"))
        for name in ("sh", "rm"):
            found = shutil.which(name)
            if found is not None:
                (shim / name).symlink_to(found)
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = str(shim)
        try:
            yield
        finally:
            os.environ["PATH"] = old
            shutil.rmtree(shim, ignore_errors=True)

    def test_an_unavailable_scan_is_a_finding_not_an_empty_reference_set(self) -> None:
        """No git means no attribution: one finding, every image `unattributed`, never unreferenced."""
        self.transport.used = 18_500_000_000_000
        self.transport.node_free["node-33"] = 34_000_000_000
        self.transport.images["node-33"] = [
            'ghcr.io/littlecedar/tracked:1|sha256:1|10GB|'
            '["ghcr.io/littlecedar/tracked:1@sha256:aaa"]',
            'ghcr.io/other/unref:2|sha256:2|20GB|'
            '["ghcr.io/other/unref:2@sha256:bbb"]',
        ]
        with self._without_git():
            self._warden()
        finding = self._finding(storage.FINDING_SCAN)
        self.assertIsNotNone(finding)
        self.assertEqual(finding.state, "open")
        self.assertEqual(finding.evidence["host"], POLICY["probe_host"])
        self.assertIn("git", finding.evidence["error"])
        self.assertEqual(
            len(
                [
                    row
                    for row in self.db.list_watch_findings()
                    if row.key == storage.FINDING_SCAN
                ]
            ),
            1,
        )
        floor = self._finding("storage:node-floor:node-33").evidence
        images = {entry["ref"]: entry for entry in floor["images"]}
        self.assertTrue(all(e["class"] == "unattributed" for e in images.values()))
        self.assertTrue(
            all(e["evidence"] == storage.FINDING_SCAN for e in images.values())
        )
        self.assertNotIn("unreferenced", {e["class"] for e in images.values()})
        self.assertEqual(floor["unreferenced_gb"], 0.0)

        recipes = self.root / "recipes" / "lane"
        recipes.mkdir(parents=True)
        (recipes / "tracked.yaml").write_text(
            "container: ghcr.io/littlecedar/tracked:1@sha256:aaa\n", encoding="utf-8"
        )
        self._track()
        self._warden()
        self.assertEqual(self._finding(storage.FINDING_SCAN).state, "closed")
        classes = {
            entry["ref"]: entry["class"]
            for entry in self._finding("storage:node-floor:node-33").evidence["images"]
        }
        self.assertEqual(classes["ghcr.io/littlecedar/tracked:1"], "tracked")
        self.assertEqual(classes["ghcr.io/other/unref:2"], "unreferenced")

    def test_a_failed_scan_reports_the_error_and_an_empty_one_does_not(self) -> None:
        citations, error = storage.image_citations(self.root, {"ghcr.io/x:1"})
        self.assertEqual(citations, {})
        self.assertIn("not a git repository", error)
        self._track()
        citations, error = storage.image_citations(self.root, {"ghcr.io/x:1"})
        self.assertEqual((citations, error), ({}, ""))

    def test_readme_drift_fires_only_on_a_table_row(self) -> None:
        self.transport.used = 18_500_000_000_000
        (self.root / "README.md").write_text("| arm-a | desc |\n", encoding="utf-8")
        recipes = self.root / "recipes" / "lane"
        recipes.mkdir(parents=True)
        (recipes / "arm-a.yaml").write_text("model: org/model-a\n", encoding="utf-8")
        self._free(
            subject="org/model-a",
            bytes=10_000,
            receipt="retire:arm-a@abc123",
            models=1,
        )
        report = self._warden()
        self.assertEqual(len(report["readme_stale"]), 1)
        finding = self._finding("storage:readme-stale:arm-a")
        self.assertEqual(finding.state, "open")
        self.assertEqual(finding.evidence["readme"], "README.md")
        self.assertEqual(finding.evidence["line"], 1)
        self.assertEqual(finding.evidence["subject"], "org/model-a")

        (self.root / "README.md").write_text(
            "arm-a is retired; the row is gone.\n", encoding="utf-8"
        )
        report = self._warden()
        self.assertEqual(report["readme_stale"], [])
        self.assertEqual(self._finding("storage:readme-stale:arm-a").state, "closed")

    def test_a_revision_free_row_does_not_scan_the_readme(self) -> None:
        self.transport.used = 18_500_000_000_000
        (self.root / "README.md").write_text("| arm-a | desc |\n", encoding="utf-8")
        recipes = self.root / "recipes" / "lane"
        recipes.mkdir(parents=True)
        (recipes / "arm-a.yaml").write_text("model: org/model-a\n", encoding="utf-8")
        self._free(
            subject="org/model-a", bytes=10_000, receipt="retire:arm-a@abc123", models=0
        )
        self.assertEqual(self._warden()["readme_stale"], [])

    def test_clear_gate_removes_the_sentinel_and_closes_the_critical(self) -> None:
        self.transport.used = 20_100_000_000_000
        self._warden()
        self.transport.used = 18_900_000_000_000
        report = storage.clear_gate(
            self.db,
            transport=self.transport,
            repo_dir=self.root,
            actor="operator",
        )
        self.assertTrue(report["cleared"])
        self.assertEqual(report["measured_used"], 18_900_000_000_000)
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "closed")
        self.assertFalse(self.transport.sentinel_path().exists())
        events = [
            event
            for event in self.db.list_events(entity_type="storage")
            if event.event_type == "storage.sentinel_cleared"
        ]
        self.assertEqual(events[-1].payload["measured_used"], 18_900_000_000_000)

    def test_free_below_target_clears_sentinel_and_finding_immediately(self) -> None:
        self.transport.used = 20_100_000_000_000
        self._warden()
        self.assertTrue(self.transport.sentinel_path().exists())
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "open")

        self.transport.used = TARGET
        storage.free(
            self.db,
            subject="org/reclaimed",
            bytes=1_000_000,
            receipt="reclaim:test",
            transport=self.transport,
            repo_dir=self.root,
        )
        self.assertFalse(self.transport.sentinel_path().exists())
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "closed")
        self.assertEqual(storage.read_sentinel(self.transport, storage.load_policy(self.root, db=self.db)), None)

    def test_free_with_unmeasurable_pool_keeps_the_brake_closed(self) -> None:
        self.transport.used = 20_100_000_000_000
        self._warden()
        self.transport.fail = True
        storage.free(
            self.db,
            subject="org/reclaimed",
            bytes=1_000_000,
            receipt="reclaim:test",
            transport=self.transport,
            repo_dir=self.root,
        )
        self.assertTrue(self.transport.sentinel_path().exists())
        self.assertEqual(self._finding(storage.FINDING_OVER_CAP).state, "open")

    def test_status_exposes_warden_age(self) -> None:
        self.db.ensure_scheduled_task(
            storage.WARDEN_TASK,
            "storage warden",
            interval_s=3600,
            timeout_s=600,
        )
        self.db._conn().execute(
            "UPDATE scheduled_tasks SET last_started_at = ?, last_finished_at = ?, "
            "last_outcome = 'ok' WHERE name = ?",
            ("2026-12-15T00:00:00Z", "2026-12-15T00:01:00Z", storage.WARDEN_TASK),
        )
        self.db._conn().commit()
        report = storage.status(self.db, repo_dir=self.root, transport=self.transport)
        self.assertIsNotNone(report["last_warden_age_s"])
        self.assertGreater(report["last_warden_age_s"], 0)


def _cfg(repo_dir: Path):
    from types import SimpleNamespace

    return SimpleNamespace(
        app=SimpleNamespace(
            paths=SimpleNamespace(repo_dir=str(repo_dir)),
            storage=SimpleNamespace(overrides=lambda: {}),
        )
    )


@unittest.skipUnless(HAVE_DJANGO, "install autofactory[web]")
class StorageSurfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tests.test_webdjango import _ensure_django

        cls.factory_db, _admin_db = _ensure_django()
        from django.test import override_settings

        cls._override = override_settings(ALLOWED_HOSTS=["testserver"])
        cls._override.enable()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._override.disable()

    def setUp(self) -> None:
        from autofactory.webdjango import services

        services.reset()
        self.addCleanup(services.reset)

    def test_the_api_and_page_read_one_ledger(self) -> None:
        db = FactoryDB(self.factory_db)
        db.initialize()
        storage.free(
            db,
            subject="org/page-model",
            bytes=123_000_000_000,
            receipt="retire:page-arm@abc123",
            models=1,
        )
        db.close()
        from autofactory.api import FactoryAPI

        api = FactoryAPI(FactoryDB(self.factory_db))
        response = api.handle("GET", "/api/storage")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body["policy"]["cap_bytes"], 20_000_000_000_000)
        self.assertTrue(
            any(
                row["subject"] == "org/page-model" for row in response.body["ledger"]
            )
        )
        from django.test import Client

        page = Client().get("/board/storage/")
        self.assertEqual(page.status_code, 200)
        html = page.content.decode("utf-8")
        self.assertIn("BeeGFS pool cap", html)
        self.assertIn("org/page-model", html)
        self.assertIn("page-arm@abc123", html)


class StorageCliTests(unittest.TestCase):
    def _config(self, root: Path) -> Path:
        repo = root / "repo"
        repo.mkdir()
        (repo / storage.POLICY_FILE).write_text(json.dumps(POLICY), encoding="utf-8")
        state = root / "state"
        state.mkdir()
        cfg_dir = root / "config"
        cfg_dir.mkdir()
        (cfg_dir / "config.toml").write_text(
            f'[paths]\nrepo_dir = "{repo.as_posix()}"\nstate_dir = "{state.as_posix()}"\n',
            encoding="utf-8",
        )
        (cfg_dir / "fleet.toml").write_text(
            """\
[cluster]
name = "WOPR"
ssh_user = "operator"
head_node_id = "node-30"
beegfs_mount = "/mnt/beegfs"

[[nodes]]
node_id = "node-30"
host = "198.51.100.30"
role = "head"
""",
            encoding="utf-8",
        )
        return cfg_dir

    def test_free_then_ledger_round_trip(self) -> None:
        from autofactory.cli import main as cli_main

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = self._config(Path(tmp))
            code = cli_main(
                [
                    "storage",
                    "free",
                    "--subject",
                    "org/cli-model",
                    "--bytes",
                    "9000000000",
                    "--receipt",
                    "retire:cli-arm@abc123",
                    "--models",
                    "1",
                    "--config-dir",
                    str(cfg_dir),
                ]
            )
            self.assertEqual(code, 0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_main(
                    ["storage", "ledger", "--config-dir", str(cfg_dir)]
                )
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn("org/cli-model", text)
            self.assertIn("free", text)
            self.assertIn("retire:cli-arm@abc123", text)

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_main(
                    ["storage", "ledger", "--json", "--config-dir", str(cfg_dir)]
                )
            self.assertEqual(code, 0)
            rows = json.loads(out.getvalue())
            self.assertEqual(rows[0]["subject"], "org/cli-model")
            self.assertEqual(rows[0]["models"], 1)


if __name__ == "__main__":
    unittest.main()
