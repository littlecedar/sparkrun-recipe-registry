# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guards for `recipes/qwen4/mods/stage-qwen38-ple-local` and its two recipes.

The mod removes BeeGFS from the TP=1 b12x PLE disk-table read path by copying
only the 16 PLE table shards into the node-local sparkrun runtime cache and
serving a symlink farm over the read-only HF snapshot. A regression that fell
back to BeeGFS, dropped a shard, copied into the wrong tree, or wrote through
a symlink would look like a clean boot until the ladder stalled again, so every
claim below is asserted against a tiny temp fixture or the real shell text.

Stdlib-only; negative controls mutate recipe text in memory or run the shell
guards against stubbed `stat`, and never touch /cache/runtime or the cluster.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
LANE = REPO_ROOT / "recipes" / "qwen4"
MOD_DIR = LANE / "mods" / "stage-qwen38-ple-local"
RUN_SH = MOD_DIR / "run.sh"
BUILD_TREE = MOD_DIR / "build_tree.py"
README = MOD_DIR / "README.md"
RECIPES = (
    LANE / "qwen3.8-flash-next-nvfp4-solo-vllm-b12x.yaml",
    LANE / "zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml",
)
MOD_REF = "mods/stage-qwen38-ple-local"
SERVED_DIR = "/cache/runtime/qwen38-ple-local"
SERVED_NAME = "local-inference-lab/Qwen3.8-Flash-Next-NVFP4"
PLE_PREFIX = "model.language_model.layers.1.ple.ple_embedding.ngram_embedding.shard_"
TREE_NAME = "qwen38-ple-local"
STAMP_NAME = "qwen38-ple-local.json"

_COMMENT_LINE = re.compile(r"(?m)^\s*#.*$")


def strip_comments(text: str) -> str:
    return _COMMENT_LINE.sub("", text)


def load_build_tree():
    spec = importlib.util.spec_from_file_location("qwen38_build_tree", BUILD_TREE)
    assert spec and spec.loader, "build_tree.py is not importable"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def top_level(text: str, key: str) -> str | None:
    match = re.search(r"(?m)^%s: *(.*)$" % re.escape(key), text)
    return match.group(1).strip() if match else None


def mods_list(text: str) -> list[str]:
    match = re.search(r"(?m)^mods:\n((?:  - .*\n|\n)*)", text)
    if not match:
        return []
    return re.findall(r'^  - "?([^"\n]+)"?$', match.group(1), re.M)


def defaults_keys(text: str) -> dict[str, str]:
    match = re.search(r"(?m)^defaults:\n((?:  .*\n|\n)*)", text)
    if not match:
        return {}
    return dict(re.findall(r"^  ([a-z0-9_]+): *(.*)$", match.group(1), re.M))


def env_keys(text: str) -> dict[str, str]:
    match = re.search(r"(?m)^env:\n((?:  .*\n|\n)*)", text)
    if not match:
        return {}
    return dict(re.findall(r"^  ([A-Z0-9_]+): *(.*)$", match.group(1), re.M))


def command_block(text: str) -> str:
    match = re.search(r"(?m)^command: *>(?:\n(.*?))?(?=^[a-z0-9_]+:|\Z)", text, re.S)
    return (match.group(1) or "") if match else ""


def normalized_command(text: str) -> str:
    return " ".join(command_block(text).split())


