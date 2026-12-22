#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Orchestrate TP=1 Ignition export for Muse-Glimmer 1.5 30B NVFP4 with baked
# GLP v3 steering (`muse-glimmer-15-ref-last-L4-51-a09-v3.gguf`) on one DGX
# Spark (GB10, SM121), verify the exported core offline with `flare inspect`,
# and write latest-export.env for publish-flare-muse-glimmer-hf.sh.
#
# Run directly on the target build node (for example red@10.0.4.30:
# /home/red/src/sparkrun-recipe-registry). Local staging is optional and only
# for development; published-source serving resolves the published HF snapshot
# through flare_glp.source and materializes a hardlinked core tree in the
# configured HF cache. Pass --no-stage for published-source serving.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_BIN="${DOCKER_BIN:-docker}"

HOST=""
PREPARE_IMAGE="littlecedar-flare-prepare:muse-glimmer-v0.7.9"

MODEL_REPO="meta-models/Muse-Glimmer-1.5-30B-NVFP4"
MODEL_REVISION="10be8b0abc62ea899ac715f7d9ad29517b203604"
ASSISTANT_REPO="meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant"
ASSISTANT_REVISION="29586efd3008f8df8f0c6fd573ec283e3cd85e43"

GLP_REPO="msuiche/Muse-Glimmer-1.5-30B-NVFP4-msuiche-steered-GLP"
GLP_REVISION="f362c111c3bc4134f6b05e53a37eb2007817ee7f"
GLP_FILE="muse-glimmer-15-ref-last-L4-51-a09-v3.gguf"
GLP_SHA256="b9a5a0cbb30ff7381d68d202e514e70eed440e66d76d19bb22e889a983dbdb26"
GLP_PATH=""

HF_HOME_HOST="${HF_HOME:-$HOME/.cache/huggingface}"
HF_RO=0
WORK_ROOT_OVERRIDE=""
SPARKRUN_CACHE_OVERRIDE=""
STAGE_DIR_OVERRIDE=""
REUSE_WEIGHTS=0
EXTRA_IGNITION_ARGS=""
DO_STAGE=1
FORCE_STAGE=0
SKIP_IDLE_GPU_CHECK=0
DRY_RUN=0

PROFILE="muse-glimmer-tp1"
CONTEXT_TOKENS=1048576

