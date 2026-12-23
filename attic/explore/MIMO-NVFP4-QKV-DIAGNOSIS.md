# MiMo-V2.6-Flash-RL NVFP4 qkv diagnosis

Model: `nvidia/MiMo-V2.6-Flash-RL-NVFP4` @ `a8e51405a16b441ff0a08ef272ec6256d6ac822a`
Failing arm: `item-5fccc968600a`, receipt `run-11231d6345bc`
Serve build: vLLM `0.35.0rc1.dev499+gf07ca0633`

## Symptom

The serve boots (TTR 750.9 s, `/v1/models` passes, startup forwards finite and
nonzero through layer 47), but every completion is a 4096-token full-width-comma
string or empty with `finish_reason=length`, at temperature 0, on every quality
axis. llama-benchy stops in 4.6 s on its coherence check. That is a
content-side, deterministic load-transform defect, not NaN, not a sampling or
reasoning-channel artifact.

## Ruled out: per-partition scale collapse

The earlier hypothesis was that the mod hands vLLM a fused qkv whose
`weight_scale_2`/`input_scale` are `F32 [3]` and lets `KNvfp4*.process()`
reduce them with `.max()`, silently rescaling two of three partitions.

At the exact serve build, `models/.../modelopt.py` f07ca0633:2634-2650 warns
when `torch.unique(weight_scale_2).numel() != 1`, and :2668-2684 does the same
for `input_scale`. Neither warning appears in either worker log, although all
48 `qkv_proj` select `FlashInferCutlassNvFp4LinearKernel` and therefore run
`process()`. The mod indexes each checkpoint slot into its own parameter slot,
so equal final values mean the checkpoint's three [3] slots are equal and
`.max()` returns that same value. There is no collapse to audit, and no
BF16-vs-NVFP4 dequant audit is warranted. The planned audit also cannot run as
written: the base repo is an FP8 block checkpoint with one fused
`qkv_proj.weight` + `weight_scale_inv` per layer, not separate q/k/v tensors.

## Measured defect: qkv chunk geometry

The checkpoint's fused qkv is pre-sharded for
`ckpt_tp = config.num_key_value_heads = 4` contiguous
`[Q_i | K_i | V_i]` chunks (the same layout `mimo_v2.py:_shard_fp8_qkv_proj`
f07ca0633:594-607 documents for FP8). The failing patch grouped SWA layers at
`attn.total_num_kv_heads` (8), producing 8 groups of
`[1536 Q | 192 K | 128 V]` = 14848 rows. That total equals 4 x 3712, so the
fail-closed row-count check passed, but the permutation is wrong on 39 of 48
layers; GA layers match only because their KV total equals the checkpoint shard
count.

Measured on the checkpoint, per-row mean E4M3 block scale folded at the chunk
period (`F` = between-segment / within-segment variance):

| layer | type | chunk rows | folded period | F | Q | K | V |
|---|---|---|---|---|---|---|---|
| 0 | GA | 3392 | 3392 | 12.8 | 3.50 | 14.88 | 0.84 |
| 0 | GA | — | 6784 / 4096 / 1024 | 0.11 / 0.09 / 0.60 | | | |
| 1 | SWA | 3712 | 1856 (half-period alias) | 3.45 | 14.06 | 16.29 | 17.21 |

Four chunks fit both layers: GA `4 x [3072 Q | 192 K | 128 V]` = 13568; SWA
`4 x [3072 Q | 384 K | 256 V]` = 14848. A 1856 fundamental period would score
as cleanly as layer 0; 1856 is half of 3712 and aliases two KV heads per fold.
For contrast, the 8-group sectioned fold of layer 1 raises within-segment
variance instead of separating Q/K/V.

## Primary defect and fix site

One defect: `_sparkrun_nvfp4_sectioned_qkv` in
`recipes/explore/mods/vllm-fused-qkv-per-shard-scale/patch-nvfp4-fused-qkv-rows.py`
groups by the layer's `total_num_kv_heads` instead of the checkpoint shard
count. Corrected to:

```python
groups = model.config.num_key_value_heads          # 4, the checkpoint ckpt_tp
q_rows = attn.total_num_heads // groups * attn.head_dim
k_rows = attn.total_num_kv_heads // groups * attn.head_dim
v_rows = attn.total_num_kv_heads // groups * attn.v_head_dim
```

With `num_attention_heads=64`, `head_dim=192`, `v_head_dim=128`, this yields
3072/192/128 rows per chunk on GA and 3072/384/256 on SWA. The fail-closed row
check and the identical `index_select` on `qkv_proj.weight` and
`qkv_proj.weight_scale` are kept; the three global scales stay per q/k/v, so no
scale rewrite is needed.

The same change lands in the repo mod, which previously carried only the
per-shard-scale patch: `patch-nvfp4-fused-qkv-rows.py`,
`patch-mimo-dense-fp8-bf16.py` and the extended `run.sh` are now committed.

The dense block-FP8 -> bf16 patch is separately required, not the residual
defect: layer-0 MLP weights are `float8_e4m3fn` with `weight_scale_inv`
(32,128), and without excluding them from the per-tensor FP8 path the +FLT_MAX
sentinel overflows gate_up to inf. Keep it.

## Next step

Rerun the same 2-node quality arm without the diagnostic env
(`SPARKRUN_NAN_TRACE`, `--enforce-eager` removed); the serving recipe and
quantization flag are unchanged. The row reorder is the only serving-behavior
change in this support item.
