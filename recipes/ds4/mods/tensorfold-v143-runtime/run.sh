#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

export MOD_NAME="tensorfold-v143-runtime"
export MOD_DESCRIPTION="Fetch and verify the prebuilt TensorFold v1.4.3 aarch64 CUDA tarball"
export MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"

export MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export CACHEDIR="${MOD_CACHEDIR:-/cache/runtime}"
export LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"

export RELEASE_URL="https://github.com/ashhart/TensorFold/releases/download/v1.4.3/tensorfold-1.4.3-linux-aarch64.tar.gz"
export RELEASE_SHA256="0e36c0cb0d6c99496a4257246927a54f9a415abec915c730b0ba939d01e15252"
export ARCHIVE_NAME="tensorfold-1.4.3-linux-aarch64.tar.gz"
export RUNTIME_DIR="${CACHEDIR}/tensorfold-1.4.3-linux-aarch64"
export BINARY="${RUNTIME_DIR}/bin/tensorfold-native"

reown() {
  local path
  for path in "$@"; do
    [[ -e "${path}" || -L "${path}" ]] || continue
    chown -hR "$(stat -c '%u' /cache/runtime):$(stat -c '%g' /cache/runtime)" "${path}" 2>/dev/null || true
  done
}

log() {
  echo "[${MOD_NAME}] $*" | tee -a "${LOGDIR}/${MOD_NAME}.log"
}

mkdir -p "${LOGDIR}" "${CACHEDIR}"
reown "${LOGDIR}"

log "${MOD_NAME} - ${MOD_DESCRIPTION}"
log "release=${RELEASE_URL}"

if [[ -x "${BINARY}" ]]; then
  log "runtime already present at ${BINARY}"
  reown "${RUNTIME_DIR}"
  exit 0
fi

ARCHIVE="${CACHEDIR}/${ARCHIVE_NAME}"
TMP_ARCHIVE="${ARCHIVE}.partial"
rm -f "${TMP_ARCHIVE}"

log "provisioning curl, ca-certificates, tar, gzip and coreutils"
export DEBIAN_FRONTEND=noninteractive
# This image ships /var/lib/apt/lists without `partial`; create it as root and
# keep apt's fetch sandbox as root so Acquire does not fail with
# "List directory .../partial is missing. - Acquire (13: Permission denied)".
mkdir -p /var/lib/apt/lists/partial
if ! apt-get -o APT::Sandbox::User=root update -qq \
  || ! apt-get -o APT::Sandbox::User=root install -y -qq --no-install-recommends \
    curl ca-certificates tar gzip coreutils; then
  log "FATAL: could not install curl/ca-certificates/tar/gzip/coreutils"
  exit 1
fi

for tool in curl tar gzip sha256sum; do
  command -v "${tool}" >/dev/null 2>&1 || {
    log "FATAL: required tool ${tool} is unavailable"
    exit 1
  }
done
[[ -f /etc/ssl/certs/ca-certificates.crt ]] || {
  log "FATAL: /etc/ssl/certs/ca-certificates.crt is unavailable"
  exit 1
}

log "downloading ${ARCHIVE_NAME}"
curl -fSL --retry 3 --retry-delay 5 -o "${TMP_ARCHIVE}" "${RELEASE_URL}"

echo "${RELEASE_SHA256}  ${TMP_ARCHIVE}" | sha256sum -c - || {
  log "FATAL: sha256 mismatch for ${ARCHIVE_NAME}"
  rm -f "${TMP_ARCHIVE}"
  exit 1
}

mv -f "${TMP_ARCHIVE}" "${ARCHIVE}"
tar -xzf "${ARCHIVE}" -C "${CACHEDIR}"
rm -f "${ARCHIVE}"

[[ -x "${BINARY}" ]] || {
  log "FATAL: extracted archive does not contain ${BINARY}"
  exit 2
}

reown "${RUNTIME_DIR}"
log "runtime ready: ${BINARY}"