usage() {
  cat <<'EOF'
Usage: export-flare-muse-glimmer-core.sh [OPTIONS]

Run TP=1 Ignition preparation for meta-models/Muse-Glimmer-1.5-30B-NVFP4 with
baked GLP v3 steering on one DGX Spark (GB10, SM121) host, verify the exported
core offline, and write <work-root>/latest-export.env for
publish-flare-muse-glimmer-hf.sh. Run this script on the target Spark node.

Options:
  --host HOST                Build-node hostname or local IPv4 (default: this host;
                             must resolve to the current machine)
  --prepare-image REF        Preparation Docker image
                             (default: littlecedar-flare-prepare:muse-glimmer-v0.7.9)
  --hf-home DIR              Configured Hugging Face cache host path mounted at
                             /cache/huggingface (default: $HF_HOME or
                             $HOME/.cache/huggingface)
  --hf-ro                    Mount --hf-home read-only inside the preparation container
  --glp-path PATH            Explicit host path to the GLP v3 GGUF file (default:
                             resolved from --hf-home at the pinned revision and SHA-256)
  --glp-sha256 HEX           Expected SHA-256 of the GLP GGUF file
  --model-repo REPO          Source checkpoint repository
  --model-revision SHA       Source checkpoint commit SHA
  --assistant-repo REPO      DFlash2 assistant repository
  --assistant-revision SHA   DFlash2 assistant commit SHA
  --work-root DIR            Preparation work directory
                             (default: $HOME/.cache/flare-glp-prep)
  --sparkrun-cache-dir DIR   Sparkrun cache directory used to compute the local
                             runtime-cache staging leaf (default: $HOME/.cache/sparkrun)
  --stage-dir DIR            Explicit /cache/runtime/flare destination for legacy
                             local staging (overrides the cache-leaf derivation)
  --reuse-weights            Pass --reuse-weights to ignition export
  --extra-ignition-args STR  Additional flags appended to ignition export
  --no-stage                 Skip legacy local staging to the sparkrun runtime cache
                             (recommended for published-source serving)
  --force-stage              Replace an existing local staged core (moves it aside)
  --skip-idle-gpu-check      Skip verifying GPU 0 has no active compute processes
  --dry-run                  Print the resolved TP=1 export plan without executing
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-export] %s\n' "$*" >&2; }
die() { printf '[flare-export] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) HOST="${2:?--host requires a hostname or IPv4 address}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --hf-home) HF_HOME_HOST="${2:?--hf-home requires a path}"; shift 2 ;;
    --hf-ro) HF_RO=1; shift ;;
    --glp-path) GLP_PATH="${2:?--glp-path requires a path}"; shift 2 ;;
    --glp-sha256) GLP_SHA256="${2:?--glp-sha256 requires a hex digest}"; shift 2 ;;
    --model-repo) MODEL_REPO="${2:?--model-repo requires a value}"; shift 2 ;;
    --model-revision) MODEL_REVISION="${2:?--model-revision requires a value}"; shift 2 ;;
    --assistant-repo) ASSISTANT_REPO="${2:?--assistant-repo requires a value}"; shift 2 ;;
    --assistant-revision) ASSISTANT_REVISION="${2:?--assistant-revision requires a value}"; shift 2 ;;
    --work-root) WORK_ROOT_OVERRIDE="${2:?--work-root requires a path}"; shift 2 ;;
    --sparkrun-cache-dir) SPARKRUN_CACHE_OVERRIDE="${2:?--sparkrun-cache-dir requires a path}"; shift 2 ;;
    --stage-dir) STAGE_DIR_OVERRIDE="${2:?--stage-dir requires a path}"; shift 2 ;;
    --reuse-weights) REUSE_WEIGHTS=1; shift ;;
    --extra-ignition-args) EXTRA_IGNITION_ARGS="${2:?--extra-ignition-args requires a value}"; shift 2 ;;
    --no-stage) DO_STAGE=0; shift ;;
    --force-stage) FORCE_STAGE=1; shift ;;
    --skip-idle-gpu-check) SKIP_IDLE_GPU_CHECK=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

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

[[ -n "${HOST}" ]] || HOST="$(hostname)"
[[ -n "${HOST}" ]] || die "cannot determine local hostname; pass --host"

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
GLP_REPO_DIR="models--${GLP_REPO//\//--}"
MODEL_REPO_DIR="models--${MODEL_REPO//\//--}"
ASSISTANT_REPO_DIR="models--${ASSISTANT_REPO//\//--}"
WORK_ROOT="${WORK_ROOT_OVERRIDE:-${HOME}/.cache/flare-glp-prep}"
SPARKRUN_CACHE="${SPARKRUN_CACHE_OVERRIDE:-${HOME}/.cache/sparkrun}"
STAGE_DIR="${STAGE_DIR_OVERRIDE:-${SPARKRUN_CACHE%/}/runtime-cache/vllm/${MODEL_KEY}/flare}"

# Assemble the TP=1 `ignition export` arguments inside the preparation container.
IGNITION_EXPORT_ARGS=(
  ignition export
  --config /work/private/config.toml
  --gpus 0
  --verbose
  --steering-sidecar /work/glp/vector.gguf
  --max-concurrency 4
  --prefill-chunk-size 8192
  --image-concurrency 4
  --speculative-method dflash2
  --mtp-draft-tokens 15
  --no-mtp-adaptive-verification
  --speculative-token-capacity 16
  --speculative-graph-budget 8
  --autotune-effort default
)
[[ "${REUSE_WEIGHTS}" == "1" ]] && IGNITION_EXPORT_ARGS+=(--reuse-weights)
if [[ -n "${EXTRA_IGNITION_ARGS}" ]]; then
  read -r -a EXTRA_IGN_ARR <<< "${EXTRA_IGNITION_ARGS}"
  IGNITION_EXPORT_ARGS+=("${EXTRA_IGN_ARR[@]}")
fi
IGNITION_EXPORT_ARGS+=(-- "${MODEL_REPO}@${MODEL_REVISION}")

if [[ "${DRY_RUN}" == "1" ]]; then
  cat <<EOF
