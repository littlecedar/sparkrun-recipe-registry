#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Export and verify a TP=1 Mistral 5 NemoChonk-Nano-95B-A7B-Preview Flare core
# with GLP v3 learned-read steering on one DGX Spark (GB10, SM121). The script
# runs one preparation container, resolves the exported cache entry, verifies
# its development publisher signature and steering_scale contract with
# `flare inspect`, records latest-export.env, and optionally stages the core
# into Sparkrun's runtime cache.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_BIN="${DOCKER_BIN:-docker}"
HOST=""
PREPARE_IMAGE="littlecedar-flare-prepare:mistral5-weightless-12ccb8a2"
MODEL_REPO="mistralai/NemoChonk-Nano-95B-A7B-Preview"
MODEL_REVISION="734979ee6f2e51b194a223139ce58b00f7a6dde2"
IGNITION_MODEL="mistral5"
GLP_REPO="msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP"
GLP_REVISION="d4f290d2675b34bb43628e1ca04dcb85c96e5ba3"
GLP_FILE="nemochonk-read-rank3-v3.gguf"
GLP_SHA256="0eb2f33e75ccbcf72ab8db7cb96794217598edbb7c18748ceadf2e31b9e03337"
GLP_PATH=""

HF_HOME_HOST="${HF_HOME:-$HOME/.cache/huggingface}"
HF_RO=0
WORK_ROOT_OVERRIDE=""
SPARKRUN_CACHE_OVERRIDE=""
STAGE_DIR_OVERRIDE=""
RUN_ID_OVERRIDE=""
DO_STAGE=1
FORCE_STAGE=0
SKIP_IDLE_GPU_CHECK=0
REUSE_WEIGHTS=0
EXTRA_IGNITION_ARGS=""
SSH_USER=""
SSH_KEY=""
SSH_OPTS=""
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: export-flare-mistral-weightless-core.sh --host HOST [OPTIONS]

Export, verify, and optionally stage a TP=1 Mistral 5 NemoChonk Nano GLP v3
Flare core on one arm64 DGX Spark (GB10, SM121).

Required:
  --host HOST                One DGX Spark host (localhost for the current node)

Options:
  --prepare-image REF        Preparation image on the host
                             (default: littlecedar-flare-prepare:mistral5-weightless-12ccb8a2)
  --model REPO               Source checkpoint repository (default: mistralai/NemoChonk-Nano-95B-A7B-Preview)
  --model-revision SHA       Source checkpoint revision
                             (default: 734979ee6f2e51b194a223139ce58b00f7a6dde2)
  --ignition-model MODEL     Recipe alias passed to ignition export
                             (default: mistral5; the recipe provision pin is
                             9cd610c3, whose weights are byte-identical to 734979ee)
  --glp-repo REPO            GLP vector repository
  --glp-revision SHA         GLP vector revision
  --glp-file NAME            GLP GGUF filename
  --glp-sha256 HEX           Expected GLP GGUF SHA-256
  --glp-path PATH            Explicit GLP GGUF path on the host (verified)
  --hf-home DIR              HF cache on the host (default: $HF_HOME or ~/.cache/huggingface)
  --hf-ro                    Mount --hf-home read-only
  --work-root DIR            Host work root (default: ~/.cache/flare-glp-prep)
  --sparkrun-cache-dir DIR   Host sparkrun cache root (default: ~/.cache/sparkrun)
  --stage-dir DIR            Host runtime-cache staging directory
  --run-id ID                Explicit run id suffix
  --reuse-weights            Pass --reuse-weights to ignition export
  --extra-ignition-args STR  Additional flags for ignition export
  --no-stage                 Skip runtime-cache staging
  --force-stage              Replace an existing staged core
  --skip-idle-gpu-check      Skip GPU compute-process check
  --ssh-user USER            SSH username for a remote --host
  --ssh-key PATH             SSH identity file
  --ssh-opts OPTS            Additional SSH flags
  --dry-run                  Print resolved export plan without running
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-mistral-export] %s\n' "$*" >&2; }
die() { printf '[flare-mistral-export] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="${2:?--host requires a value}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --model) MODEL_REPO="${2:?--model requires a value}"; shift 2 ;;
    --model-revision) MODEL_REVISION="${2:?--model-revision requires a value}"; shift 2 ;;
    --ignition-model) IGNITION_MODEL="${2:?--ignition-model requires a value}"; shift 2 ;;
    --glp-repo) GLP_REPO="${2:?--glp-repo requires a value}"; shift 2 ;;
    --glp-revision) GLP_REVISION="${2:?--glp-revision requires a value}"; shift 2 ;;
    --glp-file) GLP_FILE="${2:?--glp-file requires a value}"; shift 2 ;;
    --glp-sha256) GLP_SHA256="${2:?--glp-sha256 requires a value}"; shift 2 ;;
    --glp-path) GLP_PATH="${2:?--glp-path requires a value}"; shift 2 ;;
    --hf-home) HF_HOME_HOST="${2:?--hf-home requires a path}"; shift 2 ;;
    --hf-ro) HF_RO=1; shift ;;
    --work-root) WORK_ROOT_OVERRIDE="${2:?--work-root requires a path}"; shift 2 ;;
    --sparkrun-cache-dir) SPARKRUN_CACHE_OVERRIDE="${2:?--sparkrun-cache-dir requires a path}"; shift 2 ;;
    --stage-dir) STAGE_DIR_OVERRIDE="${2:?--stage-dir requires a path}"; shift 2 ;;
    --run-id) RUN_ID_OVERRIDE="${2:?--run-id requires a value}"; shift 2 ;;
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

