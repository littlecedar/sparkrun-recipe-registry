# Decision lane

Decision models that make classification / routing / judgment calls — **prefill-only scorers, not
chat models** — co-located with the shipped embed + rerank pair on **one** DGX Spark (the lane's
core constraint: nodes are at a premium). The lane keeps one model per size tier — small
(`sol-2b-decision2-gguf-llamacpp`), medium (`clef-flash-decision-sglang`) and large
(`jev-27b-decision-vllm`) — plus the scalar reward scorer `kreflux-reward-9b-decision-vllm`,
the NVFP4 Decision 8B scorer `nemotron-3.5-decision-8b-nvfp4-vllm`
and the unique `timestral-209m-forecast-cpu` forecaster. The
LiquidAI `d1` arms moved to [`recipes/liquidai/`](../liquidai/README.md) on 2026-12-16; this
lane's `/v1/systemone` instrument still measures them. Retired arms and their verdicts are
preserved under [`attic/decision/`](../../attic/decision/) (indexed at the end).

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../../benchmarking/README.md#instrumentation-and-comparability).

## Contents

  - [jev-27b-decision-vllm](#jev-27b-decision-vllm)
  - [kreflux-reward-9b-decision-vllm](#kreflux-reward-9b-decision-vllm)
  - [nemotron-3.5-decision-8b-nvfp4-vllm](#nemotron-35-decision-8b-nvfp4-vllm)
  - [clef-flash-decision-sglang](#clef-flash-decision-sglang)
  - [sol-2b-decision2-gguf-llamacpp](#sol-2b-decision2-gguf-llamacpp)
  - [timestral-209m-forecast-cpu](#timestral-209m-forecast-cpu)
- [Operating constraints](#operating-constraints)
  - [Served-id caveat](#served-id-caveat)
  - [Co-location budget](#co-location-budget)
- [The clef + Kai ensemble](#the-clef--kai-ensemble)
  - [Reproduce it](#reproduce-it)
- [A req/s ladder, not a t/s ladder](#a-reqs-ladder-not-a-ts-ladder)
  - [Concurrency ladder](#concurrency-ladder)
- [Attic index](#attic-index)

### jev-27b-decision-vllm

| field | value |
|---|---|
| repo id | [`autotrust/JEV-27B`][jev27] (pinned `14b42526`), + the `jev-decision` LoRA (rank 16); Apache-2.0 |
| recipe | [`jev-27b-decision-vllm.yaml`](jev-27b-decision-vllm.yaml) — vLLM, TP=1, solo node |
| accuracy | `—` — no receipt yet; the same Typed Decisions instrument over `/v1/completions` applies |
| size | 52 GB (bf16 27B student + LoRA); solo only (no room beside the embed + rerank caps) |
| API | `/v1/completions` — SystemOne-shaped scoring (`logprobs` + top-level `allowed_token_ids`, `--logprobs-mode processed_logprobs --enable-lora`), one request per question |
| TP | 1 |
| flags | 🚮 classifier |
| status | **NOT YET MEASURED** — the earlier boot failed before `gpu_memory_utilization: 0.85` fixed the device-memory bound; no receipt yet |

### kreflux-reward-9b-decision-vllm

| field | value |
|---|---|
| repo id | [`Kreflux-AI/Kreflux-Reward-9B`](https://huggingface.co/Kreflux-AI/Kreflux-Reward-9B) (pinned `7ef8e86f`) |
| recipe | [`kreflux-reward-9b-decision-vllm.yaml`](kreflux-reward-9b-decision-vllm.yaml) — vLLM, TP=1, solo node |
| accuracy | `—` — no receipt yet |
| size | 9B bf16 scalar reward model (Qwen3_5ForSequenceClassification) |
| API | pooling reward scorer (`--runner pooling --convert classify`), scalar scores, no chat endpoint → `readiness: inference: false`, port + `/health` only |
| TP | 1 |
| flags | 🚮 classifier |
| status | **NOT YET BOOT-VERIFIED** — recipe authored to replace the rejected `--task reward` flag |

### nemotron-3.5-decision-8b-nvfp4-vllm

| field | value |
|---|---|
| repo id | [`nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4`](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4) (pinned `ef1a265d`) — OpenMDW-1.1 |
| recipe | [`nemotron-3.5-decision-8b-nvfp4-vllm.yaml`](nemotron-3.5-decision-8b-nvfp4-vllm.yaml) — vLLM, TP=1, solo node or co-located at util 0.15 |
| accuracy | `—` — no receipt yet |
| size | 8B NVFP4, ~6.6 GiB weights; no KV cache (prefill-only, single-read window 32,767 tokens) |
| API | `/v1/systemone` (per-option probabilities; this vLLM build also exposes `/v1/decisions`), no chat endpoint → `readiness: inference: false`, port + `/health` only |
| TP | 1 |
| flags | 🚮 classifier |
| status | **NOT YET BOOT-VERIFIED** — authored at `gpu_memory_utilization: 0.15` to colocate with the shipped embed + rerank pair; the tools leg is re-run after boot, and an HTTP 400 there is a client flag mismatch (`--enable-auto-tool-choice` / `--tool-call-parser`), not a model failure |

### clef-flash-decision-sglang

| field | value |
|---|---|
| repo id | [`Cloudflare/clef-flash`][clef] (pinned `fb4417d3`) |
| accuracy | **70.3%** (1406/2000), ★★ — the lane's accuracy leader |
| size | 19 GB (4 shards 18.82 GB + `joint_head` 0.244 GB); vendor 41 GB VRAM at 64k ctx |
| API | `/v1/systemone` (choice / noul / score, calibrated probabilities, no text generation; multimodal text/JSON/images/video). No chat endpoint → `readiness: inference: false`, port + `/health` only (port 8020; embed 8010, rerank 8011). |
| TP | 1 |
| flags | 🤏 smol · 🚮 classifier |
| status | **BOOT-VERIFIED 2026-10-11** |

### sol-2b-decision2-gguf-llamacpp

| field | value |
|---|---|
| repo id | `vllm-sr/Decision-2.0-Sol-2B-GGUF` — `Decision-2.0-Sol-2B-Q8_0.gguf`, 2,020,436,832 B (the vendor's own GGUF of the CPU arm's checkpoint; BF16 and Q4_K_M also published) |
| recipe | [`sol-2b-decision2-gguf-llamacpp.yaml`](sol-2b-decision2-gguf-llamacpp.yaml) — llama.cpp, TP=1, one node |
| image | `ghcr.io/littlecedar/littlecedar-llamacpp:decision2-3c64a58-cu135@sha256:8a7da419…` — the CUDA 13.5.0 rebuild (2026-12-08) of `Xunzhuo/llama.cpp@3c64a581`, the `decision2-gguf` branch tip, via `.github/workflows/llamacpp-engine.yml`, source build vendored as [`Dockerfile.llama-cpp-decision2`](Dockerfile.llama-cpp-decision2). The previous pin was the retired Docker Hub `decision2` image `:c9f5974@sha256:b4808c9a…` (published docker.io/arm64 2026-10-20; local id `sha256:1bb250bf…`, 2.68 GB) built from `c9f597487` on the CUDA 13.0.1 devel/runtime pair, and the measured rows below are that build's |
| engine | `llama-server --version` → `0.6.0-dev (build 11508, commit c9f597487)`, GNU 13.3.0 aarch64, on the c9f5974 build |
| accuracy | **55.0 % (1101/2000), ★★** — KL(gold‖pred) 0.351, Brier 0.189, ECE 0.054, **0 decision errors** |
| API | `/v1/systemone` (typed decision: CHOICE / SCORE / NOUL, one forward pass per case, no generated tokens), **GPU** |
| status | **BOOT-VERIFIED 2026-10-20** on the previous c9f5974 image — launched by `sparkrun run` on the digest-pinned image and re-scored on that boot: **55.0 % (1101/2000)**, identical to the manual boot. The 2026-12-08 3c64a58 rebuild is re-pinned; its boot receipt is the Phase D verification boot |

**It reproduces the CPU arm, and that is the point of the route.** On the same instrument
(`uvx tool-eval-bench@2.8.0 --decision-bench-only`, 400 cases / 2,000 decisions) the GGUF arm scores
**55.0 % (1101/2000)** against `sol-2b-decision-vllm-srun`'s **55.0 % (1100/2000)** — one decision
apart — with KL 0.351 vs 0.352, Brier 0.189 vs 0.190 and ECE 0.054 vs 0.058. Per type here: `noul`
65.7 % (394/600), `choice` 49.8 % (299/600), `score` 51.0 % (408/800). The difference is cost, not
accuracy: **79.9 s total and p50 195.3 ms / p95 269.8 ms per case** on the GB10 against the CPU arm's
**5,670 s (94.5 min) at p50 15.0 s** — ≈71× the pass and ≈77× the per-case latency.

The recipe carries the vendor's run line (`llama-server -hf …:Q8_0 --embeddings --pooling none
-c 8192 -b 8192 -ub 8192 -np 1`) with sparkrun's host/port/alias and `{served_model_name}`, and it
renders exactly that. **Mount caveat for a manual boot:** the HF cache's `snapshots/…Q8_0.gguf` is a
symlink into `blobs/` (itself a second-level symlink), so mounting the snapshot dir yields a dangling
path and the server dies with `failed to open GGUF file`; mount the repo root (or a plain
`hf download --local-dir` copy) instead. That was the only boot failure this arm produced.

**Publishing:** the image was built on `.34`, then `docker save | docker load` on the head and pushed
from there (the head holds the `docker.io` credential; the nodes do not), which is what produced the
`sha256:b4808c9a…` digest the recipe pinned before the 2026-12-08 rebuild. The head's loaded id equals the node's build id
(`sha256:1bb250bf…`), so the digest pins the same content that was measured.

**The sparkrun launch reproduces the measurement.** `sparkrun run` on this recipe pulled the published
digest, came up in **26.8 s** (port open 0.7 s, health 0.0 s afterwards), served
`vllm-sr/Decision-2.0-Sol-2B-Q8_0`, and the same instrument scored **55.0 % (1101/2000)**, KL 0.351,
Brier 0.189, ECE 0.054 over **80.5 s** — decision-for-decision the manual boot's result, so the recipe
(not just the image) is the verified artifact. Receipt `~/benchmarks/sol2b-recipe-20261020/`.

`-np 1` is the vendor's slot count, so the ladder above c1 queues rather than batches — and that is
exactly what it measures: **c1 5.228 / c2 5.439 / c5 5.422 / c10 5.413 req/s** (26.14 / 27.20 / 27.11 /
27.06 decisions/s) with p50 latency **193.0 → 375.8 → 955.0 → 1941.3 ms** and every cell clean
(2,000/2,000 requests, 10,000/10,000 decisions, five runs each, `tools/decision-ladder.py --runs 5`).
Throughput is flat from c1 to c10 while latency scales with offered concurrency: one slot, a queue, no
batching — the same shape the CPU arms show for a different reason. Receipt
`~/benchmarks/sol2b-20261020/` (`teb-decision.log`, `runs/2026/10/*.md`, `build.log`, `build2.log`,
`ladder.log`, `ladder.json`).

Third ladder pass (2026-10-26, spares-lane, `.30`, pool-era route): **c1 5.199 / c2 5.581 / c5 5.570 /
c10 5.552 req/s** — the three-boot spread across 2026-10-20 (`.34`-era, `--runs 5`), the b2 pass
(`.35`) and this `.30` pass is ≤ 2.9 % on every cell, and the flat queues-does-not-batch shape
reproduces on a second node. Receipt `~/benchmarks/spares-20261026/sol2b-b3/RECEIPT.md`.

### timestral-209m-forecast-cpu

| field | value |
|---|---|
| repo id | [`mistralai/Timestral-209M`][timestral] (pinned `9874d252`) — the largest of the four-width zero-shot probabilistic forecasting family; 209,312,256 params, 837.3 MB F32 |
| instrument | `tools/forecast-fixtures.py` (six synthesized series) scored by `tools/forecast-bench.py` (mean CRPS from the 21-quantile grid, MASE vs seasonal-naive, PICP80, the quantile-ordering hard fail) — the registry had no probabilistic-forecast instrument, so this one was pre-registered for the arm |
| measured (2026-10-25, `.30` CPU, taskset 0-4,10-14) | load **1.9 s**, peak RSS **2.26 GiB**; per-forecast wall 1.18–1.44 s at the 4,096-step context / h=96 (bivariate+covariate 2.38 s); **no hard fails** — all six 21-quantile grids monotone; **CRPS beats the seasonal-naive MAE on every series** (walk 2.2306 vs analytic-oracle 2.4653, inside the stated sanity band) |
| API | `POST /forecast` (21 quantiles per step) behind the `runtime: vllm` launcher contract — no engine serves this checkpoint; the lane mod stages the upstream `timestral` pip runtime (`git+https://github.com/mistralai/timestral@a534bdbd`) plus torch's aarch64 wheel into a venv, and the command runs the mod's stdlib `forecast_server.py` (a bash-builtin `kill` shim prepends, as in the pyannote CPU serve) |
| TP | 1 (CPU only, no GPU) |
| flags | 🤏 smol · 🖥 cpu |
| license | code Apache-2.0; **weights Modified MIT** whose condition 2 withholds every right above USD $20M global consolidated monthly revenue — banner accepted by the owner (recorded 2026-10-22) and quoted in the recipe; Mistral AI sells commercial licenses above the cap |
| status | **SHIPPED 2026-10-25** — every pre-registered runtime cell passed at first run |

Receipt: `~/benchmarks/tp4-lane-20261024/timestral/REPORT.md` (fixture hash + scorer
version, per-cell JSON, coverage table). The mod lives at
[`recipes/decision/mods/timestral-forecast-server`](mods/timestral-forecast-server).

## Operating constraints

### Served-id caveat

sparkrun rebinds every `{model}` occurrence to the prepared snapshot path on a real launch (`-n`
still prints the repo id), so an arm that shipped `--served-model-name {model}` advertised the
cache path as its model id. clef-flash declares `served_model_name: Cloudflare/clef-flash` and
passes `--served-model-name {served_model_name}` (fixed 2026-10-13); the llama.cpp arms name
their served id explicitly. Clients use the repo id.

### Co-location budget

Co-location with the shipped embed + rerank 2B pair (and, measured 2026-10-19, the media lane's
CPU TTS arm) on ONE GB10 node is the lane's core constraint. The caps are absolute device caps
that must SUM, and the pair's measured hold is 74 GiB — 66.93 GiB of caps plus ~7 GiB of
CUDA/b12x kernel memory — so a third engine starts with **~42 GiB free (0.345)**, not the
54.76 GiB the cap arithmetic suggests (measured 2026-10-19 on `.34`: idle 3 GiB used; pair up
77 used / 42 free; the nominal computation in
`attic/decision/DECISION-MODELS-RESEARCH.md` §3 is a floor, not the runtime figure).
clef-flash at the vendor's 41 GB still needs the embed/rerank caps lowered to ~0.15/0.18
first, a cap-bookkeeping decision rather than a memory wall; `jev-27b-decision-vllm` is solo
only (52 GB of bf16 weights leave no room beside the pair); the kept `sol-2b-decision2-gguf`
and `timestral-209m-forecast-cpu` arms are CPU serves; `nemotron-3.5-decision-8b-nvfp4-vllm`
caps at 0.15 (~17 GiB device) and fits the pair's ~42 GiB residual. The media lane's Kokoro-82M costs
**1.55 GiB** of the residual (measured 2026-10-19 — the 0.305 GiB figure is weights only, not
the process). Cores: embed pins 5-9 and rerank 15-19 (the X925 cluster), so clef-flash and the
CPU arms pin 0-4,10-14 (A725) to keep the tenants from contending.

## The clef + Kai ensemble

**Historical (Kai-0.6B retired to `attic/decision/` 2026-12-16).** The measurements below were
taken against the retired Kai arm; the pooling tools remain in `tools/`.

Co-serving the lane's accuracy leader with its smallest CPU arm and **pooling their answers**
lifts accuracy a little, and the gain is reproducible across sessions, not a one-off analysis.
The rule is an equal-weight **linear mean** of the two models' per-question distributions,
renormalised, scored by `argmax(pooled) == gold` — a client-side rule, not a different server.

| scorer | accuracy | KL(gold‖pred) | Brier |
|---|---:|---:|---:|
| clef-flash alone (GPU) | 70.3% (1406/2000) | 0.209 | 0.111 |
| Kai-0.6B alone (CPU) | 47.5% (950/2000) | 0.362 | 0.198 |
| **ensemble (linear mean)** | **71.6% (1432/2000)** | 0.196 | 0.098 |
| ensemble (log-linear) | 71.3% (1427/2000) | 0.168 | 0.086 |

Ensemble vs clef alone: **+63 / −37 discordant decisions, exact two-sided McNemar p = 0.012**
(small but real; the 2026-10-13 probe put a case-level bootstrap 95% CI of **[0.35, 2.20]** on
the +1.3 pt delta, and this run repeats the same discordant split exactly). The gain is
concentrated in the `score` kind (+2.6 pts). The log-linear (geometric-mean) pool trades ~0.3 pt
of accuracy for a larger calibration gain (KL −20%, Brier −22% vs clef alone).

Per kind (noul 600 / choice 600 / score 800): clef 81.5 / 70.3 / 61.9, Kai 62.8 / 42.5 / 39.8,
ensemble-linear 81.8 / 70.8 / 64.5.

*Measured 2026-10-15 on `.34`, both arms booted fresh for this run — the table is that run.* It
reproduces the 2026-10-13 probe's headline exactly (71.6%, +63/−37, p = 0.012): clef's own
report is identical decision-for-decision (1406/2000) and the ensemble's is too (1432/2000),
while **Kai's differs by one decision** (950 vs 949/2000; its `choice` kind 42.5% vs 42.3%) —
the same ±1–3-decision variance that batch composition produces elsewhere in this lane (the
C2/C5/C10 passes below swing 1404–1407/2000), not a configuration difference. The gain is
**pairing-specific**: clef + Sol-2B is a net loss (69.9%) and a 3-way pool dilutes (69.6%) —
Kai is the more complementary partner (argmax agreement with clef 46.3% vs Sol's 58.7%), so
this is not a property of "GPU + CPU" as such.*

### Reproduce it

Two boots, two instrument passes, one pooling command — nothing hidden:

```bash
sparkrun run recipes/decision/clef-flash-decision-sglang.yaml -H <node>        # GPU arm, :8020
sparkrun run attic/decision/kai-0.6b-decision-vllm-srun.yaml -H <node>         # CPU arm, :8000 (retired)
uvx tool-eval-bench@2.8.0 --base-url http://<node>:8020 --decision-bench-only  # -> report A (82 s on a GB10)
uvx tool-eval-bench@2.8.0 --base-url http://<node>:8000 --decision-bench-only  # -> report B (~35 min, CPU)
python3 tools/decision-tandem.py <report A> <report B> --a-name clef --b-name kai
```

`decision-tandem.py` parses each report's `### Full Trace` section (the durable artifact the
instrument writes), pools the per-question distributions and prints the table above with its
McNemar test; `--json` writes the machine-readable result. Both arms must speak
`/v1/systemone` so their option spaces match — JEV-9B does not (one `/v1/completions` request
per question) and is not poolable, which is why it is absent here.

Or **serve** the ensemble as one endpoint and let the instrument score it in a single pass:

```bash
python3 tools/decision-ensemble.py --a http://<node>:8020 --b http://<node>:8000 \
    --a-model Cloudflare/clef-flash --b-model vllm-sr/Decision-2.0-Kai-0.6B --port 8021
uvx tool-eval-bench@2.8.0 --base-url http://<node>:8021 --decision-bench-only
```

The proxy is the reference implementation of the rule for a client that would rather not
implement it (mean-then-argmax vs argmax-then-vote, tie-breaks and dropped labels are all ways
to get a different number from the same two models): it imports `decision-tandem.py`'s
`linear` / `normalise` / `argmax`, so the served ensemble and the analysed ensemble cannot
drift apart, and it answers the same wire shape both members answer. A member that is down is
a 502 (`/health` 503), never a silenced half-answer. It also advertises **one** model id
(`/v1/models`): a merged list from both members reads as an ambiguous choice to a
model-auto-detecting client, and an interactive client (tool-eval-bench v2.8.0) will sit in a
`Select model [1-2]:` prompt instead of running.

Its **rate is the pool's, not a member's**: a pooled request costs `max(member)` latency, so
the served ensemble runs at the CPU arm's pace — 0.192 req/s, p50 5.2 s on a 20-case prefix at
c1, measured 2026-10-15 behind Kai — where clef alone serves 4.9 req/s. The ensemble buys
accuracy, not speed (and the ladder numbers in the next section are per-arm, booted solo;
they are not the ensemble's).

The served end-to-end pass (2026-10-15, full 400 cases through `:8021` with both members
co-resident) scores **71.7% (1433/2000)** — one decision above the offline pooled 71.6%,
because one pooled question is an exact tie (`security_incidents_000055` severity, 0.28/0.28)
and the instrument breaks ties by first-listed option where `decision-tandem.py` breaks by
greater label. Served and offline otherwise agree on the argmax label at 1999/2000 and on the
distributions to ≤ 5·10⁻⁴ (`logs/proxy-teb-r2.log`, `reports/ensemble-served-c1.md`; a
15-question spot-check against the two members' own live answers is `0` mismatches in
`logs/proxy-correctness.log`).

**Why there is no ensemble recipe, and no `benchmarking/` profile.** A `sparkrun` recipe serves
**one** model per launch (`model:` + one `command:`; a recipe's `containers:` key is its image
*staging* list, not a serve composition), so a two-model ensemble has no recipe shape — the
lane's pair already ships as the two recipes above and the ensemble is the client rule plus the
proxy. A benchmarking profile cannot carry it either: both registered frameworks drive
`/chat/completions`, and a profile naming this lane's real instrument
(`args: {ref: v2.8.0, decision_bench_only: true}`) is *refused before the run starts* —
verified 2026-10-15, `sparkrun benchmark tools <recipe> --profile <that profile> -n` →
`BenchmarkError: tool-eval-bench modes do not provide scheduled JSON artifacts` (the plugin's
`_NO_ARTIFACT_MODES`; log: `logs/profile-refusal.log` in the receipt below). Reproducing this
lane is therefore the command block above plus the two tools, not a profile file.

Receipts (2026-10-15, `.34`): `~/benchmarks/decision-ensemble-20261015/` —
`reports/clef-alone-c1.md` and `reports/kai-alone-c1.md` (the two `### Full Trace` reports),
`ensemble.json` (the pooling result), `logs/ensemble-pool.log`, `logs/kai-teb-c1.log`, the
launch logs, and `runbooks/` (the three measurement scripts as run). The 2026-10-13 probe's
report, pairing study and co-serve contention finding are archived in
[`attic/decision/AGENTS.md`](../../attic/decision/AGENTS.md) §"CPU+GPU tandem probe
(2026-10-13)", receipts `~/benchmarks/decision-tandem-20261013/`.

## A `req/s` ladder, not a `t/s` ladder

**Historical note:** tables below include cells for arms since retired to `attic/decision/` (Kai, Sol,
JEV-9B, Nox); kept-arm cells are in the root README and arm sections.

The registry index's C1/C2/C5/C10 columns are decode `t/s`. **No arm in this lane has a decode
rate to report** — a decision model answers a prefill-only `/v1/systemone` (or
`/v1/completions`) request and emits no tokens — which is why the index's decision table heads
those columns `req/s`. Read that unit against the arm's own request shape: a "req" is one
`/v1/systemone` **case** (all five questions in one forward pass) for clef/Sol, and one
`/v1/completions` **question** for JEV-9B (retired). The granularities are not interchangeable:
clef's C1 of 4.9 req/s is 24.5 decisions/s, while JEV's 7.6 req/s is 7.6 decisions/s.

The instrument's own concurrency knob (`--decision-bench-only --parallel N`: the same 400-case
pass with N requests in flight) and this repo's `tools/decision-ladder.py` (replaying the
vendored split) agree within 1% at every level on clef, so the shape below is not a harness
artifact:

| arm / measurement | c1 | c2 | c5 | c10 |
|---|---:|---:|---:|---:|
| clef-flash (GPU) — `req/s`, full 400-case split, instrument | 4.87 | 5.10 | 5.16 | 5.48 |
| clef-flash (GPU) — `req/s`, stride-4 slice (100 cases), harness | 4.89 | 5.11 | 5.16 | 5.51 |
| clef-flash (GPU) — p50 per request, instrument | 206 ms | 393 ms | 966 ms | 1823 ms |
| Kai-0.6B (CPU) — `req/s`, stride-4 slice, harness | 0.187 | 0.186 | 0.156 | 0.128 |
| Kai-0.6B (CPU) — p50 per request, harness | 5.70 s | 11.6 s | 30.5 s | 82.1 s |

**Both arms are serial, and the CPU arm is worse than serial under load.** clef gains 13% of
throughput at 10× concurrency while its per-request p50 inflates 8.8×: the extra requests
queue, they do not batch (each case is ~870 input tokens on the `/v1/systemone` path, not the
generation path). Kai *loses* 32% of throughput at c10 while its p50 inflates 14×: on five
pinned A725 cores, offered concurrency buys nothing and costs latency. Whether the GPU arm's
serialization is a scheduler limit, a lock inside the joint schema head, or a
`max_running_requests`-style default **is not isolated here** — what is measured is that it
does not scale.

That is the honest close for this lane's C2/C5/C10 cells: the ladder exists and is
flat-to-negative, so the columns can carry the measured `req/s` above (with the unit and the
flatness stated) or stay `—` — but a `t/s`-shaped number here would be a category error.
Sol-2B is not ladded (the same `vllm-srun` CPU shape as Kai, so Kai's row is its shape), so its
cells stay `—`.

**JEV-9B has now been ladded (2026-10-30, `.35`, `--api completions` + the adapter's
`decision_head.json`, `--limit 100`, one pass)** — the first run of a harness line that had
been documented here but never executed. On the JEV path one **request is one question**, so 100
cases × 5 questions = **500 requests per cell**:

| JEV-9B (GPU) | c1 | c2 | c5 | c10 |
|---|---:|---:|---:|---:|
| `req/s` (= decisions/s) | 9.29 | 10.11 | 20.34 | 21.19 |
| p50 per question | 108 ms | 201 ms | 246 ms | 471 ms |

Clean at every level (500/500 responses, 500/500 decisions, `errors: {}`). **It does not serialize.**
Throughput rises 2.28× from c1 to c10 while p50 inflates 4.35× — a strictly single-slot server would
hold throughput flat and inflate latency exactly linearly, and this arm does neither. So requests do
overlap on the GPU, just at sublinear efficiency: each doubling of offered concurrency buys less
throughput than the last while latency keeps climbing. That is a **different mechanism** from the
CPU arms above, which *lose* throughput under load (Kai −32 % at c10); it is not the same shape.
Receipt: `~/benchmarks/tp12-20261030/jev-9b-decision-vllm/REPORT.md`.

**clef now carries the same campaign ladder (2026-11-03, tp12, `.30`, `tools/decision-ladder.py`,
`/v1/systemone`, first 100 cases of the split, one pass)** — one request is one question and five
decisions, so 100 requests = 500 decisions per cell:

| clef (GPU) | c1 | c2 | c5 | c10 |
|---|---:|---:|---:|---:|
| `req/s` | 5.73 | 5.97 | 5.81 | 6.42 |
| `decisions/s` | 28.6 | 29.9 | 29.1 | 32.1 |
| p50 per request | 174 ms | 331 ms | 820 ms | 1,552 ms |

Clean every level (100/100 responses, 500/500 decisions each). **It does not serialize either**,
and more sharply than JEV-9B: 10× offered concurrency buys 1.12× throughput for 8.9× p50.
Receipt `~/benchmarks/tp12-20261103/clef-flash-decision-sglang/` (`ladder.json`,
`teb-decision.log`; house: n/a for a decision arm, the decision bench is its accuracy instrument).

**Re-measure at the repinned checkpoint (2026-12-02, idle-fill, `.34`, `tools/decision-ladder.py`,
`/v1/systemone`, first 100 cases of the split, one pass)** — same shape, `model_revision`
`fb4417d3`:

| clef (GPU) | c1 | c2 | c5 | c10 |
|---|---:|---:|---:|---:|
| `req/s` | 5.88 | 6.06 | 6.00 | 6.62 |
| `decisions/s` | 29.4 | 30.3 | 30.0 | 33.1 |
| p50 per request | 170 ms | 321 ms | 795 ms | 1,506 ms |

Clean every level (100/100 responses, 500/500 decisions, `errors: {}`), reproducing the
2026-11-03 cells within noise, and the decision bench re-scores **70.3% (1406/2000)**, KL 0.209 ·
Brier 0.111 · ECE 0.016 — the `8b2e5fd1` accuracy holds through the docs-only repin. Receipt
`~/benchmarks/fill-20261202/clef-flash-decision-sglang/` (`ladder.json`, `teb-decision.log`).

Ladders taken 2026-10-15 on `.34` with the arms booted solo, each level a **single** closed-loop
pass (offer N, count completions; `--runs 1`, which was the only mode then and is no longer the
default):

```bash
# this repo's harness (any /v1/systemone arm); --model is required by the servers
python3 tools/decision-ladder.py --base-url http://<node>:8020 --model Cloudflare/clef-flash \
    --cases <vendored test split>.jsonl --concurrency 1,2,5,10 --runs 1 --json ladder.json
# or the instrument's own knob, on the same 400-case pass the scores come from:
uvx tool-eval-bench@2.8.0 --base-url http://<node>:8020 --decision-bench-only --parallel 10
```

The case file is the instrument's *own* vendored split — `tool_eval_bench/plugins/decision/
vendor/typed_decisions/test.jsonl.gz` in its uvx cache, `gzip -dc`'d to jsonl — and the
extracted file's sha256 is `78a228c8…`, exactly the `jsonl_sha256` recorded in that vendor
directory's `manifest.json`, so a replay is provably the same 400 cases the scores are taken
on (the receipt keeps the file beside `cases/SHA256SUMS`).

clef is ladded on both the full split and the stride-4 slice — the slice is 25 cases from each
of the four workflows, chosen because Kai cannot afford 4 × 400 requests at 5.7 s each — and
the two agree (harness c1: 4.84 req/s on the full 400 cases vs 4.89 on the slice; the
instrument's own full-split pass: 4.87), so the slice is representative. Receipts:
`~/benchmarks/decision-ensemble-20261015/` (`ladder-clef-stride4.json`,
`ladder-clef-full-c1.json`, `ladder-kai-stride4.json`, `logs/clef-teb-c*.log`,
`logs/kai-ladder-stride4.log`, `cases/SHA256SUMS`).

### Concurrency ladder

The `req/s` figures above have two instruments behind them and only one of them is concurrent.
The lane's **published rate** is `tool-eval-bench --decision-bench-only`: a *serial* pass (one
request out, the next in) unless it is given `--parallel N`, so by default it measures what one
client sees, not what the arm can serve. **C2/C5/C10 need a concurrent harness** —
[`tools/decision-ladder.py`](../../tools/decision-ladder.py) — which offers a fixed concurrency
against the same vendored split and records a cell only when that cell was verified.

```bash
# /v1/systemone arms (clef, Kai, Sol): c 1/2/5/10, five passes per cell (the 5-run convention)
python3 tools/decision-ladder.py --base-url http://<node>:8020 \
    --model Cloudflare/clef-flash --cases <vendored test split>.jsonl \
    --concurrency 1,2,5,10 --runs 5 --json ladder.json
# JEV-9B: one request per question, on the card's /v1/completions contract
python3 tools/decision-ladder.py --base-url http://<node>:8000 --api completions \
    --decision-head ~/benchmarks/jev-card/adapter_vllm/decision_head.json \
    --model autotrust/JEV-9B --cases <vendored test split>.jsonl --json jev-ladder.json
```

Per cell it reports `req/s`, aggregate `decisions/s`, the per-request `decisions/s` at that
cell's median latency, TTFT p50/p95, and decisions returned against decisions asked for. A cell
carrying a 4xx, a truncated or unparseable body, a short answer, or zero decisions is printed
**FAILED** and the run exits 1: a rate over the survivors is not the endpoint's rate.
Requests per cell are `--runs × cases` (`× questions` on the JEV path), times the levels, so a CPU
arm that cannot afford the full split cuts the slice (`--limit`, or a stride file used for every
arm) rather than the passes.

**The image arm's `—` is not a missing measurement.** The media lane's
[`qwen-image-2.1-turbo-7b-bf16-diffusers-script`](../media/README.md#qwen-image-21-turbo-7b-bf16-diffusers-script)
is a diffusers script launcher serving `POST /generate`, not an OpenAI-compatible endpoint: one image
per request and **one request at a time** — the denoise loop sits behind a single lock
([`mods/qwen-image-2.1-turbo-launcher`](../media/mods/qwen-image-2.1-turbo-launcher/README.md)).
A ladder there would time its own queue, so its C2/C5/C10 cells stay `—` by design.

## Attic index

Files under [`attic/decision/`](../../attic/decision/):
| file | what it holds |
|---|---|
| [`DECISION-MODELS-RESEARCH.md`](../../attic/decision/DECISION-MODELS-RESEARCH.md) | The 2026-10-11 read-only candidate research: both owner leads resolved, the 8-model shortlist, the one-node co-location budget math, the recommended first recipes, and the cross-cutting facts the recipes must handle. |
| [`AGENTS.md`](../../attic/decision/AGENTS.md) | Archived lane notes moved out of this README (2026-10-14): the verified surfaces, the JEV-9B and clef-flash official scores, the Kai/Sol `vllm-srun` arms record, the CPU+GPU tandem probe, "what these models are", and the archive of `#` comments removed from the recipes. Extended 2026-10-15 with §"Ensemble productized, and the req/s ladder": the fresh-boot reproduction, the served-ensemble proxy, the ladder numbers, the profile-refusal mechanism and the re-pull cost. Extended 2026-10-18 with §"kev-0.8b and d3-edge (2026-10-18)": the `/health`-gate and golden-tolerance mechanisms, cited to source. |
| [`ARMS-MANIFEST.md`](../../attic/decision/ARMS-MANIFEST.md) | Operator-selection retirements (2026-12-16): the eight recipes axed and their measured verdicts/receipts, kept alongside the `attic/decision/` recipe copies. |
| [`jev-9b-decision-vllm.yaml`](../../attic/decision/jev-9b-decision-vllm.yaml) | Archived arm (retired 2026-12-16) — 9B medium, **67.0% (1340/2000)**, 18.4 GB; receipt `~/benchmarks/jev-decision-20261012/`. |
| [`zz-jev-9b-decision-coloc-vllm.yaml`](../../attic/decision/zz-jev-9b-decision-coloc-vllm.yaml) | Archived probe (retired 2026-12-16) — non-shippable co-location probe of JEV-9B at `gpu_memory_utilization: 0.20`; receipt `~/benchmarks/embed-colocation-20261018/REPORT.md`. |
| [`kai-0.6b-decision-vllm-srun.yaml`](../../attic/decision/kai-0.6b-decision-vllm-srun.yaml) | Archived arm (retired 2026-12-16) — 0.6B small CPU, **47.5% (949/2000)**, p50 5.70 s/request; receipt `~/benchmarks/kai-sol-20261012/`. |
| [`kev-0.8b-decision-serve.yaml`](../../attic/decision/kev-0.8b-decision-serve.yaml) | Archived arm (retired 2026-12-16) — 0.8B small CPU, **46.0% (919/2000)**, launch gate blocked (no `/health`); receipt `~/benchmarks/decision-arms2-20261018/`. |
| [`laya-decision-serve.yaml`](../../attic/decision/laya-decision-serve.yaml) | Archived arm (retired 2026-12-16) — 421M small CPU, **36.1% (723/2000)**, p50 4,290 ms/request; receipt `~/benchmarks/decision-arms2-20261018/`. |
| [`d3-edge-decision-vllm-srun.yaml`](../../attic/decision/d3-edge-decision-vllm-srun.yaml) | Archived arm (retired 2026-12-16) — 594M CPU, **unmeasured, never booted** (offline loader + aarch64 golden divergence); receipt `~/benchmarks/decision-arms2-20261018/`. |
| [`nox-4b-decision-vllm-srun.yaml`](../../attic/decision/nox-4b-decision-vllm-srun.yaml) | Archived arm (retired 2026-12-16) — 4.2B medium CPU, **67.8% (1356/2000)** at 0.044 req/s (3.91 h pass); receipt `~/benchmarks/nox4b-20261021/`. |
| [`sol-2b-decision-vllm-srun.yaml`](../../attic/decision/sol-2b-decision-vllm-srun.yaml) | Archived arm (retired 2026-12-16) — 1.88B small CPU sibling of the kept Sol-2B Q8_0 GGUF arm, **55.0% (1100/2000)** at p50 15 s; receipt `~/benchmarks/kai-sol-20261012/`. |

[jev27]: https://huggingface.co/autotrust/JEV-27B
[clef]: https://huggingface.co/Cloudflare/clef-flash
[timestral]: https://huggingface.co/mistralai/Timestral-209M


---

## Footnotes from root README

_These footnotes were moved here from the root [README.md](../../README.md) to keep the main index concise. They document arm-specific measurement provenance._

**Pin moved 2026-12-11.** The `decision2-3c64a58-cu135` tag resolved to `sha256:495eac68…` — adopt it; the previous pin was `sha256:8a7da419…` under the same tag and the same `vllm-sr/Decision-2.0-Sol-2B-GGUF` revision `88e2937`. One instrumented ABBA digest pair (`rcpt-c2884396a5b5` baseline vs `rcpt-b5c8f713389e` candidate), four healthy legs, OOM `clean`, 5% tolerance: **13.44 vs 13.64 req/s at C1 (−1.5%)** and **18.95 vs 18.77 req/s at C4 (+0.9%)**, 12.2 s TTR, every request correct. Those cells are instrumented smoke and are not the ladder, so the measured rows above stay the 2026-10-20 pre-instrumentation run on the c9f5974 build — a floor for the new digest, never substituted into the table. This is a re-pin only: no new row, acccuracy and flags are unchanged.

**Pin moved 2026-12-11.** The `fb4417d3` → `22b7550798…` delta is non-weight only (`.eval_results/safeagents-judge-bench.yaml`); the weights are byte-identical, so the 70.3% (1406/2000) decision score carries. One instrumented ABBA pair, four healthy legs, OOM `clean`, 5% tolerance: c1 **7.61 vs 7.55 req/s** (+0.8%), c4 **10.40 vs 10.58 req/s** (−1.7%), probe cells 2/2 and 8/8 correct; ttr 232 s.

Measured 2026-12-17 on `vllm/vllm-openai:glm53-flash` (`sha256:819ec9c0…`), model pinned `7ef8e86f`; receipt `rcpt-539d92ab5fa5` (`measured: true`, `boot_verdict: healthy`, `oom_verdict: clean`), TTR 208.1 s. The score-mode instrument reports 42.0 score units/s at c1 and 77.3 at c4 (8/8 requests, 32 units); these are not `/v1/systemone` req/s ladder cells, so C1–C10 are left `—`. No eval quality axes in the decision lane. Two earlier receipts (`rcpt-802a18faef46`, `rcpt-8b958426c85e`) were `measured: false` because the instrument hit `/v1/systemone` and received HTTP 404, not because the model failed.
