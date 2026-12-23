#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Build (and optionally push or distribute over SSH) the arm64 DGX Spark images
# for DeepSeek-V4.1-Flash-1214 Flare + GLP v3 steering:
#   1. Shared serving image (flare-glp/Dockerfile via flare-glp/build.sh):
#      stock `flare` + Rust `flare-glp-proxy`
#   2. Preparation image (Dockerfile.flare-dsv41-weightless-prepare):
#      `ignition` + `littlecedar/hyperflare-recipes` (GLP v3) + `flare`
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DOCKER_BIN="${DOCKER_BIN:-docker}"

PIN_FILE="${REPO_ROOT}/flare-glp/pin.json"
read -r DEFAULT_FLARE_REPO DEFAULT_FLARE_REF SERVE_IMAGE < <(
  python3 - "${PIN_FILE}" <<'PY'
import json, sys
pin = json.load(open(sys.argv[1], encoding="utf-8"))
print(pin["flare_repo"], pin["flare_ref"], pin["build_tag"])
PY
)
DEFAULT_RECIPES_REPO="https://github.com/littlecedar/hyperflare-recipes"
DEFAULT_RECIPES_REF="f6d786809b1946fd46e8b32193ffb2a7a96b75a2"

FLARE_REPO="${DEFAULT_FLARE_REPO}"
FLARE_REF="${DEFAULT_FLARE_REF}"
RECIPES_REPO="${DEFAULT_RECIPES_REPO}"
RECIPES_REF="${DEFAULT_RECIPES_REF}"
RECIPES_DIR=""

ONLY="all"
PREPARE_IMAGE="littlecedar-flare-prepare:dsv41-weightless-acc2dca5"
NO_CACHE=0
PUSH=0
DISTRIBUTE_HOSTS=""
SSH_USER=""
SSH_KEY=""
SSH_OPTS=""
ALLOW_NON_ARM64=0
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: build-flare-dsv41-weightless-images.sh [OPTIONS]

Build the arm64 DGX Spark serving and preparation Docker images for
DeepSeek-V4.1-Flash-1214 with GLP v3 steering.

Options:
  --only MODE                all | serve | prepare (default: all)
  --prepare-image REF        Preparation image tag
                             (default: littlecedar-flare-prepare:dsv41-weightless-acc2dca5)
                             The serving image builds from flare-glp/pin.json.
  --flare-repo URL           Hyperflare inference Git URL
                             (default: from flare-glp/pin.json)
  --flare-ref REF            Hyperflare inference Git SHA or branch
                             (default: from flare-glp/pin.json)
                             Steer at upstream after the fix lands with:
                             --flare-repo https://github.com/NVIDIA/hyperflare-inference --flare-ref main
  --recipes-repo URL         Hyperflare recipes Git URL
                             (default: https://github.com/littlecedar/hyperflare-recipes)
  --recipes-ref REF          Hyperflare recipes Git SHA or branch
                             (default: f6d786809b1946fd46e8b32193ffb2a7a96b75a2, feature/glp-steering-deepseek)
  --recipes-dir PATH         Build preparation image from a local hyperflare-recipes
                             checkout instead of cloning --recipes-repo@--recipes-ref
  --push                     Push built image(s) to their registry after build
  --distribute-hosts LIST    Comma-separated host list; stream built image(s) over SSH
                             to non-local peers and verify matching Docker image IDs
  --ssh-user USER            SSH username for --distribute-hosts
  --ssh-key PATH             SSH identity file for --distribute-hosts
  --ssh-opts OPTS            Additional SSH flags (space-separated)
  --no-cache                 Pass --no-cache to docker build
  --allow-non-arm64          Permit building on a non-aarch64 host (for testing only)
  --dry-run                  Print resolved build and distribution commands without running
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-images] %s\n' "$*" >&2; }
die() { printf '[flare-images] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --only) ONLY="${2:?--only requires all|serve|prepare}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --flare-repo) FLARE_REPO="${2:?--flare-repo requires a value}"; shift 2 ;;
    --flare-ref) FLARE_REF="${2:?--flare-ref requires a value}"; shift 2 ;;
    --recipes-repo) RECIPES_REPO="${2:?--recipes-repo requires a value}"; shift 2 ;;
    --recipes-ref) RECIPES_REF="${2:?--recipes-ref requires a value}"; shift 2 ;;
    --recipes-dir) RECIPES_DIR="${2:?--recipes-dir requires a path}"; shift 2 ;;
    --push) PUSH=1; shift ;;
    --distribute-hosts) DISTRIBUTE_HOSTS="${2:?--distribute-hosts requires a comma-separated list}"; shift 2 ;;
    --ssh-user) SSH_USER="${2:?--ssh-user requires a value}"; shift 2 ;;
    --ssh-key) SSH_KEY="${2:?--ssh-key requires a path}"; shift 2 ;;
    --ssh-opts) SSH_OPTS="${2:?--ssh-opts requires a value}"; shift 2 ;;
    --no-cache) NO_CACHE=1; shift ;;
    --allow-non-arm64) ALLOW_NON_ARM64=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