[[ -n "${HOST}" ]] || die "--host is required (use localhost for the current node)"
[[ "${MODEL_REVISION}" =~ ^[0-9a-f]{40}$ ]] || die "--model-revision must be a full 40-hex SHA"
[[ "${GLP_REVISION}" =~ ^[0-9a-f]{40}$ ]] || die "--glp-revision must be a full 40-hex SHA"
[[ "${GLP_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "--glp-sha256 must be a full 64-hex SHA-256"

# Compute sparkrun's exact runtime-cache model_key (matching sparkrun/core/runtime_cache.py).
MODEL_KEY="$(python3 - "${MODEL_REPO}" "${MODEL_REVISION}" <<'PY'
import hashlib, re, sys
model, rev = sys.argv[1], sys.argv[2]
short_hash = hashlib.sha256(f"{model}@{rev}".encode("utf-8", "replace")).hexdigest()[:8]
label = model.rstrip("/").rsplit("/", 1)[-1] if model.startswith("/") else model
cleaned = label.strip().replace("/", "__")
cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", cleaned)
cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-._")
cleaned = cleaned[:48].strip("-._") or "unknown"
print(f"{cleaned}-{short_hash}")
PY
)"

RUN_ID="${RUN_ID_OVERRIDE:-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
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

# Run a shell snippet (stdin) on the target host with positional args.
run_host_script() {
  local host="$1"
  shift
  local script
  script="$(cat)"
  local q=""
  local arg
  for arg in "$@"; do q+=" $(printf '%q' "${arg}")"; done
  if is_local_host "${host}"; then
    bash -c "${script}" -- "$@"
  else
    "${SSH_CMD[@]}" "$(ssh_target "${host}")" "bash -c $(printf '%q' "${script}") --${q}"
  fi
}

run_host_script_with_stdin() {
  local host="$1"
  shift
  local script
  script="$(cat <&3)"
  local q=""
  local arg
  for arg in "$@"; do q+=" $(printf '%q' "${arg}")"; done
  if is_local_host "${host}"; then
    bash -c "${script}" -- "$@"
  else
    "${SSH_CMD[@]}" "$(ssh_target "${host}")" "bash -c $(printf '%q' "${script}") --${q}"
  fi
}

IGNITION_EXPORT_ARGS=(
  ignition export
  --config /work/private/config.toml
  --gpus 0
  --verbose
  --glp-steering /work/glp/vector.gguf
  --max-concurrency 8
  --prefill-chunk-size 4096
  --compile-workers 2
  --image-concurrency 4
  # Selected combined-core performance levers (ABBA 2026-12-24): NVFP4 draft
  # head + MXFP8 GDP. See recipes/mistral/README.md "Build, export, publish".
  --draft-head-quantization nvfp4
  --gdp-quantization mxfp8
)
[[ "${REUSE_WEIGHTS}" == "1" ]] && IGNITION_EXPORT_ARGS+=(--reuse-weights)
if [[ -n "${EXTRA_IGNITION_ARGS}" ]]; then
  read -r -a EXTRA_IGN_ARR <<< "${EXTRA_IGNITION_ARGS}"
  IGNITION_EXPORT_ARGS+=("${EXTRA_IGN_ARR[@]}")
fi
IGNITION_EXPORT_ARGS+=("${IGNITION_MODEL}")

if [[ "${DRY_RUN}" == "1" ]]; then
  cat <<EOF
[dry-run] TP=1 Mistral 5 GLP v3 export plan
  host:              ${HOST}
  prepare_image:     ${PREPARE_IMAGE}
  model:             ${MODEL_REPO}@${MODEL_REVISION} (ignition alias ${IGNITION_MODEL})
  glp:               ${GLP_REPO}@${GLP_REVISION}/${GLP_FILE} (sha256=${GLP_SHA256})
  hf_home:           ${HF_HOME_HOST}
  model_key:         ${MODEL_KEY}
  stage_dir:         ${STAGE_DIR_OVERRIDE:-<HOST_HOME>/.cache/sparkrun/runtime-cache/vllm/${MODEL_KEY}/flare}
  ignition_command:  ${IGNITION_EXPORT_ARGS[*]}
EOF
  exit 0
fi

log "preflighting TP=1 Mistral 5 host ${HOST}"
PREFLIGHT_OUT="$(
  run_host_script "${HOST}" \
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
"${DOCKER_BIN}" image inspect "${PREPARE_IMAGE}" >/dev/null 2>&1 \
  || { echo "preparation image not found locally: ${PREPARE_IMAGE}" >&2; exit 2; }

if [[ "${SKIP_IDLE}" != "1" ]]; then
  busy="$(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits | tr -d '[:space:]')"
  [[ -z "${busy}" ]] || { echo "GPU compute processes are active (pids: ${busy}); stop them before export" >&2; exit 2; }
fi

gpu_uuid="$(nvidia-smi --id=0 --query-gpu=uuid --format=csv,noheader | head -n1 | tr -d '\r\n')"
[[ -n "${gpu_uuid}" ]] || { echo "cannot query GPU 0 UUID" >&2; exit 2; }
[[ -d "${HF_HOME_HOST}" ]] || { echo "configured HF cache directory not found: ${HF_HOME_HOST}" >&2; exit 2; }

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
    if [[ -f "${candidate}" ]]; then glp_src="${candidate}"; break; fi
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
mkdir -p "${work_root}/private" "${work_root}/logs" "${work_root}/trust" "${work_root}/glp" "${work_root}/home"
chmod 700 "${work_root}/private"

dest="${work_root}/glp/vector.gguf"
if [[ "$(sha256sum "${dest}" 2>/dev/null | awk '{print $1}')" != "${GLP_SHA256}" ]]; then
  tmp="${dest}.new.$$"
  cp -f "${glp_src}" "${tmp}"
  [[ "$(sha256sum "${tmp}" | awk '{print $1}')" == "${GLP_SHA256}" ]] || { rm -f "${tmp}"; echo "staged GLP copy failed sha256" >&2; exit 2; }
  mv -f "${tmp}" "${dest}"
fi

model_cached="no"
if [[ -d "${HF_HOME_HOST%/}/hub/${MODEL_REPO_DIR}/snapshots/${MODEL_REVISION}" ]]; then
  model_cached="yes"
fi

printf 'WORK_ROOT=%s\nSTAGE_DIR=%s\nGPU_UUID=%s\nGLP_SRC=%s\nMODEL_CACHED=%s\n' \
  "${work_root}" "${stage_dir}" "${gpu_uuid}" "${glp_src}" "${model_cached}"
REMOTE
)" || die "preflight failed on host ${HOST}"

