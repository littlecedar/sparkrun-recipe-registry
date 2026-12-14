#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Let a fused-on-disk NVFP4 qkv_proj load its per-shard global scales.
#
# Why a mod and not an image: vllm/vllm-openai:nightly is upstream, and the
# defect is upstream's -- `QKVParallelLinear.weight_loader_v2` assumes a fused
# checkpoint carries ONE per-tensor scale, while ModelOpt's NVFP4 scheme
# registers `weight_scale_2` and `input_scale` with one slot per fused partition
# and reduces them with `.max()` after load. MiMo-V2.6-Flash-RL-NVFP4 ships the
# per-shard form (F32 [3] over a fused U8 [14848, 2048] weight), so the load dies
# in `PerTensorScaleParameter._load_into_shard_id`:
#
#     assert loaded_weight.shape[0] == 1
#     AssertionError     (parameter.py:287, via linear.py:1258)
#
# The image's linear.py was byte-identical to vllm-project/vllm main on
# 2026-12-08 (md5 5172202ffa3be9e13b1d027b9e440152), so there is no newer
# nightly to repin to; the patch script carries the full finding.
#
# A second upstream defect lives in the same load path, and the first one hid
# it: MiMo's `fused_qkv` checkpoint stores the fused projection as
# ckpt_tp = config.num_key_value_heads (4) contiguous [Q_i | K_i | V_i]
# chunks, ModelOpt keeps that row order, and `QKVParallelLinear` narrows a
# fused tensor into [Q | K | V] sections. Row 0 of q is fine and every later
# section is somebody else's rows, so the partition scales this mod routes
# never reach the partition they belong to and the serve emits one token
# forever. `mimo_v2.py` re-orders the same layout for fp8
# (`_shard_fp8_qkv_proj`); nothing does it for NVFP4. Grouping at the layer's
# own total_num_kv_heads happens to fit the GA row count too but scrambles
# every SWA layer, whose hybrid total differs from the checkpoint shard count.
# Measured on the checkpoint, per-row mean E4M3 block scale folded at the
# group period: layer 0 (GA) period 3392 -> Q 3.50 | K 14.88 | V 0.84 (F=12.8;
# the sectioned period scores 0.09), layer 1 (SWA) period 3712, whose
# half-period 1856 aliases two KV heads (F=3.45).
# The second patch script permutes whole rows, and their 16-wide block scales
# with them, into the sectioned order before the stock loader slices them.
#
# Fail-closed: the patch scripts refuse to write unless their anchors match
# exactly once, a qkv_proj whose row count does not fit the group geometry
# raises, and each patched module is compiled before it is written. A refused
# launch here means the image is no longer the build these patches were made
# against; re-anchor rather than editing the recipe.
#
# Cache ownership: the mod only writes into site-packages (image-owned, and the
# serve user only reads it), so no /cache/runtime reown is needed. `python3 -B`
# everywhere keeps a root-owned __pycache__ entry from landing in the image.

set -euo pipefail

MOD_NAME="vllm-fused-qkv-per-shard-scale"
MOD_DESCRIPTION="Load MiMo's NVFP4 qkv (per-shard scales, KV-chunk rows) and dense block-FP8 MLP as bf16"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"
MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
PYTHON="${PYTHON:-python3}"

log() {
  printf '%s [%s] %s\n' "$(date -u +%FT%TZ)" "${MOD_NAME}" "${*}"
}

die() {
  log "FATAL: ${*}"
  exit 1
}

if mkdir -p "${LOGDIR}" 2>/dev/null; then
  exec >>"${LOGDIR}/${MOD_NAME}.log" 2>&1
fi

log "${MOD_NAME} starting: ${MOD_DESCRIPTION}"

SITE="$("${PYTHON}" -B -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
  || die "cannot read sysconfig purelib with ${PYTHON}"
log "site=${SITE}"

# vLLM spawns EngineCore and the workers with a filtered environment, so the
# container's SPARKRUN_NAN_TRACE never reaches them; drop a marker file they
# can see, and clear it on every non-diagnostic boot.
if [[ "${SPARKRUN_NAN_TRACE:-}" == "1" ]]; then
  mkdir -p /cache/runtime
  : > /cache/runtime/nan-trace
  log "nan-trace marker set at /cache/runtime/nan-trace"
else
  rm -f /cache/runtime/nan-trace
fi

log "applying the fused per-tensor-scale patch"
"${PYTHON}" -B "${MOD_DIR}/patch-fused-qkv-per-shard-scale.py" \
  || die "patch refused; the image's vLLM linear.py is not the pinned build"

log "applying the NVFP4 chunked-qkv row patch"
"${PYTHON}" -B "${MOD_DIR}/patch-nvfp4-fused-qkv-rows.py" \
  || die "patch refused; the image's vLLM mimo_v2.py is not the pinned build"

log "applying the dense block-FP8 -> bf16 patch"
"${PYTHON}" -B "${MOD_DIR}/patch-mimo-dense-fp8-bf16.py" \
  || die "patch refused; the image's vLLM modelopt.py/mimo_v2.py is not the pinned build"

# The patch script resolves the same file it wrote; assert the outcome from
# outside so a silent no-op cannot pass as success.
TARGET="${SITE}/vllm/model_executor/layers/linear.py"
[[ -f "${TARGET}" ]] || die "patched target missing: ${TARGET}"
grep -F -q 'sparkrun: one scale per fused partition' "${TARGET}" \
  || die "patch marker absent from ${TARGET}"
grep -F -q 'loaded_weight[idx : idx + 1] if per_shard else loaded_weight' "${TARGET}" \
  || die "per-shard scale indexing absent from ${TARGET}"

MIMO="${SITE}/vllm/model_executor/models/mimo_v2.py"
[[ -f "${MIMO}" ]] || die "patched target missing: ${MIMO}"
grep -F -q 'sparkrun: nvfp4 chunked qkv rows' "${MIMO}" \
  || die "chunked-qkv marker absent from ${MIMO}"
grep -F -q 'reordered = _sparkrun_nvfp4_sectioned_qkv(loaded_weight, name, self)' "${MIMO}" \
  || die "chunked-qkv call site absent from ${MIMO}"
grep -F -q '_sparkrun_nan_trace(self)' "${MIMO}" \
  || die "nan-trace call site absent from ${MIMO}"
grep -F -q 'sparkrun: dense block-fp8 mlp as bf16' "${MIMO}" \
  || die "dense bf16 marker absent from ${MIMO}"
grep -F -q '_sparkrun_dense_mlp_load(loaded_weight, name, self)' "${MIMO}" \
  || die "dense bf16 call site absent from ${MIMO}"

QUANT="${SITE}/vllm/model_executor/layers/quantization/modelopt.py"
[[ -f "${QUANT}" ]] || die "patched target missing: ${QUANT}"
grep -F -q 'sparkrun: exclude block-fp8 linears' "${QUANT}" \
  || die "block-fp8 exclude marker absent from ${QUANT}"
grep -F -q '_sparkrun_block_fp8_linear_excludes(quantized_layers)' "${QUANT}" \
  || die "block-fp8 exclude call absent from ${QUANT}"

log "${MOD_NAME} done"
