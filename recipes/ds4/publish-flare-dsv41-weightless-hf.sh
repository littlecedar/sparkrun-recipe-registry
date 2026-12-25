#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Promote an exported TP=4 GLP Flare development core to a production-signed
# core (`ignition sign`), verify all four ranks offline (`flare inspect`), and
# push it from the DGX Spark cluster to Hugging Face using resumable
# `huggingface_hub.HfApi.upload_large_folder` with Xet high-performance mode.
# The published repository feeds published-source serving; the optional --stage-hosts
# path remains legacy local-copy staging.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_BIN="${DOCKER_BIN:-docker}"

HF_REPO=""
WORK_ROOT="${HOME}/.cache/flare-glp-prep"
CORE_DIR=""
DEV_PUBLISHER_JSON=""
PREPARE_IMAGE="littlecedar-flare-prepare:dsv41-weightless-acc2dca5"

SIGNING_KEY_DIR="${HOME}/.config/flare/signing"
PUBLISHER_NAME="Little Cedar Group"
NAMESPACE=""

KEYGEN=0
KEYGEN_ONLY=0
SKIP_SIGN=0
SKIP_UPLOAD=0
PRIVATE_REPO=0
NUM_WORKERS=8
SIGNED_OUTPUT=""

STAGE_HOSTS=""
SPARKRUN_CACHE_OVERRIDE=""
STAGE_DIR_OVERRIDE=""
FORCE_STAGE=0
SSH_USER=""
SSH_KEY=""
SSH_OPTS=""
DRY_RUN=0

MODEL_REPO="deepseek-ai/DeepSeek-V4.1-Flash-1214"
MODEL_REVISION="1589ebaad349c28fa53ee02584ff0b48c1728522"
GLP_REPO="msuiche/DeepSeek-V4.1-Flash-1214-msuiche-cyber-GLP-L40"
GLP_REVISION="6f87d6a03d17a0adbb3cfdfb901d3d979d974fd2"
GLP_FILE="glp.dsv41-flash-1214-GLP-40-L1-30.gguf"
GLP_SHA256="8361f1d18f88040a51b604b7c756559f3c4aae9b8f68faabad5f44bd17a6b633"
PROFILE="sparkarena"
_CLI_PROFILE=""
PREFILL_CHUNK_SIZE=""
MLA_COMPUTE_MODE=""
NATIVE_DENSE_ACTIVATIONS=""