case "${ONLY}" in
  all|serve|prepare) ;;
  *) die "--only must be one of: all, serve, prepare (got: ${ONLY})" ;;
esac

BUILD_SERVE=0
BUILD_PREPARE=0
[[ "${ONLY}" == "all" || "${ONLY}" == "serve" ]] && BUILD_SERVE=1
[[ "${ONLY}" == "all" || "${ONLY}" == "prepare" ]] && BUILD_PREPARE=1

ARCH="$(uname -m)"
if [[ "${ARCH}" != "aarch64" && "${ALLOW_NON_ARM64}" != "1" ]]; then
  if [[ "${DRY_RUN}" == "1" ]]; then
    log "WARNING: current host architecture is ${ARCH}, not aarch64 (DGX Spark GB10); run on an arm64 Spark node"
  else
    die "current host architecture is ${ARCH}; build on an arm64 DGX Spark (GB10) node (pass --allow-non-arm64 to override)"
  fi
fi

if [[ "${DRY_RUN}" != "1" ]]; then
  command -v "${DOCKER_BIN}" >/dev/null || die "${DOCKER_BIN} not found on PATH"
fi

PREPARE_DOCKERFILE="${SCRIPT_DIR}/Dockerfile.flare-dsv41-weightless-prepare"
[[ -f "${PREPARE_DOCKERFILE}" ]] || die "missing ${PREPARE_DOCKERFILE}"
[[ -f "${REPO_ROOT}/flare-glp/build.sh" ]] || die "missing ${REPO_ROOT}/flare-glp/build.sh"

TMP_RECIPES_CTX=""
cleanup() {
  if [[ -n "${TMP_RECIPES_CTX}" && -d "${TMP_RECIPES_CTX}" ]]; then
    rm -rf "${TMP_RECIPES_CTX}"
  fi
}
trap cleanup EXIT

prepare_local_recipes_context() {
  local src="${1}"
  [[ -d "${src}" ]] || die "--recipes-dir does not exist: ${src}"
  src="$(cd "${src}" && pwd)"
  [[ -f "${src}/pyproject.toml" ]] || die "--recipes-dir missing pyproject.toml: ${src}"

  local steering_py="${src}/hyperflare_recipes/recipes/deepseek41/steering.py"
  local comp_py="${src}/hyperflare_recipes/components/steering.py"
  [[ -f "${steering_py}" ]] || die "missing ${steering_py}"
  [[ -f "${comp_py}" ]] || die "missing ${comp_py}"
  grep -Fq 'GLP_HOOK_POINT = "hc_fold_pre_engram"' "${steering_py}" \
    || die "${steering_py} does not contain GLP v3 hc_fold_pre_engram support"
  grep -Fq 'def read_glp_gguf(' "${steering_py}" \
    || die "${steering_py} does not contain read_glp_gguf"
  grep -Fq 'def project_hc_mean_steering(' "${comp_py}" \
    || die "${comp_py} does not contain project_hc_mean_steering"

  if [[ "${DRY_RUN}" == "1" ]]; then
    TMP_RECIPES_CTX="<filtered-temp-copy-of:${src}>"
    return 0
  fi

  TMP_RECIPES_CTX="$(mktemp -d "${TMPDIR:-/tmp}/flare-recipes-ctx.XXXXXX")"
  log "staging clean hyperflare-recipes build context from ${src}"
  if command -v tar >/dev/null; then
    tar -C "${src}" \
      --exclude='.git' \
      --exclude='.venv' \
      --exclude='__pycache__' \
      --exclude='.pytest_cache' \
      --exclude='.mypy_cache' \
      --exclude='.ruff_cache' \
      --exclude='*.pyc' \
      --exclude='target' \
      --exclude='build' \
      --exclude='dist' \
      -cf - . | tar -C "${TMP_RECIPES_CTX}" -xf -
  else
    cp -a "${src}/." "${TMP_RECIPES_CTX}/"
    rm -rf "${TMP_RECIPES_CTX}/.git" "${TMP_RECIPES_CTX}/.venv"
  fi
}

