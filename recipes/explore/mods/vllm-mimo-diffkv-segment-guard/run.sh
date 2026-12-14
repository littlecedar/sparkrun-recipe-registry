#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Keep DiffKV Triton attention from emitting an exactly-zero output.
#
# Why a mod and not an image: the pinned vllm/vllm-openai:nightly
# (sha256:7678c1f0..., engine 0.35.0rc1.dev499+gf07ca0633) is the newest
# upstream tag that serves MiMo-V2.6-Flash-RL's NVFP4 checkpoint, and the
# fix is still an unmerged upstream PR (vllm-project/vllm#70586). The arm64
# image has no usable FLASH_ATTN_DIFFKV, so sm_121 serves every layer through
# TRITON_ATTN_DIFFKV, whose `kernel_reduce_segments_diffkv` lets an
# empty/unvisited split-KV segment contribute `segm_max = 0.0` to
# `overall_max`. The valid segment's `exp(segm_max - overall_max)` then
# underflows to 0, `overall_expsum` is 0, and the kernel writes EXACTLY ZERO
# attention output at every layer -- which is why every prompt decoded the
# constant token `lock` to the 4096-token limit instead of answering.
#
# The patch script carries the finding, the anchor text and the fail-closed
# contract. Drop this mod once the image carries #70586.
#
# Cache ownership: the mod only writes into site-packages (image-owned, and the
# container is disposable); nothing under /cache is touched.

set -euo pipefail

MOD_NAME="vllm-mimo-diffkv-segment-guard"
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

log "start (python=${PYTHON})"

SITE="$("${PYTHON}" -B -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
  || die "cannot read sysconfig purelib with ${PYTHON}"
log "site=${SITE}"

log "applying the DiffKV empty-segment guard"
"${PYTHON}" -B "${MOD_DIR}/patch-diffkv-segment-guard.py" \
  || die "patch refused; the image's DiffKV attention op is not the pinned build"

# Assert the outcome from outside the patch script so a silent no-op cannot
# pass as success.
TARGET="${SITE}/vllm/v1/attention/ops/triton_unified_attention_diffkv.py"
[[ -f "${TARGET}" ]] || die "patched target missing: ${TARGET}"
grep -F -q 'sparkrun: DiffKV empty-segment guard' "${TARGET}" \
  || die "patch marker absent from ${TARGET}"
grep -F -q 'valid_segment = (' "${TARGET}" \
  || die "empty-segment filter absent from ${TARGET}"
grep -F -q 'if seq_len <= 0:' "${TARGET}" \
  || die "graph-padding guard absent from ${TARGET}"
grep -F -q 'use_3d = False' "${TARGET}" \
  || die "forced 2D dispatch absent from ${TARGET}"

log "${MOD_NAME} done"
