#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build (and optionally push) the unified arm64 flare-glp serving image from
# flare-glp/pin.json. The Dockerfile runs the proxy Rust suite, CLI flag gates,
# and link/RDMA checks; any gate failure fails the build.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PIN_FILE="${SCRIPT_DIR}/pin.json"
DOCKER_BIN="${DOCKER_BIN:-docker}"

PUSH=0
NO_CACHE=0
ALLOW_NON_ARM64=0
DRY_RUN=0
CHECK_ONLY=0

usage() {
  cat <<'EOF'
Usage: flare-glp/build.sh [OPTIONS]

Build the unified arm64 flare-glp serving image from flare-glp/pin.json.

Options:
  --push              Push the built image tag to GHCR after the build
  --no-cache          Pass --no-cache to docker build
  --allow-non-arm64   Permit building on a non-aarch64 host (for testing only)
  --dry-run           Print the resolved build command without running it
  --check             Validate pin.json and the proxy source revision, then exit
  -h, --help          Show this help text
EOF
}

log() { printf '[flare-glp] %s\n' "$*" >&2; }
die() { printf '[flare-glp] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --push) PUSH=1; shift ;;
    --no-cache) NO_CACHE=1; shift ;;
    --allow-non-arm64) ALLOW_NON_ARM64=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --check) CHECK_ONLY=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

command -v python3 >/dev/null || die "python3 is required to read ${PIN_FILE}"

PIN_VALUES="$(
  python3 - "${REPO_ROOT}" "${PIN_FILE}" <<'PY'
import hashlib
import json
import re
import sys
from pathlib import Path

repo = Path(sys.argv[1])
pin_path = Path(sys.argv[2])
try:
    pin = json.loads(pin_path.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    raise SystemExit(f"cannot read {pin_path}: {exc}")
required = ("image", "build_tag", "flare_repo", "flare_ref", "proxy_source", "proxy_revision")
if not isinstance(pin, dict):
    raise SystemExit("pin.json must be a JSON object")
missing = [key for key in required if key not in pin]
if missing:
    raise SystemExit("pin.json missing keys: " + ", ".join(missing))
for key in required:
    if not isinstance(pin[key], str):
        raise SystemExit(f"pin.json {key} must be a string")
if not pin["build_tag"]:
    raise SystemExit("pin.json build_tag must not be empty")
if not pin["flare_repo"].startswith(("https://", "http://")):
    raise SystemExit("pin.json flare_repo must be an HTTP(S) Git URL")
if not re.fullmatch(r"[0-9a-f]{40}", pin["flare_ref"]):
    raise SystemExit("pin.json flare_ref must be a full lowercase 40-hex commit SHA")
source = repo / pin["proxy_source"]
if not source.is_dir():
    raise SystemExit(f"pin.json proxy_source is not a directory: {source}")
if not pin["proxy_revision"].startswith("sha256:"):
    raise SystemExit("pin.json proxy_revision must be sha256:<digest>")
h = hashlib.sha256()
for path in sorted(source.rglob("*")):
    rel = path.relative_to(source)
    if any(part in {"target", ".git"} for part in rel.parts) or path.is_dir():
        continue
    if path.is_symlink():
        h.update(rel.as_posix().encode() + b"\0L" + path.readlink().as_posix().encode() + b"\0")
    elif path.is_file():
        h.update(rel.as_posix().encode() + b"\0F")
        h.update(path.read_bytes())
        h.update(b"\0")
actual = "sha256:" + h.hexdigest()
if actual != pin["proxy_revision"]:
    raise SystemExit(
        "pin.json proxy_revision is stale: "
        f"expected {actual}, pinned {pin['proxy_revision']}"
    )
print(pin["build_tag"])
print(pin["flare_repo"])
print(pin["flare_ref"])
print(pin["proxy_source"])
print(pin["proxy_revision"])
PY
)" || die "invalid flare-glp pin or proxy source"

mapfile -t PIN_FIELDS <<< "${PIN_VALUES}"
BUILD_TAG="${PIN_FIELDS[0]}"
FLARE_REPO="${PIN_FIELDS[1]}"
FLARE_REF="${PIN_FIELDS[2]}"
PROXY_SOURCE="${PIN_FIELDS[3]}"
PROXY_REVISION="${PIN_FIELDS[4]}"

if [[ "${CHECK_ONLY}" == "1" ]]; then
  log "pin ok: ${BUILD_TAG} (${FLARE_REF}, ${PROXY_REVISION})"
  exit 0
fi

ARCH="$(uname -m)"
if [[ "${ARCH}" != "aarch64" && "${ALLOW_NON_ARM64}" != "1" ]]; then
  if [[ "${DRY_RUN}" == "1" ]]; then
    log "WARNING: current host architecture is ${ARCH}, not aarch64 (DGX Spark GB10)"
  else
    die "current host architecture is ${ARCH}; build on an arm64 DGX Spark (GB10) node (pass --allow-non-arm64 to override)"
  fi
fi

if [[ "${DRY_RUN}" != "1" ]]; then
  command -v "${DOCKER_BIN}" >/dev/null || die "${DOCKER_BIN} not found on PATH"
fi

DOCKERFILE="${SCRIPT_DIR}/Dockerfile"
[[ -f "${DOCKERFILE}" ]] || die "missing ${DOCKERFILE}"

BUILD_ARGS=(
  "${DOCKER_BIN}" build
  -f "${DOCKERFILE}"
  --build-arg "FLARE_REPO=${FLARE_REPO}"
  --build-arg "FLARE_REF=${FLARE_REF}"
  --build-arg "PROXY_REVISION=${PROXY_REVISION}"
  -t "${BUILD_TAG}"
)
[[ "${NO_CACHE}" == "1" ]] && BUILD_ARGS+=(--no-cache)
BUILD_ARGS+=("${SCRIPT_DIR}")

if [[ "${DRY_RUN}" == "1" ]]; then
  printf '[dry-run]'
  printf ' %q' "${BUILD_ARGS[@]}"
  printf '\n'
  if [[ "${PUSH}" == "1" ]]; then
    printf '[dry-run] %q push %q\n' "${DOCKER_BIN}" "${BUILD_TAG}"
  fi
  exit 0
fi

log "building unified serving image: ${BUILD_TAG} (flare ${FLARE_REF}, proxy ${PROXY_REVISION})"
DOCKER_BUILDKIT=1 "${BUILD_ARGS[@]}"
IMAGE_ID="$("${DOCKER_BIN}" image inspect --format '{{.Id}}' "${BUILD_TAG}")"
log "built ${BUILD_TAG} (${IMAGE_ID})"

if [[ "${PUSH}" == "1" ]]; then
  log "pushing ${BUILD_TAG}"
  "${DOCKER_BIN}" push "${BUILD_TAG}"
  DIGEST="$(
    "${DOCKER_BIN}" image inspect --format '{{json .RepoDigests}}' "${BUILD_TAG}" |
      PIN_REPO="${BUILD_TAG%:*}" python3 -c '
import json, os, sys
repo = os.environ["PIN_REPO"]
digests = [d for d in json.load(sys.stdin) if d.startswith(repo + "@sha256:")]
if len(digests) != 1:
    raise SystemExit(f"expected one RepoDigest for {repo}, got {digests!r}")
print(digests[0])
'
  )" || die "could not read pushed image digest"
  log "digest: ${DIGEST}"
  printf '%s\n' "${DIGEST}"
else
  log "image id: ${IMAGE_ID} (push with --push to obtain the registry digest)"
  printf '%s\n' "${IMAGE_ID}"
fi
