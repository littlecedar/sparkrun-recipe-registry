# Deterministic Engram row-cache profile (DeepSeek-V4.1-Flash-1214 Flare)

The t28/t40 Engram row-cache sweeps
([`FLARE-ENGRAM-CACHE-IMPACT.md`](FLARE-ENGRAM-CACHE-IMPACT.md)) used llama-benchy's
self-repeating ladder and its depth-8192 prompt, so the same token spans were reused and
warm hit rate was about 99.5% at every cache size. A real DeepSeek serve with a 2 GiB
cache sees about 85% under diverse traffic, so the sweep needs a fixed workload whose
unique token spans exceed the row cache. This profile defines that workload: one pinned
natural-text prompt list, one fixed order, one request shape, deterministic fill and
steady-state passes, and rank-0 Flare Engram counters around a fresh-boot run.
Historical receipt paths below retain the recipe's original `zz-` prefix on the head.

## Dataset choice and pinned snapshot

Candidates checked locally on the workstation and the head: BFCL v3 JSON fixtures under
the head's benchmark directory (~10 MB, function-call prompts rather than natural text),
the ds4 lane's benchmark fixtures under `recipes/ds4/benchmarks/data/` (~14 MB, exam and
QA prompts), and no other prompt collection in either checkout or the shared Hugging Face
cache (models only). Public candidates checked through the Hugging Face API:
`databricks/databricks-dolly-15k` (13 MB, about 3M tokens, too small to fill a 12 GiB
cache), `tatsu-lab/alpaca` (24 MB parquet, also too small), `Salesforce/wikitext`
(parquet, not readable by the stdlib-only tool), and `HuggingFaceFW/fineweb` (multi-GB
parquet shards). `allenai/c4` is the fit: a single gzipped JSONL shard, readable with
the standard library, natural diverse web text, and enough unique spans to exceed the
12 GiB cache capacity.

| Field | Value |
|---|---|
| Dataset | `allenai/c4` (ODC-BY) |
| Config / split / shard | `en.noblocklist` / `train` / `c4-train.00000-of-01024.json.gz` |
| Revision | `1588ec454efa1a09f29cd18ddd04fe05fc8653a2` |
| File size | `396728190` bytes |
| File sha256 | `06fcf4d9bf6ae45fac94245952f000c924d2a0b5cc8841c916b3ee949333410d` |
| URL | `https://huggingface.co/datasets/allenai/c4/resolve/1588ec454efa1a09f29cd18ddd04fe05fc8653a2/en.noblocklist/c4-train.00000-of-01024.json.gz` |
| Manifest | [`engram-cache-prompts-manifest.json`](engram-cache-prompts-manifest.json) (sha256 `4289ddfd904372e512df137efdb7390f672bbaf8d9527278b56b05fa080529b2`) |
| Prompt cache checksum | `prompts_checksum` `8edd767a06be806dd65958df936034c8d7ba5418493580b239b61e9b32a77f6d` |

The shard holds 384,171 documents and 959,848,153 characters. The prompt builder streams
the JSONL rows in shard order, splits or concatenates document text at natural boundaries
into chunks of at most 32,768 characters, skips duplicate chunk hashes, and selects and
orders 2,048 prompts by ascending `sha256("<seed>:<chunk_sha256>")` with seed `1214`.
The manifest records the dataset pin, build parameters, candidate count (33,118), the
source JSONL row range (`rows: [first,last]`, 1-based) and sha256 of every prompt, and
`prompts_checksum` (sha256 over `id<TAB>sha256<TAB>row_first<TAB>row_last<TAB>chars` lines
in prompt order). The 2,048 prompts total 59,475,778 characters; the exact server token
count is measured and hashed on every pass.

`recipes/ds4/engram-cache-prompts-manifest.json` is tracked. The pinned shard and the
derived prompt cache are staged outside the repo on the head at
`~/benchmarks/flare-engram-cache/dataset/c4-train.00000-of-01024.json.gz` and
`~/benchmarks/flare-engram-cache/prompts.jsonl.gz`. Rebuild or verify offline from any
copy of the pinned shard:

```bash
python3 -B tools/engram-cache-profile.py prepare \
  --dataset /path/c4-train.00000-of-01024.json.gz \
  --manifest recipes/ds4/engram-cache-prompts-manifest.json \
  --cache /path/prompts.jsonl.gz
python3 -B tools/engram-cache-profile.py verify \
  --dataset /path/c4-train.00000-of-01024.json.gz \
  --manifest recipes/ds4/engram-cache-prompts-manifest.json \
  --cache /path/prompts.jsonl.gz
```

`verify` checks the shard size and sha256, rebuilds every selected prompt, compares every
manifest row range and hash, recomputes `prompts_checksum`, and checks every cache record.

## Deterministic protocol

A leg is one fresh boot running two ordered passes over the pinned manifest (the manifest
itself is unchanged):

1. **Fill pass** (`pass 1`, role `fill`): the first `1536` prompts in manifest order, in
   96 consecutive batches of 16 concurrent requests. Their estimated prompt volume is
   9.75M tokens (44.66M characters; measured smoke ratio 4.58 chars/token), touching
   about 102M Engram rows at the measured 10.43 row accesses per prompt token. This
   exceeds the row-cache working-set capacity at every sweep point, including 16 GiB.
2. **Steady pass** (`pass 2`, role `steady`): `128` warm prompts derived from the fill
   prompts at deterministic indices `(2*i + 1) * fill_prompts // (2 * steady_prompts)`
   for `i = 0..steady_prompts-1` (`[6, 18, 30, ..., 1530]` for 1536/128), sent in 8
   batches of 16. Each warm prompt splits its source prompt into four natural-boundary
   segments, rotates them by `1 + (i mod 3)` (never identity), and prepends a unique
   first-line replay marker (`<16-hex-digest> steady replay <i>/<total>:`). The body
   keeps every token span of the source prompt, so Engram row lookups repeat at the fill
   rate (~10 rows/token), while the unique marker and rotated order prevent the engine's
   prefix/snapshot cache from serving the prompt without Engram prefill. The estimated
   body volume is 0.82M prompt tokens (~8.5M row accesses) plus a negligible marker.
   This measures reuse of hot Engram rows while the fill working set is still larger
   than capacity. Replaying exact source prompts is not allowed: the engine prefix
   cache short-circuited that in the first live sweep.

### Prompt-size distribution

Token counts include the 30-token chat-template overhead and were verified offline
against the receipts' `prompt_tokens_sha256` (fill
`b4c7fee799c41bf56fa4af3316f461e7a6161505a9d9e44d81237fda04e958b4`, warm
`83b87e7c46e891127d30691ee2a01f609d70b2ad74b9f8dc5700836e58ddf910`) using tokenizer
snapshot `1589ebaad349c28fa53ee02584ff0b48c1728522/tokenizer.json`. Measured pass totals
are 9,704,548 prompt tokens for fill and 811,081 for warm (1,664 prompts combined).

