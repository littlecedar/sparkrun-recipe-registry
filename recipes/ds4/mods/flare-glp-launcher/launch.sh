#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
set -euo pipefail

#####################################################################
# README
#####################################################################
# Per-node serve launcher for the stock Hyperflare runtime + Rust
# flare-glp-proxy TP=4 deployment.
#
#   rank 0    : starts `flare run` bound to loopback (127.0.0.1:18000) and
#               supervises `flare-glp-proxy` on 0.0.0.0:<port>. The proxy
#               probes upstream `/v1/models` and refuses to bind the external
#               port unless the loaded core declares `steering_scale` covering
#               the configured steered alpha. If either process exits, the
#               other is terminated cleanly with SIGTERM.
#   rank r>0  : runs `flare run` for rank r joining rank 0's TCP rendezvous,
#               forwarding SIGTERM/SIGINT so Helios drains CUDA graph replay.
#####################################################################

ROOT="${FLARE_ROOT:-/cache/runtime/flare}"
MODEL=""
REVISION=""
SERVED=""
STEERED=""
STEERED_ALPHA="${FLARE_STEERED_ALPHA:-1.0}"
PORT=""
CORE_ARG=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) MODEL="${2:?--model needs a value}"; shift 2 ;;
    --revision) REVISION="${2:?--revision needs a value}"; shift 2 ;;
    --served-model-name) SERVED="${2:?--served-model-name needs a value}"; shift 2 ;;
    --steered-model-name) STEERED="${2:?--steered-model-name needs a value}"; shift 2 ;;
    --steered-alpha) STEERED_ALPHA="${2:?--steered-alpha needs a value}"; shift 2 ;;
    --port) PORT="${2:?--port needs a value}"; shift 2 ;;
    --core) CORE_ARG="${2:?--core needs a value}"; shift 2 ;;
    *) shift ;;
  esac
done

[[ -n "${SERVED}" && -n "${STEERED}" && -n "${PORT}" ]] || {
  echo "flare-glp-launcher: launch.sh requires --served-model-name NAME --steered-model-name NAME --port N" >&2
  exit 2
}

WORLD="${FLARE_WORLD_SIZE:-4}"
R="${FLARE_NODE_RANK:?FLARE_NODE_RANK missing: the recipe must render it from the launch node_rank template}"
[[ "${R}" =~ ^[0-9]+$ ]] && (( R < WORLD )) || {
  echo "flare-glp-launcher: FLARE_NODE_RANK '${R}' must be an integer in 0..$((WORLD - 1))" >&2
  exit 2
}

LAUNCH_ENV="${ROOT}/launch.env"
[[ -s "${LAUNCH_ENV}" ]] || {
  echo "flare-glp-launcher: ${LAUNCH_ENV} missing: mods/flare-glp-launcher must run before launch.sh" >&2
  exit 2
}
# shellcheck source=/dev/null
. "${LAUNCH_ENV}"

mkdir -p "${ROOT}"/{logs,run,trust,prefix-cache}
LOG="${ROOT}/logs/rank.${R}.log"
PROXY_LOG="${ROOT}/logs/proxy.log"

log() { echo "[flare-glp-launcher] $*" | tee -a "${LOG}"; }
die() { log "FATAL: $*"; exit 2; }

command -v flare >/dev/null || die "flare binary missing from image PATH"
if [[ "${R}" = "0" ]]; then
  command -v flare-glp-proxy >/dev/null || die "flare-glp-proxy binary missing from image PATH"
fi

#####################################################################
# 1. Verify exported TP=4 GLP core path (fail closed if not prepared)
#####################################################################
CORE_PATH="${CORE_ARG:-${FLARE_CORE_PATH:-${ROOT}/core/model.safetensors}}"
if [[ ! -f "${CORE_PATH}" ]]; then
  die "exported Flare core not found at ${CORE_PATH}. Export the TP=${WORLD} GLP core from littlecedar/hyperflare-recipes with --steering-sidecar /cache/runtime/glp/vector.gguf and stage it at ${ROOT}/core/ (or set FLARE_CORE_PATH)."
fi