WROOT="$(printf '%s\n' "${PREFLIGHT_OUT}" | awk -F= '$1=="WORK_ROOT"{print $2}')"
STAGE_DIR="$(printf '%s\n' "${PREFLIGHT_OUT}" | awk -F= '$1=="STAGE_DIR"{print $2}')"
GLP_SRC="$(printf '%s\n' "${PREFLIGHT_OUT}" | awk -F= '$1=="GLP_SRC"{print $2}')"
MODEL_CACHED="$(printf '%s\n' "${PREFLIGHT_OUT}" | awk -F= '$1=="MODEL_CACHED"{print $2}')"
log "host ready: work_root=${WROOT} stage_dir=${STAGE_DIR} glp=${GLP_SRC} checkpoint_cached=${MODEL_CACHED}"

HF_TOKEN_VALUE="${HF_TOKEN:-}"
if [[ -z "${HF_TOKEN_VALUE}" ]]; then
  HF_TOKEN_VALUE="$(
    run_host_script "${HOST}" <<'REMOTE'
set -euo pipefail
if [[ -f "${HOME}/.cache/huggingface/token" ]]; then
  tr -d '\r\n' < "${HOME}/.cache/huggingface/token"
fi
REMOTE
  )"
fi

AGENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
AGENT_TOKEN_SHA="$(printf '%s\n' "${AGENT_TOKEN}" | sha256sum | awk '{print $1}')"

