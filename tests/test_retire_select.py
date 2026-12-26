"""Guards for tools/retire-select.py: the score, the four vetoes, and lane moves.

Run:
    uv run python -B -m unittest tests.test_retire_select

Why this file exists. The tool proposes what leaves the registry and what model
bytes become reclaimable; the page, the CLI and the conservation gate quote its
output, so a wrong component is a wrong deletion. The fixture pins each weighted
component against a hand-computed score, each veto with its reason, the lane
eligibility booleans (a held arm is skipped, a lane-level hold blocks, the
last-arm rule is scoped to partial moves), the byte-identical determinism, the
``--base`` tree read, and the backfill's date/verdict mapping.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "retire-select.py"


def _load():
    spec = importlib.util.spec_from_file_location("retire_select", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["retire_select"] = module
    spec.loader.exec_module(module)
    return module


retire = _load()

STAMP = "2026-12-01T00:00:00Z"
NOW = "2026-12-15T00:00:00Z"
C1_DATE = "2026-12-01T00:00:00+00:00"
C2_DATE = "2026-12-10T00:00:00+00:00"

RECIPES = {
    "recipes/lane-a/arm-a.yaml": (
        "model: org/Family-7B\nmodel_revision: r1\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-a/arm-b.yaml": (
        "model: org/Family-7B\nmodel_revision: r2\n"
        "container: littlecedar/img:v1@sha256:bbb\nruntime: vllm\nmods:\n  - mods/x\n"
    ),
    "recipes/lane-b/zz-probe.yaml": (
        "model: other/Probe-3B\nmodel_revision: r3\n"
        "container: oci-relay/pinned:abc\nruntime: vllm\n"
    ),
    "recipes/lane-c/solo.yaml": (
        "model: solo/Only-1B\nmodel_revision: r4\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-d/gated.yaml": (
        "model: gated/Gated-2B\nmodel_revision: r5\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-e/a1.yaml": (
        "model: fam2/Twin-5B\nmodel_revision: r6\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-e/a2.yaml": (
        "model: fam2/Twin-5B\nmodel_revision: r7\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-f/held-only.yaml": (
        "model: held/Held-9B\nmodel_revision: r8\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-g/g1.yaml": (
        "model: lanehold/LH-4B\nmodel_revision: r9\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
    "recipes/lane-g/g2.yaml": (
        "model: lanehold/LH-4B\nmodel_revision: r10\n"
        "container: lmsysorg/sglang:v1@sha256:aaa\nruntime: sglang\n"
    ),
}
# Commit 2 adds one arm, so --base can prove it ranks the old tree.
LATE = "recipes/lane-e/a2.yaml"


def git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args}: {proc.stderr}")
    return proc.stdout.strip()


# The Temporal domain-store tables retire-select reads (schema migrations 1-5).
TEMPORAL_SCHEMA = """
CREATE TABLE items (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  spec_json TEXT NOT NULL DEFAULT '{}',
  track TEXT NOT NULL DEFAULT 'production',
  stage TEXT NOT NULL DEFAULT 'backlog',
  status TEXT NOT NULL DEFAULT 'queued',
  priority INTEGER NOT NULL DEFAULT 10,
  estimate_h REAL NOT NULL DEFAULT 1.0,
  kind TEXT NOT NULL DEFAULT 'work',
  node_cost INTEGER NOT NULL DEFAULT 1,
  retry_count INTEGER NOT NULL DEFAULT 0,
  next_retry_at REAL NOT NULL DEFAULT 0,
  last_error_sig TEXT NOT NULL DEFAULT '',
  pr_branch TEXT NOT NULL DEFAULT '',
  pr_url TEXT NOT NULL DEFAULT '',
  shipped_at TEXT NOT NULL DEFAULT '',
  dismissed_at TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE stage_runs (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL,
  stage TEXT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'running',
  remote_task_id TEXT NOT NULL DEFAULT '',
  started_at TEXT NOT NULL,
  finished_at TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE gates (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL,
  gate_type TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  summary TEXT NOT NULL,
  details_json TEXT NOT NULL DEFAULT '{}',
  requested_at TEXT NOT NULL,
  resolved_at TEXT NOT NULL DEFAULT '',
  resolved_by TEXT NOT NULL DEFAULT '',
  decision_note TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE receipts (
  id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL,
  stage_run_id TEXT,
  recipe_path TEXT NOT NULL,
  hosts_json TEXT NOT NULL DEFAULT '[]',
  sparkrun_task_id TEXT NOT NULL DEFAULT '',
  image_digest TEXT NOT NULL DEFAULT '',
  model_revision TEXT NOT NULL DEFAULT '',
  ttr_s REAL,
  boot_verdict TEXT NOT NULL,
  oom_verdict TEXT NOT NULL DEFAULT 'unknown',
  measured INTEGER NOT NULL DEFAULT 0,
  throughput_json TEXT NOT NULL DEFAULT '{}',
  quality_json TEXT NOT NULL DEFAULT '{}',
  metrics_status_json TEXT NOT NULL DEFAULT '{}',
  serve_logs_json TEXT NOT NULL DEFAULT '[]',
  overrides_json TEXT NOT NULL DEFAULT '[]',
  receipt_dir TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
"""


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q")
        git(self.root, "remote", "add", "origin", "https://github.com/littlecedar/fixture.git")
        for path, text in RECIPES.items():
            if path == LATE:
                continue
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.first = self.commit(C1_DATE, "fixture arms")
        late = self.root / LATE
        late.write_text(RECIPES[LATE], encoding="utf-8")
        self.base = self.commit(C2_DATE, "late arm")
        self.state_dir = Path(self._tmp.name) / "state"
        self.state_dir.mkdir(parents=True)
        self.db_path = self.state_dir / "factory.db"
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.executescript(TEMPORAL_SCHEMA)
        self.conn.commit()
        self._items: dict[str, str] = {}

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def commit(self, date: str, message: str) -> str:
        git(self.root, "add", "-A")
        env = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
        git(
            self.root,
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-q",
            "-m",
            message,
            env=env,
        )
        return git(self.root, "rev-parse", "HEAD")

    def item(self, path: str) -> str:
        if path not in self._items:
            item_id = f"item-{Path(path).stem}"
            self.conn.execute(
                "INSERT OR IGNORE INTO items (id, title, spec_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (item_id, Path(path).stem, json.dumps({"recipe_path": path}), STAMP, STAMP),
            )
            self.conn.commit()
            self._items[path] = item_id
        return self._items[path]

    def receipt(
        self,
        path: str,
        *,
        created_at: str,
        boot_verdict: str = "healthy",
        measured: bool = True,
        oom_verdict: str = "clean",
        task_id: str = "",
        receipt_id: str | None = None,
    ) -> None:
        receipt_id = receipt_id or f"rcpt-{Path(path).stem}-{created_at}"
        self.conn.execute(
            "INSERT INTO receipts (id, item_id, recipe_path, hosts_json, sparkrun_task_id, "
            "boot_verdict, oom_verdict, measured, receipt_dir, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                receipt_id,
                self.item(path),
                path,
                json.dumps(["node-30"]),
                task_id,
                boot_verdict,
                oom_verdict,
                1 if measured else 0,
                f"~/benchmarks/x/{Path(path).stem}",
                created_at,
            ),
        )
        self.conn.commit()

    def open_gate(
        self,
        path: str,
        gate_type: str = "post_fit",
        summary: str = "fixture gate",
        gate_id: str = "gate-fixture",
    ) -> None:
        self.conn.execute(
            "INSERT INTO gates (id, item_id, gate_type, status, summary, requested_at, "
            "created_at, updated_at) VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
            (gate_id, self.item(path), gate_type, summary, STAMP, STAMP, STAMP),
        )
        self.conn.commit()

    def stage_run(self, path: str, *, task_id: str, finished_at: str = "") -> None:
        self.conn.execute(
            "INSERT INTO stage_runs (id, item_id, stage, status, remote_task_id, started_at, "
            "finished_at, created_at, updated_at) VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?)",
            (
                f"run-{task_id}",
                self.item(path),
                "performance_assessment",
                task_id,
                STAMP,
                finished_at,
                STAMP,
                STAMP,
            ),
        )
        self.conn.commit()

    def hold(self, *targets: str) -> None:
        path = self.state_dir / "retirement-selection.json"
        payload: dict = {}
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
        holds = list(payload.get("holds") or [])
        for target in targets:
            if target not in holds:
                holds.append(target)
        payload["holds"] = holds
        path.write_text(json.dumps(payload), encoding="utf-8")

    def tables(self) -> set[str]:
        return {
            str(row[0])
            for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

    def run_tool_rc(
        self,
        *argv: str,
        listing: list[dict[str, object]] | None = None,
        tids: set[str] | None = None,
        db_file: Path | None = None,
        benchmarks: Path | None = None,
    ):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = retire.main(
                list(argv),
                root=self.root,
                db_file=db_file or self.db_path,
                state_dir=self.state_dir,
                listing=listing if listing is not None else [],
                running_tids=set() if tids is None else tids,
                benchmarks_dir=benchmarks,
            )
        return rc, out.getvalue(), err.getvalue()

    def run_tool(self, *argv: str, **kwargs) -> str:
        rc, out, err = self.run_tool_rc(*argv, **kwargs)
        self.assertEqual(rc, 0, err)
        return out

    def document(self, *argv: str, **kwargs) -> dict:
        return json.loads(self.run_tool("--json", *argv, **kwargs))


class FamilyAndImageTests(unittest.TestCase):
    def test_family_key_cuts_at_the_size_token_else_three_segments(self) -> None:
        cases = {
            "example/Model-7B": "Model-7B",
            "example/Model-122B-GGUF:UD-Q3_K_XL": "Model-122B",
            "example/Model-122B-AWQ-INT4": "Model-122B",
            "example/Model-27B-MLX-4bit": "Model-27B",
            "RicursiveAI/Ripple-65B-Preview": "Ripple-65B",
            "harness-hub/Inkling-2-Mini-pi-adapted-GGUF:Q8_0": "Inkling-2-Mini",
            "example/Model-V4.1-Flash-1017": "Model-V4.1-Flash",
            "example/Model-Flash-Next-NVFP4": "Model-Flash-Next",
        }
        for model, expected in cases.items():
            with self.subTest(model=model):
                self.assertEqual(retire.family_key(model), expected)

    def test_local_image_is_the_owner_build_or_an_undigested_carry(self) -> None:
        owner = "littlecedar"
        self.assertFalse(retire.is_local_image("lmsysorg/sglang:v1@sha256:aaa", owner))
        self.assertTrue(retire.is_local_image("ghcr.io/littlecedar/littlecedar-sglang@sha256:aaa", owner))
        self.assertTrue(retire.is_local_image("littlecedar/littlecedar-llamacpp:tag@sha256:aaa", owner))
        self.assertTrue(retire.is_local_image("oci-relay/pinned:4856ba8c", owner))
        self.assertFalse(retire.is_local_image("lmsysorg/sglang:v1@sha256:aaa", ""))


class ScoreTests(Fixture):
    def test_a_measured_healthy_arm_has_hand_computed_components(self) -> None:
        self.receipt("recipes/lane-a/arm-a.yaml", created_at="2026-12-07T00:00:00Z")
        doc = self.document("--now", NOW)
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-a/arm-a.yaml")
        # 8 d recency (outside the in-work veto), healthy measured (0), family
        # of 2 (dup 1/4), shared repo with a unique revision (0.5), cheap 1.0.
        self.assertEqual(arm["score"], 18.8)
        self.assertEqual(arm["verdict"], "healthy")
        self.assertEqual(arm["evidence_at"], "2026-12-07T00:00:00Z")
        self.assertAlmostEqual(arm["components"]["recency"], 0.3 * 8 / 180, places=6)
        self.assertEqual(arm["components"]["verdict"], 0.0)
        self.assertEqual(arm["components"]["duplication"], 0.05)
        self.assertEqual(arm["components"]["orphan"], 0.075)
        self.assertEqual(arm["components"]["probe"], 0.0)
        self.assertEqual(arm["components"]["cheap_rebuild"], 0.05)

    def test_a_healthy_unmeasured_verdict_is_two_tenths(self) -> None:
        self.receipt(
            "recipes/lane-a/arm-a.yaml",
            created_at="2026-12-07T00:00:00Z",
            measured=False,
        )
        doc = self.document("--now", NOW)
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-a/arm-a.yaml")
        self.assertEqual(arm["verdict"], "healthy")
        self.assertEqual(arm["components"]["verdict"], 0.04)  # 0.20 weight × 0.2

    def test_a_failed_boot_is_the_strongest_verdict(self) -> None:
        self.receipt(
            "recipes/lane-a/arm-a.yaml",
            created_at="2026-12-07T00:00:00Z",
            boot_verdict="boot_failed",
            measured=False,
            oom_verdict="unknown",
        )
        doc = self.document("--now", NOW)
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-a/arm-a.yaml")
        self.assertEqual(arm["verdict"], "failed")
        self.assertEqual(arm["components"]["verdict"], 0.2)

    def test_a_backfilled_unknown_keeps_the_default_and_says_unknown(self) -> None:
        evidence = retire.build_evidence(
            None,
            [
                {
                    "observed_at": "2026-12-07T00:00:00Z",
                    "verdict": "unknown",
                    "source": "serve.log",
                }
            ],
            "2026-12-01T00:00:00Z",
        )
        self.assertEqual(evidence.verdict, "unknown")
        arms, _ = retire.load_recipes(self.root)
        arm = next(a for a in arms if a.path == "recipes/lane-a/arm-a.yaml")
        components = retire.score_components(
            arm,
            evidence,
            now=retire.parse_iso(NOW),
            family_count=1,
            repo_count=1,
            rev_count=1,
            size_gb=0.0,
            owner="",
        )
        self.assertEqual(retire.weighted(components)["verdict"], 0.1)  # 0.20 × 0.5

    def test_a_listing_size_lowers_cheap_rebuild_by_fifteen_hundredths(self) -> None:
        listing = [{"repo_id": "org/Family-7B", "size": "120.0G"}]
        doc = self.document("--now", NOW, listing=listing)
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-a/arm-a.yaml")
        self.assertEqual(arm["model_gb"], 120.0)
        self.assertEqual(arm["components"]["cheap_rebuild"], 0.035)  # 0.05 × 0.7
        # no receipt: 0.30×14/180 + 0.20×0.5 + 0.20×0.25 + 0.15×0.5 + 0.05×0.7
        self.assertEqual(arm["score"], 28.3)

    def test_the_zz_probe_outranks_a_plain_arm(self) -> None:
        doc = self.document("--now", NOW)
        probe = next(row for row in doc["arms"] if row["path"] == "recipes/lane-b/zz-probe.yaml")
        self.assertEqual(probe["components"]["probe"], 0.1)
        self.assertEqual(probe["components"]["orphan"], 0.15)
        self.assertEqual(probe["score"], 40.8)
        self.assertEqual(doc["arms"][0]["path"], "recipes/lane-b/zz-probe.yaml")

    def test_a_mods_and_local_image_arm_pays_both_terms(self) -> None:
        doc = self.document("--now", NOW)
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-a/arm-b.yaml")
        self.assertEqual(arm["components"]["cheap_rebuild"], 0.015)  # 0.05 × (1 − 0.4 − 0.3)


class VetoTests(Fixture):
    def test_a_live_serve_vetoes_the_arm_its_receipt_names(self) -> None:
        self.receipt(
            "recipes/lane-a/arm-a.yaml", created_at="2026-12-07T00:00:00Z", task_id="tid-live"
        )
        out = self.run_tool("--now", NOW, tids={"tid-live"})
        doc = json.loads(self.run_tool("--json", "--now", NOW, tids={"tid-live"}))
        self.assertNotIn("recipes/lane-a/arm-a.yaml", [row["path"] for row in doc["arms"]])
        self.assertIn("live serve", out)
        explain = self.run_tool("--explain", "recipes/lane-a/arm-a.yaml", "--now", NOW, tids={"tid-live"})
        self.assertIn("vetoed: live serve", explain)

    def test_a_two_day_old_observation_is_in_work(self) -> None:
        self.receipt("recipes/lane-c/solo.yaml", created_at="2026-12-13T00:00:00Z")
        doc = self.document("--now", NOW)
        self.assertNotIn("recipes/lane-c/solo.yaml", [row["path"] for row in doc["arms"]])
        out = self.run_tool("--now", NOW)
        self.assertIn("in work", out)

    def test_an_accepted_in_work_arm_still_ranks_and_other_vetoes_hold(self) -> None:
        self.receipt("recipes/lane-c/solo.yaml", created_at="2026-12-13T00:00:00Z")
        self.receipt(
            "recipes/lane-a/arm-a.yaml", created_at="2026-12-13T00:00:00Z", task_id="tid-live"
        )
        accept = self.root / "tools" / "retire-accepted.json"
        accept.parent.mkdir(parents=True, exist_ok=True)
        accept.write_text(
            json.dumps(
                {
                    "accepted": [
                        {
                            "path": "recipes/lane-c/solo.yaml",
                            "class": "in_work",
                            "reason": "probe rejected; no measured receipt",
                            "since": "2026-12-15",
                        },
                        {
                            "path": "recipes/lane-a/arm-a.yaml",
                            "class": "in_work",
                            "reason": "accepted in work, still vetoed as a live serve",
                            "since": "2026-12-15",
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )
        doc = self.document("--now", NOW, tids={"tid-live"})
        paths = [row["path"] for row in doc["arms"]]
        self.assertIn("recipes/lane-c/solo.yaml", paths)
        self.assertNotIn("recipes/lane-a/arm-a.yaml", paths)
        out = self.run_tool("--now", NOW, tids={"tid-live"})
        self.assertIn("live serve", out)

    def test_a_pending_gate_vetoes_the_items_recipe(self) -> None:
        self.open_gate("recipes/lane-d/gated.yaml", "post_fit", "fixture gate", "gate-fixture")
        doc = self.document("--now", NOW)
        self.assertNotIn("recipes/lane-d/gated.yaml", [row["path"] for row in doc["arms"]])
        self.assertIn("pending gate gate-fixture", self.run_tool("--now", NOW))

    def test_an_open_stage_run_maps_a_live_task_to_its_recipe(self) -> None:
        self.stage_run("recipes/lane-a/arm-a.yaml", task_id="tid-live")
        db = retire.gather_db(self.db_path, state_dir=self.state_dir)
        self.assertEqual(db["tid_recipe"]["tid-live"], "recipes/lane-a/arm-a.yaml")
        out = self.run_tool("--now", NOW, tids={"tid-live"})
        self.assertIn("live serve", out)

    def test_an_arm_hold_is_a_veto_with_its_reason(self) -> None:
        self.hold("recipes/lane-e/a1.yaml")
        doc = self.document("--now", NOW)
        self.assertNotIn("recipes/lane-e/a1.yaml", [row["path"] for row in doc["arms"]])
        self.assertIn("held (arm)", self.run_tool("--now", NOW))

    def test_a_lane_hold_vetoes_every_arm_in_the_lane(self) -> None:
        self.hold("lane-g")
        doc = self.document("--now", NOW)
        paths = [row["path"] for row in doc["arms"]]
        self.assertNotIn("recipes/lane-g/g1.yaml", paths)
        self.assertNotIn("recipes/lane-g/g2.yaml", paths)
        self.assertIn("held (lane)", self.run_tool("--now", NOW))


class LaneTests(Fixture):
    def _lanes(self) -> dict[str, dict]:
        self.receipt(
            "recipes/lane-a/arm-b.yaml", created_at="2026-12-07T00:00:00Z", task_id="tid-live"
        )
        self.receipt("recipes/lane-c/solo.yaml", created_at="2026-12-13T00:00:00Z")
        self.open_gate("recipes/lane-d/gated.yaml", "post_fit", "fixture gate", "gate-fixture")
        self.hold(
            "recipes/lane-e/a1.yaml",
            "recipes/lane-f/held-only.yaml",
            "lane-g",
        )
        doc = self.document(
            "--now",
            NOW,
            tids={"tid-live"},
            listing=[
                {"repo_id": "org/Family-7B", "size": "120.0G"},
                {"repo_id": "other/Probe-3B", "size": "10.0G"},
                {"repo_id": "fam2/Twin-5B", "size": "20.0G"},
                {"repo_id": "held/Held-9B", "size": "30.0G"},
                {"repo_id": "lanehold/LH-4B", "size": "40.0G"},
            ],
        )
        return {row["lane"]: row for row in doc["lanes"]}

    def test_a_hard_blocked_arm_makes_whole_false_but_partial_stays(self) -> None:
        lanes = self._lanes()
        lane = lanes["lane-a"]
        self.assertEqual((lane["arms"], lane["scored"]), (2, 1))
        self.assertFalse(lane["whole"])  # one arm is live-served
        self.assertTrue(lane["partial"])  # the other can still be picked
        self.assertEqual(lane["retires"], ["recipes/lane-a/arm-a.yaml"])
        self.assertEqual(lane["reclaimable_gb"], 0.0)  # the live arm names the repo

    def test_a_two_arm_lane_with_one_held_arm_is_a_whole_move(self) -> None:
        lane = self._lanes()["lane-e"]
        self.assertEqual(lane["arms"], 2)
        self.assertEqual(lane["retires"], ["recipes/lane-e/a2.yaml"])
        self.assertEqual(lane["skipped"], ["recipes/lane-e/a1.yaml"])
        self.assertTrue(lane["whole"])
        self.assertTrue(lane["partial"])
        self.assertEqual(lane["reclaimable_gb"], 0.0)  # the held arm still names the repo

    def test_a_one_arm_lane_is_a_whole_move_and_not_a_partial_one(self) -> None:
        lane = self._lanes()["lane-b"]
        self.assertEqual(lane["arms"], 1)
        self.assertTrue(lane["whole"])
        self.assertFalse(lane["partial"])
        self.assertEqual(lane["retires"], ["recipes/lane-b/zz-probe.yaml"])
        self.assertEqual(lane["reclaimable_gb"], 10.0)

    def test_a_lane_whose_only_arm_is_held_retires_nothing(self) -> None:
        lane = self._lanes()["lane-f"]
        self.assertEqual((lane["arms"], lane["scored"]), (1, 0))
        self.assertEqual(lane["retires"], [])
        self.assertFalse(lane["whole"])
        self.assertFalse(lane["partial"])

    def test_a_lane_level_hold_blocks_the_lane(self) -> None:
        lane = self._lanes()["lane-g"]
        self.assertEqual(lane["retires"], [])
        self.assertFalse(lane["whole"])
        self.assertFalse(lane["partial"])

    def test_an_in_work_or_gated_one_arm_lane_is_not_whole(self) -> None:
        lanes = self._lanes()
        for name in ("lane-c", "lane-d"):
            with self.subTest(lane=name):
                self.assertFalse(lanes[name]["whole"])
                self.assertFalse(lanes[name]["partial"])

    def test_lane_score_is_the_highest_arm_score(self) -> None:
        doc = self.document("--now", NOW)
        lane = next(row for row in doc["lanes"] if row["lane"] == "lane-b")
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-b/zz-probe.yaml")
        self.assertEqual(lane["score"], arm["score"])


class DeterminismTests(Fixture):
    def test_two_json_runs_are_byte_identical(self) -> None:
        self.receipt("recipes/lane-a/arm-a.yaml", created_at="2026-12-07T00:00:00Z")
        first = self.run_tool("--json", "--now", NOW)
        second = self.run_tool("--json", "--now", NOW)
        self.assertEqual(first, second)

    def test_now_defaults_to_the_newest_evidence(self) -> None:
        self.receipt("recipes/lane-a/arm-a.yaml", created_at="2026-12-07T00:00:00Z")
        doc = self.document()
        # The newest evidence is the late commit's recipe doc (2026-12-10).
        self.assertEqual(doc["now"], "2026-12-10T00:00:00Z")

    def test_the_pinned_shape(self) -> None:
        doc = self.document("--now", NOW)
        self.assertEqual(sorted(doc), ["arms", "base", "digest", "lanes", "now", "schema"])
        self.assertEqual(doc["schema"], 1)
        self.assertIsNone(doc["base"])
        self.assertEqual(len(doc["digest"]), 64)
        self.assertEqual(
            sorted(doc["arms"][0]),
            ["components", "evidence_at", "family", "lane", "model_gb", "path", "score", "verdict"],
        )
        self.assertEqual(
            sorted(doc["lanes"][0]),
            ["arms", "lane", "partial", "reclaimable_gb", "retires", "score", "scored", "skipped", "whole"],
        )


class BaseTests(Fixture):
    def test_base_ranks_the_old_tree_and_is_stamped(self) -> None:
        doc = self.document("--now", NOW, "--base", self.first)
        self.assertEqual(doc["base"], self.first)
        # The late arm is invisible at base: lane-e still exists with one arm.
        self.assertNotIn("recipes/lane-e/a2.yaml", [row["path"] for row in doc["arms"]])
        lane = next(row for row in doc["lanes"] if row["lane"] == "lane-e")
        self.assertEqual(lane["arms"], 1)
        current = self.document("--now", NOW)
        self.assertNotEqual(doc["digest"], current["digest"])
        self.assertIn("recipes/lane-e/a2.yaml", [row["path"] for row in current["arms"]])


class ExplainTests(Fixture):
    def test_explain_prints_every_component_and_the_digest(self) -> None:
        out = self.run_tool("--explain", "recipes/lane-a/arm-a.yaml", "--now", NOW)
        for name in retire.WEIGHTS:
            self.assertIn(name, out)
        self.assertIn("input digest:", out)
        self.assertIn("family: Family-7B", out)
        self.assertIn("doc=2026-12-01T00:00:00Z", out)

    def test_the_reference_scan_names_the_hit_without_changing_orphan(self) -> None:
        # A doc may name a model it does not serve; only a shipped recipe keeps
        # the repo, so the scan is evidence for the deletion step, not a cap.
        tests_dir = self.root / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_fixture.py").write_text("# arm-a is a fixture\n", encoding="utf-8")
        self.commit("2026-12-11T00:00:00+00:00", "name the arm in tests")
        doc = self.document("--now", NOW)
        arm = next(row for row in doc["arms"] if row["path"] == "recipes/lane-a/arm-a.yaml")
        self.assertEqual(arm["components"]["orphan"], 0.075)
        out = self.run_tool("--explain", "recipes/lane-a/arm-a.yaml", "--now", NOW)
        self.assertIn("reference:", out)


class TemporalConfigTests(unittest.TestCase):
    def test_env_overrides_state_dir_and_fleet_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing.toml")
            cfg = retire.load_temporal_config(
                env={
                    "AUTOFACTORY_TEMPORAL_CONFIG_FILE": missing,
                    "AUTOFACTORY_TEMPORAL_STATE_DIR": str(Path(tmp) / "state"),
                    "AUTOFACTORY_TEMPORAL_FLEET_CONFIG_PATH": str(Path(tmp) / "fleet.toml"),
                }
            )
            self.assertEqual(cfg.state_dir, (Path(tmp) / "state").resolve())
            self.assertEqual(cfg.db_path, (Path(tmp) / "state" / "factory.db").resolve())
            self.assertEqual(cfg.fleet_config_path, (Path(tmp) / "fleet.toml").resolve())


class BackfillTests(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.benchmarks = Path(self._tmp.name) / "benchmarks"
        completed = self.benchmarks / "model-arms-20261201" / "arm-a"
        completed.mkdir(parents=True)
        (completed / "house.json").write_text('{"status": "completed"}', encoding="utf-8")
        (completed / "pool-preflight.txt").write_text(
            "198.51.100.31 ts=2026-12-01T00:00:00Z role=client DF=16T/23T status=pool-ready\n",
            encoding="utf-8",
        )
        failed = self.benchmarks / "boot-20261202" / "arm-b"
        failed.mkdir(parents=True)
        (failed / "boot.log").write_text("CUDA out of memory\n", encoding="utf-8")
        unknown = self.benchmarks / "boot-20261203" / "solo"
        unknown.mkdir(parents=True)
        (unknown / "serve.log").write_text("ready\n", encoding="utf-8")
        (self.benchmarks / "boot-20261204" / "zz-no-such-arm-in-the-registry").mkdir(parents=True)

    def test_dry_run_prints_the_four_counts_and_writes_nothing(self) -> None:
        out = self.run_tool("--backfill", "--dry-run", benchmarks=self.benchmarks)
        self.assertIn("dirs=4 matched=3 arms=3 unmatched=1", out)
        self.assertNotIn("receipt_history", self.tables())

    def test_tree_mapping_verdicts_dates_and_pool_figure(self) -> None:
        healthy = self.benchmarks / "model-arms-20261201" / "arm-a"
        self.assertEqual(retire._tree_date("model-arms-20261201", healthy), "2026-12-01T00:00:00Z")
        verdict, source = retire._tree_verdict(healthy)
        self.assertEqual(verdict, "healthy")
        self.assertTrue(source.endswith("house.json"))
        self.assertEqual(retire._pool_used_gb(healthy), 16384.0)
        self.assertEqual(
            retire._tree_verdict(self.benchmarks / "boot-20261202" / "arm-b")[0], "failed"
        )
        self.assertEqual(
            retire._tree_verdict(self.benchmarks / "boot-20261203" / "solo")[0], "unknown"
        )

    def test_the_real_run_refuses_the_temporal_store_gap(self) -> None:
        rc, out, err = self.run_tool_rc("--backfill", benchmarks=self.benchmarks)
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("receipt_history", err)
        self.assertNotIn("receipt_history", self.tables())


if __name__ == "__main__":
    unittest.main()
