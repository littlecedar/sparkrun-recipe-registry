#!/bin/bash
# SPDX-FileCopyrightText: 2026 Little Cedar Group <sparkrun@littlecedar.net>
#
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Prepare incoai/Inkling-2-Mini-DFlash2 the way RightNow Mini's engine does,
# before vLLM starts.
#
# Why: the published drafter proposes few accepted tokens on a stock vLLM. The
# upstream script (vendored here, provenance in build_drafter.py) writes the
# base model's normalized embedding table into the drafter weights, points the
# engine at the drafter's own layer list, and switches off the logit cap the
# drafter was trained with after correction — RightNow measures 729.6 t/s with
# the preparation against 650.3 t/s without it. Nothing is trained.
#
# Where: /cache/runtime is the persistent runtime-cache mount, so the ~1.9 GB
# prepared copy is built once per node and reused; the key carries the drafter
# revision, so a re-pin rebuilds instead of reusing a stale preparation.
#
# FAIL-CLOSED: both snapshots must be staged. A missing one means the launch
# would start a differently-configured server, so it aborts instead.
set -euo pipefail

MOD_NAME="rightnow-drafter-prep"
MOD_DESCRIPTION="Prepare IncoAI DFlash2 for Inkling-2-Mini as RightNow Mini's engine does"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"

MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/${MOD_NAME}.log"
exec >>"$LOG" 2>&1
echo "[$(date -u +%FT%TZ)] $MOD_NAME starting"

HUB="${MOD_HUB:-/cache/huggingface/hub}"
# The recipe's pin, not RightNow's fcd43a42: the two revisions share every blob
# except README.md, the pool carries c9d02830, and the boot receipt was taken
# on it. A launch that stages fcd43a42 can still set MOD_MODEL_REV.
MODEL_REV="${MOD_MODEL_REV:-c9d028302cd0f035fdf8e7e91f089a4ce94d2195}"
DRAFTER_REV="${MOD_DRAFTER_REV:-4f9088ea66c21f2b99ed657d1941c306b03e84d2}"
MODEL="$HUB/models--thinkingmachines--Inkling-2-Mini/snapshots/$MODEL_REV"
DRAFTER="$HUB/models--incoai--Inkling-2-Mini-DFlash2/snapshots/$DRAFTER_REV"
OUT="${MOD_PREPARED:-/cache/runtime/rightnow-mini/drafter-$DRAFTER_REV}"

for d in "$MODEL" "$DRAFTER"; do
    [ -f "$d/config.json" ] || { echo "FATAL: snapshot not staged: $d"; exit 1; }
done

if [ -s "$OUT/model.safetensors" ]; then
    echo "prepared drafter already present: $OUT ($(stat -c %s "$OUT/model.safetensors") B)"
    exit 0
fi

python3 "$MOD_DIR/build_drafter.py" "$MODEL" "$DRAFTER" "$OUT"
echo "[$(date -u +%FT%TZ)] $MOD_NAME done: $OUT"
