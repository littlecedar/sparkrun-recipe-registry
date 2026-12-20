#!/usr/bin/env bash
# engram-cache-leg.sh -- one fresh-boot c16 leg of the deterministic Engram row-cache profile.
#
# Run on the cluster head, from the checkout tools/run-arm.sh launches from. Boots the
# Flare weightless recipe on a free TP4 lease, skips run-arm's built-in ladder/suite so
# the Engram row cache sees only the fixed prompt list, lets the extra client own the
# measurement, and checks the receipt's own ok field because run-arm does not fold
# extra-client rc into its exit status.
#
# Usage: tools/engram-cache-leg.sh <tag> <cache-size> <host1,host2,...> <prompts-cache> [profile args...]
#   tag           receipt suffix (e.g. cache1g)
#   cache-size    embedding_table_cache_size value (0, 1GiB, 2GiB, ...)
#   hosts         comma-separated TP4 hosts (API rank first)
#   prompts-cache gzipped prompt list built by `engram-cache-profile.py prepare`
#
# Environment: ARM_RECEIPTS_ROOT, ARM_WINDOW (memory-guard dir), ENGRAM_MANIFEST,
# ENGRAM_RECIPE, ENGRAM_MODEL. Every leg fixes storage=disk, resident scales, one
# worker and max_num_seqs=16; only the cache size varies.
set -uo pipefail

if [ $# -lt 4 ]; then
  echo "usage: $0 <tag> <cache-size> <hosts> <prompts-cache> [profile args...]" >&2
  exit 2
fi
TAG=$1
CACHE=$2
HOSTS=$3
PROMPTS=$4
shift 4

REPO=$(cd "$(dirname "$0")/.." && pwd)
MANIFEST=${ENGRAM_MANIFEST:-$REPO/recipes/ds4/engram-cache-prompts-manifest.json}
RECIPE=${ENGRAM_RECIPE:-recipes/ds4/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml}
MODEL=${ENGRAM_MODEL:-deepseek-ai/DeepSeek-V4.1-Flash-1214}
export ARM_RECEIPTS_ROOT=${ARM_RECEIPTS_ROOT:-$HOME/benchmarks/flare-engram-cache-$(date +%Y%m%d)}
case "$ARM_RECEIPTS_ROOT" in /*) ;; *) ARM_RECEIPTS_ROOT="$REPO/$ARM_RECEIPTS_ROOT" ;; esac
export ARM_RECEIPTS_ROOT

export ARM_TAG="$TAG"
export ARM_SKIP_BUILTIN_BENCH=1
export TP4_FLOOR_KB=${TP4_FLOOR_KB:-10485760}
export TP4_SLEEP=${TP4_SLEEP:-1}
export ARM_READY_TIMEOUT=${ARM_READY_TIMEOUT:-3600}
export ARM_CONTAINER_APPEAR_TIMEOUT=${ARM_CONTAINER_APPEAR_TIMEOUT:-10800}
export ARM_EXTRA_TIMEOUT=${ARM_EXTRA_TIMEOUT:-7200}
export ARM_OPTS="-o embedding_table_storage=disk -o embedding_table_cache_size=$CACHE -o embedding_table_resident_scales=true -o embedding_table_workers=1 -o max_num_seqs=16 ${ENGRAM_EXTRA_OPTS:-}"

OUT_REL=engram-cache-profile.json
EXTRA="python3 -B \"$REPO/tools/engram-cache-profile.py\" run --base-url http://\$NODE:\$PORT --model \"$MODEL\" --manifest \"$MANIFEST\" --prompts-cache \"$PROMPTS\" --metrics-host \$NODE --out \"\$ARM_RECEIPT_DIR/$OUT_REL\" --leg \"$TAG\" --cache-size \"$CACHE\""
for arg in "$@"; do
  EXTRA="$EXTRA $(printf '%q' "$arg")"
done
export ARM_EXTRA_CLIENT="$EXTRA"

cd "$REPO" || exit 1
tools/run-arm.sh "$RECIPE" "$HOSTS"
rc=$?
NAME=$(basename "$RECIPE" .yaml)-$TAG
OUT="$ARM_RECEIPTS_ROOT/$NAME/$OUT_REL"
if [ ! -s "$OUT" ]; then
  echo "engram-cache-leg: missing result $OUT (run-arm rc=$rc)" >&2
  [ "$rc" -ne 0 ] && exit "$rc"
  exit 1
fi
python3 -B - "$OUT" "$rc" <<'PY'
import json, sys
path, rc = sys.argv[1], int(sys.argv[2])
try:
    result = json.load(open(path, encoding="utf-8"))
except Exception as exc:
    print(f"engram-cache-leg: unreadable {path}: {exc}", file=sys.stderr)
    sys.exit(1)
ok = bool(result.get("ok")) and result.get("error") is None
summary = result.get("summary") or {}
print(f"engram-cache-leg: ok={ok} leg={result.get('leg')} cache={result.get('cache_size')} "
      f"hit_rate={summary.get('hit_rate')} misses={summary.get('misses')} result={path}")
if result.get("error"):
    print(f"engram-cache-leg: error={result['error']}", file=sys.stderr)
if rc != 0:
    sys.exit(rc)
sys.exit(0 if ok else 1)
PY
