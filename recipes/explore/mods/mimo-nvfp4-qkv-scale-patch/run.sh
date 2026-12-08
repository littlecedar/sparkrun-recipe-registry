#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Route per-partition NVFP4 QKV scales to their own slots in vLLM's fused
# QKV weight loader.
#
# THE BLOCKER (observed 2026-12-08, performance_assessment of
# item-5fccc968600a): nvidia/MiMo-V2.6-Flash-RL-NVFP4 keeps ONE qkv_proj
# per-tensor scale per logical partition, so the checkpoint ships [3]-shaped
# `qkv_proj.input_scale` / `qkv_proj.weight_scale_2` tensors. vLLM
# 0.35.0rc1.dev499+gf07ca0633's `QKVParallelLinear.weight_loader_v2`
# (`vllm/model_executor/layers/linear.py`), on the fused-shard path, treats
# every PerTensorScaleParameter as a single whole-matrix scale and passes the
# COMPLETE loaded tensor into each of the three slots:
#
#     for idx in range(param.data.shape[0]):
#         param.load_qkv_weight(loaded_weight=loaded_weight, shard_id=idx)
#
# `PerTensorScaleParameter._load_into_shard_id` (`vllm/model_executor/
# parameter.py:280`) then asserts `loaded_weight.shape[0] == 1`; a [3] scale
# trips it and both ranks die during weight load, so the endpoint never boots
# (boot_verdict dead, throughput/quality payloads empty). Quantization itself
# resolved correctly, so no YAML knob can change this path.
#
# THE FIX: when the loaded scale's first dimension equals the parameter's
# number of logical partitions (and there is more than one), pass the
# per-partition element to its slot; a scalar or single-element scale keeps
# the original broadcast. Nothing else in `weight_loader_v2` changes.
#
# FAIL-CLOSED: the anchor must appear exactly once and the marker exactly
# nowhere before anything is written; a moved, duplicated or partially
# patched block aborts the launch (non-zero exit tears the pre-exec down).
# The replacement is compiled in-process before the atomic rename, and a
# second run is a no-op. `python3 -B` everywhere: no __pycache__ is left
# behind for the uid-1000 serve user.

set -euo pipefail

MOD_NAME="mimo-nvfp4-qkv-scale-patch"
MOD_DESCRIPTION="Route fused per-partition NVFP4 QKV scales to their q/k/v slots"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
PYTHON="${PYTHON:-python3}"

if mkdir -p "${LOGDIR}" 2>/dev/null; then
  exec >>"${LOGDIR}/${MOD_NAME}.log" 2>&1
fi

echo "[$(date -u +%FT%TZ)] ${MOD_NAME} starting: ${MOD_DESCRIPTION}"
echo "[$(date -u +%FT%TZ)] ${MOD_NAME} maintainer: ${MOD_MAINTAINER}"

# `import vllm` here would run the engine's import graph as root before the
# serve starts; sysconfig is inert and needs no bytecode (-B).
SITE="$("${PYTHON}" -B -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')" \
  || { echo "FATAL: cannot read sysconfig purelib with ${PYTHON}"; exit 1; }
# VLLM_PACKAGE_ROOT is a test hook (fake tree); unset in a real launch.
V="${VLLM_PACKAGE_ROOT:-${SITE}/vllm}"
TARGET="${V}/model_executor/layers/linear.py"

[ -f "${TARGET}" ] \
  || { echo "FATAL: ${TARGET} not found — wrong image or vLLM not installed?"; exit 1; }
echo "[$(date -u +%FT%TZ)] ${MOD_NAME} target=${TARGET}"

"${PYTHON}" -B - "${TARGET}" <<'PYEOF'
import os
import stat
import sys

PATH = sys.argv[1]

MARKER = "# sparkrun: mimo-nvfp4-qkv-scale-patch (per-partition scales)"

NEEDLE = '''            if isinstance(param, PerTensorScaleParameter):
                # When weights are already fused on disk (e.g. Phi-3's
                # qkv_proj), there is only a single scale for the entire
                # fused matrix. Fill all slots (q, k, v) with this scale
                # to ensure that any subsequent reduction (like .max())
                # works correctly while preserving the parameter shape.
                for idx in range(param.data.shape[0]):
                    param.load_qkv_weight(loaded_weight=loaded_weight, shard_id=idx)
                return
'''

REPLACEMENT = '''            if isinstance(param, PerTensorScaleParameter):
                # sparkrun: mimo-nvfp4-qkv-scale-patch (per-partition scales)
                # Fused-on-disk checkpoints may carry one scale per logical
                # partition (q/k/v). Route each scale to its slot; only a
                # scalar or single-element scale is broadcast.
                per_partition = (
                    loaded_weight.dim() > 0
                    and loaded_weight.shape[0] == param.data.shape[0]
                    and param.data.shape[0] > 1
                )
                for idx in range(param.data.shape[0]):
                    slot_weight = loaded_weight[idx] if per_partition else loaded_weight
                    param.load_qkv_weight(loaded_weight=slot_weight, shard_id=idx)
                return
'''

with open(PATH, "r", encoding="utf-8") as fh:
    text = fh.read()

needles = text.count(NEEDLE)
markers = text.count(MARKER)

if markers == 1 and needles == 0:
    print("already patched; nothing to do")
    sys.exit(0)
if markers != 0:
    print(
        f"FATAL: marker present {markers} time(s) with the unpatched anchor "
        f"present {needles} time(s) — partial or duplicated patch; aborting "
        "(fail-closed)."
    )
    sys.exit(1)
if needles == 0:
    print(
        f"FATAL: anchor not found in {PATH} — image re-pinned or upstream "
        "changed this loader; aborting (fail-closed)."
    )
    sys.exit(1)
if needles > 1:
    print(
        f"FATAL: anchor found {needles} times in {PATH} — expected exactly "
        "one; aborting (fail-closed)."
    )
    sys.exit(1)

patched = text.replace(NEEDLE, REPLACEMENT, 1)
if patched.count(MARKER) != 1 or patched.count(NEEDLE) != 0:
    print("FATAL: replacement left an unexpected file state; aborting.")
    sys.exit(1)
# Compile before a single byte is written: a bad edit can never reach /usr.
compile(patched, PATH, "exec")

tmp = f"{PATH}.{os.getpid()}.mimo-nvfp4-qkv-scale-patch.tmp"
src = os.stat(PATH)
with open(tmp, "w", encoding="utf-8") as fh:
    fh.write(patched)
os.chmod(tmp, stat.S_IMODE(src.st_mode))
# Keep the original owner: the image tree is usually root, but the serve user
# (uid 1000 in vllm/vllm-openai) must still be able to read the patched file.
try:
    os.chown(tmp, src.st_uid, src.st_gid)
except PermissionError:
    pass
os.replace(tmp, PATH)

with open(PATH, "r", encoding="utf-8") as fh:
    written = fh.read()
if written != patched or NEEDLE in written or written.count(MARKER) != 1:
    print("FATAL: post-write verification failed; aborting.")
    sys.exit(1)
compile(written, PATH, "exec")
print(f"patched 1 occurrence(s) in {PATH}; file compiles")
PYEOF

echo "[$(date -u +%FT%TZ)] ${MOD_NAME} done"
