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
# SELF-VERIFYING: a published directory is reused only when its `.complete`
# sentinel names both revisions and the byte size of the weight file it was
# written for. Anything else — a config-only leftover, a half-written snapshot,
# the snapshot's shard index posing as weights — is removed and rebuilt into a
# sibling temp directory that is published by one rename. The launch log carries
# the reuse/rebuild decision plus stat/findmnt lines, so a later ENOENT can be
# traced to the artefact this mod actually left on disk.
#
# FAIL-CLOSED: both snapshots must be staged with config AND weights. A missing
# one means the launch would start a differently-configured server, so it aborts
# instead.
#
# VOCAB CLAMP: vLLM 0.35.0rc1.dev597+ (nightly@sha256:2b0f027f...) asserts
# `draft_vocab_size <= vocab_size` in its probabilistic dflash path, and the
# prepared drafter is padded to the base's 201024-row table while the base
# declares unpadded_vocab_size 200058. clamp_drafter_vocab.py slices the
# prepared weights and config to 200058 before the directory is published; the
# `.complete` sentinel's prep_version 2 forces every node holding a
# prep_version-1 (201024-wide) directory to rebuild it.
set -euo pipefail

MOD_NAME="rightnow-drafter-prep"
MOD_DESCRIPTION="Prepare IncoAI DFlash2 for Inkling-2-Mini as RightNow Mini's engine does"
MOD_MAINTAINER="Little Cedar Group <sparkrun@littlecedar.net>"
PREP_VERSION=2

MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGDIR="${MOD_LOGDIR:-/cache/runtime/modlogs}"
mkdir -p "$LOGDIR"
LOG="$LOGDIR/${MOD_NAME}.log"
# The mount the prepared copy lives on; its owner is the uid:gid vLLM serves as.
CACHE_ROOT="${MOD_CACHEDIR:-/cache/runtime}"

# Keep stdout (the captured pre_exec log) and the mod log identical: an
# `exec >>"$LOG"` redirect hides every decision from remote-stage/launch.log.
log() {
    printf '%s [%s] %s\n' "$(date -u +%FT%TZ)" "$MOD_NAME" "${*}" | tee -a "$LOG"
}

# Hand a freshly written path to the runtime-cache owner. vllm/vllm-openai
# serves as 1000:1000, so a root-owned leftover makes the engine fail EACCES on
# every later boot; a non-root container skips instead of dying under set -e.
reown() {
    if [ "$(id -u)" != "0" ]; then
        log "reown: not root (uid $(id -u)); skipping chown of ${*}"
        return 0
    fi
    local owner
    owner="$(stat -c '%u:%g' "$CACHE_ROOT" 2>/dev/null || echo "$(id -u):$(id -g)")"
    log "resetting permissions to $owner on ${*}"
    chown -R "$owner" "${@}"
}

log "$MOD_NAME starting"

HUB="${MOD_HUB:-/cache/huggingface/hub}"
# The recipe's pin, not RightNow's fcd43a42: the two revisions share every blob
# except README.md, the pool carries c9d02830, and the boot receipt was taken
# on it. A launch that stages fcd43a42 can still set MOD_MODEL_REV.
MODEL_REV="${MOD_MODEL_REV:-c9d028302cd0f035fdf8e7e91f089a4ce94d2195}"
DRAFTER_REV="${MOD_DRAFTER_REV:-4f9088ea66c21f2b99ed657d1941c306b03e84d2}"
MODEL="$HUB/models--thinkingmachines--Inkling-2-Mini/snapshots/$MODEL_REV"
DRAFTER="$HUB/models--incoai--Inkling-2-Mini-DFlash2/snapshots/$DRAFTER_REV"
OUT="${MOD_PREPARED:-/cache/runtime/rightnow-mini/drafter-$DRAFTER_REV}"

# Which filesystem the prepared copy is really written to, and what is already
# there. Without these lines a missing model.safetensors is indistinguishable
# from a mount mismatch between the hook and the server container.
if [ -e "$CACHE_ROOT" ]; then
    log "cache root: $(stat -c '%d %i %s %u:%g' "$CACHE_ROOT")"
    if command -v findmnt >/dev/null 2>&1; then
        while IFS= read -r line; do
            log "findmnt: $line"
        done < <(findmnt -T "$CACHE_ROOT" -o TARGET,SOURCE,FSTYPE || true)
    else
        log "findmnt not installed; mount source not recorded"
    fi
else
    log "cache root missing: $CACHE_ROOT"
fi
if [ -d "$OUT" ]; then
    log "existing OUT: $OUT"
    while IFS= read -r line; do
        log "  $line"
    done < <(ls -l "$OUT")
fi

