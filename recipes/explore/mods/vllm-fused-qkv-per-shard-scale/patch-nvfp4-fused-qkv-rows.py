#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reorder a fused-on-disk NVFP4 qkv_proj from KV-head chunks into Q|K|V.

MiMo's ``attention_projection_layout: fused_qkv`` checkpoint stores the fused
projection pre-sharded for ``ckpt_tp = config.num_key_value_heads`` (4), each
chunk a contiguous ``[Q_i | K_i | V_i]`` group, so any TP size that divides
the KV heads can slice it colwise::

    [Q_1 | K_1 | V_1 | Q_2 | K_2 | V_2 | ... | Q_n | K_n | V_n]

vLLM's ``QKVParallelLinear`` -- the module ``MiMoV2Attention`` builds whenever
the quant config has no ``weight_block_size``, which is every ModelOpt NVFP4
checkpoint -- narrows a fused tensor into ``[Q | K | V]`` sections before
TP-slicing each of them. ModelOpt keeps the checkpoint's row order, so the
NVFP4 load scatters q, k and v rows across each other and the serve emits one
token forever. A serve started with SPARKRUN_NAN_TRACE=1 (and compiled
graphs off) logs the sectioned scale means at load and one finiteness
line per layer, plus the fused qkv and attention output, for the first
three forwards, to separate a load-order defect from a numerical one.

Measured on nvidia/MiMo-V2.6-Flash-RL-NVFP4 @ a8e51405 (2026-12-08), per-row
mean E4M3 block scale folded at the group period:

    layer 0 (global, 4 groups x [3072 Q | 192 K | 128 V], 13568 rows)
        period 3392 -> F=12.8   Q 3.50 | K 14.88 | V 0.84
        period 6784 -> F=0.11, 4096 -> F=0.09, 1024 -> F=0.60
    layer 1 (SWA, 4 groups x [3072 Q | 384 K | 256 V], 14848 rows)
        period 3712; half-period 1856 aliases two KV heads -> F=3.45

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
def _sparkrun_emit(message):
    """Write to the serve log and to vllm's own logger handler."""
    import logging
    import sys

    logging.getLogger("vllm.sparkrun").info(message)
    print(message, file=sys.stderr, flush=True)


def _sparkrun_nvfp4_sectioned_qkv(tensor, name, model):
    """Reorder a fused NVFP4 qkv_proj's rows from ``[Q_i|K_i|V_i]*`` to Q|K|V.

    {%(marker)s}. ModelOpt keeps the checkpoint's per-KV-head chunk order while
    the QKV parameter wants sectioned rows; block scales are 16-wide and move
    with their rows, so one index select handles both tensors.
    """
    layout = getattr(
        getattr(model, "config", None), "attention_projection_layout", None
    )
    if "layers.0." in name or "layers.1." in name:
        _sparkrun_emit(
            f"sparkrun qkv probe: {name} dtype={tensor.dtype} layout={layout!r}"
        )
    if name.endswith("qkv_proj.weight"):
        if tensor.dtype != torch.uint8:
            return None
    elif name.endswith("qkv_proj.weight_scale"):
        if tensor.dtype != torch.float8_e4m3fn:
            return None
    else:
        return None
    if layout != "fused_qkv":
        return None
    attn = model.get_submodule(name.rsplit(".", 2)[0])
    # The checkpoint was pre-sharded at ckpt_tp = config.num_key_value_heads,
    # not at the layer's own (hybrid, per-layer) total KV-head count: GA and SWA
    # layers carry different totals, so grouping at total_num_kv_heads
    # scrambles every SWA layer even though the row count still fits.
    groups = model.config.num_key_value_heads
    q_rows = attn.total_num_heads // groups * attn.head_dim
    k_rows = attn.total_num_kv_heads // groups * attn.head_dim
    v_rows = attn.total_num_kv_heads // groups * attn.v_head_dim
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
    reordered = tensor.index_select(0, index)
    if name.endswith("qkv_proj.weight_scale"):
        _sparkrun_qkv_sections(name, reordered, groups, q_rows, k_rows, v_rows)
    return reordered


_SPARKRUN_TRACE = {"seen": {}}


def _sparkrun_qkv_sections(name, scale, groups, q_rows, k_rows, v_rows):
    """Log the sectioned block-scale means the row order was chosen from."""
    if "layers.0." not in name and "layers.1." not in name:
        return
    bounds = (
        (0, groups * q_rows),
        (groups * q_rows, groups * (q_rows + k_rows)),
        (groups * (q_rows + k_rows), scale.shape[0]),
    )
    means = [scale[lo:hi].float().mean() for lo, hi in bounds]
    _sparkrun_emit(
        f"sparkrun qkv reorder: {name} sections mean "
        f"Q {means[0]:.2f} | K {means[1]:.2f} | V {means[2]:.2f}"
    )