def recipe_violations(text: str) -> list[str]:
    """Every invariant the two TP=1 b12x recipes must satisfy."""
    clean = strip_comments(text)
    bad: list[str] = []
    if MOD_REF not in mods_list(clean):
        bad.append(f"missing mod {MOD_REF}")
    if top_level(clean, "runtime_cache") != "true":
        bad.append("runtime_cache is not true")
    defaults = defaults_keys(clean)
    if defaults.get("served_model_dir") != SERVED_DIR:
        bad.append(f"served_model_dir={defaults.get('served_model_dir')!r}")
    if defaults.get("served_model_name") != SERVED_NAME:
        bad.append(f"served_model_name={defaults.get('served_model_name')!r}")
    for key, value in (
        ("gpu_memory_utilization", "0.8"),
        ("max_model_len", "262144"),
        ("max_num_seqs", "8"),
        ("tensor_parallel", "1"),
        ("pipeline_parallel", "1"),
        ("kv_cache_dtype", "fp8"),
        ("block_size", "16"),
    ):
        if defaults.get(key) != value:
            bad.append(f"defaults.{key}={defaults.get(key)!r}, expected {value!r}")
    env = env_keys(clean)
    if env.get("VLLM_PLE_TABLE_MEMORY", "").strip("\"'") != "disk":
        bad.append(f"VLLM_PLE_TABLE_MEMORY={env.get('VLLM_PLE_TABLE_MEMORY')!r}")
    for key in (
        "SAFETENSORS_FAST_GPU",
        "VLLM_WORKER_MULTIPROC_METHOD",
        "VLLM_SSM_CONV_STATE_LAYOUT",
        "VLLM_USE_AOT_COMPILE",
        "VLLM_USE_MEGA_AOT_ARTIFACT",
        "VLLM_USE_V2_MODEL_RUNNER",
        "B12X_POLICY_MODE",
        "VLLM_MXFP8_LM_HEAD",
        "VLLM_B12X_MOE_FP4_LAYER_MAX_INPUT_SCALE",
    ):
        if key not in env:
            bad.append(f"missing env {key}")
    command = normalized_command(clean)
    if not command.startswith("vllm serve {served_model_dir} "):
        bad.append("command does not start with `vllm serve {served_model_dir}`")
    if "--served-model-name {served_model_name}" not in command:
        bad.append("command lacks --served-model-name {served_model_name}")
    if "--revision {model_revision}" not in command:
        bad.append("command lacks --revision {model_revision}")
    if "vllm serve {model}" in command:
        bad.append("command still serves {model} (the BeeGFS snapshot)")
    for flag in (
        "--host {host}",
        "--port {port}",
        "--tensor-parallel-size {tensor_parallel}",
        "--pipeline-parallel-size {pipeline_parallel}",
        "--mamba-cache-mode align",
        "--enable-prefix-caching",
        "--enable-chunked-prefill",
        "--dtype bfloat16",
        "--kv-cache-dtype {kv_cache_dtype}",
        "--quantization modelopt_mixed",
        "--block-size {block_size}",
        "--load-format b12x",
        "--max-model-len {max_model_len}",
        "--max-num-seqs {max_num_seqs}",
        "--max-num-batched-tokens {max_num_batched_tokens}",
        "--gdn-decode-kernel b12x",
        "--linear-backend b12x",
        "--moe-backend b12x",
        "--no-enable-flashinfer-autotune",
        "--mm-encoder-tp-mode data",
        "--reasoning-parser qwen3",
        "--tool-call-parser qwen3_xml",
        "--enable-auto-tool-choice",
        "--gpu-memory-utilization {gpu_memory_utilization}",
        "--enable-force-include-usage",
        "--enable-prompt-tokens-details",
        "--enable-per-request-metrics",
    ):
        if flag not in command:
            bad.append(f"command lacks {flag}")
    pin = top_level(clean, "model_revision")
    if not pin or not re.fullmatch(r"[0-9a-f]{40}", pin):
        bad.append(f"model_revision pin is not a 40-char SHA: {pin!r}")
    if top_level(clean, "model") != SERVED_NAME:
        bad.append("model id does not match served_model_name")
    return bad


def shell_function(name: str) -> str:
    source = RUN_SH.read_text(encoding="utf-8")
    match = re.search(
        r"(?ms)^%s\(\) \{\n.*?^\}\n" % re.escape(name), source
    )
    if not match:
        raise AssertionError(f"shell function {name} not found in run.sh")
    return match.group(0)


