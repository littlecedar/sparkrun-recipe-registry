#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Serve ModelOpt block-FP8 linear layers unquantized, dequantized to bf16.

MiMo-V2.6-Flash-RL-NVFP4 declares its dense MLP layers as ``FP8_PB_WO`` with
``group_size: 128`` (``source_format: mimo_fp8``) and ships block scales named
``...weight_scale_inv`` shaped ``[out/128, in/128]``. vLLM's ModelOpt mixed
config routes every non-MoE ``FP8_PB_WO`` linear to the *per-tensor* FP8
linear method (``fp8_config``), whose ``weight_scale`` parameter has no source
key in this checkpoint, so it keeps its ``+FLT_MAX`` sentinel and the first
GEMM overflows: layer 0's ``gate_up_proj`` output is ``inf``, SiLU turns it
into NaN, and every logit is NaN (the serve answers ``400 ... nan`` to any
logprobs request and emits one token forever).

The fix here is to keep those modules unquantized and dequantize their weights
with the checkpoint's own block scales at load:

* ``modelopt.py``: ``ModelOptMixedPrecisionConfig`` drops the checkpoint's
  ``exclude_modules`` (it passes ``[]``) and never excludes block-FP8 linears.
  Extend ``exclude_modules`` with every non-MTP ``FP8_PB_WO`` linear module,
  so ``get_quant_method`` returns ``UnquantizedLinearMethod`` for it.
* ``mimo_v2.py``: ``MiMoV2Model.load_weights`` runs a custom loop, so vLLM's
  generic rename of ``weight_scale_inv`` never happens for these modules.
  Pair each dense layer's FP8 ``gate_proj``/``up_proj``/``down_proj`` weight
  with its ``weight_scale_inv``, dequantize 128-wide blocks to bfloat16, and
  feed the fused ``gate_up_proj``/``down_proj`` parameter loader.

Measured on nvidia/MiMo-V2.6-Flash-RL-NVFP4 @ a8e51405 (2026-12-08): dense
layer 0 only (``moe_layer_freq[0] = 0``); three tensors, gate_proj
[16384, 4096], up_proj [16384, 4096], down_proj [4096, 16384], 402,653,184
bytes as bf16 (134,217,728 each). Layer 0 is the only dense layer, so the
whole conversion is 383.6 MiB of the 84.34 GiB per-rank weight budget.

Fail-closed: the exclusion list comes from the checkpoint's own
``quantized_layers``; the dequant refuses a scale whose shape does not cover
the weight at 128-element blocks, refuses a non-fp8 weight or a non-bf16
parameter, and raises if the target module still carries any quantized
``weight_scale``/``weight_scale_inv``/``input_scale`` parameter (the sentinel
path is present). A refused launch means the image or checkpoint changed;
re-anchor rather than editing the recipe.
"""

from __future__ import annotations

import importlib.util
import os
import sys

MARKER = "sparkrun: dense block-fp8 mlp as bf16"
QUANT_MARKER = "sparkrun: exclude block-fp8 linears"
MIMO_REL = "model_executor/models/mimo_v2.py"
MODELOPT_REL = "model_executor/layers/quantization/modelopt.py"


HELPER = '''\
_SPARKRUN_DENSE_MLP = {"pending": {}, "layers": None}

_SPARKRUN_DENSE_TARGET = {
    "gate_proj": ("gate_up_proj", 0),
    "up_proj": ("gate_up_proj", 1),
    "down_proj": ("down_proj", None),
}


def _sparkrun_dense_layers(model):
    """Dense (non-MoE) layer indices from the model's moe_layer_freq."""
    if _SPARKRUN_DENSE_MLP["layers"] is None:
        freq = getattr(getattr(model, "config", None), "moe_layer_freq", None)
        if isinstance(freq, (list, tuple)) and freq:
            layers = {index for index, dense in enumerate(freq) if int(dense) == 0}
        else:
            layers = {0}
        if not layers:
            raise ValueError("moe_layer_freq marks no dense layer to unquantize")
        _SPARKRUN_DENSE_MLP["layers"] = layers
    return _SPARKRUN_DENSE_MLP["layers"]


