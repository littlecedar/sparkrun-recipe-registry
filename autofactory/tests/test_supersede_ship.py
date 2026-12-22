"""A Discovery card may replace a live recipe: pre-production guards and the one-commit swap."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemSource,
    ItemStatus,
    Stage,
)
from autofactory.omp_runner import OmpRunner
from autofactory.pipeline.inclusion import apply_inclusion_decision, run_inclusion_assessment
from autofactory.pipeline.preprod import AssetCheckResult, run_preprod_stage
from autofactory.workspace import WorkspaceError
from tests.test_pipeline import _make_scripted_omp, _write_fake_sparkrun
from tests.test_workspace import _git, _init_bare_and_source, _write_fake_gh


SERVED = "fast-served"
OLD_PATH = "recipes/qwen4/old-arm.yaml"
NEW_PATH = "recipes/qwen4/new-arm.yaml"
REVISION = "b" * 40

OLD_RECIPE = (
    "model: org/old-model\n"
    "model_revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
    f"served_model_name: {SERVED}\n"
    "runtime: vllm\n"
    "mods:\n"
    "  - mods/only-old\n"
    "  - mods/shared-old\n"
    "build:\n"
    "  dockerfile: Dockerfile.only-old\n"
)


def _new_recipe(served: str = SERVED) -> str:
    return (
        "model: org/new-model\n"
        f"model_revision: {REVISION}\n"
        f"served_model_name: {served}\n"
        "runtime: vllm\n"
    )


def _seed(root: Path) -> tuple[Path, Path]:
    """The stock fixture plus a live old arm, its artifacts, and a shared mod."""
    bare, src = _init_bare_and_source(root)
    lane = src / "recipes" / "qwen4"
    (lane / "old-arm.yaml").write_text(OLD_RECIPE, encoding="utf-8")
    (lane / "other-arm.yaml").write_text(
        "model: org/other-model\nserved_model_name: other-served\nruntime: vllm\n"
        "mods:\n  - mods/shared-old\n",
        encoding="utf-8",
    )
    (lane / "mods" / "only-old").mkdir(parents=True)
    (lane / "mods" / "only-old" / "x.py").write_text("x = 1\n", encoding="utf-8")
    (lane / "mods" / "shared-old").mkdir(parents=True)
    (lane / "mods" / "shared-old" / "y.py").write_text("y = 1\n", encoding="utf-8")
    (lane / "Dockerfile.only-old").write_text("FROM scratch\n", encoding="utf-8")
    readme = (src / "README.md").read_text(encoding="utf-8")
    (src / "README.md").write_text(
        readme.replace(
            "| existing-arm | ✨ |",
            f"| existing-arm | ✨ |\n| `{OLD_PATH}` | Old Arm | 10 t/s |",
        ),
        encoding="utf-8",
    )
    (lane / "README.md").write_text(
        "# qwen4\n\n- `old-arm`: 10 t/s C1 decode.\n", encoding="utf-8"
    )
    _git(src, "add", ".")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Seed old arm")
    _git(src, "push")
    return bare, src


def _inspect(root: Path, bare: Path, branch: str) -> Path:
    dst = root / f"inspect-{len(list(root.iterdir()))}"
    _git(root, "clone", "--quiet", "-b", branch, str(bare), str(dst))
    return dst


class SupersedeShipTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _item(self, root: Path, *, served: str = SERVED, source=ItemSource.DISCOVERY):
        pre_ws = root / "preprod-ws"
        (pre_ws / "recipes" / "qwen4").mkdir(parents=True)
        (pre_ws / NEW_PATH).write_text(_new_recipe(served), encoding="utf-8")
        return self.db.create_item(
            kind=ItemKind.MODEL,
            title="New Fast Arm",
            model_repo="org/new-model",
            model_revision=REVISION,
            target_lane="qwen4",
            recipe_path=NEW_PATH,
            stage=Stage.INCLUSION_ASSESSMENT,
            status=ItemStatus.RUNNING,
            source=source,
            spec={
                "workspace_path": str(pre_ws),
                "supersedes": {
                    "recipe_path": OLD_PATH,
                    "served_model_name": SERVED,
                    "why": "a faster build of the same served id",
                },
            },
            inclusion={
                "target_lane": "qwen4",
                "readme_row_md": f"| `{NEW_PATH}` | New Fast Arm | 12 t/s |",
                "footnote_md": "- `new-arm`: 12 t/s C1 decode.",
                "summary": "12 t/s against the old arm's 10.",
            },
        )

    def _approve(self, item) -> None:
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Approve ship",
            details={"recommendation": "ship"},
            actor="inclusion",
        )
        self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_status=ItemStatus.RUNNING,
        )

    def _ship(self, root: Path, bare: Path, item, fake_gh: Path):
        self._approve(item)
        return apply_inclusion_decision(
            self.db,
            self.db.get_item(item.id),
            decision="ship",
            source_repo=bare,
            workspaces_root=root / "ws",
            gh_bin=str(fake_gh),
            push_branch=True,
            open_pr=True,
        )

    def test_the_ship_gate_carries_the_full_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, src = _seed(root)
            item = self._item(root)
            self.db.create_receipt(
                item_id=item.id,
                recipe_path=NEW_PATH,
                hosts=("node-31",),
                boot_verdict="healthy",
                oom_verdict="clean",
                measured=True,
                throughput={
                    "ok": True,
                    "cells": [
                        {"concurrency": 1, "samples": 2, "tg_ts_mean": 12.0, "decode_measurable": True}
                    ],
                },
                receipt_dir="/tmp/rcpt",
            )
            omp_bin = _make_scripted_omp(
                root / "omp-inc",
                {
                    "recommendation": "ship",
                    "target_lane": "qwen4",
                    "readme_row_md": f"| `{NEW_PATH}` | New Fast Arm | 12 t/s |",
                    "readme_flags": [],
                    "footnote_md": "- `new-arm`: 12 t/s C1 decode.",
                    "attic_reason": "",
                    "summary": "12 t/s against the old arm at 10.",
                },
            )
            res = run_inclusion_assessment(
                self.db,
                OmpRunner(omp_bin=str(omp_bin)),
                item,
                repo_dir=src,
                transcript_dir=root / "t",
            )
            self.assertTrue(res.ok, res.error)
            assert res.gate is not None
            self.assertEqual(
                res.gate.details["supersede"],
                {
                    "existing_recipe": OLD_PATH,
                    "served_model_name": SERVED,
                    "change": "a faster build of the same served id",
                },
            )
            self.assertIn("Supersedes", res.gate.summary)

    def test_ship_swaps_the_old_arm_in_one_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _seed(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self._item(root)
            res = self._ship(root, bare, item, fake_gh)
            self.assertTrue(res.ok)
            self.assertEqual(res.item.stage, Stage.INCLUSION_ASSESSMENT)

            tree = _inspect(root, bare, res.item.pr_branch)
            commits = _git(tree, "log", "--oneline", "origin/main..HEAD").splitlines()
            self.assertEqual(len(commits), 1, commits)
            self.assertIn("Supersedes `recipes/qwen4/old-arm.yaml` (served `fast-served`)", _git(tree, "log", "-1", "--format=%B"))
            # The new arm and the old arm's attic copy both exist; the live old file does not.
            self.assertTrue((tree / NEW_PATH).is_file())
            self.assertFalse((tree / OLD_PATH).exists())
            self.assertEqual(
                (tree / "attic" / "qwen4" / "old-arm.yaml").read_text(encoding="utf-8"),
                OLD_RECIPE,
            )
            # README row and lane footnote move with the swap.
            readme = (tree / "README.md").read_text(encoding="utf-8")
            self.assertNotIn("old-arm", readme)
            self.assertIn(f"`{NEW_PATH}`", readme)
            lane_readme = (tree / "recipes" / "qwen4" / "README.md").read_text(encoding="utf-8")
            self.assertNotIn("old-arm", lane_readme)
            self.assertIn("new-arm", lane_readme)
            # Census: only the unreferenced artifact is removed, both sides listed.
            manifest = (tree / "attic" / "qwen4" / "ARMS-MANIFEST.md").read_text(encoding="utf-8")
            self.assertIn(
                "Removed artifacts: `recipes/qwen4/mods/only-old`, "
                "`recipes/qwen4/Dockerfile.only-old`",
                manifest,
            )
            self.assertIn("Kept artifacts: `recipes/qwen4/mods/shared-old`", manifest)
            self.assertFalse((tree / "recipes" / "qwen4" / "mods" / "only-old").exists())
            self.assertFalse((tree / "recipes" / "qwen4" / "Dockerfile.only-old").exists())
            self.assertTrue((tree / "recipes" / "qwen4" / "mods" / "shared-old" / "y.py").is_file())

    def test_served_mismatch_refuses_and_pushes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _seed(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self._item(root, served="other-served")
            with self.assertRaises(WorkspaceError) as caught:
                self._ship(root, bare, item, fake_gh)
            self.assertIn("served_mismatch", str(caught.exception))
            self.assertEqual(_git(bare, "branch", "--format=%(refname:short)"), "main")
            current = self.db.get_item(item.id)
            assert current is not None
            self.assertEqual(current.spec["supersede_refused"]["reason"], "served_mismatch")
            self.assertNotIn("supersedes", current.spec)
            self.assertEqual(current.stage, Stage.INCLUSION_ASSESSMENT)

    def test_a_second_claimant_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _seed(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self._item(root)
            self.db.create_item(
                kind=ItemKind.MODEL,
                title="Other claimant",
                model_repo="org/other-model",
                recipe_path="recipes/qwen4/other-claim.yaml",
                stage=Stage.FIT_ASSESSMENT,
                status=ItemStatus.QUEUED,
                spec={
                    "supersedes": {
                        "recipe_path": OLD_PATH,
                        "served_model_name": SERVED,
                        "why": "same swap",
                    }
                },
            )
            with self.assertRaises(WorkspaceError) as caught:
                self._ship(root, bare, item, fake_gh)
            self.assertIn("already_claimed", str(caught.exception))
            self.assertEqual(_git(bare, "branch", "--format=%(refname:short)"), "main")

    def test_a_non_discovery_card_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _src = _seed(root)
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self._item(root, source=ItemSource.OPERATOR)
            with self.assertRaises(WorkspaceError) as caught:
                self._ship(root, bare, item, fake_gh)
            self.assertIn("not_discovery", str(caught.exception))
            self.assertEqual(_git(bare, "branch", "--format=%(refname:short)"), "main")

    def test_an_already_gone_old_file_ships_and_records_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _seed(root)
            (src / OLD_PATH).unlink()
            readme = (src / "README.md").read_text(encoding="utf-8")
            (src / "README.md").write_text(
                "\n".join(line for line in readme.splitlines() if "old-arm" not in line) + "\n",
                encoding="utf-8",
            )
            (src / "recipes" / "qwen4" / "README.md").write_text("# qwen4\n", encoding="utf-8")
            _git(src, "add", ".")
            _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Drop old arm")
            _git(src, "push")
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self._item(root)
            res = self._ship(root, bare, item, fake_gh)
            self.assertTrue(res.ok)
            self.assertTrue(res.item.spec["supersede"]["already_gone"])
            tree = _inspect(root, bare, res.item.pr_branch)
            self.assertTrue((tree / NEW_PATH).is_file())
            self.assertFalse((tree / "attic" / "qwen4" / "old-arm.yaml").exists())

    def test_an_already_gone_old_file_with_a_dangling_row_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _seed(root)
            (src / OLD_PATH).unlink()
            _git(src, "add", "-A")
            _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Drop old arm")
            _git(src, "push")
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self._item(root)
            with self.assertRaises(WorkspaceError) as caught:
                self._ship(root, bare, item, fake_gh)
            self.assertIn("stale_reference", str(caught.exception))
            self.assertEqual(_git(bare, "branch", "--format=%(refname:short)"), "main")


class SupersedePreprodTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _run(self, root: Path, item, served: str, recipe_path: str = NEW_PATH):
        src = root / "preprod-src"
        _git(root, "clone", "--quiet", str(root / "origin.git"), str(src))
        fake_sr = _write_fake_sparkrun(root / "fake-sr", {"issues": []})
        omp_bin = _make_scripted_omp(
            root / "omp-preprod",
            {
                "recipe_path": recipe_path,
                "mod_paths": [],
                "model_repo": "org/new-model",
                "model_revision": REVISION,
                "notes": "",
            },
            write_recipe=(recipe_path, _new_recipe(served)),
        )
        res = run_preprod_stage(
            self.db,
            OmpRunner(omp_bin=str(omp_bin)),
            item,
            source_repo=src,
            workspaces_root=root / "ws",
            transcript_dir=root / "t",
            sparkrun_bin=str(fake_sr),
            asset_checker=lambda _i: AssetCheckResult(False, False),
        )
        return res

    def _item(self, *, kind=ItemKind.MODEL, recipe_path: str = NEW_PATH):
        return self.db.create_item(
            kind=kind,
            title="New Fast Arm",
            model_repo="org/new-model",
            model_revision=REVISION,
            target_lane="qwen4",
            recipe_path=recipe_path,
            stage=Stage.PRE_PRODUCTION,
            status=ItemStatus.RUNNING,
            source=ItemSource.DISCOVERY,
            fit={"needs_download": False, "needs_container_build": False},
            spec={
                "supersedes": {
                    "recipe_path": OLD_PATH,
                    "served_model_name": SERVED,
                    "why": "a faster build",
                }
            },
        )

    def test_served_mismatch_lands_unlinked_and_spends_no_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, _src = _init_bare_and_source(root)
            item = self._item()
            res = self._run(root, item, "other-served")
            self.assertTrue(res.ok, res.detail or res.error)
            current = self.db.get_item(item.id)
            assert current is not None
            self.assertEqual(current.stage, Stage.PERFORMANCE_ASSESSMENT)
            self.assertEqual(current.retry_count, 0)
            self.assertEqual(current.spec["supersede_refused"]["reason"], "served_mismatch")
            self.assertNotIn("supersedes", current.spec)

    def test_served_match_keeps_the_link(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, _src = _init_bare_and_source(root)
            item = self._item()
            res = self._run(root, item, SERVED)
            self.assertTrue(res.ok, res.detail or res.error)
            current = self.db.get_item(item.id)
            assert current is not None
            self.assertEqual(current.spec["supersedes"]["recipe_path"], OLD_PATH)
            self.assertNotIn("supersede_refused", current.spec)

    def test_a_repin_card_cannot_supersede_another_recipe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _bare, _src = _init_bare_and_source(root)
            own = "recipes/qwen4/own-repin.yaml"
            item = self._item(kind=ItemKind.REPIN, recipe_path=own)
            res = self._run(root, item, SERVED, recipe_path=own)
            self.assertTrue(res.ok, res.detail or res.error)
            current = self.db.get_item(item.id)
            assert current is not None
            self.assertEqual(current.spec["supersede_refused"]["reason"], "foreign_recipe")
            self.assertNotIn("supersedes", current.spec)


if __name__ == "__main__":
    unittest.main()