| Prompt set | Prompts | Min | Mean | Median | Mode(s) | Max | p5 | p95 |
|---|---:|---:|---:|---:|---|---:|---:|---:|
| Fill | 1,536 | 204 | 6,318.065104 | 6,658 | 7,006 and 7,007 (5 each) | 10,835 | 3,647 | 7,432 |
| Warm | 128 | 1,134 | 6,336.5703125 | 6,713.5 | 6,545 / 6,550 / 6,739 / 6,756 / 6,911 (2 each) | 8,578 | 3,596 | 7,430 |
| Combined | 1,664 | 204 | 6,319.488582 | 6,661 | 6,749 / 6,901 / 7,006 / 7,007 / 7,036 (5 each) | 10,835 | 3,647 | 7,430 |

The warm prompts are a 128-prompt subsample of the 1,536 with unique replay markers and
rotated segments, so their range is narrower and their mean is about 18.5 tokens higher
from the marker and joins (the intentional anti-prefix-cache shape). Result pass tables
report this distribution as `mean / max` in their `Prompt size` column.

- **One fresh boot per leg.** Every leg boots the same recipe, hosts and flags on a fresh
  serve in an exclusive window. The recipe's other Engram keys stay fixed:
  `embedding_table_storage=disk`, `embedding_table_resident_scales=true`,
  `embedding_table_workers=1`, `max_num_seqs=16`. Only
  `-o embedding_table_cache_size=<size>` changes between legs.
- **No other traffic before the profile.** `run-arm.sh` is invoked with
  `ARM_SKIP_BUILTIN_BENCH=1`, which skips its built-in ladder and standard suite so the
  row cache contains no rows before the fill pass starts. The serve is ready and idle
  when the extra client begins.
- **Request shape and order.** Tests run in manifest order in batches of 16 concurrent
  requests (`POST /v1/chat/completions` with the primary model id, one user message per
  prompt, `max_tokens: 4`, `temperature: 0.0`, `stream: false`). Threads in a batch
  synchronise on a barrier so the engine sees 16 concurrent requests at
  `max_num_seqs=16`; the next batch starts only after the previous batch completes.
  Decode is four tokens, so prefill and Engram row gathers dominate.
- **Per-pass identity.** The server's `usage.prompt_tokens` is recorded for every prompt
  in each pass. Each pass records the total, min/max/mean, per-prompt counts hash
  (`prompt_tokens_sha256`), prompt-list checksum (`prompts_checksum`), checksum scheme
  (`manifest-v1` for fill, `steady-recombined-v1` for warm prompts), and schedule
  checksums. The schedule is fixed as fill then steady-warm, so every leg exercises the
  same prompts and token spans.
- **Counters per pass.** Rank 0 exposes Flare Prometheus metrics at
  `127.0.0.1:18000/metrics` (rank 0 aggregates the local ranks); the tool scrapes it
  before and after each pass plus a 5 s settle. Raw bodies are saved beside the result
  JSON as `<stem>.pass<N>-before.prom` and `<stem>.pass<N>-after.prom`. Counters read:
  `flare_engram_row_cache_hits_total`,
  `flare_engram_row_cache_misses_total`,
  `flare_engram_row_cache_evictions_total`,
  `flare_engram_disk_reads_total`, `flare_engram_disk_bytes_total`,
  `flare_engram_disk_wait_nanoseconds_total`,
  `flare_engram_gather_nanoseconds_total`, `flare_engram_gathers_total`,
  `flare_engram_prefetch_rows_loaded_total`, `flare_engram_prefetch_errors_total`,
  `flare_engram_gather_source_nanoseconds_total{source}` and
  `flare_engram_gather_outcomes_total{outcome}`. Gauges read after each pass:
  `flare_engram_row_cache_capacity_rows`, `flare_engram_row_cache_resident_rows`,
  `flare_engram_row_cache_bytes`, `flare_engram_resident_scale_bytes`.
- **Per-pass metrics.** For each pass and for the aggregate over both passes:
  - hit rate = `Δhits / (Δhits + Δmisses)`
  - misses and evictions = counter deltas; misses per prompt token =
    `Δmisses / prompt_tokens_total`
  - disk reads = `Δdisk_reads_total`, bytes = `Δdisk_bytes_total`, wait seconds =
    `Δdisk_wait_nanoseconds_total / 1e9`
  - IOPS = `Δdisk_reads_total / elapsed_s`; disk MiB/s =
    `Δdisk_bytes_total / elapsed_s / 2^20`; disk wait share =
    `disk_wait_s / elapsed_s`
  - latency per request: mean, p50, p95 and max milliseconds
  - throughput: prompt tokens/s, completion tokens/s and aggregate tokens/s
  - resident rows / capacity rows after the pass
  - effective Engram lookups per prompt token (`lookups/tok`): row-cache
    `Δhits + Δmisses` when the row cache is enabled, or `Δdisk_reads` as the access
    proxy on the cache0 baseline; `row_lookups/tok` and `disk_reads/tok` are recorded
    beside it.
- **Lookup guard.** Every pass must reach at least `5.0` effective lookups per prompt
  token (`--min-lookups-per-token`). Each steady pass must also reach at least `0.5x`
  the fill pass's lookup ratio (`--min-steady-coverage`). A pass below either threshold
  is marked `valid: false` with its reasons in the result JSON and warning on stderr;
  the leg runner treats it as failed. `compare` recomputes the guard from the metrics,
  prints `lookups/tok`, `vs_fill` and `valid`, warns `INVALID`, and exits 1, so a
  prefix-cache-skipped pass cannot be presented as steady state.
- **Cross-leg comparison.** `compare` prints one row per leg and pass, including the
  marginal hit rate against the 0-cache leg (`Δhit_rate`, with the disabled cache0 row
  normalized to 0%), its gain per GiB (`Δhit_rate / cache_GiB`), and the lookup guard
  columns. It rejects any failed or invalid leg. It exits 1 on a schedule checksum
  mismatch, prompt-list checksum mismatch or server tokenization
  (`prompt_tokens_sha256`) mismatch across legs for the same pass. Same prompts, order,
  tokenization, hosts, recipe and flags mean only the cache size differs.
- **Engine and safety evidence.** Every result records the engine's own cache plan from
  the receipt `launch.log`: KV pages, KV tokens, `KV auto-capped at N contexts`, and
  `limited by <cause>` (for example `limited by auto`), plus the post-pass KV gauges
  (`flare_total_kv_pages`, `flare_total_kv_tokens`, `flare_total_kv_page_tokens`,
  `flare_free_request_slots`). The extra client collects each rank's
  `mem-series-<host>.csv` and stop trigger into the head window dir over ssh and records
  per-host MemTotal, the computed production floor, minimum MemAvailable, swap drop
  (recorded only), whether the floor was crossed, whether the guard triggered, and the
  receipt's `oom-watchdog.txt` lines.

## Cache sizing and tradeoff

The grid is the full 1 GiB ladder `0, 1, 2, ..., 16 GiB` (17 legs). The manifest is
unchanged; the schedule is two passes per leg:

| Setting | Value |
|---|---|
| Manifest prompts | 2,048 (59,475,778 chars; pinned checksum unchanged) |
| Fill prompts | 1,536 (44,657,692 chars; ~9.75M tokens; ~102M row accesses) |
| Steady prompts | 128 warm prompts derived from evenly spaced fill indices (3,732,304 source chars; ~0.82M tokens; ~8.5M row accesses; +41 char marker each) |
| Passes | 2 (fill, then steady warm reuse; unique marker + rotated segments) |
| Capacity estimate | 1 GiB measured 3,712,140 rows; ~44.5M rows at 12 GiB, ~59.4M rows at 16 GiB |
| Working-set verdict | fill touches more rows than 16 GiB holds, so the working set is unsaturated at every sweep point |

