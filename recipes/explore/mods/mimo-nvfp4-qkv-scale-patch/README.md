# `mimo-nvfp4-qkv-scale-patch`

Patch the pinned vLLM nightly's fused QKV weight loader in-container so
`nvidia/MiMo-V2.6-Flash-RL-NVFP4` can load its per-partition scales, then serve at
TP=2 on two DGX Sparks.

## Why a mod, not an image

The defect is one branch in `QKVParallelLinear.weight_loader_v2`
(`vllm/model_executor/layers/linear.py`) at the pinned build
(`vllm/vllm-openai:nightly@sha256:7678c1f0…`, vLLM
`0.35.0rc1.dev499+gf07ca0633`); upstream main carries the same broadcast, so no
pin bump fixes it and a rebuild would only carry the same line. The checkpoint's
`qkv_proj.input_scale` / `qkv_proj.weight_scale_2` are `[3]` tensors — one scale
per logical Q/K/V partition — and the stock branch hands the whole tensor to
every slot, where `PerTensorScaleParameter._load_into_shard_id`
(`parameter.py:280`) asserts `loaded_weight.shape[0] == 1`. Both ranks die during
weight load (observed 2026-12-08 on `run-12fcb773b6fc`, Node-32/33 serve logs),
so the endpoint never boots. Quantization was already resolved correctly
(`qkv_proj` → FlashInferCutlassNvFp4, layer-0 MLP → DeepGemmFp8, the rest BF16),
which is why `--quantization modelopt` and the serve-line knobs are not involved.

## What it does

Resolves vLLM's purelib with `sysconfig` (no `import vllm`), then replaces
exactly one anchored block with:

```python
per_partition = (
    loaded_weight.dim() > 0
    and loaded_weight.shape[0] == param.data.shape[0]
    and param.data.shape[0] > 1
)
for idx in range(param.data.shape[0]):
    slot_weight = loaded_weight[idx] if per_partition else loaded_weight
    param.load_qkv_weight(loaded_weight=slot_weight, shard_id=idx)
```

A `[3]` fused scale is routed per slot; a scalar or `[1]` scale keeps the
original broadcast (Phi-3's fused-on-disk case). Nothing else in
`weight_loader_v2` changes.

## Fail-closed contract

Nothing is written until all of these hold; any miss exits non-zero and tears
down the pre-exec:

- the target file exists at `$V/model_executor/layers/linear.py` (`$V` is
  `sysconfig.get_paths()["purelib"]/vllm`, overridable with
  `VLLM_PACKAGE_ROOT` for tests);
- the stock anchor occurs exactly once (missing **and** duplicated both abort);
- the patch marker occurs nowhere (a marker with the anchor still present is a
  partial state and aborts);
- the replacement compiles with `compile()` before the atomic rename, the file
  mode is preserved, and the post-write read-back still has no anchor and
  exactly one marker.

A second run logs `already patched; nothing to do` and exits 0 without touching
the file. `python3 -B` and in-process `compile()` keep `__pycache__` out of a
root-owned site-packages for the uid-1000 serve user.

## Known limit

The anchor is pinned to the f07ca0633 text. A re-pinned vLLM that reworks this
branch fails the launch loudly instead of booting with the broadcast bug; re-read
the upstream function and re-derive the anchor rather than widening the match.

## Guard

`tests/test_mimo_nvfp4_qkv_scale_patch.py` drives this script against a fake vLLM
tree: `[3]` scale fills slots 0/1/2, scalar and `[1]` scales broadcast, the
second run is a no-op, and a missing or duplicated anchor exits non-zero.