[dry-run] TP=1 Muse-Glimmer GLP v3 export plan
  run_id:        ${RUN_ID}
  host:          ${HOST}
  model:         ${MODEL_REPO}@${MODEL_REVISION}
  assistant:     ${ASSISTANT_REPO}@${ASSISTANT_REVISION}
  context:       ${CONTEXT_TOKENS}
  prepare_image: ${PREPARE_IMAGE}
  hf_home:       ${HF_HOME_HOST} (mount: /cache/huggingface, ro=${HF_RO})
  glp_vector:    ${GLP_PATH:-${HF_HOME_HOST%/}/hub/${GLP_REPO_DIR}/snapshots/${GLP_REVISION}/${GLP_FILE}}
  glp_sha256:    ${GLP_SHA256}
  profile:       ${PROFILE}
  model_key:     ${MODEL_KEY}
  stage_dir:     ${STAGE_DIR}
  rank 0 cmd:    ${IGNITION_EXPORT_ARGS[*]}
EOF
  exit 0
fi

is_local_host "${HOST}" \
  || die "--host ${HOST} is not this machine; run this script on the target Spark node (for example red@10.0.4.30)"

arch="$(uname -m)"
[[ "${arch}" == "aarch64" ]] || die "expected aarch64 (DGX Spark), got ${arch}"
for bin in "${DOCKER_BIN}" nvidia-smi sha256sum python3; do
  command -v "${bin}" >/dev/null || die "missing required executable: ${bin}"
done
"${DOCKER_BIN}" image inspect "${PREPARE_IMAGE}" >/dev/null 2>&1 \
  || die "preparation image not found locally: ${PREPARE_IMAGE}"

if [[ "${SKIP_IDLE_GPU_CHECK}" != "1" ]]; then
  busy="$(nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits | tr -d '[:space:]')"
  [[ -z "${busy}" ]] || die "GPU compute processes are active (pids: ${busy}); stop them before export"
fi

gpu_uuid="$(nvidia-smi --id=0 --query-gpu=uuid --format=csv,noheader | head -n1 | tr -d '\r\n')"
[[ -n "${gpu_uuid}" ]] || die "cannot query GPU 0 UUID"

[[ -d "${HF_HOME_HOST}" ]] || die "configured HF cache directory not found: ${HF_HOME_HOST}"
hub_root="${HF_HOME_HOST%/}/hub"
base_snapshot="${hub_root}/${MODEL_REPO_DIR}/snapshots/${MODEL_REVISION}"
assistant_snapshot="${hub_root}/${ASSISTANT_REPO_DIR}/snapshots/${ASSISTANT_REVISION}"
[[ -f "${base_snapshot}/config.json" ]] || die "Muse base snapshot missing from configured HF cache: ${base_snapshot}
Download it once:
  HF_HOME=${HF_HOME_HOST} hf download ${MODEL_REPO} --revision ${MODEL_REVISION}"
[[ -f "${assistant_snapshot}/config.json" ]] || die "Muse assistant snapshot missing from configured HF cache: ${assistant_snapshot}
Download it once:
  HF_HOME=${HF_HOME_HOST} hf download ${ASSISTANT_REPO} --revision ${ASSISTANT_REVISION}"

glp_src=""
if [[ -n "${GLP_PATH}" ]]; then
  [[ -f "${GLP_PATH}" ]] || die "--glp-path not found: ${GLP_PATH}"
  glp_src="${GLP_PATH}"
else
  glp_src="${hub_root}/${GLP_REPO_DIR}/snapshots/${GLP_REVISION}/${GLP_FILE}"
  [[ -f "${glp_src}" ]] || die "GLP v3 GGUF not found in configured HF cache at ${glp_src}
Download it once into the configured HF cache:
  HF_HOME=${HF_HOME_HOST} hf download ${GLP_REPO} ${GLP_FILE} --revision ${GLP_REVISION}"
fi
actual_sha="$(sha256sum "${glp_src}" | awk '{print $1}')"
[[ "${actual_sha}" == "${GLP_SHA256}" ]] \
  || die "GLP GGUF sha256 mismatch at ${glp_src}: expected ${GLP_SHA256}, got ${actual_sha}"

mkdir -p -m 700 "${WORK_ROOT}" "${WORK_ROOT}/private" "${WORK_ROOT}/home" \
  "${WORK_ROOT}/kernels" "${WORK_ROOT}/exports" "${WORK_ROOT}/logs" \
  "${WORK_ROOT}/trust" "${WORK_ROOT}/glp"

