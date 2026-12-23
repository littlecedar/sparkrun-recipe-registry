#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Run on sparkrun's control machine after the VL serve is ready. The factory
# stages this file beside the recipe and harvests outputs/ with the boot receipt.
set -euo pipefail

export MOD_NAME="vl-second-boot-post"
MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { printf '[%s] %s\n' "${MOD_NAME}" "$*"; }

recipe_path="${SPARKRUN_RECIPE_NAME:?SPARKRUN_RECIPE_NAME is required}"
recipe_dir="$(dirname "${recipe_path}")"
stage_root="$(cd "${recipe_dir}/../.." && pwd)"
output_dir="${stage_root}/outputs/vl-second-boot"
mkdir -p "${output_dir}"

# post_commands runs on the factory head. SPARKRUN_RECIPE_NAME is the exact
# staged recipe path used for the serving container's sparkrun.recipe label.
container="$(docker ps --filter "label=sparkrun.recipe=${recipe_path}" --format '{{.Names}}')"
container="${container%%$'\n'*}"
if [[ -z "${container}" ]]; then
  log "no serving container carries the staged recipe label"
  exit 1
fi
image_ref="$(docker inspect --format '{{.Config.Image}}' "${container}")"

if [[ -n "${SPARKRUN_BASE_URL:-}" ]]; then
  base_url="${SPARKRUN_BASE_URL%/v1}"
  base_url="${base_url%/}"
else
  base_url="http://${SPARKRUN_HEAD_IP:?SPARKRUN_HEAD_IP is required}:${SPARKRUN_PORT:?SPARKRUN_PORT is required}"
fi

# The engine writes its log inside the container. The post_commands hook runs
# on the factory head, so Docker is local to this script.
if docker exec "${container}" test -r /tmp/sparkrun_serve.log; then
  docker cp "${container}:/tmp/sparkrun_serve.log" "${output_dir}/serve.log"
else
  : > "${output_dir}/serve.log"
  log "serve log was not readable; footprint will be marked not provided"
fi

set +e
python3 "${MOD_DIR}/probe.py" \
  --base-url "${base_url}" \
  --model auto \
  --prompt "Describe this image in one sentence." \
  --max-tokens 512 \
  --serve-log "${output_dir}/serve.log" \
  --json "${output_dir}/vl.json" \
  --recipe-path "${recipe_path}" \
  --model-revision "${SPARKRUN_MODEL_REVISION:-}" \
  --container-name "${container}" \
  --task-id "${SPARKRUN_CLUSTER_ID:-}" \
  --image-ref "${image_ref}" \
  > "${output_dir}/probe.log" 2>&1
probe_rc=$?
set -e
cat "${output_dir}/probe.log"
printf 'probe_exit_code=%s\n' "${probe_rc}" >> "${output_dir}/probe.log"

if docker exec "${container}" test -r /tmp/sparkrun_serve.log; then
  docker cp "${container}:/tmp/sparkrun_serve.log" "${output_dir}/serve.log" || \
    log "could not refresh serve.log; retaining the pre-probe copy"
fi

# The operator's receipt location is also populated when that home is available
# on the control machine. The staged outputs copy is the factory-harvested copy.
benchmark_dir="${VL_BENCHMARK_DIR:-${HOME}/benchmarks/tp12-$(date +%Y%m%d)/zz-liquidai-lfm3-vl-2b-llamacpp}"
mkdir -p "${benchmark_dir}"
cp "${output_dir}/vl.json" "${benchmark_dir}/vl.json"
cp "${output_dir}/serve.log" "${benchmark_dir}/serve.log"
cp "${output_dir}/probe.log" "${benchmark_dir}/probe.log"

if [[ ! -s "${output_dir}/vl.json" ]]; then
  log "probe did not produce vl.json"
  exit 1
fi
# A failed measurement is evidence too: preserve its JSON and let verification
# judge it, rather than turning a healthy boot into an opaque launcher failure.
log "probe receipt written to ${output_dir} and ${benchmark_dir}"
