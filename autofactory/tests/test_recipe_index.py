"""Recipe identity scan and candidate matching for Discovery dedupe."""

from __future__ import annotations

import tempfile
from pathlib import Path
import unittest

from autofactory.recipe_index import (
    match_candidate,
    normalize_family,
    recipe_mod_paths,
    scan_recipe_arms,
    served_name_of,
    strip_org,
)


class RecipeIndexTests(unittest.TestCase):
    def test_strip_org_and_family_normalization(self) -> None:
        self.assertEqual(
            strip_org("DeepSeek-AI/DeepSeek-V4.1-Flash-1017"),
            "deepseek-v4.1-flash-1017",
        )
        self.assertEqual(
            normalize_family("deepseek-ai/DeepSeek-V4.1-Flash-1017"),
            "deepseek-v4.1-flash",
        )
        self.assertEqual(normalize_family("Qwen/Qwen4-35B-A3B-NVFP4"), "qwen4")
        self.assertEqual(
            normalize_family(
                "Picom pico-dgx-ds4: DeepSeek V4.1 Flash on 4x DGX Spark at 1M context"
            ),
            "pico-ds4-deepseek-v4.1-flash",
        )

    def test_scan_reads_shipped_and_archived_arms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "ds4").mkdir(parents=True)
            (root / "recipes" / "ds4" / "picom.yaml").write_text(
                "model: deepseek-ai/DeepSeek-V4.1-Flash-1017\n"
                "model_revision: " + "a" * 40 + "\n"
                "served_model_name: deepseek-v4.1-flash\n",
                encoding="utf-8",
            )
            (root / "attic" / "old").mkdir(parents=True)
            (root / "attic" / "old" / "retired.yaml").write_text(
                "model: org/retired-model\n", encoding="utf-8"
            )
            arms = scan_recipe_arms(root)
            by_path = {arm.path: arm for arm in arms}
            shipped = by_path["recipes/ds4/picom.yaml"]
            self.assertFalse(shipped.archived)
            self.assertEqual(shipped.model, "deepseek-ai/DeepSeek-V4.1-Flash-1017")
            self.assertEqual(shipped.revision, "a" * 40)
            self.assertEqual(shipped.served, "deepseek-v4.1-flash")
            self.assertEqual(shipped.family, "deepseek-v4.1-flash")
            self.assertTrue(by_path["attic/old/retired.yaml"].archived)

    def test_match_uses_repo_served_pair_and_family(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "ds4").mkdir(parents=True)
            (root / "recipes" / "ds4" / "picom.yaml").write_text(
                "model: deepseek-ai/DeepSeek-V4.1-Flash-1017\n"
                "model_revision: " + "a" * 40 + "\n"
                "served_model_name: deepseek-v4.1-flash\n",
                encoding="utf-8",
            )
            arms = scan_recipe_arms(root)
            shipped = arms[0]

            # org-stripped, case-insensitive repo
            self.assertEqual(
                match_candidate(
                    {"model_repo": "DEEPSEEK-AI/DeepSeek-V4.1-Flash-1017"}, arms
                ),
                [shipped],
            )
            # served name
            self.assertEqual(
                match_candidate({"model_repo": "someone/deepseek-v4.1-flash"}, arms),
                [shipped],
            )
            # exact repo + revision pair
            self.assertEqual(
                match_candidate(
                    {
                        "model_repo": "deepseek-ai/DeepSeek-V4.1-Flash-1017",
                        "model_revision": "a" * 40,
                    },
                    arms,
                ),
                [shipped],
            )
            # family named only in the title
            self.assertEqual(
                match_candidate(
                    {
                        "model_repo": "Picom-code/pico-dgx-ds4",
                        "title": (
                            "Picom pico-dgx-ds4: DeepSeek V4.1 Flash on 4x DGX "
                            "Spark at 1M context"
                        ),
                    },
                    arms,
                ),
                [shipped],
            )
            self.assertEqual(match_candidate({"model_repo": "org/unrelated"}, arms), [])

    def test_scan_reads_runtime_quant_and_mods(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "ds4").mkdir(parents=True)
            (root / "recipes" / "ds4" / "picom.yaml").write_text(
                "model: deepseek-ai/DeepSeek-V4.1-Flash-1017\n"
                "runtime: vllm\n"
                "mods:\n"
                "  - \"mods/launcher\"\n"
                "  - \"@pkg/mods/scoped\"\n"
                "  - \"mods/launcher\"\n"
                "defaults:\n"
                "  model_dtype: nvfp4\n"
                "  served_model_name: deepseek-v4.1-flash\n",
                encoding="utf-8",
            )
            arm = scan_recipe_arms(root)[0]
            self.assertEqual(arm.runtime, "vllm")
            self.assertEqual(arm.quant, "nvfp4")
            self.assertEqual(arm.served, "deepseek-v4.1-flash")
            self.assertEqual(recipe_mod_paths(
                (root / "recipes" / "ds4" / "picom.yaml").read_text(encoding="utf-8")
            ), ["mods/launcher"])

    def test_served_name_of_reads_the_key_or_the_arg(self) -> None:
        self.assertEqual(
            served_name_of("served_model_name: org/model-name\n"), "org/model-name"
        )
        self.assertEqual(
            served_name_of("command:\n  - --served-model-name org/other-name\n"),
            "org/other-name",
        )
        self.assertIsNone(served_name_of("model: org/model\n"))
        self.assertIsNone(served_name_of("  --served-model-name {served_model_name}\n"))

    def test_recipe_mod_paths_stops_at_the_next_top_level_key(self) -> None:
        text = (
            "mods:\n"
            "  - \"mods/a\"\n"
            "executor_config:\n"
            "  - \"mods/not-a-mod\"\n"
        )
        self.assertEqual(recipe_mod_paths(text), ["mods/a"])

    def test_match_ranks_shipped_before_archived(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "recipes" / "qwen4").mkdir(parents=True)
            (root / "recipes" / "qwen4" / "shipped.yaml").write_text(
                "model: Qwen/Qwen4-35B-A3B\n", encoding="utf-8"
            )
            (root / "attic" / "qwen4").mkdir(parents=True)
            (root / "attic" / "qwen4" / "old.yaml").write_text(
                "model: Qwen/Qwen4-35B-A3B\n", encoding="utf-8"
            )
            arms = scan_recipe_arms(root)
            matches = match_candidate({"model_repo": "Qwen/Qwen4-35B-A3B"}, arms)
            self.assertEqual(
                [arm.path for arm in matches],
                ["recipes/qwen4/shipped.yaml", "attic/qwen4/old.yaml"],
            )


if __name__ == "__main__":
    unittest.main()