def _sparkrun_nan_trace(model):
    """Log per-layer finiteness for the first two forwards.

    Armed by SPARKRUN_NAN_TRACE=1 or the /cache/runtime/nan-trace marker, which
    the mod drops when that variable is set: vLLM spawns EngineCore and the
    workers with a filtered environment, so the container variable never
    reaches them. Torch compile runs the layers as one graph and drops module
    hooks, so a diagnostic launch must serve eager.
    """
    import math
    import os
    from pathlib import Path

    if os.environ.get("SPARKRUN_NAN_TRACE") != "1" and not Path(
        "/cache/runtime/nan-trace"
    ).exists():
        return
    _sparkrun_emit(f"sparkrun nan-trace armed in pid {os.getpid()}")

    def pick(value):
        return value[0] if isinstance(value, tuple) else value

    def report(tag, value):
        value = pick(value)
        if not torch.is_tensor(value) or value.numel() == 0:
            return
        # One line per tag for each of the first two forwards. Counting tags
        # instead of forwards keeps this independent of how the runner enters
        # the model: vLLM calls forward() without Module.__call__, so a model
        # level pre-hook never fires.
        seen = _SPARKRUN_TRACE["seen"]
        count = seen.get(tag, 0) + 1
        seen[tag] = count
        if count > 2:
            return
        # max() carries NaN and inf through, so one reduction is the check.
        peak_tensor = value.detach()
        if peak_tensor.dtype in (torch.float8_e4m3fn, torch.float8_e5m2):
            peak_tensor = peak_tensor.float()
        peak = float(peak_tensor.abs().max())
        _sparkrun_emit(
            f"sparkrun nan-trace {tag}#{count} "
            f"finite={math.isfinite(peak)} max|x|={peak}"
        )

    def hook(tag):
        def report_one(module, args, output):
            report(tag, output)

        return report_one

    def report_count(tag, count, total):
        seen = _SPARKRUN_TRACE["seen"]
        occurrence = seen.get(tag, 0) + 1
        seen[tag] = occurrence
        if occurrence > 2:
            return
        _sparkrun_emit(
            f"sparkrun nan-trace {tag}#{occurrence} zero_rows={count}/{total}"
        )

    def layer_hook(index):
        # A forward hook that returns anything would replace the module's
        # output; the decoder layer returns (hidden_states, residual).
        def report_layer(module, args, output):
            report(f"layer {index} hidden", output[0])
            report(f"layer {index} residual", output[1])

        return report_layer

    if not isinstance(model.embed_tokens, PPMissingLayer):
        model.embed_tokens.register_forward_hook(hook("embed"))
    for index, layer in enumerate(model.layers):
        layer.register_forward_hook(layer_hook(index))
        attn = getattr(layer, "self_attn", None)
        if attn is None or isinstance(attn, PPMissingLayer):
            continue
        for kind, module in (("qkv", attn.qkv_proj), ("attn", attn.attn)):
            module.register_forward_hook(hook(f"layer {index} {kind}"))
        if index > 1:
            continue
        # Layer 0 is the dense FP8 MLP (moe_layer_freq[0] = 0); split its
        # add-norm and its two GEMMs so a NaN names the kernel that made it.
        norm_in = getattr(layer, "input_layernorm", None)
        if norm_in is not None:
            norm_in.register_forward_hook(hook(f"l{index} in_norm"))
        norm_post = getattr(layer, "post_attention_layernorm", None)
        if norm_post is not None:
            norm_post.register_forward_hook(hook(f"l{index} post_norm"))
        mlp = getattr(layer, "mlp", None)
        if mlp is not None:

            def mlp_pre(module, args, index=index):
                value = args[0] if args else None
                report(f"l{index} mlp_in", value)
                if torch.is_tensor(value) and value.numel() and value.dim() > 1:
                    rows = value.detach().abs().amax(dim=-1)
                    report_count(
                        f"l{index} mlp_in_zero_rows",
                        int((rows == 0).sum()),
                        int(rows.numel()),
                    )
                if index == 0:
                    # The loaded tensors themselves: gate_up is the GEMM that
                    # first goes inf, so its weight and block scales decide
                    # whether the loader or the kernel is at fault.
                    for proj in ("gate_up_proj", "down_proj"):
                        sub = getattr(module, proj, None)
                        if sub is None:
                            continue
                        for pname, param in sub.named_parameters():
                            report(f"l0 {proj}.{pname}", param)

            mlp.register_forward_pre_hook(mlp_pre)
            mlp.register_forward_hook(hook(f"l{index} mlp_out"))
            for kind, module in (
                ("gate_up", getattr(mlp, "gate_up_proj", None)),
                ("act", getattr(mlp, "act_fn", None)),
                ("down", getattr(mlp, "down_proj", None)),
            ):
                if module is not None:
                    module.register_forward_hook(hook(f"l{index} {kind}"))
    if not isinstance(model.norm, PPMissingLayer):
        model.norm.register_forward_hook(hook("norm"))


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

OLD_INIT = '''\
        if get_pp_group().is_last_rank:
            self.norm = RMSNorm(config.hidden_size, eps=config.layernorm_epsilon)
        else:
            self.norm = PPMissingLayer()
'''

NEW_INIT = '''\
        if get_pp_group().is_last_rank:
            self.norm = RMSNorm(config.hidden_size, eps=config.layernorm_epsilon)
        else:
            self.norm = PPMissingLayer()
        _sparkrun_nan_trace(self)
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
    if src.count(OLD_INIT) != 1:
        raise LookupError(
            f"__init__ anchor matched {src.count(OLD_INIT)} time(s), expected 1"
        )
    return (
        src.replace(OLD_CLASS, NEW_CLASS)
        .replace(OLD_CALL, NEW_CALL)
        .replace(OLD_INIT, NEW_INIT)
    )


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
