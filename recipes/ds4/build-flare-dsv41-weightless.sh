#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# End-to-end DGX Spark cluster build driver for DeepSeek-V4.1-Flash-1214 Flare
# with GLP v3 steering (`glp.dsv41-flash-1214-GLP-40-L1-30.gguf`):
#   Phase 1: Build serving + preparation arm64 Docker images and distribute them
#            to all 4 Spark nodes (`build-flare-dsv41-weightless-images.sh`).
#   Phase 2: Run 4-rank TP=4 Ignition export with baked GLP v3 steering from the
#            configured Hugging Face cache, verify all 4 ranks, and optionally
#            stage a legacy local development core into sparkrun's
#            `/cache/runtime/flare` on all 4 nodes; published-source serving uses
#            the published snapshot via `flare_glp.source`
#            (`export-flare-dsv41-weightless-core.sh`).
#   Phase 3: (Optional, when `--hf-repo ORG/REPO` is passed) Production-sign
#            with `ignition sign`, verify offline, and push to Hugging Face via
#            `upload_large_folder` (`publish-flare-dsv41-weightless-hf.sh`).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

HOSTS_CSV=""
RENDEZVOUS_IP=""
RENDEZVOUS_PORT="29630"

SERVE_IMAGE="littlecedar-flare:dsv41-weightless-d1010f77-thinking-alias"
PREPARE_IMAGE="littlecedar-flare-prepare:dsv41-weightless-a0df39ba"
FLARE_REPO="https://github.com/littlecedar/hyperflare-inference"
FLARE_REF="d1010f77395f66ada1de0c38daf23875c30b6568"
RECIPES_REPO="https://github.com/littlecedar/hyperflare-recipes"
RECIPES_REF="f6d786809b1946fd46e8b32193ffb2a7a96b75a2"
RECIPES_DIR=""
PUSH_IMAGES=0
NO_CACHE=0
ALLOW_NON_ARM64=0

HF_HOME_HOST="${HF_HOME:-$HOME/.cache/huggingface}"
HF_RO=0
GLP_PATH=""
WORK_ROOT=""
SPARKRUN_CACHE_DIR=""
STAGE_DIR=""
PROFILE="sparkarena"
REUSE_WEIGHTS=0
EXTRA_IGNITION_ARGS=""
FORCE_STAGE=0
SKIP_IDLE_GPU_CHECK=0

HF_REPO=""
SIGNING_KEY_DIR=""
PUBLISHER_NAME="Little Cedar Group"
NAMESPACE=""
KEYGEN=0
PRIVATE_REPO=0
NUM_WORKERS="8"
RESTAGE_SIGNED=0

SKIP_IMAGES=0
SKIP_EXPORT=0

SSH_USER=""
SSH_KEY=""
SSH_OPTS=""
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: build-flare-dsv41-weightless.sh --hosts H0,H1,H2,H3 --rendezvous-ip IPV4 [OPTIONS]

Run the full DGX Spark build pipeline for DeepSeek-V4.1-Flash-1214 Flare + GLP v3:
  1. Build and distribute serving + preparation arm64 Docker images.
  2. Export and verify the TP=4 GLP v3 Flare core across all 4 Sparks (with
     optional legacy local staging; published-source serving uses the published HF
     snapshot via flare_glp.source).
  3. (Optional, with --hf-repo) Production-sign and push the core to Hugging Face.

Required:
  --hosts H0,H1,H2,H3        Four distinct DGX Spark hosts in rank order 0..3
  --rendezvous-ip IPV4       Rank 0 IPv4 address reachable by ranks 1..3

Phase control:
  --skip-images              Skip Phase 1 (images already built and distributed)
  --skip-export              Skip Phase 2 (core already exported)
  --hf-repo ORG/REPO         Enable Phase 3: sign and push exported core to HF
  --dry-run                  Preview every phase without executing