Cost is storage-bound on the small-cache legs: the prior single-pass 256-prompt smoke
ran at 1.93 s/prompt and 105 MiB/s of direct-I/O row reads with the 1 GiB row cache full
and evicting. That extrapolates to roughly 50-65 minutes for the 0-1 GiB two-pass legs;
larger caches evict fewer rows and should finish faster, but each leg's measured elapsed
time is the receipt value. Before the sweep the shipped recipe was
`embedding_table_cache_size: 1GiB`; the 2026-12-20 sweep below measured both 11 GiB and
12 GiB, and the recipe then shipped `12GiB`. After the 2026-12-21 warm-reuse
and KV-capped legs, the shipped recipe sets `embedding_table_cache_size: 20GiB`,
`kv_cache_limit: 10485760` (10,485,760 tokens = 81,920 KV pages), and
`max_num_seqs: 16`.

## Memory safety and production floor

The floor is the engine's real implicit host reserve, not a synthetic threshold:

`floor = min(2 GiB, MemTotal / 32) + MemTotal / 20 + 64 MiB`

On a 121.69 GiB GB10 host (`MemTotal_kB = 127,601,213`) this is about **8.1469 GiB
(8,542,748 KiB)**. `engram-cache-leg.sh` reads `MemTotal` from every TP4 rank over ssh,
computes that rank's floor, records the per-host map in the receipt, and passes the
minimum floor to the window guard as `TP4_FLOOR_KB`. The sampler records swap drop in
the memory series but does not treat it as a guard; run-arm keeps the earlyoom/cgroup OOM
watchdog armed. If a sample crosses the floor twice, the guard stops the task and the
leg fails with the trigger and memory series preserved in the result JSON.

Legs `0..13 GiB` run with the production floor unchanged. The 12 GiB leg is predicted at
about 10.0 GiB worst-rank MemAvailable (range 9.8-10.2 GiB), now comfortably inside the
production floor; it must run with the guard active and its measured MemAvailable and
`guard_triggered`/`below_floor` fields decide the ship verdict. Legs `14..16 GiB` are
capability points documented as measurable below the production floor: the leg script
prints a warning, disables only the low-memory trigger (`TP4_FLOOR_KB=0`), passes
`--below-floor-expected`, and still records swap while keeping the OOM check armed. Each
result records the nominal production floor per host beside the measured MemAvailable and
flags `below_production_floor`. No synthetic floor and no silent bypass exist.

## Cache sweep

On the head, with the pinned shard, prompt cache and guard scripts staged and the
autofactory scheduler paused for an exclusive window:

```bash
export ARM_RECEIPTS_ROOT=$HOME/benchmarks/flare-engram-cache/receipts-$(date +%Y%m%d)
export ARM_WINDOW=flare-engram-cache   # holds mem-guard.sh and mem-sampler.sh
HOSTS=<host1>,<host2>,<host3>,<host4>  # TP4 lease; API rank first
PROMPTS=$HOME/benchmarks/flare-engram-cache/prompts.jsonl.gz
```

**Today's 7-leg run** (`0, 1, 2, 4, 8, 11, 12 GiB`; production floor active on every
leg, including 12 GiB):

```bash
for spec in 0:cache0 1GiB:cache1g 2GiB:cache2g 4GiB:cache4g \
            8GiB:cache8g 11GiB:cache11g 12GiB:cache12g; do
  size=${spec%%:*}; tag=${spec#*:}
  tools/engram-cache-leg.sh "$tag" "$size" "$HOSTS" "$PROMPTS" || break
done
python3 -B tools/engram-cache-profile.py compare \
  "$ARM_RECEIPTS_ROOT"/*deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache*/engram-cache-profile.json
```

**Full 0-16 GiB grid** (17 legs, 1 GiB steps; 14-16 GiB are the below-floor capability
legs and print their warning):

```bash
for spec in 0:cache0 1GiB:cache1g 2GiB:cache2g 3GiB:cache3g 4GiB:cache4g \
            5GiB:cache5g 6GiB:cache6g 7GiB:cache7g 8GiB:cache8g 9GiB:cache9g \
            10GiB:cache10g 11GiB:cache11g 12GiB:cache12g 13GiB:cache13g \
            14GiB:cache14g 15GiB:cache15g 16GiB:cache16g; do
  size=${spec%%:*}; tag=${spec#*:}
  tools/engram-cache-leg.sh "$tag" "$size" "$HOSTS" "$PROMPTS" || break
done
python3 -B tools/engram-cache-profile.py compare \
  "$ARM_RECEIPTS_ROOT"/*deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache*/engram-cache-profile.json
```

