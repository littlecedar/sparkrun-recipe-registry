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
# Fail-closed: the patch script refuses to write unless its anchor matches
# exactly once, and it compiles the patched module before replacing it. A
# refused launch here means the image is no longer the build this patch was
# made against; re-anchor rather than editing the recipe.
#
# Cache ownership: the mod only writes into site-packages (image-owned, and the
# serve user only reads it), so no /cache/runtime reown is needed. `python3 -B`
# everywhere keeps a root-owned __pycache__ entry from landing in the image.

set -euo pipefail

MOD_NAME="vllm-fused-qkv-per-shard-scale"
MOD_DESCRIPTION="Load a fused-on-disk NVFP4 qkv_proj's per-shard global scales"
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

log "applying the fused per-tensor-scale patch"
"${PYTHON}" -B "${MOD_DIR}/patch-fused-qkv-per-shard-scale.py" \
  || die "patch refused; the image's vLLM linear.py is not the pinned build"

# The patch script resolves the same file it wrote; assert the outcome from
# outside so a silent no-op cannot pass as success.
TARGET="${SITE}/vllm/model_executor/layers/linear.py"
[[ -f "${TARGET}" ]] || die "patched target missing: ${TARGET}"
grep -F -q 'sparkrun: one scale per fused partition' "${TARGET}" \
  || die "patch marker absent from ${TARGET}"
grep -F -q 'loaded_weight[idx : idx + 1] if per_shard else loaded_weight' "${TARGET}" \
  || die "per-shard scale indexing absent from ${TARGET}"

log "${MOD_NAME} done"