run_cmd() {
  if [[ "${DRY_RUN}" == "1" ]]; then
    printf '[dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    log "running: $*"
    "$@"
  fi
}

is_local_host() {
  local h="${1}"
  [[ "${h}" == "localhost" || "${h}" == "127.0.0.1" ]] && return 0
  local hn hns hnf
  hn="$(hostname 2>/dev/null || true)"
  hns="$(hostname -s 2>/dev/null || true)"
  hnf="$(hostname -f 2>/dev/null || true)"
  [[ -n "${hn}" && "${h}" == "${hn}" ]] && return 0
  [[ -n "${hns}" && "${h}" == "${hns}" ]] && return 0
  [[ -n "${hnf}" && "${h}" == "${hnf}" ]] && return 0
  if command -v ip >/dev/null 2>&1; then
    if ip -4 -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | grep -Fxq "${h}"; then
      return 0
    fi
  fi
  return 1
}

build_ssh_args() {
  SSH_CMD=(ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=6)
  [[ -n "${SSH_KEY}" ]] && SSH_CMD+=(-i "${SSH_KEY}")
  if [[ -n "${SSH_OPTS}" ]]; then
    read -r -a extra_ssh <<< "${SSH_OPTS}"
    SSH_CMD+=("${extra_ssh[@]}")
  fi
}

ssh_target() {
  local host="${1}"
  if [[ -n "${SSH_USER}" && "${host}" != *@* ]]; then
    printf '%s@%s' "${SSH_USER}" "${host}"
  else
    printf '%s' "${host}"
  fi
}

distribute_image() {
  local image="${1}"
  local host_csv="${2}"
  IFS=',' read -r -a hosts <<< "${host_csv}"
  build_ssh_args

  local local_id=""
  if [[ "${DRY_RUN}" != "1" ]]; then
    local_id="$("${DOCKER_BIN}" image inspect --format '{{.Id}}' "${image}")"
    log "distributing ${image} (${local_id}) to peers"
  fi

  local use_zstd=0
  if command -v zstd >/dev/null 2>&1; then
    use_zstd=1
  fi

  for raw_host in "${hosts[@]}"; do
    local host="${raw_host// /}"
    [[ -n "${host}" ]] || continue
    if is_local_host "${host}"; then
      log "skipping local host ${host} (already has ${image})"
      continue
    fi
    local target
    target="$(ssh_target "${host}")"
    if [[ "${DRY_RUN}" == "1" ]]; then
      printf '[dry-run] %s save %q | gzip -1 | %s %q "gzip -dc | %s load"\n' \
        "${DOCKER_BIN}" "${image}" "${SSH_CMD[*]}" "${target}" "${DOCKER_BIN}"
      continue
    fi

    local remote_id=""
    remote_id="$("${SSH_CMD[@]}" "${target}" "${DOCKER_BIN} image inspect --format '{{.Id}}' $(printf '%q' "${image}") 2>/dev/null || true")"
    if [[ -n "${remote_id}" && "${remote_id}" == "${local_id}" ]]; then
      log "${host}: already has identical ${image} (${remote_id})"
      continue
    fi

    local peer_zstd=0
    if [[ "${use_zstd}" == "1" ]] && "${SSH_CMD[@]}" "${target}" "command -v zstd >/dev/null 2>&1"; then
      peer_zstd=1
    fi

    log "${host}: streaming ${image} (compression=$([[ "${peer_zstd}" == "1" ]] && echo zstd || echo gzip))..."
    if [[ "${peer_zstd}" == "1" ]]; then
      "${DOCKER_BIN}" save "${image}" | zstd -T0 -3 -c | "${SSH_CMD[@]}" "${target}" "zstd -dc | ${DOCKER_BIN} load"
    else
      "${DOCKER_BIN}" save "${image}" | gzip -1 -c | "${SSH_CMD[@]}" "${target}" "gzip -dc | ${DOCKER_BIN} load"
    fi

    local verify_id=""
    verify_id="$("${SSH_CMD[@]}" "${target}" "${DOCKER_BIN} image inspect --format '{{.Id}}' $(printf '%q' "${image}")")"
    [[ "${verify_id}" == "${local_id}" ]] \
      || die "${host}: image ID mismatch after load (expected ${local_id}, got ${verify_id})"
    log "${host}: verified ${image} (${verify_id})"
  done
}

