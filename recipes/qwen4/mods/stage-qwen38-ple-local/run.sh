#!/bin/bash
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

#####################################################################
# README
#####################################################################
# Stage the Qwen3.8-Flash-Next PLE n-gram table shards on the node-local
# sparkrun runtime cache and serve a symlink tree over the read-only HF
# snapshot with REAL files only for those table shards.
#
# Why: VLLM_PLE_TABLE_MEMORY=disk reads the table over O_DIRECT/pread on every
# engine step. With /cache/huggingface on BeeGFS those random reads block the
# engine core (2026-11-03 ladder: ttfr 60.5-442.2 s, 40 stall warnings); the
# 2026-10-18 node-local control read 1.1-8.5 s ttfr on the same image and
# checkpoint. This mod copies only the 16 PLE table shards (28.8 GB) into
# /cache/runtime/qwen38-ple-local and symlinks everything else from the snapshot.
#
# Fail-closed:
#  * /cache/runtime must be sparkrun's runtime-cache bind mount (not the container
#    overlay) on a local filesystem (not BeeGFS/NFS/FUSE);
#  * the snapshot must be the pinned revision and pass build_tree.py's config/
#    index coverage gate for every split_ngram_parts weight + weight_scale key;
#  * copies are <file>.partial + size check + atomic rename, stamped outside the
#    tree; any rejection exits non-zero so the launch stops rather than silently
#    falling back to the BeeGFS snapshot.
#####################################################################

#####################################################################
# Metadata
#####################################################################
MOD_NAME="stage-qwen38-ple-local"
MOD_DESCRIPTION="Stage Qwen3.8-Flash-Next PLE table shards on the node-local runtime cache"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"
MOD_VERSION="1"

#####################################################################
# Config
#####################################################################
MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_ROOT="${MOD_RUNTIME_ROOT:-/cache/runtime}"
OUT_DIR="${MOD_PLE_OUT:-${RUNTIME_ROOT}/qwen38-ple-local}"
STAMP_DIR="${MOD_PLE_STAMP_DIR:-${RUNTIME_ROOT}/.qwen38-ple-stamps}"
HF_HUB="${MOD_HF_HUB:-/cache/huggingface/hub}"
REPO_DIR_NAME="${MOD_PLE_REPO_DIR:-models--local-inference-lab--Qwen3.8-Flash-Next-NVFP4}"
REVISION="${SPARKRUN_MODEL_REVISION:-${MOD_PLE_REVISION:-}}"

#####################################################################
# Helpers
#####################################################################
log()  { echo "[mod:${MOD_NAME}] $*"; }
die()  { echo "[mod:${MOD_NAME}] ERROR: $*" >&2; exit 1; }

[ -d "${RUNTIME_ROOT}" ] || die "runtime cache root ${RUNTIME_ROOT} does not exist"

USER_UID="$(stat -c '%u' "${RUNTIME_ROOT}")"
USER_GID="$(stat -c '%g' "${RUNTIME_ROOT}")"

# -h: the tree is a symlink farm over the shared HF snapshot; chown must never
# follow those links and change ownership inside /cache/huggingface.
reown() { chown -Rh "${USER_UID}:${USER_GID}" "${@}"; }

require_runtime_cache_mount() {
  local root_dev base_dev
  root_dev=$(stat -c %d / 2>/dev/null) || root_dev=""
  base_dev=$(stat -c %d "${RUNTIME_ROOT}" 2>/dev/null) || base_dev=""
  if [[ -z "${root_dev}" || -z "${base_dev}" || "${base_dev}" == "${root_dev}" ]]; then
    die "runtime cache is not mounted: ${RUNTIME_ROOT} is on the container overlay (device matches /), not sparkrun's runtime-cache bind mount; enable runtime_cache or drop SPARKRUN_NO_RUNTIME_CACHE"
  fi
}

require_local_filesystem() {
  local fstype
  fstype=$(stat -f -c %T "${RUNTIME_ROOT}" 2>/dev/null) || fstype=""
  case "${fstype}" in
    ext2|ext3|ext4|ext2/ext3|xfs|btrfs)
      log "runtime cache filesystem: ${fstype}"
      ;;
    *)
      die "runtime cache ${RUNTIME_ROOT} is on filesystem '${fstype:-unknown}', not a local ext2/ext3/ext4/xfs/btrfs filesystem; refusing to stage PLE shards on a network or overlay filesystem"
      ;;
  esac
}

#####################################################################
# Guards: mount and filesystem before writing anything
#####################################################################
require_runtime_cache_mount
require_local_filesystem

#####################################################################
# Resolve the read-only snapshot
#####################################################################
if [[ -n "${SPARKRUN_MODEL_PATH:-}" && -d "${SPARKRUN_MODEL_PATH}" ]]; then
  SNAPSHOT_CANDIDATE="${SPARKRUN_MODEL_PATH}"
