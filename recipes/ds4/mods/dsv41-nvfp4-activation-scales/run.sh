#!/bin/bash
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

#####################################################################
# README
#####################################################################
# Installs the DS4.1 ModelOpt NVFP4 routed-expert activation-scale remap
# into the running container, before `vllm serve` starts. Run on every rank
# (sparkrun applies mods per node).
#
# The checkpoint nvidia/DeepSeek-V4.1-Flash-1017-NVFP4 ships
# layers.N.ffn.experts.routed_experts.w13_input_scale / w2_input_scale. When
# the b12x loader falls back to the HF path it looks the scale up under the
# plain `.experts.` name and raises KeyError; EngineCore never starts. The
# patcher maps the name onto the registered routed_experts parameter and
# fails closed (naming the tensor) if no parameter exists -- skipping the
# scale would silently change W4A4 numerics.
#
# Why a runtime patch and not a file replacement: the image carries its own
# b12x fork edits. Replacing whole files with a sibling image's copies
# reverts them. The patcher is anchored, counted, idempotent and compiles
# every file it writes.
#
# Contract, fail-closed:
#   * Every anchor must match exactly once, or the mod dies before serving.
#   * A second run is a no-op (the marker is in the installed file).
#   * The installer verifies its own marker after writing.
#####################################################################

#####################################################################
# Metadata
#####################################################################
MOD_NAME="dsv41-nvfp4-activation-scales"
MOD_DESCRIPTION="Map DS4.1 NVFP4 routed-expert input scales onto routed_experts params"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"

#####################################################################
# Config
#####################################################################
TIMEOUT="${MOD_TIMEOUT:-180}"
MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CACHEDIR="${MOD_CACHEDIR:-/cache/runtime}"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
PATCHER="${MOD_DIR}/patch_nvfp4_scales.py"
if [[ -d "${CACHEDIR}" ]]; then
  USER_UID="$(stat -c '%u' "${CACHEDIR}")"
  USER_GID="$(stat -c '%g' "${CACHEDIR}")"
else
  USER_UID="0"
  USER_GID="0"
fi

#####################################################################
# Helpers
#####################################################################

reown() {
  [[ "${USER_UID}:${USER_GID}" == "0:0" ]] && return 0
  log "resetting permissions to ${USER_UID}:${USER_GID} on ${*}"
  chown -R "${USER_UID}:${USER_GID}" "${@}"
}

log() {
  local _message
  _message="${*}"
  o() {
    local _ts _message
    _message="${*}"
    _ts="$(date -Ins)"
    printf '%s [%s] %s\n' "$_ts" "${MOD_NAME}" "${_message}" | tee -a "${LOGDIR}/${MOD_NAME}.log"
    [[ -x "$(type -fp logger)" ]] && logger -t "${MOD_NAME}" -- "${_message}"
  }
  if [[ -z "${*}" ]]; then
    while read -rt "${TIMEOUT}" line; do
      o "${line}"
    done
  else
    o "${*}"
  fi
}

log_var() {
  local _key _val
  _key="${1}"
  _val="${!_key}"
  log "${_key}=${_val}"
}

die() {
  log "FATAL: ${*}"
  exit 1
}

#####################################################################
# Rotate logs
#####################################################################
if ! [[ -d "${LOGDIR}" ]]; then
  mkdir -p "${LOGDIR}"
fi
if [[ -f "${LOGDIR}/${MOD_NAME}.log.gz" ]]; then
  rm -f "${LOGDIR}/${MOD_NAME}.log.gz"
fi
if [[ -f "${LOGDIR}/${MOD_NAME}.log" ]]; then
  gzip "${LOGDIR}/${MOD_NAME}.log"
  touch "${LOGDIR}/${MOD_NAME}.log"
fi
reown "${LOGDIR}"

#####################################################################
# Main
#####################################################################
log "${MOD_NAME} - ${MOD_DESCRIPTION}"
log "${MOD_MAINTAINER}"
log_var MOD_DIR
[[ -f "${PATCHER}" ]] || die "patcher missing: ${PATCHER}"
[[ -f "${MOD_DIR}/patch_nvfp4_scales.py" ]] || die "patcher is not a file"

# Resolve the installed vllm package dir at runtime; never hardcode it.
VLLM_BASE="$(python3 -c 'import os, vllm; print(os.path.dirname(vllm.__file__))' \
  2>/dev/null || true)"
[[ -n "${VLLM_BASE}" && -d "${VLLM_BASE}" ]] || die "could not resolve vllm package dir"
log_var VLLM_BASE

python3 "${PATCHER}" --vllm-base "${VLLM_BASE}" || die "activation-scale patch failed"

# Verify the install, not the patcher's exit code: a marker in at least one
# installed loader is the proof the code path that will run is patched. An
# image may ship both model trees, and only the one with the measured loader
# carries the marker (the sibling is skipped by the patcher).
patched=""
for rel in models/deepseek_v4_1/nvidia/model.py models/deepseek_v4/nvidia/model.py; do
  [[ -f "${VLLM_BASE}/${rel}" ]] || continue
  if grep -q "dsv41-nvfp4-activation-scales" "${VLLM_BASE}/${rel}"; then
    patched="${patched} ${rel}"
  fi
done
[[ -n "${patched}" ]] || die "no installed deepseek_v4*/nvidia/model.py carries the marker"
log "verified marker in:${patched}"

# The scale suffix list is belt-and-braces (the model.py remap above is the
# load-bearing edit); warn, do not die, when a newer loader moved it.
if [[ -f "${VLLM_BASE}/model_executor/model_loader/weight_utils.py" ]]; then
  if grep -q '"w13_input_scale"' "${VLLM_BASE}/model_executor/model_loader/weight_utils.py"; then
    log "verified: w13_input_scale registered in weight_utils.py"
  else
    log "WARNING: w13_input_scale absent from weight_utils.py; model.py remap still active"
  fi
fi

reown "${LOGDIR}"
log "Done."
