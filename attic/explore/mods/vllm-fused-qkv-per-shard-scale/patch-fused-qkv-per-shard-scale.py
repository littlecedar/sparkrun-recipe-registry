#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Let a fused-on-disk NVFP4 qkv_proj carry one global scale per shard.

`QKVParallelLinear.weight_loader_v2` handles a checkpoint whose `qkv_proj` is
already fused on disk (Phi-3's layout). For the per-tensor scales -- ModelOpt's
`weight_scale_2` and the static activation `input_scale` -- the quant scheme
registers one slot per fused partition and reduces them with `.max()` after
load, warning when the q/k/v values differ:

    modelopt.py  KNvfp4Static.create_weights -> "weight_scale_2",
                 (shapes.num_partitions,)
    modelopt.py  KNvfp4Dynamic.create_weights -> "input_scale",
                 (shapes.num_partitions,)
    modelopt.py  both .process() -> layer.<name>.max(), retire the param

The loader's fused branch instead assumed the checkpoint carries ONE scale for
the whole fused matrix, and `PerTensorScaleParameter._load_into_shard_id`
asserts `loaded_weight.shape[0] == 1`. A checkpoint that ships the per-shard
form dies there:

    File ".../vllm/model_executor/models/mimo_v2.py", line 997, in load_weights
      weight_loader(param, loaded_weight)
    File ".../vllm/model_executor/layers/linear.py", line 1258, in weight_loader_v2
      param.load_qkv_weight(loaded_weight=loaded_weight, shard_id=idx)
    File ".../vllm/model_executor/parameter.py", line 287, in _load_into_shard_id
      assert loaded_weight.shape[0] == 1
    AssertionError

Measured on nvidia/MiMo-V2.6-Flash-RL-NVFP4 @ a8e51405 (2026-12-08):
`model.layers.1.self_attn.qkv_proj.weight_scale_2` and `.input_scale` are both
F32 [3] -- q, k and v -- over a fused U8 [14848, 2048] weight. The assertion is
not the contract that checkpoint was written against; the parameter it loads
into is already shaped (3,).

The patch accepts both shapes. A one-value scale keeps filling every slot
(Phi-3 and friends); a scale with one value per partition is indexed into its
own slot, which is exactly what `.process()` then reduces. Any other shape
still fails in `load_qkv_weight`'s own shape assertion, so nothing is guessed.

Anchored, idempotent and fail-closed: the anchor must match exactly once or the
script exits non-zero instead of launching unpatched.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import NoReturn

TARGET_REL = os.path.join("model_executor", "layers", "linear.py")

#: Present in the patched file; a re-run must recognise its own work.
MARKER = "sparkrun: one scale per fused partition"

OLD = '''\
            if isinstance(param, PerTensorScaleParameter):
                # When weights are already fused on disk (e.g. Phi-3's
                # qkv_proj), there is only a single scale for the entire
                # fused matrix. Fill all slots (q, k, v) with this scale
                # to ensure that any subsequent reduction (like .max())
                # works correctly while preserving the parameter shape.
                for idx in range(param.data.shape[0]):
                    param.load_qkv_weight(loaded_weight=loaded_weight, shard_id=idx)
                return
'''

NEW = '''\
            if isinstance(param, PerTensorScaleParameter):
                # A fused-on-disk scale is either one value for the entire
                # fused matrix (e.g. Phi-3's qkv_proj) or one value per fused
                # partition (ModelOpt NVFP4 q/k/v, whose quant scheme reduces
                # the slots with .max() after load). {%(marker)s}.
                per_shard = loaded_weight.shape[:1] == param.data.shape[:1]
                for idx in range(param.data.shape[0]):
                    param.load_qkv_weight(
                        loaded_weight=(
                            loaded_weight[idx : idx + 1] if per_shard else loaded_weight
                        ),
                        shard_id=idx,
                    )
                return
''' % {"marker": MARKER}


def die(msg: str) -> NoReturn:
    print(f"patch-fused-qkv-per-shard-scale: ERROR: {msg}")
    sys.exit(1)


def locate_linear() -> str:
    """Resolve vllm's linear.py without importing the engine as root."""
    spec = importlib.util.find_spec("vllm")
    if spec is None or not spec.origin:
        die("cannot import vllm; is this the vLLM image?")
    path = os.path.join(os.path.dirname(os.path.realpath(spec.origin)), TARGET_REL)
    if not os.path.isfile(path):
        die(f"resolved vllm package has no {TARGET_REL}: {path}")
    return path


def patch_source(src: str) -> str:
    """The patched module text; raises LookupError when the anchor is gone."""
    if MARKER in src:
        return src
    if src.count(OLD) != 1:
        raise LookupError(
            f"anchor matched {src.count(OLD)} time(s), expected 1: upstream "
            "changed the fused per-tensor-scale branch; re-anchor before launch"
        )
    return src.replace(OLD, NEW)


def main() -> int:
    path = locate_linear()
    print(f"target: {path}")

    with open(path, encoding="utf-8") as fh:
        src = fh.read()

    try:
        candidate = patch_source(src)
    except LookupError as exc:
        die(str(exc))

    if candidate == src:
        print("already patched, nothing to write")
        return 0

    try:
        compile(candidate, path, "exec")
    except SyntaxError as exc:
        die(f"patched source failed to compile: {exc}")

    before = os.stat(path)
    tmp = f"{path}.sparkrun.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(candidate)
    os.chown(tmp, before.st_uid, before.st_gid)
    os.chmod(tmp, before.st_mode & 0o7777)
    os.replace(tmp, path)

    after = os.stat(path)
    if (after.st_uid, after.st_gid) != (before.st_uid, before.st_gid):
        die("failed to preserve file ownership after patch")
    print(f"patched: {path} (uid={after.st_uid} gid={after.st_gid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