for d in "$MODEL" "$DRAFTER"; do
    [ -f "$d/config.json" ] || { log "FATAL: snapshot not staged: $d (no config.json)"; exit 1; }
    weights=()
    shopt -s nullglob
    weights=( "$d"/*.safetensors )
    shopt -u nullglob
    [ "${#weights[@]}" -gt 0 ] || { log "FATAL: snapshot not staged: $d (no *.safetensors)"; exit 1; }
done

# Prints one line saying why the sentinel is trustworthy or not; exit status is
# the decision. Both revisions and the exact byte size must match.
sentinel_verdict() {
    python3 - "$OUT" "$DRAFTER_REV" "$MODEL_REV" "$PREP_VERSION" <<'PY'
import json, os, sys

out, drafter_rev, model_rev, prep_version = sys.argv[1:5]
try:
    with open(os.path.join(out, ".complete"), encoding="utf-8") as fh:
        meta = json.load(fh)
    size = os.stat(os.path.join(out, "model.safetensors")).st_size
except (OSError, ValueError) as exc:
    print(f"sentinel unreadable: {exc}")
    sys.exit(1)
if meta.get("prep_version") != int(prep_version):
    print(f"sentinel prep_version {meta.get('prep_version')!r} != {prep_version}")
    sys.exit(1)
if meta.get("drafter_revision") != drafter_rev:
    print(f"sentinel drafter_revision {meta.get('drafter_revision')!r} != {drafter_rev!r}")
    sys.exit(1)
if meta.get("model_revision") != model_rev:
    print(f"sentinel model_revision {meta.get('model_revision')!r} != {model_rev!r}")
    sys.exit(1)
if meta.get("bytes") != size:
    print(f"sentinel bytes {meta.get('bytes')!r} != model.safetensors {size} B")
    sys.exit(1)
print(f"sentinel ok -> reusing {size} B")
PY
}

if [ -d "$OUT" ]; then
    reason="no .complete sentinel"
    if [ -f "$OUT/.complete" ]; then
        if verdict="$(sentinel_verdict)"; then
            log "$verdict ($(stat -c '%d %i %s %u:%g' "$OUT/model.safetensors"))"
            reown "$OUT"
            log "$MOD_NAME done: $OUT (reused)"
            exit 0
        fi
        reason="$verdict"
    fi
    log "no valid .complete -> rebuilding: $reason"
    rm -rf "$OUT"
else
    log "no .complete -> rebuilding: $OUT absent"
fi

TMP="$OUT.tmp.$$"
OLD="$OUT.old.$$"
trap 'rm -rf "$TMP" "$OLD"' EXIT

log "building prepared drafter into $TMP"
python3 "$MOD_DIR/build_drafter.py" "$MODEL" "$DRAFTER" "$TMP"

# Post-build clamp: the nightly's probabilistic dflash path refuses a drafter
# whose vocab is wider than the base's unpadded width. A no-op for a base that
# declares none.
python3 "$MOD_DIR/clamp_drafter_vocab.py" "$MODEL" "$TMP"

# build_drafter.py copies every non-.safetensors file from the drafter snapshot,
# which includes its shard index. vLLM resolves that index over the single weight
# file this mod generates, so a published directory must not carry one.
rm -f "$TMP"/model*.safetensors.index.json

weights=()
shopt -s nullglob
weights=( "$TMP"/*.safetensors )
shopt -u nullglob
if [ "${#weights[@]}" -ne 1 ] || [ "${weights[0]}" != "$TMP/model.safetensors" ]; then
    log "FATAL: build produced ${#weights[@]} *.safetensors (${weights[*]:-none}); expected model.safetensors"
    exit 1
fi

python3 - "$TMP" <<'PY'
import json, os, struct, sys

out = sys.argv[1]
with open(os.path.join(out, "config.json"), encoding="utf-8") as fh:
    config = json.load(fh)
if not isinstance(config, dict) or not config:
    sys.exit("config.json is not a non-empty object")
weight = os.path.join(out, "model.safetensors")
size = os.stat(weight).st_size
if size <= 8:
    sys.exit(f"model.safetensors is empty ({size} B)")
with open(weight, "rb") as fh:
    header_len = struct.unpack("<Q", fh.read(8))[0]
    if header_len <= 0 or 8 + header_len > size:
        sys.exit(f"model.safetensors header length {header_len} exceeds {size} B")
    header = json.loads(fh.read(header_len))
tensors = {k: v for k, v in header.items() if k != "__metadata__"}
if not tensors:
    sys.exit("model.safetensors declares no tensors")
end = max(v["data_offsets"][1] for v in tensors.values())
if 8 + header_len + end != size:
    sys.exit(f"model.safetensors truncated: header accounts for {8 + header_len + end} B, file is {size} B")
try:
    from safetensors import safe_open
    import torch  # noqa: F401  # safe_open(framework="pt") needs the torch backend
except ImportError:
    print(f"safetensors not importable here; header verified by byte offsets ({len(tensors)} tensors)")
else:
    with safe_open(weight, framework="pt") as handle:
        print(f"safe_open ok: {len(handle.keys())} tensors")
PY

# The sentinel is written LAST and only after the checks above, so its presence
# means the sibling weight file was complete when the directory was published.
python3 - "$TMP" "$DRAFTER_REV" "$MODEL_REV" "$PREP_VERSION" <<'PY'
import json, os, sys, time

tmp, drafter_rev, model_rev, prep_version = sys.argv[1:5]
target = None
try:
    with open(os.path.join(tmp, ".vocab_clamp.json"), encoding="utf-8") as fh:
        target = json.load(fh).get("target_vocab")
except (OSError, ValueError):
    target = None
meta = {
    "prep_version": int(prep_version),
    "drafter_revision": drafter_rev,
    "model_revision": model_rev,
    "bytes": os.stat(os.path.join(tmp, "model.safetensors")).st_size,
    "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
}
if target is not None:
    meta["target_vocab"] = int(target)
with open(os.path.join(tmp, ".complete"), "w", encoding="utf-8") as fh:
    json.dump(meta, fh, indent=1, sort_keys=True)
    fh.write("\n")
    fh.flush()
    os.fsync(fh.fileno())
PY

# One rename publishes the whole directory; a half-written TMP is never visible
# at $OUT, which is the path vLLM opens. The clamp sidecar is bookkeeping for
# the sentinel above, not an artefact vLLM reads.
rm -f "$TMP/.vocab_clamp.json"
rm -rf "$OLD"
if [ -e "$OUT" ]; then
    mv "$OUT" "$OLD"
fi
mv "$TMP" "$OUT"
rm -rf "$OLD"

reown "$OUT"
reown "$LOGDIR"
log "published: $(stat -c '%d %i %s %u:%g' "$OUT/model.safetensors")"
log "$MOD_NAME done: $OUT ($(stat -c %s "$OUT/model.safetensors") B)"
