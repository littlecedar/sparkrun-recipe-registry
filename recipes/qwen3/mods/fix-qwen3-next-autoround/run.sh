#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Give the Qwen3-Next MoE router the AutoRound checkpoint's quantization config.
#
# Vendored from eugr/spark-vllm-docker `de7978a` (2026-09-23),
# `mods/fix-qwen3-next-autoround/`, which upstream deleted in `6dfd7a9`
# (2026-11-22) along with its recipe. The surviving `fix-qwen3-coder-next` mod
# patches a different symbol (fused-MoE slowness), not this one.
#
# Why: Intel/Qwen3-Coder-Next-int4-AutoRound ships quantized MoE router
# parameters (`layers.0.mlp.gate.qweight`, `qzeros`, `scales`). Upstream PR
# #35156 forced the router unquantized, and PR #58234's GateLinear still
# defaults to an unquantized gate, so the checkpoint's router parameters have
# no home. The patch passes `quant_config` into the `self.gate` constructor
# inside `Qwen3NextSparseMoeBlock.__init__` and touches nothing else.
#
# FAIL-CLOSED: patch_qwen3_next.py exits non-zero (tearing the launch down) on
# any source layout it does not recognise exactly once, instead of booting
# unpatched or half-patched.

MOD_NAME="fix-qwen3-next-autoround"
MOD_DESCRIPTION="Pass the AutoRound checkpoint's quant_config to the Qwen3-Next MoE router gate"
MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/${MOD_NAME}.log"
exec >>"$LOG" 2>&1
echo "[$(date -u +%FT%TZ)] ${MOD_NAME} starting: ${MOD_DESCRIPTION}"

# Locate the active interpreter's package without importing vLLM or starting CUDA.
# The override also permits offline fixture tests.
if [[ -z "${VLLM_PACKAGE_ROOT:-}" ]]; then
    VLLM_PACKAGE_ROOT=$(python3 - <<'PY'
import importlib.util

spec = importlib.util.find_spec("vllm")
if spec is None or not spec.submodule_search_locations:
    raise SystemExit("vLLM package is not installed for the active Python interpreter")
print(next(iter(spec.submodule_search_locations)))
PY
    )
fi

python3 -B "$MOD_DIR/patch_qwen3_next.py" \
    "$VLLM_PACKAGE_ROOT/model_executor/models/qwen3_next.py" || {
  echo "FATAL: cannot enable the quantized router gate; refusing to launch unpatched."
  exit 1
}
echo "[$(date -u +%FT%TZ)] ${MOD_NAME} done"
