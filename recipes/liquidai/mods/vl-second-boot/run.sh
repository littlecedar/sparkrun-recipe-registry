#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Pre-launch guard for the temporary LFM3 VL second-boot instrument. The probe
# itself runs after readiness through the recipe's post_commands hook; this mod
# only makes the staged instrument fail closed if its files are incomplete.
set -euo pipefail

export MOD_NAME="vl-second-boot"
export MOD_DESCRIPTION="LFM3 VL second-boot acceptance and cost probe"
export MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"

export TIMEOUT="${MOD_TIMEOUT:-180}"
export MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CACHEDIR="${MOD_CACHEDIR:-/cache/runtime}"
export LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
export UV_LINK_MODE=copy

export USER_UID="$(stat -c '%u' /cache/runtime)"
export USER_NAME="$(stat -c '%U' /cache/runtime)"
export USER_GID="$(stat -c '%g' /cache/runtime)"
export USER_GROUP="$(stat -c '%G' /cache/runtime)"

reown() {
  if [[ "$(id -u)" != "0" ]]; then
    return 0
  fi
  chown -R "${USER_UID}:${USER_GID}" "${@}"
}

log() {
  local _message _ts
  _message="${*}"
  _ts="$(date -Ins)"
  printf '%s [%s] %s\n' "$_ts" "${MOD_NAME}" "$_message" | tee -a "${LOGDIR}/${MOD_NAME}.log"
  [[ -x "$(type -fp logger)" ]] && logger -t "${MOD_NAME}" -- "$_message" || true
}

log_var() { log "$1=${!1:-}"; }
log_cmd() {
  log "=== ${1} ==="
  "${@:2}" | log
}

if [[ ! -d "${LOGDIR}" ]]; then mkdir -p "${LOGDIR}"; fi
if [[ -f "${LOGDIR}/${MOD_NAME}.log.gz" ]]; then rm -f "${LOGDIR}/${MOD_NAME}.log.gz"; fi
if [[ -f "${LOGDIR}/${MOD_NAME}.log" ]]; then gzip "${LOGDIR}/${MOD_NAME}.log"; fi
touch "${LOGDIR}/${MOD_NAME}.log"
reown "${LOGDIR}"

log "${MOD_NAME} - ${MOD_DESCRIPTION}"
log "${MOD_MAINTAINER}"
[[ -f "${MOD_DIR}/probe.py" ]] || { log "missing probe.py"; exit 1; }
[[ -f "${MOD_DIR}/post.sh" ]] || { log "missing post.sh"; exit 1; }
log "probe files present; post-launch probe will run after readiness"
log "Done."