def make_snapshot(
    root: Path,
    *,
    parts: int = 128,
    table_files: int = 16,
    revision: str = "testrev",
    top_level_parts: int | None = None,
    snapshot_dir: Path | None = None,
) -> tuple[Path, list[str], dict[str, str]]:
    if parts % table_files:
        raise AssertionError("parts must divide by table_files in this fixture")
    snap = snapshot_dir if snapshot_dir is not None else root / "snapshot"
    snap.mkdir(parents=True, exist_ok=True)
    per_file = parts // table_files
    weight_map: dict[str, str] = {}
    names: list[str] = []
    for file_index in range(table_files):
        name = f"model-{file_index:05d}-of-{table_files:05d}.safetensors"
        names.append(name)
        for shard in range(file_index * per_file, (file_index + 1) * per_file):
            weight_map[f"{PLE_PREFIX}{shard}.weight"] = name
            weight_map[f"{PLE_PREFIX}{shard}.weight_scale"] = name
        (snap / name).write_bytes(bytes([file_index + 1]) * (64 + file_index))
    (snap / "model-dense.safetensors").write_bytes(b"D" * 17)
    weight_map["model.language_model.layers.0.mlp.weight"] = "model-dense.safetensors"
    config = {"text_config": {"split_ngram_parts": parts, "ple_embedding_dtype": "nvfp4"}}
    if top_level_parts is not None:
        config["split_ngram_parts"] = top_level_parts
    (snap / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    (snap / "tokenizer.json").write_text("{}\n", encoding="utf-8")
    (snap / "nested").mkdir()
    (snap / "nested" / "notes.txt").write_text("nested\n", encoding="utf-8")
    index = {"metadata": {"total_size": 1}, "weight_map": weight_map}
    (snap / "model.safetensors.index.json").write_text(
        json.dumps(index, indent=2), encoding="utf-8"
    )
    return snap, names, weight_map


def run_build(
    snap: Path,
    out: Path,
    stamp_dir: Path,
    *,
    revision: str = "testrev",
    mod_version: str = "1",
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(BUILD_TREE),
            "build",
            "--snapshot",
            str(snap),
            "--revision",
            revision,
            "--mod-version",
            mod_version,
            "--out",
            str(out),
            "--stamp-dir",
            str(stamp_dir),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def run_plan(
    snap: Path, *, revision: str = "testrev", mod_version: str = "1"
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(BUILD_TREE),
            "plan",
            "--snapshot",
            str(snap),
            "--revision",
            revision,
            "--mod-version",
            mod_version,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )


def tree_entries(root: Path) -> list[Path]:
    entries: list[Path] = []

    def walk(directory: Path) -> None:
        for entry in sorted(os.scandir(directory), key=lambda item: item.name):
            path = Path(entry.path)
            entries.append(path)
            if entry.is_dir(follow_symlinks=False):
                walk(path)

    walk(root)
    return entries


class RecipeGuards(unittest.TestCase):
    def test_both_recipes_mount_the_mod_and_serve_the_local_tree(self) -> None:
        for recipe in RECIPES:
            with self.subTest(recipe=recipe.name):
                self.assertEqual(
                    [], recipe_violations(recipe.read_text(encoding="utf-8"))
                )

    def test_both_recipes_carry_the_same_defaults_env_command_and_mods(self) -> None:
        texts = [recipe.read_text(encoding="utf-8") for recipe in RECIPES]
        for extractor in (defaults_keys, env_keys, mods_list, normalized_command):
            with self.subTest(extractor=extractor.__name__):
                values = [extractor(strip_comments(text)) for text in texts]
                self.assertEqual(values[0], values[1])

    def test_mod_path_resolves_adjacent_to_the_recipe(self) -> None:
        for recipe in RECIPES:
            self.assertTrue((recipe.parent / MOD_REF).resolve().is_dir(), recipe.name)


class NegativeControls(unittest.TestCase):
    """Every recipe invariant must fire on its mutation, in memory only."""

    def setUp(self) -> None:
        self.raw = RECIPES[0].read_text(encoding="utf-8")
        self.assertEqual([], recipe_violations(self.raw))

    def _broken(self, old: str, new: str) -> list[str]:
        mutated = self.raw.replace(old, new, 1)
        self.assertNotEqual(mutated, self.raw, f"control did not mutate: {old!r}")
        return recipe_violations(mutated)

    def test_missing_mod_is_caught(self) -> None:
        self.assertTrue(self._broken(f"  - {MOD_REF}\n", ""))

    def test_wrong_served_model_dir_is_caught(self) -> None:
        self.assertTrue(
            self._broken(
                f"  served_model_dir: {SERVED_DIR}",
                "  served_model_dir: /cache/huggingface/snapshot",
            )
        )

    def test_wrong_served_model_name_is_caught(self) -> None:
        self.assertTrue(
            self._broken(
                f"  served_model_name: {SERVED_NAME}",
                "  served_model_name: some-other/Qwen3.8-Flash-Next",
            )
        )

    def test_disk_mode_switched_to_ram_is_caught(self) -> None:
        self.assertTrue(self._broken('VLLM_PLE_TABLE_MEMORY: "disk"', 'VLLM_PLE_TABLE_MEMORY: "ram"'))

    def test_missing_revision_flag_is_caught(self) -> None:
        self.assertTrue(
            self._broken("  --revision {model_revision}\n", "")
        )

    def test_serving_the_prepared_model_token_is_caught(self) -> None:
        self.assertTrue(
            self._broken(
                "vllm serve {served_model_dir}", "vllm serve {model}"
            )
        )

    def test_missing_served_model_name_flag_is_caught(self) -> None:
        self.assertTrue(
            self._broken(
                "  --served-model-name {served_model_name}\n", ""
            )
        )

    def test_runtime_cache_false_is_caught(self) -> None:
        self.assertTrue(
            self._broken("runtime_cache: true", "runtime_cache: false")
        )

    def test_dropped_engine_flag_is_caught(self) -> None:
        self.assertTrue(
            self._broken("  --load-format b12x\n", "")
        )


class ModShape(unittest.TestCase):
    def test_mod_ships_run_script_helper_and_readme(self) -> None:
        for path in (RUN_SH, BUILD_TREE, README):
            self.assertTrue(path.is_file(), f"missing {path}")

    def test_run_sh_metadata_header(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("#!/bin/bash\n"), "missing bash shebang")
        self.assertIn("SPDX-License-Identifier: AGPL-3.0-or-later", text)
        self.assertRegex(text, r"(?m)^set -euo pipefail$")
        self.assertRegex(text, r'(?m)^MOD_NAME="stage-qwen38-ple-local"$')
        self.assertRegex(text, r'(?m)^MOD_DESCRIPTION="[^"]{10,}"$')
        self.assertRegex(text, r'(?m)^MOD_MAINTAINER="[^"]+"$')
        self.assertRegex(text, r'(?m)^MOD_VERSION="[^"]+"$')

    def test_run_sh_is_valid_bash(self) -> None:
        proc = subprocess.run(
            ["bash", "-n", str(RUN_SH)], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)

    def test_readme_frontmatter_and_contract(self) -> None:
        text = README.read_text(encoding="utf-8")
        match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
        self.assertIsNotNone(match, "README lacks YAML frontmatter")
        front = match.group(1) if match else ""
        self.assertRegex(front, r"(?m)^name: stage-qwen38-ple-local$")
        self.assertRegex(front, r"(?m)^description: >$")
        self.assertIn("28.80 GB", text)
        self.assertIn("26.82 GiB", text)
        self.assertIn("Failure mode", text)

    def test_run_sh_guards_and_fail_closed_contract(self) -> None:
        code = strip_comments(RUN_SH.read_text(encoding="utf-8"))
        for needle in (
            'stat -c %d /',
            'stat -c %d "${RUNTIME_ROOT}"',
            'stat -f -c %T "${RUNTIME_ROOT}"',
            "ext2|ext3|ext4|ext2/ext3|xfs|btrfs",
            'df -Pk "${RUNTIME_ROOT}"',
            "build_tree.py\" plan",
            "build_tree.py\" build",
            "if ! python3",
            'die "PLE tree build failed',
            'reown "${OUT_DIR}"',
            'reown "${STAMP_DIR}"',
            'STAMP_DIR="${MOD_PLE_STAMP_DIR:-${RUNTIME_ROOT}/.qwen38-ple-stamps}"',
        ):
            self.assertIn(needle, code, f"run.sh lost guard/step: {needle}")


class ShellGuards(unittest.TestCase):
    """Run the extracted bind-mount and local-filesystem guards against stubs."""

    def _run_guard(self, function: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
        real_stat = shutil.which("stat")
        self.assertIsNotNone(real_stat, "stat binary is required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shim = root / "shim"
            shim.mkdir()
            stat_script = shim / "stat"
            stat_script.write_text(
                "#!/bin/sh\n"
                'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then\n'
                '  case "$3" in\n'
                '    /) printf "%s\\n" "${ROOT_DEV:-1}" ;;\n'
                '    *) printf "%s\\n" "${BASE_DEV:-2}" ;;\n'
                "  esac\n"
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "-f" ] && [ "$2" = "-c" ] && [ "$3" = "%T" ]; then\n'
                '  printf "%s\\n" "${FSTYPE-ext4}"\n'
                "  exit 0\n"
                "fi\n"
                f'exec "{real_stat}" "$@"\n',
                encoding="utf-8",
            )
            stat_script.chmod(0o755)
            script = root / "guard.sh"
            script.write_text(
                "set -u\n"
                'die() { echo "DIE:$*" >&2; exit 2; }\n'
                'log() { :; }\n'
                'RUNTIME_ROOT="/stub/runtime"\n'
                + shell_function(function)
                + f"\n{function}\n",
                encoding="utf-8",
            )
            env = {
                **os.environ,
                "PATH": f"{shim}:{os.environ['PATH']}",
                **env_extra,
            }
            return subprocess.run(
                ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30
            )

    def test_mount_guard_passes_when_device_differs_from_root(self) -> None:
        proc = self._run_guard(
            "require_runtime_cache_mount", {"ROOT_DEV": "1", "BASE_DEV": "2"}
        )
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)

    def test_mount_guard_refuses_overlay_same_device(self) -> None:
        proc = self._run_guard(
            "require_runtime_cache_mount", {"ROOT_DEV": "1", "BASE_DEV": "1"}
        )
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("not mounted", proc.stderr)

    def test_local_fs_guard_accepts_ext4_and_btrfs(self) -> None:
        for fstype in ("ext4", "ext2/ext3", "xfs", "btrfs"):
            with self.subTest(fstype=fstype):
                proc = self._run_guard(
                    "require_local_filesystem", {"FSTYPE": fstype}
                )
                self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)

    def test_local_fs_guard_refuses_network_and_fuse(self) -> None:
        for fstype in ("fuse", "fuse.beegfs", "nfs", "overlay", ""):
            with self.subTest(fstype=fstype):
                proc = self._run_guard(
                    "require_local_filesystem", {"FSTYPE": fstype}
                )
                self.assertNotEqual(0, proc.returncode)
                self.assertIn("not a local", proc.stderr)


class BuildTreeFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.out = self.runtime / TREE_NAME
        self.stamp_dir = self.runtime / ".qwen38-ple-stamps"
        self.snap, self.table_names, self.weight_map = make_snapshot(
            self.root, revision="testrev"
        )
        self.table_set = set(self.table_names)

    def _assert_clean_tree(self) -> None:
        out_real = os.path.abspath(self.out)
        self.assertFalse(os.path.islink(self.out))
        entries = tree_entries(self.out)
        for path in entries:
            self.assertEqual(
                os.path.commonpath([out_real, os.path.abspath(path)]),
                out_real,
                f"path escapes dedicated root: {path}",
            )
        real_files = sorted(
            str(path.relative_to(self.out))
            for path in entries
            if path.is_file() and not path.is_symlink()
        )
        self.assertEqual(sorted(self.table_names), real_files)
        for name in self.table_names:
            destination = self.out / name
            self.assertTrue(destination.is_file())
            self.assertFalse(destination.is_symlink())
            self.assertEqual((self.snap / name).read_bytes(), destination.read_bytes())
        for name in (
            "config.json",
            "tokenizer.json",
            "model.safetensors.index.json",
            "model-dense.safetensors",
            "nested/notes.txt",
        ):
            destination = self.out / name
            self.assertTrue(destination.is_symlink(), f"{name} must be a symlink")
            self.assertEqual(
                os.readlink(destination), os.path.abspath(self.snap / name)
            )
            self.assertTrue(destination.exists())
        self.assertTrue((self.out / "nested").is_dir())
        self.assertFalse((self.out / "nested").is_symlink())

    def test_build_makes_only_table_shards_real_and_others_symlinks(self) -> None:
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn(f"copied {len(self.table_names)} table shards", proc.stdout)
        self.assertIn("tree ready at", proc.stdout)
        self._assert_clean_tree()
        stamp = json.loads((self.stamp_dir / STAMP_NAME).read_text(encoding="utf-8"))
        self.assertEqual("testrev", stamp["model_revision"])
        self.assertEqual(os.path.realpath(self.snap), stamp["snapshot"])
        self.assertEqual(128, stamp["split_ngram_parts"])
        self.assertEqual(len(self.table_names), len(stamp["table_files"]))
        self.assertEqual(257, len(self.weight_map))  # 256 PLE keys + 1 dense
        # Never writes into the snapshot.
        snapshot_entries = sorted(p.name for p in self.snap.iterdir())
        self.assertEqual(len(self.table_names) + 5, len(snapshot_entries))

    def test_reused_stamp_copies_nothing(self) -> None:
        self.assertEqual(0, run_build(self.snap, self.out, self.stamp_dir).returncode)
        original = (self.out / self.table_names[0]).read_bytes()
        # Same-size source edit: a copier would change the tree; reuse must not.
        source = self.snap / self.table_names[0]
        source.write_bytes(b"Z" * len(original))
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn("reused 16 table shards", proc.stdout)
        self.assertNotIn("copied 16 table shards", proc.stdout)
        self.assertEqual(original, (self.out / self.table_names[0]).read_bytes())

    def test_different_stamp_rebuilds_only_dedicated_tree(self) -> None:
        sibling = self.runtime / "someone-else"
        sibling.mkdir()
        (sibling / "keep.txt").write_text("keep", encoding="utf-8")
        self.assertEqual(0, run_build(self.snap, self.out, self.stamp_dir).returncode)
        (self.out / "stale.partial").write_text("stale", encoding="utf-8")
        proc = run_build(
            self.snap, self.out, self.stamp_dir, mod_version="2"
        )
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn("rebuilding", proc.stdout)
        self.assertFalse((self.out / "stale.partial").exists())
        self.assertTrue((sibling / "keep.txt").is_file())
        self.assertEqual("keep", (sibling / "keep.txt").read_text())
        stamp = json.loads((self.stamp_dir / STAMP_NAME).read_text(encoding="utf-8"))
        self.assertEqual("2", stamp["mod_version"])
        self._assert_clean_tree()

    def test_size_mismatch_in_reused_tree_fails_closed(self) -> None:
        self.assertEqual(0, run_build(self.snap, self.out, self.stamp_dir).returncode)
        target = self.out / self.table_names[0]
        target.write_bytes(b"short")
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("size mismatch", proc.stderr + proc.stdout)
        self.assertTrue((self.stamp_dir / STAMP_NAME).is_file())

    def test_removed_tree_under_matching_stamp_rebuilds_cleanly(self) -> None:
        self.assertEqual(0, run_build(self.snap, self.out, self.stamp_dir).returncode)
        sibling = self.runtime / "someone-else"
        sibling.mkdir()
        (sibling / "keep.txt").write_text("keep", encoding="utf-8")
        shutil.rmtree(self.out)
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn(f"copied {len(self.table_names)} table shards", proc.stdout)
        self.assertTrue((sibling / "keep.txt").is_file())
        self._assert_clean_tree()

    def test_missing_table_shard_fails_closed_before_creating_tree(self) -> None:
        missing = self.snap / self.table_names[0]
        missing.unlink()
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("missing", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_missing_coverage_key_fails_closed(self) -> None:
        index_path = self.snap / "model.safetensors.index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        dropped = f"{PLE_PREFIX}127.weight_scale"
        index["weight_map"].pop(dropped)
        index_path.write_text(json.dumps(index), encoding="utf-8")
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("coverage incomplete", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_unexpected_ple_key_fails_closed(self) -> None:
        index_path = self.snap / "model.safetensors.index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["weight_map"][f"{PLE_PREFIX}128.weight"] = self.table_names[0]
        index_path.write_text(json.dumps(index), encoding="utf-8")
        proc = run_plan(self.snap)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("unexpected keys", proc.stderr)

    def test_config_split_ngram_parts_is_text_config_and_must_agree(self) -> None:
        config_path = self.snap / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["split_ngram_parts"] = 64
        config_path.write_text(json.dumps(config), encoding="utf-8")
        proc = run_plan(self.snap)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("inconsistent", proc.stderr)
        config["split_ngram_parts"] = 128
        config_path.write_text(json.dumps(config), encoding="utf-8")
        proc = run_plan(self.snap)
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("split_ngram_parts=128", proc.stdout)

    def test_missing_text_config_parts_fails_closed(self) -> None:
        (self.snap / "config.json").write_text(
            json.dumps({"text_config": {}}), encoding="utf-8"
        )
        proc = run_plan(self.snap)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("split_ngram_parts", proc.stderr)

    def test_index_path_escape_fails_closed(self) -> None:
        index_path = self.snap / "model.safetensors.index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        index["weight_map"][f"{PLE_PREFIX}0.weight"] = "../escape.safetensors"
        index_path.write_text(json.dumps(index), encoding="utf-8")
        proc = run_build(self.snap, self.out, self.stamp_dir)
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("unsafe index shard name", proc.stderr)
        self.assertFalse((self.root / "escape.safetensors").exists())
        self.assertFalse(self.out.exists())

    def test_plan_reports_counts_bytes_and_files(self) -> None:
        proc = run_plan(self.snap)
        self.assertEqual(0, proc.returncode, proc.stderr)
        expected_bytes = sum((self.snap / name).stat().st_size for name in self.table_names)
        self.assertIn("table_count=16", proc.stdout)
        self.assertIn(f"table_bytes={expected_bytes}", proc.stdout)
        self.assertIn("split_ngram_parts=128", proc.stdout)
        self.assertIn(f"table_file={self.table_names[0]}", proc.stdout)


class RunScriptEndToEnd(unittest.TestCase):
    """Drive the real run.sh against a temp HF hub, runtime cache and stat shim."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.hub = self.root / "hub"
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        repo = "models--local-inference-lab--Qwen3.8-Flash-Next-NVFP4"
        self.snapshot_dir = self.hub / repo / "snapshots" / "testrev"
        self.snapshot_dir.mkdir(parents=True)
        self.snap, self.table_names, _weight_map = make_snapshot(
            self.root, snapshot_dir=self.snapshot_dir
        )
        self.out = self.runtime / TREE_NAME
        real_stat = shutil.which("stat")
        self.assertIsNotNone(real_stat, "stat binary is required")
        self.shim = self.root / "shim"
        self.shim.mkdir()
        stat_script = self.shim / "stat"
        stat_script.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then\n'
            '  case "$3" in\n'
            '    /) printf "%s\\n" 1 ;;\n'
            '    *) printf "%s\\n" 2 ;;\n'
            "  esac\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "-f" ] && [ "$2" = "-c" ] && [ "$3" = "%T" ]; then\n'
            '  printf "%s\\n" "${FSTYPE-ext4}"\n'
            "  exit 0\n"
            "fi\n"
            f'exec "{real_stat}" "$@"\n',
            encoding="utf-8",
        )
        stat_script.chmod(0o755)

    def _run_script(self, **env_extra: str) -> subprocess.CompletedProcess:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("SPARKRUN_", "MOD_"))
        }
        env.update(
            {
                "PATH": f"{self.shim}:{os.environ['PATH']}",
                "MOD_RUNTIME_ROOT": str(self.runtime),
                "MOD_HF_HUB": str(self.hub),
                "MOD_PLE_REVISION": "testrev",
                "MOD_PLE_OUT": str(self.out),
                "MOD_PLE_STAMP_DIR": str(self.runtime / ".qwen38-ple-stamps"),
            }
        )
        env.update(env_extra)
        return subprocess.run(
            ["bash", str(RUN_SH)], env=env, capture_output=True, text=True, timeout=60
        )

    def test_cold_build_then_warm_reuse(self) -> None:
        cold = self._run_script()
        self.assertEqual(0, cold.returncode, cold.stdout + cold.stderr)
        self.assertIn("source snapshot:", cold.stdout)
        self.assertIn("16 shard files", cold.stdout)
        self.assertIn("copied 16 table shards", cold.stdout)
        self.assertIn(f"PLE table tree staged at {self.out}", cold.stdout)
        self.assertTrue((self.out / self.table_names[0]).is_file())
        self.assertTrue((self.out / "config.json").is_symlink())
        self.assertTrue((self.runtime / ".qwen38-ple-stamps" / STAMP_NAME).is_file())

        warm = self._run_script()
        self.assertEqual(0, warm.returncode, warm.stdout + warm.stderr)
        self.assertIn("reused 16 table shards", warm.stdout)
        self.assertNotIn("copied 16 table shards", warm.stdout)

    def test_network_filesystem_guard_stops_before_writing(self) -> None:
        proc = self._run_script(FSTYPE="fuse.beegfs")
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("not a local", proc.stderr)
        self.assertFalse(self.out.exists())
        self.assertFalse((self.runtime / ".qwen38-ple-stamps").exists())

    def test_overlay_mount_guard_stops_before_writing(self) -> None:
        # The stat shim maps every non-/ path to device 2; make / and the cache match.
        (self.shim / "stat").write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then echo 1; exit 0; fi\n'
            'if [ "$1" = "-f" ] && [ "$2" = "-c" ] && [ "$3" = "%T" ]; then echo ext4; exit 0; fi\n'
            f'exec "{shutil.which("stat")}" "$@"\n',
            encoding="utf-8",
        )
        proc = self._run_script()
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("not mounted", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_missing_snapshot_revision_fails_closed(self) -> None:
        proc = self._run_script(MOD_PLE_REVISION="otherrev")
        self.assertNotEqual(0, proc.returncode)
        self.assertIn("snapshot not found", proc.stderr)
        self.assertFalse(self.out.exists())


class BuildTreeHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = load_build_tree()

    def test_free_space_requirement_is_table_plus_ten_percent(self) -> None:
        self.assertEqual(1100, self.mod.required_free_bytes(1000))
        self.assertEqual(1102, self.mod.required_free_bytes(1001))

    def test_insufficient_free_space_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(self.mod.StageError):
            self.mod.check_free_space(tmp, 10**18)

    def test_copy_size_mismatch_cleans_partial_and_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.bin"
            destination = root / "destination.bin"
            source.write_bytes(b"0123456789")

            def short_copy(_src, dst):
                Path(dst).write_bytes(b"tiny")

            with mock.patch.object(self.mod.shutil, "copyfile", side_effect=short_copy):
                with self.assertRaises(self.mod.StageError):
                    self.mod.copy_shard(str(source), str(destination), 10)
            self.assertFalse(Path(str(destination) + ".partial").exists())
            self.assertFalse(destination.exists())

    def test_source_and_destination_size_match_copy_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.bin"
            destination = root / "destination.bin"
            source.write_bytes(b"0123456789")
            self.mod.copy_shard(str(source), str(destination), 10)
            self.assertEqual(b"0123456789", destination.read_bytes())
            self.assertFalse(Path(str(destination) + ".partial").exists())

    def test_validate_out_location_refuses_escape_names_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "parent").mkdir()
            good = root / "parent" / TREE_NAME
            self.assertEqual(str(good), self.mod.validate_out_location(str(good)))
            with self.assertRaises(self.mod.StageError):
                self.mod.validate_out_location(str(root / "parent" / "other"))
            # A symlink with the right basename must still be refused.
            link = root / "parent2" / TREE_NAME
            link.parent.mkdir()
            link.symlink_to(root / "parent")
            with self.assertRaises(self.mod.StageError):
                self.mod.validate_out_location(str(link))

    def test_compile_build_tree_source(self) -> None:
        compile(BUILD_TREE.read_text(encoding="utf-8"), str(BUILD_TREE), "exec")


if __name__ == "__main__":
    unittest.main()