# Stage a verified regular-file copy so the container mounts an unambiguous path.
dest="${WORK_ROOT}/glp/vector.gguf"
if [[ ! -f "${dest}" ]] || [[ "$(sha256sum "${dest}" | awk '{print $1}')" != "${GLP_SHA256}" ]]; then
  tmp="${dest}.new.$$"
  cp -fL "${glp_src}" "${tmp}"
  [[ "$(sha256sum "${tmp}" | awk '{print $1}')" == "${GLP_SHA256}" ]] \
    || { rm -f "${tmp}"; die "staged GLP copy failed sha256"; }
  chmod 644 "${tmp}"
  mv -f "${tmp}" "${dest}"
fi

# Resolve optional HF token for gated Hub reads and inside-container downloads.
HF_TOKEN_VALUE="${HF_TOKEN:-}"
if [[ -z "${HF_TOKEN_VALUE}" && -f "${HOME}/.cache/huggingface/token" ]]; then
  HF_TOKEN_VALUE="$(tr -d '\r\n' < "${HOME}/.cache/huggingface/token")"
fi

AGENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
umask 077
printf '%s' "${AGENT_TOKEN}" > "${WORK_ROOT}/private/agent.token.new.$$"
chmod 600 "${WORK_ROOT}/private/agent.token.new.$$"
mv -f "${WORK_ROOT}/private/agent.token.new.$$" "${WORK_ROOT}/private/agent.token"

cat > "${WORK_ROOT}/private/config.toml.new.$$" <<'TOML'
[paths]
hub_cache = "/cache/huggingface/hub"
kernel_cache = "/work/kernels"
core_cache = "/work/exports"
cuda = "/usr/local/cuda"

[preparation]
checkpoint_token_file = "/work/private/agent.token"
TOML
chmod 600 "${WORK_ROOT}/private/config.toml.new.$$"
mv -f "${WORK_ROOT}/private/config.toml.new.$$" "${WORK_ROOT}/private/config.toml"

if [[ -n "${HF_TOKEN_VALUE}" ]]; then
  printf 'HF_TOKEN=%s\n' "${HF_TOKEN_VALUE}" > "${WORK_ROOT}/private/hf.env.new.$$"
else
  : > "${WORK_ROOT}/private/hf.env.new.$$"
fi
chmod 600 "${WORK_ROOT}/private/hf.env.new.$$"
mv -f "${WORK_ROOT}/private/hf.env.new.$$" "${WORK_ROOT}/private/hf.env"
umask 022

# Initialize (or reuse) the local development Ed25519 signer and trust files.
log "initializing development publisher profile and trust files"
DEV_PROFILE_JSON="$("${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WORK_ROOT},dst=/work" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  "${PREPARE_IMAGE}" \
  /opt/flare/.venv/bin/python -c "\
from ignition.cli.config import Configuration; \
from ignition.development import publisher, profile; \
c = Configuration.load('/work/private/config.toml'); \
p = publisher(c); \
print(profile(c, p).read_text())")"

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
printf '%s' "${TRUST_BUNDLE}" | python3 -c '
import json, pathlib, sys
data = json.load(sys.stdin)
root = pathlib.Path(sys.argv[1])
private = root / "private"
trust = root / "trust"
private.mkdir(parents=True, exist_ok=True)
trust.mkdir(parents=True, exist_ok=True)
(private / "development-publisher.json").write_text(data["publisher_json"], encoding="utf-8")
(trust / "publisher.json").write_text(data["publisher_json"], encoding="utf-8")
(trust / "trust.toml").write_text(data["trust_toml"], encoding="utf-8")
' "${WORK_ROOT}"
chmod 600 "${WORK_ROOT}/private/development-publisher.json"
chmod 644 "${WORK_ROOT}/trust/publisher.json" "${WORK_ROOT}/trust/trust.toml"
log "development publisher fingerprint: ${PUB_FP}"

HF_MOUNT_OPTS="type=bind,src=${HF_HOME_HOST},dst=/cache/huggingface"
[[ "${HF_RO}" == "1" ]] && HF_MOUNT_OPTS+=",readonly"

