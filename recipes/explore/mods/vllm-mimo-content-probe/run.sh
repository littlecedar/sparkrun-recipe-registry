#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Detach the raw content probe on the head node from a pre_exec hook.
#
# Why detached: pre_exec runs before the serve exists, so the probe has to
# outlive the hook and wait for /v1/models. `setsid` puts it in its own
# session so the hook/exec teardown cannot take it down, and every line it
# prints is appended to /tmp/sparkrun_serve.log, which the support boot
# harvest reads. Rank 0 is the only node with an API endpoint.
#
# Whether the serve returns real text or loops one token is decided by
# probe.py's verdict (see README.md); the hook itself always succeeds, because
# a failing probe is evidence and must not tear the launch down. With
# arguments the script is the operator wrapper and runs in the foreground.

set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOD_NAME="vllm-mimo-content-probe"
outdir="${MIMO_PROBE_OUTDIR:-/tmp/vllm-mimo-content-probe}"

if [[ $# -eq 0 && -n "${WORKSPACE_DIR:-}" ]]; then
  # The hook env carries SPARKRUN_NODE_RANK and SPARKRUN_IS_HEAD.
  rank="${SPARKRUN_NODE_RANK:-1}"
  if [[ "$rank" != "0" && "${SPARKRUN_IS_HEAD:-0}" != "1" ]]; then
    exit 0
  fi
  mkdir -p "$outdir"
  # Hooks run as root while the serve runs as the workload user; a 0644 log
  # makes the serve helper's redirection fail before the launcher starts.
  : >>/tmp/sparkrun_serve.log
  chmod 0666 /tmp/sparkrun_serve.log
  setsid nohup "${BASH_SOURCE[0]}" --run >>/tmp/sparkrun_serve.log 2>&1 </dev/null &
  echo "${MOD_NAME}: detached pid $! in a new session -> /tmp/sparkrun_serve.log" \
    >>/tmp/sparkrun_serve.log
  exit 0
fi

if [[ "${1:-}" == "--run" ]]; then
  shift
  set +e
  python3 "${here}/probe.py" \
    --base-url "${MIMO_PROBE_URL:-http://127.0.0.1:8000}" \
    --outdir "$outdir" \
    --wait-for-ready "${MIMO_PROBE_WAIT_S:-3600}" \
    --request-timeout "${MIMO_PROBE_REQUEST_TIMEOUT_S:-600}"
  rc=$?
  echo "${MOD_NAME}: python exit ${rc} (128+N = killed by signal N)"
  if [[ -f "${outdir}/receipt.json" ]]; then
    echo "--- ${MOD_NAME} receipt.json ---"
    cat "${outdir}/receipt.json"
  else
    echo "${MOD_NAME}: no receipt at ${outdir}/receipt.json"
  fi
  exit "$rc"
fi

exec python3 "${here}/probe.py" "$@"