ACTUAL_TOK_SHA="$(
  printf '%s\n%s\n' "${AGENT_TOKEN}" "${HF_TOKEN_VALUE}" | \
  run_host_script_with_stdin "${HOST}" "${WROOT}" 3<<'REMOTE'
set -euo pipefail
wroot="$1"
IFS= read -r agent_token
IFS= read -r hf_token || true
umask 077
printf '%s\n' "${agent_token}" > "${wroot}/private/agent.token"
if [[ -n "${hf_token}" ]]; then
  printf 'HF_TOKEN=%s\n' "${hf_token}" > "${wroot}/private/hf.env"
else
  : > "${wroot}/private/hf.env"
fi
chmod 600 "${wroot}/private/agent.token" "${wroot}/private/hf.env"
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
sha256sum "${wroot}/private/agent.token" | awk '{print $1}'
REMOTE
)"
[[ "${ACTUAL_TOK_SHA}" == "${AGENT_TOKEN_SHA}" ]] || die "${HOST}: checkpoint token digest mismatch"

log "initializing local development publisher profile"
DEV_PROFILE_JSON="$(
  run_host_script "${HOST}" "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${WROOT}" <<'REMOTE'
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

printf '%s' "${TRUST_BUNDLE}" | run_host_script_with_stdin "${HOST}" "${WROOT}" 3<<'REMOTE'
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

HF_MOUNT_OPTS="type=bind,src=${HF_HOME_HOST},dst=/cache/huggingface"
[[ "${HF_RO}" == "1" ]] && HF_MOUNT_OPTS+=",readonly"

log "starting TP=1 Ignition GLP export (run_id=${RUN_ID})"
run_host_script "${HOST}" "${DOCKER_BIN}" "${WROOT}" "${HF_MOUNT_OPTS}" "${PREPARE_IMAGE}" "${RUN_ID}" "${IGNITION_EXPORT_ARGS[@]}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; WROOT="$2"; HF_MOUNT="$3"; IMAGE="$4"; RUN_ID="$5"
shift 5
stdout_log="${WROOT}/logs/export-${RUN_ID}.stdout"
stderr_log="${WROOT}/logs/export-${RUN_ID}.log"
"${DOCKER_BIN}" run --rm \
  --name "flare-mistral-prep-${RUN_ID}" \
  --network host \
  --ipc=host \
  --gpus device=0 \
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
REMOTE

EXPORT_CONTAINER_ENTRY="$(
  run_host_script "${HOST}" "${WROOT}" "${RUN_ID}" <<'REMOTE'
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
EXPORT_HOST_DIR="${WROOT}${EXPORT_CONTAINER_ENTRY#/work}"
log "exported cache entry on ${HOST}: ${EXPORT_HOST_DIR}"

log "verifying signature, TP=1 topology, and steering_scale contract with flare inspect"
INSPECT_JSON="$(
  run_host_script "${HOST}" "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${WROOT}" "${EXPORT_CONTAINER_ENTRY}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; IMAGE="$2"; WROOT="$3"; ENTRY="$4"
"${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WROOT},dst=/work,readonly" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  "${IMAGE}" \
  /usr/local/bin/flare inspect --all --json "${ENTRY}/model.safetensors" \
    --core-cache /tmp/flare-inspect-cores \
    --rank 0 \
    --trust-store /work/trust/trust.toml \
    --publisher-keys /work/trust/publisher.json
REMOTE
)"
INSPECT_JSON_FILE="$(mktemp "${TMPDIR:-/tmp}/flare-mistral-inspect.XXXXXX")"
printf '%s' "${INSPECT_JSON}" > "${INSPECT_JSON_FILE}"
python3 - "${INSPECT_JSON_FILE}" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
core = data.get("core") or data.get("package") or {}
ranks = [r.get("rank") for r in data.get("ranks", [])]
selected = [d for d in data.get("deployments", []) if d.get("selected")]
if (
    core.get("tensor_parallel") != 1
    or ranks != [0]
    or len(selected) != 1
    or selected[0].get("tensor_parallel") != 1
    or selected[0].get("ranks") != [0]
):
    raise SystemExit(
        f"expected one selected TP=1 deployment on rank [0], got core.tp={core.get('tensor_parallel')!r} "
        f"ranks={ranks!r} deployments={data.get('deployments')!r}"
    )
