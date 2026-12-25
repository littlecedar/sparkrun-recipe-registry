#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Orchestrate 4-rank TP=4 Ignition export for DeepSeek-V4.1-Flash-1214 with
# baked GLP v3 steering (`glp.dsv41-flash-1214-GLP-40-L1-30.gguf`) across four
# DGX Spark (GB10, SM121) hosts, verify all four ranks offline with
# `flare inspect`, and optionally stage the signed development core + trust
# files into sparkrun's model-keyed local `/cache/runtime/flare/{core,trust}`
# directory on every rank. Local core staging is legacy/development-only;
# published-source serving resolves the published HF snapshot through
# `flare_glp.source` and materializes a hardlinked core tree in the configured
# HF cache that Flare serves directly.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_BIN="${DOCKER_BIN:-docker}"

HOSTS_CSV=""
RENDEZVOUS_IP=""
RENDEZVOUS_PORT="29630"
PREPARE_IMAGE="littlecedar-flare-prepare:dsv41-weightless-acc2dca5"

MODEL_REPO="deepseek-ai/DeepSeek-V4.1-Flash-1214"
MODEL_REVISION="1589ebaad349c28fa53ee02584ff0b48c1728522"

GLP_REPO="msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40"
GLP_REVISION="6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2"
GLP_FILE="glp.dsv41-flash-1214-GLP-40-L1-30.gguf"
GLP_SHA256="8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633"
GLP_PATH=""

HF_HOME_HOST="${HF_HOME:-$HOME/.cache/huggingface}"
HF_RO=0
WORK_ROOT_OVERRIDE=""
SPARKRUN_CACHE_OVERRIDE=""
STAGE_DIR_OVERRIDE=""

PROFILE="sparkarena"
PREFILL_CHUNK_SIZE=""
MLA_COMPUTE_MODE=""
NATIVE_DENSE_ACTIVATIONS=0
ROCE_SPIN_LIMIT="20000000"
REUSE_WEIGHTS=0
EXTRA_IGNITION_ARGS=""
DO_STAGE=1
FORCE_STAGE=0
SKIP_IDLE_GPU_CHECK=0

SSH_USER=""
SSH_KEY=""
SSH_OPTS=""
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: export-flare-dsv41-weightless-core.sh --hosts H0,H1,H2,H3 --rendezvous-ip IPV4 [OPTIONS]

Run 4-rank TP=4 Ignition preparation for DeepSeek-V4.1-Flash-1214 with baked
GLP-L40 v3 steering on four DGX Spark (GB10) hosts, verify all four ranks, and
optionally stage a local development core into sparkrun's
`/cache/runtime/flare/{core,trust}` on each rank (legacy local staging; for
published-source serving pass --no-stage and use the published HF snapshot via
flare_glp.source).

Required:
  --hosts LIST               Comma-separated list of 4 distinct Spark hosts in
                             rank order 0,1,2,3 (rank 0 is head)
  --rendezvous-ip IPV4       Rank 0 IPv4 address reachable by ranks 1-3

Options:
  --rendezvous-port PORT     Rank 0 Ignition rendezvous TCP port (default: 29630)
  --prepare-image REF        Preparation Docker image on all 4 hosts
                             (default: littlecedar-flare-prepare:dsv41-weightless-acc2dca5)
  --hf-home DIR              Configured Hugging Face cache host path mounted at
                             /cache/huggingface on every rank
                             (default: $HF_HOME or $HOME/.cache/huggingface)
  --hf-ro                    Mount --hf-home read-only inside preparation containers
  --glp-path PATH            Explicit host path to the GLP v3 GGUF file (default:
                             resolved from --hf-home snapshot and SHA-256 verified)
  --glp-sha256 HEX           Expected SHA-256 of the GLP GGUF file
  --model-repo REPO          Source checkpoint repository
                             (default: deepseek-ai/DeepSeek-V4.1-Flash-1214)
  --model-revision SHA       Source checkpoint commit SHA
                             (default: 1589ebaad349c28fa53ee02584ff0b48c1728522)
  --work-root DIR            Per-host preparation work directory
                             (default: $HOME/.cache/flare-glp-prep on each host)
  --sparkrun-cache-dir DIR   Per-host sparkrun cache directory used to compute
                             the /cache/runtime mount leaf
                             (default: $HOME/.cache/sparkrun on each host)
  --stage-dir DIR            Explicit per-host `/cache/runtime/flare` destination
                             for legacy local staging (overrides
                             --sparkrun-cache-dir leaf derivation)
  --profile NAME             sparkarena | sparkarena-longctx | minimal
                             (default: sparkarena)
                               sparkarena: proven GB10 TP=4 flags (mc=32,
                                 chunk=8192, packed-prefill, dspark draft=7,
                                 graph-budget=80, token-cap=256, nvfp4/fp8,
                                 csf, bf16 mla, row-shard prefill+attn, vps)
                               sparkarena-longctx: sparkarena flags with
                                 chunk=16384 for long-context (default chunk
                                 only; monitor the host memory floor and KV)
                               minimal:    recipe defaults with mc=32, chunk=8192
  --prefill-chunk-size N     Prompt tokens per prefill step, multiple of 64
                             (default: 16384 for sparkarena-longctx, 8192 otherwise)
  --native-dense-activations Opt-in: pass --native-dense-activations (requires
                             preparation image support)
  --mla-compute-mode MODE    Opt-in: MLA compute mode (sparkarena default: bf16)
  --roce-spin-limit N        Ignition RoCE spin limit (default: 20000000)
  --reuse-weights            Pass --reuse-weights to ignition export
  --extra-ignition-args STR  Additional flags appended to rank 0 `ignition export`
                             (must not set --prefill-chunk-size,
                             --native-dense-activations, --mla-compute-mode,
                             or --roce-spin-limit)
  --no-stage                 Skip legacy local staging to sparkrun runtime-cache
                             (recommended for published-source serving)
  --force-stage              Replace an existing local staged core (moves prior core aside)
  --skip-idle-gpu-check      Skip verifying GPU 0 has no active compute processes
  --ssh-user USER            SSH username for remote hosts
  --ssh-key PATH             SSH identity file for remote hosts
  --ssh-opts OPTS            Additional SSH flags (space-separated)
  --dry-run                  Print the resolved multi-host plan without executing
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-export] %s\n' "$*" >&2; }
die() { printf '[flare-export] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hosts) HOSTS_CSV="${2:?--hosts requires H0,H1,H2,H3}"; shift 2 ;;
    --rendezvous-ip) RENDEZVOUS_IP="${2:?--rendezvous-ip requires an IPv4 address}"; shift 2 ;;
    --rendezvous-port) RENDEZVOUS_PORT="${2:?--rendezvous-port requires a port}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --hf-home) HF_HOME_HOST="${2:?--hf-home requires a path}"; shift 2 ;;
    --hf-ro) HF_RO=1; shift ;;
    --glp-path) GLP_PATH="${2:?--glp-path requires a path}"; shift 2 ;;
    --glp-sha256) GLP_SHA256="${2:?--glp-sha256 requires a hex digest}"; shift 2 ;;
    --model-repo) MODEL_REPO="${2:?--model-repo requires a value}"; shift 2 ;;
    --model-revision) MODEL_REVISION="${2:?--model-revision requires a value}"; shift 2 ;;
    --work-root) WORK_ROOT_OVERRIDE="${2:?--work-root requires a path}"; shift 2 ;;
    --sparkrun-cache-dir) SPARKRUN_CACHE_OVERRIDE="${2:?--sparkrun-cache-dir requires a path}"; shift 2 ;;
    --stage-dir) STAGE_DIR_OVERRIDE="${2:?--stage-dir requires a path}"; shift 2 ;;
    --profile) PROFILE="${2:?--profile requires sparkarena|sparkarena-longctx|minimal}"; shift 2 ;;
    --prefill-chunk-size) PREFILL_CHUNK_SIZE="${2:?--prefill-chunk-size requires an integer}"; shift 2 ;;
    --native-dense-activations) NATIVE_DENSE_ACTIVATIONS=1; shift ;;
    --mla-compute-mode) MLA_COMPUTE_MODE="${2:?--mla-compute-mode requires a value}"; shift 2 ;;
    --roce-spin-limit) ROCE_SPIN_LIMIT="${2:?--roce-spin-limit requires an integer}"; shift 2 ;;
    --reuse-weights) REUSE_WEIGHTS=1; shift ;;
    --extra-ignition-args) EXTRA_IGNITION_ARGS="${2:?--extra-ignition-args requires a value}"; shift 2 ;;
    --no-stage) DO_STAGE=0; shift ;;
    --force-stage) FORCE_STAGE=1; shift ;;
    --skip-idle-gpu-check) SKIP_IDLE_GPU_CHECK=1; shift ;;
    --ssh-user) SSH_USER="${2:?--ssh-user requires a value}"; shift 2 ;;
    --ssh-key) SSH_KEY="${2:?--ssh-key requires a path}"; shift 2 ;;
    --ssh-opts) SSH_OPTS="${2:?--ssh-opts requires a value}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

