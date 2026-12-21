#!/usr/bin/env bash
# engram-cache-leg.sh -- one fresh-boot c16 leg of the deterministic Engram row-cache profile.
#
# Run on the cluster head, from the checkout tools/run-arm.sh launches from. Boots the
# Flare weightless recipe on a free TP4 lease, skips run-arm's built-in ladder/suite so
# the Engram row cache sees only the fixed prompt list, lets the extra client run the
# two-pass fill/steady profile, arms the window memory guard (ARM_WINDOW), and checks
# the receipt's own ok field because run-arm does not fold extra-client rc into its exit.
#
# Usage: tools/engram-cache-leg.sh <tag> <cache-size> <host1,host2,...> <prompts-cache> [profile args...]
#   tag           receipt suffix (e.g. cache1g, cache12g)
#   cache-size    embedding_table_cache_size value (0, 1GiB, 2GiB, ... 12GiB safe grid;
#                 13GiB..16GiB ready-to-run with the documented emergency floor)
#   hosts         comma-separated TP4 hosts (API rank first)
#   prompts-cache gzipped prompt list built by `engram-cache-profile.py prepare`
#
# Environment: ARM_RECEIPTS_ROOT, ARM_WINDOW (memory-guard window dir, default
# flare-engram-cache), ENGRAM_MANIFEST, ENGRAM_RECIPE, ENGRAM_MODEL. Every leg fixes
# storage=disk, resident scales, one worker and max_num_seqs=16; only the cache size varies.
#
# Safety: the floor is the engine's real implicit host reserve, computed per rank from
# MemTotal: min(2 GiB, total/32) + total/20 + 64 MiB (~8.15 GiB on a 121.69 GiB GB10).
# Legs 0..13 GiB run with that production floor unchanged; the MemAvailable floor
# trigger and run-arm's earlyoom/cgroup OOM watchdog stay armed. Legs 14..16 GiB are
# capability points expected below the production floor: they warn, disable only the
# low-memory trigger (TP4_FLOOR_KB=0), pass --below-floor-expected, and record the
# nominal production floor per host beside the measured MemAvailable. Swap is recorded
# as a metric and the earlyoom/cgroup OOM check stays on.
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
export ARM_WINDOW=${ARM_WINDOW:-flare-engram-cache}
GUARD_DIR="$HOME/benchmarks/$ARM_WINDOW"
for f in mem-guard.sh mem-sampler.sh; do
  if [ ! -x "$GUARD_DIR/$f" ]; then
    echo "engram-cache-leg: missing memory guard script $GUARD_DIR/$f" >&2
    exit 2
  fi
done

rm -f "$GUARD_DIR"/mem-stop-trigger-* "$GUARD_DIR"/mem-series-*.csv
IFS=, read -ra RANKS <<< "$HOSTS"
for h in "${RANKS[@]}"; do
  ssh -o BatchMode=yes -o ConnectTimeout=5 "red@$h" \
    "mkdir -p '$GUARD_DIR' && rm -f '$GUARD_DIR/mem-stop-trigger-$h'" || {
      echo "engram-cache-leg: cannot prepare guard dir on $h" >&2
      exit 2
    }
  if ! ssh -o BatchMode=yes -o ConnectTimeout=5 "red@$h" \
      "test -x '$GUARD_DIR/mem-sampler.sh'"; then
    scp -q "$GUARD_DIR/mem-sampler.sh" "red@$h:$GUARD_DIR/mem-sampler.sh" || exit 2
    ssh -o BatchMode=yes -o ConnectTimeout=5 "red@$h" \
      "chmod +x '$GUARD_DIR/mem-sampler.sh'" || exit 2
  fi
done

FLOOR_PER_HOST=""
MIN_FLOOR_KB=""
for h in "${RANKS[@]}"; do
  total=$(ssh -o BatchMode=yes -o ConnectTimeout=5 "red@$h" \
    "awk '/^MemTotal:/{print \$2}' /proc/meminfo" | tr -d '[:space:]')
  case "$total" in
    ''|*[!0-9]*)
      echo "engram-cache-leg: cannot read MemTotal_kB from $h: ${total:-empty}" >&2
      exit 2
      ;;
  esac
  floor=$(awk -v t="$total" 'BEGIN{cap=2097152; r=(t/32<cap?t/32:cap)+t/20+65536; printf "%d\n", int(r)}')
  FLOOR_PER_HOST="${FLOOR_PER_HOST:+$FLOOR_PER_HOST,}$h:$floor"
  if [ -z "$MIN_FLOOR_KB" ] || [ "$floor" -lt "$MIN_FLOOR_KB" ]; then MIN_FLOOR_KB=$floor; fi
