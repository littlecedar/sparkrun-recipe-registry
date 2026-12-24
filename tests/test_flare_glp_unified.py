"""Guards for the unified flare-glp runtime image, pin, and shared assets.

Run:
    python3 -B -m unittest tests.test_flare_glp_unified -v

Stdlib-only. The checks defend the single runtime pin introduced for all six
active flare-glp arms:
- flare-glp/pin.json is the only serving-image/upstream pin and matches the
  Dockerfile defaults and the proxy source revision digest;
- every active runtime: flare-glp recipe pins that exact image digest, mounts
  the shared staging mods in order, sets the explicit no_log_path list, and
  does not add an allow_origin default;
- the shared Dockerfile gates the plugin's v0.7.10 CLI surface (including
  --no-log-path, --allow-origin, interactive scheduling, and hidden rendezvous
  flags) and records the proxy revision label;
- the old per-lane serving Dockerfiles are gone while the *-prepare Dockerfiles
  remain, and the proxy crate lives under flare-glp/;
- tools/repin-flare-glp.py --check agrees with the tree.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PIN_PATH = REPO_ROOT / "flare-glp" / "pin.json"
DOCKERFILE = REPO_ROOT / "flare-glp" / "Dockerfile"
BUILD_SCRIPT = REPO_ROOT / "flare-glp" / "build.sh"
REPIN_TOOL = REPO_ROOT / "tools" / "repin-flare-glp.py"
PROXY_DIR = REPO_ROOT / "flare-glp" / "flare-glp-proxy"
PIN = json.loads(PIN_PATH.read_text(encoding="utf-8"))

ACTIVE_RECIPES = (
    "recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-debloat-safe.yaml",
    "recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml",
    "recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless-debloat-safe.yaml",
    "recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml",
    "recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe.yaml",
    "recipes/muse/muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml",
)
REMOVED_SERVING_FILES = (
    "recipes/ds4/Dockerfile.flare-dsv41-weightless",
    "recipes/ds4/Dockerfile.flare-dsv41-weightless.dockerignore",
    "recipes/mistral/Dockerfile.flare-mistral-weightless",
    "recipes/mistral/Dockerfile.flare-mistral-weightless.dockerignore",
    "recipes/muse/Dockerfile.flare-muse-glimmer",
    "recipes/muse/Dockerfile.flare-muse-glimmer.dockerignore",
)
PREPARE_DOCKERFILES = (
    "recipes/ds4/Dockerfile.flare-dsv41-weightless-prepare",
    "recipes/mistral/Dockerfile.flare-mistral-weightless-prepare",
    "recipes/muse/Dockerfile.flare-muse-glimmer-prepare",
)
GATE_LINES = (
    "--prestaged --help",
    "--deployment gb10-tp1 --help",
    "--tensor-parallel 1 --help",
    "--allow-origin http://localhost:3000 --help",
    "--scheduler-policy interactive --help",
    "--memory-limit greedy --help",
    "--pool-vram=1G --help",
    "--pool-ram=1G --help",
    "--rendezvous-token-file /tmp/rendezvous-token --help",
    "--expected-envelope 00 --help",
    "--flare-build-gate-unknown-flag --help",
    "--scheduler-terminal-value 1 --help",
    "--scheduler-terminal-age-price 1 --help",
    "--scheduler-checkpoint-extra-work-fraction 0.5 --help",
    "--mtp-verification-token-budget 1 --help",
    "--mtp-max-verification-token-budget 1 --help",
    "--mtp-adaptive-verification-alpha 0.5 --help",
    "--pool-vram-memory 1G --help",
    "--pool-ram-memory 1G --help",
    "--steered-alpha",
    "--no-request-log",
    "--trusted-proxies",
    "--no-log-path",
)


def _proxy_revision(source: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*")):
        rel = path.relative_to(source)
        if any(part in {"target", ".git"} for part in rel.parts) or path.is_dir():
            continue
        if path.is_symlink():
            digest.update(rel.as_posix().encode() + b"\0L" + path.readlink().as_posix().encode() + b"\0")
        elif path.is_file():
            digest.update(rel.as_posix().encode() + b"\0F")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return "sha256:" + digest.hexdigest()


def _load_repin_tool():
    spec = importlib.util.spec_from_file_location("repin_flare_glp", REPIN_TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _active_recipe_paths() -> list[str]:
    found = []
    for path in sorted((REPO_ROOT / "recipes").glob("*/*.yaml")):
        if re.search(r"(?m)^runtime:\s*\"?flare-glp\"?\s*$", path.read_text(encoding="utf-8")):
            found.append(path.relative_to(REPO_ROOT).as_posix())
    return found


class UnifiedPinTests(unittest.TestCase):
    def test_pin_schema_and_proxy_revision(self):
        self.assertEqual(
            set(PIN),
            {"image", "build_tag", "flare_repo", "flare_ref", "proxy_source", "proxy_revision"},
        )
        self.assertRegex(PIN["image"], r"^ghcr\.io/littlecedar/littlecedar-flare@sha256:[0-9a-f]{64}$")
        self.assertTrue(PIN["build_tag"].startswith("ghcr.io/littlecedar/littlecedar-flare:"))
        self.assertRegex(PIN["flare_ref"], r"^[0-9a-f]{40}$")
        self.assertEqual(PIN["flare_repo"], "https://github.com/littlecedar/hyperflare-inference")
        self.assertEqual(PIN["proxy_source"], "flare-glp/flare-glp-proxy")
        self.assertEqual(PIN["proxy_revision"], _proxy_revision(PROXY_DIR))

    def test_dockerfile_defaults_and_labels_match_pin(self):
        dockerfile = DOCKERFILE.read_text(encoding="utf-8")
        for name, key in (
            ("FLARE_REPO", "flare_repo"),
            ("FLARE_REF", "flare_ref"),
            ("PROXY_REVISION", "proxy_revision"),
        ):
            match = re.search(rf"(?m)^ARG {name}=(\S+)\s*$", dockerfile)
            self.assertIsNotNone(match, name)
            self.assertEqual(match.group(1), PIN[key])
        self.assertIn('org.littlecedar.flare.ref="${FLARE_REF}"', dockerfile)
        self.assertIn('org.littlecedar.flare.proxy.revision="${PROXY_REVISION}"', dockerfile)
        self.assertIn("cargo test --locked --release", dockerfile)

    def test_dockerfile_gates_every_plugin_rendered_flag(self):
        dockerfile = DOCKERFILE.read_text(encoding="utf-8")
        for gate in GATE_LINES:
            self.assertIn(gate, dockerfile, gate)

    def test_shared_assets_exist_and_legacy_serving_files_are_gone(self):
        for rel in REMOVED_SERVING_FILES:
            self.assertFalse((REPO_ROOT / rel).exists(), f"{rel} should be removed")
        self.assertFalse((REPO_ROOT / "recipes/ds4/flare-glp-proxy").exists())
        for rel in PREPARE_DOCKERFILES:
            path = REPO_ROOT / rel
            self.assertTrue(path.is_file(), rel)
            self.assertIn(f"ARG FLARE_REF={PIN['flare_ref']}", path.read_text(encoding="utf-8"))
        for script in (BUILD_SCRIPT, REPIN_TOOL):
            self.assertTrue(script.is_file(), str(script))
            self.assertTrue(script.stat().st_mode & 0o111, f"not executable: {script}")
        result = subprocess.run(["bash", "-n", str(BUILD_SCRIPT)], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_proxy_crate_carries_no_log_path_suppression(self):
        main = (PROXY_DIR / "src" / "main.rs").read_text(encoding="utf-8")
        proxy = (PROXY_DIR / "src" / "proxy.rs").read_text(encoding="utf-8")
        tests = (PROXY_DIR / "tests" / "proxy_parity.rs").read_text(encoding="utf-8")
        self.assertIn('long = "no-log-path"', main)
        self.assertIn('default_value = "/metrics,/health,/v1/models"', main)
        self.assertIn("request_log_suppressed", proxy)
        self.assertIn("test_request_log_no_log_path_defaults_and_custom_paths", tests)


class UnifiedRecipeTests(unittest.TestCase):
    def test_active_recipe_set_is_exactly_the_six_shared_arms(self):
        self.assertEqual(tuple(_active_recipe_paths()), ACTIVE_RECIPES)

    def test_recipes_share_pin_mods_and_explicit_no_log_path(self):
        for rel in ACTIVE_RECIPES:
            with self.subTest(recipe=rel):
                text = (REPO_ROOT / rel).read_text(encoding="utf-8")
                clean = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
                self.assertRegex(clean, r"(?m)^runtime:\s*flare-glp\s*$")
                self.assertRegex(clean, r"(?m)^executor:\s*flare-glp-docker\s*$")
                self.assertRegex(clean, rf"(?m)^container:\s*{re.escape(PIN['image'])}\s*$")
                self.assertIn('  - "mods/flare-glp-launcher"\n', clean)
                self.assertIn('  - "mods/glp-vector-stage"\n', clean)
                self.assertLess(
                    clean.index('mods/flare-glp-launcher'),
                    clean.index("mods/glp-vector-stage"),
                )
                self.assertRegex(clean, r"(?m)^  no_log_path: \[/metrics, /health, /v1/models\]\s*$")
                self.assertRegex(clean, r"(?m)^  HOME: /cache/runtime/flare/home\s*$")
                self.assertNotRegex(clean, r"(?m)^\s*allow_origin:")
                self.assertNotRegex(clean, r"(?m)^\s*request_log:\s*false\s*$")

    def test_launcher_links_passwd_home_to_persistent_home(self):
        mod = (REPO_ROOT / "mods" / "flare-glp-launcher" / "run.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('ln -s "${FLARE_ROOT}/home" "${runtime_home}"', mod)

    def test_repin_check_agrees_with_tree(self):
        tool = _load_repin_tool()
        pin = tool.load_pin(REPO_ROOT)
        self.assertEqual(tool.check_repo(REPO_ROOT, pin), [])


if __name__ == "__main__":
    unittest.main()
