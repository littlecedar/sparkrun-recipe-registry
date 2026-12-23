#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Promote an exported TP=1 Mistral 5 NemoChonk Nano GLP v3 Flare development
# core to a production-signed core (`ignition sign`), verify it offline on one
# DG10/GB10 host with `flare inspect`, and optionally upload it to Hugging Face
# as a private/public model repository using resumable `upload_large_folder`.
#
# `ignition sign` reads the encrypted Ed25519 passphrase from an interactive
# TTY; run this script from a terminal on the GB10 host holding the core.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DOCKER_BIN="${DOCKER_BIN:-docker}"
HF_HOME_HOST="${HF_HOME:-$HOME/.cache/huggingface}"

HF_REPO=""
WORK_ROOT="${HOME}/.cache/flare-glp-prep"
CORE_DIR=""
DEV_PUBLISHER_JSON=""
PREPARE_IMAGE=""
SIGNING_KEY_DIR="${HOME}/.config/flare/signing"
PUBLISHER_NAME="Little Cedar Group"
NAMESPACE="littlecedar"
OFFICIAL_SOURCE=""
SIGNED_OUTPUT=""
SKIP_SIGN=0
SKIP_UPLOAD=0
PRIVATE_REPO=0
NUM_WORKERS=8
DRY_RUN=0

MODEL_REPO="mistralai/NemoChonk-Nano-95B-A7B-Preview"
MODEL_REVISION="734979ee6f2e51b194a223139ce58b00f7a6dde2"
GLP_REPO="msuiche/NemoChonk-Nano-95B-A7B-Preview-msuiche-steered-GLP"
GLP_REVISION="d4f290d2675b34bb43628e1ca04dcb85c96e5ba3"
GLP_FILE="nemochonk-read-rank3-v3.gguf"
GLP_SHA256="0eb2f33e75ccbcf72ab8db7cb96794217598edbb7c18748ceadf2e31b9e03337"
EXPECTED_PUBLIC_KEY="cb58b9353ad2436a743ac5482354b2585e99d0823725a84abbdf4034ce7977ce"
EXPECTED_NAMESPACE="littlecedar"

usage() {
  cat <<'EOF'
Usage: publish-flare-mistral-weightless-hf.sh --hf-repo ORG/REPO [OPTIONS]

Run on the GB10 node holding the exported TP=1 Mistral 5 core to:
  1. Sign the development core with the Little Cedar production key
     (`ignition sign`, interactive passphrase prompt over a TTY), write root
     publisher.json and a model card README.
  2. Verify rank 0 offline with `flare inspect` and check the steering_scale
     [0.0, 1.0] default 0.0 runtime contract.
  3. Upload the signed core to Hugging Face unless --skip-upload is passed.

Options:
  --hf-repo ORG/REPO         Target Hugging Face model repository (required unless --skip-upload)
  --work-root DIR            Host work root holding latest-export.env
                             (default: ~/.cache/flare-glp-prep)
  --core-dir DIR             Exported development core directory (default: from latest-export.env)
  --dev-publisher PATH       Development publisher profile (default: from latest-export.env)
  --prepare-image REF        Preparation image with ignition/flare/hf (default: from latest-export.env)
  --signing-key-dir DIR      Directory holding signing-key.pem and publisher.json
                             (default: ~/.config/flare/signing)
  --namespace NAME           Publisher namespace (default: littlecedar)
  --official-source URL      Published repository URL (default: https://huggingface.co/<hf-repo>)
  --signed-output DIR        Signed core destination (default: <work-root>/published/<repo-slug>)
  --skip-sign                Upload/verify --core-dir without production signing
  --skip-upload              Sign and verify locally without uploading
  --private                  Create/upload the HF repository as private
  --num-workers N            upload_large_folder workers (default: 8)
  --dry-run                  Print the resolved plan without running
  -h, --help                 Show this help text
EOF
}

log() { printf '[flare-mistral-publish] %s\n' "$*" >&2; }
die() { printf '[flare-mistral-publish] FATAL: %s\n' "$*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hf-repo) HF_REPO="${2:?--hf-repo requires ORG/REPO}"; shift 2 ;;
    --work-root) WORK_ROOT="${2:?--work-root requires a path}"; shift 2 ;;
    --core-dir) CORE_DIR="${2:?--core-dir requires a path}"; shift 2 ;;
    --dev-publisher) DEV_PUBLISHER_JSON="${2:?--dev-publisher requires a path}"; shift 2 ;;
    --prepare-image) PREPARE_IMAGE="${2:?--prepare-image requires a value}"; shift 2 ;;
    --signing-key-dir) SIGNING_KEY_DIR="${2:?--signing-key-dir requires a path}"; shift 2 ;;
    --namespace) NAMESPACE="${2:?--namespace requires a value}"; shift 2 ;;
    --official-source) OFFICIAL_SOURCE="${2:?--official-source requires a URL}"; shift 2 ;;
    --signed-output) SIGNED_OUTPUT="${2:?--signed-output requires a path}"; shift 2 ;;
    --skip-sign) SKIP_SIGN=1; shift ;;
    --skip-upload) SKIP_UPLOAD=1; shift ;;
    --private) PRIVATE_REPO=1; shift ;;
    --num-workers) NUM_WORKERS="${2:?--num-workers requires an integer}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown option: $1 (use --help)" ;;
  esac
