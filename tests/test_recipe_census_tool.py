"""Guards for the checked-in recipe census and ``tools/recipe-census.py``.

Run:
    uv run python -B -m unittest tests.test_recipe_census_tool

Stdlib only, no network: the fixtures are a temporary registry tree.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "autofactory"))

from autofactory.recipe_census import (  # noqa: E402
    CENSUS_PATH,
    build_census,
    census_text,
    live_census,
    normalize_variant,
)
from autofactory.recipe_index import recipe_facts  # noqa: E402

TOOL = REPO_ROOT / "tools" / "recipe-census.py"


def _load_tool():
    spec = importlib.util.spec_from_file_location("recipe_census_tool", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules["recipe_census_tool"] = module
    spec.loader.exec_module(module)
    return module


tool = _load_tool()


def _write(root: Path, rel: str, body: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


class RecipeFactsTests(unittest.TestCase):
    def test_quoted_pins_comments_and_metadata_block(self) -> None:
        facts = recipe_facts(
            "recipe_version: '2'\n"
            "model: 'Org/Model-32B'  # the model\n"
            "model_revision: \"addbeef\"  # pin\n"
            "runtime: sglang\n"
            "container: ghcr.io/x/y@sha256:abc\n"
            "min_nodes: 1\n"
            "max_nodes: 2\n"
            "metadata:\n"
            "  model_params: \"32B\"\n"
            "  model_dtype: nvfp4\n"
            "  kv_dtype: fp8\n"
            "  license: apache-2.0\n"
            "  eval_only: \"true\"\n"
            "  tags: nvfp4, long_context\n"
            "  base_model: Org/Base-32B\n"
            "  draft_model: Org/Draft\n"
        )
        self.assertEqual(facts["model"], "Org/Model-32B")
        self.assertEqual(facts["model_revision"], "addbeef")
        self.assertEqual(facts["runtime"], "sglang")
        self.assertEqual(facts["container"], "ghcr.io/x/y@sha256:abc")
        self.assertEqual((facts["min_nodes"], facts["max_nodes"]), (1, 2))
        self.assertEqual(facts["quant"], "nvfp4")
        self.assertEqual(facts["model_dtype"], "nvfp4")
        self.assertEqual(facts["kv_dtype"], "fp8")
        self.assertEqual(facts["license"], "apache-2.0")
        self.assertTrue(facts["eval_only"])
        self.assertEqual(facts["tags"], ["nvfp4", "long_context"])
        self.assertEqual(facts["base_model"], "Org/Base-32B")
        self.assertEqual(facts["draft_model"], "Org/Draft")

    def test_bare_eval_only_and_block_scalars(self) -> None:
        facts = recipe_facts(
            "model: Org/Plain\n"
            "metadata:\n"
            "  eval_only: yes\n"
            "  base_model: >-\n"
            "    a folded line that is not a scalar\n"
            "  license: @@@\n"
        )
        self.assertTrue(facts["eval_only"])
        self.assertEqual(facts["base_model"], "")
        # An unreadable license is never inferred.
        self.assertEqual(facts["license"], "@@@")

    def test_absent_license_is_unstated(self) -> None:
        self.assertEqual(recipe_facts("model: Org/None\n")["license"], "unstated")


class CensusSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write(self.root, "recipes/lane/shipped.yaml", "model: Org/Shipped\nmetadata:\n  license: mit\n")
        _write(self.root, "recipes/lane/viewer.yaml", "description: a model-less row\n")
        _write(self.root, "recipes/mods/patch.yaml", "model: Org/Mod\n")
        _write(self.root, "attic/lane/old.yaml", "model: Org/Old\n")
        _write(self.root, "attic/lane/arms/arm.yaml", "model: Org/Arm\n")
        _write(self.root, "attic/lane/profiles/sweep.yaml", "model: Org/Profile\n")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_selection_and_determinism(self) -> None:
        first = build_census(self.root, source_commit="abc")
        second = build_census(self.root, source_commit="abc")
        self.assertEqual(census_text(first), census_text(second))
        paths = [row["path"] for row in first["recipes"]]
        self.assertEqual(
            paths,
            ["recipes/lane/shipped.yaml", "attic/lane/arms/arm.yaml", "attic/lane/old.yaml"],
        )
        self.assertEqual(first["aggregates"]["by_status"], {"shipped": 1, "attic": 2})
        families = {row["family"]: row for row in first["families"]}
        self.assertEqual(families["shipped"]["shipped_path"], "recipes/lane/shipped.yaml")


class CensusToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        _write(self.root, "recipes/lane/a.yaml", "model: Org/A\nmetadata:\n  license: mit\n")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_write_then_check_and_drift(self) -> None:
        self.assertEqual(tool.main(["--repo", str(self.root), "--write"]), 0)
        snapshot = json.loads((self.root / CENSUS_PATH).read_text(encoding="utf-8"))
        self.assertEqual(snapshot["counts"]["recipes"], 1)
        self.assertEqual(tool.main(["--repo", str(self.root), "--check"]), 0)
        _write(self.root, "recipes/lane/b.yaml", "model: Org/B\n")
        self.assertEqual(tool.main(["--repo", str(self.root), "--check"]), 1)
        self.assertEqual(tool.main(["--repo", str(self.root), "--write"]), 0)
        self.assertEqual(tool.main(["--repo", str(self.root), "--check"]), 0)

    def test_source_commit_does_not_drift_the_check(self) -> None:
        self.assertEqual(tool.main(["--repo", str(self.root), "--write"]), 0)
        path = self.root / CENSUS_PATH
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["source_commit"] = "f" * 40
        path.write_text(census_text(payload), encoding="utf-8")
        self.assertEqual(tool.main(["--repo", str(self.root), "--check"]), 0)


class LiveCensusTests(unittest.TestCase):
    class _Item:
        def __init__(self, **kw) -> None:
            self.__dict__.update(kw)

    def test_queued_and_unlanded_rows(self) -> None:
        queued = self._Item(
            id="i1",
            title="Queued One",
            model_repo="org/one",
            spec={"quantization": "nvfp4"},
            runtime_name="vllm",
            created_at="2026-12-12T00:00:00Z",
            stage=self._Item(value="intake_new"),
            status=self._Item(value="queued"),
            recipe_path="",
        )
        unlanded = self._Item(
            id="i2",
            title="Authored Two",
            model_repo="org/two",
            spec={"quantization": "fp8"},
            runtime_name="sglang",
            created_at="2026-12-12T00:00:00Z",
            stage=self._Item(value="pre_production"),
            status=self._Item(value="running"),
            recipe_path="recipes/lane/two.yaml",
        )
        payload = live_census({"recipes": [{"path": "x"}]}, [queued, unlanded])
        self.assertEqual([row["id"] for row in payload["queued"]], ["i1"])
        self.assertEqual([row["id"] for row in payload["unlanded"]], ["i2"])
        self.assertEqual(payload["counts"], {"recipes": 1, "queued": 1, "unlanded": 1})

    def test_variant_needs_all_four_parts(self) -> None:
        self.assertEqual(
            normalize_variant("Qwen4 35B", "35b", "FP4", "vllm-distributed"),
            ("qwen4", "35b", "nvfp4", "vllm"),
        )
        self.assertIsNone(normalize_variant("Qwen4", "", "fp4", "vllm"))
        self.assertIsNone(normalize_variant("Qwen4", "35b", "", "vllm"))


if __name__ == "__main__":
    unittest.main()
