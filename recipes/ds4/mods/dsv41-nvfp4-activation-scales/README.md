# dsv41-nvfp4-activation-scales

Maps the DeepSeek-V4.1-Flash-1017 **ModelOpt NVFP4** checkpoint's routed-expert
activation scales onto the parameters vLLM registers, in place, before
`vllm serve` runs. Run it on every rank (sparkrun applies mods per node).

| | |
|:--|:--|
| Checkpoint | `nvidia/DeepSeek-V4.1-Flash-1017-NVFP4` @ `3ae9c0d3fbbea5370bd06e679d22044db15883f1` |
| Failure it fixes | `KeyError` on `layers.N.ffn.experts.routed_experts.w13_input_scale` in `models/deepseek_v4*/nvidia/model.py:load_weights`; EngineCore never starts |
| Provenance | `attic/ds4/mods/mount-dsv41-exl3-patches/files/weight_utils.py:1529` (the `w13_input_scale`/`w2_input_scale` suffix mapping) and `.../dsv4_nvidia_model.py:1601` (the unguarded `params_dict[name_mapped]`) |
| Applied by | recipe `mods:` entry; also baked by `recipes/ds4/Dockerfile.dsv41-nvfp4-scales` |

## Why it exists

The checkpoint quantizes routed experts with ModelOpt NVFP4: one E4M3 scale per
16 values, one FP32 global scale, and a calibrated FP32 `input_scale` per
projection (`w13_input_scale` for fused gate/up, `w2_input_scale` for down).
Those tensors are what make the expert GEMMs W4A4; dropping or skipping them
changes the numerics, so this mod never skips them.

vLLM registers expert parameters on the MoERunner's `routed_experts` child
(`.experts.routed_experts.w13_input_scale`). When the b12x loader routes no
shard and falls back to the HF loader, that loader looks the checkpoint key up
under the plain `.experts.` name and raises `KeyError`. A second, independent
blocker was measured on the same attempts: EngineCore resolved
`deepseek_v41_fp8` although the serve line requested `modelopt_mixed`, which
selects a MoE backend that registers no per-expert activation scales. The
recipe now passes `--quantization modelopt_mixed --load-format b12x
--moe-backend b12x` explicitly; the boot receipt must show both in
`launch.log` (performance-gate acceptance #4).

## Mechanics (fail-closed, idempotent)

`patch_nvfp4_scales.py` is a **surgical anchored patch, not a file
replacement**: the b12x image carries its own fork edits, and reverting them to
a sibling image's whole files would trade one dead boot for another.

1. `model_executor/model_loader/weight_utils.py`: add `w13_input_scale` and
   `w2_input_scale` to `expert_param_suffixes`, so the image's own
   `maybe_remap_moe_expert_param_name` treats the scales as expert parameters.
   Best-effort: a newer loader that moved the reroute warns instead of dying.
2. `models/deepseek_v4_1/nvidia/model.py` or
   `models/deepseek_v4/nvidia/model.py`: inside the expert branch of
   `load_weights`, rewrite a plain `.experts.` key to
   `.experts.routed_experts.` when that parameter is registered, and replace
   the unguarded `params_dict[name_mapped]` with a lookup that retries the
   `routed_experts` insertion on the mapped name itself (the precedent at
   `recipes/explore/mods/hy4-sm121-patch/patch/model.py:248-259`) and raises,
   naming the tensor, when no parameter exists. The retry is limited to
   `*_input_scale` leaves; weights keep resolving through the image's own
   expert mapping.

An image may ship both model trees; only the file whose anchors match the
measured loader is patched, the sibling is skipped with its counts logged, and
at least one installed loader must carry the marker or the mod dies. Every
written file is `py_compile`d, and a second run is a no-op (the marker in the
installed text is the idempotence key).

## Knobs

None. `MOD_TIMEOUT`, `MOD_CACHEDIR`, `MOD_LOGDIR` come from the shared harness.

## Caveat

The anchors are the b12x loader as measured on 2026-12-08
(`launch.log:162`). If the image's loader changes shape, the patcher logs the
anchor counts and refuses rather than guessing: re-derive from the new
`launch.log`. The mod proves the mapping is registered; it does not by itself
prove W4A4 accuracy — that is the performance gate's quality payload.
