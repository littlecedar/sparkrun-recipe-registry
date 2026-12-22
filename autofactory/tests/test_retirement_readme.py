"""Retirement paths remove the retired arm from the customer-facing root README.

Why.  The root README is the registry's index: a retired arm's row, footnote or
link left behind advertises an arm that no longer ships.  The inclusion retire
decision and the support authoring path (single card or operator retirement
batch) both move a recipe to ``attic/``; these tests pin that both remove the
retired entry and keep live entries untouched.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from autofactory.db import FactoryDB
from autofactory.models import (
    GateStatus,
    GateType,
    ItemKind,
    ItemSource,
    ItemStatus,
    Stage,
    Track,
)
from autofactory.omp_runner import OmpRunResult
from autofactory.pipeline.inclusion import apply_inclusion_decision
from autofactory.pipeline.support import run_support_stage
from autofactory.readme_index import (
    is_live_recipe_path,
    names_recipe,
    remove_recipes_from_readme,
    retired_recipe_paths,
)
from tests.test_support_pipeline import _cfg
from tests.test_workspace import _git, _init_bare_and_source, _write_fake_gh


OLD_PATH = "recipes/qwen4/old-arm.yaml"
OLD_STEM = "old-arm"


def _readme_seed() -> str:
    return (
        "# Registry\n\n"
        "## Qwen 4x\n\n"
        "| Recipe | Flags | Model |\n|:--|:--|:--|\n"
        "| live-arm | ✨ | [Model][org/live] |\n"
        "| old-arm | 🐢 | [Model][org/old] |\n\n"
        "* _`live-arm` is measured at 10 t/s._\n"
        "* _`old-arm` retired to `attic/qwen4/`._\n\n"
        "<!-- Links -->\n"
        "[org/live]: https://huggingface.co/org/live\n"
        "[org/old]: https://huggingface.co/org/old\n"
    )


class ReadmeIndexRemovalTests(unittest.TestCase):
    def test_removes_retired_row_bullet_and_orphan_link_but_keeps_live_entries(self):
        updated, removed = remove_recipes_from_readme(_readme_seed(), [OLD_PATH])
        self.assertGreater(removed, 0)
        self.assertNotIn("old-arm", updated)
        self.assertNotIn("[org/old]:", updated)
        self.assertIn("| live-arm | ✨ |", updated)
        self.assertIn("`live-arm` is measured", updated)
        self.assertIn("[org/live]:", updated)

    def test_live_sibling_with_retired_prefix_survives(self):
        text = (
            "| Recipe | Flags |\n|:--|:--|\n"
            "| arm | x |\n| arm-v2 | y |\n"
        )
        updated, _ = remove_recipes_from_readme(text, ["recipes/lane/arm.yaml"])
        self.assertNotIn("| arm |", updated)
        self.assertIn("| arm-v2 | y |", updated)
        self.assertFalse(names_recipe("| arm-v2 | y |", "recipes/lane/arm.yaml"))

    def test_names_recipe_requires_a_token_boundary(self):
        self.assertTrue(names_recipe("| old-arm | 🐢 |", OLD_PATH))
        self.assertFalse(names_recipe("| old-armed | 🐢 |", OLD_PATH))

    def test_retired_recipe_paths_exclude_live_and_non_recipe_paths(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "qwen4").mkdir(parents=True)
            (root / "recipes" / "qwen4" / "live.yaml").write_text("model: x\n")
            retired = retired_recipe_paths(
                root,
                [
                    "recipes/qwen4/live.yaml",
                    "recipes/qwen4/gone.yaml",
                    "attic/qwen4/gone.yaml",
                    "recipes/qwen4/mods/not-a-recipe.yaml",
                ],
            )
        self.assertEqual(retired, ["recipes/qwen4/gone.yaml"])
        self.assertTrue(is_live_recipe_path("recipes/qwen4/gone.yaml"))
        self.assertFalse(is_live_recipe_path("recipes/qwen4/mods/not-a-recipe.yaml"))


class InclusionRetireReadmeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()

    def tearDown(self) -> None:
        self.db.close()

    def _approve(self, item) -> None:
        gate = self.db.open_gate(
            item.id,
            GateType.SHIP_OR_RETIRE,
            "Approve retire",
            details={"recommendation": "retire"},
            actor="inclusion",
        )
        self.db.resolve_gate(
            gate.id,
            GateStatus.APPROVED,
            actor="operator",
            next_item_status=ItemStatus.RUNNING,
        )

    def test_inclusion_retire_moves_recipe_and_cleans_root_readme(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, src = _init_bare_and_source(root)
            recipe = src / OLD_PATH
            recipe.write_text("model: org/old-model\nruntime: vllm\n", encoding="utf-8")
            (src / "README.md").write_text(_readme_seed(), encoding="utf-8")
            _git(src, "add", ".")
            _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Seed arm")
            _git(src, "push")
            fake_gh = _write_fake_gh(root / "fake-gh")
            item = self.db.create_item(
                kind=ItemKind.MODEL,
                title="Retire old arm",
                target_lane="qwen4",
                recipe_path=OLD_PATH,
                stage=Stage.INCLUSION_ASSESSMENT,
                status=ItemStatus.RUNNING,
                source=ItemSource.OPERATOR,
                inclusion={
                    "target_lane": "qwen4",
                    "summary": "measured worse than the live arm",
                    "attic_reason": "retired after receipt comparison",
                },
            )
            self._approve(item)
            res = apply_inclusion_decision(
                self.db,
                self.db.get_item(item.id),
                decision="retire",
                source_repo=bare,
                workspaces_root=root / "ws",
                gh_bin=str(fake_gh),
                push_branch=True,
                open_pr=True,
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.item.stage, Stage.RETIRED)
            tree = root / "inspect"
            _git(root, "clone", "--quiet", "-b", res.item.pr_branch, str(bare), str(tree))
            readme = (tree / "README.md").read_text(encoding="utf-8")
            self.assertNotIn("old-arm", readme)
            self.assertNotIn("[org/old]:", readme)
            self.assertIn("| live-arm | ✨ |", readme)
            self.assertIn("[org/live]:", readme)
            self.assertFalse((tree / OLD_PATH).exists())
            self.assertTrue((tree / "attic" / "qwen4" / "old-arm.yaml").is_file())
            manifest = (tree / "attic" / "qwen4" / "ARMS-MANIFEST.md").read_text(encoding="utf-8")
            self.assertIn(OLD_PATH, manifest)


class SupportRetirementReadmeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = FactoryDB(":memory:")
        self.db.initialize()
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self.db.close()
        self._td.cleanup()

    def _seed_repo(self) -> tuple[Path, Path]:
        bare, src = _init_bare_and_source(self.tmp)
        recipe = src / OLD_PATH
        recipe.write_text("model: org/old-model\nruntime: vllm\n", encoding="utf-8")
        (src / "README.md").write_text(_readme_seed(), encoding="utf-8")
        _git(src, "add", ".")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Seed arm")
        _git(src, "push")
        return bare, src

    def _run_retire(self, src: Path, *, declared_readme: bool = False):
        cfg = _cfg(self.tmp)
        cfg.app.paths.repo_dir = src
        item = self.db.create_item(
            kind=ItemKind.MAINTENANCE,
            title="Retire old arm",
            track=Track.SUPPORT,
            stage=Stage.AUTHORING,
            recipe_path=OLD_PATH,
            spec={
                "retirement_batch": {
                    "batch_id": "retire-test",
                    "targets": [{"path": OLD_PATH}],
                }
            },
            source=ItemSource.OPERATOR,
        )
        item = self.db.transition_item(
            item.id, to_status=ItemStatus.RUNNING, expected_status=ItemStatus.QUEUED
        )
        paths = [OLD_PATH, "attic/qwen4/old-arm.yaml"]
        if declared_readme:
            paths.append("README.md")

        def run_stage(stage: str, **kwargs: object) -> OmpRunResult:
            workspace = Path(str(kwargs["cwd"]))
            target = workspace / "attic" / "qwen4"
            target.mkdir(parents=True, exist_ok=True)
            source = workspace / OLD_PATH
            if source.exists():
                source.rename(target / "old-arm.yaml")
            return OmpRunResult(
                ok=True,
                stage=stage,
                returncode=0,
                payload={
                    "paths": paths,
                    "summary": "Retire old arm to attic",
                    "request_boot": False,
                    "reason": "operator retirement batch",
                    "requires": [],
                },
            )

        omp = mock.Mock()
        omp.run_stage.side_effect = run_stage
        return run_support_stage(
            self.db,
            cfg,
            omp,
            item,
            repo_dir=src,
            receipts_root=self.tmp / "state" / "receipts",
            transcript_dir=self.tmp / "state" / "sessions" / "support",
        ), item

    def test_support_batch_retirement_cleans_root_readme_even_when_agent_omits_it(self):
        bare, src = self._seed_repo()
        res, item = self._run_retire(src)
        self.assertTrue(res.ok, res.error)
        updated = self.db.get_item(item.id)
        self.assertEqual((updated.stage, updated.status), (Stage.VERIFYING, ItemStatus.QUEUED))
        self.assertIn("README.md", updated.spec["support"]["artifacts"]["paths"])
        tree = self.tmp / "inspect"
        _git(self.tmp, "clone", "--quiet", "-b", f"autofactory/{item.id}", str(bare), str(tree))
        readme = (tree / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("old-arm", readme)
        self.assertNotIn("[org/old]:", readme)
        self.assertIn("| live-arm | ✨ |", readme)
        self.assertIn("[org/live]:", readme)
        self.assertFalse((tree / OLD_PATH).exists())
        self.assertTrue((tree / "attic" / "qwen4" / "old-arm.yaml").is_file())

    def test_support_retirement_is_idempotent_when_agent_already_cleaned_readme(self):
        bare, src = self._seed_repo()
        readme = (src / "README.md").read_text(encoding="utf-8")
        cleaned = "\n".join(
            line
            for line in readme.splitlines()
            if "old-arm" not in line and "[org/old]:" not in line
        ) + "\n"
        (src / "README.md").write_text(cleaned, encoding="utf-8")
        _git(src, "add", "README.md")
        _git(src, "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "Clean row")
        _git(src, "push")
        res, item = self._run_retire(src, declared_readme=True)
        self.assertTrue(res.ok, res.error)


if __name__ == "__main__":
    unittest.main()
