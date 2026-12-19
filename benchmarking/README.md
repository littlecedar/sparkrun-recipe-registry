# Benchmark Profiles

llama-benchy profiles used by `sparkrun benchmark performance <recipe> --profile <this dir>/<name>.yaml`.

**This directory is the curated library, not the archive.** It holds the profiles that are tracked,
named below, or cited by a recipe/tool/test. The **82 single-use experiment arms** from the finished
qwen4 and qwen3 optimization campaigns were archived under `attic/benchmarking/` with a per-profile
`ARMS-MANIFEST.md`, and that archive was itself deleted from the tree in commit `5acda89` (2026-10-06).
If a `bench_*` id cites a profile that is not here, recover it with `git show 5acda89^:<path>`.
Twelve profiles stranded later by the qwen4/qwen3 lane cuts were preserved the same way on
2026-10-15 — nine under `attic/qwen4/profiles/` and three under `attic/qwen3/profiles/`, each with a
line in its lane's `ARMS-MANIFEST.md`.

Two profile groups besides the llama-benchy majority drive other frameworks: `standard-suite.yaml` is
a **tool-eval-bench** profile for `sparkrun benchmark tools` (see §Standard external suite), and the
`pooling-ladder-embed.yaml` / `-rerank.yaml` pair is **pooling-bench**, for
`sparkrun benchmark pooling` (see §Pooling ladder).

**Where tool-eval-bench's own output goes.** The instrument writes a state DB
(`data/benchmarks.sqlite`: `scenario_runs` / `run_checkpoints` / `scenario_traces`) and one report per
run (`runs/YYYY/MM/<run-id>.md`) **relative to its CWD**, so an invocation from a registry checkout
litters the tree instead of the receipt. Neither path is ignored — the litter stays visible until it
is harvested: the window-3 salvaged DB is `.scratch/benchmark-tooling/benchmarks.sqlite`, the
window-4 GLM set (both arms' `benchmark_*_tp4.{yaml,json,csv}`, the run reports and that window's
DB) is `.scratch/tp4-window4/glm-teb/`, and per-run reports sit under
`.scratch/<lane>/*-teb-*/`, each named by the lane doc whose score it backs. Run the suite from a
receipt dir (`~/benchmarks/<lane>-<date>/`), not from the repo root.

A third framework exists but is **not registered by default**: `framework: pooling-bench` drives
`tools/pooling-bench.py` against a pooling engine (`/v1/embeddings`, `/v2/embed`, `/v1/score`).
The RAG lane has no chat endpoint at all, so no llama-benchy profile can measure
them — pointed at one, llama-benchy fails its first task and the run ends as
`Error: Benchmark incomplete` (measured 2026-10-15; `tools/README.md` §pooling-bench.py). The
framework is an out-of-tree `BenchmarkingPlugin`
(`plugins/pooling_bench_framework.py`), so it needs the two-line sparkrun opt-in
written down in `tools/README.md` §plugins/…, and — because a **pinned category
subcommand sets the framework before the profile is read** — a pooling profile must be run as
either `sparkrun benchmark pooling <recipe> --profile <pooling profile>` or
`sparkrun benchmark run <recipe> --profile <pooling profile>`. Run it through
`benchmark performance` instead and the profile's `framework:` key is ignored and llama-benchy
gets pooling args: measured 2026-10-15, that run ends `Error: Benchmark incomplete` rather than
reporting a number, and `--framework pooling-bench` under that category is refused outright
(`Error: Framework 'pooling-bench' is not registered for category 'performance'`).

---

## Contents

