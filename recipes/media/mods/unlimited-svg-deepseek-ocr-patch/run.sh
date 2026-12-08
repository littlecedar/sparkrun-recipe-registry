#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

#####################################################################
# README
#####################################################################
# baidu/Unlimited-SVG serves through vLLM only as one 2048 x 2048 global
# view with no tiling. The stock DeepSeek-OCR processor in vLLM 0.33.0 is
# the Gundam crop path (BASE_SIZE = 1024, IMAGE_SIZE = 640, CROP_MODE =
# True), so the model card's own vLLM instructions rewrite those three
# module-level constants to 2048 / 2048 / False in
#   <purelib>/vllm/transformers_utils/processors/deepseek_ocr.py
# before the server starts. That is all this mod does; it installs nothing
# and imports nothing from vLLM (a pre_exec `import vllm` would JIT and
# leave root-owned build artifacts in the runtime cache).
#
# Fail closed: each anchor must match exactly one column-0 line. If the
# base image ever moves, the mod refuses to write and names the anchor
# that diverged instead of serving a half-patched processor. A second run
# is a no-op; the rewritten source is compiled with Python's own
# compile() before it replaces the installed file, and the artifact is
# re-read afterwards.
#####################################################################

#####################################################################
# Metadata
#####################################################################
export MOD_NAME="unlimited-svg-deepseek-ocr-patch"
export MOD_DESCRIPTION="Set vLLM's DeepSeek-OCR image processor to one 2048x2048 global view"
export MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"

#####################################################################
# Config
#####################################################################
export TIMEOUT="${MOD_TIMEOUT:-180}"
export MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CACHEDIR="${MOD_CACHEDIR:-/cache/runtime}"
export LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
# uv's symlinking gets messed up across permissions boundaries, so we copy.
export UV_LINK_MODE=copy
# Mods run as root and we can't tell the real uid:gid from environment,
# so we have to infer from /cache/runtime ownership.
export USER_UID="$(stat -c '%u' /cache/runtime)"
export USER_NAME="$(stat -c '%U' /cache/runtime)"
export USER_GID="$(stat -c '%g' /cache/runtime)"
export USER_GROUP="$(stat -c '%G' /cache/runtime)"

#####################################################################
# Helpers
#####################################################################

#--------------------------------------------------------------------
# Chown a path to the user who owns the .cache bind mount.
#
# Since mods run as root, changes to paths and files that require
# user access may fail if owned by root. Use this to fix that.
#--------------------------------------------------------------------
reown() {
  if [[ "$(id -u)" != "0" ]]; then
    # Not every image runs the container as root (vllm/vllm-openai is 1000:1000):
    # a chown of root-owned leftovers fails with EPERM and, under `set -e`, takes the
    # whole pre-exec hook down. Skip instead of failing.
    log "reown: not root (uid $(id -u)); skipping chown of ${*}"
    return 0
  fi
  log "resetting permissions to ${USER_UID}:${USER_GID} on ${*}"
  chown -R "${USER_UID}:${USER_GID}" "${@}"
}

#--------------------------------------------------------------------
# General logging helper
#
# Formats and sends to log anything on STDIN or given as args.
#--------------------------------------------------------------------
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
    # End with an explicit success: `read -t` returns >128 on timeout and the loop's
    # status can propagate through `set -o pipefail`, killing a `cmd | log` pipeline
    # with rc=120 even though the command succeeded.
    while read -rt "${TIMEOUT}" line; do
      o "${line}"
    done
    return 0
  else
    o "${*}"
  fi
}

#--------------------------------------------------------------------
# Quickly log a variable name and its value.
#--------------------------------------------------------------------
log_var() {
  local _key _val
  _key="${1}"
  _val="${!_key}"
  log "${_key}=${_val}"
}

#--------------------------------------------------------------------
# Simple command logging harness
#
# Provide a simple command and its arguments as args to this.
# Complex pipelines don't work well; pipe pipelines to log().
#--------------------------------------------------------------------
log_cmd() {
  log "            "
  log "            "
  log "=== ${1} ==="
  "${@}" | log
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
  gzip  "${LOGDIR}/${MOD_NAME}.log"
  touch "${LOGDIR}/${MOD_NAME}.log"
fi
reown "${LOGDIR}"

#####################################################################
# Main mod scripting zone
#
# Add your mod commands below here.
# You can add additional helpers in the helpers section if you like.
# There are no real rules, just organization and pattern.
#
log "${MOD_NAME} - ${MOD_DESCRIPTION}"
log "${MOD_MAINTAINER}"
#
#####################################################################

log "Gathering environment info..."
log_cmd whoami
log_var USER_NAME
log_var USER_GROUP

# Resolve the interpreter's own site-packages without importing vLLM.
PURELIB="$(python3 -B -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
TARGET="${PURELIB}/vllm/transformers_utils/processors/deepseek_ocr.py"
log_var PURELIB
log_var TARGET

#####################################################################
# Patch the three module-level constants the model card's vLLM path
# requires: BASE_SIZE = 2048, IMAGE_SIZE = 2048, CROP_MODE = False.
#####################################################################
python3 -B - "${TARGET}" <<'PY' | log
import os
import re
import sys
import tempfile
from pathlib import Path

MARK = "unlimited-svg-deepseek-ocr-patch"
VALUES = (("BASE_SIZE", "2048"), ("IMAGE_SIZE", "2048"), ("CROP_MODE", "False"))

target = Path(sys.argv[1]).resolve()
if not target.is_file():
    print(f"{MARK}: {target} is missing; the image is not the pinned vLLM "
          "0.33.0 build this mod was written for", file=sys.stderr)
    sys.exit(1)

source = target.read_text(encoding="utf-8")
updated = source
for name, value in VALUES:
    # The model card's own patch: exactly one column-0 assignment per name.
    pattern = re.compile(rf"^{name} = .+$", re.MULTILINE)
    count = len(pattern.findall(updated))
    if count != 1:
        print(f"{MARK}: anchor {name!r} matched {count} module-level lines in "
              f"{target}, expected exactly 1; refusing to patch a diverged image",
              file=sys.stderr)
        sys.exit(1)
    updated = pattern.sub(f"{name} = {value}", updated)

if updated == source:
    print(f"{MARK}: {target} already reads 2048/2048/False; nothing to do")
    sys.exit(0)

# A bad rewrite must fail here, not inside the engine's model load.
compile(updated, str(target), "exec")

stat = target.stat()
fd, temporary = tempfile.mkstemp(
    dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(updated)
    os.chmod(temporary, stat.st_mode)
    os.chown(temporary, stat.st_uid, stat.st_gid)
    os.replace(temporary, target)
except BaseException:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    raise

# Verify the artifact itself; the log is not the contract.
installed = target.read_text(encoding="utf-8")
for name, value in VALUES:
    found = re.findall(rf"^{name} = .+$", installed, re.MULTILINE)
    if found != [f"{name} = {value}"]:
        print(f"{MARK}: post-write check failed for {name}: {found}",
              file=sys.stderr)
        sys.exit(1)
print(f"{MARK}: patched {target} to BASE_SIZE=2048, IMAGE_SIZE=2048, CROP_MODE=False")
PY

#####################################################################
# Log Completion
#####################################################################
log "Done."
reown "${LOGDIR}"