BUILT_IMAGES=()
SERVE_PUSHED=0

if [[ "${BUILD_SERVE}" == "1" ]]; then
  SHARED_SERVE_ARGS=()
  [[ "${NO_CACHE}" == "1" ]] && SHARED_SERVE_ARGS+=(--no-cache)
  [[ "${ALLOW_NON_ARM64}" == "1" ]] && SHARED_SERVE_ARGS+=(--allow-non-arm64)
  [[ "${DRY_RUN}" == "1" ]] && SHARED_SERVE_ARGS+=(--dry-run)
  if [[ "${PUSH}" == "1" ]]; then
    SHARED_SERVE_ARGS+=(--push)
    SERVE_PUSHED=1
  fi

  log "building unified serving image: ${SERVE_IMAGE}"
  "${REPO_ROOT}/flare-glp/build.sh" "${SHARED_SERVE_ARGS[@]}"
  BUILT_IMAGES+=("${SERVE_IMAGE}")
fi

if [[ "${BUILD_PREPARE}" == "1" ]]; then
  PREP_ARGS=(
    "${DOCKER_BIN}" build
    -f "${PREPARE_DOCKERFILE}"
    --build-arg "FLARE_REPO=${FLARE_REPO}"
    --build-arg "FLARE_REF=${FLARE_REF}"
    -t "${PREPARE_IMAGE}"
  )
  if [[ -n "${RECIPES_DIR}" ]]; then
    prepare_local_recipes_context "${RECIPES_DIR}"
    PREP_ARGS+=(--build-context "recipes_local=${TMP_RECIPES_CTX}")
  else
    PREP_ARGS+=(
      --build-arg "RECIPES_REPO=${RECIPES_REPO}"
      --build-arg "RECIPES_REF=${RECIPES_REF}"
    )
  fi
  [[ "${NO_CACHE}" == "1" ]] && PREP_ARGS+=(--no-cache)
  PREP_ARGS+=("${SCRIPT_DIR}")

  log "building preparation image: ${PREPARE_IMAGE}"
  DOCKER_BUILDKIT=1 run_cmd "${PREP_ARGS[@]}"
  BUILT_IMAGES+=("${PREPARE_IMAGE}")
fi

if [[ "${PUSH}" == "1" ]]; then
  for img in "${BUILT_IMAGES[@]}"; do
    if [[ "${img}" == "${SERVE_IMAGE}" && "${SERVE_PUSHED}" == "1" ]]; then
      continue
    fi
    log "pushing ${img}"
    run_cmd "${DOCKER_BIN}" push "${img}"
  done
fi

if [[ -n "${DISTRIBUTE_HOSTS}" ]]; then
  for img in "${BUILT_IMAGES[@]}"; do
    distribute_image "${img}" "${DISTRIBUTE_HOSTS}"
  done
fi

log "done (${#BUILT_IMAGES[@]} image(s): ${BUILT_IMAGES[*]})"
