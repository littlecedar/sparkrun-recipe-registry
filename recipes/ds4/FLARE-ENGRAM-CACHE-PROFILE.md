# Deterministic Engram row-cache profile (DeepSeek-V4.1-Flash-1214 Flare)

The t28/t40 Engram row-cache sweeps
([`FLARE-ENGRAM-CACHE-IMPACT.md`](FLARE-ENGRAM-CACHE-IMPACT.md)) used llama-benchy's
self-repeating ladder and its depth-8192 prompt, so the same token spans were reused and
warm hit rate was about 99.5% at every cache size. A real DeepSeek serve with a 2 GiB
cache sees about 85% under diverse traffic, so the sweep needs a fixed workload whose
unique token spans exceed the row cache. This profile defines that workload: one pinned
natural-text prompt list, one fixed order, one request shape, deterministic fill and
steady-state passes, and rank-0 Flare Engram counters around a fresh-boot run.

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
  per-host MemTotal, the computed production floor, minimum MemAvailable, swap drop,
  whether the floor was crossed, whether the guard triggered, and the receipt's
  `oom-watchdog.txt` lines.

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
time is the receipt value. The shipped recipe stays at `embedding_table_cache_size: 1GiB`
until the sweep decides the value. **11 GiB is the intended shipped value if the sweep
supports it; the operator would prefer 12 GiB if it proves possible**, so the 7-leg run
includes both 11 GiB and 12 GiB.

## Memory safety and production floor

The floor is the engine's real implicit host reserve, not a synthetic threshold:

`floor = min(2 GiB, MemTotal / 32) + MemTotal / 20 + 64 MiB`

On a 121.69 GiB GB10 host (`MemTotal_kB = 127,601,213`) this is about **8.1469 GiB
(8,542,748 KiB)**. `engram-cache-leg.sh` reads `MemTotal` from every TP4 rank over ssh,
computes that rank's floor, records the per-host map in the receipt, and passes the
minimum floor to the window guard as `TP4_FLOOR_KB`. The sampler keeps its live
**swap drop > 1 MiB** trigger, and run-arm keeps the earlyoom/cgroup OOM watchdog armed.
If a sample crosses the floor twice, the guard stops the task and the leg fails with the
trigger and memory series preserved in the result JSON.

Legs `0..13 GiB` run with the production floor unchanged. The 12 GiB leg is predicted at
about 10.0 GiB worst-rank MemAvailable (range 9.8-10.2 GiB), now comfortably inside the
production floor; it must run with the guard active and its measured MemAvailable and
`guard_triggered`/`below_floor` fields decide the ship verdict. Legs `14..16 GiB` are
capability points documented as measurable below the production floor: the leg script
prints a warning, disables only the low-memory trigger (`TP4_FLOOR_KB=0`), passes
`--below-floor-expected`, and keeps swap and OOM checks armed. Each result records the
nominal production floor per host beside the measured MemAvailable and flags
`below_production_floor`. No synthetic floor and no silent bypass exist.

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
  "$ARM_RECEIPTS_ROOT"/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache*/engram-cache-profile.json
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
  "$ARM_RECEIPTS_ROOT"/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache*/engram-cache-profile.json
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
evidence, not a two-pass sweep point; the follow-up warm 7-leg run above is the pending
sweep.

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