Image build options (Phase 1):
  --serve-image REF          Serving image tag
                             (default: littlecedar-flare:dsv41-weightless-d1010f77-thinking-alias)
  --prepare-image REF        Preparation image tag
                             (default: littlecedar-flare-prepare:dsv41-weightless-a0df39ba)
  --flare-repo URL           Hyperflare inference repo URL
                             (default: https://github.com/littlecedar/hyperflare-inference)
  --flare-ref REF            Hyperflare inference Git SHA or branch
                             (default: d1010f77395f66ada1de0c38daf23875c30b6568)
                             Steer at upstream after the fix lands with:
                             --flare-repo https://github.com/NVIDIA/hyperflare-inference --flare-ref main
  --recipes-repo URL         Hyperflare recipes repo URL
                             (default: https://github.com/littlecedar/hyperflare-recipes)
  --recipes-ref REF          Hyperflare recipes Git SHA or branch
                             (default: f6d786809b1946fd46e8b32193ffb2a7a96b75a2)
  --recipes-dir PATH         Build prep image from a local hyperflare-recipes tree
  --push-images              Push built container images to their registry
  --no-cache                 Disable Docker build cache
  --allow-non-arm64          Permit non-aarch64 build host (for testing only)

Ignition export options (Phase 2):
  --rendezvous-port PORT     Ignition rendezvous TCP port (default: 29630)
  --hf-home DIR              Configured HF cache on all 4 Sparks
                             (default: $HF_HOME or $HOME/.cache/huggingface)
  --hf-ro                    Mount --hf-home read-only during export
  --glp-path PATH            Override GLP GGUF path (default: resolved from --hf-home)
  --work-root DIR            Per-host preparation work root
  --sparkrun-cache-dir DIR   Per-host sparkrun cache dir
  --stage-dir DIR            Explicit per-host /cache/runtime/flare destination
                             for legacy local staging
  --profile NAME             sparkarena | minimal (default: sparkarena)
  --reuse-weights            Reuse cached weight atoms on re-export
  --extra-ignition-args STR  Additional flags for rank 0 `ignition export`
  --force-stage              Legacy local staging: overwrite existing staged core
                             on all 4 hosts
  --skip-idle-gpu-check      Skip checking GPU 0 has no active compute jobs

Hugging Face publishing options (Phase 3, requires --hf-repo):
  --signing-key-dir DIR      Directory holding signing-key.pem and publisher.json
                             (default: ~/.config/flare/signing)
  --namespace NAME           Publisher HF namespace (default: ORG from --hf-repo)
  --publisher-name NAME      Publisher display name for --keygen
  --keygen                   Create production signing key interactively if absent
  --private                  Create HF repository as private
  --num-workers N            upload_large_folder worker threads (default: 8)
  --restage-signed           Legacy local-copy restage of the production-signed
                             core onto all 4 Sparks (not used for published-source
                             serving)

SSH options:
  --ssh-user USER            SSH username for remote Spark hosts
  --ssh-key PATH             SSH identity file
  --ssh-opts OPTS            Additional SSH flags
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-build] %s\n' "$*" >&2; }
die() { printf '[flare-build] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hosts) HOSTS_CSV="${2:?--hosts requires H0,H1,H2,H3}"; shift 2 ;;
    --rendezvous-ip) RENDEZVOUS_IP="${2:?--rendezvous-ip requires IPV4}"; shift 2 ;;
    --rendezvous-port) RENDEZVOUS_PORT="${2:?--rendezvous-port requires a port}"; shift 2 ;;
    --serve-image) SERVE_IMAGE="${2:?--serve-image requires a value}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --flare-repo) FLARE_REPO="${2:?--flare-repo requires a value}"; shift 2 ;;
    --flare-ref) FLARE_REF="${2:?--flare-ref requires a value}"; shift 2 ;;
    --recipes-repo) RECIPES_REPO="${2:?--recipes-repo requires a value}"; shift 2 ;;
    --recipes-ref) RECIPES_REF="${2:?--recipes-ref requires a value}"; shift 2 ;;
    --recipes-dir) RECIPES_DIR="${2:?--recipes-dir requires a path}"; shift 2 ;;
    --push-images) PUSH_IMAGES=1; shift ;;
    --no-cache) NO_CACHE=1; shift ;;
    --allow-non-arm64) ALLOW_NON_ARM64=1; shift ;;
    --hf-home) HF_HOME_HOST="${2:?--hf-home requires a path}"; shift 2 ;;
    --hf-ro) HF_RO=1; shift ;;
    --glp-path) GLP_PATH="${2:?--glp-path requires a path}"; shift 2 ;;
    --work-root) WORK_ROOT="${2:?--work-root requires a path}"; shift 2 ;;
    --sparkrun-cache-dir) SPARKRUN_CACHE_DIR="${2:?--sparkrun-cache-dir requires a path}"; shift 2 ;;
    --stage-dir) STAGE_DIR="${2:?--stage-dir requires a path}"; shift 2 ;;
    --profile) PROFILE="${2:?--profile requires sparkarena|minimal}"; shift 2 ;;
    --reuse-weights) REUSE_WEIGHTS=1; shift ;;
    --extra-ignition-args) EXTRA_IGNITION_ARGS="${2:?--extra-ignition-args requires a value}"; shift 2 ;;
    --force-stage) FORCE_STAGE=1; shift ;;
    --skip-idle-gpu-check) SKIP_IDLE_GPU_CHECK=1; shift ;;
    --hf-repo) HF_REPO="${2:?--hf-repo requires ORG/REPO}"; shift 2 ;;
    --signing-key-dir) SIGNING_KEY_DIR="${2:?--signing-key-dir requires a path}"; shift 2 ;;
    --namespace) NAMESPACE="${2:?--namespace requires a value}"; shift 2 ;;
    --publisher-name) PUBLISHER_NAME="${2:?--publisher-name requires a value}"; shift 2 ;;
    --keygen) KEYGEN=1; shift ;;
    --private) PRIVATE_REPO=1; shift ;;
    --num-workers) NUM_WORKERS="${2:?--num-workers requires an integer}"; shift 2 ;;
    --restage-signed) RESTAGE_SIGNED=1; shift ;;
    --skip-images) SKIP_IMAGES=1; shift ;;
    --skip-export) SKIP_EXPORT=1; shift ;;
    --ssh-user) SSH_USER="${2:?--ssh-user requires a value}"; shift 2 ;;
    --ssh-key) SSH_KEY="${2:?--ssh-key requires a path}"; shift 2 ;;
    --ssh-opts) SSH_OPTS="${2:?--ssh-opts requires a value}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