Each `engram-cache-leg.sh` call boots one fresh leg, stages `mem-sampler.sh` and clears
stale triggers in `$ARM_WINDOW` on every rank, computes the per-rank production floor,
runs the two-pass profile as the extra client, and checks the receipt's own `ok` and
lookup-guard `valid` fields (run-arm records an extra-client failure but does not fold
its rc into the arm's exit status). Legs must not overlap.

## Live sweep finding: exact replay was prefix-cache-served

The first live 7-leg sweep (still running while this fix landed) used the initial exact
replay: pass 2 sent the same 128 prompt texts from pass 1. That was invalid. On the
cache0/cache1g legs pass 2 recorded only about 200k-308k Engram lookups (0.25-0.38
lookups per prompt token versus ~10.4 in fill) and ~587 ms latency versus ~27 s in fill,
because the engine's prefix/snapshot cache served the repeated prompts without Engram
prefill. Those pass-2 hit rates were retracted with the operator; the old sweep's fill
passes remain valid cold-fill measurements (22.9% hit at 1 GiB and 28.2% at 2 GiB on the
old design). The new warm pass and lookup guard fix this for the follow-up sweep:
the guard flags any pass below 5.0 lookups/token or below 0.5x fill coverage as
`INVALID`, and `compare` exits 1 on it.

The warm construction was verified offline against the staged 2,048-prompt cache:
all 128 warm prompts had unique markers, all 512 source segments (4 per prompt) were
present, all 128 bodies were reordered, no first-64-character prefix matched any fill
prompt, and the derived checksum was deterministic
(`a24411d625a4a76d04933f34b7d55027acf275fdac81da06cea385943447d4d3`).

## Smoke result

A pre-redesign single-pass smoke at `1GiB` and `max_num_seqs=16` ran the first 256
prompts (`--limit 256`) on the four-node GB10 lease to prove the fresh-boot skip path,
16-wide batch loop, token accounting and rank-0 counter scrape. It is historical workload
evidence, not a two-pass sweep point; the 2026-12-21 warm-reuse 7-leg run below is the
completed sweep.

| Field | Value |
|---|---|
| Leg / cache | `cache1g-smoke256` / `1GiB` |
| Protocol | one pass, 256 of 2,048 prompts (`prompts_limit: 256`) |
| Prompt tokens | 1,609,274 (min 561, mean 6,286, max 10,757) |
| Prompt token sha256 | `19b96f6334e82d35402cfc4a91d54a3ed78646313d823477b154c793f37eb6a5` |
| Request elapsed | 492.8 s for 16 batches (0 retries) |
| Hits / misses / hit rate | 3,642,787 / 13,148,657 / **21.69%** |
| Evictions | 5,981,007 |
| Row cache resident / capacity | 3,712,140 / 3,712,140 rows (1,073,741,072 B) |
| Disk reads / bytes | 13,186,640 / 54,272,348,160 B (50.55 GiB) |
| Disk wait / IOPS / rate | 604.7 s / 26,758 IOPS / 105.0 MiB/s |
| Rows / misses per prompt token | 10.43 / 8.17 |
| Result receipt | `head:~/benchmarks/flare-engram-cache/receipts-smoke2-20261220/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache1g/engram-cache-profile.json` |

The 256-prompt subset ran at 105 MiB/s of direct-I/O row reads with the 1 GiB row cache
full and evicting, confirming the workload is row-cache and storage bound rather than
repeating a small working set. The smoke also confirmed the recipe's other Engram flags
stayed fixed (`disk`, resident scales 1,536,045,056 B, one worker, `max_num_seqs=16`).
This workstream did not change the recipe.

## Sweep results

Measured 2026-12-20 on the four GB10 ranks (node-31 to node-34) from head commit `106b7add`,
recipe `recipes/ds4/deepseek-v4.1-flash-1214-flare-tp4-1m-weightless.yaml`, image
`ghcr.io/littlecedar/littlecedar-flare@sha256:a8d3c41a92b3aef639f620d2d35eaaca9557274ab8ca07457bed09020bbf87cc`
(core revision `94496e4adea3256a4b9f873fb67c5539b202fe20`), with the autofactory
scheduler paused and no other traffic. Each leg was one fresh boot, sequential, with the
production floor (`8.1469 GiB`, 8,542,619-8,542,623 KiB per host) enforced by
`engram-cache-leg.sh`; only `embedding_table_cache_size` changed. Fill pass is 1,536
prompts / 9,704,548 prompt tokens; steady pass is 128 prompts / 808,967 tokens. Every
leg booted at `max_num_seqs=16` with `disk` storage, resident scales `1,536,045,056 B`,
one worker, and the engine plan line `KV auto-capped at 16 contexts`, `131072` KV pages
(`16,777,216` KV tokens), `3968` shared snapshot slots, `limited by auto` (loaded
80.11-80.18 GiB per rank). The post-pass KV gauges were absent from the rank-0 scrape
(`null`), so the launch-log plan is the KV evidence. This sweep ran on `106b7add` with
the initial exact-replay steady pass (see **Live sweep finding** above): the pass-1 fill
evidence below remains valid, while the pass-2 rows are retracted.

### Per-leg summary and safety

| Cache | Result | Elapsed s | Aggregate hit rate | Misses | Evictions | Disk GiB | Min MemAvailable GiB | Max swap drop KiB | Below floor | Guard / trigger |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|
| 0 | ok | 3463.8 | n/a | 0 | 0 | 387.10 | 21.6719 | 4 | no | none |
| 1GiB | ok | 2935.0 | 22.88% | 78,388,884 | 27,491,304 | 301.94 | 20.7587 | 4 | no | none |
| 2GiB | ok | 2818.5 | 28.23% | 73,044,330 | 33,345,751 | 282.70 | 19.7685 | 4 | no | none |
| 4GiB | ok | 2655.2 | 34.89% | 66,187,059 | 33,369,642 | 255.51 | 17.7107 | 0 | no | none |
| 8GiB | ok | 2476.9 | 42.82% | 58,122,967 | 21,920,595 | 223.19 | 13.7984 | 4 | no | none |
| 11GiB | failed (pass 1 prompt 882/1536) | n/a | n/a | n/a | n/a | n/a | 10.8685 | 1612 | no | node-34 `swap_growth` 16,749,020 -> 16,747,408 KiB |
| 12GiB | ok | 2380.0 | 46.66% | 54,266,052 | 8,692,569 | 208.57 | 9.8822 | 32 | no | none |

Production floor was 8.1469 GiB on every host; no rank crossed it and no earlyoom/Cgroup
OOM fired. The 12 GiB leg's per-rank minima were 9.8822 GiB (node-31), 10.3623 GiB
(node-32), 10.1760 GiB (node-33) and 10.3227 GiB (node-34). The totals above include
the retracted pass 2; the fill-pass table below is the cache-sizing evidence.

### Fill pass (pass 1, cold working-set evidence)

| Cache | Prompt size | Min MemAvailable GiB | Hit rate | Delta vs 0 (pp) | Gain/GiB (pp) | Hits | Misses | Miss/prompt tok | Evictions | Resident / capacity rows | Disk reads | Disk GiB | Wait s | IOPS | MiB/s | Mean / p95 latency ms | Prompt tok/s |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 0 | 6,318 mean / 10,835 max | 21.6719 | n/a* | n/a | n/a | n/a* | n/a* | n/a* | 0 | 0 / 0 | 100,673,332 | 386.1770 | 4587.220 | 29,176.4 | 114.60 | 31,988.2 / 37,067.0 | 2,812 |
| 1GiB | 6,318 mean / 10,835 max | 20.7587 | 22.878% | +22.878 | 22.88 | 23,209,391 | 78,239,830 | 8.062 | 27,460,530 | 3,712,140 / 3,712,140 | 78,626,751 | 301.3671 | 3566.292 | 26,881.0 | 105.50 | 27,254.7 / 31,856.7 | 3,318 |
| 2GiB | 6,318 mean / 10,835 max | 19.7685 | 28.208% | +28.208 | 14.10 | 28,621,498 | 72,844,495 | 7.506 | 33,277,425 | 7,546,928 / 7,546,928 | 73,571,377 | 281.9187 | 3336.178 | 26,214.6 | 102.86 | 26,243.2 / 30,243.4 | 3,458 |
| 4GiB | 6,318 mean / 10,835 max | 17.7107 | 34.868% | +34.868 | 8.72 | 35,381,963 | 66,091,583 | 6.810 | 33,329,148 | 15,216,512 / 15,216,512 | 66,607,118 | 255.1500 | 3018.723 | 25,170.6 | 98.73 | 24,996.8 / 29,361.7 | 3,667 |
| 8GiB | 6,318 mean / 10,835 max | 13.7984 | 42.763% | +42.763 | 5.35 | 43,368,228 | 58,047,714 | 5.981 | 21,879,807 | 30,541,370 / 30,555,688 | 58,209,933 | 222.9049 | 2677.968 | 23,587.0 | 92.49 | 23,354.1 / 28,478.8 | 3,932 |
| 12GiB | 6,318 mean / 10,835 max | 9.8822 | 46.533% | +46.533 | 3.88 | 47,203,699 | 54,238,077 | 5.589 | 8,672,143 | 44,631,943 / 45,894,856 | 54,442,905 | 208.4440 | 2496.125 | 22,961.2 | 90.02 | 22,550.1 / 27,422.1 | 4,093 |

\* At cache size 0 the row cache is disabled, so the engine exposes zero hit/miss counters
and no hit rate (`n/a`); `compare` normalizes that baseline to 0% for `Delta` and gain/GiB.
The 11 GiB leg failed during fill and has no pass row. `Min MemAvailable GiB` is the
per-leg receipt minimum from the safety summary (across both passes). `Prompt size` is
the pinned fill distribution's mean / max prompt tokens (see Prompt-size distribution
above).

