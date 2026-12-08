#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reorder a fused-on-disk NVFP4 qkv_proj from KV-head chunks into Q|K|V.

MiMo's ``attention_projection_layout: fused_qkv`` checkpoint stores the fused
projection as ``num_kv_heads`` contiguous ``[Q_i | K_i | V_i]`` groups, so any
TP size that divides the KV heads can slice it colwise::

    [Q_1 | K_1 | V_1 | Q_2 | K_2 | V_2 | ... | Q_n | K_n | V_n]

vLLM's ``QKVParallelLinear`` -- the module ``MiMoV2Attention`` builds whenever
the quant config has no ``weight_block_size``, which is every ModelOpt NVFP4
checkpoint -- narrows a fused tensor into ``[Q | K | V]`` sections before
TP-slicing each of them. ModelOpt keeps the checkpoint's row order, so the
NVFP4 load scatters q, k and v rows across each other and the serve emits one
token forever.

Measured on nvidia/MiMo-V2.6-Flash-RL-NVFP4 @ a8e51405 (2026-12-08), per-row
mean E4M3 block scale folded at the group period:

    layer 0 (global, 4 groups x [3072 Q | 192 K | 128 V], 13568 rows)
        period 3392 -> F=12.8   Q 3.50 | K 14.88 | V 0.84
        period 6784 -> F=0.11, 4096 -> F=0.09, 1024 -> F=0.60
    layer 1 (SWA, 8 groups x [1536 Q | 192 K | 128 V], 14848 rows)
        period 1856 -> F=3.45   Q 14.06 | K 16.29 | V 17.21

Only the group period separates Q, K and V; the tensor is not ``[Q | K | V]``.

Rows and their 16-wide block scales move together, so this is a pure row
permutation: index-select the full tensor into ``[Q | K | V]`` and let
`QKVParallelLinear` do its own TP slicing. The fp8 path already re-orders the
same layout (``_shard_fp8_qkv_proj``), so only NVFP4 (uint8 weight, e4m3 block
scales) needs this branch.

Anchored, idempotent and fail-closed: each anchor must match exactly once, a
row count that does not fit the group geometry raises instead of loading a
scrambled matrix, and the patched module is compiled before it is written.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import NoReturn

TARGET_REL = os.path.join("model_executor", "models", "mimo_v2.py")

MARKER = "sparkrun: nvfp4 chunked qkv rows"

HELPER = '''\
def _sparkrun_nvfp4_sectioned_qkv(tensor, name, model):
    """Reorder a fused NVFP4 qkv_proj's rows from ``[Q_i|K_i|V_i]*`` to Q|K|V.

    {%(marker)s}. ModelOpt keeps the checkpoint's per-KV-head chunk order while
    the QKV parameter wants sectioned rows; block scales are 16-wide and move
    with their rows, so one index select handles both tensors.
    """
    if name.endswith("qkv_proj.weight"):
        if tensor.dtype != torch.uint8:
            return None
    elif name.endswith("qkv_proj.weight_scale"):
        if tensor.dtype != torch.float8_e4m3fn:
            return None
    else:
        return None
    if (
        getattr(getattr(model, "config", None), "attention_projection_layout", None)
        != "fused_qkv"
    ):
        return None
    attn = model.get_submodule(name.rsplit(".", 2)[0])
    groups = attn.total_num_kv_heads
    q_rows = attn.total_num_heads // groups * attn.head_dim
    k_rows = attn.head_dim
    v_rows = attn.v_head_dim
    per_group = q_rows + k_rows + v_rows
    if tensor.shape[0] != groups * per_group:
        raise ValueError(
            f"{name}: {tensor.shape[0]} rows is not {groups} groups of "
            f"{q_rows} Q + {k_rows} K + {v_rows} V rows; refusing to load a "
            "scrambled qkv_proj"
        )
    base = torch.arange(groups) * per_group
    q = base[:, None] + torch.arange(q_rows)
    k = base[:, None] + q_rows + torch.arange(k_rows)
    v = base[:, None] + q_rows + k_rows + torch.arange(v_rows)
    index = torch.cat([q.flatten(), k.flatten(), v.flatten()])
    return tensor.index_select(0, index)


''' % {"marker": MARKER}

OLD_CLASS = '''\
@support_torch_compile
class MiMoV2Model(nn.Module, EagleModelMixin):
'''

NEW_CLASS = HELPER + OLD_CLASS

OLD_CALL = '''\
                continue
            stacked_matched = False
'''

NEW_CALL = '''\
                continue
            reordered = _sparkrun_nvfp4_sectioned_qkv(loaded_weight, name, self)
            if reordered is not None:
                loaded_weight = reordered
            stacked_matched = False
'''


def die(msg: str) -> NoReturn:
    print(f"patch-nvfp4-fused-qkv-rows: ERROR: {msg}")
    sys.exit(1)


def locate_target() -> str:
    """Resolve vllm's mimo_v2.py without importing the engine as root."""
    spec = importlib.util.find_spec("vllm")
    if spec is None or not spec.origin:
        die("cannot import vllm; is this the vLLM image?")
    path = os.path.join(os.path.dirname(os.path.realpath(spec.origin)), TARGET_REL)
    if not os.path.isfile(path):
        die(f"resolved vllm package has no {TARGET_REL}: {path}")
    return path


def patch_source(src: str) -> str:
    if MARKER in src:
        return src
    if src.count(OLD_CLASS) != 1:
        raise LookupError(
            f"class anchor matched {src.count(OLD_CLASS)} time(s), expected 1"
        )
    if src.count(OLD_CALL) != 1:
        raise LookupError(
            f"load_weights anchor matched {src.count(OLD_CALL)} time(s), expected 1"
        )
    return src.replace(OLD_CLASS, NEW_CLASS).replace(OLD_CALL, NEW_CALL)


def main() -> int:
    path = locate_target()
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
    print(f"patched: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