[[ -n "${HOSTS_CSV}" ]] || die "--hosts H0,H1,H2,H3 is required"
[[ -n "${RENDEZVOUS_IP}" ]] || die "--rendezvous-ip IPV4 is required"
case "${PROFILE}" in
  sparkarena|sparkarena-longctx|minimal) ;;
  *) die "--profile must be sparkarena, sparkarena-longctx, or minimal (got: ${PROFILE})" ;;
esac

if [[ -z "${PREFILL_CHUNK_SIZE}" ]]; then
  if [[ "${PROFILE}" == "sparkarena-longctx" ]]; then
    PREFILL_CHUNK_SIZE=16384
  else
    PREFILL_CHUNK_SIZE=8192
  fi
fi
[[ "${PREFILL_CHUNK_SIZE}" =~ ^[1-9][0-9]*$ ]] \
  || die "--prefill-chunk-size must be a positive integer (got: ${PREFILL_CHUNK_SIZE})"
(( PREFILL_CHUNK_SIZE % 64 == 0 )) \
  || die "--prefill-chunk-size must be a multiple of 64 (got: ${PREFILL_CHUNK_SIZE})"

if [[ -z "${MLA_COMPUTE_MODE}" && "${PROFILE}" != "minimal" ]]; then
  MLA_COMPUTE_MODE="bf16"
fi
if [[ -n "${MLA_COMPUTE_MODE}" ]]; then
  [[ "${MLA_COMPUTE_MODE}" =~ ^[A-Za-z0-9._-]+$ ]] \
    || die "--mla-compute-mode must be a non-empty flag value (got: ${MLA_COMPUTE_MODE})"
fi
[[ "${ROCE_SPIN_LIMIT}" =~ ^[1-9][0-9]*$ ]] \
  || die "--roce-spin-limit must be a positive integer (got: ${ROCE_SPIN_LIMIT})"
(( ROCE_SPIN_LIMIT <= 4294967295 )) \
  || die "--roce-spin-limit must be at most 4294967295 (got: ${ROCE_SPIN_LIMIT})"

declare -a EXTRA_IGN_ARR=()
if [[ -n "${EXTRA_IGNITION_ARGS}" ]]; then
  read -r -a EXTRA_IGN_ARR <<< "${EXTRA_IGNITION_ARGS}"
fi
for _extra_arg in "${EXTRA_IGN_ARR[@]}"; do
  case "${_extra_arg}" in
    --prefill-chunk-size|--prefill-chunk-size=*)
      die "--extra-ignition-args must not set --prefill-chunk-size; use --prefill-chunk-size or --profile sparkarena-longctx" ;;
    --native-dense-activations|--native-dense-activations=*)
      die "--extra-ignition-args must not set --native-dense-activations; use --native-dense-activations" ;;
    --mla-compute-mode|--mla-compute-mode=*)
      die "--extra-ignition-args must not set --mla-compute-mode; use --mla-compute-mode" ;;
    --roce-spin-limit|--roce-spin-limit=*)
      die "--extra-ignition-args must not set --roce-spin-limit; use --roce-spin-limit" ;;
  esac
done

# Validate IPv4 (non-loopback, non-unspecified) and port range.
python3 - "${RENDEZVOUS_IP}" "${RENDEZVOUS_PORT}" <<'PY' || exit 2
import ipaddress, sys
ip = ipaddress.IPv4Address(sys.argv[1])
if ip.is_loopback or ip.is_unspecified:
    raise SystemExit(f"[flare-export] FATAL: --rendezvous-ip must be reachable across hosts, not {ip}")