[[ -n "${HOSTS_CSV}" ]] || die "--hosts H0,H1,H2,H3 is required"
if [[ "${SKIP_EXPORT}" != "1" ]]; then
  [[ -n "${RENDEZVOUS_IP}" ]] || die "--rendezvous-ip IPV4 is required unless --skip-export is set"
fi

SSH_FORWARD=()
[[ -n "${SSH_USER}" ]] && SSH_FORWARD+=(--ssh-user "${SSH_USER}")
[[ -n "${SSH_KEY}" ]] && SSH_FORWARD+=(--ssh-key "${SSH_KEY}")
[[ -n "${SSH_OPTS}" ]] && SSH_FORWARD+=(--ssh-opts "${SSH_OPTS}")

#####################################################################
# Phase 1: Build and distribute serving + preparation arm64 images
#####################################################################
if [[ "${SKIP_IMAGES}" != "1" ]]; then
  IMG_ARGS=(
    --only all
    --serve-image "${SERVE_IMAGE}"
    --prepare-image "${PREPARE_IMAGE}"
    --flare-repo "${FLARE_REPO}"
    --flare-ref "${FLARE_REF}"
    --distribute-hosts "${HOSTS_CSV}"
    "${SSH_FORWARD[@]}"
  )
  if [[ -n "${RECIPES_DIR}" ]]; then
    IMG_ARGS+=(--recipes-dir "${RECIPES_DIR}")
  else
    IMG_ARGS+=(--recipes-repo "${RECIPES_REPO}" --recipes-ref "${RECIPES_REF}")
  fi
  [[ "${PUSH_IMAGES}" == "1" ]] && IMG_ARGS+=(--push)
  [[ "${NO_CACHE}" == "1" ]] && IMG_ARGS+=(--no-cache)
  [[ "${ALLOW_NON_ARM64}" == "1" ]] && IMG_ARGS+=(--allow-non-arm64)
  [[ "${DRY_RUN}" == "1" ]] && IMG_ARGS+=(--dry-run)

  log "=== Phase 1: Build & distribute arm64 serving and preparation images ==="
  "${SCRIPT_DIR}/build-flare-dsv41-weightless-images.sh" "${IMG_ARGS[@]}"
else
  log "=== Phase 1: Skipped (--skip-images) ==="
fi

