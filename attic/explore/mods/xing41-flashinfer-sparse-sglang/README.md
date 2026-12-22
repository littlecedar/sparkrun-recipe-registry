# xing41-flashinfer-sparse-sglang

Route arm for `recipes/explore/xing4.1-preview-285b-a17b-nvfp4-tp4-sglang.yaml`.

## Why

The pinned nightly (`lmsysorg/sglang:nightly-dev-cu13-20261110-4a5c6b8f`,
FlashInfer 0.7.3) resolves DSA prefill=decode=`trtllm` for every `sm>=10`
(`arg_groups/overrides.py::_dsa_split_backend_resolution`), and
`dsa_backend.py::_forward_trtllm` hardcodes `backend="trtllm-gen"`. The
trtllm-gen FMHA cubins in that FlashInfer build cover SM100/103 only, so the
first decode CUDA-graph capture on GB10 (sm_121) dies:

```text
TllmGenFmhaRunner ... fmhaRunner.cuh:37: Unsupported architecture
```

The process then exits and the watchdog records sigquit (exit 137 is teardown,
not OOM: the KV pool was allocated with headroom left).

No stock DSA decode alternative covers this class on sm_121: `triton` is
rejected pre-launch outside ROCm, `triton_sparse_mla` is prefill-only,
`flashmla_*`/`fa3` are Hopper, and `flashinfer_sparse_mla` is gated to GLM.

The same image already ships the SM120/121 packed sparse-MLA kernel
(`flashinfer.mla._sparse_mla_sm120`, `@supported_compute_capability([120, 121])`,
656 B/token at d_qk 576), and the sister mod
`mods/ernie55-flashinfer-sparse-sglang` boots it here with an fp8 pool.
Xing4.1 is `DeepseekV32ForCausalLM` with the same packed DSA cache shape, so
the only gap is the arch whitelist.

## What it patches

One site in `sglang/kernels/ops/attention/flash_mla_sm120.py`:
`_validate_flashinfer_sparse_mla_backend` (the check that allocates the sparse
workspace) admits only GLM via `is_glm_sm12_fp8`. The patch inserts a narrow
early return ahead of that check:

```python
is_xing41_sm12_fp8 = (
    model_arch == "DeepseekV32ForCausalLM"
    and device_sm_major == 12
    and kv_cache_dtype == torch.float8_e4m3fn
    and not _is_hip
)
if is_xing41_sm12_fp8:
    return True
```

SM100/103, non-fp8 boots and every other arch keep the original expression
byte for byte. The checkpoint config has no `add_full_attention_sink_bias`, so
`dsa_backend.py`'s sink gate is deliberately left untouched.

The recipe sets the routing explicitly:

```text
--kv-cache-dtype fp8_e4m3
--dsa-prefill-backend flashinfer_sparse_mla
--dsa-decode-backend flashinfer_sparse_mla
```

Both DSA paths are pinned to the FlashInfer kernel so no `trtllm-gen` call
survives. The fp8 KV dtype is what the failing boot already resolved to; it is
named explicitly so the whitelist condition and the envelope check are
deterministic.

## Fail-closed contract

`apply-xing41-flashinfer-sparse-patch.py` requires its anchor exactly once (or
already patched) and compiles the result before writing; a miss aborts and
writes nothing. `verify-xing41-flashinfer-sparse.py` then fails the launch
unless all of these hold, GPU-less:

1. the marker and the `is_xing41_sm12_fp8` early return are both present;
2. calling the patched whitelist with `DeepseekV32ForCausalLM`, sm major 12,
   fp8_e4m3 KV and both impls `flashinfer_sparse_mla` returns true;
3. the same call with bf16 KV returns false (the unchanged non-fp8 gate);
4. FlashInfer exposes the `glm_nsa`/`dsv3_2` configs at d_qk 576 and
   656 B/token, and `supports_decode(num_heads=32, topk=2048,
   page_block_size=64)` accepts TP=4.

Shape source: pinned checkpoint `config.json` — `num_attention_heads` 128
across TP=4 => 32 heads per rank, `index_topk` 2048 (no sliding window in this
DSA config), `kv_lora_rank` 512 + `qk_rope_head_dim` 64 => d_qk 576.

## What this mod does not prove

- That the kernel's logits match the trtllm-gen reference. The source
  performance assessment must measure throughput plus a quality/needle cell; a
  clean boot is not a logits verdict.
- That the non-GLM admission is accepted by the decode dispatcher. If the
  launch is refused after this patch, capture the exact refusal line and fall
  fall back to the vLLM TP2/131k carrier (`Dockerfile.xing4.1-vllm`,
  `attic/explore/zz-xing4.1-preview-nvfp4-vllm-tp2.yaml`) rather than booting blind again.
- Anything about a different image. Do not bump the container pin: the upstream
  `backend="auto"` change is still unmerged, and the ds4 trtllm image records
  the same SM121 refusal.

## Boot discipline

The mod only writes the one patched file inside the disposable container;
nothing is committed to the registry from here. Boot it by recipe path and
keep the fleet's `MemAvailable` stop rule untouched. A refused launch is a
diagnostic: read `/cache/runtime/modlogs/xing41-flashinfer-sparse-sglang.log`
and the engine stdout before changing anything.