def _sparkrun_dequant_block(weight, scale, block=128):
    """Dequantize an FP8 weight with its block-scale inverse to bfloat16."""
    w = weight.to(torch.float32)
    s = scale.to(torch.float32)
    rows, cols = w.shape
    want = (-(-rows // block), -(-cols // block))
    if tuple(s.shape) != want:
        raise ValueError(
            f"block scale {tuple(s.shape)} does not cover {tuple(w.shape)} "
            f"at {block}-element blocks ({want})"
        )
    full = s.repeat_interleave(block, dim=0).repeat_interleave(block, dim=1)
    return (w * full[:rows, :cols]).to(torch.bfloat16)


def _sparkrun_dense_mlp_load(loaded_weight, name, model):
    """Load a dense MLP FP8 weight as bf16, paired with its block scales.

    {%(marker)s}. Returns True when the tensor was consumed by this helper.
    """
    parts = name.split(".")
    if len(parts) != 5 or parts[0] != "layers" or parts[2] != "mlp":
        return False
    if not parts[1].isdigit():
        return False
    index = int(parts[1])
    if index not in _sparkrun_dense_layers(model):
        return False
    target = _SPARKRUN_DENSE_TARGET.get(parts[3])
    if target is None:
        return False
    kind = parts[4]
    if kind not in ("weight", "weight_scale_inv"):
        return False
    if kind == "weight" and loaded_weight.dtype != torch.float8_e4m3fn:
        return False
    pending = _SPARKRUN_DENSE_MLP["pending"].setdefault(f"{index}.{parts[3]}", {})
    pending[kind] = loaded_weight
    if "weight" not in pending or "weight_scale_inv" not in pending:
        return True
    weight = pending.pop("weight")
    scale = pending.pop("weight_scale_inv")
    fused, shard = target
    module = model.get_submodule(f"layers.{index}.mlp.{fused}")
    for param_name, _param in module.named_parameters(recurse=False):
        if param_name in (
            "weight_scale",
            "weight_scale_inv",
            "input_scale",
            "weight_global_scale",
            "input_global_scale",
        ):
            raise ValueError(
                f"layers.{index}.mlp.{fused} still carries the quantized "
                f"parameter {param_name!r}; the block-FP8 exclude did not "
                "take effect"
            )
    params = dict(model.named_parameters(remove_duplicate=False))
    param_full_name = f"layers.{index}.mlp.{fused}.weight"
    param = params.get(param_full_name)
    if param is None:
        raise ValueError(f"{name}: {param_full_name} is not a model parameter")
    if param.dtype != torch.bfloat16:
        raise ValueError(f"{param_full_name} is {param.dtype}, not bfloat16")
    dequantized = _sparkrun_dequant_block(weight, scale)
    _sparkrun_emit(
        f"sparkrun dense bf16: {name} {tuple(weight.shape)} fp8 + "
        f"{tuple(scale.shape)} block scales -> {tuple(dequantized.shape)} "
        f"bfloat16, {dequantized.numel() * 2} bytes"
    )
    if shard is None:
        param.weight_loader(param, dequantized)
    else:
        # weight_loader_v2 takes the fused shard positionally (no shard_id kw).
        param.weight_loader(param, dequantized, shard)
    return True


'''

QUANT_HELPER = '''\
def _sparkrun_block_fp8_linear_excludes(quantized_layers):
    """Module prefixes whose linear layers must stay unquantized.

    ModelOpt's block-FP8 linear algorithm (``FP8_PB_WO`` / ``FP8_BLOCK_SCALES``)
    has no block-scale parameter on vLLM's non-MoE linear path, so a checkpoint
    that stores ``weight_scale_inv`` leaves the per-tensor ``weight_scale`` at
    its ``+FLT_MAX`` sentinel and the GEMM overflows to inf.
    """
    patterns = []
    for prefix, info in quantized_layers.items():
        algo = str(info.get("quant_algo", "")).upper()
        if algo not in ("FP8_PB_WO", "FP8_BLOCK_SCALES"):
            continue
        if prefix.startswith("mtp.") or ".mtp." in prefix:
            continue
        module, _, leaf = prefix.rpartition(".")
        if leaf not in ("gate_proj", "up_proj", "down_proj", "gate_up_proj"):
            continue
        for name in ("gate_up_proj", "gate_proj", "up_proj", "down_proj"):
            pattern = f"{module}.{name}"
            if pattern not in patterns:
                patterns.append(pattern)
    return patterns


'''

OLD_QUANT_CLASS = '''class ModelOptQuantConfigBase(QuantizationConfig):'''

NEW_QUANT_CLASS = QUANT_HELPER + OLD_QUANT_CLASS

OLD_QUANT_INIT = '''\
        super().__init__(exclude_modules)
        self.kv_cache_quant_method = kv_cache_quant_method
        self.quantized_layers = quantized_layers
'''

NEW_QUANT_INIT = '''\
        super().__init__(exclude_modules)
        self.kv_cache_quant_method = kv_cache_quant_method
        self.quantized_layers = quantized_layers
        # {%(quant_marker)s}: keep ModelOpt block-FP8 linears unquantized.
        self.exclude_modules = list(self.exclude_modules) + (
            _sparkrun_block_fp8_linear_excludes(quantized_layers)
        )
'''

OLD_CLASS = '''\
@support_torch_compile
class MiMoV2Model(nn.Module, EagleModelMixin):
'''

NEW_CLASS = HELPER + OLD_CLASS

OLD_CALL = '''\
            reordered = _sparkrun_nvfp4_sectioned_qkv(loaded_weight, name, self)
            if reordered is not None:
                loaded_weight = reordered
            stacked_matched = False
'''

NEW_CALL = '''\
            reordered = _sparkrun_nvfp4_sectioned_qkv(loaded_weight, name, self)
            if reordered is not None:
                loaded_weight = reordered
            if _sparkrun_dense_mlp_load(loaded_weight, name, self):
                continue
            stacked_matched = False
'''


def die(msg: str) -> NoReturn:
    print(f"patch-mimo-dense-fp8-bf16: ERROR: {msg}")
    sys.exit(1)


def site_path(rel: str) -> str:
    spec = importlib.util.find_spec("vllm")
    if spec is None or not spec.origin:
        die("cannot import vllm; is this the vLLM image?")
    path = os.path.join(os.path.dirname(os.path.realpath(spec.origin)), rel)
    if not os.path.isfile(path):
        die(f"resolved vllm package has no {rel}: {path}")
    return path


def write(path: str, src: str) -> None:
    try:
        compile(src, path, "exec")
    except SyntaxError as exc:
        die(f"patched source failed to compile: {exc}")
    before = os.stat(path)
    tmp = f"{path}.sparkrun.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(src)
    os.chown(tmp, before.st_uid, before.st_gid)
    os.chmod(tmp, before.st_mode & 0o7777)
    os.replace(tmp, path)
    print(f"patched: {path}")


def patch_quant(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    if QUANT_MARKER in src:
        print(f"already patched: {path}")
        return
    for anchor, expected in ((OLD_QUANT_CLASS, 1), (OLD_QUANT_INIT, 1)):
        count = src.count(anchor)
        if count != expected:
            die(f"{path}: anchor matched {count} time(s), expected {expected}")
    out = src.replace(OLD_QUANT_CLASS, NEW_QUANT_CLASS).replace(
        OLD_QUANT_INIT,
        NEW_QUANT_INIT % {"quant_marker": QUANT_MARKER},
    )
    write(path, out)


def patch_mimo(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        src = fh.read()
    if MARKER in src:
        print(f"already patched: {path}")
        return
    for anchor, expected in ((OLD_CLASS, 1), (OLD_CALL, 1)):
        count = src.count(anchor)
        if count != expected:
            die(f"{path}: anchor matched {count} time(s), expected {expected}")
    out = src.replace(OLD_CLASS, NEW_CLASS % {"marker": MARKER}).replace(
        OLD_CALL, NEW_CALL
    )
    write(path, out)


def main() -> int:
    quant_path = site_path(MODELOPT_REL)
    mimo_path = site_path(MIMO_REL)
    print(f"target: {quant_path}")
    print(f"target: {mimo_path}")
    patch_quant(quant_path)
    patch_mimo(mimo_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