#####################################################################
# 2. Verify RDMA user-space visibility on multi-host launches
#####################################################################
if (( WORLD > 1 )); then
  if command -v ibv_devices >/dev/null; then
    listed=$(ibv_devices 2>&1 | awk 'NR > 2 && NF { print $1 }' | tr '\n' ' ')
    [[ -n "${listed// }" ]] || die "no RDMA devices visible via ibv_devices: multi-host Flare requires /dev/infiniband and ibverbs-providers"
    log "rank ${R}: RDMA devices visible: ${listed}"
  else
    die "ibv_devices missing from image (install ibverbs-utils)"
  fi
fi

#####################################################################
# 3. Assemble rank-common `flare run` arguments
#####################################################################
RENDEZVOUS_HOST="${FLARE_RENDEZVOUS_HOST:-${FLARE_HEAD:-}}"
RENDEZVOUS_PORT="${FLARE_RENDEZVOUS_PORT:-29800}"
if (( WORLD > 1 )) && [[ -z "${RENDEZVOUS_HOST}" ]]; then
  die "no rendezvous head address available (set FLARE_RENDEZVOUS_HOST or launch via sparkrun cluster mode)"
fi

FLARE_ARGS=(
  run "${CORE_PATH}"
  --gpus 0
  --offline
)

if (( WORLD > 1 )); then
  FLARE_ARGS+=(--rank "${R}" --rendezvous "${RENDEZVOUS_HOST}:${RENDEZVOUS_PORT}")
  if [[ "${FLARE_PRESTAGED:-1}" = "1" ]]; then
    FLARE_ARGS+=(--prestaged)
  fi
  if [[ "${FLARE_ROCE_SWITCH_ONLY:-1}" = "1" ]]; then
    FLARE_ARGS+=(--roce-switch-only)
  fi
fi

if [[ -n "${FLARE_EMBEDDING_STORAGE:-disk}" ]]; then
  FLARE_ARGS+=(--embedding-table-storage "${FLARE_EMBEDDING_STORAGE:-disk}")
fi
if [[ -n "${FLARE_EMBEDDING_CACHE_SIZE:-1GiB}" ]]; then
  FLARE_ARGS+=(--embedding-table-cache-size "${FLARE_EMBEDDING_CACHE_SIZE:-1GiB}")
fi
if [[ -n "${FLARE_MAX_CONCURRENCY:-}" ]]; then
  FLARE_ARGS+=(--max-concurrency "${FLARE_MAX_CONCURRENCY}")
fi
if [[ -n "${FLARE_MEMORY_LIMIT:-}" ]]; then
  FLARE_ARGS+=("--memory-limit=${FLARE_MEMORY_LIMIT}")
fi
if [[ -n "${FLARE_MTP_DRAFT_TOKENS:-}" ]]; then
  FLARE_ARGS+=(--mtp-draft-tokens "${FLARE_MTP_DRAFT_TOKENS}")
fi

TRUST_STORE="${FLARE_TRUST_STORE:-${ROOT}/trust/trust.toml}"
if [[ -f "${TRUST_STORE}" ]]; then
  FLARE_ARGS+=(--trust-store "${TRUST_STORE}")
fi
PUBLISHER_KEY="${FLARE_PUBLISHER_KEYS:-${ROOT}/trust/publisher.json}"
if [[ -f "${PUBLISHER_KEY}" ]]; then
  FLARE_ARGS+=(--publisher-keys "${PUBLISHER_KEY}")
fi

if [[ -n "${FLARE_EXTRA_ARGS:-}" ]]; then
  read -r -a EXTRA_ARR <<< "${FLARE_EXTRA_ARGS}"
  FLARE_ARGS+=("${EXTRA_ARR[@]}")
fi

#####################################################################
# 4. Worker ranks (1..WORLD-1): supervise `flare run` with clean drain
#####################################################################
if [[ "${R}" != "0" ]]; then
  log "rank ${R}: starting flare run (${CORE_PATH}, rendezvous=${RENDEZVOUS_HOST}:${RENDEZVOUS_PORT})"
  flare "${FLARE_ARGS[@]}" > >(tee -a "${LOG}") 2>&1 &
  FPID=$!
  on_worker_term() {
    log "rank ${R}: stopping flare (SIGTERM)"
    kill -TERM "${FPID}" 2>/dev/null || true
    wait "${FPID}" 2>/dev/null || true
    exit 0
  }
  trap on_worker_term TERM INT
  if wait "${FPID}"; then rc=0; else rc=$?; fi
  log "rank ${R}: flare exited (rc ${rc})"
  exit "${rc}"
