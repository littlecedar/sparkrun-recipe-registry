"""Guards for the MiMo-V2.6-Flash-RL NVFP4 fused-QKV scale patch (explore lane).

Run:
    python3 -m unittest tests.test_mimo_nvfp4_qkv_scale_patch -v

Stdlib-only, like the rest of tests/ (AGENTS.md).

What this guards
----------------
`recipes/explore/mods/mimo-nvfp4-qkv-scale-patch/run.sh` patches the pinned
vLLM nightly's `QKVParallelLinear.weight_loader_v2` in-container. The checkpoint
nvidia/MiMo-V2.6-Flash-RL-NVFP4 ships one `qkv_proj` scale per logical partition
(`[3]` tensors); the stock branch passed the whole tensor to every slot and
`PerTensorScaleParameter._load_into_shard_id` asserts `shape[0] == 1`, killing
both ranks in weight load (2026-12-08, run-12fcb773b6fc).

These tests drive the real script as a subprocess against a fake vLLM tree and
then execute the patched function: a `[3]` scale must fill slots 0/1/2 with its
own elements, a scalar or `[1]` scale must keep broadcasting, the second run
must be a no-op, and a missing or duplicated anchor must exit non-zero.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD = REPO_ROOT / "recipes/explore/mods/mimo-nvfp4-qkv-scale-patch/run.sh"
RECIPE = REPO_ROOT / "recipes/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml"

# Byte-exact f07ca0633 text of the branch the mod replaces.
ANCHOR = '''            if isinstance(param, PerTensorScaleParameter):
                # When weights are already fused on disk (e.g. Phi-3's
                # qkv_proj), there is only a single scale for the entire
                # fused matrix. Fill all slots (q, k, v) with this scale
                # to ensure that any subsequent reduction (like .max())
                # works correctly while preserving the parameter shape.
                for idx in range(param.data.shape[0]):
                    param.load_qkv_weight(loaded_weight=loaded_weight, shard_id=idx)
                return
'''
MARKER = "# sparkrun: mimo-nvfp4-qkv-scale-patch (per-partition scales)"

FAKE_LINEAR = '''"""Fake vLLM linear.py carrying the weight_loader_v2 shape under test."""


class PerTensorScaleParameter:
    pass


class RowvLLMParameter:
    pass


class BasevLLMParameter:
    pass


class QKVParallelLinear:
    def weight_loader_v2(self, param, loaded_weight, loaded_shard_id=None):
        if loaded_shard_id is None:
''' + ANCHOR + '''        raise AssertionError("unexpected shard id")
'''

FAKE_DATA = '''"""Fake vLLM parameter module: one PerTensorScaleParameter with 3 slots."""


class PerTensorScaleParameter:
    pass
'''


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class FakeTensor:
    """1-D stand-in for a torch scale tensor (no torch in tests/)."""

    def __init__(self, values):
        self.values = list(values)
        self.shape = (len(self.values),)

    def dim(self) -> int:
        return 1

    def __getitem__(self, idx: int):
        return self.values[idx]


class Scalar:
    """0-D stand-in: a plain scalar scale."""

    shape: tuple = ()

    def dim(self) -> int:
        return 0

    def __getitem__(self, idx):
        raise AssertionError("a scalar scale must not be indexed")


class Param:
    """Fake PerTensorScaleParameter with three logical q/k/v slots.

    Built per-test in `PatchedLoaderBehaviour.setUp` as a subclass of the
    patched module's own `PerTensorScaleParameter`, so the `isinstance` branch
    under test is the one that executes.
    """

    data = type("_Data", (), {"shape": (3,)})

    def __init__(self) -> None:
        self.calls = []

    def load_qkv_weight(self, loaded_weight, shard_id=None, **kwargs) -> None:
        self.calls.append((shard_id, loaded_weight))



def write_tree(root: Path, text: str) -> Path:
    target = root / "vllm/model_executor/layers/linear.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def run_mod(root: Path, logdir: Path):
    env = dict(os.environ)
    env["VLLM_PACKAGE_ROOT"] = str(root / "vllm")
    env["MOD_LOGDIR"] = str(logdir)
    return subprocess.run(
        ["bash", str(MOD)], env=env, capture_output=True, text=True
    )


def load_patched(path: Path):
    spec = importlib.util.spec_from_file_location("fake_vllm_linear", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PatchedLoaderBehaviour(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.logdir = self.root / "logs"
        self.target = write_tree(self.root, FAKE_LINEAR)
        first = run_mod(self.root, self.logdir)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.module = load_patched(self.target)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _load(self, weight):
        param = type(
            "_Param", (Param, self.module.PerTensorScaleParameter), {}
        )()
        self.module.QKVParallelLinear().weight_loader_v2(param, weight)
        return param.calls

    def test_fused_three_element_scale_fills_slots_0_1_2(self) -> None:
        calls = self._load(FakeTensor([0.25, 0.5, 0.75]))
        self.assertEqual([shard for shard, _ in calls], [0, 1, 2])
        self.assertEqual([weight for _, weight in calls], [0.25, 0.5, 0.75])

    def test_single_element_scale_broadcasts(self) -> None:
        scale = FakeTensor([0.5])
        calls = self._load(scale)
        self.assertEqual([shard for shard, _ in calls], [0, 1, 2])
        for _, weight in calls:
            self.assertIs(weight, scale)

    def test_scalar_scale_broadcasts(self) -> None:
        scale = Scalar()
        calls = self._load(scale)
        self.assertEqual([shard for shard, _ in calls], [0, 1, 2])
        for _, weight in calls:
            self.assertIs(weight, scale)

    def test_two_element_scale_against_three_slots_broadcasts(self) -> None:
        # The predicate is equality with the slot count. A scale that is not
        # one-per-partition must keep the original whole-tensor path (and its
        # downstream assert), never be spread over the wrong slots.
        scale = FakeTensor([0.1, 0.2])
        calls = self._load(scale)
        self.assertEqual([shard for shard, _ in calls], [0, 1, 2])
        for _, weight in calls:
            self.assertIs(weight, scale)


class FailClosedControls(unittest.TestCase):
    def _run_once(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = write_tree(root, text)
            result = run_mod(root, root / "logs")
            return result, target.read_text(encoding="utf-8")

    def test_missing_anchor_exits_nonzero(self) -> None:
        result, written = self._run_once("# no such block here\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(written, "# no such block here\n")

    def test_duplicated_anchor_exits_nonzero(self) -> None:
        duplicated = FAKE_LINEAR + (
            "\n\nclass SecondQKVParallelLinear:\n"
            "    def weight_loader_v2(self, param, loaded_weight, loaded_shard_id=None):\n"
            "        if loaded_shard_id is None:\n"
            + ANCHOR
        )
        result, written = self._run_once(duplicated)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(written, duplicated)

    def test_second_run_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = write_tree(root, FAKE_LINEAR)
            first = run_mod(root, root / "logs")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            after_first = target.read_text(encoding="utf-8")
            second = run_mod(root, root / "logs")
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            self.assertEqual(target.read_text(encoding="utf-8"), after_first)
            self.assertEqual(after_first.count(MARKER), 1)
            self.assertNotIn(ANCHOR, after_first)

    def test_script_passes_bash_n(self) -> None:
        result = subprocess.run(["bash", "-n", str(MOD)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class ModContract(unittest.TestCase):
    def test_anchor_and_marker_quoted_exactly(self) -> None:
        script = read(MOD)
        self.assertIn(ANCHOR, script)
        self.assertIn(MARKER, script)
        self.assertIn("slot_weight = loaded_weight[idx] if per_partition else loaded_weight", script)

    def test_recipe_wiring(self) -> None:
        recipe = read(RECIPE)
        self.assertIn("model: nvidia/MiMo-V2.6-Flash-RL-NVFP4", recipe)
        self.assertIn(
            "model_revision: a8e51405a16b441ff0a08ef272ec6256d6ac822a", recipe
        )
        self.assertIn(
            "container: vllm/vllm-openai:nightly@sha256:7678c1f0", recipe
        )
        self.assertIn('mods:\n  - "mods/mimo-nvfp4-qkv-scale-patch"', recipe)


if __name__ == "__main__":
    unittest.main()