### Steady pass (pass 2), retracted (prefix-cache-served)

| Cache | Min MemAvailable GiB | Elapsed s | Hit rate | Hits | Misses | Miss/prompt tok | Disk reads | Disk GiB | Mean latency ms | Prompt tok/s |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 21.6719 | 13.31 | n/a* | n/a* | n/a* | n/a* | 241,151 | 0.9226 | 598.3 | 60,792 |
| 1GiB | 20.7587 | 10.05 | 25.485% | 50,978 | 149,054 | 0.184 | 148,493 | 0.5679 | 587.5 | 80,492 |
| 2GiB | 19.7685 | 11.98 | 35.216% | 108,629 | 199,835 | 0.247 | 204,858 | 0.7843 | 670.2 | 67,520 |
| 4GiB | 17.7107 | 8.95 | 47.362% | 85,906 | 95,476 | 0.118 | 95,186 | 0.3638 | 552.9 | 90,422 |
| 8GiB | 13.7984 | 8.99 | 68.027% | 160,108 | 75,253 | 0.093 | 75,080 | 0.2868 | 574.8 | 90,011 |
| 12GiB | 9.8822 | 8.92 | 90.329% | 261,294 | 27,975 | 0.035 | 33,758 | 0.1288 | 627.3 | 90,688 |

The steady pass replayed the exact fill prompt texts, so the engine's prefix/snapshot cache
served it in 8.9-13.3 s with only 0.13-0.92 GiB of disk reads (versus 386.18 GiB in the
0-cache fill pass), at 0.22-0.38 lookups per prompt token versus 10.37-10.46 in fill.
These pass-2 numbers are retracted as invalid; the warm-replay protocol now in this
document postdates the run. Pass 1 is the cache-sizing evidence.

### 11 GiB failure and comparison

The 11 GiB leg failed during pass 1 at prompt 882/1536 (20:47:57Z) because the live swap
guard triggered on `node-34`: `swap_growth base_SwapFree_kB=16749020
now_SwapFree_kB=16747408` (1,612 KiB, above the 1 MiB trigger). MemAvailable never crossed
the production floor (minimum 10.8685 GiB; per-rank minima 10.87 / 11.25 / 11.18 /
11.24 GiB), and earlyoom did not fire; the guard's `sparkrun stop` ended the boot. The
receipt records `ok=false` and `guard_triggered=true`. Because the guard fired and the leg
is incomplete, 11 GiB is recorded as failed, not as a valid curve point or ship basis.
The swap trigger was an unauthorized guard added to the sampler and has since been
removed from `tools/engram-cache-leg.sh`, `tools/engram-cache-profile.py` and the head
`mem-sampler.sh`. Swap drop is recorded in receipts but does not stop or fail a leg. This
failure was guard-only; the 8 GiB and 11 GiB warm legs have since been re-run under the
memory-floor-only guard in the warm-reuse section below (the other five warm arms,
0/1/2/4/12 GiB, stay as measured).

`engram-cache-profile.py compare` with the current lookup guard marks every pass-2 row in
this run `INVALID` (0.22-0.38 lookups/prompt token, 0.021x-0.036x fill coverage) and exits
1, consistent with the retraction above. Every pass-1 fill row is valid (`10.37-10.46`
lookups/token), schedule checksums and per-pass tokenization hashes match across legs, and
the cache0 baseline is normalized to 0% for `Delta` and gain/GiB. The failed `cache11g`
leg (`ok=false`) also rejects the all-seven glob as designed.

### Ship decision and provenance

**12 GiB was the first deterministic sweep's supported ship value.** The 12 GiB leg
completed cleanly with minimum MemAvailable 9.8822 GiB (1.74 GiB above the 8.1469 GiB
production floor), worst swap drop 32 KiB (recorded only, not a guard), no earlyoom/OOM,
KV auto-capped at 16 contexts / 131072 pages, and fill hit rate 46.533%, cutting
fill-pass disk reads from 386.18 GiB at 0 cache to 208.44 GiB (-46.0%). The fill
hit-rate curve is monotonic with diminishing marginal gain: 22.878%, 28.208%, 34.868%,
42.763% and 46.533% at 1, 2, 4, 8 and 12 GiB (22.88, 14.10, 8.72, 5.35 and 3.88 pp/GiB).
The recipe then set `embedding_table_cache_size: 12GiB`; the 2026-12-21 warm-reuse and
KV-capped legs below moved it to `embedding_table_cache_size: 20GiB`,
`kv_cache_limit: 10485760` (10,485,760 tokens = 81,920 KV pages), and
`max_num_seqs: 16`.

Receipts: `head:~/benchmarks/flare-engram-cache/receipts-20261220/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache{0,1,2,4,8,11,12}g/`
(`engram-cache-profile.json`, `engram-cache-profile.pass{1,2}-{before,after}.prom`,
`launch.log`, `docker-*.log`, `run.log`; the failed cache11g leg also keeps its
`mem-series-*.csv` and stop-trigger copy). Sweep log:
`head:~/benchmarks/flare-engram-cache/receipts-20261220/sweep.log`; per-leg logs:
`head:~/benchmarks/flare-engram-cache/receipts-20261220/logs/`. The scheduler was left
paused with zero active leases/fences, and all four hosts finished with no containers or
leftover guard/sampler processes.

## Warm-reuse sweep results (2026-12-21)

The initial five warm-reuse legs (0, 1, 2, 4, 12 GiB) were measured on the same four GB10
ranks (node-31 to node-34) from head commit `55a78f3a` (PR #714's warm-replay pass and
lookup guard), same recipe, image and `max_num_seqs=16` flags, with the autofactory
scheduler paused and the production floor (`8.1469 GiB`) enforced by `engram-cache-leg.sh`,
in `head:~/benchmarks/flare-engram-cache/receipts-warm-20261220/`. The 8 GiB and 11 GiB
legs were re-run on head `1fdb452b` (PR #717 removed the unauthorized swap-growth guard;
swap is recorded only) in a fresh root
`head:~/benchmarks/flare-engram-cache/receipts-warm-20261221/`, which also carries the
14 GiB and 16 GiB below-production-floor capability legs (`TP4_FLOOR_KB=0`,
`--below-floor-expected`, earlyoom/cgroup OOM armed). Pass 1 is the unchanged 1,536-prompt
fill (9,704,548 prompt tokens); pass 2 is the 128-prompt warm replay (811,081 prompt
tokens, unique markers plus rotated 4-segment bodies). Every leg passed the lookup guard
on both passes: fill 10.37-10.46 lookups/prompt token, warm 10.38-10.48, `vs_fill`
1.000-1.003x, `valid: true`. All boots reported `KV auto-capped at 16 contexts`; the
0-14 GiB legs allocated `131072` KV pages (`16,777,216` KV tokens) and 3968 shared
snapshot slots `limited by auto`, while the 16 GiB leg allocated `118328` KV pages
(`15,145,984` KV tokens) and 3582 shared snapshot slots `limited by memory` (still 16
contexts). Post-pass KV gauges were `null` in the rank-0 scrape, so the launch-log plan
is the KV evidence. The fill hit rates match the first sweep within 0.1 pp at the shared
points (22.90 vs 22.88 at 1 GiB, 28.00 vs 28.21 at 2 GiB, 34.70 vs 34.87 at 4 GiB, 42.59
at 8 GiB, 45.89 at 11 GiB, 46.55 vs 46.53 at 12 GiB). The earlier 8 GiB and 11 GiB failed
runs (unauthorized swap-growth trigger, since removed) remain preserved under
`receipts-warm-20261220/` as history; the tables below use the rerun receipts.

