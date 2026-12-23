"""Guards for the Muse-Glimmer 1.5 30B NVFP4 TP=1 Flare GLP lane scripts.

Run:
    python3 -B -m unittest tests.test_muse_recipes -v

Stdlib-only, like the other lane guards. The checks keep the lane's build and
verify scripts aligned with the Muse Dockerfiles, recipes, and README without
booting hardware:
- the required scripts exist, carry the lane SPDX header, and are executable;
- the build script's default refs match the Dockerfile build args and its
  dry-run commands use the shared ``recipes/ds4`` context and Muse images;
- the local ``--recipes-dir`` gate rejects a checkout missing the Muse GLP v3
  post-layer hook or steering helpers;
- the verify script defaults match the Muse recipes' served names, steering
  parameter, and steered alpha, and its embedded Python compiles;
- the lane README links both scripts.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PIN = json.loads((REPO_ROOT / "flare-glp" / "pin.json").read_text(encoding="utf-8"))
SHARED_DOCKERFILE = REPO_ROOT / "flare-glp" / "Dockerfile"
LANE = REPO_ROOT / "recipes" / "muse"
README = LANE / "README.md"
BUILD = LANE / "build-flare-muse-glimmer-images.sh"
VERIFY = LANE / "verify-flare-muse-glimmer.sh"
PREPARE_DOCKERFILE = LANE / "Dockerfile.flare-muse-glimmer-prepare"
RECIPE_STANDARD = LANE / "muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless.yaml"
RECIPE_DEBLOAT = LANE / "muse-glimmer-1.5-30b-nvfp4-tp1-flare-weightless-debloat-safe.yaml"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(args[0]), *args[1:]],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _recipe_defaults(text: str) -> dict[str, str]:
    block = text.split("\ndefaults:\n", 1)[1]
    return {
        match.group(1): match.group(2).strip("\"'")
        for line in block.splitlines()
        for match in [re.match(r"^\s+([A-Za-z_][A-Za-z0-9_]*):\s*(.*?)\s*$", line)]
        if match
    }


def _dockerfile_arg(path: Path, name: str) -> str:
    match = re.search(rf"(?m)^ARG {re.escape(name)}=(\S+)\s*$", path.read_text(encoding="utf-8"))
    if match is None:
        raise AssertionError(f"{path.name} has no ARG {name}")
    return match.group(1)


def _write_fake_recipes(
    root: Path,
    *,
    hook: str = 'GLP_HOOK_POINT = "residual_stream_post_layer"',
    steer: str = "def steer_residual():",
    component: str = "def project_subspace_steering():",
) -> None:
    (root / "pyproject.toml").write_text("[project]\nname = 'fake'\n", encoding="utf-8")
    steering = root / "hyperflare_recipes" / "recipes" / "muse_glimmer" / "steering.py"
    steering.parent.mkdir(parents=True)
    steering.write_text(
        f"{hook}\n\ndef read_glp_gguf():\n    pass\n\n{steer}\n", encoding="utf-8"
    )
    components = root / "hyperflare_recipes" / "components" / "steering.py"
    components.parent.mkdir(parents=True)
    components.write_text(f"{component}\n", encoding="utf-8")


class MuseScripts(unittest.TestCase):
    def test_required_scripts_exist_and_are_executable(self):
        for path in (BUILD, VERIFY):
            self.assertTrue(path.is_file(), f"missing {path.name}")
            self.assertTrue(path.stat().st_mode & 0o111, f"not executable: {path.name}")

    def test_scripts_carry_spdx_and_strict_bash_headers(self):
        for path in (BUILD, VERIFY):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("#!/usr/bin/env bash\n"), path.name)
            self.assertIn("SPDX-License-Identifier: AGPL-3.0-or-later", text, path.name)
            self.assertIn("\nset -euo pipefail\n", text, path.name)

    def test_readme_links_build_and_verify_scripts(self):
        readme = README.read_text(encoding="utf-8")
        for path in (BUILD, VERIFY):
            self.assertIn(f"[`{path.name}`]({path.name})", readme)

    def test_build_help_lists_expected_options(self):
        result = _run(str(BUILD), "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in (
            "build-flare-muse-glimmer-images.sh",
            "--only",
            "--prepare-image",
            "--recipes-dir",
            "--push",
            "--distribute-hosts",
            "--dry-run",
        ):
            self.assertIn(expected, result.stdout)
        self.assertNotIn("--serve-image", result.stdout)

    def test_build_dry_run_uses_shared_serving_build_and_muse_prepare(self):
        serve = _run(str(BUILD), "--dry-run", "--only", "serve")
        self.assertEqual(serve.returncode, 0, serve.stderr)
        serve_output = serve.stdout + serve.stderr
        self.assertIn(str(SHARED_DOCKERFILE), serve_output)
        self.assertIn(PIN["build_tag"], serve_output)
        self.assertIn(f"FLARE_REF={PIN['flare_ref']}", serve_output)
        self.assertIn(f"PROXY_REVISION={PIN['proxy_revision']}", serve_output)
        self.assertIn(str(REPO_ROOT / "flare-glp"), serve_output)

        prepare = _run(str(BUILD), "--dry-run", "--only", "prepare")
        self.assertEqual(prepare.returncode, 0, prepare.stderr)
        prepare_output = prepare.stdout + prepare.stderr
        self.assertIn(str(PREPARE_DOCKERFILE), prepare_output)
        self.assertIn("littlecedar-flare-prepare:muse-glimmer-v0.7.9", prepare_output)
        self.assertIn(
            f"FLARE_REF={_dockerfile_arg(PREPARE_DOCKERFILE, 'FLARE_REF')}", prepare_output
        )
        self.assertEqual(_dockerfile_arg(PREPARE_DOCKERFILE, "FLARE_REF"), PIN["flare_ref"])
        self.assertIn(
            f"RECIPES_REF={_dockerfile_arg(PREPARE_DOCKERFILE, 'RECIPES_REF')}", prepare_output
        )

    def test_build_local_recipes_gate_accepts_muse_and_rejects_missing_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good"
            good.mkdir()
            _write_fake_recipes(good)
            result = _run(
                str(BUILD), "--dry-run", "--only", "prepare", "--recipes-dir", str(good)
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("recipes_local=", result.stdout + result.stderr)
            self.assertIn("filtered-temp-copy-of", result.stdout + result.stderr)

            bad = Path(tmp) / "bad"
            bad.mkdir()
            _write_fake_recipes(bad, steer="")
            rejected = _run(
                str(BUILD), "--dry-run", "--only", "prepare", "--recipes-dir", str(bad)
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("steer_residual", rejected.stderr)

    def test_verify_defaults_match_muse_recipes(self):
        defaults = _recipe_defaults(RECIPE_STANDARD.read_text(encoding="utf-8"))
        debloat = _recipe_defaults(RECIPE_DEBLOAT.read_text(encoding="utf-8"))
        for key in ("served_model_name", "steered_model_name", "steering_param", "steered_alpha"):
            self.assertEqual(defaults[key], debloat[key], key)
        verify = VERIFY.read_text(encoding="utf-8")
        self.assertIn(f'PRIMARY_MODEL="{defaults["served_model_name"]}"', verify)
        self.assertIn(f'STEERED_MODEL="{defaults["steered_model_name"]}"', verify)
        self.assertIn(f'PARAM_NAME="{defaults["steering_param"]}"', verify)
        self.assertIn(f'EXPECTED_ALPHA="{defaults["steered_alpha"]}"', verify)

    def test_verify_help_and_embedded_python_are_valid(self):
        result = _run(str(VERIFY), "--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for expected in (
            "verify-flare-muse-glimmer.sh",
            "Muse-Glimmer-1.5-30B-NVFP4",
            "Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless",
            "steering_scale",
            "--skip-ws",
        ):
            self.assertIn(expected, result.stdout)

        verify = VERIFY.read_text(encoding="utf-8")
        marker = "<<'PY'\n"
        start = verify.index(marker) + len(marker)
        end = verify.index("\nPY", start)
        compile(verify[start:end], str(VERIFY), "exec")


if __name__ == "__main__":
    unittest.main()