usage() {
  cat <<'EOF'
Usage: publish-flare-dsv41-weightless-hf.sh --hf-repo ORG/REPO [OPTIONS]

Run on rank 0 (the Spark host holding the exported Flare core) to:
  1. Optionally create an Ed25519 production signing key (`--keygen`).
  2. Sign the exported development core with `ignition sign`, write root
     `publisher.json` and a model-card `README.md`, and verify all 4 ranks
     offline with `flare inspect`.
  3. Push the signed core directory to Hugging Face via resumable
     `HfApi.upload_large_folder` (`HF_XET_HIGH_PERFORMANCE=1`).
  4. Optionally (legacy local-copy path) re-stage the production-signed core +
     trust files into each node's local runtime cache (`--stage-hosts
     H0,H1,H2,H3 --force-stage`); not used by published-source serving, which
     materializes hardlinks to the published HF snapshot in the configured HF
     cache and serves that tree directly.

Options:
  --hf-repo ORG/REPO         Target Hugging Face model repository (required
                             unless --keygen-only)
  --work-root DIR            Preparation work root holding latest-export.env
                             (default: ~/.cache/flare-glp-prep)
  --core-dir DIR             Explicit path to exported core directory (default:
                             EXPORTED_CORE_DIR from <work-root>/latest-export.env)
  --profile NAME             Preparation profile provenance: sparkarena |
                             sparkarena-longctx | minimal (default: from
                             latest-export.env or sparkarena)
  --dev-publisher PATH       Source development-publisher.json (default: from
                             latest-export.env or <work-root>/private/development-publisher.json)
  --prepare-image REF        Preparation Docker image carrying ignition/flare/hf
                             (default: littlecedar-flare-prepare:dsv41-weightless-acc2dca5)
  --signing-key-dir DIR      Directory holding signing-key.pem and publisher.json
                             (default: ~/.config/flare/signing)
  --namespace NAME           Publisher Hugging Face namespace (default: ORG
                             prefix of --hf-repo)
  --publisher-name NAME      Display name for --keygen (default: Little Cedar Group)
  --keygen                   Run interactive `ignition keygen` if signing-key.pem
                             does not yet exist in --signing-key-dir
  --keygen-only              Run interactive `ignition keygen` and exit
  --signed-output DIR        Destination directory for signed core (default:
                             <work-root>/published/<repo>-<timestamp>)
  --skip-sign                Skip `ignition sign` and upload --core-dir as-is
  --skip-upload              Sign and verify locally without uploading to HF
  --private                  Create the Hugging Face repository as private
  --num-workers N            Worker threads for upload_large_folder (default: 8)
  --stage-hosts H0,H1,H2,H3  Legacy local-copy path: after signing, re-stage the
                             production-signed core and trust files into the
                             local runtime cache on all 4 Spark nodes (not used
                             by published-source serving)
  --sparkrun-cache-dir DIR   Per-host sparkrun cache root for --stage-hosts
                             (default: ~/.cache/sparkrun)
  --stage-dir DIR            Explicit per-host /cache/runtime/flare path for --stage-hosts
  --force-stage              Overwrite existing local staged core on --stage-hosts
  --ssh-user USER            SSH username for --stage-hosts
  --ssh-key PATH             SSH identity file for --stage-hosts
  --ssh-opts OPTS            Additional SSH flags for --stage-hosts
  --dry-run                  Print resolved signing and upload plan without running
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-publish] %s\n' "$*" >&2; }
die() { printf '[flare-publish] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hf-repo) HF_REPO="${2:?--hf-repo requires ORG/REPO}"; shift 2 ;;
    --work-root) WORK_ROOT="${2:?--work-root requires a path}"; shift 2 ;;
    --core-dir) CORE_DIR="${2:?--core-dir requires a path}"; shift 2 ;;
    --profile) _CLI_PROFILE="${2:?--profile requires sparkarena|sparkarena-longctx|minimal}"; shift 2 ;;
    --dev-publisher) DEV_PUBLISHER_JSON="${2:?--dev-publisher requires a path}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --signing-key-dir) SIGNING_KEY_DIR="${2:?--signing-key-dir requires a path}"; shift 2 ;;
    --namespace) NAMESPACE="${2:?--namespace requires a value}"; shift 2 ;;
    --publisher-name) PUBLISHER_NAME="${2:?--publisher-name requires a value}"; shift 2 ;;
    --keygen) KEYGEN=1; shift ;;
    --keygen-only) KEYGEN=1; KEYGEN_ONLY=1; shift ;;
    --signed-output) SIGNED_OUTPUT="${2:?--signed-output requires a path}"; shift 2 ;;
    --skip-sign) SKIP_SIGN=1; shift ;;
    --skip-upload) SKIP_UPLOAD=1; shift ;;
    --private) PRIVATE_REPO=1; shift ;;
    --num-workers) NUM_WORKERS="${2:?--num-workers requires an integer}"; shift 2 ;;
    --stage-hosts) STAGE_HOSTS="${2:?--stage-hosts requires H0,H1,H2,H3}"; shift 2 ;;
    --sparkrun-cache-dir) SPARKRUN_CACHE_OVERRIDE="${2:?--sparkrun-cache-dir requires a path}"; shift 2 ;;
    --stage-dir) STAGE_DIR_OVERRIDE="${2:?--stage-dir requires a path}"; shift 2 ;;
    --force-stage) FORCE_STAGE=1; shift ;;
    --ssh-user) SSH_USER="${2:?--ssh-user requires a value}"; shift 2 ;;
    --ssh-key) SSH_KEY="${2:?--ssh-key requires a path}"; shift 2 ;;
    --ssh-opts) SSH_OPTS="${2:?--ssh-opts requires a value}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

# Load latest-export.env if present for defaults (explicit CLI flags win).
LATEST_ENV="${WORK_ROOT}/latest-export.env"
if [[ -f "${LATEST_ENV}" ]]; then
  _cli_core="${CORE_DIR}"
  _cli_devpub="${DEV_PUBLISHER_JSON}"
  _cli_img="${PREPARE_IMAGE}"
  _cli_profile="${_CLI_PROFILE}"
  # shellcheck source=/dev/null
  . "${LATEST_ENV}"
  [[ -n "${_cli_core}" ]] && CORE_DIR="${_cli_core}" || CORE_DIR="${EXPORTED_CORE_DIR:-${CORE_DIR}}"
  [[ -n "${_cli_devpub}" ]] && DEV_PUBLISHER_JSON="${_cli_devpub}" || DEV_PUBLISHER_JSON="${DEV_PUBLISHER_JSON:-${WORK_ROOT}/private/development-publisher.json}"
  [[ "${_cli_img}" != "littlecedar-flare-prepare:dsv41-weightless-acc2dca5" ]] && PREPARE_IMAGE="${_cli_img}"
  if [[ -n "${_cli_profile}" && "${_cli_profile}" != "${PROFILE}" ]]; then
    PREFILL_CHUNK_SIZE=""
    MLA_COMPUTE_MODE=""
    NATIVE_DENSE_ACTIVATIONS=""
  fi
fi
[[ -n "${_CLI_PROFILE}" ]] && PROFILE="${_CLI_PROFILE}"
DEV_PUBLISHER_JSON="${DEV_PUBLISHER_JSON:-${WORK_ROOT}/private/development-publisher.json}"

case "${PROFILE}" in
  sparkarena|sparkarena-longctx|minimal) ;;
  *) die "--profile/PROFILE must be sparkarena, sparkarena-longctx, or minimal (got: ${PROFILE})" ;;
esac

if [[ "${PROFILE}" == "sparkarena-longctx" ]]; then
  _profile_default_chunk=16384
  _profile_default_mla="bf16"
elif [[ "${PROFILE}" == "sparkarena" ]]; then
  _profile_default_chunk=8192
  _profile_default_mla="bf16"
else
  _profile_default_chunk=8192
  _profile_default_mla=""
fi
PROFILE_PREFILL_CHUNK_SIZE="${PREFILL_CHUNK_SIZE:-${_profile_default_chunk}}"
PROFILE_MLA_COMPUTE_MODE="${MLA_COMPUTE_MODE:-${_profile_default_mla}}"
PROFILE_NATIVE_DENSE_ACTIVATIONS="${NATIVE_DENSE_ACTIVATIONS:-0}"
if [[ "${PROFILE}" == "minimal" ]]; then
  _profile_details="TP=4, \`max_concurrency=32\`, \`prefill_chunk_size=${PROFILE_PREFILL_CHUNK_SIZE}\`, \`compile_workers=2\`, \`image_concurrency=4\`"
  if [[ -n "${PROFILE_MLA_COMPUTE_MODE}" ]]; then
    _profile_details+=", \`mla_compute_mode=${PROFILE_MLA_COMPUTE_MODE}\`"
  fi
else
  _profile_details="TP=4, \`max_concurrency=32\`, \`prefill_chunk_size=${PROFILE_PREFILL_CHUNK_SIZE}\`, \`packed_prefill=true\`, DSpark \`mtp_draft_tokens=7\`, \`mla_compute_mode=${PROFILE_MLA_COMPUTE_MODE:-bf16}\`, \`expert_scale_compression=csf\`"
fi
if [[ "${PROFILE_NATIVE_DENSE_ACTIVATIONS}" == "1" ]]; then
  _profile_details+=", \`native_dense_activations=true\`"
fi
PROFILE_DETAILS="${_profile_details}"

if [[ "${KEYGEN_ONLY}" != "1" ]]; then
  [[ -n "${HF_REPO}" ]] || die "--hf-repo ORG/REPO is required (or pass --keygen-only)"
  [[ "${HF_REPO}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
    || die "--hf-repo must be ORG/REPO (got: ${HF_REPO})"
  [[ -n "${NAMESPACE}" ]] || NAMESPACE="${HF_REPO%%/*}"
else
  [[ -n "${NAMESPACE}" ]] || {
    [[ -n "${HF_REPO}" ]] && NAMESPACE="${HF_REPO%%/*}" || die "--keygen-only requires --namespace NAME (or --hf-repo ORG/REPO)"
  }
fi

OFFICIAL_SOURCE="https://huggingface.co/${HF_REPO}"
RUN_STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
REPO_SLUG="${HF_REPO//\//__}"
SIGNED_OUTPUT="${SIGNED_OUTPUT:-${WORK_ROOT}/published/${REPO_SLUG}-${RUN_STAMP}}"

if [[ "${DRY_RUN}" == "1" ]]; then
  cat <<EOF
[dry-run] Flare core production signing + Hugging Face upload plan
  hf_repo:         ${HF_REPO:-<keygen-only>}
  official_source: ${OFFICIAL_SOURCE}
  namespace:       ${NAMESPACE}
  signing_key_dir: ${SIGNING_KEY_DIR} (keygen=${KEYGEN}, skip_sign=${SKIP_SIGN})
  source_core:     ${CORE_DIR:-<from latest-export.env>}
  signed_output:   ${SIGNED_OUTPUT}
  prepare_image:   ${PREPARE_IMAGE}
  profile:         ${PROFILE}
  profile_settings: ${PROFILE_DETAILS}
  upload:          $([[ "${SKIP_UPLOAD}" == "1" ]] && echo skipped || echo "HfApi.upload_large_folder (workers=${NUM_WORKERS}, private=${PRIVATE_REPO}, HF_XET_HIGH_PERFORMANCE=1)")
  stage_hosts:     ${STAGE_HOSTS:-none}
EOF
  exit 0
fi

command -v "${DOCKER_BIN}" >/dev/null || die "${DOCKER_BIN} not found on PATH"
"${DOCKER_BIN}" image inspect "${PREPARE_IMAGE}" >/dev/null 2>&1 \
  || die "preparation image not found locally: ${PREPARE_IMAGE}"

TMP_HF_ENV=""
cleanup() {
  if [[ -n "${TMP_HF_ENV}" ]]; then
    rm -f "${TMP_HF_ENV}"
  fi
}
trap cleanup EXIT INT TERM

#####################################################################
# 1. Optional interactive Ed25519 production keygen
#####################################################################
KEY_PEM="${SIGNING_KEY_DIR}/signing-key.pem"
PUB_JSON="${SIGNING_KEY_DIR}/publisher.json"

if [[ "${KEYGEN}" == "1" && ! -f "${KEY_PEM}" ]]; then
  [[ ! -e "${SIGNING_KEY_DIR}" ]] \
    || die "--keygen requires --signing-key-dir not to exist yet (ignition keygen refuses overwriting): ${SIGNING_KEY_DIR}"
  [[ -t 0 && -t 1 ]] || die "ignition keygen requires an interactive TTY for the >=16-byte signing passphrase"
  parent_dir="$(dirname "${SIGNING_KEY_DIR}")"
  base_name="$(basename "${SIGNING_KEY_DIR}")"
  mkdir -p "${parent_dir}"
  log "running interactive ignition keygen -> ${SIGNING_KEY_DIR} (namespace=${NAMESPACE})"
  "${DOCKER_BIN}" run -it --rm \
    --user "$(id -u):$(id -g)" \
    --entrypoint "" \
    --mount "type=bind,src=${parent_dir},dst=/signing-parent" \
    --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
    "${PREPARE_IMAGE}" \
    ignition keygen \
      --directory "/signing-parent/${base_name}" \
      --name "${PUBLISHER_NAME}" \
      --namespace "${NAMESPACE}"
  log "created encrypted key: ${KEY_PEM}"
  log "created public profile: ${PUB_JSON}"
  [[ "${KEYGEN_ONLY}" == "1" ]] && exit 0
elif [[ "${KEYGEN_ONLY}" == "1" ]]; then
  die "signing key already exists at ${KEY_PEM}; choose a new --signing-key-dir to rotate keys"
fi

[[ -n "${CORE_DIR}" && -d "${CORE_DIR}" && -f "${CORE_DIR}/model.safetensors" ]] \
  || die "exported core directory missing model.safetensors: ${CORE_DIR:-<unset>} (run export-flare-dsv41-weightless-core.sh or pass --core-dir)"

#####################################################################
# 2. Production signing (`ignition sign`) or reuse
#####################################################################
PUBLISH_DIR=""
VERIFY_PUB_JSON=""
VERIFY_TRUST_TOML=""

if [[ "${SKIP_SIGN}" == "1" ]]; then
  log "WARNING: --skip-sign enabled; uploading ${CORE_DIR} without production re-signing"
  PUBLISH_DIR="${CORE_DIR}"
  if [[ -f "${CORE_DIR}/publisher.json" ]]; then
    VERIFY_PUB_JSON="${CORE_DIR}/publisher.json"
  elif [[ -f "${DEV_PUBLISHER_JSON}" ]]; then
    VERIFY_PUB_JSON="${DEV_PUBLISHER_JSON}"
  else
    die "no publisher.json found in ${CORE_DIR} or ${DEV_PUBLISHER_JSON}"
  fi
else
  [[ -f "${KEY_PEM}" && -f "${PUB_JSON}" ]] \
    || die "missing production signing key/profile under ${SIGNING_KEY_DIR}; pass --keygen to create one"
  [[ -f "${DEV_PUBLISHER_JSON}" ]] \
    || die "source development publisher profile not found: ${DEV_PUBLISHER_JSON}"
  [[ ! -e "${SIGNED_OUTPUT}" ]] \
    || die "--signed-output already exists: ${SIGNED_OUTPUT}"
  [[ -t 0 && -t 1 ]] || die "ignition sign requires an interactive TTY to unlock ${KEY_PEM}"

  mkdir -p "$(dirname "${SIGNED_OUTPUT}")"
  src_real="$(cd "${CORE_DIR}" && pwd)"
  out_parent="$(cd "$(dirname "${SIGNED_OUTPUT}")" && pwd)"
  out_base="$(basename "${SIGNED_OUTPUT}")"
  key_dir_real="$(cd "${SIGNING_KEY_DIR}" && pwd)"
  dev_dir_real="$(cd "$(dirname "${DEV_PUBLISHER_JSON}")" && pwd)"
  dev_base="$(basename "${DEV_PUBLISHER_JSON}")"

  log "signing development core -> ${out_parent}/${out_base} (namespace=${NAMESPACE}, official_source=${OFFICIAL_SOURCE})"
  # When source and destination share WORK_ROOT, mount WORK_ROOT once so
  # `ignition sign` hard-links the ~300 GiB payload blobs without copying bytes.
  work_real="$(cd "${WORK_ROOT}" 2>/dev/null && pwd || true)"
  if [[ -n "${work_real}" && "${src_real}" == "${work_real}/"* && "${out_parent}" == "${work_real}"* ]]; then
    rel_src="${src_real#"${work_real}/"}"
    rel_out="${out_parent#"${work_real}"}/${out_base}"
    rel_out="${rel_out#/}"
    "${DOCKER_BIN}" run -it --rm \
      --user "$(id -u):$(id -g)" \
      --entrypoint "" \
      --mount "type=bind,src=${work_real},dst=/work" \
      --mount "type=bind,src=${key_dir_real},dst=/signing,readonly" \
      --mount "type=bind,src=${dev_dir_real},dst=/devpub,readonly" \
      --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
      "${PREPARE_IMAGE}" \
      ignition sign "/work/${rel_src}" \
        --output "/work/${rel_out}" \
        --signing-key /signing/signing-key.pem \
        --namespace "${NAMESPACE}" \
        --official-source "${OFFICIAL_SOURCE}" \
        --development-publisher "/devpub/${dev_base}"
  else
    "${DOCKER_BIN}" run -it --rm \
      --user "$(id -u):$(id -g)" \
      --entrypoint "" \
      --mount "type=bind,src=${src_real},dst=/src-core,readonly" \
      --mount "type=bind,src=${out_parent},dst=/out-parent" \
      --mount "type=bind,src=${key_dir_real},dst=/signing,readonly" \
      --mount "type=bind,src=${dev_dir_real},dst=/devpub,readonly" \
      --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
      "${PREPARE_IMAGE}" \
      ignition sign /src-core \
        --output "/out-parent/${out_base}" \
        --signing-key /signing/signing-key.pem \
        --namespace "${NAMESPACE}" \
        --official-source "${OFFICIAL_SOURCE}" \
        --development-publisher "/devpub/${dev_base}"
  fi

  PUBLISH_DIR="${out_parent}/${out_base}"
  # Per Hyperflare docs/signing.md, publisher.json lives unchanged at repo root.
  cp -f "${PUB_JSON}" "${PUBLISH_DIR}/publisher.json"
  chmod 644 "${PUBLISH_DIR}/publisher.json"
  VERIFY_PUB_JSON="${PUBLISH_DIR}/publisher.json"

  # Write a present-state model card if absent.
  if [[ ! -f "${PUBLISH_DIR}/README.md" ]]; then
    cat > "${PUBLISH_DIR}/README.md" <<EOF
---
license: mit
base_model: ${MODEL_REPO}
tags:
  - flare
  - helios
  - gb10
  - sm121
  - deepseek-v4.1-flash
  - glp-steering
---

# ${HF_REPO}

Exported 4-rank tensor-parallel (TP=4) Hyperflare runtime core for
\`${MODEL_REPO}\` targeting 4x NVIDIA DGX Spark (GB10, SM121) over switched
ConnectX-7 RoCEv2, with a baked GLP v3 projective steering control vector.

## Artifact provenance

- **Source checkpoint:** \`${MODEL_REPO}\` @ \`${MODEL_REVISION}\`
- **GLP control vector:** \`${GLP_REPO}\` @ \`${GLP_REVISION}\` (\`${GLP_FILE}\`, SHA-256 \`${GLP_SHA256}\`, spec v3, \`hc_fold_pre_engram\` + companion \`o_proj\`, layers 1–30)
- **Preparation profile:** \`${PROFILE}\` (${PROFILE_DETAILS})
- **Publisher profile:** \`publisher.json\` at repository root (namespace \`${NAMESPACE}\`)

## Runtime contract

- Declared FP32 per-request core parameter: \`core_parameters.steering_scale\`
  - Default: \`0.0\` (unsteered; bypasses projection arithmetic with bit-identical output)
  - Inclusive range: \`[0.0, 4.0]\` (recommended steered dose: \`1.0\`)
- Prefix-cache isolation: Helios hashes \`core_parameters\` into \`PrefixHistory\`, keeping unsteered (\`0.0\`) and steered (\`> 0.0\`) requests isolated on one loaded core.
- Serving with dual model names uses stock \`flare\` behind \`flare-glp-proxy\` via \`recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml\` in \`littlecedar/sparkrun-recipe-registry\`.
EOF
  fi
fi

# Generate matching trust.toml for offline verification and optional local staging.
VERIFY_TRUST_TOML="${WORK_ROOT}/published/${REPO_SLUG}.trust.toml"
mkdir -p "$(dirname "${VERIFY_TRUST_TOML}")"
python3 - "${VERIFY_PUB_JSON}" "${VERIFY_TRUST_TOML}" <<'PY'
import hashlib, json, pathlib, sys
profiles = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if not isinstance(profiles, list) or not profiles:
    raise SystemExit("publisher.json must be a non-empty JSON list")
blocks = []
for row in profiles:
    key = bytes(row["public_key"])
    if len(key) != 32:
        raise SystemExit("invalid Ed25519 public key length")
    fp = hashlib.sha256(key).hexdigest()
    ns = row["namespace"]
    name = row.get("name", ns)
    blocks.append(
        f'[[trusted]]\n'
        f'fingerprint = "{fp}"\n'
        f'namespace = {json.dumps(ns)}\n'
        f'public_key = "{key.hex()}"\n'
        f'name = {json.dumps(name)}\n'
        f'identity = "profile"\n'
    )
pathlib.Path(sys.argv[2]).write_text("\n".join(blocks), encoding="utf-8")
PY

#####################################################################
# 3. Verify all 4 ranks offline with `flare inspect` before uploading
#####################################################################
log "verifying all 4 ranks of ${PUBLISH_DIR} offline before upload"
pub_real="$(cd "${PUBLISH_DIR}" && pwd)"
vpub_dir="$(cd "$(dirname "${VERIFY_PUB_JSON}")" && pwd)"
vpub_base="$(basename "${VERIFY_PUB_JSON}")"
vtrust_dir="$(cd "$(dirname "${VERIFY_TRUST_TOML}")" && pwd)"
vtrust_base="$(basename "${VERIFY_TRUST_TOML}")"

for rank in 0 1 2 3; do
  json_out="$("${DOCKER_BIN}" run --rm \
    --user "$(id -u):$(id -g)" \
    --entrypoint "" \
    --mount "type=bind,src=${pub_real},dst=/core,readonly" \
    --mount "type=bind,src=${vpub_dir},dst=/vpub,readonly" \
    --mount "type=bind,src=${vtrust_dir},dst=/vtrust,readonly" \
    --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
    "${PREPARE_IMAGE}" \
    /usr/local/bin/flare inspect /core/model.safetensors \
      --core-cache /tmp/flare-inspect-cores \
      --rank "${rank}" \
      --trust-store "/vtrust/${vtrust_base}" \
      --publisher-keys "/vpub/${vpub_base}" \
      --json)"
  python3 - "${rank}" "${json_out}" <<'PY'
import json, sys
rank = int(sys.argv[1])
data = json.loads(sys.argv[2])
pkg = data.get("core", data.get("package", {}))
if pkg.get("cluster", {}).get("world") != 4:
    raise SystemExit(f"expected world=4, got {pkg.get('cluster')!r}")
if [r.get("rank") for r in data.get("ranks", [])] != [rank]:
    raise SystemExit(f"rank {rank} verification mismatch")
PY
  log "verified signed rank ${rank}/4"
done

#####################################################################
# 4. Resumable upload to Hugging Face via HfApi.upload_large_folder
#####################################################################
if [[ "${SKIP_UPLOAD}" != "1" ]]; then
  HF_TOKEN_VALUE="${HF_TOKEN:-}"
  if [[ -z "${HF_TOKEN_VALUE}" && -f "${HOME}/.cache/huggingface/token" ]]; then
    HF_TOKEN_VALUE="$(tr -d '\r\n' < "${HOME}/.cache/huggingface/token")"
  fi
  [[ -n "${HF_TOKEN_VALUE}" ]] || die "HF_TOKEN not set and ~/.cache/huggingface/token not found; run 'hf auth login' or export HF_TOKEN"

  # Hard-link PUBLISH_DIR into an upload staging sibling so upload_large_folder's
  # `.cache/huggingface/` resume directory never mutates PUBLISH_DIR.
  UPLOAD_STAGE="${pub_real}.hf-upload"
  mkdir -p "${UPLOAD_STAGE}"
  log "refreshing hard-linked upload staging view at ${UPLOAD_STAGE}"
  python3 - "${pub_real}" "${UPLOAD_STAGE}" <<'PY'
import errno, os, pathlib, shutil, sys
src = pathlib.Path(sys.argv[1])
dst = pathlib.Path(sys.argv[2])
for path in src.rglob("*"):
    rel = path.relative_to(src)
    if rel.parts and rel.parts[0] == ".cache":
        continue
    target = dst / rel
    if path.is_dir():
        target.mkdir(parents=True, exist_ok=True)
    elif path.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if os.path.samefile(path, target):
                continue
            target.unlink()
        try:
            os.link(path, target)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            shutil.copy2(path, target)
PY

  umask 077
  mkdir -p -m 700 "${WORK_ROOT}/private"
  TMP_HF_ENV="$(mktemp "${WORK_ROOT}/private/hf-upload.XXXXXX")"
  printf 'HF_TOKEN=%s\n' "${HF_TOKEN_VALUE}" > "${TMP_HF_ENV}"
  chmod 600 "${TMP_HF_ENV}"

  log "uploading ${HF_REPO} (workers=${NUM_WORKERS}, private=${PRIVATE_REPO}, HF_XET_HIGH_PERFORMANCE=1)"
  "${DOCKER_BIN}" run -i --rm \
    --user "$(id -u):$(id -g)" \
    --entrypoint "" \
    --mount "type=bind,src=${UPLOAD_STAGE},dst=/upload" \
    --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
    --env HOME=/tmp \
    --env HF_XET_HIGH_PERFORMANCE=1 \
    --env-file "${TMP_HF_ENV}" \
    "${PREPARE_IMAGE}" \
    /opt/flare/.venv/bin/python - "${HF_REPO}" "${PRIVATE_REPO}" "${NUM_WORKERS}" <<'PY'
import os, sys
from huggingface_hub import HfApi

repo_id = sys.argv[1]
private = sys.argv[2] == "1"
workers = int(sys.argv[3])

api = HfApi(token=os.environ["HF_TOKEN"])
api.create_repo(repo_id=repo_id, repo_type="model", private=private, exist_ok=True)
api.upload_large_folder(
    repo_id=repo_id,
    repo_type="model",
    folder_path="/upload",
    num_workers=workers,
    print_report=True,
)
info = api.model_info(repo_id=repo_id)
print(f"[flare-publish] PUBLISHED_HF_URL=https://huggingface.co/{repo_id}", flush=True)
print(f"[flare-publish] PUBLISHED_HF_COMMIT={info.sha}", flush=True)
PY
fi

#####################################################################
# 5. Optional: re-stage production-signed core + trust onto all 4 Sparks
#####################################################################
if [[ -n "${STAGE_HOSTS}" ]]; then
  MODEL_KEY="$(python3 - "${MODEL_REPO}" "${MODEL_REVISION}" <<'PY'
import hashlib, re, sys
model, rev = sys.argv[1], sys.argv[2]
short_hash = hashlib.sha256(f"{model}@{rev}".encode("utf-8", "replace")).hexdigest()[:8]
label = model.rstrip("/").rsplit("/", 1)[-1] if model.startswith("/") else model
cleaned = re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", label.strip().replace("/", "__"))).strip("-._")[:48].strip("-._") or "unknown"
print(f"{cleaned}-{short_hash}")
PY
)"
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
    hn="$(hostname 2>/dev/null || true)"; hns="$(hostname -s 2>/dev/null || true)"; hnf="$(hostname -f 2>/dev/null || true)"
    [[ -n "${hn}" && "${h}" == "${hn}" ]] && return 0
    [[ -n "${hns}" && "${h}" == "${hns}" ]] && return 0
    [[ -n "${hnf}" && "${h}" == "${hnf}" ]] && return 0
    command -v ip >/dev/null 2>&1 && ip -4 -o addr show 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | grep -Fxq "${h}" && return 0
    return 1
  }
  ssh_target() {
    [[ -n "${SSH_USER}" && "$1" != *@* ]] && printf '%s@%s' "${SSH_USER}" "$1" || printf '%s' "$1"
  }
  run_host() {
    local h="$1"; shift
    if is_local_host "${h}"; then
      bash -s -- "$@"
    else
      local q=""
      for a in "$@"; do q+=" $(printf '%q' "${a}")"; done
      "${SSH_CMD[@]}" "$(ssh_target "${h}")" "bash -s --${q}"
    fi
  }
  run_host_with_stdin() {
    local h="$1"; shift
    local script
    script="$(cat <&3)"
    if is_local_host "${h}"; then
      bash -c "${script}" -- "$@"
    else
      local q=""
      for a in "$@"; do q+=" $(printf '%q' "${a}")"; done
      "${SSH_CMD[@]}" "$(ssh_target "${h}")" "bash -c $(printf '%q' "${script}") --${q}"
    fi
  }

  IFS=',' read -r -a SH_LIST <<< "${STAGE_HOSTS}"
  for i in "${!SH_LIST[@]}"; do
    h="${SH_LIST[$i]// /}"
    [[ -n "${h}" ]] || continue
    log "re-staging production-signed core onto rank ${i} (${h})"
    sdir="$(run_host "${h}" "${SPARKRUN_CACHE_OVERRIDE}" "${STAGE_DIR_OVERRIDE}" "${MODEL_KEY}" "${RUN_STAMP}" "${FORCE_STAGE}" <<'REMOTE'
set -euo pipefail
scache="${1:-${HOME}/.cache/sparkrun}"; override="$2"; mkey="$3"; stamp="$4"; force="$5"
stage="${override:-${scache%/}/runtime-cache/vllm/${mkey}/flare}"
mkdir -p "${stage}/trust"
if [[ -e "${stage}/core" && "${force}" != "1" ]]; then
  echo "staged core already exists at ${stage}/core (pass --force-stage to replace)" >&2
  exit 2
fi
rm -rf "${stage}/.core.prod.${stamp}"
mkdir -p "${stage}/.core.prod.${stamp}"
printf '%s\n' "${stage}"
REMOTE
    )"
    if is_local_host "${h}"; then
      cp -al "${pub_real}/." "${sdir}/.core.prod.${RUN_STAMP}/" 2>/dev/null \
        || cp -a "${pub_real}/." "${sdir}/.core.prod.${RUN_STAMP}/"
    else
      tar -C "${pub_real}" -cf - . \
        | run_host_with_stdin "${h}" "${sdir}/.core.prod.${RUN_STAMP}" 3<<'REMOTE'
set -euo pipefail
tar -C "$1" -xf - --no-same-owner
REMOTE
    fi
    pub_b64="$(base64 -w0 < "${VERIFY_PUB_JSON}")"
    trust_b64="$(base64 -w0 < "${VERIFY_TRUST_TOML}")"
    run_host "${h}" "${sdir}" "${RUN_STAMP}" "${pub_b64}" "${trust_b64}" <<'REMOTE'
set -euo pipefail
stage="$1"; stamp="$2"; pub_b64="$3"; trust_b64="$4"
if [[ -e "${stage}/core" ]]; then
  mv "${stage}/core" "${stage}/core.prev.${stamp}"
fi
mv "${stage}/.core.prod.${stamp}" "${stage}/core"
printf '%s' "${pub_b64}" | base64 -d > "${stage}/trust/publisher.json"
printf '%s' "${trust_b64}" | base64 -d > "${stage}/trust/trust.toml"
chmod 644 "${stage}/trust/publisher.json" "${stage}/trust/trust.toml"
REMOTE
  done
  log "re-staged production-signed core + trust files across ${#SH_LIST[@]} hosts"
fi

log "done."