fi

#####################################################################
# 5. Rank 0: loopback `flare run` + front-door `flare-glp-proxy`
#####################################################################
INTERNAL_PORT="${FLARE_INTERNAL_PORT:-18000}"
[[ "${INTERNAL_PORT}" != "${PORT}" ]] || die "FLARE_INTERNAL_PORT (${INTERNAL_PORT}) must differ from external --port (${PORT})"

AUTH="${FLARE_AUTH:-0}"
KEY="${ROOT}/run/api-key"
FLARE_AUTH_ARGS=()
PROXY_AUTH_ARGS=()
if [[ "${AUTH}" = "1" ]]; then
  [[ -s "${KEY}" ]] || die "FLARE_AUTH=1 but ${KEY} is missing: mods/flare-glp-launcher must run first"
  chmod 600 "${KEY}"
  FLARE_AUTH_ARGS=(--api-key-file "${KEY}")
  PROXY_AUTH_ARGS=(--api-key-file "${KEY}")
fi

FLARE_ARGS+=(
  --host 127.0.0.1
  --port "${INTERNAL_PORT}"
  --served-model-name "${SERVED}"
  --no-advertise
  "${FLARE_AUTH_ARGS[@]}"
)

log "rank 0: starting flare on 127.0.0.1:${INTERNAL_PORT} (model=${MODEL:-n/a}, rev=${REVISION:-n/a}, primary=${SERVED}, core=${CORE_PATH})"
flare "${FLARE_ARGS[@]}" > >(tee -a "${LOG}") 2>&1 &
FPID=$!

PPID_PROXY=""
on_head_term() {
  log "rank 0: stopping flare-glp-proxy then flare (SIGTERM)"
  [[ -n "${PPID_PROXY}" ]] && kill -TERM "${PPID_PROXY}" 2>/dev/null || true
  [[ -n "${PPID_PROXY}" ]] && wait "${PPID_PROXY}" 2>/dev/null || true
  kill -TERM "${FPID}" 2>/dev/null || true
  wait "${FPID}" 2>/dev/null || true
  exit 0
}
trap on_head_term TERM INT

PARAM_NAME="${FLARE_STEER_PARAM:-steering_scale}"
ALLOW_OVERRIDE="${FLARE_ALLOW_ALPHA_OVERRIDE:-true}"
STARTUP_TIMEOUT="${FLARE_PROXY_STARTUP_TIMEOUT:-1800s}"
MAX_BODY_BYTES="${FLARE_PROXY_MAX_BODY_BYTES:-134217728}"

log "rank 0: starting flare-glp-proxy on 0.0.0.0:${PORT} -> 127.0.0.1:${INTERNAL_PORT} (steered=${STEERED}, ${PARAM_NAME}=${STEERED_ALPHA}, allow_override=${ALLOW_OVERRIDE})"
flare-glp-proxy \
  --listen "0.0.0.0:${PORT}" \
  --upstream "http://127.0.0.1:${INTERNAL_PORT}" \
  --primary-model "${SERVED}" \
  --steered-model "${STEERED}" \
  --param-name "${PARAM_NAME}" \
  --steered-alpha "${STEERED_ALPHA}" \
  --allow-alpha-override "${ALLOW_OVERRIDE}" \
  --max-body-bytes "${MAX_BODY_BYTES}" \
  --startup-timeout "${STARTUP_TIMEOUT}" \
  "${PROXY_AUTH_ARGS[@]}" \
  > >(tee -a "${PROXY_LOG}") 2>&1 &
PPID_PROXY=$!

if wait -n "${FPID}" "${PPID_PROXY}"; then rc=0; else rc=$?; fi
log "rank 0: a serve process exited (rc ${rc}); draining remaining process"
kill -TERM "${PPID_PROXY}" 2>/dev/null || true
kill -TERM "${FPID}" 2>/dev/null || true
wait "${PPID_PROXY}" 2>/dev/null || true
wait "${FPID}" 2>/dev/null || true
exit "${rc}"