- [Rules that matter more than any individual profile](#rules-that-matter-more-than-any-individual-profile)
- [Working-condition passes (cold and warm)](#working-condition-passes-cold-and-warm)
- [Smoke / validation](#smoke--validation)
- [Paired depth control](#paired-depth-control)
- [Decode measurement](#decode-measurement)
- [Capacity / concurrency](#capacity--concurrency)
- [Pooling ladder (embed / rerank)](#pooling-ladder-embed--rerank)
- [Batch / max_num_seqs cliff family (qwen4)](#batch--max_num_seqs-cliff-family-qwen4)
- [Depth-cost / prefill-attribution family (qwen3, 2026-09-21/22)](#depth-cost--prefill-attribution-family-qwen3-2026-09-2122)
- [Instrumented arms (qwen4 gauges)](#instrumented-arms-qwen4-gauges)
- [Instrumentation and comparability](#instrumentation-and-comparability)
- [Non-qwen4](#non-qwen4)
- [Standard external suite (tool-eval-bench)](#standard-external-suite-tool-eval-bench)
- [Adding a profile](#adding-a-profile)

## Rules that matter more than any individual profile

These were learned expensively here.

1. **`tg t/s` in the sparkrun table is an AGGREGATE across concurrent streams, not a per-stream
   rate.** Read the `tg_req_throughput` field in the JSON instead, or the number misstates by a
   factor of `concurrency`. `reconcile-headline.yaml` exists because published numbers were
   ambiguous this way.

2. **Never read a result from the printed sparkrun table. Read the `runs/*.json`.** The progress
   table prints rows like `16384  8  988.5  70.4  12239.7  3` with **no column header at all**, and
   it prints **only the decode-phase row** of what is actually a two-row result. Decoded against the
   JSON, those columns are `depth, concurrency, pp_throughput(decode row), tg_throughput(decode
   row), ttfr(decode row), runs`. The trap is the second row: the JSON also holds a prefill-phase
   row (`is_context_prefill_phase: true`) whose same-named fields are very different — in that same
   run `pp_throughput` is **2135.9** there and **988.5** in the printed row, and `ttfr` is **37.6 s**
   there versus **12.2 s** printed. So assuming the printed third column is "the prefill number" is
   wrong, and quoting the printed `ttfr` as time-to-first-token quotes a value **3x low**. Neither
   mistake raises an error. Read the named fields and select the phase explicitly from
   `~/.cache/sparkrun/benchmarks/bench_<id>/runs/NNN_d<depth>_c<c>.json`:
   `tg_throughput` (aggregate), `tg_req_throughput` (per stream), `pp_throughput`, `ttfr`, and
   `is_context_prefill_phase` to choose the row.

3. **`args.concurrency` does not clamp the server.** Offering c = 40 to a server whose pool grants 20
   produces 20 running requests plus a queue. Judge capacity from `#running-req` and `full token
   usage` in the server log, never from the profile's own field.

**Noise.** Inter-boot noise is not one number: a no-spec boot reproduces to ±0.25 %, but a DFLASH
boot spreads ~±15 % across 20 identical boots. So no profile here with `runs` < 5 supports a
**cross-boot** comparison, and even `runs: 7` needs a same-window control. **Within-cell** spread is
different: over the archived cells with ≥ 2 runs the median per-run cv is **3.6 %**, so a **same-boot**
`runs: 2` pair resolves a 20 % effect comfortably. Pick `runs` from the effect size you need to
detect, not from a blanket minimum, and prefer **same-boot or interleaved** over more runs — a control
in the same container removes the 7–25 % term that repetition cannot touch. **And low concurrency is
not the quiet regime:** the worst within-cell cvs in the archive (11–15 %) are at depth 0, c = 1.
A **noise floor belongs to a (configuration, cell) pair, never to "the boot"**, and it must not be
inferred from a comparison you already decided is null.

**Provenance and artifacts.**

4. **A bench cell emits TWO records and both carry `tg_throughput`** — a context-prefill record
   (`is_context_prefill_phase: true`) and a decode record. Grouping the JSON by concurrency alone
   doubles the cell count and fakes bimodal boots; select the phase explicitly and print the record
   count per cell before interpreting any table.
5. **`pp_req_throughput` is prompt-size ÷ TTFT, not a prefill speed** (verified numerically:
   `pp_req_throughput × ttfr == prompt_size`; it is `e2e_ttft` only on a server whose first chunk
   is its first token — picom's role delta makes 48,676 × 0.388 ≈ 18,900, not 2,048). The aggregate
   `pp_`/`tg_` columns are windows
   opening at submission, so they charge scheduler queueing to a phase; use the per-request columns
   for any "this phase got slower" claim. The denominator is time to the first *chunk*, not to the
   first token: `first_response_ts` is set on any `choices` entry (`llama_benchy/client.py:352-353`)
   while `first_token_ts` needs non-empty content (`:369-370`), `results.py:299,304` subtract them
   into `ttfr`/`e2e_ttft`, and `:314` divides prompt tokens by `est_ppt`, which derives from `ttfr`.
   A server that opens with a content-free role delta is therefore credited with a prefill it has
   not done — measured here at ~345 ms of phantom prefill, with `pp_throughput` ~9× high (picom's
   `pp2048` c1 reads 48.7k against ~5.2k real; `recipes/ds4/README.md`). Across engines compare
   `e2e_ttft` or client-side wall time, never `pp_throughput`, and read a server whose `ttfr` equals
   `e2e_ttft` to the millisecond as saying its first chunk was its first token.
6. **Provenance of an arm is several separate facts.** A run's recipe comes from *that run's*
   `recipe_qualified_name` (the `measurement_recipe_state` field is often `None`); a `declared_hash`
   is a registry-declaration hash, **not** the executed configuration; and a cross-recipe throughput
   comparison is not a knob comparison. Derive any output-file → bench-id mapping by hashing
   (`sha256(output.json) == sha256(bench_<id>/consolidated.json)`), not by recollection.
7. **Pass `--fresh` for any intended new measurement, and give every citable run an explicit
   `--output` name.** A complete bench id is re-emitted with no requests and exits 0 — grep the log
   for `re-emitting`. The derived filename is overwritten by the next run of the same
   recipe+profile; `runs/` is scratch and gets reaped, so the `--output` file is the durable
   artifact and carries the same records. Read `runs/*.json` while it exists, but cite the
   `--output` file for anything you may need later.
8. **An `-o` override that changes nothing reads as a null result.** Read the launched serve command
   and the *resolved* value of the default it is meant to beat before calling an arm neutral.
9. **Do not benchmark on a node that still has your probe containers** (the readiness probe hits the
   old server and reports ready in ~74 s versus ~250 s; check `docker ps -aq --filter name=sparkrun`
   on every node), and **the corpus is part of the measurement**: synthetic/repetitive prompts
   measured +25 % higher speculative acceptance over natural ones.
10. **C1 is completion-length sensitive** — a varied short-answer prompt dilutes the decode rate;
    quote the steady-state C4/C8/C16 columns, and read the granted KV pool from the boot log, never
    from a computed estimate.
11. **A deep prefill looks like a wedge.** A ~799K-token prompt at ~600 t/s takes 20–23 minutes,
    `/health` returns 200 while generation times out, and killing the client does not cancel the
    in-flight prefill. Distinguish busy from wedged by worker CPU ticks (`/proc/<pid>/stat`),
    serve-log progress, and load average — not by a second request.
12. **Every recipe benchmark reports a cold/first pass and a pre-heated warm/steady-state pass;
    warm is the primary practical working-condition evidence (a rule).** A cold boot populates
    engine caches, compiled paths and disk-backed lookup tables (Engram row caches and similar)
    while the first ladder runs, so a cold-vs-cold or cold-vs-warm comparison can turn warmup
    order into a fake configuration or cache-size result. Run the ladder once immediately after
    readiness (cold), run a fixed explicit preheat (recorded), then run the same ladder again on
    the same boot (warm). Store both passes separately with order, cache/row-cache state and
    telemetry context; never quote a cold pass as the practical steady-state number.
    Autofactory's `performance_assessment` does this for every lane automatically
    (`autofactory/autofactory/benchmarks/working_conditions.py`, `pipeline/perf.py`) and
    `benchmarks/receipts.py` rejects cold-only, missing-warm or order-conflated receipts.

**Prometheus gauges scraped during a run are keyed by label set, not metric name**, so the obvious
nested lookup returns `None` for every row; assert a nonzero before believing a zero.
`spec_accept_length` is last-written, not a window mean; `cache_hit_rate` is 0 during pure decode.

---

## Working-condition passes (cold and warm)

Autofactory writes the standard record for every lane. A manual `sparkrun benchmark`
holdout must follow the same shape before it can back a claim:

1. Run the profile immediately after the serve reports ready; save it as the **cold** pass.
2. Run the fixed explicit preheat through the serving endpoint and record its request
   shape, completion count, elapsed time and response telemetry. Do not skip it or tune it
   per arm.
3. Run the same profile again on the same boot; save it as the **warm** pass. Quote warm as
   the primary practical working-condition evidence and keep cold separately.

The receipt carries `throughput.working_conditions` with `methodology:
"two_pass_preheat_v1"`, `primary: "warm"`, `order: ["cold", "preheat", "warm"]`, separate
`cold`/`warm` pass payloads, the `preheat` record, and `context` fields for `cache`,
`row_cache` and `telemetry`. A warm-vs-cold delta is never by itself a configuration or
cache-size effect: compare warm-to-warm on the same boot/window, and read the recorded
order/cache/row-cache/telemetry context before attributing a difference to a knob.

---

## Smoke / validation

| profile | depth | concurrency | runs | use |
|---|---|---|---|---|
| `boot-check` | 0 | 1 | 1 | Fastest proof a recipe launches and serves. **Not for comparisons** — one run at one depth resolves nothing. |
| `fast-smoke` | 0, 8192, 100000 | 1 | 3 | Default broad pass. Most historical numbers were taken with this, so it is the shape to reproduce when comparing to the past. |
| `triage-smoke` | 0, 8192, 100000 | 1, 2 | 5 | `fast-smoke` with the repetition count needed to say anything. |
| `deep-smoke` | 0, 8192, 100000 | 1, 2, 5 | 7 | Widest matrix. Long; use when a decision rests on the result. |
| `orchestration-smoke` | 0 | 1 | 1 | **Run this before any multi-arm experiment.** Proves the driver can resolve the recipe, render the command, launch, and read results back. Phase 11 lost its whole first queue to a YAML error that this would have caught in one boot. |

## Paired depth control

| profile | depth | concurrency | runs | use |
|---|---|---|---|---|
| `depth8k-c8` | 8192 | 8 | 3 | The two halves of a same-window interleaved depth control. **Run them alternately against one booted server with `--skip-run`** — depth is a benchmark argument, not a serve argument, so this costs no boot. |
| `depth0-c8` | 0 | 8 | 3 | Exists because the depth penalty was measured twice and disagreed: 25 % vs 32 % against a ±15 % noise floor. **Keep the two files in lockstep** — any difference other than `depth` turns a paired test into two unrelated experiments. |

## Decode measurement

| profile | depth | concurrency | runs | use |
|---|---|---|---|---|
| `decode-triage` | 0, 8192 | 1 | 5 | The workhorse for per-stream decode comparisons. Chosen over `fast-smoke` purely for `runs`. |
| `decode-prefilloff` | 0, 8192 | 1 | 7 | Same, for arms whose **prefill** CUDA graph is disabled (the labquant QSA workaround). Keeps cells where a prefill-graph penalty cannot contaminate a decode comparison. |
| `short-gen` | 0 | 1 | 5 | `tg: 32` probe. A `t/s` quoted at `tg=32` is not comparable to one at `tg=128`: prefill amortises over 4× fewer tokens and the tail is early CoT, not steady state. |
| `reconcile-headline` | 0 | 1, 2 | 5 | Reproduce a published single-number headline on the profile that produced it. |
| `confirm-blocksize` | 0 | 1 | 7 | Interleaved confirmation for a specific shipped change (`block_size 4 → 8`). Exists because `decode-triage` ran arms in separate phases and left the distributions overlapping. |

## Capacity / concurrency

| profile | depth | concurrency | runs | use |
|---|---|---|---|---|
| `concurrency-sweep` | 0, 8192 | 1, 4, 8 | 3 | Where does per-stream speed fall off, and where does the TTFT cliff start. |
| `concurrency-ladder` | 0 | 1, 2, 5, 10 | 5 | The ladder the root `README.md`'s C1/C2/C5/C10 columns are named for. Run it `--skip-run` against the boot the quality suite used, so speed and quality share one window; distinct from `deep-smoke` (c 1/2/5) on purpose. |
| `ceiling-sweep` | 0 | 1, 8, 24, 31, 34, 40 | 3 | Depth-0 ceiling: finds the aggregate-throughput knee. **Depth-0 only on purpose** — depth and concurrency bind different limits; mixing them in one sweep is how the "2.8× depth penalty" misreading happened. |
| `d8k_c1` | 8192 | 1, 8 | 3 | The boring baseline `ceiling-sweep` omitted. At c = 1 depth is free (29.9 vs 29.0 t/s). Pair it with `ceiling-sweep` on the same booted server (`--skip-run`, so it costs no boot). |
| `ratio-at-depth` | 8192 | 8, 16 | 5 | **The capacity experiment.** At depth 0 the mamba *slot cap* binds; at depth 8192 the *token pool* binds. Those want opposite `mamba_full_memory_ratio` values. |
| `capacity-at-16k` | 16384 | 1, 12 | 4 | Same question at 16k, where the two limits sit far apart and the test bites harder. `c = 1` doubles as the null. |
| `capacity-at-16k-above-ceiling` | 16384 | 16, 20 | 4 | The follow-up that offers **more** than the treatment ceiling, so the ceiling is actually exercised. Judge on `#running-req` vs ceiling, not on throughput. |
| `acceptance-vs-depth` | 0, 16384 | 1 | 5 | `accept len` vs context depth **in one boot**, `tg` fixed. Decode t/s = `accept_len / step_time`, so "depth costs a single stream nothing" does **not** establish that acceptance is depth-independent. |
| `cross-node-null` | 0 | 1 | 2 | Byte-identical server on two nodes, minimal decode. The reference scale for every perturbation experiment: if changing a machine moves the metric as much as changing the config does, the config result is unrankable. |

## Pooling ladder (embed / rerank)

| profile | kind | concurrency | requests | use |
|---|---|---|---|---|
| `pooling-ladder-embed` | embed | 1, 2, 5, 10 | 100 | The RAG lane's registry-ladder points on the instructed shape (`embed-v1-chat`, ~256-token inputs, 5 warmups, salted). `dimension_check` is pinned at 4096 (the 8B AWQ encoder) — the 2B arm needs `-b dimension_check=2048`. |
| `pooling-ladder-rerank` | rerank | 1, 2, 5, 10 | 100 | The RAG lane's ladder on the cross-encoder `/v1/score` shape (one query × 10 documents). Units are documents scored, so quote `units / wall_seconds` from the receipt's `runs/NNN_{kind}_c{k}.json`. |

Both are `framework: pooling-bench`, so they need the out-of-tree plugin registered
(`tools/README.md` §plugins/) and the `benchmark pooling` subcommand — run one through
`benchmark performance` and its `framework:` key is ignored and llama-benchy gets pooling args.
**Neither shape is the lanes' published c = 1/4/8/16/32 shape**: a cell from a ladder profile and one
from a published sweep are different shapes and must never be pooled.

## Batch / `max_num_seqs` cliff family (qwen4)

These localise a throughput penalty that appears when **offered concurrency equals `max_num_seqs`**.
Most are single-cell or narrow-curve profiles meant to be run with `-o` overrides against whichever
recipe is under test — the profile files themselves deliberately carry no recipe.

| profile | depth | concurrency | runs | question |
|---|---|---|---|---|
| `bs-sweep-high` | 8192 | 1–24 | 7 | The original curve. Kept for the archived `zz-rk-moebackend.yaml` arm — it names that arm, and `attic/qwen4/ARMS-MANIFEST.md` cites this file by path. |

**Nine of the family's ten files moved to `attic/qwen4/profiles/` (2026-10-15)** — `bs-sweep`,
`bs4-only`, `bs8-only`, `bs-order-reverse`, `bs-cap16-k24`, `bs-cap16-fullcurve`,
`bs-cap20-k16-20-24`, `bs-cap24-k16-20-24`, `lq-bs-sweep-high`. Each was written for the qwen4 lane's
§19 cliff campaign, whose arms are archived under `attic/qwen4/arms/`, and no tracked doc cites
them; each now carries a line in `attic/qwen4/ARMS-MANIFEST.md`. Recover one with
`git show <commit>^:benchmarking/<name>.yaml`.

**A fixed defect worth knowing about (`bs8-only.yaml`, now `attic/qwen4/profiles/`).** An earlier
revision of this file had its `args` at the **top level with no `args:` key**, which made
`yaml.safe_load` + `d["args"]` raise `KeyError` on this one file and not on its siblings. It was
fixed before the file was archived, so every profile of the family has the same shape. (This is
recorded rather than deleted because the misdiagnosis is instructive: the file was also briefly
claimed to be *broken* for missing a top-level `framework:` — the real loader requirement — when in
fact only `bs-sweep-high.yaml` had that latent defect.)

## Depth-cost / prefill-attribution family (qwen3, 2026-09-21/22)

| profile | depth | c | runs | status | what it asks |
|---|---|---|---|---|---|
| `pp-vs-depth-acceptance` | 1024 / 1024→16384 | 4 | 3 | RUN · archived thread | Is the acceptance step a PROMPT-length effect or a GENERATED-length effect? `depth` fixed, `pp` swept. Zero-boot. |
| `iso-kv` | 8192 | 8 | 3 | RUN · archived thread | Three cells with equal `c×(depth+pp)` = 81,920, testing whether cost follows batch-total KV bytes. NOTE: the three cells are PAIRS driven with `-b`, not a cross product of the `args:` lists. |
| `pp-slope` | 1024/4096 | 8 | 3 | RUN · archived thread | Single-variable prompt-length sweep: the cleanest measurement of decode step time vs resident tokens. |
| `depth-slope-decode-metric` | 1024→16384 | 4 | 3 | RUN · archived thread | Depth sweep scored on the server's OWN `gen throughput` rather than the harness's, removing prefill contamination. |

**Three rows moved to `attic/qwen3/profiles/` (2026-10-15).** `peak-vs-depth`, `iso-prompt` and
`pp-crossed-identifiability` are uncited by any tracked doc. The four rows left are the ones
`attic/qwen3/DEPTH-COST.md` cites (`pp-slope`, `pp-vs-depth-acceptance` and
`depth-slope-decode-metric` by path; `iso-kv` as the `iso-KV` experiment) — hence the
`archived thread` status: read them as provenance for that closed investigation, not as a queue.
Their arm of record, `qwen3.8-27b-nvfp4-dflash2-sglang`, was retired to `attic/qwen3/` on
2026-12-15; its receipts still resolve. What was archived here is the lane's records.

**Archived 2026-10-04, deleted 2026-10-06 — the four `NOT RUN` rows of this family.** `pp-sweep-c4c8`,
`a2-depth-gap-c8`, `kv-residency-dissociation`, and `d0-baseline-dissociation` were moved to
`attic/benchmarking/` with manifest rows, then deleted with that archive in `5acda89`
(`git show 5acda89^:attic/benchmarking/<name>.yaml`). They were never executed, so
they produced no `bench_*` id; their questions are closed by other means (`pp-sweep-c4c8` superseded by
`pp-slope` / `pp-vs-depth-acceptance`; `a2-depth-gap-c8` closed by the c=8 depth-cost work;
`kv-residency-dissociation` carries a `depth: 26624` cell that exceeds any pool here — a design note,
not a runnable profile; `d0-baseline-dissociation`'s question is subsumed by the depth-cost family).
Their design intent remains documented in the archived copies and in the qwen3 lane's `§N` sections.

**A `NOT RUN` row is the useful kind.** `Status` is read from whether a `.scratch/` benchlog for the
profile exists — never from the profile's own description, which states intent and cannot know whether
the run happened. A profile nobody has executed is a profile nobody has validated.

## Instrumented arms (qwen4 gauges)

These run with `--enable-metrics` and were built to answer specific qwen4 questions; they are kept
because a live recipe or the qwen4 lane still cites them — `rk-nograph-cps8192-k8-16-24` and
`lq-graphson-cps8192` are here (rather than in `attic/qwen4/profiles/`) only because
`attic/qwen4/ARMS-MANIFEST.md` cites them for naming the archived `zz-rk-moebackend.yaml` arm.

| profile | use |
|---|---|
| `instr-cps4096-vs-2048-k16` | `chunked_prefill_size` 4096 vs 2048 at k=16, instrumented. |
| `lq-graphson-cps8192` | labquant with the prefill graph re-enabled (a deliberate falsification arm). Serves the archived `zz-rk-moebackend.yaml` arm. |
| `rk-nograph-cps8192-k8-16-24` | RadixArk prefill-graph-off arm at cps=8192. Serves the archived `zz-rk-moebackend.yaml` arm. |
| `pool128-cap32-causal` | The causal pool-112→128 test (§19x), RadixArk. |
| `pool128-cap32-causal-REPL` | Its replication — a **new filename is required** per replication because the bench id hashes the profile path. |

## Instrumentation and comparability
**Instrumented numbers are not comparable with uninstrumented ones.** A cell measured on a recipe
that enables `--enable-metrics`/`--enable-cache-report`, vLLM's `--enable-force-include-usage`/
`--enable-prompt-tokens-details`/`--enable-per-request-metrics`, or llama.cpp's `--metrics` is an
*instrumented* cell: it may be compared only with another instrumented boot of the identical
recipe, never with a baseline recorded before this rollout (the qwen4 ladders, the TP=4
comparisons, the marlin attempts). Re-measure both arms in one window, or mark the cell
instrumented and do not import it (`benchmarking/instr-cps4096-vs-2048-k16.yaml:29-35`).

**The bar for reopening a baseline is measured, not argued** (owner, 2026-11-08, `mad-science/TODO.md`
§"Settled questions" `#68`): `tools/run-arm.sh` now scrapes `/metrics` on every arm, so the instrument
may not create a confound strong enough to matter — an instrumented figure is comparable with an
uninstrumented one only once a metrics-on/off A/B on the identical recipe shows **no
rough-order-of-magnitude throughput difference**. The receipt's `metrics` marker records which era a row
belongs to.

The pre-instrumentation record is everything measured before 2026-11-08: the qwen4 lane ladders
(decode ladder, aggregate peaks, pool-112→128 cells), the ds4 TP=4 ladder and v2.4-line cells, the
`h2h-20261107` marlin control, and every `house.yaml` under `~/benchmarks`. A recipe declaring
`metadata.instrumented: false` is a deliberately uninstrumented baseline; a recipe carrying the
flags without that marker is instrumented by definition. The guard is
`tests/test_metrics_rollout.py`.

The four engine families cover the recipes whose command reaches an engine CLI. The script-shaped
arms (the CPU decision serves, the diffusers/ComfyUI media scripts, the `vllm-srun` shim, the
Kokoro/Pyannote/Phonon serves and the reference-server probe) run a project launcher or server of
their own, so no engine flag exists to add; they are neither instrumented nor declared, and their
numbers stay uninstrumented like any pre-rollout baseline. The tensorfold and vLLM-Omni arms need
no flag because their `/metrics` surface (the Omni arms through the metrics bridge) is
unconditional.

## Non-qwen4

| profile | use |
|---|---|
| `ds4-sglang-depth0-ladder` | The DeepSeek-V4.1-Flash lane's depth-0 ladder. |

---

## Standard external suite (tool-eval-bench)

| profile | scenarios | use |
|---|---|---|
| `standard-suite` | core 15 | The registry's shared tool-call suite (`sparkrun benchmark tools <recipe> --profile …`), framework `tool-eval-bench`, greedy, 8 turns, sequential; the profile pins the tool `ref` itself. Every arm's "standard suite" number is taken on this shape so scores compare across arms — `-b short=false` (extended + agentic, 69) or `-b hardmode=true` (Category P) is a **different shape**: label it, never pool it. The decision lane's published scores are tool-eval-bench **v2.8.0** and this profile pins v2.6.0, so record the version beside any cross-lane comparison. |

---

## Adding a profile

- Keep the directory to the curated set. An arm whose question is closed is removed in a commit that
  records its rationale and a closure pointer (the `attic/benchmarking/` archive was itself deleted
  in `5acda89`); `git show 5acda89^:<path>` recovers any archived profile. **A profile whose question
  is closed *and* whose arm is archived is preserved instead of deleted**: move it (plain `mv`, it
  stays tracked) to `attic/<lane>/profiles/`, add one line to that lane's `ARMS-MANIFEST.md`, and
  update this README — the 2026-10-15 sweep did that for the qwen4 `bs-*` and qwen3 depth-cost
  families.
- A replication needs a **new filename** — the bench id hashes `(recipe, profile path, overrides,
  nodes)`, so reusing a name silently resumes and rewrites identical JSON. `*-REPL`, `*-rep2`,
  `*-desc` are the conventions.
- Put the profile's rationale in its own `metadata.description`. It is the authoritative per-profile
  record; the tables above are an index and may lag.