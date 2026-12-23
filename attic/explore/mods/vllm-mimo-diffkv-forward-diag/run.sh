#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Instrument the DiffKV attention forward on every rank.
#
# The defect under investigation is an attention output of exactly 0.0 with
# finite qkv at every traced layer. The three fixes tried so far (empty-segment
# guard, KV-cache layout, backend override/degrade) were each disproved against
# the pinned engine, so this hook changes no arithmetic: it patches
# `triton_attn_diffkv.py` with a bounded, read-only probe that prints the
# metadata, cache shape/strides, packed-V absmax and pre/post output absmax
# into the serving process stream, which the support harvest captures.
#
# Cache ownership: the mod only writes into site-packages (image-owned, and the
# container is disposable); nothing under /cache is touched.

set -euo pipefail

MOD_NAME="vllm-mimo-diffkv-forward-diag"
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

log "applying the DiffKV forward diagnostic"
"${PYTHON}" -B "${MOD_DIR}/patch-diffkv-forward-diag.py" \
  || die "patch refused; the image's DiffKV attention backend is not the pinned build"

# Assert the outcome from outside the patch script so a silent no-op cannot
# pass as success.
TARGET="${SITE}/vllm/v1/attention/backends/triton_attn_diffkv.py"
[[ -f "${TARGET}" ]] || die "patched target missing: ${TARGET}"
grep -F -q 'sparkrun: DiffKV forward diagnostic' "${TARGET}" \
  || die "diagnostic marker absent from ${TARGET}"
grep -F -q '_sparkrun_diag_enter(' "${TARGET}" \
  || die "instrumentation enter call absent from ${TARGET}"
grep -F -q '_sparkrun_diag_exit(' "${TARGET}" \
  || die "instrumentation exit call absent from ${TARGET}"

log "${MOD_NAME} done"
