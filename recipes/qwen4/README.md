# Qwen3.8-Flash-Next (`qwen4`) — serving recipes

Serving recipes for **Qwen3.8-Flash-Next**, a 180B MoE (48 decoder layers, 512 routed experts,
10 active per token) with hybrid Gated DeltaNet + Qwen Sparse Attention (QSA) plus PLE n-gram
tables, on DGX Spark (GB10). This directory is the `qwen4` model family (`model_symbol: qwen4`).

The lane ships **two production recipes** after the 2026-10-14 cut: the fastest **TP=1** and
the fastest **TP=2** arm of the six that used to live here, both serving the same checkpoint,
[`local-inference-lab/Qwen3.8-Flash-Next-NVFP4`](https://huggingface.co/local-inference-lab/Qwen3.8-Flash-Next-NVFP4)
(a QAD NVFP4/MXFP8 export; **license: Qwen Community License 1.0**, `qwen-community-1.0`) — plus one
**revived, not-yet-measured** TP=2 high-concurrency arm (2026-10-15) that holds the
aggregate-throughput regime the cut left in the attic. Everything else — lane state, measurement
histories, negative results, the archived arms and their provenance — lives in
[`../../attic/qwen4/`](../../attic/qwen4/) (see [Attic index](#attic-index)).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## Contents

- [TP=2 — labquant balanced base (SGLang, 2 nodes)](#tp2--labquant-balanced-base-sglang-2-nodes)
- [TP=2 — labquant high-concurrency arm (SGLang, 2 nodes, unmeasured)](#tp2--labquant-high-concurrency-arm-sglang-2-nodes-unmeasured)
- [TP=1 — solo vLLM (1 node)](#tp1--solo-vllm-1-node)
- [TP=1 — llama.cpp GGUF viability arm (1 node)](#tp1--llamacpp-gguf-viability-arm-1-node)
- [Infernix NVFP4-FastQ feasibility note](INFERNIX-QWEN4.md)
- [Declined updates](#declined-updates)
- [Attic index](#attic-index)

## TP=2 — labquant balanced base (SGLang, 2 nodes)

| | |
|:--|:--|
| Recipe | `qwen3.8-flash-next-nvfp4-labquant-sglang.yaml` |
| Engine | SGLang — `lmsysorg/sglang:dev-cu13-qwen38-next-local` @ `sha256:9d2a843c…` (digest-pinned) |
| Model | [`local-inference-lab/Qwen3.8-Flash-Next-NVFP4`](https://huggingface.co/local-inference-lab/Qwen3.8-Flash-Next-NVFP4), MXFP8 attention/GDN + FP8 PLE |
| Checkpoint pin | `model_revision: 6c01ac378d22…` (step-5500 QAD revision, `main` since 2026-10-06) — 43 shards / ~106.3 GB |
| Nodes | 2 (TP=2) |
| Context | 262,144 tokens (`max_model_len`) |
| Spec decode | NEXTN — 3 steps / topk 1 / 4 draft tokens, `decode` attention mode |
| Memory | `gpu_memory_utilization: 0.80`, mamba pool 112 (`max_mamba_cache_size`), `max_num_seqs: 24` |
| Decode ladder (2026-10-18) | **C1 39.90 ± 1.48 · C2 69.45 ± 7.85 · C5 94.98 ± 8.97 · C10 104.45 ± 3.00 t/s** @ d0, pp 2048, tg 128, n=5 per cell, decode rows read from the `--output` file — `bench_684c21a7cd8a`, receipt `~/benchmarks/qwen4-tp2-20261018/b1-cutlass-concurrency-ladder.{yaml,json}`. C1 reproduces the 2026-10-14 baseline (40.32 ± 1.94) inside the cell σ; per-request decode falls to 36.93 / 25.34 / 15.78 t/s at c2/c5/c10 while the aggregate rises, so the arm's value is concurrency, not single-stream. A same-boot d0 k8 cell reads 121.21 ± 3.82 t/s aggregate. Not measured on that boot: d8192 (the `depth8k-c8` twin was wired for the paused arms) |
| Tags / vision | `lcg_favorite, vision` — this export serves **text and vision** (BF16 vision tower) |
| Suite (2026-10-19 boot) | eval-suite `ok`: contract ok (`max_model_len=262144`, ready, `finish=stop`) · house 19/19 + 18/18 · needle 3/3 at 32k, 128k, 262k · hard ARC 95.5 % (n=200) / GSM8K 95.5 % (n=200) — `suite/` in receipt `~/benchmarks/qwen4-labq-suite-20261018/` |
| Tool calling (2026-10-19 boot) | `tool-eval-bench` v2.6.0 `standard-suite`: **score 100 — 15/15 scenarios pass, 0 partial, 0 fail** (91.6 s) — `teb.yaml` (`bench_eff75293e461`) in the same receipt |
| W4 release soak (`#37111`, 2026-10-19) | **PASS** — 90 min at 100k depth, 708 turns: **0 degeneration / 0 truncation findings, 0 transport errors**; the warm==cold canary agrees (4183) after a cache flush. The gate sends `enable_thinking: false` (its client contract on this thinking-default template), `max_tokens` 512, essay 2048. Wall 5,491 s; `gate-37111.json` + `gate-37111.log` in the same receipt. A PASS is a negative result — read `tools/gate-37111-design.md` §"what a PASS proves" |
| License | Qwen Community License 1.0 (`qwen-community-1.0`) |

**Mod chain (6, ordered — `mods:` is a dependency chain, not a set).** Weights are served from the
mod-built `/cache/runtime/labq-patched` tree, not the raw HF snapshot.

1. `@eugr/mods/drop-caches` — frees page cache before load.
2. `recipes/qwen4/mods/fix-labquant-modelopt-mixed-flat-schema` — **must be first**: builds
   `/cache/runtime/labq-patched`, a symlink tree over the snapshot with one patched `config.json`, so
   SGLang's `modelopt_mixed` loader accepts the checkpoint.
3. `recipes/qwen4/mods/unpack-labquant-ple-nvfp4-to-fp8` — rewrites the 128 PLE n-gram shards in that tree from
   packed NVFP4 to plain fp8 e4m3 and sets `ple_embedding_dtype: float8_e4m3fn`, so the engine uses
   its own tested fp8 PLE path (cold cost 51.2 GB / ~50 s per node; pairs with
   `--no-ple-offload-embedding`).
4. `recipes/qwen4/mods/fix-labquant-mxfp8-weight-scale-name` — renames the export's `<X>.weight_scale` to the
   engine's `weight_scale_inv` for the MXFP8 shared experts/attention indexer, so the load guard does
   not mistake a differently-suffixed scale for a dropped one.
5. `recipes/qwen4/mods/demote-labquant-narrow-mxfp8-to-bf16` — **must be last**: demotes the 72 narrow
   `in_proj_a`/`in_proj_b` MXFP8 tensors (n=96/rank, under CUTLASS's MXFP8 floor of 128) to BF16.

A sixth entry, `diag-qwen4-unplaced-scales`, was **logging-only**: it inserted a log call as the first
statement of the `_scale` branch at `qwen4_exp.py:2136` and changed no control flow (the assert still
fired). **It is retired from both arms and now lives at
`attic/qwen4/mods/diag-qwen4-unplaced-scales/` (2026-10-21).** The balanced chain dropped it on
2026-10-20 (`zz-labq-no-diag` boots that chain without it: ready in ≈670 s, house 37/37, no
`unplaced`/`AssertionError`, `~/benchmarks/qwen4-nodiag-20261020/`), and the highcon arm — the last
holder — booted diag-free on 2026-10-21 with the same result (`~/benchmarks/qwen4-highcon-20261021/`).

**Boot-gate negative (2026-11-07).** All three labquant arms still die in the same place: the serve
child exits about 32 s after container start, before the engine writes `/tmp/sparkrun_serve.log`.
The acceptance campaign's fourth boot (`zz-labq-no-diag`, `.30`+`.35`, receipt
`~/benchmarks/tp12-20261107/zz-labq-no-diag/`) reproduced the 2026-11-04 timeline with the new live
capture in place: `docker-10_0_4_30.log` holds only the entrypoint's CUDA banner, the watchdog
recorded `verdict=dead` at t=43 s with the serve log absent inside the container, and the runtime
tree's `modlogs/` is empty. No image, recipe or observed-cause lever exists, so the three arms are
recorded boot-gate negatives and get no further boots. The docker and containerd journals record the
container task delete at 01:00:35 with no exit status, and the kernel log has no OOM line, so the
negative is an absence of evidence, not a hidden cause.

**The failure mode it watched for, kept because an operator still needs it:** the loader dies on a
bare assert at `qwen4_exp.py:2136` when a `_scale` tensor has no destination in the tree it is
loading. That is what the export's `.weight_scale` suffix (vs the engine's `weight_scale_inv`) caused;
`fix-labquant-mxfp8-weight-scale-name` is the fix, and the diagnostic only printed the offending name
ahead of the assert. If the assert ever fires again, that rename mod is the first thing to check; the
retired mod's `README.md` documents the patch it applied.

**Two engine flags** live in `defaults.extra_args`, not as tunables:
`--moe-runner-backend flashinfer_cutlass` (with `auto`, the NVFP4 MoE resolves to
FLASHINFER_TRTLLM, dead on SM121) and `--cuda-graph-backend-prefill disabled`. The second is redundant
on this image but harmless: the engine disables prefill graphs itself for the multimodal checkpoint and
again for the EAGLE target — even an explicit `full` resolves to `disabled` — so removing the flag does
not enable them and there is no bs>1 cost to recover
(`~/benchmarks/qwen4-knobs-20261019/b3-prefillgraph{,-full}/`).

**One knob is answered negative:** `--enable-int8-mamba-checkpoint` cannot boot this export. The
default 224-slot pool needs 3.24 GB against 2.15 GB free at `gpu_memory_utilization: 0.80`, and a
112-slot retry raises `ValueError: --enable-int8-mamba-checkpoint is incompatible with Qwen4-Exp PLE
side states` (`memory_pool.py:1337`) — no size fits. Receipts
`~/benchmarks/qwen4-knobs-20261019/b2-int8mamba/` and `b2b-int8mamba-112/`.

**Mod-tree mechanics.** `served_model_dir` points at `/cache/runtime/labq-patched` — the symlink tree
`fix-labquant-modelopt-mixed-flat-schema` builds over the HF snapshot on every node (the raw snapshot
is never modified). Bypassing the mod (`--skip-run` against a container that never ran it) leaves that
tree absent. Cold costs: the `unpack` mod rewrites the 128 PLE shards in that tree in ~50 s / 51.2 GB
per node; the `demote` mod adds +0.14 MB of weights per node. `extra_args` is the recipe's only escape
hatch — `sparkrun benchmark` silently drops trailing `EXTRA_ARGS`, so an un-parameterised flag cannot
be injected from the command line, which is why the two engine flags live in `defaults`.

The two `fastsafetensors` mods are **deliberately absent** even though the parent recipe lists them:
this recipe uses `load_format=safetensors`, so they accomplish nothing — and worse, they exec as root
and leave a root-owned `flashinfer_jit.log` in the persisted per-model runtime cache, making the first
launch of a new model key die as uid 1000 with a sticky `PermissionError`. Re-add them only if you set
`load_format=fastsafetensors` (mechanism + `reown` fix: `attic/cybersec/mods/fix-fastsafetensors-tp2-sglang/run.sh`).

**Knobs that are answered — do not re-litigate.** `kv_dtype: fp8_e4m3` is a config-level NO (boots,
allocates, then dies in SM121 QSA decode). `chunked_prefill_size 8192` regresses k=8/k=16 on this
checkpoint; keep 4096. `max_num_seqs` must stay strictly above every served `k`, and the real
admission ceiling is the **mamba pool** (`max_mamba_cache_size // 4` on the lazy strategy: 112 → 28).
`skip-labquant-vision-tower` is deliberately absent on this revision (the step-5500 tower is BF16 and
already inside `quantization_config.ignore`), which is why this recipe serves vision.

Pin key trap: the pin key is `model_revision:`, **not** `revision:` — a bare `revision:` is silently
ignored. Do not unpin: `main` has moved under us twice.

## TP=2 — labquant high-concurrency arm (SGLang, 2 nodes, unmeasured)

| | |
|:--|:--|
| Recipe | `qwen3.8-flash-next-nvfp4-labquant-highcon-sglang.yaml` |
| Engine | SGLang — `lmsysorg/sglang:dev-cu13-qwen38-next-local` @ `sha256:9d2a843c…` (digest-pinned) |
| Model | [`local-inference-lab/Qwen3.8-Flash-Next-NVFP4`](https://huggingface.co/local-inference-lab/Qwen3.8-Flash-Next-NVFP4) — same checkpoint, mod chain and engine as the balanced base |
| Checkpoint pin | `model_revision: 6c01ac378d22…` (step-5500 QAD revision, `main` since 2026-10-06) |
| Nodes | 2 (TP=2) |
| Context | 262,144 tokens (`max_model_len`) |
| Spec decode | NEXTN — 3 steps / topk 1 / 4 draft tokens, `decode` attention mode |
| Memory | `max_mamba_cache_size: 128` + `max_num_seqs: 32` (base: 112 / 24) — ~+0.85 GB/rank, ~−4.55% KV |
| Tags / vision | `lcg_favorite, vision` |
| License | Qwen Community License 1.0 (`qwen-community-1.0`) |

Revived 2026-10-15 from [`../../attic/qwen4/arms/…-highcon-sglang.yaml`](../../attic/qwen4/arms/) —
the only archived arm holding the **aggregate-throughput regime**. It differs from the balanced base
in exactly two defaults: the mamba pool (112 → 128) and `max_num_seqs` (24 → 32), which lifts the real
admission ceiling from 28 to 32 (`max_mamba_cache_size // 4` on the lazy strategy). `max_num_seqs` must
stay strictly above every served `k` — at `k == cap` the batch saturates at `cap − 1` with one request
queued and per-request decode loses ~6%. Aggregate decode peaks at **k=16** and cliffs at k=24
(measured 89.1 → 72.9 t/s, the paragraph below), so use this arm to serve batches, not to chase
single-stream latency. Everything else is the base: same pin, same six-mod chain (the archived arm's
`skip-labquant-vision-tower` is dropped — the step-5500 tower is BF16 and already inside
`quantization_config.ignore`, which is why this recipe serves vision), same two mandatory flags in
`defaults.extra_args`.

```bash
sparkrun run recipes/qwen4/qwen3.8-flash-next-nvfp4-labquant-highcon-sglang.yaml -H <.30>,<.31>
```

**Measured 2026-10-15** on the pinned engine, one boot, `llama-benchy` at d=8192 / 128 output
tokens / 7 samples per cell (`~/benchmarks/qwen4-highcon-20261015/`, job
`1895030211ea0500_3510a5e0d37d`): aggregate **decode 84.9 / 89.1 / 89.1 / 72.9 t/s at k=8 / 12 / 16 /
24** — flat from k=12 to k=16, then −18 % at k=24 — with time-to-first-response 5.8 / 7.7 / 9.8 /
15.6 s and ~3.05–3.06 k t/s in the prefill phase at every k. The engine admitted it without clamping
(`max_total_num_tokens=1,567,360`, `max_running_requests=32`, `context_len=262144`, mamba pool 128
slots), so the k=24 fall-off is not a pool or request cap. Not measured: the standard ladder's C1–C10
cells (this sweep is one depth), and any comparison against the balanced base at this depth — the
archived arm's C1 cells (40.10 ± 2.44 d=0, 41.92 ± 5.28 d=8192) were taken on the superseded
`7c4f1bc1` revision and stay history. If the launch dies in `alloc_memory_pool`, fall back to the
balanced base (pool 112 / cap 24).

## TP=1 — solo vLLM (1 node)

| | |
|:--|:--|
| Recipe | `qwen3.8-flash-next-nvfp4-solo-vllm-b12x.yaml` |
| Engine | vLLM — `ghcr.io/spark-arena/dgx-vllm-eugr-nightly-b12x@sha256:cf5a2a53…` (**digest-pinned 2026-10-16**; the earlier note here said the b12x build published no digest-pinnable alias — that was wrong: the tag is a single-platform manifest whose digest resolves, verified by `docker manifest inspect <ref>@<digest>` and by matching the manifest's config digest to the container's image ID. The relay-imported image carries no `RepoDigests`, which is why `docker images --digests` showed `<none>` and the digest had to come from `docker buildx imagetools inspect`) |
| Model | [`local-inference-lab/Qwen3.8-Flash-Next-NVFP4`](https://huggingface.co/local-inference-lab/Qwen3.8-Flash-Next-NVFP4) — same checkpoint as the TP=2 recipe |
| Checkpoint pin | `model_revision: 6c01ac378d22f6652c9f392c87700496eca8e5dc` — the `main` SHA on 2026-10-18, uploaded 2026-10-06, i.e. the step-5500 QAD hybrid export. Sparkrun downloads by SHA and rebinds `{model}` to `…/snapshots/6c01ac37…` (the launch's `_prepared_model_path`), so nothing resolves through `refs/`; `command:` serves `{served_model_dir}` with `--served-model-name {served_model_name}` and `--revision {model_revision}` |
| Mods | `mods/stage-qwen38-ple-local` + `runtime_cache: true` — stages the 16 PLE table shards (28.80 GB / 26.82 GiB) into the node-local `/cache/runtime/qwen38-ple-local` symlink farm, with real files only for those shards; fails closed on overlay/network cache, incomplete snapshot coverage, short copy, size mismatch or insufficient space |
| Command shape | `vllm serve {served_model_dir} --served-model-name {served_model_name} --revision {model_revision}` — never `{model}`, which sparkrun rebinds to the prepared BeeGFS snapshot path |
| Nodes | 1 (TP=1, `max_nodes: 1`) |
| Context | 262,144 tokens (`max_model_len`) |
| Spec decode | MTP — `num_speculative_tokens: 4` |
| Memory | `gpu_memory_utilization: 0.8`, `max_num_seqs: 8`, `kv_cache_dtype: fp8` |
| Tags / vision | `lcg_favorite` — no `vision` tag; metadata describes the text TP=1 route |
| Decode ladder (2026-10-18) | **C1 34.04 ± 2.84 · C2 55.49 ± 1.88 · C5 64.61 ± 1.92 · C10 62.04 ± 1.00 t/s** @ d0, pp 2048, tg 128, n=5, decode rows read from the `--output` file — `bench_6b35f675861a`, receipt `~/benchmarks/ladders-solo-20261018/qwen4-solo-ladder.yaml` |
| Decode ladder (2026-11-03) | **C1 8.98 ± 1.58 · C2 8.34 ± 0.80 · C5 3.66 ± 0.09 · C10 2.41 ± 0.05 t/s** @ d0, pp 2048, tg 128, n=5 — campaign re-measure (tp12). The fall is a **prefill regression, not a batching curve**: the same 2048-token prefill reads **pp 34.0 / 32.2 / 35.8 / 30.5 t/s** and **ttfr 60.5 / 127.0 / 262.3 / 442.2 s** against **pp 1864.9 / 1896.0 / 2059.1 / 1150.6 t/s** and **ttfr 1.1 / 2.1 / 4.4 / 8.5 s** in the 2026-10-18 ladder above — same image digest `cf5a2a53…`, same checkpoint `6c01ac37…`, same rung shape (`runs/000_d0_c1.json` … `003_d0_c10.json` vs `~/benchmarks/ladders-solo-20261018/qwen4-solo-ladder.json`). The prefill step is blocked in the **PLE disk-table read**: `serve-solo.log` carries 40 `spent 62 s in one engine step without finishing; the engine is blocked, not idle` warnings, 36 of them stacked `b12x_ple.prepare_disk` → `_disk.py:78` → `disk_table.py:361 _read_staged` → `ple_reader_run`, **2,494 s of the 6,499 s ladder** — so a queued stream waits 36–66 s for its first token (ttfr 60.5 → 442.2 s across c1 → c10) and per-prompt wall is flat (94 / 79 / 69 / 70 s, rung wall 470.7 / 789.0 / 1720.1 / 3519.4 s ÷ 5 runs ÷ concurrency, `ladder.log`): no batching gain. The **backing store is what changed**: on 2026-10-18 the launch distributed the model to the node (`Distributing model … to 1 host(s)`, `qwen4-solo-bench.log:61`), whereas `WOPR` now runs `distribution.model.enabled: false` + `skip_fan_out: true` (no model line in tonight's `launch.log`) and the host path behind `/cache/huggingface` became a BeeGFS mount on 2026-10-24. Measured on `.30`, O_DIRECT 4 KiB random reads: **851 reads/s at depth 1 and 18,512 at depth 64 on the pool vs 4,559 / 74,986 on node-local ext4** — a 4–5× per-op penalty, which alone would cost single-digit seconds, so the 55× collapse also requires the reader to lose its `queue_depth: 64` on BeeGFS: a ~60k-read prefill (≈30 per token) would take ~71 s at the measured depth-1 rate and ~0.8 s at the local depth-64 rate, matching both receipts. Ruled out: recipe drift (no `defaults:`/`env:`/`command:` change since `b54eab9`, 2026-10-10), PLE mode (`VLLM_PLE_TABLE_MEMORY=disk` translates to `io_uring`, which is also the bf16 default, and the image's `disk_table.py` stages via **O_DIRECT**, so page-cache warming cannot help), the queue (`Running: 8 / Waiting: 7` only at the c10 peak while KV peaked 48.9 % of its 799,473-token pool ≈ 2× spare — vLLM's `3.05x` line is capacity over the 262,144 max context, a different predicate; c2 falls with `Waiting: 0`), and `kho=off` (fleet-wide 2026-10-24, but it only changes CMA pageblock composition for CUDA host allocations and NCCL registration, not block-layer read latency). Fix is a decision: a node-local table copy restores the 2026-10-18 rate by arithmetic (~0.8 s prefill at the measured local depth-64 rate); a cached PLE mode (`ram`/`shared`) removes the I/O but its 26.8 GiB of `ple_embedding.ngram_embedding.shard_*.weight` (17 shards, checkpoint index + safetensors headers) does not fit the ~24 GiB left beside 83.8 GiB weights and 13.5 GiB KV. Open measurement: the reader's effective io_uring depth on BeeGFS is inferred from that arithmetic, not instrumented — an `io_uring` iodepth sweep on the table file (`fio` absent on the node) or a node-local control boot settles it. Standard suite 100/100 (15/15, TEB 2.6.0; deployability 72, responsiveness 8); receipt `~/benchmarks/tp12-20261103/qwen3.8-flash-next-nvfp4-solo-vllm-b12x/` (`ladder.json`, `house.json`) |
| Decode ladder (post-staging) | **Update this row after the node-local PLE staging verification lands (recipe changed 2026-12-21); no post-staging measurement exists yet.** Bar: recover the 2026-10-18 node-local control (`pp 1864.9 / 1896.0 / 2059.1 / 1150.6 t/s`, `ttfr 1.1 / 2.1 / 4.4 / 8.5 s`) and clear the 2026-11-03 BeeGFS collapse (`pp 34.0 / 32.2 / 35.8 / 30.5 t/s`, `ttfr 60.5 / 127.0 / 262.3 / 442.2 s`) with zero engine-step stall warnings |
| Suite (same boot) | eval-suite `ok`: contract ok (`max_model_len=262144`, ready, `finish=stop`) · house 19/19 + 18/18 · needle 3/3 at 32k, 128k, 262k · hard ARC 95.5 % (n=200) / GSM8K 94.5 % (n=200) — `qwen4-solo-suite/` in the same receipt |
| License | Qwen Community License 1.0 (`qwen-community-1.0`) |

**The PLE knob.** The PLE n-gram table is 16 NVFP4 table shards — 128 PLE shards = 256 index keys
(128 `shard_<0..127>.weight` + 128 `weight_scale`), **28.80 GB = 26.82 GiB** on disk —
`model-00026-of-00041.safetensors` through `model-00041-of-00041.safetensors`; `model-00026` also
carries three small PLE header tensors. (The `47.7 GiB` figure in earlier prose is the dense FP8
equivalent for an FP8 PLE export, not this checkpoint's mapped-host allocation.) The table — not
weights + KV — is the component that does not fit one Spark's unified pool, so this recipe keeps it
**off the device** with `env: VLLM_PLE_TABLE_MEMORY=disk` (io_uring / O_DIRECT random reads per
engine step) and the rest of the server config is the TP=2 shape at `--tp 1`. SGLang's equivalent
route (`--ple-offload-embedding --ple-offload-backend file`) is archived.

**Node-local PLE staging (2026-12-21).** `mods/stage-qwen38-ple-local` copies only those 16 table
shards into `/cache/runtime/qwen38-ple-local` (**28.80 GB cache footprint per serving node**) and
symlinks every other snapshot file (config, tokenizer, index, the 25 dense weight shards) from the
read-only HF cache; `command:` serves `vllm serve {served_model_dir} --served-model-name
{served_model_name} --revision {model_revision}`. The mod fails closed unless `/cache/runtime` is
sparkrun's runtime-cache bind mount on a local filesystem and the snapshot/index passes the full
128-shard coverage gate; copies are `<file>.partial` + size check + atomic rename, stamped outside
the tree, with a total + 10 % free-space check before copying. This removes BeeGFS from the per-step
read path — the only changed variable between the 2026-10-18 local control and the 2026-11-03
ladder below. Measured in `~/benchmarks/ple-depth-20261107/RESULTS.md` (pinned image, same io_uring
ring shape, 4 KiB O_DIRECT random reads): BeeGFS 696–986 reads/s at depth 1 and 103,071–110,863/s
(403–433 MiB/s) at depth 64; local NVMe 4,561/s at depth 1 and 839,609/s (3,280 MiB/s) at depth 64.
The engine's observed ~1k reads/s behaves like depth-1 serialisation even though `queue_depth=64`;
the open suspicion is the Python transaction/RLock plus `_ids_ready.synchronize()` before each
`ple_reader_run`, not raw pool depth. If node-local staging still misses the prefill bar, instrument
`DiskRowCache.stats()` and patch/bump the b12x reader while keeping TP=1 + 262k — the chosen
fallback, not `ram`/`shared` at reduced context.

**Engine-bump probe retired (2026-12-22).** The TP=1 A/B probe
`zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml` (b12x pin `ed000ba6…`, revision `c7905098…`) was
rejected and archived at
[`attic/qwen4/arms/zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml`](../../attic/qwen4/arms/zz-qwen38-next-vllm-tp1-b12x-engine-bump.yaml);
the pin move is not folded. The cited `rcpt-7cd5d9bd4725` (C1 61.13 / C2 94.91 / C5 133.77 / C10
123.76) is the DFlash2 `qwen4-35b-a3b-nvfp4-dflash2-sglang` receipt (item-16470cc1f0e4), not this
probe's; the probe's own performance receipt `rcpt-5a2bc046275f` has `measured=false` (`rc=1`,
`cells=[]`), and `rcpt-e4f09dd90d8b` is boot-only. No ed000ba6 A/B receipt exists, so this shipped
solo arm stays on `cf5a2a53…` / `6c01ac37…`.

**Couplings.** `max_num_seqs` stays at 8 because with MTP k=4 the GDN mamba state pool binds
concurrency (the eugr solo cell ships 8 too). `CUTE_DSL_ARCH` is omitted — the platform tier already
publishes `sm_121a` for vLLM on DGX Spark.

**Ladder shape.** C10's aggregate lands below C5 because `max_num_seqs: 8` binds at ten streams — the
serve log shows `Running: 8 reqs, Waiting: 2 reqs` — not because the pool is short: the engine
granted `14.48 GiB` of KV = `770,455` tokens = `2.94x` at 262,144. The boot was cold, TTR 784.6 s
port-open (`init engine … 689.80 s` under b12x autotune).

**Memory and the disk-mode choice (run `run-74f072b29150`).** Serve log: `Model loading took
73.75 GiB`; `Available KV cache memory: 14.38 GiB` = 765,075 tokens (2.92× at 262,144); startup
device free 113.98/121.69 GiB; consumed 80.21 GiB; activation 1.99 GiB + graph 0.36 GiB. The ~24 GiB
free does not leave room for the extra 26.82 GiB mapped-host `ram`/`shared` table plus safe headroom,
so TP=1 + 262k stays on `VLLM_PLE_TABLE_MEMORY=disk` with the node-local staged tree; the 2026-10-18
ladder row above is the node-local control on the same image and checkpoint, and the post-staging
row stays marked for update after hardware verification.

## TP=1 — llama.cpp GGUF viability arm (1 node)

| | |
|:--|:--|
| Recipe | `zz-qwen3.8-flash-next-ud-q3k-xl-llamacpp.yaml` |
| Engine | llama.cpp `llama-server` — `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261209@sha256:e0eb69dc…` (commit `b80ec40`, rebuilt 2026-12-09 on CUDA 13.5.0; `src/llama-arch.cpp` mapped `LLM_ARCH_QWEN4EXP` → `qwen4exp` at `6023692`, so no image build was needed) |
| Model | [`unsloth/Qwen3.8-Flash-Next-GGUF`](https://huggingface.co/unsloth/Qwen3.8-Flash-Next-GGUF) — `UD-Q3_K_XL`, dynamic v3.1 tier |
| Checkpoint pin | `model_revision: f5d175de2cf7f720d45d6064019a81fcf056e986` |
| Quant bytes | 4 shards, 89,464,948,506 B = **83.32 GiB**; shard `-00004-of-00004` (28,800,138,432 B) is the bundled IQ4_NL n-gram table, so no `engram/` side file is fetched. `mmproj-BF16.gguf` (907,542,944 B) is appended by the runtime's `mmproj` resolution, giving the arm a vision path |
| Nodes / context | 1 (TP=1, `max_nodes: 1`), full 262,144 window (`--ctx-size 262144`, `n_ctx_slot = 262144`) |
| Measured (2026-11-16) | **TTR 145 s** (`serve.health_ok`; model load 2m25s) · **decode 32.5–32.7 t/s at C1** (32.73 / 32.72 n=2 at 256 tokens; 32.40–32.51 on short prompts) · prefill 87–167 t/s · `GET /v1/models` returns `unsloth/Qwen3.8-Flash-Next-GGUF` · `17*23` → `391` with the working split into `reasoning_content`. Receipt `~/benchmarks/tp1-gguf-20261116/` on the head, `.scratch/tp1-gguf/` locally, watchdog pid 749307 |
| Memory | `MemAvailable` 116.2 GiB → 20.6 GiB, i.e. **~95.6 GiB held** against 83.32 GiB of weights, 6.00 GiB KV (262,144 × 24 KiB/token) and the rest non-KV + page cache. No container, no volume, no boot on any other node |
| Assessment (2026-12-23) | No boot receipt yet exists for the current pin (`20261209` image, `--parallel 10`). The 2026-11-16 numbers predate the image and parallel change, and the 2026-12-17 receipt `rcpt-7cd5d9bd4725` belongs to `qwen4-35b-a3b-nvfp4-dflash2-sglang`, not this arm. A verification boot is staged to capture the fresh ladder and the 37-task house battery; no promote/retire decision is recorded until that evidence exists |
| Tags / vision | `explore, reasoning, long_context, gguf` — served with the runtime-appended `--mmproj`, vision not exercised |
| License | Qwen Community License 1.0 (`qwen-community-1.0`), ungated |

**What the arm answers, and what it does not.** It is a viability arm: `UD-Q3_K_XL` loads and serves
at TP=1 on one GB10, which confirms the register arithmetic (83.32 + 6.00 KV + ~3 overhead ≈ 92 GiB of
116.2 GiB measured free) and clears the build question (the pinned commit carries `qwen4exp`).
`UD-Q4_K_XL` stays rejected on the same arithmetic (103.69 GiB weights alone against a 112.33–115.02 GiB
free pool). Nothing here is a quality measurement: no in-tree instrument has scored a 3-bit quant of
this checkpoint, and the 32.5 t/s figure is one boot, one window, C1 only.

**Launch host.** The boot ran on `.30`, the head node — the machine that holds
`~/.config/sparkrun/clusters/WOPR.yaml`, where WOPR is the default cluster — with `--cluster WOPR`
resolving that real profile: the launch log's `[3/6] Distributing resources` block carries no model
step, where an anonymous cluster prints `Distributing model … to 1 host(s)`. `.31`, a production
TP=4 rank, was refused as a launch target.

**Two traps the boot exposed.** (1) The rendered command carries **no** `--no-mmap` even though the
llama-cpp flag map has a GB10 default `mmap: false`: that tier is only applied on the command-less
path, so a template command runs llama.cpp's own default (mmap on) — measured only as 11 GiB of
`Cached` after load. (2) The GGUF template preserves reasoning by default and the engine splits it into
`reasoning_content`, so a `max_tokens: 256` explainer probe spent the whole budget thinking and returned
**empty `content` with `finish=length`**. That is a client trap, not a dead serve; budget thinking
explicitly when measuring this arm.

## Declined updates

### Update finding `00da1af53f51` — `WaveCut/Qwen4-35B-A3B-NVFP4-NInfer-all` (declined 2026-12-16)

The `D:newer-quantization` finding proposes swapping the TP=2 SGLang arm's pinned
`nvidia/Qwen4-35B-A3B-NVFP4` for `WaveCut/Qwen4-35B-A3B-NVFP4-NInfer-all`
(HF revision `abc58b15994cf7d84a7d24d226aab4663b2162a9`). It is **not adopted**:

| item | evidence |
|---|---|
| checkpoint format | the Hugging Face API reports `library_name: ninfer`, `base_model: nvidia/Qwen4-35B-A3B-NVFP4`, `base_model_relation: quantized`, license Apache-2.0, and exactly nine siblings: `.gitattributes`, `LICENSE`, `NOTICE`, two `.ninfer` weight files and their `.ninfer.conversion.json` manifests, `README.md`, and `SHA256SUMS`. There is no `config.json`, tokenizer, processor/preprocessor file, safetensors, or index JSON. The conversion manifest embeds text config (`model_type: qwen4_exp_text`) and NInfer artifact objects rather than a standard checkpoint tree. |
| target engine | the repo card's `ninfer-all-only` section says it runs only on NInfer-all (a custom fork of NInfer), not upstream NInfer, via its GitHub releases or the `ghcr.io/iamwavecut/ninfer-all` container. `.ninfer` is that engine's own container format; the documented images stop at `sm_120a`, below the `sm_121a` DGX Spark target this lane serves. |
| runtime support | the sparkrun runtimes are `sglang`, `vllm-distributed`, `vllm-ray`, `trtllm`, `atlas`, `modular-max`, `tokenary`, `llama-cpp`, and `eugr-vllm` (`recipes/MECHANICS.md:193-202`, matching the upstream runtime tree); none is `ninfer`. SGLang's model-loader tree has no `.ninfer` loader (safetensors, GGUF and expert-pack paths only). Registry-wide grep for `ninfer` returns zero matches, and `plugins/` has no NInfer plugin: sparkrun's `RuntimePlugin` extension point exists (see the Aneda runtime), but an NInfer integration would be a separate project, not a quant repin. |
| shipped arm | `recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` runs SGLang on `lmsysorg/sglang:qwen4@sha256:a574b8c4…` with NEXTN MTP and needs config/tokenizer/processor files; the proposed repo carries none of them, so repinning would make the arm unservable. |
| revision pin | the finding carries no resolved 40-character `model_revision`. |
| quantization | the proposal replaces the vendor NVFP4 target on an `nvfp4` SGLang recipe with a different container format that only NInfer-all consumes. |

`recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` is unchanged. An archival
tombstone at [`attic/qwen4/zz-declined-wavecut-qwen4-35b-a3b-nvfp4-ninfer-all.yaml`](../../attic/qwen4/zz-declined-wavecut-qwen4-35b-a3b-nvfp4-ninfer-all.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `be1f705c877d` — `Ryuchen/Qwen4-35B-A3B-NVIDIA-NVFP4-IQ4_NL-Basalt` (declined 2026-12-16)

The `D:newer-quantization` finding proposes replacing the shipped NVFP4 arm's
upstream checkpoint with `Ryuchen/Qwen4-35B-A3B-NVIDIA-NVFP4-IQ4_NL-Basalt`.
It is **not adopted**:

| item | evidence |
|---|---|
| checkpoint format | the Hugging Face repo is a single-file Basalt bundle (`Qwen4-35B-A3B-NVIDIA-NVFP4-IQ4_NL.basalt`, `library_name: basalt`, tags `basalt`/`stralith`) for Stralith or Basalt v0.8.0, with no safetensors shards, `config.json`, tokenizer or processor files; its model card says it cannot be loaded directly by Transformers. |
| runtime support | the pinned `lmsysorg/sglang:qwen4` image has no Basalt/Stralith loader, and no sparkrun runtime or plugin loads `.basalt` files; the shipped recipe's SGLang serve path cannot load it. |
| shipped arm | `recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` serves the upstream `nvidia/Qwen4-35B-A3B-NVFP4` safetensors snapshot with its snapshot pre-exec hook; the conversion is lossy with no measured transfer performance, so repinning would make the arm unservable. |
| revision pin | the finding carries no resolved 40-character `model_revision`. |

`recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` is unchanged. An archival
tombstone at [`attic/qwen4/zz-declined-ryuchen-qwen4-35b-a3b-nvfp4-iq4_nl-basalt.yaml`](../../attic/qwen4/zz-declined-ryuchen-qwen4-35b-a3b-nvfp4-iq4_nl-basalt.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `f7862f0d8a55` — `pefman/qwen4-35b-a3b-nvfp4-v1-phonon` (declined 2026-12-22)

The `D:newer-quantization` finding proposes replacing the shipped NVFP4 arm's upstream checkpoint
with `pefman/qwen4-35b-a3b-nvfp4-v1-phonon` (HF revision
`8b426d112168d3b465f0d27b91af86ded09b5f75`). It is **not adopted**:

| item | evidence |
|---|---|
| checkpoint format | the Hugging Face API reports `library_name: phonon`, the repo is tagged `archived`, and it holds a single 41.75 GiB `qwen4-35b-a3b-nvfp4.phonon` container for the Phonon Rust engine (card says Phonon v1.0.0) with no safetensors shards and no `config.json`, tokenizer or processor/preprocessor files. Its card marks it superseded by `pefman/qwen4-35b-a3b-nvfp4-v2-phonon`, which is also a `.phonon` pack. |
| runtime support | the pinned `lmsysorg/sglang:qwen4` image has no `.phonon` loader, and no sparkrun runtime or plugin loads `.phonon` files; the shipped recipe's SGLang serve path cannot load it. |
| shipped arm | `recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` runs SGLang on `lmsysorg/sglang:qwen4@sha256:a574b8c4…` with NEXTN MTP and needs config/tokenizer/processor files; the proposed repo carries none of them, so repinning would make the arm unservable. |
| revision pin | pinned at `8b426d112168d3b465f0d27b91af86ded09b5f75` (the vendor pin `nvidia/Qwen4-35B-A3B-NVFP4` @ `8e5a3e908c39c939720386f56dccabdcc4da79d1` stays). |

`recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` is unchanged. An archival
tombstone at [`attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v1-phonon.yaml`](../../attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v1-phonon.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding 3dfb731f5d8f — pefman/qwen4-35b-a3b-nvfp4-v2-phonon (declined 2026-12-22)

The `D:newer-quantisation` finding proposes replacing the shipped NVFP4 arm's
upstream checkpoint with `pefman/qwen4-35b-a3b-nvfp4-v2-phonon`
(HF snapshot sha `0de64a1b57d24e47a354ba63039bcf6b6aa242bf`). It is **not adopted**:

| item | evidence |
|---|---|
| format/engine | the Hugging Face repo is public, Apache-2.0, not gated, reports `library_name: phonon`, `base_model: nvidia/Qwen4-35B-A3B-NVFP4` (`base_model_relation: quantized`), and its main tree contains one 33,576,530,432-byte `qwen4-35b-a3b-nvfp4-v2.phonon` container, `config.json` and tokenizer files, with no safetensors shards and none of the processor/preprocessor files the shipped recipe's pre-exec hook syncs (`preprocessor_config.json`, `processor_config.json`, `video_preprocessor_config.json`, `processing_qwen4.py`). Its model card states the `.phonon` container is Phonon-only and cannot be loaded by transformers, llama.cpp or other inference engines; it requires building the separate `pefman/phonon` Rust/CUDA engine from source and running `phonon serve`, requires Blackwell `sm_120`, and is text-only (vision tower dropped). |
| runtime support | the sparkrun runtimes are `sglang`, `vllm-distributed`, `vllm-ray`, `trtllm`, `atlas`, `modular-max`, `tokenary`, `llama-cpp`, and `eugr-vllm`; none is `phonon`. The pinned `lmsysorg/sglang:qwen4@sha256:a574b8c4d271459718a64f9dacd5ba373fcd4e75ee99770abeab4203557eccbd` image has no `.phonon` loader, and sparkrun has no phonon runtime or plugin. |
| shipped arm | `recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` serves `nvidia/Qwen4-35B-A3B-NVFP4` at `model_revision: 8e5a3e908c39c939720386f56dccabdcc4da79d1` with NEXTN MTP and a snapshot pre-exec hook; repinning would make the SGLang NEXTN/vision arm unservable and orphan receipt `rcpt-92a45334c2aa` (stage run `run-35a5723eec49`). |
| revision pin | the finding carries no resolved 40-character `model_revision`; the observed HF snapshot sha `0de64a1b57d24e47a354ba63039bcf6b6aa242bf` is recorded on the tombstone only. |
| license | weights Apache-2.0, engine MIT — recorded, not a blocker. |

`recipes/qwen4/qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` is unchanged and still pins
`nvidia/Qwen4-35B-A3B-NVFP4@8e5a3e908c39c939720386f56dccabdcc4da79d1`. An archival
tombstone at [`attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v2-phonon.yaml`](../../attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v2-phonon.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

## Attic index

Everything below is under [`../../attic/qwen4/`](../../attic/qwen4/) and is the lane's evidence
record: lane state, constraints, guards, measurement histories, negative results and archived arms.
Cite it rather than the lane README for anything historical.

| entry | what it holds / what question it answers |
|---|---|
| [`AGENTS.md`](../../attic/qwen4/AGENTS.md) | The lane's condensed operating guide — mission and current state, where the evidence lives, hard constraints, the parallel workstream plan (W1–W15), coordination protocol, runbook, the traps that cost the most, sprawl policy, the validation ritual, and the recipe-comment evidence moved out of the YAMLs. Its `§N` numbering is kept so `§N` citations still resolve. Ends with the material cut from the lane README on the 2026-10-14 rewrite. |
| [`NOTES.md`](../../attic/qwen4/NOTES.md) | One-page, kept-current state-of-play: the two shipped recipes, the cut evidence, cache hygiene, the re-verified mod chain, open workstreams, the next-cheapest checks, and the do-not-re-derive list. |
| [`SELECTION-RANKING.md`](../../attic/qwen4/SELECTION-RANKING.md) | Tracked snapshot of the 2026-10-10 cross-lane selection-ranking draft plus the 2026-10-11 and 2026-10-14 deltas — how the six qwen4 arms ranked and why the cut kept these two. |
| [`QWEN4-DIAGNOSTICS.md`](../../attic/qwen4/QWEN4-DIAGNOSTICS.md) | The 2026-10-19 root-cause record for the two engine issues the lane had carried as unexplained: the shared-expert `_scale` blocker (`RuntimeError: a Tensor with 51200 elements cannot be converted to Scalar`) and the QSA-prefill CUDA-graph crash — source cites at the image's base commit plus boot evidence, every claim labeled `VERIFIED` or `HYPOTHESIS`. |
| [`ARMS-MANIFEST.md`](../../attic/qwen4/ARMS-MANIFEST.md) | Provenance table for every archived recipe under `arms/` (parent, one-line delta, why archived), grouped in harvest waves. |
| [`arms/`](../../attic/qwen4/arms/) | Every non-production qwen4 recipe (34 YAMLs): the other four cut-window arms (`…-highcon-`, `…-longctx-`, the RadixArk `…-nvfp4-sglang` and its `…-nvidia-sglang` sibling, the solo SGLang `…-solo-sglang`), contributor recipes (`eugr-`, `ursuciprian-`), the cross-runtime `…-vllm` recipe, the two TP=4 labquant arms (the shape is closed as a checkpoint limit — `attic/qwen4/AGENTS.md` §10.8/§10.9), and the `zz-*` instrumented/bisect arms. |
| [`status/`](../../attic/qwen4/status/) | Status memos: `W3-QUALITY-EVAL-PLAN.md` / `W3-QUALITY-EVAL-STATUS.md` (the 38-task battery), `W4-GATE-STATUS.md` (#37111 silent-decode-corruption gate), `W8-UPSTREAM-DRAFTS.md` (unposted upstream drafts), `W14-LABQUANT-5500-MOD-PLAN.md` (the re-pin mod verification). |
| [`profiles/`](../../attic/qwen4/profiles/) | The nine bs / `max_num_seqs` cliff benchmarking profiles archived with the arms on 2026-10-15 (`bs-sweep`, `bs4-only`, `bs8-only`, `bs-order-reverse`, the `bs-cap16`/`cap20`/`cap24` ladders, `bs-cap16-fullcurve`, `lq-bs-sweep-high`) — their per-profile rows are in `ARMS-MANIFEST.md`'s "Benchmarking profiles archived with these arms". |
| [`mods/`](../../attic/qwen4/mods/) | Archived mod variants: `fix-labquant-expert-input-scale/` (the `input_scale` arm, closed negative), `diag-qwen4-unplaced-scales/` (retired 2026-10-21 after its arm booted diag-free), the unused house copy `fix-qwen3.8-flash-next-vllm/` (an `apply-ple-patch.py` wrapper mounted by no recipe anywhere), and `skip-labquant-vision-tower/` (the obsolete vision-tower bypass, kept with the archived arms that name it). |
| [`zz-declined-wavecut-qwen4-35b-a3b-nvfp4-ninfer-all.yaml`](../../attic/qwen4/zz-declined-wavecut-qwen4-35b-a3b-nvfp4-ninfer-all.yaml) | Declined update tombstone for the `.ninfer` repack of `WaveCut/Qwen4-35B-A3B-NVFP4-NInfer-all`, not a runnable arm. |
| [`zz-declined-ryuchen-qwen4-35b-a3b-nvfp4-iq4_nl-basalt.yaml`](../../attic/qwen4/zz-declined-ryuchen-qwen4-35b-a3b-nvfp4-iq4_nl-basalt.yaml) | Declined update tombstone for the Basalt/Stralith single-file conversion of `Ryuchen/Qwen4-35B-A3B-NVIDIA-NVFP4-IQ4_NL-Basalt`, not a runnable arm. |
| [`zz-declined-pefman-qwen4-35b-a3b-nvfp4-v2-phonon.yaml`](../../attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v2-phonon.yaml) | Declined update tombstone for the Phonon-format repack of `pefman/qwen4-35b-a3b-nvfp4-v2-phonon`, not a runnable arm. |
| [`zz-declined-pefman-qwen4-35b-a3b-nvfp4-v1-phonon.yaml`](../../attic/qwen4/zz-declined-pefman-qwen4-35b-a3b-nvfp4-v1-phonon.yaml) | Declined update tombstone for the archived `.phonon` pack of `pefman/qwen4-35b-a3b-nvfp4-v1-phonon` (finding `f7862f0d8a55`), not a runnable arm. |
| [`qwen4-35b-a3b-nvfp4-solo-vllm.yaml`](../../attic/qwen4/qwen4-35b-a3b-nvfp4-solo-vllm.yaml) | Ranked-retirement archive (#1 at base `73b8aba3`, 2026-12-21): the Qwen4-35B-A3B NVFP4 solo vLLM arm, paired with the Muse-Glimmer addition. |

Measured 2026-12-06 for `qwen4-35b-a3b-mxfp4-fp8attn-solo-vllm.yaml` on one DGX Spark (receipt `rcpt-2a3898bc3b81`, run `run-5bc673f3e420`; model revision `63bd878fce33…`, license permissive): healthy boot, OOM clean, TTR 243 s. Decode ladder @ d0, pp 2048, tg 128, n=5 — **C1 49.10 · C2 84.36 · C5 143.23 · C10 135.47 t/s** (prefill 5.7–6.2k t/s through C5, 2.55k at C10). Quick suite `ok`: contract 2/2, bfcl 2/2, needle 2/2 (2k/8k), house 3/4, hard 1/2; the misses are `house_hard_mod` (39 vs 81) and GSM8K (384 vs 512). Two earlier boots were `measured: false` on a bfcl HTTP 400 (missing auto-tool-choice/tool-call-parser); the measured boot resolved it. Not run: the lane's 200-sample hard battery, 32k/128k/262k needle depths, or the full tool-eval suite — treat quality as a smoke pass. The receipt carries no served-footprint or memory-utilization field, so the root row leaves Size/Mem% at `—`. C1 49.1 is just under the 🚀 >50 threshold.

Measured 2026-12-06 from receipt `rcpt-f97375c4fbfe` for `attic/qwen4/qwen4-35b-a3b-nvfp4-solo-vllm.yaml` (model revision `5e97d1942e82…`): boot healthy, `oom_verdict: clean`, TTR 267.8 s; ladder C1 49.21 / C2 88.72 / C5 142.08 / C10 181.53 t/s at d0, pp 2048, tg 128, n=5 per cell. Quality `ok`: contract 2/2, BFCL 2/2, needle 2/2 at 2k/8k, hard 1/2 (GSM8K 384 vs 512), house 2/4 (string reverse and mod-97 misses). The two earlier boots (`rcpt-13673a951d16`, `rcpt-d03552324b76`) were unmeasured because BFCL returned HTTP 400 until the recipe enabled `--enable-auto-tool-choice` and `--tool-call-parser`. C1 49.2 t/s is below the 50 t/s `fast` threshold; no metrics instrumentation is recorded (`metrics_status: {}`), and the receipt carries no served-footprint or `Mem%` field, so those row cells are `—`.

Measured 2026-12-08 for `qwen4-35b-a3b-q4km-mtp-llamacpp.yaml` on one DGX Spark (receipt `rcpt-64c1a5efcc17`, stage run `run-0574e55ca575`; model revision `d41263c4956a…`, license permissive): healthy boot, `oom_verdict: clean`, TTR 69.8 s. Decode ladder @ d0, pp 2048, tg 128, n=5 — **C1 72.29 · C2 106.37 · C5 116.08 · C10 97.96 t/s**. Quick suite `ok`: contract 2/2, bfcl 2/2, needle 2/2 (2k/8k), house 2/4, hard 1/2; the misses are `house_hard_reverse`, `house_hard_mod` and GSM8K (384 vs 512). Two earlier boots were `measured: false` (preflight failure, then boot failure); the third boot measured. No metrics instrumentation is recorded (`metrics_status: {}`), so the cells are uninstrumented. Not run: the lane's 200-sample hard battery, 32k/128k/262k needle depths, or the full tool-eval suite.

Measured 2026-12-08 for `qwen4-35b-a3b-nvfp4-mtp-sglang.yaml`: the arm landed via PR #65 (commits `6127f63` and `f774869`) serving [`RadixArk/Qwen4-35B-A3B-NVFP4`](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4) at `model_revision: 7d83fac3c8f038eebf69d6373e332853fb5001a7` on two DGX Sparks (TP=2) with `lmsysorg/sglang:qwen4@sha256:a574b8c4d271459718a64f9dacd5ba373fcd4e75ee99770abeab4203557eccbd`, `gpu_memory_utilization: 0.65`, NEXTN 3 steps / topk 1 / 4 draft tokens, `--no-ple-offload-embedding`, and `--enable-metrics`/`--enable-cache-report`; both cited receipts record `metrics_status: {}`, so these are healthy-boot checks rather than instrumented measurements. Both two-node boots were healthy and OOM-clean: the canonical 0.65 shape (receipt `rcpt-f95668ac9626`, TTR 687 s) and the duplicate PR #58 variant (receipt `rcpt-a016eb70d494`, TTR 471 s), which also exercised `--linear-attn-verify-backend triton`. The canonical recipe passes no verify-backend flag and keeps the image default, so PR #58 carries documentation only — the stale branch's `ee7b5f2e…` image variant is not merged and must not be re-authored from that branch.

Measured 2026-12-11 for `qwen4-35b-a3b-nvfp4-mtp-sglang.yaml` (receipt `rcpt-92a45334c2aa`, stage run `run-35a5723eec49`): the arm re-pins off the weightless `b5e5f103` stub snapshot to `model_revision: 7d83fac3c8f0…` on two DGX Sparks (TP=2) with `lmsysorg/sglang:qwen4@sha256:a574b8c4…`, NEXTN 3 steps / topk 1 / 4 draft tokens. Boot was healthy, `oom_verdict: clean`, TTR 379.1 s; decode ladder @ d0, pp 2048, tg 128, n=5 — **C1 63.87 · C2 110.36 · C5 200.43 · C10 223.56 t/s**, all cells decode-measurable. The ladder is instrumented (`metrics_status.resolved_pin` present, `pair: null`, no ABBA baseline), so it may be compared only with another instrumented boot of the identical recipe, not with the uninstrumented 35B rows; the C5/C10 prefill figures are a harness artifact and are not reported. Quick suite `ok`: contract 2/2, bfcl 2/2, hard 2/2, needle 2/2 (2k/8k), house 2/4 — the misses are `house_hard_reverse` and `house_hard_mod`. Not run: the lane's 200-sample hard battery, deeper needle depths, or the full tool-eval suite — treat quality as a smoke pass.

Measured 2026-12-13 for `zz-qwen3.8-flash-next-ud-q3k-xl-llamacpp.yaml` (candidate receipt `rcpt-e0f75f22b454`, paired baseline `rcpt-41c44e07c05d`, stage run `run-606adda09d7a`): before consolidation, the `upstream-b80ec40` tag was re-resolved from digest `sha256:54a20333…` to `sha256:e0eb69dc…` and compared ABBA on one DGX Spark (now `ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261208` and `upstream-b80ec40-20261209`) (2 legs per digest, 5 samples per leg). Both boots were healthy and `oom_verdict: clean`; the new digest's TTR was 183.3 s. Decode ladder @ d0, pp 2048, tg 128 — **C1 32.28 · C2 43.39 · C5 42.86 · C10 47.82 t/s** (pp 865 / 833 / 831 / 798 t/s) against the baseline's **32.25 / 43.39 / 42.10 / 47.61 t/s**, inside the 5% equivalence tolerance at every rung. Quick suite is identical on both digests: contract 2/2, bfcl 2/2, hard 2/2, needle 2/2 (2k/8k), house 3/4 (the miss is `house_hard_mod`). Not run: the lane's deep 200-sample hard battery or any 3-bit quant quality study — treat quality as a smoke parity pass.

Measured 2026-12-17 for `qwen4-35b-a3b-nvfp4-dflash2-sglang.yaml` on one DGX Spark (TP=1) from receipt `rcpt-7cd5d9bd4725` (run `run-85de08c1a1f6`): healthy boot, `oom_verdict: clean`, TTR 407.3 s; decode ladder @ d0, pp 2048, tg 128, n=5 per cell — C1 61.13 / C2 94.91 / C5 133.77 / C10 123.76 t/s; repeat receipt `rcpt-17007671e83a` measured 63.20 / 86.61 / 120.01 / 124.01 t/s with TTR 406.3 s. Throughput caveat: the benchmark reported that the DFlash2 repo's tokenizer cannot be loaded without running repo code, so token counts use a gpt2 approximation and streaming token arrival times are interpolated (`return_token_ids=false`); cross-row comparisons are approximate. Quality on the quoted receipt: contract 2/2, BFCL 2/2, needle 2/2, hard 1/2, house 3/4 (repeat hard 2/2, house 2/4). Served `/v1/models` id is `RadixArk/Qwen4-35B-A3B-NVFP4` (target model) with the DFlash2 drafter; server reports `max_model_len: 262144`, not 1M.