done

CACHE_NUM=${CACHE%%[!0-9.]*}
CACHE_GIB=${CACHE_NUM%%.*}
CACHE_GIB=${CACHE_GIB:-0}
EXTRA_FLAGS=()
if [ "$CACHE_GIB" -ge 14 ] 2>/dev/null; then
  export TP4_FLOOR_KB=0
  EXTRA_FLAGS+=(--below-floor-expected)
  echo "engram-cache-leg: WARNING cache=$CACHE is a below-floor capability leg; low-memory trigger disabled (TP4_FLOOR_KB=0), production floor per host: $FLOOR_PER_HOST; swap is recorded and earlyoom/cgroup OOM checks remain armed, recording --below-floor-expected" >&2
else
  export TP4_FLOOR_KB=$MIN_FLOOR_KB
  echo "engram-cache-leg: production floor TP4_FLOOR_KB=$TP4_FLOOR_KB per host: $FLOOR_PER_HOST" >&2
fi
export ARM_TAG="$TAG"
export ARM_SKIP_BUILTIN_BENCH=1
export TP4_SLEEP=${TP4_SLEEP:-1}
export ARM_READY_TIMEOUT=${ARM_READY_TIMEOUT:-3600}
export ARM_CONTAINER_APPEAR_TIMEOUT=${ARM_CONTAINER_APPEAR_TIMEOUT:-10800}
export ARM_EXTRA_TIMEOUT=${ARM_EXTRA_TIMEOUT:-7200}
export ARM_OPTS="-o embedding_table_storage=disk -o embedding_table_cache_size=$CACHE -o embedding_table_resident_scales=true -o embedding_table_workers=1 -o max_num_seqs=16 ${ENGRAM_EXTRA_OPTS:-}"

OUT_REL=engram-cache-profile.json
EXTRA="python3 -B \"$REPO/tools/engram-cache-profile.py\" run --base-url http://\$NODE:\$PORT --model \"$MODEL\" --manifest \"$MANIFEST\" --prompts-cache \"$PROMPTS\" --metrics-host \$NODE --out \"\$ARM_RECEIPT_DIR/$OUT_REL\" --leg \"$TAG\" --cache-size \"$CACHE\" --mem-series-dir \"$GUARD_DIR\" --mem-series-hosts \"$HOSTS\" --mem-series-remote-dir \"$GUARD_DIR\" --floor-per-host \"$FLOOR_PER_HOST\" --floor-kib \"$TP4_FLOOR_KB\" --engine-log \"\$ARM_RECEIPT_DIR/launch.log\""
for arg in "${EXTRA_FLAGS[@]}" "$@"; do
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
run_ok = bool(result.get("ok")) and result.get("error") is None
valid = result.get("valid") is True
ok = run_ok and valid
summary = result.get("summary") or {}
safety = result.get("safety") or {}
ratios = [f"pass{p['pass']}={p.get('lookups_per_prompt_token', 0):.2f}"
          for p in (result.get("validation") or {}).get("pass_lookup_ratios", [])]
print(f"engram-cache-leg: ok={ok} valid={result.get('valid')} leg={result.get('leg')} "
      f"cache={result.get('cache_size')} "
      f"hit_rate={summary.get('hit_rate')} misses={summary.get('misses')} "
      f"lookups_per_token=[{','.join(ratios)}] "
      f"floor_gib={safety.get('min_floor_gib')} "
      f"production_floor_gib={safety.get('min_production_floor_gib')} "
      f"min_mem_available_gib={safety.get('min_mem_available_gib')} "
      f"guard_triggered={safety.get('guard_triggered')} "
      f"below_floor_expected={safety.get('below_floor_expected')} result={path}")
if result.get("error"):
    print(f"engram-cache-leg: error={result['error']}", file=sys.stderr)
if rc != 0:
    sys.exit(rc)
sys.exit(0 if ok else 1)
PY