else
  [[ -n "${REVISION}" ]] || die "no model revision (SPARKRUN_MODEL_REVISION is empty) and no prepared snapshot path; refusing to guess a snapshot"
  SNAPSHOT_CANDIDATE="${HF_HUB}/${REPO_DIR_NAME}/snapshots/${REVISION}"
fi
[ -d "${SNAPSHOT_CANDIDATE}" ] || die "snapshot not found: ${SNAPSHOT_CANDIDATE} (revision ${REVISION:-unset}); refusing to guess"
[ -n "${REVISION}" ] || die "no model revision (SPARKRUN_MODEL_REVISION is empty); refusing to stamp a tree without its revision"

HF_HUB_REAL="$(readlink -f "${HF_HUB}" 2>/dev/null || true)"
[ -n "${HF_HUB_REAL}" ] && [ -d "${HF_HUB_REAL}" ] || die "HF hub directory not found: ${HF_HUB}"
SNAP="$(readlink -f "${SNAPSHOT_CANDIDATE}")"
case "${SNAP}" in
  "${HF_HUB_REAL}/${REPO_DIR_NAME}/snapshots/"*) ;;
  *) die "snapshot ${SNAP} is not under ${HF_HUB_REAL}/${REPO_DIR_NAME}/snapshots" ;;
esac
[ "$(basename "${SNAP}")" = "${REVISION}" ] || die "snapshot ${SNAP} does not match model revision ${REVISION}"

log "source snapshot: ${SNAP}"
log "model revision: ${REVISION}"

#####################################################################
# Plan + free-space guard (fail before creating the tree)
#####################################################################
if ! PLAN_OUTPUT="$(python3 "${MOD_DIR}/build_tree.py" plan \
    --snapshot "${SNAP}" \
    --revision "${REVISION}" \
    --mod-version "${MOD_VERSION}")"; then
  die "PLE staging plan failed for ${SNAP}; refusing to launch (no BeeGFS fallback)"
fi

TABLE_COUNT="$(printf '%s\n' "${PLAN_OUTPUT}" | sed -n 's/^table_count=//p')"
TABLE_BYTES="$(printf '%s\n' "${PLAN_OUTPUT}" | sed -n 's/^table_bytes=//p')"
SPLIT_PARTS="$(printf '%s\n' "${PLAN_OUTPUT}" | sed -n 's/^split_ngram_parts=//p')"
if [[ ! "${TABLE_COUNT}" =~ ^[0-9]+$ || ! "${TABLE_BYTES}" =~ ^[0-9]+$ || ! "${SPLIT_PARTS}" =~ ^[0-9]+$ ]]; then
  die "build_tree.py plan returned malformed output; refusing to launch"
fi
log "PLE table: ${TABLE_COUNT} shard files, ${TABLE_BYTES} bytes (split_ngram_parts=${SPLIT_PARTS})"

AVAIL_KB="$(df -Pk "${RUNTIME_ROOT}" | awk 'NR==2 {print $4}')"
[[ "${AVAIL_KB}" =~ ^[0-9]+$ ]] || die "df -Pk ${RUNTIME_ROOT} returned no available-space field"
NEED_BYTES=$(( TABLE_BYTES + (TABLE_BYTES + 9) / 10 ))
NEED_KB=$(( (NEED_BYTES + 1023) / 1024 ))
if (( AVAIL_KB < NEED_KB )); then
  die "insufficient free space on ${RUNTIME_ROOT}: ${AVAIL_KB} KiB available, need ${NEED_KB} KiB (table ${TABLE_BYTES} bytes + 10% headroom)"
fi
log "free space check: ${AVAIL_KB} KiB available >= ${NEED_KB} KiB required (table + 10%)"

#####################################################################
# Build or reuse the dedicated tree
#####################################################################
if ! python3 "${MOD_DIR}/build_tree.py" build \
    --snapshot "${SNAP}" \
    --revision "${REVISION}" \
    --mod-version "${MOD_VERSION}" \
    --out "${OUT_DIR}" \
    --stamp-dir "${STAMP_DIR}"; then
  die "PLE tree build failed for ${OUT_DIR}; refusing to launch (no BeeGFS fallback)"
fi

[ -d "${OUT_DIR}" ] || die "PLE tree missing after build: ${OUT_DIR}"
[ -f "${STAMP_DIR}/qwen38-ple-local.json" ] || die "PLE tree stamp missing after build: ${STAMP_DIR}/qwen38-ple-local.json"

reown "${OUT_DIR}"
reown "${STAMP_DIR}"
log "PLE table tree staged at ${OUT_DIR} (${TABLE_COUNT} real shards, ${TABLE_BYTES} bytes; node-local runtime cache)"
log "Done."
