# Deterministic Engram row-cache profile (DeepSeek-V4.1-Flash-1214 Flare)

The t28/t40 Engram row-cache sweeps
([`FLARE-ENGRAM-CACHE-IMPACT.md`](FLARE-ENGRAM-CACHE-IMPACT.md)) used llama-benchy's
self-repeating ladder and its depth-8192 prompt, so the same token spans were reused and
warm hit rate was about 99.5% at every cache size. A real DeepSeek serve with a 2 GiB
cache sees about 85% under diverse traffic, so the sweep needs a fixed workload whose
unique token spans exceed the row cache. This profile defines that workload: one pinned
natural-text prompt list, one fixed order, one request shape, and rank-0 Flare Engram
counters around a fresh-boot run.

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
count is measured and hashed on every leg.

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

- **One fresh boot per leg.** Every leg boots the same recipe, hosts and flags on a fresh
  serve in an exclusive window. The recipe's other Engram keys stay fixed:
  `embedding_table_storage=disk`, `embedding_table_resident_scales=true`,
  `embedding_table_workers=1`, `max_num_seqs=16`. Only
  `-o embedding_table_cache_size=<size>` changes between legs.
- **No other traffic before the profile.** `run-arm.sh` is invoked with
  `ARM_SKIP_BUILTIN_BENCH=1`, which skips its built-in ladder and standard suite so the
  row cache contains no rows before the fixed prompt list starts. The serve is ready and
  idle when the extra client begins.
- **Request shape and order.** All 2,048 prompts are sent once each, in manifest order,
  in 128 consecutive batches of 16 concurrent requests
  (`POST /v1/chat/completions` with the primary model id, one user message per prompt,
  `max_tokens: 4`, `temperature: 0.0`, `stream: false`). Threads in a batch synchronise
  on a barrier so the engine sees 16 concurrent requests at `max_num_seqs=16`; the next
  batch starts only after the previous batch completes. Decode is four tokens, so
  prefill and Engram row gathers dominate.
- **Token-identity record.** The server's `usage.prompt_tokens` is recorded for every
  prompt. The run result carries the total, min/max/mean, the per-prompt list, and
  `prompt_tokens_sha256` (sha256 of the JSON list of per-prompt counts), so two legs can
  be proven to have exercised the same token spans.
- **Counters.** Rank 0 exposes Flare Prometheus metrics at `127.0.0.1:18000/metrics`
  (rank 0 aggregates the local ranks); the tool scrapes it over ssh before the first
  batch and again after the last batch plus a 5 s settle. The raw bodies are saved beside
  the result JSON as `<stem>.metrics-before.prom` and `<stem>.metrics-after.prom`.
  Counters read: `flare_engram_row_cache_hits_total`,
  `flare_engram_row_cache_misses_total`,
  `flare_engram_row_cache_evictions_total`,
  `flare_engram_disk_reads_total`, `flare_engram_disk_bytes_total`,
  `flare_engram_disk_wait_nanoseconds_total`,
  `flare_engram_gather_nanoseconds_total`, `flare_engram_gathers_total`,
  `flare_engram_prefetch_rows_loaded_total`, `flare_engram_prefetch_errors_total`,
  `flare_engram_gather_source_nanoseconds_total{source}` and
  `flare_engram_gather_outcomes_total{outcome}`. Gauges read after the run:
  `flare_engram_row_cache_capacity_rows`, `flare_engram_row_cache_resident_rows`,
  `flare_engram_row_cache_bytes`, `flare_engram_resident_scale_bytes`.
- **Derived values.** For a leg with deltas over the request window (first request start
  to last response):
  - hit rate = `Δhits / (Δhits + Δmisses)`
  - misses and evictions = counter deltas
  - disk reads = `Δdisk_reads_total`, bytes = `Δdisk_bytes_total`, wait seconds =
    `Δdisk_wait_nanoseconds_total / 1e9`
  - IOPS = `Δdisk_reads_total / elapsed_s`; disk MiB/s =
    `Δdisk_bytes_total / elapsed_s / 2^20`; disk wait share =
    `disk_wait_s / elapsed_s`
  - rows per prompt token = `(Δhits + Δmisses) / prompt_tokens_total`
  - bytes per disk read = `Δdisk_bytes_total / Δdisk_reads_total`
- **Cross-leg comparison.** `compare` prints the per-leg table, rejects any failed leg, and
  warns (exit 1) when `prompts_used_checksum` or `prompt_tokens_sha256` differs across
  legs. Same prompts, order, tokenization, hosts, recipe and flags mean only the cache
  size differs. The 0 GiB leg measures no cache; the 1 GiB through 12 GiB legs show where
  evictions and disk reads fall as capacity grows.

## Cache sweep

The profile is built for `0`, `1GiB`, `2GiB`, `4GiB`, `6GiB`, `8GiB`, `10GiB` and
`12GiB` at `max_num_seqs=16`. On the head, with the pinned shard and cache staged:

```bash
export ARM_RECEIPTS_ROOT=$HOME/benchmarks/flare-engram-cache/receipts-$(date +%Y%m%d)
export ARM_WINDOW=flare-engram-cache   # holds mem-guard.sh and mem-sampler.sh
HOSTS=<host1>,<host2>,<host3>,<host4>  # TP4 lease; API rank first
PROMPTS=$HOME/benchmarks/flare-engram-cache/prompts.jsonl.gz

for spec in 0:cache0 1GiB:cache1g 2GiB:cache2g 4GiB:cache4g \
            6GiB:cache6g 8GiB:cache8g 10GiB:cache10g 12GiB:cache12g; do
  size=${spec%%:*}; tag=${spec#*:}
  tools/engram-cache-leg.sh "$tag" "$size" "$HOSTS" "$PROMPTS" || break
done
python3 -B tools/engram-cache-profile.py compare \
  "$ARM_RECEIPTS_ROOT"/zz-deepseek-v4.1-flash-1214-flare-tp4-1m-weightless-cache*/engram-cache-profile.json
```

Each `engram-cache-leg.sh` call boots one fresh leg, runs the profile as the extra client,
and checks the receipt's own `ok` field (run-arm records an extra-client failure but does
not fold its rc into the arm's exit status). Legs must not overlap and the autofactory
scheduler must stay paused for the exclusive window, as in t40. The memory guard in
`ARM_WINDOW` samples all four ranks at 1 s with `TP4_FLOOR_KB=10485760` (10 GiB
`MemAvailable` abort floor) and triggers on swap growth above 1 MiB.

## Smoke result

One 1 GiB leg at `max_num_seqs=16` on the four-node GB10 lease ran the first 256 prompts
of the pinned 2,048-prompt list (`--limit 256`) as a smoke subset, proving the fresh-boot
skip path, the 16-wide batch loop, token accounting and rank-0 counter scrape end to end.
It is not a sweep point; the full 0-12 GiB sweep is the follow-up.

| Field | Value |
|---|---|
| Leg / cache | `cache1g-smoke256` / `1GiB` |
| Prompts | 256 of 2,048 (`prompts_limit: 256`) |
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
full and evicting, so the workload is genuinely row-cache and storage bound rather than
repeating a small working set. At the measured 1.93 s per prompt, the full 2,048-prompt
list is roughly one hour per leg at 1 GiB; larger-cache legs have fewer misses and should
run faster. The smoke pass also confirmed the recipe's other Engram flags stayed fixed
(`disk`, resident scales 1,536,045,056 B, one worker, `max_num_seqs=16`) and the boot
left all four hosts with zero containers after teardown. This workstream did not change
the recipe.