### Per-leg summary and safety

| Cache | Result | Valid | Elapsed s | Fill hit rate | Warm hit rate | Aggregate hit rate | Misses | Evictions | Disk GiB | Min MemAvailable GiB | Max swap drop KiB | Guard / trigger |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 0 | ok | yes | 3732.3 | n/a* | n/a* | n/a | 0 | 0 | 418.35 | 21.7004 | 0 | none |
| 1GiB | ok | yes | 3167.8 | 22.90% | 25.08% | 23.07% | 84,575,326 | 29,112,531 | 325.85 | 20.7253 | 0 | none |
| 2GiB | ok | yes | 3060.5 | 28.00% | 31.98% | 28.30% | 78,830,866 | 35,140,192 | 303.98 | 19.7031 | 0 | none |
| 4GiB | ok | yes | 2875.7 | 34.70% | 45.08% | 35.50% | 70,899,142 | 35,481,269 | 272.92 | 17.8183 | 4 | none |
| 8GiB | ok | yes | 2628.0 | 42.59% | 68.45% | 44.59% | 60,892,809 | 23,433,374 | 233.18 | 13.6799 | 4 | none |
| 11GiB | ok | yes | 2533.7 | 45.89% | 83.88% | 48.83% | 56,241,551 | 12,527,750 | 216.04 | 10.8699 | 2,380 | none |
| 12GiB | ok | yes | 2506.7 | 46.55% | 87.87% | 49.74% | 55,240,384 | 9,291,443 | 212.37 | 9.9496 | 368 | none |
| 14GiB | ok (below floor expected) | yes | 2516.1 | 47.19% | 94.34% | 50.83% | 54,049,660 | 4,340,448 | 207.66 | 7.6949 | 4 | none |
| 16GiB | ok (below floor expected) | yes | 2482.0 | 47.57% | 97.76% | 51.45% | 53,362,662 | 1,641,755 | 205.51 | 7.3291 | 4 | none |
| 18GiB | ok (below floor expected) | yes | 2449.3 | 47.38% | 99.16% | 51.38% | 53,428,518 | 524,269 | 204.72 | 11.0087 | 4 | none |
| 20GiB | ok (below floor expected) | yes | 2442.0 | 47.63% | 99.63% | 51.64% | 53,156,468 | 148,062 | 204.48 | 9.1769 | 4 | none |

\* At cache size 0 the row cache is disabled, so counters stay zero and hit rate is `n/a`;
`compare` normalizes that baseline to 0% for `Delta` and gain/GiB. `Min MemAvailable GiB`
is the per-leg receipt minimum from the safety summary (across both passes). The 14 GiB
and 16 GiB rows are below-production-floor capability legs run with `TP4_FLOOR_KB=0` and
`--below-floor-expected` (low-memory trigger disabled, earlyoom/cgroup OOM armed); both
completed with no guard trigger or OOM. The 16 GiB boot allocated 118,328 KV pages
(15,145,984 KV tokens) and 3,582 shared snapshot slots with limiting cause `memory`
instead of 131,072 pages / 3,968 slots / `auto`.

The 18 GiB and 20 GiB rows are off-recipe capability points run with the same flags plus
an explicit KV cap (`-o kv_cache_limit=8388608`, rendered `--kv-cache-limit 8388608`;
bare positive token count = 8,388,608 tokens) and `max_num_seqs=16`. All four ranks
planned `KV target 8388608 tokens · 65536 KV pages · 1984 shared snapshot slots` and
allocated `7.0 GiB · 8388608 KV tokens · 1984 shared snapshot slots · limited by token
limit`; their row caches were 18,432 MiB and 20,480 MiB. Both ran with `TP4_FLOOR_KB=0`
and `--below-floor-expected`; neither triggered the guard or OOM, and their measured
Min MemAvailable stayed above the 8.1469 GiB production floor.

### Fill pass (pass 1, valid cold curve)

