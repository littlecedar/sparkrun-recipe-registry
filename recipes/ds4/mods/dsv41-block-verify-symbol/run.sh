#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Retarget the aneda adapter's block-verification probability builder to the
# name this engine tree ships.
#
# The pinned image's adapter (`/opt/dsv41/adapter/block_verify.py:106`) calls
# `dflash_utils.build_dflash_verify_target_probs`, but the da64c5cb tree ships
# the same function as `build_speculative_verify_target_probs`. Measured
# 2026-12-01 against `dsv41-4x-spark:canary-roce` (old) and the pinned aneda
# image (new): the two definitions are byte-identical after the name, including
# the signature and the `(bs, draft_token_num, -1)` return view, so this is a
# symbol retarget, not a behavior port.
#
# Fail closed: the mod aborts the launch unless the engine defines the new name
# and the adapter calls the old one (or already calls the new one). The image is
# digest-pinned; a re-pin that changes either side must fail loudly instead of
# booting an adapter that dies on the first multi-token decode after a long
# prompt.
#
# One image file is edited (`block_verify.py`), and only its symbol name. The
# container runs as root, so the write is available; the image is replaced per
# boot, so the edit never travels and nothing else in the tree is touched.

set -euo pipefail

MOD_NAME="dsv41-block-verify-symbol"
MOD_DESCRIPTION="Retarget the aneda block-verify adapter to the engine tree's build_speculative_verify_target_probs"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"

# The adapter is baked at this path and imported by the adapter's own
# sitecustomize; the engine file is the tree the error trace resolves.
TARGET="/opt/dsv41/adapter/block_verify.py"
ENGINE="/sgl-workspace/sglang/python/sglang/srt/speculative/dflash_utils.py"
OLD="build_dflash_verify_target_probs"
NEW="build_speculative_verify_target_probs"

log() {
  printf '%s [%s] %s\n' "$(date -u +%FT%TZ)" "${MOD_NAME}" "${*}"
}

die() {
  log "FATAL: ${*}"
  exit 1
}

mkdir -p "${LOGDIR}"
exec >> "${LOGDIR}/${MOD_NAME}.log" 2>&1
log "starting: ${MOD_DESCRIPTION}"
log "TARGET=${TARGET}"
log "ENGINE=${ENGINE}"

[[ -f "${TARGET}" ]] || die "adapter ${TARGET} not found -- wrong image?"
[[ -f "${ENGINE}" ]] || die "engine ${ENGINE} not found -- wrong image?"

old_count="$(grep -cF -- "${OLD}" "${TARGET}" || true)"
new_count="$(grep -cF -- "${NEW}" "${TARGET}" || true)"
engine_def="$(grep -cE "^def ${NEW}\\(" "${ENGINE}" || true)"
log "adapter: ${old_count} x ${OLD}, ${new_count} x ${NEW}; engine definitions of ${NEW}: ${engine_def}"

if [[ "${old_count}" -eq 0 ]]; then
  # Idempotent: an adapter that already calls the new name needs nothing.
  [[ "${new_count}" -ge 1 ]] || die "neither ${OLD} nor ${NEW} is in ${TARGET}; the adapter no longer calls this builder -- refusing to guess"
  log "already retargeted (adapter calls ${NEW}); nothing to do"
  exit 0
fi
[[ "${engine_def}" -ge 1 ]] || die "engine does not define ${NEW} in ${ENGINE} -- refusing to retarget"

log "replacing ${old_count} occurrence(s) in ${TARGET}:"
grep -nF -- "${OLD}" "${TARGET}" | while IFS= read -r line; do
  log "  ${line}"
done

python3 -B - "${TARGET}" "${OLD}" "${NEW}" <<'PY'
import sys

path, old, new = sys.argv[1:4]
with open(path, encoding="utf-8") as handle:
    text = handle.read()
count = text.count(old)
if count == 0:
    raise SystemExit(f"{old} vanished between the shell probe and the rewrite; refusing")
with open(path, "w", encoding="utf-8") as handle:
    handle.write(text.replace(old, new))
print(f"rewrote {count} occurrence(s) of {old} -> {new}")
PY

grep -qF -- "${OLD}" "${TARGET}" && die "old symbol still present after the rewrite"
grep -qF -- "${NEW}" "${TARGET}" || die "new symbol missing after the rewrite"
"python3" -B -c 'import sys; compile(open(sys.argv[1], encoding="utf-8").read(), sys.argv[1], "exec")' "${TARGET}" \
  || die "rewritten ${TARGET} does not compile"
log "done: ${TARGET} now calls ${NEW}"
