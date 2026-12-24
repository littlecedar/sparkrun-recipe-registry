"""Guards for the Mistral 5 NemoChonk Nano TP=1 Flare GLP lane.

Run:
    python3 -B -m unittest tests.test_mistral_recipes -v

Stdlib-only, like the other recipe guards: the recipes are parsed as text
because the offline test environment has no PyYAML. The checks defend the
consumer-visible contract that is easy to break while editing pins or copying
the DS4 arms:
- TP=1 solo Flare must not carry the multi-host `prestaged` flag (Flare requires
  `--rank`/`--rendezvous` with it and rejects `--rendezvous` on a single-host core);
- both recipes keep the DS4-derived host reserve and their standard/debloat-safe
  KV ceilings, while adapting concurrency to the core's captured max_active 8
  and omitting the DS4 embedding-table cache (NemoChonk has no table catalog);
- the dual-name descriptions and lane docs name both served IDs;
- the published core, GLP vector, and image are pinned and the distribution
  entries agree with the recipe env/source pins;
- the shared GLP mods remain mounted in order;
- the lane README's relative links resolve;
- the standard arm is desktop-full and the `-debloat-safe` arm is production.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from tests.test_ds4_recipes import _section, _strip_comment_lines, _unquote
from tests.test_weightless_recipes import check_weightless_recipe, lane_docs_for

REPO_ROOT = Path(__file__).resolve().parent.parent
PIN = json.loads((REPO_ROOT / "flare-glp" / "pin.json").read_text(encoding="utf-8"))
LANE = REPO_ROOT / "recipes" / "mistral"
RECIPE = LANE / "nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml"
DEBLOAT_RECIPE = LANE / "nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml"
RECIPES = {
    "standard": RECIPE,
    "debloat-safe": DEBLOAT_RECIPE,
}
README = LANE / "README.md"
ROOT_README = REPO_ROOT / "README.md"

PRIMARY = "mistralai/NemoChonk-Nano-95B-A7B-Preview"
STEERED = "mistralai/NemoChonk-Nano-95B-A7B-Preview-Weightless"
MODEL_REPO = PRIMARY
MODEL_REVISION = "734979ee6f2e51b194a223139ce58b00f7a6dde2"
PUBLISHED_CORE = "littlecedar/NemoChonk-Nano-95B-A7B-Preview-FLARE-Weightless"
GLP_REPO = "msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP"
GLP_REVISION = "d4f290d2675b34bb43628e1ca04dcb85c96e5ba3"
GLP_FILE = "nemochonk-read-rank3-v3.gguf"
GLP_SHA256 = "0eb2f33e75ccbcf72ab8db7cb96794217598edbb7c18748ceadf2e31b9e03337"
PUBLISHER_NAMESPACE = "littlecedar"
PUBLISHER_PUBLIC_KEY = "cb58b9353ad2436a743ac5482354b2585e99d0823725a84abbdf4034ce7977ce"
PUBLISHER_NAME = "Little Cedar Group"
TAGS = "mistral, reasoning, agent, vision, tools, large_context, license"
IMAGE_RE = re.compile(r"^ghcr\.io/littlecedar/littlecedar-flare@sha256:[0-9a-f]{64}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")

KV_CAPS = {
    "standard": "8388608",
    "debloat-safe": "10485760",
}


def _scalar(text: str, key: str) -> str:
    match = re.search(r"(?m)^%s:\s*(\S.*?)\s*$" % re.escape(key), text)
    return _unquote(match.group(1)) if match else ""


def _defaults(text: str) -> dict[str, str]:
    return {
        match.group(1): _unquote(match.group(2))
        for line in _section(text, "defaults")
        for match in [re.match(r"^\s+([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", line)]
        if match
    }


def _metadata_tags(text: str) -> str:
    match = re.search(r"(?m)^\s+tags:\s*(\S.*?)\s*$", _strip_comment_lines(text))
    return _unquote(match.group(1)) if match else ""


def _mods(text: str) -> list[str]:
    block = _section(text, "mods")
    return [
        _unquote(match.group(1))
        for line in block
        for match in [re.match(r"^\s*-\s*(.+?)\s*$", line)]
        if match
    ]


def _source_fields(text: str) -> dict[str, str]:
    block = _section(text, "flare_glp")
    out = {}
    in_source = False
    for line in block:
        if re.match(r"^\s*source:\s*$", line):
            in_source = True
            continue
        if in_source:
            match = re.match(r"^\s+([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", line)
            if match:
                out[match.group(1)] = _unquote(match.group(2))
    return out


def _distribution_models(text: str) -> list[tuple[str, str]]:
    block = "\n".join(_section(text, "distribution_config"))
    return [
        (name, revision)
        for name, revision in re.findall(
            r"(?m)^\s*-\s*name:\s*(\S+)\s*\n\s*revision:\s*([0-9a-f]{40})\s*$", block
        )
    ]


def _description(text: str) -> str:
    lines = _section(text, "description")
    return " ".join(line.strip().lstrip(">-").strip() for line in lines if line.strip())


def _package_path(text: str) -> str:
    match = re.search(r"(?m)^\s+package_path:\s*(\S+)\s*$", _strip_comment_lines(text))
    return _unquote(match.group(1)) if match else ""


def check_recipe_contract(
    text: str,
    *,
    image_re: re.Pattern[str] = IMAGE_RE,
    variant: str = "standard",
    recipe_path: Path = RECIPE,
) -> list[str]:
    clean = _strip_comment_lines(text)
    issues: list[str] = []
    if variant not in KV_CAPS:
        issues.append(f"unknown recipe variant {variant!r}")
        return issues
    if _scalar(clean, "runtime") != "flare-glp":
        issues.append("runtime must be flare-glp")
    if _scalar(clean, "executor") != "flare-glp-docker":
        issues.append("executor must be flare-glp-docker")
    if _scalar(clean, "min_nodes") != "1" or _scalar(clean, "max_nodes") != "1":
        issues.append("TP=1 arm must declare min_nodes: 1 and max_nodes: 1")
    if _scalar(clean, "model") != MODEL_REPO:
        issues.append(f"model must be {MODEL_REPO}")
    if _scalar(clean, "model_revision") != MODEL_REVISION:
        issues.append(f"model_revision must be {MODEL_REVISION}")
    container = _scalar(clean, "container")
    if not image_re.match(container):
        issues.append("container must be a digest-pinned ghcr.io/littlecedar/littlecedar-flare image")
    elif PIN.get("image") and image_re is IMAGE_RE and container != PIN["image"]:
        issues.append("container must match the shared flare-glp/pin.json image digest")
    if re.search(r"(?m)^\s+prestaged:\s*true\s*$", clean):
        issues.append("TP=1 solo recipe must not set prestaged: true")
    if _package_path(clean):
        issues.append("published-source recipe must not carry a local package_path")
    if re.search(r"(?m)^\s+roce_(?:switch_only|ring|chain):\s*true\s*$", clean):
        issues.append("TP=1 recipe must not enable multi-host RoCE options")
    if _mods(clean) != ["mods/flare-glp-launcher", "mods/glp-vector-stage"]:
        issues.append("mods must be the shared flare-glp-launcher then glp-vector-stage")
    for mod in ("flare-glp-launcher", "glp-vector-stage"):
        run = REPO_ROOT / "mods" / mod / "run.sh"
        if not run.is_file():
            issues.append(f"missing shared mod {mod}")
    source = _source_fields(clean)
    if source.get("repository") != PUBLISHED_CORE:
        issues.append(f"flare_glp.source.repository must be {PUBLISHED_CORE}")
    if not SHA40_RE.match(source.get("revision", "")):
        issues.append("flare_glp.source.revision must be a 40-hex commit")
    if source.get("publisher_namespace") != PUBLISHER_NAMESPACE:
        issues.append("publisher_namespace must be littlecedar")
    if source.get("publisher_public_key") != PUBLISHER_PUBLIC_KEY:
        issues.append("publisher_public_key must match the Little Cedar key")
    if source.get("publisher_name") != PUBLISHER_NAME:
        issues.append("publisher_name must be Little Cedar Group")
    expected_models = [
        (PUBLISHED_CORE, source.get("revision", "")),
        (GLP_REPO, GLP_REVISION),
    ]
    if _distribution_models(clean) != expected_models:
        issues.append("distribution_config must list the published core then the GLP vector with matching revisions")
    if _metadata_tags(clean) != TAGS:
        issues.append(f"metadata.tags must be {TAGS}")
    env = {
        match.group(1): _unquote(match.group(2))
        for line in _section(clean, "env")
        for match in [re.match(r"^\s+([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", line)]
        if match
    }
    for key, value in (
        ("GLP_REPO", GLP_REPO),
        ("GLP_REVISION", GLP_REVISION),
        ("GLP_FILE", GLP_FILE),
        ("GLP_SHA256", GLP_SHA256),
    ):
        if env.get(key) != value:
            issues.append(f"env.{key} must be {value}")
    defaults = _defaults(clean)
    expected_defaults = {
        "tensor_parallel": "1",
        "max_model_len": "1048576",
        "max_num_seqs": "8",
        "memory_limit": "-12GiB",
        "kv_cache_limit": KV_CAPS[variant],
        "served_model_name": PRIMARY,
        "steered_model_name": STEERED,
        "steered_alpha": "1.0",
        "steering_param": "steering_scale",
        "allow_alpha_override": "true",
        "offline": "true",
        "no_advertise": "true",
        "no_log_path": "[/metrics, /health, /v1/models]",
        "scheduler_policy": "balanced",
        "mtp_draft_tokens": "3",
        "no_mtp_adaptive_verification": "false",
        "prefix_cache_memory": "0G",
        "request_log": "true",
    }
    for key, value in expected_defaults.items():
        if defaults.get(key) != value:
            issues.append(f"defaults.{key} must be {value}")
    if any(key.startswith("embedding_table_") for key in defaults):
        issues.append("NemoChonk has no embedding table catalog; DS4 embedding_table_* keys must be omitted")
    description = _description(clean)
    for name in (PRIMARY, STEERED):
        if name not in description:
            issues.append(f"description must name {name}")
    if variant == "standard":
        if "desktop-full" not in description:
            issues.append("standard description must mark the desktop-full host arm")
        if "production" not in description:
            issues.append("standard description must identify the debloat-safe production sibling")
    else:
        if "Debloat-safe production arm" not in description:
            issues.append("debloat-safe description must mark the production arm")
        if "debloated host" not in description:
            issues.append("debloat-safe description must state the debloated-host assumption")
    issues.extend(check_weightless_recipe(recipe_path, text, lane_docs_for(recipe_path)))
    return issues


class MistralRecipeContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.texts = {name: path.read_text(encoding="utf-8") for name, path in RECIPES.items()}

    def test_recipe_contracts_pass(self):
        for variant, path in RECIPES.items():
            with self.subTest(variant=variant):
                self.assertEqual(
                    check_recipe_contract(self.texts[variant], variant=variant, recipe_path=path),
                    [],
                )

    def test_recipes_are_not_local_trials(self):
        for variant, path in RECIPES.items():
            with self.subTest(variant=variant):
                text = self.texts[variant]
                clean = _strip_comment_lines(text)
                self.assertNotIn("LOCAL TRIAL", text)
                self.assertNotIn("littlecedar-flare:mistral5", clean)
                self.assertTrue(_scalar(clean, "container").startswith("ghcr.io/littlecedar/littlecedar-flare@sha256:"))

    def test_debloat_safe_is_the_documented_production_sibling(self):
        readme = README.read_text(encoding="utf-8")
        self.assertIn("**Production serve recipe**", readme)
        self.assertIn(DEBLOAT_RECIPE.name, readme)
        self.assertIn("desktop-full host arm", self.texts["standard"])
        self.assertIn("Debloat-safe production arm", self.texts["debloat-safe"])

    def test_lane_docs_and_root_index_resolve(self):
        readme = README.read_text(encoding="utf-8")
        for name in (PRIMARY, STEERED):
            self.assertIn(name, readme)
        for path in RECIPES.values():
            self.assertIn(path.name, readme)
        self.assertIn("../ds4/FLARE-GLP-PLUGIN-INSTALL.md", readme)
        for target in re.findall(r"\]\(([^)\s]+)\)", readme):
            if target.startswith(("http://", "https://", "#")):
                continue
            path = target.split("#", 1)[0]
            self.assertTrue((README.parent / path).exists(), f"broken lane link: {target}")
        root = ROOT_README.read_text(encoding="utf-8")
        self.assertIn("[`recipes/mistral/README.md`](recipes/mistral/README.md)", root)
        for path in RECIPES.values():
            self.assertIn(f"| {path.stem} |", root)
        self.assertIn(f"[Model][{PRIMARY}]", root)
        self.assertIn(f"[{PRIMARY}]: https://huggingface.co/{PRIMARY}", root)

    def test_required_scripts_are_executable(self):
        for name in (
            "build-flare-mistral-weightless-images.sh",
            "export-flare-mistral-weightless-core.sh",
            "publish-flare-mistral-weightless-hf.sh",
            "verify-flare-mistral-weightless.sh",
        ):
            path = LANE / name
            self.assertTrue(path.is_file(), f"missing {name}")
            self.assertTrue(path.stat().st_mode & 0o111, f"not executable: {name}")


class MistralRecipeNegativeControls(unittest.TestCase):
    BASE = RECIPE.read_text(encoding="utf-8") if RECIPE.is_file() else ""
    DEBLOAT_BASE = DEBLOAT_RECIPE.read_text(encoding="utf-8") if DEBLOAT_RECIPE.is_file() else ""

    def test_guard_fires_on_missing_steered_name(self):
        mutated = self.BASE.replace(f"  steered_model_name: {STEERED}\n", "")
        self.assertTrue(any("steered" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_prestaged_tp1_flag(self):
        mutated = self.BASE.replace("  offline: true\n", "  offline: true\n  prestaged: true\n")
        self.assertTrue(any("prestaged" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_unpinned_image(self):
        mutated = re.sub(r"(?m)^container: .*$", "container: littlecedar-flare:mistral5-weightless-tag", self.BASE)
        self.assertTrue(any("container" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_wrong_shared_image_digest(self):
        mutated = re.sub(
            r"(?m)^container: .*$",
            "container: ghcr.io/littlecedar/littlecedar-flare@sha256:" + "0" * 64,
            self.BASE,
        )
        self.assertTrue(any("pin.json" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_missing_or_wrong_no_log_path(self):
        mutated = self.BASE.replace("  no_log_path: [/metrics, /health, /v1/models]\n", "")
        self.assertTrue(any("no_log_path" in issue for issue in check_recipe_contract(mutated)))
        mutated = self.BASE.replace(
            "  no_log_path: [/metrics, /health, /v1/models]\n",
            "  no_log_path: [/metrics, /health]\n",
        )
        self.assertTrue(any("no_log_path" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_missing_neutral_performance_default(self):
        mutated = self.BASE.replace("  scheduler_policy: balanced\n", "")
        self.assertTrue(
            any("scheduler_policy" in issue for issue in check_recipe_contract(mutated))
        )

    def test_guard_fires_on_wrong_memory_default(self):
        mutated = self.BASE.replace('  memory_limit: "-12GiB"\n', "")
        self.assertTrue(any("memory_limit" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_invented_embedding_cache(self):
        mutated = self.BASE.replace(
            "  max_num_seqs: 8\n",
            "  embedding_table_cache_size: 16GiB\n  max_num_seqs: 8\n",
        )
        self.assertTrue(any("embedding" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_concurrency_above_core_max_active(self):
        mutated = self.BASE.replace("  max_num_seqs: 8\n", "  max_num_seqs: 16\n")
        self.assertTrue(any("max_num_seqs" in issue for issue in check_recipe_contract(mutated)))

    def test_guard_fires_on_unmounted_vector_mod(self):
        mutated = self.BASE.replace('  - "mods/glp-vector-stage"\n', "")
        self.assertTrue(any("mods" in issue for issue in check_recipe_contract(mutated)))

    def test_debloat_guard_fires_on_standard_kv_cap(self):
        mutated = self.DEBLOAT_BASE.replace("  kv_cache_limit: 10485760\n", "  kv_cache_limit: 8388608\n")
        self.assertTrue(
            any(
                "kv_cache_limit" in issue
                for issue in check_recipe_contract(mutated, variant="debloat-safe", recipe_path=DEBLOAT_RECIPE)
            )
        )

    def test_debloat_guard_fires_without_production_marker(self):
        mutated = self.DEBLOAT_BASE.replace("Debloat-safe production arm:", "Debloat-safe staging arm:")
        self.assertTrue(
            any(
                "production" in issue
                for issue in check_recipe_contract(mutated, variant="debloat-safe", recipe_path=DEBLOAT_RECIPE)
            )
        )


if __name__ == "__main__":
    unittest.main()