done

if [[ -f "${WORK_ROOT}/latest-export.env" ]]; then
  # shellcheck disable=SC1091
  source "${WORK_ROOT}/latest-export.env"
  [[ -z "${CORE_DIR}" ]] && CORE_DIR="${EXPORTED_CORE_DIR:-}"
  [[ -z "${DEV_PUBLISHER_JSON}" ]] && DEV_PUBLISHER_JSON="${DEV_PUBLISHER_JSON:-${WORK_ROOT}/trust/publisher.json}"
  [[ -z "${PREPARE_IMAGE}" ]] && PREPARE_IMAGE="${PREPARE_IMAGE:-littlecedar-flare-prepare:mistral5-weightless-12ccb8a2}"
fi
[[ -n "${PREPARE_IMAGE}" ]] || PREPARE_IMAGE="littlecedar-flare-prepare:mistral5-weightless-12ccb8a2"
[[ -n "${DEV_PUBLISHER_JSON}" ]] || DEV_PUBLISHER_JSON="${WORK_ROOT}/trust/publisher.json"

if [[ -z "${HF_REPO}" && "${SKIP_UPLOAD}" != "1" ]]; then
  die "--hf-repo is required unless --skip-upload is passed"
fi
if [[ -n "${HF_REPO}" ]]; then
  [[ "${HF_REPO}" == */* ]] || die "--hf-repo must be ORG/REPO"
  [[ -n "${OFFICIAL_SOURCE}" ]] || OFFICIAL_SOURCE="https://huggingface.co/${HF_REPO}"
  REPO_SLUG="${HF_REPO//\//--}"
  [[ -n "${SIGNED_OUTPUT}" ]] || SIGNED_OUTPUT="${WORK_ROOT}/published/${REPO_SLUG}"
else
  [[ -n "${SIGNED_OUTPUT}" ]] || SIGNED_OUTPUT="${WORK_ROOT}/published/local-signed"
fi

if [[ "${DRY_RUN}" == "1" ]]; then
  cat <<EOF
[dry-run] TP=1 Mistral 5 GLP core signing/publish plan
  work_root:      ${WORK_ROOT}
  core_dir:       ${CORE_DIR:-<from latest-export.env>}
  dev_publisher:  ${DEV_PUBLISHER_JSON}
  prepare_image:  ${PREPARE_IMAGE}
  signing_key:    ${SIGNING_KEY_DIR}/signing-key.pem (encrypted; interactive TTY prompt)
  signed_output:  ${SIGNED_OUTPUT}
  hf_repo:        ${HF_REPO:-<skipped>} (private=${PRIVATE_REPO}, upload=$([[ "${SKIP_UPLOAD}" == "1" ]] && echo skipped || echo enabled))
  official_source: ${OFFICIAL_SOURCE:-<unset>}
EOF
  exit 0
fi

[[ -n "${CORE_DIR}" && -d "${CORE_DIR}" && -f "${CORE_DIR}/model.safetensors" ]] \
  || die "exported development core directory missing model.safetensors: ${CORE_DIR:-<unset>} (run export-flare-mistral-weightless-core.sh or pass --core-dir)"
[[ -f "${DEV_PUBLISHER_JSON}" ]] \
  || die "development publisher profile not found: ${DEV_PUBLISHER_JSON}"
command -v "${DOCKER_BIN}" >/dev/null || die "${DOCKER_BIN} not found on PATH"
"${DOCKER_BIN}" image inspect "${PREPARE_IMAGE}" >/dev/null 2>&1 \
  || die "preparation image not found locally: ${PREPARE_IMAGE}"

KEY_PEM="${SIGNING_KEY_DIR}/signing-key.pem"
PUB_JSON="${SIGNING_KEY_DIR}/publisher.json"

if [[ "${SKIP_SIGN}" == "1" ]]; then
  log "WARNING: --skip-sign enabled; using ${CORE_DIR} without production re-signing"
  PUBLISH_DIR="${CORE_DIR}"
  VERIFY_PUB_JSON="${PUB_JSON}"
  [[ -f "${VERIFY_PUB_JSON}" ]] || die "missing publisher profile for --skip-sign: ${VERIFY_PUB_JSON}"
else
  [[ -f "${KEY_PEM}" && -f "${PUB_JSON}" ]] \
    || die "missing production signing key/profile under ${SIGNING_KEY_DIR}; provide signing-key.pem and publisher.json"
  [[ -t 0 && -t 1 ]] \
    || die "ignition sign requires an interactive TTY to unlock ${KEY_PEM}; run from a terminal on the GB10 host holding the core"
  [[ ! -e "${SIGNED_OUTPUT}" ]] || die "--signed-output already exists: ${SIGNED_OUTPUT}"
  [[ "${GLP_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "invalid GLP_SHA256"

  python3 - "${PUB_JSON}" "${EXPECTED_NAMESPACE}" "${EXPECTED_PUBLIC_KEY}" <<'PY'
import json, sys
path, namespace, expected_key = sys.argv[1:4]
profiles = json.loads(open(path, encoding="utf-8").read())
if not isinstance(profiles, list) or len(profiles) != 1:
    raise SystemExit(f"{path}: expected exactly one publisher profile")
row = profiles[0]
if row.get("namespace") != namespace:
    raise SystemExit(f"{path}: namespace {row.get('namespace')!r}, expected {namespace!r}")
key_hex = bytes(row.get("public_key", [])).hex()
if key_hex != expected_key:
    raise SystemExit(f"{path}: public key {key_hex} does not match pinned Little Cedar key {expected_key}")
if row.get("development") is not False:
    raise SystemExit(f"{path}: expected a production (development=false) publisher profile")
print(f"publisher profile verified: namespace={namespace} public_key={key_hex}")
PY

  mkdir -p "$(dirname "${SIGNED_OUTPUT}")"
  src_real="$(cd "${CORE_DIR}" && pwd)"
  out_parent="$(cd "$(dirname "${SIGNED_OUTPUT}")" && pwd)"
  out_base="$(basename "${SIGNED_OUTPUT}")"
  key_dir_real="$(cd "${SIGNING_KEY_DIR}" && pwd)"
  dev_dir_real="$(cd "$(dirname "${DEV_PUBLISHER_JSON}")" && pwd)"
  dev_base="$(basename "${DEV_PUBLISHER_JSON}")"
  work_real="$(cd "${WORK_ROOT}" 2>/dev/null && pwd || true)"

  log "signing ${src_real} -> ${out_parent}/${out_base} (namespace=${NAMESPACE}, official_source=${OFFICIAL_SOURCE})"
  log "ignition sign will prompt for the signing-key passphrase on this TTY"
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
  cp -f "${PUB_JSON}" "${PUBLISH_DIR}/publisher.json"
  chmod 644 "${PUBLISH_DIR}/publisher.json"
  VERIFY_PUB_JSON="${PUBLISH_DIR}/publisher.json"

  if [[ ! -f "${PUBLISH_DIR}/README.md" ]]; then
    cat > "${PUBLISH_DIR}/README.md" <<EOF
---
license: other
license_name: mistral-5-ecosystem-open-weight-license
base_model: ${MODEL_REPO}
tags:
  - flare
  - helios
  - gb10
  - sm121
  - mistral5
  - nemochonk-nano
  - glp-steering
---

# ${HF_REPO}

Exported TP=1 Hyperflare runtime core for \`${MODEL_REPO}\` targeting one NVIDIA
DGX Spark (GB10, SM121), with baked GLP v3 learned-read steering.

## Artifact provenance

- **Source checkpoint:** \`${MODEL_REPO}\` @ \`${MODEL_REVISION}\`
- **GLP control vector:** \`${GLP_REPO}\` @ \`${GLP_REVISION}\` (\`${GLP_FILE}\`, SHA-256 \`${GLP_SHA256}\`, spec v3, \`project\` mode, rank-3 orthonormal \`residual_stream_post_layer\`, layers 10–36 of 40 fused blocks)
- **Serving stack:** Hyperflare \`flare\` v0.7.10 prep (1e4df717) + \`flare-glp-proxy\`
- **Publisher profile:** \`publisher.json\` at repository root (namespace \`${NAMESPACE}\`)

## Runtime contract

- Declared FP32 per-request core parameter: \`core_parameters.steering_scale\`
  - Default: \`0.0\` (unsteered; bit-exact unsteered output)
  - Inclusive range: \`[0.0, 1.0]\` (recommended steered dose: \`1.0\`)
  - Projection runs in FP32 before RMSNorm at block-final wide-residual reads only
    (next-block mixer/shortcut reads and final readout), matching the NemoChonk
    learned-read reference \`read_project_patch.py\`; block-input reads and the
    intra-block mixer-to-FFN read stay unsteered.
- Prefix-cache isolation: Helios hashes \`core_parameters\` into \`PrefixHistory\`,
  keeping unsteered and steered requests isolated on one loaded core.
- Dual-name serving uses stock \`flare\` behind \`flare-glp-proxy\` via
  \`recipes/mistral/nemochonk-nano-95b-a7b-flare-glp-tp1-1m-weightless.yaml\` in
  \`littlecedar/sparkrun-recipe-registry\`.

## License

The source checkpoint and derived core follow the Mistral 5 Ecosystem Open
Weight License; see the upstream model repository and \`LICENSE.md\`.
EOF
  fi

  if [[ -f "${HF_HOME_HOST}/hub/models--mistralai--NemoChonk-Nano-95B-A7B-Preview/snapshots/${MODEL_REVISION}/LICENSE.md" ]]; then
    cp -f "${HF_HOME_HOST}/hub/models--mistralai--NemoChonk-Nano-95B-A7B-Preview/snapshots/${MODEL_REVISION}/LICENSE.md" "${PUBLISH_DIR}/LICENSE.md"
    chmod 644 "${PUBLISH_DIR}/LICENSE.md"
  fi
fi

# Generate matching trust.toml for offline verification.
VERIFY_TRUST_TOML="${WORK_ROOT}/published/$(basename "${PUBLISH_DIR}").trust.toml"
mkdir -p "$(dirname "${VERIFY_TRUST_TOML}")"
python3 - "${VERIFY_PUB_JSON}" "${VERIFY_TRUST_TOML}" <<'PY'
import json, pathlib, sys
profiles = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
if not isinstance(profiles, list) or not profiles:
    raise SystemExit("publisher.json must be a non-empty JSON list")
blocks = []
for row in profiles:
    key = bytes(row["public_key"])
    if len(key) != 32:
        raise SystemExit("invalid public key length")
    import hashlib
    fingerprint = hashlib.sha256(key).hexdigest()
    blocks.append(
        f'[[trusted]]\n'
        f'fingerprint = "{fingerprint}"\n'
        f'namespace = {json.dumps(row["namespace"])}\n'
        f'public_key = "{key.hex()}"\n'
        f'name = {json.dumps(row.get("name", row["namespace"]))}\n'
        f'identity = "profile"\n'
    )
pathlib.Path(sys.argv[2]).write_text("\n".join(blocks), encoding="utf-8")
PY

log "verifying TP=1 signed core offline with flare inspect"
pub_real="$(cd "${PUBLISH_DIR}" && pwd)"
vpub_dir="$(cd "$(dirname "${VERIFY_PUB_JSON}")" && pwd)"
vpub_base="$(basename "${VERIFY_PUB_JSON}")"
vtrust_dir="$(cd "$(dirname "${VERIFY_TRUST_TOML}")" && pwd)"
vtrust_base="$(basename "${VERIFY_TRUST_TOML}")"
INSPECT_JSON="$("${DOCKER_BIN}" run --rm \
  --user "$(id -u):$(id -g)" \
  --entrypoint "" \
  --mount "type=bind,src=${pub_real},dst=/core,readonly" \
  --mount "type=bind,src=${vpub_dir},dst=/pub,readonly" \
  --mount "type=bind,src=${vtrust_dir},dst=/trust,readonly" \
  --mount "type=bind,src=/etc/passwd,dst=/etc/passwd,readonly" \
  "${PREPARE_IMAGE}" \
  /usr/local/bin/flare inspect --all --json /core/model.safetensors \
    --core-cache /tmp/flare-inspect-cores \
    --rank 0 \
    --trust-store "/trust/${vtrust_base}" \
    --publisher-keys "/pub/${vpub_base}")"
INSPECT_JSON_FILE="$(mktemp "${TMPDIR:-/tmp}/flare-mistral-publish-inspect.XXXXXX")"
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
    raise SystemExit(f"signed core does not declare core_parameters.steering_scale in {params!r}")
default = float(declared.get("default_value", declared.get("default", 0.0)))
bounds = declared.get("range") or {}
minimum = float(bounds.get("min", declared.get("minimum", 0.0)))
maximum = float(bounds.get("max", declared.get("maximum", 1.0)))
if default != 0.0 or minimum != 0.0 or maximum != 1.0:
    raise SystemExit(f"unexpected steering_scale declaration: {declared!r}")
print("verified signed TP=1 core and steering_scale [0.0, 1.0] default 0.0")
PY
rm -f "${INSPECT_JSON_FILE}"

if [[ "${SKIP_UPLOAD}" == "1" ]]; then
  log "skipping upload (--skip-upload); signed core at ${PUBLISH_DIR}"
  log "done."
  exit 0
fi

if [[ "${SKIP_SIGN}" == "1" && -f "${PUBLISH_DIR}/publisher.json" ]]; then
  :
fi

HF_TOKEN_VALUE="${HF_TOKEN:-}"
if [[ -z "${HF_TOKEN_VALUE}" && -f "${HOME}/.cache/huggingface/token" ]]; then
  HF_TOKEN_VALUE="$(tr -d '\r\n' < "${HOME}/.cache/huggingface/token")"
fi
[[ -n "${HF_TOKEN_VALUE}" ]] || die "HF_TOKEN not set and ~/.cache/huggingface/token not found; run 'hf auth login' or export HF_TOKEN"

UPLOAD_STAGE="${pub_real}.hf-upload"
mkdir -p "${UPLOAD_STAGE}"
log "refreshing hard-linked upload staging at ${UPLOAD_STAGE}"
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
trap 'rm -f "${TMP_HF_ENV}"' EXIT
printf 'HF_TOKEN=%s\n' "${HF_TOKEN_VALUE}" > "${TMP_HF_ENV}"
chmod 600 "${TMP_HF_ENV}"

log "uploading ${HF_REPO} (private=${PRIVATE_REPO}, workers=${NUM_WORKERS}, HF_XET_HIGH_PERFORMANCE=1)"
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
api.upload_large_folder(repo_id=repo_id, repo_type="model", folder_path="/upload", num_workers=workers, print_report=True)
info = api.model_info(repo_id=repo_id)
print(f"[flare-mistral-publish] PUBLISHED_HF_URL=https://huggingface.co/{repo_id}", flush=True)
print(f"[flare-mistral-publish] PUBLISHED_HF_COMMIT={info.sha}", flush=True)
PY
log "done."