port = int(sys.argv[2])
if not (1 <= port <= 65535):
    raise SystemExit(f"[flare-export] FATAL: --rendezvous-port must be in 1..65535, got {port}")
PY

IFS=',' read -r -a RAW_HOSTS <<< "${HOSTS_CSV}"
HOSTS=()
for h in "${RAW_HOSTS[@]}"; do
  h="${h// /}"
  [[ -n "${h}" ]] && HOSTS+=("${h}")
done
WORLD="${#HOSTS[@]}"
[[ "${WORLD}" -eq 4 ]] || die "TP=4 export requires exactly 4 distinct hosts in --hosts (got ${WORLD})"
if [[ "$(printf '%s\n' "${HOSTS[@]}" | sort -u | wc -l)" -ne "${WORLD}" ]]; then
  die "--hosts contains duplicate entries: ${HOSTS_CSV}"
fi

# Compute sparkrun's exact runtime-cache model_key (matching sparkrun/core/runtime_cache.py).
MODEL_KEY="$(python3 - "${MODEL_REPO}" "${MODEL_REVISION}" <<'PY'
import hashlib, re, sys
model, rev = sys.argv[1], sys.argv[2]
identity = f"{model}@{rev}"
short_hash = hashlib.sha256(identity.encode("utf-8", "replace")).hexdigest()[:8]
label = model.rstrip("/").rsplit("/", 1)[-1] if model.startswith("/") else model
cleaned = label.strip().replace("/", "__")
cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", cleaned)
cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-._")
cleaned = cleaned[:48].strip("-._") or "unknown"
print(f"{cleaned}-{short_hash}")
PY
)"

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-$$"
RENDEZVOUS="${RENDEZVOUS_IP}:${RENDEZVOUS_PORT}"
GLP_REPO_DIR="models--${GLP_REPO//\//--}"
MODEL_REPO_DIR="models--${MODEL_REPO//\//--}"

SSH_CMD=(ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=30 -o ServerAliveCountMax=6)
[[ -n "${SSH_KEY}" ]] && SSH_CMD+=(-i "${SSH_KEY}")
if [[ -n "${SSH_OPTS}" ]]; then
  read -r -a EXTRA_SSH_ARR <<< "${SSH_OPTS}"
  SSH_CMD+=("${EXTRA_SSH_ARR[@]}")
fi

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

ssh_target() {
  local host="${1}"
  if [[ -n "${SSH_USER}" && "${host}" != *@* ]]; then
    printf '%s@%s' "${SSH_USER}" "${host}"
  else
    printf '%s' "${host}"
  fi
}

# Execute a shell snippet (read from stdin) on target host with positional args.
run_host_script() {
  local host="${1}"; shift
  if is_local_host "${host}"; then
    bash -s -- "$@"
  else
    local target qargs=""
    target="$(ssh_target "${host}")"
    for arg in "$@"; do
      qargs+=" $(printf '%q' "${arg}")"
    done
    "${SSH_CMD[@]}" "${target}" "bash -s --${qargs}"
  fi
}

# Execute shell source from fd 3 while leaving stdin available for data. This
# keeps secret payloads out of local process arguments and remote SSH commands.
run_host_script_with_stdin() {
  local host="${1}"; shift
  local script
  script="$(cat <&3)"
  if is_local_host "${host}"; then
    bash -c "${script}" -- "$@"
  else
    local target qargs=""
    target="$(ssh_target "${host}")"
    for arg in "$@"; do
      qargs+=" $(printf '%q' "${arg}")"
    done
    "${SSH_CMD[@]}" "${target}" "bash -c $(printf '%q' "${script}") --${qargs}"
  fi
}

# Assemble rank-0 `ignition export` arguments inside the preparation container.
IGNITION_EXPORT_ARGS=(
  ignition export
  --config /work/private/config.toml
  --gpus 0
  --ranks "${WORLD}"
  --rendezvous "${RENDEZVOUS}"
  --verbose
  --steering-sidecar /work/glp/vector.gguf
  --roce-spin-limit "${ROCE_SPIN_LIMIT}"
)

if [[ "${PROFILE}" == "sparkarena" || "${PROFILE}" == "sparkarena-longctx" ]]; then
  IGNITION_EXPORT_ARGS+=(
    --max-concurrency 32
    --prefill-chunk-size "${PREFILL_CHUNK_SIZE}"
    --packed-prefill
    --speculative-method dspark
    --mtp-draft-tokens 7
    --speculative-graph-budget 80
    --speculative-token-capacity 256
    --draft-head-quantization nvfp4
    --markov-head-quantization fp8
    --expert-scale-compression csf
    --mla-compute-mode "${MLA_COMPUTE_MODE:-bf16}"
    --row-shard-prefill
    --row-shard-attention
    --vocabulary-parallel-sampling
    --image-concurrency 4
    --compile-workers 2
    --autotune-effort default
  )
else
  IGNITION_EXPORT_ARGS+=(
    --max-concurrency 32
    --prefill-chunk-size "${PREFILL_CHUNK_SIZE}"
    --compile-workers 2
    --image-concurrency 4
  )
  if [[ -n "${MLA_COMPUTE_MODE}" ]]; then
    IGNITION_EXPORT_ARGS+=(--mla-compute-mode "${MLA_COMPUTE_MODE}")
  fi
fi

if [[ "${NATIVE_DENSE_ACTIVATIONS}" == "1" ]]; then
  IGNITION_EXPORT_ARGS+=(--native-dense-activations)
fi