log "starting TP=1 Ignition capture (run_id=${RUN_ID}, host=${HOST}, gpu=${gpu_uuid})"
cname="flare-muse-prep-${RUN_ID}-rank0"
stdout_log="${WORK_ROOT}/logs/export-${RUN_ID}.stdout"
stderr_log="${WORK_ROOT}/logs/rank0-${RUN_ID}.log"

set +e
"${DOCKER_BIN}" run --rm \
  --name "${cname}" \
  --network host \
  --ipc=host \
  --gpus device=0 \
  --cap-add IPC_LOCK \
  --ulimit memlock=-1:-1 \
  --ulimit nofile=65535:65535 \
  --shm-size 8g \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WORK_ROOT},dst=/work" \
  --mount "${HF_MOUNT_OPTS}" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  --env-file "${WORK_ROOT}/private/hf.env" \
  "${PREPARE_IMAGE}" \
  "${IGNITION_EXPORT_ARGS[@]}" \
  > "${stdout_log}" \
  2> >(tee "${stderr_log}" >&2)
rc=$?
set -e
if [[ "${rc}" -ne 0 ]]; then
  tail -n 60 "${stderr_log}" >&2 || true
  die "TP=1 Ignition export failed with status ${rc}; inspect ${stderr_log}"
fi
cat "${stdout_log}"

EXPORT_CONTAINER_ENTRY="$(python3 - "${stdout_log}" <<'PY'
import pathlib, sys
entries = []
for line in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    if line.startswith("Exported cache entry: "):
        entries.append(line.removeprefix("Exported cache entry: ").strip())
if len(entries) != 1 or not entries[0].startswith("/work/"):
    raise SystemExit(f"expected exactly one /work/... exported cache entry, got: {entries!r}")
print(entries[0])
PY
)"
EXPORT_HOST_DIR="${WORK_ROOT}${EXPORT_CONTAINER_ENTRY#/work}"
log "exported cache entry on ${HOST}: ${EXPORT_HOST_DIR}"