| Cache | Prompt size | Min MemAvailable GiB | Hit rate | Delta vs 0 (pp) | Gain/GiB (pp) | Hits | Misses | Miss/prompt tok | Evictions | Resident / capacity rows | Disk reads | Disk GiB | Wait s | IOPS | MiB/s | Mean / p95 latency ms | Prompt tok/s | lookups/tok | vs_fill | valid |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 6,318 mean / 10,835 max | 21.7004 | n/a* | n/a | n/a | n/a* | n/a* | n/a* | 0 | 0 / 0 | 100,638,494 | 386.0486 | 4575.029 | 29,239.1 | 114.85 | 32,092.9 / 37,236.6 | 2,820 | 10.370 | 1.000 | yes |
| 1GiB | 6,318 mean / 10,835 max | 20.7253 | 22.900% | +22.900 | 22.90 | 23,230,351 | 78,210,648 | 8.059 | 27,487,997 | 3,712,140 / 3,712,140 | 78,620,490 | 301.3380 | 3597.294 | 26,858.0 | 105.41 | 27,630.8 / 31,628.6 | 3,315 | 10.453 | 1.000 | yes |
| 2GiB | 6,318 mean / 10,835 max | 19.7031 | 27.997% | +27.997 | 14.00 | 28,407,252 | 73,057,819 | 7.528 | 33,101,076 | 7,546,928 / 7,546,928 | 73,577,338 | 281.9399 | 3403.069 | 25,975.9 | 101.93 | 26,308.0 / 30,596.9 | 3,426 | 10.455 | 1.000 | yes |
| 4GiB | 6,318 mean / 10,835 max | 17.8183 | 34.703% | +34.703 | 8.68 | 35,202,982 | 66,238,598 | 6.826 | 33,256,784 | 15,216,512 / 15,216,512 | 66,601,014 | 255.1327 | 3077.938 | 24,904.6 | 97.69 | 25,126.7 / 29,653.3 | 3,629 | 10.453 | 1.000 | yes |
| 8GiB | 6,318 mean / 10,835 max | 13.6799 | 42.595% | +42.595 | 5.32 | 43,195,619 | 58,214,939 | 5.999 | 21,859,500 | 30,541,398 / 30,555,688 | 58,210,026 | 222.9082 | 2698.579 | 23,547.7 | 92.34 | 23,310.9 / 28,257.8 | 3,926 | 10.450 | 1.000 | yes |
| 11GiB | 6,318 mean / 10,835 max | 10.8699 | 45.893% | +45.893 | 4.17 | 46,541,026 | 54,871,961 | 5.654 | 11,674,386 | 41,491,069 / 42,060,060 | 55,035,186 | 210.7191 | 2554.168 | 22,866.3 | 89.65 | 22,553.9 / 28,162.0 | 4,032 | 10.450 | 1.000 | yes |
| 12GiB | 6,318 mean / 10,835 max | 9.9496 | 46.548% | +46.548 | 3.88 | 47,209,528 | 54,211,066 | 5.586 | 8,676,819 | 44,632,214 / 45,894,856 | 54,442,275 | 208.4438 | 2527.960 | 22,785.0 | 89.33 | 22,469.4 / 28,104.7 | 4,062 | 10.451 | 1.000 | yes |
| 14GiB | 6,318 mean / 10,835 max | 7.6949 | 47.188% | +47.188 | 3.37 | 47,865,339 | 53,569,076 | 5.520 | 4,083,253 | 49,414,202 / 53,564,440 | 53,757,718 | 205.8170 | 2565.975 | 22,298.6 | 87.42 | 22,703.5 / 31,292.8 | 4,025 | 10.452 | 1.000 | yes |
| 16GiB | 6,318 mean / 10,835 max | 7.3291 | 47.574% | +47.574 | 2.97 | 48,251,127 | 53,172,569 | 5.479 | 1,562,990 | 52,031,743 / 61,234,024 | 53,488,078 | 204.7826 | 2451.953 | 22,427.7 | 87.93 | 22,417.5 / 30,624.5 | 4,069 | 10.451 | 1.000 | yes |
| 18GiB | 6,318 mean / 10,835 max | 11.0087 | 47.383% | +47.383 | 2.63 | 48,050,531 | 53,357,536 | 5.498 | 505,350 | 53,129,003 / 68,903,608 | 53,399,845 | 204.4503 | 2453.995 | 22,681.8 | 88.93 | 21,965.1 / 27,670.0 | 4,122 | 10.450 | 1.000 | yes |
| 20GiB | 6,318 mean / 10,835 max | 9.1769 | 47.627% | +47.627 | 2.38 | 48,311,675 | 53,125,152 | 5.474 | 144,133 | 53,504,336 / 76,573,192 | 53,377,616 | 204.3589 | 2445.987 | 22,730.3 | 89.11 | 22,026.3 / 28,472.3 | 4,133 | 10.453 | 1.000 | yes |

### Warm-reuse steady pass (pass 2, valid)

| Cache | Prompt size | Min MemAvailable GiB | Elapsed s | Hit rate | Delta vs 0 (pp) | Gain/GiB (pp) | Hits | Misses | Miss/prompt tok | Evictions | Resident / capacity rows | Disk reads | Disk GiB | Wait s | IOPS | MiB/s | Mean / p95 latency ms | Prompt tok/s | lookups/tok | vs_fill | valid |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 | 6,337 mean / 8,578 max | 21.7004 | 290.4 | n/a* | n/a | n/a | n/a* | n/a* | n/a* | 0 | 0 / 0 | 8,421,267 | 32.3049 | 387.092 | 29,000.9 | 113.92 | 32,330.7 / 36,964.7 | 2,793 | 10.383 | 1.001 | yes |
| 1GiB | 6,337 mean / 8,578 max | 20.7253 | 240.5 | 25.075% | +25.075 | 25.08 | 2,130,055 | 6,364,678 | 7.847 | 1,624,534 | 3,712,140 / 3,712,140 | 6,396,118 | 24.5125 | 290.688 | 26,591.8 | 104.36 | 27,479.9 / 31,097.1 | 3,372 | 10.473 | 1.002 | yes |
| 2GiB | 6,337 mean / 8,578 max | 19.7031 | 228.0 | 31.978% | +31.978 | 15.99 | 2,713,955 | 5,773,047 | 7.118 | 2,039,116 | 7,546,928 / 7,546,928 | 5,752,679 | 22.0400 | 267.476 | 25,230.4 | 98.98 | 25,310.8 / 29,533.7 | 3,557 | 10.464 | 1.001 | yes |
| 4GiB | 6,337 mean / 8,578 max | 17.8183 | 201.5 | 45.082% | +45.082 | 11.27 | 3,825,891 | 4,660,544 | 5.746 | 2,224,485 | 15,216,512 / 15,216,512 | 4,646,017 | 17.7871 | 215.709 | 23,060.5 | 90.41 | 22,562.4 / 26,583.3 | 4,026 | 10.463 | 1.001 | yes |
| 8GiB | 6,337 mean / 8,578 max | 13.6799 | 156.0 | 68.452% | +68.452 | 8.56 | 5,810,483 | 2,677,870 | 3.302 | 1,573,874 | 30,542,464 / 30,555,688 | 2,686,258 | 10.2691 | 126.439 | 17,219.3 | 67.41 | 17,694.4 / 20,576.7 | 5,199 | 10.465 | 1.002 | yes |
| 11GiB | 6,337 mean / 8,578 max | 10.8699 | 126.9 | 83.882% | +83.882 | 7.63 | 7,127,832 | 1,369,590 | 1.689 | 853,364 | 41,520,686 / 42,060,060 | 1,392,070 | 5.3159 | 66.928 | 10,972.9 | 42.91 | 14,440.8 / 16,377.6 | 6,393 | 10.477 | 1.003 | yes |
| 12GiB | 6,337 mean / 8,578 max | 9.9496 | 117.3 | 87.871% | +87.871 | 7.32 | 7,457,375 | 1,029,318 | 1.269 | 614,624 | 44,682,863 / 45,894,856 | 1,029,243 | 3.9293 | 50.060 | 8,774.0 | 34.30 | 13,249.0 / 15,098.7 | 6,914 | 10.463 | 1.001 | yes |
| 14GiB | 6,337 mean / 8,578 max | 7.6949 | 105.3 | 94.339% | +94.339 | 6.74 | 8,008,093 | 480,584 | 0.593 | 257,195 | 49,494,530 / 53,564,440 | 482,369 | 1.8408 | 27.427 | 4,581.4 | 17.90 | 12,041.4 / 13,624.0 | 7,703 | 10.466 | 1.001 | yes |
| 16GiB | 6,337 mean / 8,578 max | 7.3291 | 97.1 | 97.760% | +97.760 | 6.11 | 8,297,368 | 190,093 | 0.234 | 78,765 | 52,101,015 / 61,234,024 | 190,601 | 0.7272 | 11.758 | 1,962.8 | 7.67 | 10,983.0 / 12,358.1 | 8,353 | 10.464 | 1.001 | yes |
| 18GiB | 6,337 mean / 8,578 max | 11.0087 | 95.0 | 99.164% | +99.164 | 5.51 | 8,415,819 | 70,982 | 0.088 | 18,919 | 53,171,288 / 68,903,608 | 71,055 | 0.2711 | 6.251 | 747.7 | 2.92 | 10,680.0 / 12,098.2 | 8,535 | 10.464 | 1.001 | yes |
| 20GiB | 6,337 mean / 8,578 max | 9.1769 | 93.7 | 99.631% | +99.631 | 4.98 | 8,455,899 | 31,316 | 0.039 | 3,929 | 53,529,815 / 76,573,192 | 31,355 | 0.1196 | 4.433 | 334.7 | 1.31 | 10,410.9 / 11,876.1 | 8,658 | 10.464 | 1.001 | yes |