[[ "${REUSE_WEIGHTS}" == "1" ]] && IGNITION_EXPORT_ARGS+=(--reuse-weights)
if (( ${#EXTRA_IGN_ARR[@]} > 0 )); then
  IGNITION_EXPORT_ARGS+=("${EXTRA_IGN_ARR[@]}")
fi
IGNITION_EXPORT_ARGS+=(-- "${MODEL_REPO}@${MODEL_REVISION}")

if [[ "${DRY_RUN}" == "1" ]]; then
  cat <<EOF
[dry-run] TP=${WORLD} Ignition GLP v3 export plan
  run_id:        ${RUN_ID}
  hosts:         ${HOSTS[*]} (rank 0 = ${HOSTS[0]})
  rendezvous:    ${RENDEZVOUS}
  prepare_image: ${PREPARE_IMAGE}
  hf_home:       ${HF_HOME_HOST} (mount: /cache/huggingface, ro=${HF_RO})
  glp_vector:    ${GLP_PATH:-${HF_HOME_HOST}/hub/${GLP_REPO_DIR}/snapshots/${GLP_REVISION}/${GLP_FILE}}
  glp_sha256:    ${GLP_SHA256}
  profile:       ${PROFILE}
  prefill_chunk: ${PREFILL_CHUNK_SIZE}
  mla_compute:   ${MLA_COMPUTE_MODE:-<unset>}
  native_dense:  ${NATIVE_DENSE_ACTIVATIONS}
  roce_spin:     ${ROCE_SPIN_LIMIT}
  model_key:     ${MODEL_KEY}
  stage_dir:     ${STAGE_DIR_OVERRIDE:-<HOST_HOME>/.cache/sparkrun/runtime-cache/vllm/${MODEL_KEY}/flare}
  rank 0 cmd:    ${IGNITION_EXPORT_ARGS[*]}
  rank 1..3 cmd: ignition join ${RENDEZVOUS} --rank <R> --ranks ${WORLD} --gpu 0 --config /work/private/config.toml
EOF
  exit 0
fi

# Resolve optional HF token (environment or ~/.cache/huggingface/token) for
# gated Hub reads if the checkpoint is not yet fully cached in HF_HOME.
HF_TOKEN_VALUE="${HF_TOKEN:-}"
if [[ -z "${HF_TOKEN_VALUE}" && -f "${HOME}/.cache/huggingface/token" ]]; then
  HF_TOKEN_VALUE="$(tr -d '\r\n' < "${HOME}/.cache/huggingface/token")"
fi

declare -a HOST_WORK_ROOTS=()
declare -a HOST_STAGE_DIRS=()
declare -a HOST_GPU_UUIDS=()
declare -a ACTIVE_CONTAINERS=()
declare -a RANK_PIDS=()

cleanup() {
  local rc=$?
  for pid in "${RANK_PIDS[@]:-}"; do
    [[ -n "${pid}" ]] && kill -TERM "${pid}" 2>/dev/null || true
  done
  for entry in "${ACTIVE_CONTAINERS[@]:-}"; do
    local chost="${entry%%|*}"
    local cname="${entry#*|}"
    run_host_script "${chost}" "${DOCKER_BIN}" "${cname}" <<'REMOTE' >/dev/null 2>&1 || true
"$1" rm -f "$2" >/dev/null 2>&1 || true
REMOTE
  done
  # Always scrub temporary HF token env files on every host.
  for i in "${!HOSTS[@]}"; do
    local wroot="${HOST_WORK_ROOTS[$i]:-}"
    [[ -n "${wroot}" ]] || continue
    run_host_script "${HOSTS[$i]}" "${wroot}" <<'REMOTE' >/dev/null 2>&1 || true
rm -f "$1/private/hf.env"
REMOTE
  done
  return "${rc}"
}
trap cleanup EXIT INT TERM

#####################################################################
# 1. Preflight all four hosts & stage verified GLP GGUF from configured HF cache
#####################################################################
log "preflighting ${WORLD} Spark hosts (${HOSTS[*]})"
for i in "${!HOSTS[@]}"; do
  host="${HOSTS[$i]}"
  out="$(run_host_script "${host}" \
    "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${HF_HOME_HOST}" "${GLP_PATH}" \
    "${GLP_REPO_DIR}" "${GLP_REVISION}" "${GLP_FILE}" "${GLP_SHA256}" \
    "${MODEL_REPO_DIR}" "${MODEL_REVISION}" "${WORK_ROOT_OVERRIDE}" \
    "${SPARKRUN_CACHE_OVERRIDE}" "${STAGE_DIR_OVERRIDE}" "${MODEL_KEY}" \
    "${SKIP_IDLE_GPU_CHECK}" "${GLP_REPO}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; PREPARE_IMAGE="$2"; HF_HOME_HOST="$3"; GLP_PATH="$4"
GLP_REPO_DIR="$5"; GLP_REVISION="$6"; GLP_FILE="$7"; GLP_SHA256="$8"
MODEL_REPO_DIR="$9"; MODEL_REVISION="${10}"; WORK_ROOT_OVERRIDE="${11}"
SPARKRUN_CACHE_OVERRIDE="${12}"; STAGE_DIR_OVERRIDE="${13}"; MODEL_KEY="${14}"
SKIP_IDLE="${15}"; GLP_REPO="${16}"

arch="$(uname -m)"
[[ "${arch}" == "aarch64" ]] || { echo "expected aarch64 (DGX Spark), got ${arch}" >&2; exit 2; }
for bin in "${DOCKER_BIN}" nvidia-smi sha256sum python3 tar; do
  command -v "${bin}" >/dev/null || { echo "missing required executable: ${bin}" >&2; exit 2; }
done
[[ -d /dev/infiniband ]] || { echo "/dev/infiniband missing (multi-host Flare requires RDMA)" >&2; exit 2; }
"${DOCKER_BIN}" image inspect "${PREPARE_IMAGE}" >/dev/null 2>&1 \
  || { echo "preparation image not found locally: ${PREPARE_IMAGE}" >&2; exit 2; }

if [[ "${SKIP_IDLE}" != "1" ]]; then
  busy="$(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits | tr -d '[:space:]')"
  [[ -z "${busy}" ]] || { echo "GPU compute processes are active (pids: ${busy}); stop them before export" >&2; exit 2; }
fi

gpu_uuid="$(nvidia-smi --id=0 --query-gpu=uuid --format=csv,noheader | head -n1 | tr -d '\r\n')"
[[ -n "${gpu_uuid}" ]] || { echo "cannot query GPU 0 UUID" >&2; exit 2; }

[[ -d "${HF_HOME_HOST}" ]] || { echo "configured HF cache directory not found: ${HF_HOME_HOST}" >&2; exit 2; }

# Resolve GLP GGUF from explicit --glp-path or configured HF cache snapshot.
glp_src=""
if [[ -n "${GLP_PATH}" ]]; then
  [[ -f "${GLP_PATH}" ]] || { echo "--glp-path not found: ${GLP_PATH}" >&2; exit 2; }
  glp_src="${GLP_PATH}"
else
  hub_root="${HF_HOME_HOST%/}/hub"
  for candidate in \
    "${hub_root}/${GLP_REPO_DIR}/snapshots/${GLP_REVISION}/${GLP_FILE}" \
    "${hub_root}/${GLP_REPO_DIR}"/snapshots/"${GLP_REVISION}"*/"${GLP_FILE}" \
    "${hub_root}/${GLP_REPO_DIR}"/snapshots/*/"${GLP_FILE}"; do
    if [[ -f "${candidate}" ]]; then
      glp_src="${candidate}"
      break
    fi
  done
  if [[ -z "${glp_src}" ]]; then
    cat >&2 <<MSG
GLP v3 GGUF not found in configured HF cache under ${hub_root}/${GLP_REPO_DIR}/snapshots/.
Download it once into the configured HF cache:
  HF_HOME=${HF_HOME_HOST} hf download ${GLP_REPO} ${GLP_FILE} --revision ${GLP_REVISION}
MSG
    exit 2
  fi
fi

actual_sha="$(sha256sum "${glp_src}" | awk '{print $1}')"
if [[ "${actual_sha}" != "${GLP_SHA256}" ]]; then
  echo "GLP GGUF sha256 mismatch at ${glp_src}: expected ${GLP_SHA256}, got ${actual_sha}" >&2
  exit 2
fi

work_root="${WORK_ROOT_OVERRIDE:-${HOME}/.cache/flare-glp-prep}"
sparkrun_cache="${SPARKRUN_CACHE_OVERRIDE:-${HOME}/.cache/sparkrun}"
stage_dir="${STAGE_DIR_OVERRIDE:-${sparkrun_cache%/}/runtime-cache/vllm/${MODEL_KEY}/flare}"

mkdir -p -m 700 "${work_root}" "${work_root}/private" "${work_root}/home" \
  "${work_root}/kernels" "${work_root}/exports" "${work_root}/logs" \
  "${work_root}/trust" "${work_root}/glp"

# Stage a verified regular-file copy into work_root/glp/vector.gguf so every
# rank mounts identical /work/glp/vector.gguf with no symlink ambiguity.
dest="${work_root}/glp/vector.gguf"
if [[ ! -f "${dest}" ]] || [[ "$(sha256sum "${dest}" | awk '{print $1}')" != "${GLP_SHA256}" ]]; then
  tmp="${dest}.new.$$"
  cp -fL "${glp_src}" "${tmp}"
  [[ "$(sha256sum "${tmp}" | awk '{print $1}')" == "${GLP_SHA256}" ]] || { rm -f "${tmp}"; echo "staged GLP copy failed sha256" >&2; exit 2; }
  chmod 644 "${tmp}"
  mv -f "${tmp}" "${dest}"
fi

model_cached="no"
if [[ -d "${HF_HOME_HOST%/}/hub/${MODEL_REPO_DIR}/snapshots/${MODEL_REVISION}" ]]; then
  model_cached="yes"
fi

printf 'WORK_ROOT=%s\nSTAGE_DIR=%s\nGPU_UUID=%s\nGLP_SRC=%s\nMODEL_CACHED=%s\n' \
  "${work_root}" "${stage_dir}" "${gpu_uuid}" "${glp_src}" "${model_cached}"
REMOTE
  )" || die "preflight failed on host ${host}"

  wroot="$(printf '%s\n' "${out}" | awk -F= '$1=="WORK_ROOT"{print $2}')"
  sdir="$(printf '%s\n' "${out}" | awk -F= '$1=="STAGE_DIR"{print $2}')"
  guuid="$(printf '%s\n' "${out}" | awk -F= '$1=="GPU_UUID"{print $2}')"
  gsrc="$(printf '%s\n' "${out}" | awk -F= '$1=="GLP_SRC"{print $2}')"
  mcached="$(printf '%s\n' "${out}" | awk -F= '$1=="MODEL_CACHED"{print $2}')"

  HOST_WORK_ROOTS+=("${wroot}")
  HOST_STAGE_DIRS+=("${sdir}")
  HOST_GPU_UUIDS+=("${guuid}")
  log "rank ${i} (${host}): GPU=${guuid}, GLP verified (${gsrc}), checkpoint_cached=${mcached}"
done

if [[ "$(printf '%s\n' "${HOST_GPU_UUIDS[@]}" | sort -u | wc -l)" -ne "${WORLD}" ]]; then
  die "hosts resolved to duplicate GPU 0 UUIDs (${HOST_GPU_UUIDS[*]}); use 4 distinct physical Sparks"
fi

#####################################################################
# 2. Seed shared 0600 agent.token, config.toml, hf.env & dev publisher trust
#####################################################################
AGENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
AGENT_TOKEN_SHA="$(printf '%s' "${AGENT_TOKEN}" | sha256sum | awk '{print $1}')"

log "seeding shared preparation token (sha256=${AGENT_TOKEN_SHA:0:12}...) and config.toml across ${WORLD} ranks"
for i in "${!HOSTS[@]}"; do
  host="${HOSTS[$i]}"
  wroot="${HOST_WORK_ROOTS[$i]}"
  actual_tok_sha="$(
    printf '%s\n%s\n' "${AGENT_TOKEN}" "${HF_TOKEN_VALUE}" | \
    run_host_script_with_stdin "${host}" "${wroot}" 3<<'REMOTE'
set -euo pipefail
wroot="$1"
IFS= read -r token || { echo "missing preparation token input" >&2; exit 2; }
IFS= read -r hf_token || { echo "missing HF token input line" >&2; exit 2; }
[[ -n "${token}" ]] || { echo "preparation token must not be empty" >&2; exit 2; }
umask 077
printf '%s' "${token}" > "${wroot}/private/agent.token.new.$$"
chmod 600 "${wroot}/private/agent.token.new.$$"
mv -f "${wroot}/private/agent.token.new.$$" "${wroot}/private/agent.token"

cat > "${wroot}/private/config.toml.new.$$" <<'TOML'
[paths]
hub_cache = "/cache/huggingface/hub"
kernel_cache = "/work/kernels"
core_cache = "/work/exports"
cuda = "/usr/local/cuda"

[preparation]
checkpoint_token_file = "/work/private/agent.token"
TOML
chmod 600 "${wroot}/private/config.toml.new.$$"
mv -f "${wroot}/private/config.toml.new.$$" "${wroot}/private/config.toml"

if [[ -n "${hf_token}" ]]; then
  printf 'HF_TOKEN=%s\n' "${hf_token}" > "${wroot}/private/hf.env.new.$$"
else
  : > "${wroot}/private/hf.env.new.$$"
fi
chmod 600 "${wroot}/private/hf.env.new.$$"
mv -f "${wroot}/private/hf.env.new.$$" "${wroot}/private/hf.env"

sha256sum "${wroot}/private/agent.token" | awk '{print $1}'
REMOTE
  )"
  [[ "${actual_tok_sha}" == "${AGENT_TOKEN_SHA}" ]] \
    || die "${host}: checkpoint token digest mismatch"
done

# Initialize (or reuse) rank 0's local development Ed25519 signer and export its
# public profile + trust.toml to every host (private key never leaves rank 0).
log "initializing rank 0 development publisher profile and distributing public trust files"
DEV_PROFILE_JSON="$(
  run_host_script "${HOSTS[0]}" "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${HOST_WORK_ROOTS[0]}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; PREPARE_IMAGE="$2"; WROOT="$3"
"${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WROOT},dst=/work" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  "${PREPARE_IMAGE}" \
  /opt/flare/.venv/bin/python -c "\
from ignition.cli.config import Configuration; \
from ignition.development import publisher, profile; \
c = Configuration.load('/work/private/config.toml'); \
p = publisher(c); \
print(profile(c, p).read_text())"
REMOTE
)"

TRUST_BUNDLE="$(python3 - "${DEV_PROFILE_JSON}" <<'PY'
import hashlib, json, sys
profile = json.loads(sys.argv[1])
if not isinstance(profile, list) or len(profile) != 1:
    raise SystemExit("expected exactly one development publisher profile")
row = profile[0]
key = bytes(row["public_key"])
if len(key) != 32:
    raise SystemExit("invalid Ed25519 public key length")
ns = row["namespace"]
name = row.get("name", "Local development signer")
fp = hashlib.sha256(key).hexdigest()
trust_toml = (
    f'[[trusted]]\n'
    f'fingerprint = "{fp}"\n'
    f'namespace = {json.dumps(ns)}\n'
    f'public_key = "{key.hex()}"\n'
    f'name = {json.dumps(name)}\n'
    f'identity = "profile"\n'
)
print(json.dumps({"publisher_json": json.dumps(profile, sort_keys=True) + "\n", "trust_toml": trust_toml, "fingerprint": fp}))
PY
)"

PUB_FP="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["fingerprint"])' "${TRUST_BUNDLE}")"
log "development publisher fingerprint: ${PUB_FP}"

for i in "${!HOSTS[@]}"; do
  printf '%s' "${TRUST_BUNDLE}" | run_host_script_with_stdin \
    "${HOSTS[$i]}" "${HOST_WORK_ROOTS[$i]}" 3<<'REMOTE'
set -euo pipefail
wroot="$1"
python3 -c '
import json, pathlib, sys
data = json.load(sys.stdin)
trust_dir = pathlib.Path(sys.argv[1])
trust_dir.mkdir(parents=True, exist_ok=True)
(trust_dir / "publisher.json").write_text(data["publisher_json"], encoding="utf-8")
(trust_dir / "trust.toml").write_text(data["trust_toml"], encoding="utf-8")
' "${wroot}/trust"
REMOTE
done

#####################################################################
# 3. Launch 4-rank Ignition export (rank 0) + join (ranks 1..3)
#####################################################################
HF_MOUNT_OPTS="type=bind,src=${HF_HOME_HOST},dst=/cache/huggingface"
[[ "${HF_RO}" == "1" ]] && HF_MOUNT_OPTS+=",readonly"

log "starting 4-rank Ignition capture (run_id=${RUN_ID}, rendezvous=${RENDEZVOUS}, profile=${PROFILE})"

for i in "${!HOSTS[@]}"; do
  host="${HOSTS[$i]}"
  wroot="${HOST_WORK_ROOTS[$i]}"
  cname="flare-glp-prep-${RUN_ID}-rank${i}"
  ACTIVE_CONTAINERS+=("${host}|${cname}")

  if [[ "${i}" -eq 0 ]]; then
    (
      run_host_script "${host}" \
        "${DOCKER_BIN}" "${cname}" "${wroot}" "${HF_MOUNT_OPTS}" "${PREPARE_IMAGE}" "${RUN_ID}" \
        "${IGNITION_EXPORT_ARGS[@]}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; CNAME="$2"; WROOT="$3"; HF_MOUNT="$4"; IMAGE="$5"; RUN_ID="$6"
shift 6
stdout_log="${WROOT}/logs/export-${RUN_ID}.stdout"
stderr_log="${WROOT}/logs/rank0-${RUN_ID}.log"
"${DOCKER_BIN}" run --rm \
  --name "${CNAME}" \
  --network host \
  --ipc=host \
  --gpus device=0 \
  --device /dev/infiniband \
  --cap-add IPC_LOCK \
  --ulimit memlock=-1:-1 \
  --ulimit nofile=65535:65535 \
  --shm-size 8g \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WROOT},dst=/work" \
  --mount "${HF_MOUNT}" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  --env-file "${WROOT}/private/hf.env" \
  "${IMAGE}" \
  "$@" \
  > "${stdout_log}" \
  2> >(tee "${stderr_log}" >&2)
cat "${stdout_log}"
REMOTE
    ) &
    RANK_PIDS+=("$!")
  else
    (
      run_host_script "${host}" \
        "${DOCKER_BIN}" "${cname}" "${wroot}" "${HF_MOUNT_OPTS}" "${PREPARE_IMAGE}" "${RUN_ID}" \
        "${RENDEZVOUS}" "${i}" "${WORLD}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; CNAME="$2"; WROOT="$3"; HF_MOUNT="$4"; IMAGE="$5"; RUN_ID="$6"
RENDEZVOUS="$7"; RANK="$8"; WORLD="$9"
log_file="${WROOT}/logs/rank${RANK}-${RUN_ID}.log"
exec "${DOCKER_BIN}" run --rm \
  --name "${CNAME}" \
  --network host \
  --ipc=host \
  --gpus device=0 \
  --device /dev/infiniband \
  --cap-add IPC_LOCK \
  --ulimit memlock=-1:-1 \
  --ulimit nofile=65535:65535 \
  --shm-size 8g \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WROOT},dst=/work" \
  --mount "${HF_MOUNT}" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  --env-file "${WROOT}/private/hf.env" \
  "${IMAGE}" \
  ignition join "${RENDEZVOUS}" \
    --rank "${RANK}" \
    --ranks "${WORLD}" \
    --gpu 0 \
    --config /work/private/config.toml \
  > "${log_file}" 2>&1
REMOTE
    ) &
    RANK_PIDS+=("$!")
  fi
done

FAILED=0
for i in "${!RANK_PIDS[@]}"; do
  if ! wait "${RANK_PIDS[$i]}"; then
    rc=$?
    log "ERROR: rank ${i} (${HOSTS[$i]}) exited with status ${rc}"
    FAILED=1
  else
    log "rank ${i} (${HOSTS[$i]}) finished cleanly"
  fi
done
RANK_PIDS=()

if [[ "${FAILED}" != "0" ]]; then
  for i in "${!HOSTS[@]}"; do
    log "--- tail rank ${i} (${HOSTS[$i]}) log ---"
    run_host_script "${HOSTS[$i]}" "${HOST_WORK_ROOTS[$i]}" "${i}" "${RUN_ID}" <<'REMOTE' >&2 || true
tail -n 40 "$1/logs/rank$2-$3.log" 2>/dev/null || true
REMOTE
  done
  die "4-rank Ignition export failed; inspect logs under <work-root>/logs/ on each host"
fi

#####################################################################
# 4. Resolve exact exported cache entry & verify all 4 ranks on rank 0
#####################################################################
EXPORT_CONTAINER_ENTRY="$(
  run_host_script "${HOSTS[0]}" "${HOST_WORK_ROOTS[0]}" "${RUN_ID}" <<'REMOTE'
set -euo pipefail
python3 - "$1/logs/export-$2.stdout" <<'PY'
import pathlib, sys
entries = []
for line in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    if line.startswith("Exported cache entry: "):
        entries.append(line.removeprefix("Exported cache entry: ").strip())
if len(entries) != 1 or not entries[0].startswith("/work/"):
    raise SystemExit(f"expected exactly one /work/... exported cache entry, got: {entries!r}")
print(entries[0])
PY
REMOTE
)"

EXPORT_HOST_DIR="${HOST_WORK_ROOTS[0]}${EXPORT_CONTAINER_ENTRY#/work}"
log "exported cache entry on ${HOSTS[0]}: ${EXPORT_HOST_DIR}"

log "verifying cryptographic signatures and topology for all ${WORLD} ranks on ${HOSTS[0]}"
run_host_script "${HOSTS[0]}" "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${HOST_WORK_ROOTS[0]}" "${EXPORT_CONTAINER_ENTRY}" "${WORLD}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; IMAGE="$2"; WROOT="$3"; ENTRY="$4"; WORLD="$5"
for rank in $(seq 0 $((WORLD - 1))); do
  json_out="$("${DOCKER_BIN}" run --rm \
    --user "$(id -u):$(id -g)" \
    --entrypoint "" \
    --mount "type=bind,src=${WROOT},dst=/work,readonly" \
    --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
    --env HOME=/work/home \
    "${IMAGE}" \
    /usr/local/bin/flare inspect "${ENTRY}/model.safetensors" \
      --core-cache /tmp/flare-inspect-cores \
      --rank "${rank}" \
      --trust-store /work/trust/trust.toml \
      --publisher-keys /work/trust/publisher.json \
      --json)"
  python3 - "${rank}" "${WORLD}" "${json_out}" <<'PY'
import json, sys
rank, world = int(sys.argv[1]), int(sys.argv[2])
data = json.loads(sys.argv[3])
pkg = data.get("core", data.get("package", {}))
cluster = pkg.get("cluster")
if not isinstance(cluster, dict) or cluster.get("world") != world:
    raise SystemExit(f"expected cluster.world={world}, got {cluster!r}")
ranks = [r.get("rank") for r in data.get("ranks", [])]
if ranks != [rank]:
    raise SystemExit(f"expected verified rank [{rank}], got {ranks!r}")
PY
  echo "[flare-export] verified rank ${rank}/${WORLD} on head" >&2
done
REMOTE

# Record latest export metadata on rank 0 for publish-flare-dsv41-weightless-hf.sh.
run_host_script "${HOSTS[0]}" \
  "${HOST_WORK_ROOTS[0]}" "${EXPORT_HOST_DIR}" "${RUN_ID}" "${PREPARE_IMAGE}" \
  "${MODEL_REPO}" "${MODEL_REVISION}" "${GLP_REPO}" "${GLP_REVISION}" \
  "${GLP_FILE}" "${GLP_SHA256}" "${PROFILE}" "${PREFILL_CHUNK_SIZE}" \
  "${MLA_COMPUTE_MODE}" "${NATIVE_DENSE_ACTIVATIONS}" "${PUB_FP}" <<'REMOTE'
set -euo pipefail
wroot="$1"
cat > "${wroot}/latest-export.env.new.$$" <<EOF
EXPORTED_CORE_DIR=$(printf '%q' "$2")
WORK_ROOT=$(printf '%q' "$1")
DEV_PUBLISHER_JSON=$(printf '%q' "$1/private/development-publisher.json")
TRUST_TOML=$(printf '%q' "$1/trust/trust.toml")
PUBLISHER_JSON=$(printf '%q' "$1/trust/publisher.json")
RUN_ID=$(printf '%q' "$3")
PREPARE_IMAGE=$(printf '%q' "$4")
MODEL_REPO=$(printf '%q' "$5")
MODEL_REVISION=$(printf '%q' "$6")
GLP_REPO=$(printf '%q' "$7")
GLP_REVISION=$(printf '%q' "$8")
GLP_FILE=$(printf '%q' "$9")
GLP_SHA256=$(printf '%q' "${10}")
PROFILE=$(printf '%q' "${11}")
PREFILL_CHUNK_SIZE=$(printf '%q' "${12}")
MLA_COMPUTE_MODE=$(printf '%q' "${13}")
NATIVE_DENSE_ACTIVATIONS=$(printf '%q' "${14}")
PUBLISHER_FINGERPRINT=$(printf '%q' "${15}")
EOF
mv -f "${wroot}/latest-export.env.new.$$" "${wroot}/latest-export.env"
REMOTE
log "recorded export receipt at ${HOSTS[0]}:${HOST_WORK_ROOTS[0]}/latest-export.env"

#####################################################################
# 5. Optionally stage verified development core + trust into local runtime cache (legacy path)
#####################################################################
if [[ "${DO_STAGE}" != "1" ]]; then
  log "skipping sparkrun runtime-cache staging (--no-stage)"
  log "export complete: ${HOSTS[0]}:${EXPORT_HOST_DIR}"
  exit 0
fi

log "staging exported core and trust files into sparkrun runtime-cache on all ${WORLD} hosts"

# Rank 0: hardlink/copy locally + install trust files.
run_host_script "${HOSTS[0]}" \
  "${EXPORT_HOST_DIR}" "${HOST_STAGE_DIRS[0]}" "${HOST_WORK_ROOTS[0]}/trust" \
  "${RUN_ID}" "${FORCE_STAGE}" <<'REMOTE'
set -euo pipefail
src="$1"; stage="$2"; trust_src="$3"; run_id="$4"; force="$5"
mkdir -p "${stage}/trust"
if [[ -e "${stage}/core" && "${force}" != "1" ]]; then
  echo "staged core already exists at ${stage}/core (pass --force-stage to replace)" >&2
  exit 2
fi
tmp_core="${stage}/.core.staging.${run_id}"
rm -rf "${tmp_core}"
mkdir -p "${tmp_core}"
cp -al "${src}/." "${tmp_core}/" 2>/dev/null || cp -a "${src}/." "${tmp_core}/"
if [[ -e "${stage}/core" ]]; then
  mv "${stage}/core" "${stage}/core.prev.${run_id}"
fi
mv "${tmp_core}" "${stage}/core"
cp -f "${trust_src}/publisher.json" "${stage}/trust/publisher.json"
cp -f "${trust_src}/trust.toml" "${stage}/trust/trust.toml"
chmod 644 "${stage}/trust/publisher.json" "${stage}/trust/trust.toml"
REMOTE

# Ranks 1..3: stream complete core directory from rank 0 + verify each peer's rank.
for i in $(seq 1 $((WORLD - 1))); do
  peer="${HOSTS[$i]}"
  peer_stage="${HOST_STAGE_DIRS[$i]}"
  peer_trust="${HOST_WORK_ROOTS[$i]}/trust"
  log "staging core -> rank ${i} (${peer}:${peer_stage}/core)"

  run_host_script "${peer}" "${peer_stage}" "${RUN_ID}" "${FORCE_STAGE}" <<'REMOTE'
set -euo pipefail
stage="$1"; run_id="$2"; force="$3"
mkdir -p "${stage}/trust"
if [[ -e "${stage}/core" && "${force}" != "1" ]]; then
  echo "staged core already exists at ${stage}/core (pass --force-stage to replace)" >&2
  exit 2
fi
rm -rf "${stage}/.core.staging.${run_id}"
mkdir -p "${stage}/.core.staging.${run_id}"
REMOTE

  # Stream archive from rank 0 to peer without buffering full core in RAM.
  if is_local_host "${HOSTS[0]}"; then
    tar -C "${EXPORT_HOST_DIR}" -cf - . \
      | run_host_script_with_stdin "${peer}" "${peer_stage}/.core.staging.${RUN_ID}" 3<<'REMOTE'
set -euo pipefail
tar -C "$1" -xf - --no-same-owner
REMOTE
  else
    "${SSH_CMD[@]}" "$(ssh_target "${HOSTS[0]}")" \
      "tar -C $(printf '%q' "${EXPORT_HOST_DIR}") -cf - ." \
      | run_host_script_with_stdin "${peer}" "${peer_stage}/.core.staging.${RUN_ID}" 3<<'REMOTE'
set -euo pipefail
tar -C "$1" -xf - --no-same-owner
REMOTE
  fi

  run_host_script_with_stdin "${peer}" "${peer_stage}" "${peer_trust}" "${RUN_ID}" 3<<'REMOTE'
set -euo pipefail
stage="$1"; trust_src="$2"; run_id="$3"
if [[ -e "${stage}/core" ]]; then
  mv "${stage}/core" "${stage}/core.prev.${run_id}"
fi
mv "${stage}/.core.staging.${run_id}" "${stage}/core"
cp -f "${trust_src}/publisher.json" "${stage}/trust/publisher.json"
cp -f "${trust_src}/trust.toml" "${stage}/trust/trust.toml"
chmod 644 "${stage}/trust/publisher.json" "${stage}/trust/trust.toml"
REMOTE
done

# Post-stage verification: run `flare inspect --rank R` on each rank's legacy local staged copy.
log "running post-stage cryptographic verification on all ${WORLD} hosts"
for i in "${!HOSTS[@]}"; do
  host="${HOSTS[$i]}"
  sdir="${HOST_STAGE_DIRS[$i]}"
  run_host_script "${host}" "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${sdir}" "${i}" "${WORLD}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; IMAGE="$2"; SDIR="$3"; RANK="$4"; WORLD="$5"
json_out="$("${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${SDIR},dst=/staged,readonly" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  "${IMAGE}" \
  /usr/local/bin/flare inspect /staged/core/model.safetensors \
    --core-cache /tmp/flare-inspect-cores \
    --rank "${RANK}" \
    --trust-store /staged/trust/trust.toml \
    --publisher-keys /staged/trust/publisher.json \
    --json)"
python3 - "${RANK}" "${WORLD}" "${json_out}" <<'PY'
import json, sys
rank, world = int(sys.argv[1]), int(sys.argv[2])
data = json.loads(sys.argv[3])
pkg = data.get("core", data.get("package", {}))
if pkg.get("cluster", {}).get("world") != world:
    raise SystemExit(f"rank {rank}: unexpected cluster world {pkg.get('cluster')!r}")
if [r.get("rank") for r in data.get("ranks", [])] != [rank]:
    raise SystemExit(f"rank {rank}: verification did not match rank")
PY
REMOTE
  log "rank ${i} (${host}): verified staged core at ${sdir}/core/model.safetensors"
done

log "SUCCESS: exported, verified, and staged local development TP=${WORLD} GLP Flare core across all ${WORLD} Sparks."
log "Next:"
log "  - To sign and push to Hugging Face from ${HOSTS[0]}:"
log "      ${SCRIPT_DIR}/publish-flare-dsv41-weightless-hf.sh --hf-repo <ORG>/<REPO>"
log "  - For published-source serving, rerun export with --no-stage if you staged a local core, then launch with sparkrun:"
log "      sparkrun run recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml"
