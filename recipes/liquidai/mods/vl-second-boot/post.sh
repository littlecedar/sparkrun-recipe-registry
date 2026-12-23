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

# post_commands runs on the control machine, while the serving container runs
# on the selected node. Docker is therefore local to the node, not to this
# shell. SPARKRUN_HEAD_HOST is the node running rank 0; the factory labels its
# container with the exact staged recipe path used in SPARKRUN_RECIPE_NAME.
head_host="${SPARKRUN_HEAD_HOST:?SPARKRUN_HEAD_HOST is required}"
ssh_opts=(-o BatchMode=yes -o ConnectTimeout=10 -o LogLevel=ERROR)

remote_docker() {
  local remote_cmd
  # Quote each argument for the remote shell instead of interpolating a
  # hand-built docker command line.
  printf -v remote_cmd '%q ' docker "$@"
  ssh "${ssh_opts[@]}" -n "${head_host}" "${remote_cmd}"
}

if ! container="$(remote_docker ps --filter "label=sparkrun.recipe=${recipe_path}" --format '{{.Names}}')"; then
  log "could not query serving containers on ${head_host}"
  exit 1
fi
container="${container%%$'\n'*}"
if [[ -z "${container}" ]]; then
  log "no serving container carries the staged recipe label on ${head_host}"
  exit 1
fi
image_ref="$(remote_docker inspect --format '{{.Config.Image}}' "${container}")"

if [[ -n "${SPARKRUN_BASE_URL:-}" ]]; then
  base_url="${SPARKRUN_BASE_URL%/v1}"
  base_url="${base_url%/}"
else
  base_url="http://${SPARKRUN_HEAD_IP:?SPARKRUN_HEAD_IP is required}:${SPARKRUN_PORT:?SPARKRUN_PORT is required}"
fi

# The engine writes its log inside the container on the serving node. Copy it
# through SSH so the receipt contains the log even though this hook is not on
# that node.
if remote_docker exec "${container}" test -r /tmp/sparkrun_serve.log; then
  remote_docker exec "${container}" cat /tmp/sparkrun_serve.log > "${output_dir}/serve.log"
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

if remote_docker exec "${container}" test -r /tmp/sparkrun_serve.log; then
  remote_docker exec "${container}" cat /tmp/sparkrun_serve.log > "${output_dir}/serve.log" || \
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