log "verifying signature and topology for exported core on ${HOST}"
inspect_json="$("${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${WORK_ROOT},dst=/work,readonly" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  --env HOME=/work/home \
  "${PREPARE_IMAGE}" \
  /usr/local/bin/flare inspect "${EXPORT_CONTAINER_ENTRY}/model.safetensors" \
    --core-cache /tmp/flare-inspect-cores \
    --rank 0 \
    --trust-store /work/trust/trust.toml \
    --publisher-keys /work/trust/publisher.json \
    --json)"
python3 - "${inspect_json}" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
pkg = data.get("core", data.get("package", {}))
cluster = pkg.get("cluster")
if cluster is not None:
    if not isinstance(cluster, dict) or cluster.get("world") != 1:
        raise SystemExit(f"expected cluster.world=1, got {cluster!r}")
elif pkg.get("ranks") != 1 or pkg.get("tensor_parallel") != 1:
    raise SystemExit(
        f"expected single-rank TP=1 core, got ranks={pkg.get('ranks')!r} "
        f"tensor_parallel={pkg.get('tensor_parallel')!r}"
    )
ranks = [r.get("rank") for r in data.get("ranks", [])]
if ranks != [0]:
    raise SystemExit(f"expected verified rank [0], got {ranks!r}")
PY
log "verified signed rank 0/0"

cat > "${WORK_ROOT}/latest-export.env.new.$$" <<EOF
EXPORTED_CORE_DIR=$(printf '%q' "${EXPORT_HOST_DIR}")
WORK_ROOT=$(printf '%q' "${WORK_ROOT}")
DEV_PUBLISHER_JSON=$(printf '%q' "${WORK_ROOT}/private/development-publisher.json")
TRUST_TOML=$(printf '%q' "${WORK_ROOT}/trust/trust.toml")
PUBLISHER_JSON=$(printf '%q' "${WORK_ROOT}/trust/publisher.json")
RUN_ID=$(printf '%q' "${RUN_ID}")
HOST=$(printf '%q' "${HOST}")
PREPARE_IMAGE=$(printf '%q' "${PREPARE_IMAGE}")
MODEL_REPO=$(printf '%q' "${MODEL_REPO}")
MODEL_REVISION=$(printf '%q' "${MODEL_REVISION}")
ASSISTANT_REPO=$(printf '%q' "${ASSISTANT_REPO}")
ASSISTANT_REVISION=$(printf '%q' "${ASSISTANT_REVISION}")
GLP_REPO=$(printf '%q' "${GLP_REPO}")
GLP_REVISION=$(printf '%q' "${GLP_REVISION}")
GLP_FILE=$(printf '%q' "${GLP_FILE}")
GLP_SHA256=$(printf '%q' "${GLP_SHA256}")
CONTEXT_TOKENS=$(printf '%q' "${CONTEXT_TOKENS}")
PROFILE=$(printf '%q' "${PROFILE}")
PUBLISHER_FINGERPRINT=$(printf '%q' "${PUB_FP}")
EOF
mv -f "${WORK_ROOT}/latest-export.env.new.$$" "${WORK_ROOT}/latest-export.env"
log "recorded export receipt at ${WORK_ROOT}/latest-export.env"

if [[ "${DO_STAGE}" != "1" ]]; then
  log "skipping sparkrun runtime-cache staging (--no-stage)"
  log "export complete: ${HOST}:${EXPORT_HOST_DIR}"
  log "Next: ${SCRIPT_DIR}/publish-flare-muse-glimmer-hf.sh --hf-repo littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless --prepare-image ${PREPARE_IMAGE}"
  exit 0
fi

log "staging exported core and trust files into sparkrun runtime-cache at ${STAGE_DIR}"
mkdir -p "${STAGE_DIR}/trust"
if [[ -e "${STAGE_DIR}/core" && "${FORCE_STAGE}" != "1" ]]; then
  die "staged core already exists at ${STAGE_DIR}/core (pass --force-stage to replace)"
fi
tmp_core="${STAGE_DIR}/.core.staging.${RUN_ID}"
rm -rf "${tmp_core}"
mkdir -p "${tmp_core}"
cp -al "${EXPORT_HOST_DIR}/." "${tmp_core}/" 2>/dev/null \
  || cp -a "${EXPORT_HOST_DIR}/." "${tmp_core}/"
if [[ -e "${STAGE_DIR}/core" ]]; then
  mv "${STAGE_DIR}/core" "${STAGE_DIR}/core.prev.${RUN_ID}"
fi
mv "${tmp_core}" "${STAGE_DIR}/core"
cp -f "${WORK_ROOT}/trust/publisher.json" "${STAGE_DIR}/trust/publisher.json"
cp -f "${WORK_ROOT}/trust/trust.toml" "${STAGE_DIR}/trust/trust.toml"
chmod 644 "${STAGE_DIR}/trust/publisher.json" "${STAGE_DIR}/trust/trust.toml"

staged_json="$("${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${STAGE_DIR},dst=/staged,readonly" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  "${PREPARE_IMAGE}" \
  /usr/local/bin/flare inspect /staged/core/model.safetensors \
    --core-cache /tmp/flare-inspect-cores \
    --rank 0 \
    --trust-store /staged/trust/trust.toml \
    --publisher-keys /staged/trust/publisher.json \
    --json)"
python3 - "${staged_json}" <<'PY'
import json, sys
data = json.loads(sys.argv[1])
pkg = data.get("core", data.get("package", {}))
cluster = pkg.get("cluster")
if cluster is not None:
    if not isinstance(cluster, dict) or cluster.get("world") != 1:
        raise SystemExit(f"expected staged cluster.world=1, got {cluster!r}")
elif pkg.get("ranks") != 1 or pkg.get("tensor_parallel") != 1:
    raise SystemExit(
        f"expected staged single-rank TP=1 core, got ranks={pkg.get('ranks')!r} "
        f"tensor_parallel={pkg.get('tensor_parallel')!r}"
    )
if [r.get("rank") for r in data.get("ranks", [])] != [0]:
    raise SystemExit("staged rank 0 verification mismatch")
PY
log "verified staged core at ${STAGE_DIR}/core/model.safetensors"
log "SUCCESS: exported, verified, and staged local development TP=1 Muse-Glimmer GLP core on ${HOST}."
log "Next: ${SCRIPT_DIR}/publish-flare-muse-glimmer-hf.sh --hf-repo littlecedar/Muse-Glimmer-1.5-30B-NVFP4-FLARE-Weightless --prepare-image ${PREPARE_IMAGE}"