params = ((data.get("contract") or {}).get("model_contract") or {}).get("core_parameters") or []
declared = next((p for p in params if p.get("name") == "steering_scale"), None)
if declared is None:
    raise SystemExit(f"core does not declare core_parameters.steering_scale in {params!r}")
default = float(declared.get("default_value", declared.get("default", 0.0)))
bounds = declared.get("range") or {}
minimum = float(bounds.get("min", declared.get("minimum", 0.0)))
maximum = float(bounds.get("max", declared.get("maximum", 1.0)))
if default != 0.0:
    raise SystemExit(f"steering_scale default must be 0.0, got {declared!r}")
if minimum != 0.0 or maximum != 1.0:
    raise SystemExit(f"steering_scale range must be [0.0, 1.0], got {declared!r}")
print("verified TP=1 core and steering_scale [0.0, 1.0] default 0.0")
PY
rm -f "${INSPECT_JSON_FILE}"

run_host_script "${HOST}" \
  "${WROOT}" "${EXPORT_HOST_DIR}" "${RUN_ID}" "${PREPARE_IMAGE}" \
  "${MODEL_REPO}" "${MODEL_REVISION}" "${GLP_REPO}" "${GLP_REVISION}" \
  "${GLP_FILE}" "${GLP_SHA256}" "${PUB_FP}" "${IGNITION_MODEL}" <<'REMOTE'
set -euo pipefail
wroot="$1"
cat > "${wroot}/latest-export.env.new.$$" <<EOF
EXPORTED_CORE_DIR=$(printf '%q' "$2")
WORK_ROOT=$(printf '%q' "$1")
DEV_PUBLISHER_JSON=$(printf '%q' "$1/trust/publisher.json")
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
PUBLISHER_FINGERPRINT=$(printf '%q' "${11}")
IGNITION_MODEL=$(printf '%q' "${12}")
EOF
mv -f "${wroot}/latest-export.env.new.$$" "${wroot}/latest-export.env"
REMOTE
log "recorded export receipt at ${WROOT}/latest-export.env"

if [[ "${DO_STAGE}" != "1" ]]; then
  log "skipping runtime-cache staging (--no-stage)"
  log "export complete: ${EXPORT_HOST_DIR}"
  exit 0
fi

log "staging verified development core into ${STAGE_DIR}"
run_host_script "${HOST}" \
  "${EXPORT_HOST_DIR}" "${STAGE_DIR}" "${WROOT}/trust" "${RUN_ID}" "${FORCE_STAGE}" <<'REMOTE'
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

run_host_script "${HOST}" "${DOCKER_BIN}" "${PREPARE_IMAGE}" "${STAGE_DIR}" <<'REMOTE'
set -euo pipefail
DOCKER_BIN="$1"; IMAGE="$2"; STAGE_DIR="$3"
json_out="$("${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${STAGE_DIR},dst=/staged,readonly" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  "${IMAGE}" \
  /usr/local/bin/flare inspect --all --json /staged/core/model.safetensors \
    --core-cache /tmp/flare-inspect-cores \
    --rank 0 \
    --trust-store /staged/trust/trust.toml \
    --publisher-keys /staged/trust/publisher.json)"
inspect_json_file="$(mktemp "${TMPDIR:-/tmp}/flare-mistral-staged-inspect.XXXXXX")"
printf '%s' "${json_out}" > "${inspect_json_file}"
python3 - "${inspect_json_file}" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    data = json.load(fh)
core = data.get("core") or data.get("package") or {}
ranks = [r.get("rank") for r in data.get("ranks", [])]
selected = [d for d in data.get("deployments", []) if d.get("selected")]
if (
    core.get("tensor_parallel") != 1
    or ranks != [0]
    or len(selected) != 1
    or selected[0].get("tensor_parallel") != 1
    or selected[0].get("ranks") != [0]
):
    raise SystemExit(
        f"unexpected TP=1 deployment: core.tp={core.get('tensor_parallel')!r} "
        f"ranks={ranks!r} deployments={data.get('deployments')!r}"
    )
PY
rm -f "${inspect_json_file}"
REMOTE

log "SUCCESS: exported, verified, and staged TP=1 Mistral 5 GLP core at ${STAGE_DIR}/core"
log "Next: sign/publish with publish-flare-mistral-weightless-hf.sh (requires signing-key passphrase over a TTY)"