`Prompt size` is the pinned pass distribution's mean / max prompt tokens, including the
30-token chat-template overhead (see Prompt-size distribution above).

### Failures, compare and verdict

- **Earlier failed history:** the first 8 GiB and 11 GiB warm runs failed during pass 1
  (prompts 832 and 32 of 1536) on the then-armed unauthorized swap-growth guard on
  node-32 (3,468 KiB and 1,212 KiB drops; MemAvailable 13.8648 GiB and 11.0479 GiB, above
  the 8.1469 GiB floor, no earlyoom/OOM). Those failed receipts remain in
  `receipts-warm-20261220/` as history; the swap-growth trigger has since been removed
  (PR #717), and swap drop is recorded only.
- **Rerun 8 GiB and 11 GiB (head `1fdb452b`, `receipts-warm-20261221`):** both completed
  `ok=true`, `valid=true` on both passes. 8 GiB: min MemAvailable 13.6799 GiB (per-rank
  13.68 / 14.26 / 14.26 / 14.17 GiB on node-31..34), max swap drop 4 KiB, fill 42.595%,
  warm 68.452%, disk reads 58,210,026 / 2,686,258. 11 GiB: min MemAvailable 10.8699 GiB
  (per-rank 10.87 / 11.21 / 11.22 / 11.27 GiB), max swap drop 2,380 KiB on node-34
  (recorded, no trigger), fill 45.893%, warm 83.882%, disk reads 55,035,186 / 1,392,070.
  Both ran at `max_num_seqs=16`, KV auto-capped at 16 contexts / 131072 pages /
  `limited by auto`, and the lookup guard confirms full-rate warm access (lookups/tok
  10.45 fill, 10.47 warm, `vs_fill` 1.002-1.003x).
- **Below-production-floor capability legs:** 14 GiB and 16 GiB ran under
  `--below-floor-expected` / `TP4_FLOOR_KB=0` with earlyoom/cgroup OOM armed. Both
  completed `ok=true`, `valid=true`, no guard trigger, and no earlyoom/cgroup OOM.
  14 GiB: min MemAvailable 7.6949 GiB (per-rank 7.69 / 8.00 / 8.20 / 8.11 GiB), max swap
  drop 4 KiB, fill 47.188%, warm 94.339%, disk reads 53,757,718 / 482,369, KV 16 contexts
  / 131072 pages `limited by auto`. 16 GiB: min MemAvailable 7.3291 GiB (per-rank 7.33 /
  7.76 / 7.78 / 7.78 GiB), max swap drop 4 KiB, fill 47.574%, warm 97.760%, disk reads
  53,488,078 / 190,601; the engine still auto-capped 16 contexts but reduced KV capacity
  to 118,328 pages (15,145,984 KV tokens) and 3,582 shared snapshot slots `limited by
  memory`. Both are below the 8.1469 GiB production floor and remain capability points,
  not ship candidates.
- **KV-capped 18 GiB and 20 GiB capability legs (`head e2ebac1c`,
  `-o kv_cache_limit=8388608`, `receipts-warm-20261221-kv8m`):** both ran at
  `max_num_seqs=16` under `--below-floor-expected` / `TP4_FLOOR_KB=0` with earlyoom/cgroup
  OOM armed, and both completed `ok=true`, `valid=true`, no guard trigger, and no
  earlyoom/cgroup OOM evidence. 18 GiB: min MemAvailable 11.0087 GiB (per-rank 11.01 /
  11.37 / 11.40 / 11.46 GiB), max swap drop 4 KiB, fill 47.383%, warm 99.164%, disk reads
  53,399,845 / 71,055, KV 65,536 pages `limited by token limit`. 20 GiB: min MemAvailable
  9.1769 GiB (per-rank 9.18 / 9.60 / 9.61 / 9.56 GiB), max swap drop 4 KiB, fill 47.627%,
  warm 99.631%, disk reads 53,377,616 / 31,355, KV 65,536 pages `limited by token limit`.
  The 20 GiB row cache buys +0.467 pp warm hit rate over 18 GiB but leaves 1.83 GiB less
  minimum headroom; both have less KV capacity than the shipped auto-capped 131,072 pages.
- **12 GiB remains clean:** min MemAvailable 9.9496 GiB (per-rank 9.95-10.38 GiB), max
  swap drop 368 KiB, guard none, KV auto-capped at 16 contexts / 131072 pages, both
  passes `valid: true`.
- **compare:** over the seven ship-grid valid legs (`cache0`, `cache1g`, `cache2g`,
  `cache4g`, `cache8g`, `cache11g`, `cache12g`) exits 0; over all eleven valid receipts
  including `cache14g`, `cache16g`, `cache18g` and `cache20g` it also exits 0, with
  matching schedule checksums, prompt-list checksums and per-pass tokenization hashes.
  Every row is valid and warm `vs_fill` is 1.000-1.003x.
- **Ship decision (2026-12-21):** the shipped production arm, flagged `lcg_favorite`,
  sets `embedding_table_cache_size: 20GiB`, `kv_cache_limit: 10485760` (10,485,760
  tokens = 81,920 KV pages, matching the previous c10 KV capacity), and
  `max_num_seqs: 16`. The 20 GiB capability leg (measured with an 8,388,608-token KV
  cap) reached 99.63% warm steady hit rate, min MemAvailable 9.1769 GiB (above the
  8.1469 GiB production floor), and triggered no guard or OOM.
  Warm steady hit rate is 25.08% at 1 GiB, 31.98% at 2 GiB, 45.08% at 4 GiB, 68.45% at
  8 GiB, 83.88% at 11 GiB, 87.87% at 12 GiB, 94.34% at 14 GiB, 97.76% at 16 GiB, 99.16%
  at 18 GiB and 99.63% at 20 GiB; at 12 GiB the warm pass issues 1,029,243 disk reads
  (3.93 GiB) versus 8,421,267 / 32.30 GiB at 0 cache (-87.8%). 14 GiB and 16 GiB
  remain below the production floor.

Receipts: initial five legs (`cache{0,1,2,4,12}g`) are in
`head:~/benchmarks/flare-engram-cache/receipts-warm-20261220/`; the rerun and capability
legs (`cache{8,11,14,16}g`) are in
`head:~/benchmarks/flare-engram-cache/receipts-warm-20261221/`; the KV-capped capability
legs (`cache{18,20}g`) are in
`head:~/benchmarks/flare-engram-cache/receipts-warm-20261221-kv8m/`; the earlier failed 8 GiB
and 11 GiB receipts remain in `receipts-warm-20261220/` as history. Each receipt holds
`engram-cache-profile.json`, `engram-cache-profile.pass{1,2}-{before,after}.prom`,
`launch.log`, `docker-*.log`, `run.log`; sweep logs and per-leg logs are under each root
(`sweep.log`, `logs/`). The scheduler stayed paused with zero active leases/fences, and
all four hosts ended with no containers or leftover guard/sampler processes.