#####################################################################
# Phase 2: 4-rank TP=4 Ignition export, verification, and staging
#####################################################################
if [[ "${SKIP_EXPORT}" != "1" ]]; then
  EXP_ARGS=(
    --hosts "${HOSTS_CSV}"
    --rendezvous-ip "${RENDEZVOUS_IP}"
    --rendezvous-port "${RENDEZVOUS_PORT}"
    --prepare-image "${PREPARE_IMAGE}"
    --hf-home "${HF_HOME_HOST}"
    --profile "${PROFILE}"
    "${SSH_FORWARD[@]}"
  )
  [[ "${HF_RO}" == "1" ]] && EXP_ARGS+=(--hf-ro)
  [[ -n "${GLP_PATH}" ]] && EXP_ARGS+=(--glp-path "${GLP_PATH}")
  [[ -n "${WORK_ROOT}" ]] && EXP_ARGS+=(--work-root "${WORK_ROOT}")
  [[ -n "${SPARKRUN_CACHE_DIR}" ]] && EXP_ARGS+=(--sparkrun-cache-dir "${SPARKRUN_CACHE_DIR}")
  [[ -n "${STAGE_DIR}" ]] && EXP_ARGS+=(--stage-dir "${STAGE_DIR}")
  [[ "${REUSE_WEIGHTS}" == "1" ]] && EXP_ARGS+=(--reuse-weights)
  [[ -n "${EXTRA_IGNITION_ARGS}" ]] && EXP_ARGS+=(--extra-ignition-args "${EXTRA_IGNITION_ARGS}")
  [[ "${FORCE_STAGE}" == "1" ]] && EXP_ARGS+=(--force-stage)
  [[ "${SKIP_IDLE_GPU_CHECK}" == "1" ]] && EXP_ARGS+=(--skip-idle-gpu-check)
  [[ "${DRY_RUN}" == "1" ]] && EXP_ARGS+=(--dry-run)

  log "=== Phase 2: 4-rank TP=4 Ignition GLP v3 export & staging ==="
  "${SCRIPT_DIR}/export-flare-dsv41-weightless-core.sh" "${EXP_ARGS[@]}"
else
  log "=== Phase 2: Skipped (--skip-export) ==="
fi

#####################################################################
# Phase 3 (optional): Sign and push exported core to Hugging Face
#####################################################################
if [[ -n "${HF_REPO}" ]]; then
  PUB_ARGS=(
    --hf-repo "${HF_REPO}"
    --prepare-image "${PREPARE_IMAGE}"
    --publisher-name "${PUBLISHER_NAME}"
    --num-workers "${NUM_WORKERS}"
    "${SSH_FORWARD[@]}"
  )
  [[ -n "${WORK_ROOT}" ]] && PUB_ARGS+=(--work-root "${WORK_ROOT}")
  [[ -n "${SIGNING_KEY_DIR}" ]] && PUB_ARGS+=(--signing-key-dir "${SIGNING_KEY_DIR}")
  [[ -n "${NAMESPACE}" ]] && PUB_ARGS+=(--namespace "${NAMESPACE}")
  [[ "${KEYGEN}" == "1" ]] && PUB_ARGS+=(--keygen)
  [[ "${PRIVATE_REPO}" == "1" ]] && PUB_ARGS+=(--private)
  if [[ "${RESTAGE_SIGNED}" == "1" ]]; then
    PUB_ARGS+=(--stage-hosts "${HOSTS_CSV}" --force-stage)
    [[ -n "${SPARKRUN_CACHE_DIR}" ]] && PUB_ARGS+=(--sparkrun-cache-dir "${SPARKRUN_CACHE_DIR}")
    [[ -n "${STAGE_DIR}" ]] && PUB_ARGS+=(--stage-dir "${STAGE_DIR}")
  fi
  [[ "${DRY_RUN}" == "1" ]] && PUB_ARGS+=(--dry-run)

  log "=== Phase 3: Production signing & Hugging Face upload (${HF_REPO}) ==="
  "${SCRIPT_DIR}/publish-flare-dsv41-weightless-hf.sh" "${PUB_ARGS[@]}"
else
  log "=== Phase 3: Skipped (pass --hf-repo ORG/REPO to sign and push to Hugging Face) ==="
fi

HEAD_HINT="${RENDEZVOUS_IP:-<HEAD_IP>}"
cat >&2 <<EOF
[flare-build] Pipeline complete.
[flare-build] Next steps on the DGX Spark cluster:
  1. Launch serving via sparkrun:
       sparkrun run recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml
  2. Verify unsteered + steered HTTP, SSE, /tokenize, and WebSocket /v1/responses:
       ${SCRIPT_DIR}/verify-flare-dsv41-weightless.sh --base-url http://${HEAD_HINT}:8000
EOF
