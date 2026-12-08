#!/usr/bin/env bash
# Thin entry point for probe.py. Listed in the picom pin's `mods:` so sparkrun
# copies it into the container, but the mod harness invocation (no args,
# WORKSPACE_DIR set) only detaches the probe on rank 0 and returns, because
# pre_exec runs before the serve exists. setsid puts the probe in its own
# session, so the hook/exec teardown cannot take it down. The probe then waits
# for dsfront. With arguments it is the operator wrapper and runs in the
# foreground.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
outdir="${PICOM_PROBE_OUTDIR:-/tmp/picom-image-prefix-probe}"

if [[ $# -eq 0 && -n "${WORKSPACE_DIR:-}" ]]; then
  # Only rank 0 runs dsfront, so only rank 0 has an API to probe. The recipe
  # env carries PICOM_NODE_RANK; the hook env carries SPARKRUN_NODE_RANK.
  rank="${PICOM_NODE_RANK:-${SPARKRUN_NODE_RANK:-1}}"
  if [[ "$rank" != "0" && "${SPARKRUN_IS_HEAD:-0}" != "1" ]]; then
    exit 0
  fi
  mkdir -p "$outdir"
  # Hooks run as root while the serve runs as the workload user (sparkrun's
  # auto_user passes --user $(id -u):$(id -g)); a 0644 log created here makes
  # the serve helper's `exec bash ... > /tmp/sparkrun_serve.log` fail before the
  # launcher starts, which sparkrun reports as "Serve process exited
  # immediately". Create the file writable for the serve.
  : >>/tmp/sparkrun_serve.log
  chmod 0666 /tmp/sparkrun_serve.log
  setsid nohup "${BASH_SOURCE[0]}" --run >>/tmp/sparkrun_serve.log 2>&1 </dev/null &
  echo "picom-image-prefix-probe: detached pid $! in a new session -> /tmp/sparkrun_serve.log" >>/tmp/sparkrun_serve.log
  exit 0
fi

if [[ "${1:-}" == "--run" ]]; then
  shift
  set +e
  python3 "${here}/probe.py" \
    --base-url "${PICOM_PROBE_URL:-http://127.0.0.1:8000}" \
    --outdir "$outdir" \
    --wait-for-ready "${PICOM_PROBE_WAIT_S:-10800}" \
    --max-tokens "${PICOM_PROBE_MAX_TOKENS:-32}"
  rc=$?
  echo "picom-image-prefix-probe: python exit $rc (128+N = killed by signal N)"
  echo "--- image-prefix-probe.json ---"
  if [[ -f "${outdir}/image-prefix-probe.json" ]]; then
    cat "${outdir}/image-prefix-probe.json"
  else
    echo "picom-image-prefix-probe: no receipt at ${outdir}/image-prefix-probe.json"
  fi
  exit "$rc"
fi

exec python3 "${here}/probe.py" "$@"
