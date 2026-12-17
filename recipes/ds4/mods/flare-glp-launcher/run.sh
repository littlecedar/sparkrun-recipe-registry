#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

#####################################################################
# README
#####################################################################
# Pre-exec staging for the Flare + GLP proxy TP=4 arm.
#
# Responsibilities:
#   1. Refuse launches where /cache/runtime is container overlay rather than
#      sparkrun's persistent runtime-cache bind mount.
#   2. Create per-node runtime directories under /cache/runtime/flare.
#   3. Persist hook-only sparkrun metadata (SPARKRUN_HEAD_HOST,
#      SPARKRUN_CLUSTER_ID, HF_HOME) into /cache/runtime/flare/launch.env for
#      launch.sh to consume during the serve phase.
#   4. Generate a 0600 API key under /cache/runtime/flare/run/api-key when
#      FLARE_AUTH=1 (default 0 serves keyless behind the fleet proxy).
#   5. Hand directory ownership back to the runtime-cache mount owner.
#####################################################################

#####################################################################
# Metadata
#####################################################################
export MOD_NAME="flare-glp-launcher"
export MOD_DESCRIPTION="Stage Flare runtime directories, launch metadata, and optional API key"
export MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"

#####################################################################
# Config
#####################################################################
export MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
export FLARE_ROOT="${FLARE_ROOT:-/cache/runtime/flare}"

#####################################################################
# Helpers (per mods/mod-template harness)
#####################################################################
reown() {
  local target="${1}" uid gid
  [[ -e "${target}" ]] || return 0
  uid=$(stat -c '%u' /cache/runtime 2>/dev/null) || uid=0
  gid=$(stat -c '%g' /cache/runtime 2>/dev/null) || gid=0
  chown -R "${uid}:${gid}" "${target}" 2>/dev/null || true
}

log() {
  echo "[$MOD_NAME] $*" | tee -a "${LOGDIR}/${MOD_NAME}.log"
}

log_var() {
  log "${1}=${!1:-}"
}

die() {
  log "FATAL: $*"
  exit 2
}

require_runtime_cache_mount() {
  local base="${FLARE_ROOT%/*}" root_dev base_dev
  root_dev=$(stat -c %d / 2>/dev/null) || root_dev=""
  base_dev=$(stat -c %d "${base}" 2>/dev/null) || base_dev=""
  if [[ -z "${base_dev}" || "${base_dev}" == "${root_dev}" ]]; then
    die "runtime cache is not mounted: ${base} is on the container overlay, not sparkrun's runtime-cache bind mount — drop SPARKRUN_NO_RUNTIME_CACHE or re-enable runtime_cache"
  fi
}

#####################################################################
# Rotate logs
#####################################################################
mkdir -p "${LOGDIR}"
if [[ -f "${LOGDIR}/${MOD_NAME}.log.gz" ]]; then
  rm -f "${LOGDIR}/${MOD_NAME}.log.gz"
fi
if [[ -f "${LOGDIR}/${MOD_NAME}.log" ]]; then
  gzip -c "${LOGDIR}/${MOD_NAME}.log" > "${LOGDIR}/${MOD_NAME}.log.gz"
  rm -f "${LOGDIR}/${MOD_NAME}.log"
fi
reown "${LOGDIR}"

log "${MOD_NAME} - ${MOD_DESCRIPTION}"
log "${MOD_MAINTAINER}"

#####################################################################
# 1. Verify runtime-cache mount and required rank template
#####################################################################
require_runtime_cache_mount
: "${FLARE_NODE_RANK:?FLARE_NODE_RANK missing: the recipe must render it from the launch node_rank template}"

log_var FLARE_ROOT
log_var FLARE_NODE_RANK
log_var FLARE_NODE_HOST
log_var SPARKRUN_NODE_HOST
log_var SPARKRUN_HEAD_HOST
log_var SPARKRUN_CLUSTER_ID
log_var HF_HOME

for d in core logs run trust prefix-cache; do
  mkdir -p "${FLARE_ROOT}/${d}"
done

#####################################################################
# 2. Publish hook-only values for launch.sh (atomic replace)
#####################################################################
LAUNCH_ENV="${FLARE_ROOT}/launch.env"
{
  printf 'FLARE_HEAD=%q\n' "${SPARKRUN_HEAD_HOST:-}"
  printf 'FLARE_CLUSTER_ID=%q\n' "${SPARKRUN_CLUSTER_ID:-}"
  printf 'FLARE_HF_HOME=%q\n' "${HF_HOME:-/cache/huggingface}"
  printf 'FLARE_MOD_RANK=%q\n' "${FLARE_NODE_RANK}"
} > "${LAUNCH_ENV}.new"
mv -f "${LAUNCH_ENV}.new" "${LAUNCH_ENV}"

#####################################################################
# 3. Optional API key (default keyless behind the fleet proxy)
#####################################################################
FLARE_AUTH="${FLARE_AUTH:-0}"
log_var FLARE_AUTH
if [[ "${FLARE_AUTH}" = "1" ]]; then
  KEY="${FLARE_ROOT}/run/api-key"
  if [[ ! -s "${KEY}" ]]; then
    (umask 077; head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' > "${KEY}")
    log "generated ${KEY}"
  fi
  chmod 600 "${KEY}"
else
  log "auth off (FLARE_AUTH=0): Flare and flare-glp-proxy serve keyless"
fi

reown "${FLARE_ROOT}"
log "Done."
