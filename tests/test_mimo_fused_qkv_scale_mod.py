# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Guard the MiMo-V2.6 / ModelOpt NVFP4 fused-qkv scale mod.

`attic/explore/mods/vllm-fused-qkv-per-shard-scale` (archived 2026-12-22 with
its MiMo-V2.6 recipe owner) patches vLLM's
`QKVParallelLinear.weight_loader_v2`, which assumed a fused-on-disk per-tensor
scale carries one value for the whole fused matrix and fed it to
`PerTensorScaleParameter._load_into_shard_id`'s `assert loaded_weight.shape[0]
== 1`. ModelOpt's NVFP4 scheme registers `weight_scale_2`/`input_scale` with one
slot per fused partition and reduces them with `.max()` after load, so a
checkpoint that ships the per-shard form (MiMo: F32 [3]) died on that assert.

The behaviour tests below execute the *shipped* replacement block extracted from
the patch module, so they cannot drift from what lands in the image. The
subprocess tests drive the real script against a fake `vllm` package on
PYTHONPATH, one fixture per upstream shape; the negative control is the point --
an anchor that cannot match must exit non-zero instead of patching nothing and
letting the launch die at weight load.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MOD_DIR = REPO_ROOT / "attic" / "explore" / "mods" / "vllm-fused-qkv-per-shard-scale"
SCRIPT = MOD_DIR / "patch-fused-qkv-per-shard-scale.py"

# The exact upstream block the anchor was cut from (vllm main, 2026-12-08).
UPSTREAM_BLOCK = """\
            if isinstance(param, PerTensorScaleParameter):
                # When weights are already fused on disk (e.g. Phi-3's
                # qkv_proj), there is only a single scale for the entire
                # fused matrix. Fill all slots (q, k, v) with this scale
                # to ensure that any subsequent reduction (like .max())
                # works correctly while preserving the parameter shape.
                for idx in range(param.data.shape[0]):
                    param.load_qkv_weight(loaded_weight=loaded_weight, shard_id=idx)
                return
"""


def load_patch_module():
    spec = importlib.util.spec_from_file_location("mimo_fused_qkv_scale", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PATCH = load_patch_module()


class FakeTensor:
    def __init__(self, shape, tag=None):
        self.shape = shape
        self.tag = tag

    def __getitem__(self, sl):
        return FakeTensor((sl.stop - sl.start,), (self.tag, sl.start, sl.stop))


class FakeParam:
    def __init__(self, slots):
        self.data = FakeTensor((slots,))
        self.calls = []

    def load_qkv_weight(self, *, loaded_weight, shard_id):
        self.calls.append((shard_id, loaded_weight))


def run_shipped_branch(param, loaded_weight):
    """Exec the replacement block exactly as the mod writes it."""
    body = textwrap.indent(textwrap.dedent(PATCH.NEW), "    ")
    namespace = {"PerTensorScaleParameter": type(param)}
    exec(
        "def run(param, loaded_weight, PerTensorScaleParameter):\n"
        + body
        + "    return 'fell-through'\n",
        namespace,
    )
    return namespace["run"](param, loaded_weight, type(param))


def fake_vllm_tree(root: Path, linear_text: str) -> Path:
    pkg = root / "vllm" / "model_executor" / "layers"
    pkg.mkdir(parents=True)
    for init in (root / "vllm", root / "vllm" / "model_executor", pkg):
        (init / "__init__.py").write_text("")
    target = pkg / "linear.py"
    target.write_text(linear_text)
    return target


def fake_module(core: str) -> str:
    return (
        "import torch\n\n\n"
        "class QKVParallelLinear:\n"
        "    def weight_loader_v2(self, param, loaded_weight, loaded_shard_id=None):\n"
        + core
        + "\n"
    )



class ApplyTests(unittest.TestCase):
    def run_script(self, linear_text: str):
        with tempfile.TemporaryDirectory() as tmp:
            target = fake_vllm_tree(Path(tmp), linear_text)
            env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": tmp}
            proc = subprocess.run(
                [sys.executable, "-B", str(SCRIPT)],
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
                check=False,
            )
            return proc, target.read_text()

    def test_patch_applies_once_and_compiles(self) -> None:
        proc, patched = self.run_script(fake_module(UPSTREAM_BLOCK))
        self.assertEqual(0, proc.returncode, proc.stdout + proc.stderr)
        self.assertIn(PATCH.MARKER, patched)
        self.assertNotIn("there is only a single scale", patched)
        compile(patched, "linear.py", "exec")

    def test_second_run_is_a_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = fake_vllm_tree(Path(tmp), fake_module(UPSTREAM_BLOCK))
            env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": tmp}
            first = subprocess.run(
                [sys.executable, "-B", str(SCRIPT)],
                capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, first.returncode, first.stdout)
            once = target.read_text()
            second = subprocess.run(
                [sys.executable, "-B", str(SCRIPT)],
                capture_output=True, text=True, env=env, timeout=60, check=False,
            )
            self.assertEqual(0, second.returncode, second.stdout)
            self.assertIn("already patched", second.stdout)
            self.assertEqual(once, target.read_text())

    def test_missing_anchor_fails_closed(self) -> None:
        garbage = fake_module("    def weight_loader_v2(self, param, weight):\n        pass\n")
        proc, after = self.run_script(garbage)
        self.assertEqual(1, proc.returncode)
        self.assertIn("anchor matched 0 time(s)", proc.stdout)
        self.assertEqual(garbage, after)


class ShippedBranchTests(unittest.TestCase):
    def test_per_shard_scale_is_indexed_per_partition(self) -> None:
        param = FakeParam(slots=3)
        scale = FakeTensor((3,), "scale")
        self.assertIsNone(run_shipped_branch(param, scale))
        self.assertEqual([0, 1, 2], [c[0] for c in param.calls])
        self.assertEqual(
            [("scale", 0, 1), ("scale", 1, 2), ("scale", 2, 3)],
            [c[1].tag for c in param.calls],
        )

    def test_single_scale_still_fills_every_slot(self) -> None:
        param = FakeParam(slots=3)
        scale = FakeTensor((1,), "scale")
        run_shipped_branch(param, scale)
        self.assertEqual([0, 1, 2], [c[0] for c in param.calls])
        self.assertTrue(all(c[1] is scale for c in param.calls))


if __name__ == "__main__":
    unittest.main()
