# Explore lane

Frontier reasoning + tool-calling models for one DGX Spark node. **Selection 2026-10-19** (owner
directive): top candidates are optimized for **generation speed, concurrency, accuracy and small
size**; ties break on the owner's 2026-10-11 weighting — **node count (lower) → accuracy (higher) →
speed (higher) → memory (lower)**. Every measured arm in this lane is 1 node, so node count tied.

The lane now ships **seven measured arms** — the accuracy leader, the smallest 262k arm with
measured headroom, the best 262k aggregate at c10, the fastest/smallest GGUF arm, the
Nemotron-3.5-Lightning 30B-A3B NVFP4 arm booted 2026-10-21 (highest C1 of any single-node chat arm
here), and the Spark-X2.6 pair (FP8 fast tier + bf16 accuracy control, booted 2026-10-22) — plus one
authored, eval-only arm (`twil-8b-bf16-reasoning-sglang`, authored 2026-11-16, booted 2026-12-01 on
`v1.0.0-cu130`) — and the
other **ten** measured arms from the 2026-10-14…18 expansions are
archived with their receipts in [`attic/explore/`](../../attic/explore/) (manifest:
[`ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md)). The three Ripple-65B Preview cells were
measured 2026-11-20 (one boot each, `rc=0`, §[Ripple-65B Preview](#ripple-65b-preview-2026-11-08-trial)); the
NVFP4 + DFlash2 cell is promoted to `ripple-65b-preview-nvfp4-tp1-dflash2-vllm.yaml` (2026-12-22),
and the plain NVFP4 TP=1 cell was measured-rejected and retired to [`attic/explore/`](../../attic/explore/)
on 2026-12-22.
The `zz-sensenova-loop-9b-bf16-thinking-ref-vllm` reference-route probe (boot-verified 2026-11-20 on
`.30`) had no serving measurement path and was retired to [`attic/explore/`](../../attic/explore/) on
2026-12-22. On the same date the **Kolibri-1 APEX GGUF arm** and the **MiMo-V2.6-Flash NVFP4 trial**
were retired to [`attic/explore/`](../../attic/explore/) as the #1- and #2-ranked conservation
retirements for the two `recipes/mistral/` NemoChonk Nano arms (manifest:
[`ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md); MiMo's archived lane-local mods move with
it). On the same date the **Twil-8B eval-only SGLang arm** (`twil-8b-bf16-reasoning-sglang`,
authored 2026-11-16, booted 2026-12-01 on `v1.0.0-cu130`) and the **Nemotron-3.5-Lightning 30B-A3B
NVFP4 arm** (booted 2026-10-21; highest single-node C1 in this lane) were retired to
[`attic/explore/`](../../attic/explore/) as the #1- and #2-ranked conservation retirements for the
two `recipes/muse/` Muse-Glimmer 1.5 arms (manifest:
[`ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md)).
2026-12-23. The `zz-edge0-145b-nvfp4-latentmoe-strata` probe (booted 2026-11-22 on `.35`) was fully
assessed 2026-12-23 — ladder C1 24.40 / C2 27.61 / C5 28.20 / C10 29.23 t/s, house battery 37/37 at
4096 thinking-on — and retired to [`attic/explore/`](../../attic/explore/) on 2026-12-23 for missing
the lane's single-node throughput bar (C1 ≥ 69.28, C10 ≥ 116.27 t/s).
The 17-row decision table with one
receipt path per arm is [§Selection](#selection-2026-10-19); per-arm measured histories, serving traps
and the full candidate research live in [`attic/explore/AGENTS.md`](../../attic/explore/AGENTS.md) and
[`EXPLORE-MODELS-RESEARCH.md`](../../attic/explore/EXPLORE-MODELS-RESEARCH.md).

**Media and tooling arms moved to [`recipes/media/`](../media/)** on 2026-10-22 (owner directive):
drama TTS, LTX-2.5, Qwen-Image (shipped + 4-step probe), MiniMax-H3, humanizer Q6_K, Kokoro TTS and
the pyannote diarizer. Explore keeps the language and agentic/RAG arms.

**The Inkling 2 Small probe moved to [`recipes/inkling/`](../inkling/)** on 2026-12-02: it is the
same family as the lane's Mini arms, so the whole Inkling set now lives together.

**The Ling arms moved to [`recipes/ling/`](../ling/)** on 2026-12-15: `ling-3.0-flash-int4-dspark-sglang`
and the LingSante-3.1-flash-MXFP4 arm now live in their own lane.

**The LFM3 fleet-smoke recipe moved to [`recipes/liquidai/`](../liquidai/)** on 2026-12-16:
`zz-lfm3-1.7b-q4km-fleet-smoke-llamacpp.yaml` is the `littlecedar-llamacpp` rebuild boot vehicle
over the LiquidAI LFM3 family, so its digest re-resolution footnote now lives in the liquidai lane
README.

**The Hy arms moved to [`recipes/hy/`](../hy/)** on 2026-12-16: `hy-mt3-30b-a3b-bf16-translation-vllm`,
`hy-mt3-30b-a3b-q4km-llamacpp` and the `zz-hy4-flash-220b-nvfp4-tp2-vllm` probe now live in the Hy
lane; the BF16 Hy4-flash quartet arm and the `zz-llamacpp-cuda135-engine-bump` vehicle are retired
under `attic/hy/`.

## Contents

- [Easy-traffic selection (2026-10-22)](#easy-traffic-selection-2026-10-22)
- [Selection (2026-10-19)](#selection-2026-10-19)
- [kolibri-1-apex-24bpw-llamacpp — retired 2026-12-22](#kolibri-1-apex-24bpw-llamacpp)
- [MiMo-V2.6-Flash — retired 2026-12-22](#mimo-v26-flash--retired-2026-12-22)
- [poolside-laguna-xs-2.1-nvfp4-dflash-vllm](#poolside-laguna-xs-21-nvfp4-dflash-vllm)
- [poolside-laguna-m1-nvfp4-vllm-tp2](#poolside-laguna-m1-nvfp4-vllm-tp2)
- [flint-40b-a2.5b-ud-q3k-xl-llamacpp](#flint-40b-a25b-ud-q3k-xl-llamacpp)
- [mellum2.1-12b-a2.5b-q4km-thinking-llamacpp](#mellum21-12b-a25b-q4km-thinking-llamacpp)
- [zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp](#zz-mellum21-12b-a25b-q4km-thinking-llamacpp-mtp)
- [nemotron-3.5-lightning-30b-a3b-nvfp4-vllm — retired 2026-12-22](#nemotron-35-lightning-30b-a3b-nvfp4-vllm)
- [Kolibri-1 1M constant-state (eval-only, not a recipe)](#kolibri-1-1m-constant-state-eval-only-not-a-recipe)
- [Kolibri-1.1 (2026-12-01 checkpoint census)](#kolibri-11-2026-12-01-checkpoint-census)
- [spark-x2.6-4b-bf16-sglang](#spark-x26-4b-bf16-sglang)
- [ternary-bonsai-2-9b-q2_0-llamacpp](#ternary-bonsai-2-9b-q2_0-llamacpp)
- [zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm](#zz-beam-10-501b-a23b-nvfp4-tp4-vllm)
- [zz-ernie-5.5-flash-base-tp4-sglang](#zz-ernie-55-flash-base-tp4-sglang)
- [ernie-5.5-flash-base-tp4-flashinfer-sparse-sglang](#ernie-55-flash-base-tp4-flashinfer-sparse-sglang)
- [zz-sage-a1.5-35b-a3b-fp8-sglang](#zz-sage-a15-35b-a3b-fp8-sglang)
- [zz-kimi-k3.1-pro-superexpert-24b-q4p-ref-vllm](#zz-kimi-k31-pro-superexpert-24b-q4p-ref-vllm)
- [kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4 and siblings retired 2026-11-21](#kimi-k31-pro-pruned75-mxfp4-vllm-tp4-and-siblings-retired-2026-11-21)
- [Kimi-K3.1-Pro spinoffs: REAPs, drafters and the EXL3 2-bit](#kimi-k31-pro-spinoffs-reaps-drafters-and-the-exl3-2-bit)
- [Ripple-65B Preview (2026-11-08 trial)](#ripple-65b-preview-2026-11-08-trial)
- [zz-ripple-65b-preview-nvfp4-tp1-vllm — retired 2026-12-22](#zz-ripple-65b-preview-nvfp4-tp1-vllm--retired-2026-12-22)
- [zz-edge0-145b-nvfp4-latentmoe-strata — retired 2026-12-23](#zz-edge0-145b-nvfp4-latentmoe-strata--retired-2026-12-23)
- [twil-8b-bf16-reasoning-sglang — retired 2026-12-22](#twil-8b-bf16-reasoning-sglang)
- [muse-glimmer-30b-q4km-thinking-tools-llamacpp](#muse-glimmer-30b-q4km-thinking-tools-llamacpp)
- [flung-8b-bf16-language-flow-transformers](#flung-8b-bf16-language-flow-transformers)
- [nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm](#nemotron-35-super-vl-120b-a12b-nvfp4-vllm)
- [minicpm5-15b-a2.5b-nvfp4-longctx-tools-vllm](#minicpm5-15b-a25b-nvfp4-longctx-tools-vllm)
- [muse-glimmer-1.5-30b-nvfp4-longctx-vllm](#muse-glimmer-15-30b-nvfp4-longctx-vllm)
- [Lumine2 — retired 2026-12-17](#lumine2--retired-2026-12-17)
- [Attic index](#attic-index)

## Easy-traffic selection (2026-10-22)

**`mellum2.1-12b-a2.5b-q4km-thinking-llamacpp` is the selected single-node easy-traffic arm** — the
one Spark an easy traffic class is pointed at, as opposed to the four-node DeepSeek-v4 foundation.
Owner decision `mad-science/QUESTIONS.md` `#1`, recorded in `mad-science/TODO.md` `#49`. Nothing was re-measured for the promotion: every cell below is
the ten-slot window, already on file.

**The gate, as amended 2026-10-22.** A single-node arm qualifies only when, from one boot, (1) decode
is at least as fast as the knapcio TP=4 baseline — C1 **≥ 69.28 t/s** and C10 **≥ 116.27 t/s**;
(2) throughput at ten slots does not sag below that C10 bar — **leg (2) no longer requires
C10 ≥ C5**: a genuine peak at five streams is acceptable once the ten-slot C10 clears the absolute
bar, while a C10 **below 116.27** is still a capacity failure; (3) the house battery is **≥ 36/37**
at 4096 thinking-on, i.e. at least the baseline's own score. Missing a leg disqualifies.
`E = C10 / (C1 × 10)` is **reported, not gated** — it favours low-C1 arms: at this arm's own C1
110.52, E = 0.168 would need C10 ≥ 185.68, i.e. the ladder's five-stream peak.

| cell | measured | bar | verdict |
|---|---|---|---|
| C1 | **110.52 ± 1.77** t/s | ≥ 69.28 | pass, **+59 %** |
| C2 | 154.30 ± 1.6 t/s | — (diagnostic) | — |
| C5 | **208.29 ± 5.67** t/s | — (ladder peak) | — |
| C10 | **185.96 ± 2.31** t/s | ≥ 116.27 | pass, **+60 %** |
| E (`C10 / (C1 × 10)`) | 0.168 | reported only | — |
| house @4096 thinking-on | **36/37** | ≥ 36/37 | at the bar |
| TTR | 25 s | — | — |
| geometry | `n_slots = 10`, `n_ctx_slot = 131,072`, `kv_unified = true` | ≥ 10 real slots | pass |

**Provenance — all eight cells are the ten-slot window.** One boot on `.34`, 2026-10-22, receipt
`~/benchmarks/mellum-c10-20261022/REPORT.md`: the shipped recipe byte for byte except `parallel: 10`
and `-c 131072 -np 10 --kv-unified`, ladder @ d0 pp2048 tg128 n=5, decode rows only. C2 and C5 are
**that window's own measurements** (154.30, 208.29) — nothing between C1 and C10 is interpolated.
The **eight-slot** window is a different boot (`~/benchmarks/mellum-gguf-20261017/`, the shipped
`parallel: 8`) and reads 111.9 / 151.1 / 208.0 / **146.4**; the 39.6 t/s gap at c10 is the eight-slot
queue, not a different arm.

**What the C5 → C10 decline means.** 208.29 → 185.96 t/s is **−10.7 %**, and it is contention, not
queueing: per-stream decode falls **41.7 t/s at c5 → 18.6 t/s at c10** with the 8-slot queue removed.
This arm's throughput peak is genuinely five streams; streams past five cost total tokens/s. That is
the shape leg (2) was amended to accept, which is why the whole ladder is quoted here and not just
the two gated cells.

**Extras, not gate legs.** Thinking-off reads **31/37** and leaks raw `</think>` text into `content`.
The single thinking-on loss is `needle-1`: an empty reply in one of three repeats, `ZORBULON` in the
other two — a serving-side empty-content event, not a retrieval miss. The MTP draft-length rejection
is **unchanged and not reopened**; the sweep stays in
[§mellum2.1-12b-a2.5b-q4km-thinking-llamacpp](#mellum21-12b-a25b-q4km-thinking-llamacpp).

## Selection (2026-10-19)

The four scored axes are **generation speed** (C1 t/s and the ladder's shape), **concurrency** (KV
pool at the shipped window plus any `max_num_seqs` / `parallel` clamp), **accuracy** (house battery,
needle, ARC, GSM8K, BFCL, TEB — whichever the arm actually has), and **size / peak memory**. All 18
listed arms are measured; sixteen are scored on these axes, the archived bf16 humanizer is a retired
rewriter row, and the INT8 Spark tier was kernel-rejected. The verdict column is the selection.
Decode rows only (`is_context_prefill_phase: false`); `×` is the KV pool at the arm's shipped
`max_model_len`; a `max_num_seqs` / `parallel` clamp — not the pool — is the in-flight ceiling where
one is set.

| arm | C1 t/s (d0) | ladder c1 / c2 / c5 / c10 | concurrency ceiling | accuracy (house · needle · ARC · GSM8K · BFCL · TEB) | size · memory | receipt | verdict |
|---|---|---|---|---|---|---|---|
| `kolibri-1-78b-fp8-vllm` | 47.2 ± 0.1 | 47.2 / 76.2 / 77.6 / 83.5 (flat past c2) | KV 1,859,922 tok = 7.1×; `max_num_seqs: 4` | 37/37 @8192 · — · — · — · — · — | 74 GB · util 0.78 | `~/benchmarks/ladders-solo-20261018/kolibri-ladder.json`, `kolibri-battery-8192.json`; pool `~/benchmarks/explore-repin-20261014/kolibri-boot.log` | **retire** — its 4-bit packs are smaller/faster; Ling has the deeper accuracy cells |
| `kolibri-1-apex-24bpw-llamacpp` | 63.24 ± 0.50 | 63.83 / 113.35 / 98.30 / 78.62 (peak c2) | 262,144 × `parallel: 4`, `kv_unified` = **4 slots**; c10 is 10 streams over 4 | 37/37 · **3/3 @32k, 3/3 @131k, 3/3 @262k** · 85.5% · 88.0% · **85.2%** · — | 22.7 GiB mmap · **79 GiB available** while serving 262k · TTR 22.2 s | `~/benchmarks/kolibri-gguf-20261018/apex24-ladder.json`, `apex24-triage.json`, `apex24-battery.json`; suite `~/benchmarks/kolibri-apex-suite-20261020/summary.json` | **retired 2026-12-22 — was KEEP (smallest 262k with measured headroom); ranked conservation retirement** |
| `kolibri-1-apex-q4k-llamacpp` | 57.67 ± 0.21 | 56.16 / 90.23 / 83.25 / 67.50 | same 4-slot ceiling | 37/37 · — · — · — · — · — | 41.89 GiB · 59 GiB available | `~/benchmarks/kolibri-gguf-20261018/q4k/` (`q4k-ladder.json`, `q4k-triage.json`, `q4k-battery.json`) | **retire** — 2.4bpw wins size and every ladder cell |
| `kolibri-1-78b-fp8-tensorfold-drafter-sglang` | 55.6 ± 5.9 (d8192 54.6) | — (C1 only; no ladder) | 4 streams @ 262,144 (22.7 GiB caches) | 37/37 @4096 · — · — · — · — · — | 79 GB + 0.8 GB drafter | `~/benchmarks/kolibri-mtp-20261018/mtp-triage.json`, `house/summary.json` | **retire** — no aggregate; 4-slot cap; fork JIT risk |
| `kolibri-1-nvfp4a16-fp8-vllm` | 52.48 ± 0.21 | 52.11 / 91.64 / 95.15 / 106.39 | KV 4,606,739 tok = 17.6×; cap 4 | **36/37** · — · — · — · — · — | 42.69 GiB · util 0.78 | `~/benchmarks/kolibri-quants-20261018/quantinine/` (`c2c5c10-ladder.json`, `triage.json`, `battery.json`) | **retire** — 36/37 loses the accuracy tie |
| `kolibri-1-nvfp4-experts-vllm` | 52.37 ± 0.05 | 52.00 / 91.58 / 95.03 / 105.58 | KV 4,618,726 tok = 17.6×; cap 4 | 37/37 · — · — · — · — · — | 42.6 GiB · util 0.78 | `~/benchmarks/kolibri-quants-20261018/iskye/` (`c2c5c10-ladder.json`, `triage.json`, `battery-4096.json`) | **retire** — APEX-24bpw wins speed+size at equal house accuracy |
| `kolibri-1-mxfp4-mxwave-vllm` | 51.60 ± 0.16 | 51.41 / 92.64 / 96.28 / 108.20 | KV 4,791,929 tok = 18.3×; cap 4 | 37/37 but **strict KL fail** (0.0551 > 0.030) · — · — · — · — · — | 40.93 GiB · util 0.78 | `~/benchmarks/kolibri-quants-20261018/kirill/` (`perf-ladder.json`, `decode-triage.json`, `quality-battery.json`) | **retire** — fails its own quality screen |
| `poolside-laguna-xs-2.1-nvfp4-dflash-vllm` | 55.3 ± 2.4 | 55.3 / 83.1 / 133.7 / **141.3** (still rising at c10) | KV 1,464,371 tok = **5.59×** at 262,144 (ladder boot; 1,403,263 on the 2026-10-14 boot); `max_num_seqs: 8` | 35/37 · 2/3 @32k, 2/3 @131k, **3/3 @262k** · 66.0% · 90.5% · 60.1% · **97** | 21.6 GB + 0.92 GB draft · util 0.55 → ~95 GB headroom | `~/benchmarks/explore-laguna-xs-20261017/perf-ladder.json`, `launch.log`, `house.json`, `needle-*.json`, `bfcl.json`, `teb.json` | **KEEP — best 262k aggregate at c10** |
| `nemotron-3.5-lightning-30b-a3b-nvfp4-vllm` | **63.27 ± 0.65** | 63.27 / 90.81 / 122.27 / **144.15** (still rising at c10) | KV 10,703,667 tok = **326.65×** at 32,768; no `max_num_seqs` clamp | **37/37 @2048** · — · — · — · — · — | **20.1 GiB** · util 0.85 (= 0.8263 effective under CUDA-graph profiling) | `~/benchmarks/reasoning-candidates-20261021/` (`house-2048.json`, `ladder.json`, `serve.log`) | **retired 2026-12-22 — was KEEP (fastest single-node C1 at the smallest weight footprint); ranked conservation retirement** |
| `poolside-laguna-s-2.1-nvfp4-dflash-vllm` | 20.26 ± 0.87 | 20.26 / 29.26 / 38.96 / 53.80 | KV 106,010 tok = **1.078×** at 98,304; `max_num_seqs: 32` | 33/37 · 3/3 @32k, 3/3 @98,304 · — · — · — | 95.61 GiB resident · util 0.85 | `~/benchmarks/sweep2-20261018/laguna-s-ladder.json`, `laguna-s-suite/summary.md` | **retire** — dominated by XS on every axis |
| `humanizer-12b-vllm` | 7.6 | — (chat endpoint 400s: the checkpoint defines **no chat template at all**, so vLLM refuses the chat route — not an engine fault; no chat route ⇒ no ladder) | KV 370,597 tok = 45.2× at 8,192 | — · — · — · — · — · — (off-brief; 0 fact losses / 40 rewrites) | 23.9 GB weights / **88 GB repo on disk** · util 0.85 | `~/benchmarks/humanizer-20261014/results.json`, `SUMMARY.md` | **retire** — off-brief, unscoreable on the axes |
| `mellum2.1-12b-a2.5b-bf16-thinking-vllm` | 42.3 ± 0.1 | 42.3 / 67.2 / 99.9 / 135.6 | util 0.55 (66.6 GiB budget); 131,072; KV grant not captured | 36/37 · — · — · — · — · — | 24.3 GB · util 0.55 | `~/benchmarks/mellum-20261015/perf-ladder.json`, `house.json` | **retire** — dominated by its own Q4_K_M sibling |
| `mellum2.1-12b-a2.5b-q4km-thinking-llamacpp` | **111.9 ± 0.3** | 111.9 / 151.1 / **208.0** / 146.4 (8 slots, peak c5); **ten slots 2026-10-22: 110.5 / 154.3 / 208.3 / 186.0** (peak still c5) | 131,072 × `parallel: 8` shipped; `parallel: 10` probe logs `n_slots = 10, n_ctx_slot = 131,072`, `kv_unified` | 37/37 · **36/37 battery @4096** (`needle-1` empty reply in 1 of 3) · 3/3 @131k (32k 3/3 by union) · 77.0% · 93.5% · **88.3%** · **97** | **8.07 GB** · no util (llama.cpp sizes its own pool) | `~/benchmarks/mellum-gguf-20261017/perf-ladder.json`, `summary.md`; ten-slot `~/benchmarks/mellum-c10-20261022/REPORT.md`; `~/benchmarks/mellum-gguf-tools4096-20261017/bfcl.json` | **KEEP — fastest decode + best aggregate peak + smallest**; **[§Easy-traffic selection](#easy-traffic-selection-2026-10-22): the SELECTED single-node easy-traffic arm (2026-10-22)** |
| `spark-x2.6-4b-bf16-sglang` | **20.38 ± 0.09** | 20.38 / 46.38 / 99.27 / **156.20** (still rising at c10) | KV 723,730 tok = **5.52×** at 131,072 (hybrid: 9 full + 27 sliding layers → 24.84 GB + 59.64 GB pools); `max_num_seqs: 32` | **37/37** thinking-on @4096 · **30/37** thinking-off · — · — · tool-call PASS · — | 8.22 GB bf16 loaded as 9.27 GB · util 0.85 (84.48 GB KV, 14.80 GB spare) · TTR 167.4 s port / 252.5 s HTTP | `~/benchmarks/spark-x26-20261022/` (`boot.log`, `serve.log`, `ladder.json`, `battery-thinking-{on,off}.json`) | **accuracy control — 37/37 at C1 20.38; the FP8 tier doubles C1 and ties it** |
| `zz-spark-x2.6-4b-int8-sglang` | — (never served) | — (never served) | — | — | 5.47 GB resident (4.47 GB checkpoint) · loaded in 28.08 s, died 57 s in | `~/benchmarks/spark-x26-20261022/` (`boot-int8.log`, `serve-int8.log`) | **measured-rejected at the kernel level — `int8_scaled_mm` unimplemented for sm_121**; [retired to `attic/explore/`](../../attic/explore/zz-spark-x2.6-4b-int8-sglang.yaml) 2026-11-20 |
| `zz-ripple-65b-preview-nvfp4-tp1-vllm` | **4.0** | 4.0 / 7.7 / 17.2 / 25.3 | KV grant **796,898 tok = 1.52×** at 524,288 | **36/37** house4096 (miss `hard-arith-1`) · — · — · — · — · **TEB 100 (15/15, 0 partial)** | TP=1 · 1 node · 57.2 GB weights (~53.3 GiB) · util 0.78 · TTR 375 s | `head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-vllm/`; `head:~/benchmarks/tp2-completion-20261120/ripple-nvfp4-tp1/`; `head:~/benchmarks/tp2-depth-20261120/ripple-nvfp4-tp1/` | **retire** — measured-rejected: 36/37 misses `hard-arith-1` and leads no lane axis; hard-tier and needle confounds documented in the [retirement subsection](#zz-ripple-65b-preview-nvfp4-tp1-vllm--retired-2026-12-22) |
| `ripple-65b-preview-nvfp4-tp1-dflash2-vllm` | **9.9** | 9.9 / 16.5 / 24.2 / 34.5 (still rising at c10) | — (KV grant not captured; same 524288 window, draft capped 131072) | **15/15** house4096 · — · — · — · — · — | TP=1 · 1 node · 57.2 GB + 8.07 GB draft · util 0.90 · TTR 520 s | `~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-dflash2-vllm/` (`ladder.json`, `house.json`, `quality.json`, `watchdog.log`) | **KEEP — the drafter roughly doubles c1 decode and adds ~36 % at c10 against the plain TP=1 cell** |

**Memory column read-out:** for vLLM arms it is the shipped `gpu_memory_utilization` cap plus the
engine's own KV grant (a util is a cap, not a peak); for the llama.cpp arms it is the resident pack
plus the `free -g` available reading taken while serving; for the image arm it is the torch peak
alloc/reserved pair. Peak *host* RSS is not in every receipt, and none is invented here.

**The house bar, read correctly.** 37/37 in practice means **clears `hard-rev`**: the reverse-the-string
item is the near-universal discriminator — `nurkrpas` / `nurkraps` / `nrukraps` / `nurkrasp` on
Laguna-XS, both Muse-Glimmer exports, K2-Horizon-7B, the knapcio TP-4 and ds4 TP-2 lines, and more —
while the other 36 tasks are typically clean. A sub-37 house score is almost always this one item, and
it is a real capability miss there, not an instrument artifact; the bar itself is unchanged. The Ripple
rows' first-pass cells carry **15/15** from the `house4096` battery (15 cases); the plain NVFP4 TP=1
row records the second-pass 37-case battery instead (**36/37**, miss `hard-arith-1`), so it is read on
the lane-standard house bar and does not rank.

**Tie-break record.** Node count tied at 1 for all but the BF16 TP=2 control (2). Accuracy decided first: Ling (now in [`recipes/ling/`](../ling/)) is the accuracy
leader (ARC/GSM8K/BFCL all measured, house 37/37); the Mellum GGUF ties the house score and leads BFCL
(88.3 vs 88.0) while also leading speed and size. The `iSkye` 4-bit pack and APEX-24bpw both saturate
the house battery (37/37, no ranking power), so speed and memory decided: APEX-24bpw wins
**63.8 vs 52.4 t/s** and **22.7 vs 42.6 GiB**. Laguna-XS keeps the concurrency slot: its c10 cell
(141.3) is the highest of any 262k-window arm and its ladder is still rising; the Mellum GGUF's 146.4
was higher in absolute terms but measured 10 streams over an 8-slot grant — re-measured at ten real
slots (2026-10-22) it is **186.0 ± 2.3**, still below its own c5 208.3, so it is a genuine five-stream
peak at a 131,072 window and not a slot limit; Laguna-XS keeps the slot because its ladder rises to c10.

**Two arms with no index row:**

- `poolside-laguna-m1-nvfp4-vllm-tp2.yaml` — **booted and measured 2026-10-20 on the test pair** (TP=2,
  receipt `~/benchmarks/laguna-m1-20261020/`; suite + ladder in its own section below). It is still not
  a selection candidate — it is the family's two-node ceiling reference.
- `mistral-small-4-119b-nvfp4-vllm.yaml` — measured and **rejected** (C1 28.94 ± 0.03; 89,216-token
  servable ceiling at 1.01× concurrency; house 33/37 default, 36/37 ceiling). Archived 2026-10-19 as
  measured-rejected: see the manifest and `~/benchmarks/mistral-119b-20261018/REPORT.md`.

**Retired 2026-10-19** (10 arms; receipt paths and the tie-break reason per arm are in
[`attic/explore/ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md)): the Kolibri FP8 base, its
TensorFold-drafter trial, the Q4_K APEX tier and all three 4-bit vLLM packs; Laguna-S;
`humanizer`; the Mellum BF16 parent; and Mistral-Small-4. The unrun Kolibri GGUF tiers
(`Hob-forge` / `webmp3` / `aparusel`) were never authored as recipes, so there is no file to move;
they are recorded as **unmeasured / not built** in the manifest.

**Retired 2026-11-20** (3 measured probes, each with a negative verdict already in this record; the
manifest carries the cells and the receipt per arm): `zz-spark-x2.6-4b-int8-sglang` (kernel refusal —
no sm_121 `int8_scaled_mm`), `zz-spark-x2.6-4b-fp8-ngram-sglang` (NGRAM slower than plain decode at
every rung), and the maintained `zz-mellum…-mmap` copy (mmap ON lost on every measured axis). The
lane's control and probe set that stays is unchanged: `spark-x2.6-4b-bf16-sglang` (accuracy control
beside the live FP8 tier), `zz-mellum…-mtp` (owner-retained retest harness, 2026-11-03) and its
`…-a37cc46` plain-decode control.

## [kolibri-1-apex-24bpw-llamacpp](../../attic/explore/kolibri-1-apex-24bpw-llamacpp.yaml)

llama.cpp, fork `kolibri1` build · **1 node (TP=1)** · **kept 2026-10-19 — smallest 262k arm with
measured headroom; retired 2026-12-22** to
[`attic/explore/kolibri-1-apex-24bpw-llamacpp.yaml`](../../attic/explore/kolibri-1-apex-24bpw-llamacpp.yaml)
as the #1-ranked conservation retirement at base `13a01806` for the Mistral lane's two NemoChonk
arms. The recipe is frozen provenance; the measurements below remain its record.

- **Model:** `Myric/Kolibri-1-APEX-GGUF:APEX-2.4bpw` @ `ed6030d7…` — 24,374,307,840 B / 22.70 GiB,
  2.50 bits/weight (mixed: sliding-window projections Q3_K, experts IQ3_XXS/IQ2_S/IQ2_XXS, the
  sensitive tensors left Q8_0/Q6_K/F32). Public, ungated. `/v1/models` reports `ftype` "Q4_K - Medium"
  — that is the packer's `general.file_type` enum, **not** this pack's quant; do not quote it.
- **Engine:** fork image `ghcr.io/littlecedar/littlecedar-llamacpp:kolibri1-0.4.0-68fa28b-cu135@sha256:72ff107b…`
  (2026-12-08 CUDA 13.5.0 rebuild; stock llama.cpp cannot load `kolibri1` at all; this digest was
  re-pinned under the pre-consolidation tag on 2026-12-11); `ctx_size` 262,144 × `parallel: 10`, `kv_unified`;
  served id `Myric/Kolibri-1-APEX-GGUF`. The recipe now ships **ten slots** (the `--kv-unified` pool is the
  same ~5 GiB), while the measurements below are the 2026-10-18 build at `parallel: 4` — 4 slots, so its
  c10 cell is ten streams over four and is slot-limited, not a ten-slot result. mmap stays at the fork's
  `auto` (it has no `--no-mmap`).
- **Measured (one boot, `~/benchmarks/kolibri-gguf-20261018/`):** C1 **63.24 ± 0.50** @ d0
  (`bench_a0ecb791dfe6`) / **60.79 ± 0.43** @ d8192; ladder @ d0 pp2048 tg128 n=5 **63.83 · 113.35 ·
  98.30 · 78.62 t/s** (`bench_d165fa4b0bea`), decode rows only (the d8192 cell emits a second,
  context-prefill record — pooling it is the classic 2× artifact). House battery **37/37 @4096**,
  which is a saturation result, not a ranking. TTR **22.2 s** (container start → `listening`).
- **Memory:** while serving the full 262,144 window, `free -g` read used 42 / buff-cache 23 /
  **available 79 GiB** on a 121 GiB GB10; the pack is mmap'd, so its 22.70 GiB sits in page cache and
  the 262k unified KV adds the recipe's ~5 GiB. That is a **headroom** result measured solo — no
  second model was loaded — so it is *not* a co-residency measurement, and TTR is time-to-healthy,
  not time-to-fully-paged (cold-page first-token latency is paid by the first request).
- **Why this tier and not Q4_K:** the 2.4bpw pack wins on **both** measurable axes — −8.8 % at d0 and
  −11.3 % at d8192 for Q4_K, and −20 / −15 / −14 % at c2/c5/c10 — while nearly half the weight bytes.
  Q4_K's only claimed advantage is its uploader's KLD figure, which the house battery cannot see
  (both saturate 37/37), so it is uncorroborated by this registry.
- **Standard suite (2026-10-20, `~/benchmarks/kolibri-apex-suite-20261020/`):** all five legs `ok`,
  11,878 s total. contract `max_model_len=262144`, but its own readiness probe came back
  `ready=False finish=length` (the reply spent its budget in reasoning), so the leg's `ok` is the
  length check, not a readiness proof. house **37/37** (133.4 s), needle **3/3 at 32,768, 131,072 and
  262,144** (1,377.7 s) — a **real** top rung, the first arm measured here whose 262k cell is not
  truncated, because `n_ctx_slot` really is 262,144. hard **ARC 171/200 = 85.5 %** and **GSM8K
  176/200 = 88.0 %** (3,939.8 s), both **floor-limited**: 23 and 21 `length` finishes at the 512-token
  answer budget, so they understate the arm rather than rank it. tools **1056/1240 = 85.2 %**
  (6,425.7 s = 5.2 s/question). The serve's `/v1/models` advertises `capabilities: ["completion"]`
  only, yet the tools leg emits structured `tool_calls` — that field is cosmetic in llama-server and
  is not evidence of missing tool support.
- **Second ladder (2026-10-26, spares-lane, `.30`, pool-era route):** C1 **62.1 ± 0.8 · C2 113.0 ± 1.1 · C5 97.5 ± 1.1 · C10 77.9 ± 0.9 t/s** (`~/benchmarks/spares-20261026/kolibri-ladder/RECEIPT.md`, 5 runs) — reproduces the 2026-10-18 row (63.83/113.35/98.30/78.62) within 1-2 % on every cell; the peak-at-C2-then-fall shape (c5/c10 oversubscribe the 4 slots) reconfirms.
  **Battery second boot (2026-10-26, spares-lane): easy 19/19 + hard 18/18 = 37/37 again** — exact
  reproduction of the 2026-10-20 receipt on the same pin, so the battery score's boot variance is 0
  (`~/benchmarks/spares-20261026/kolibri-battery-b2/RECEIPT.md`; the saturation caveat stands).
- **License:** base `Aleph-Alpha/Kolibri-1` Apache-2.0; the GGUF pack's own terms are on its card.

## MiMo-V2.6-Flash — retired 2026-12-22

The TP=2 `mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml` trial (NVIDIA
`MiMo-V2.6-Flash-RL-NVFP4`, 309B total / 15B active, text-only cell at 131,072
tokens) was retired to
[`attic/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml`](../../attic/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml)
as the #2-ranked conservation retirement at base `13a01806` for the Mistral
lane's NemoChonk arms. It never produced a serving ladder or quality receipt:
two boots marked healthy while every prompt looped the constant token `lock`
because sm_121's `TRITON_ATTN_DIFFKV` 3D split-KV dispatch returned exactly-zero
attention (receipt `rcpt-93ca985f7032`). The diagnosis and its lane-local mods
move with the recipe:
[`MIMO-NVFP4-QKV-DIAGNOSIS.md`](../../attic/explore/MIMO-NVFP4-QKV-DIAGNOSIS.md)
and the four archived `attic/explore/mods/vllm-*mimo*` /
`vllm-fused-qkv-per-shard-scale` mods. Frozen provenance.

## [poolside-laguna-xs-2.1-nvfp4-dflash-vllm](poolside-laguna-xs-2.1-nvfp4-dflash-vllm.yaml)

vLLM · **1 node (TP=1)** · **kept 2026-10-19 — best 262k aggregate at c10**.

*Engine re-pinned on 2026-12-01 to `vllm/vllm-openai:v0.33.0` (index `d825baf9…`, `linux/arm64`
child `e3481489…`) for CVE-2026-130684/130685/130686, fixed in 0.33.0 (CVE-2026-139818 has no
release fix and stays open at 0.34.0 too). Previous pins: 0.32.0 (2026-10-22, index `befccf0e…`)
and the `v0.29.0` digest that 23 OSV records / 16 CVEs sat on. vLLM 0.30.0 could not construct this
revision's config (its own `LagunaConfig` shadows the transformers 5.17 class that does) — 0.32.0
and 0.33.0 load and serve it (below). 2026-10-16 engine-bump note in
[`attic/explore/AGENTS.md`](../../attic/explore/AGENTS.md).*

- **Model:** `poolside/Laguna-XS-2.1-NVFP4` (33B total / 3B active, 256 routed experts, 3:1 SWA,
  262,144 native; OpenMDW-1.1), pinned `d32afde8…` + the first-party draft `poolside/Laguna-XS-2.1-DFlash`
  (0.92 GB), pinned `5c36361a…`.
- **Size / memory:** 21.6 GB + 0.92 GB draft; `gpu_memory_utilization: 0.55` → KV 41.56 GiB → 1,403,263
  tokens on the 2026-10-14 boot (5.35× at the native window); the 2026-10-17 ladder boot granted
  43.37 GiB → **1,464,371 tokens (5.59×)**.
- **Flags / non-obvious knobs:** NVFP4 engages natively on sm121 (`FlashInferCutlassNvFp4LinearKernel` +
  `FLASHINFER_CUTLASS` NvFp4 MoE); the draft rides in `defaults.speculative_config` with its own
  `revision`, so sparkrun both distributes and pins the blob; `num_speculative_tokens: 3` ships (a
  `decode-triage` sweep of n ∈ {3,4,7} → n=3 wins both depths); **thinking is NOT on by default despite
  the card** → the serve line passes `--default-chat-template-kwargs '{"enable_thinking": true}'`.
  **Rope caveat:** a boot warning about SWA rope is unexplained; the 2026-10-17 needle probe answers
  **3/3 at 262,144** but only 2/3 at 32k/131k (n=3 each) — the long-window miss the caveat predicted
  did not appear, and the small-depth misses are unexplained.
- **Serving note:** util 0.55 is deliberate — the weights are only ~21.6 GB of the ~121 GiB pool and
  the SWA arch keeps 262k cheap, so the low util preserves ~95 GB of node headroom.
- **Engine contract at the `v0.32.0`/`v0.33.0` pins — the reasoning fields moved.** vLLM 0.32.0
  returns the thinking text at **`message.reasoning`**; `message.reasoning_content` is **absent**, and
  **`usage.completion_tokens_details.reasoning_tokens` reads 0** even while thousands of characters of
  reasoning are emitted; 0.33.0 keeps the same shape (2026-12-01 probe: 656 chars under `reasoning`,
  `reasoning_tokens` 0). Every contract and needle check in this lane keys on the old shape, so a re-run
  reads an *all-empty reply* (`content` null, `reasoning_len` 0) while the text is present under the new
  key — that is the documented "empty-`content`" failure mode, now an artifact of the field name, not of
  the serve. The second half of the same contract: with thinking on, a **1,024-token budget** returns
  `finish_reason=length` on a one-line arithmetic prompt (this arm spent 1,933 completion tokens on
  "14:40 + 3h25m"), so `--max-tokens 4096` is the floor for any re-measure, and a `length` is a
  truncation, never a capability miss.
- **Re-pin boot (2026-10-22, `.34`, `sparkrun_7b22b626acd6a019_8ed3ce77d78f`):** `/v1/models` 200
  **282 s** after launch on the first v0.32.0 boot (cold flashinfer-JIT for the xqa/fused-MoE kernels,
  then CUDA-graph capture); served id `poolside/Laguna-XS-2.1-NVFP4`, `max_model_len` 262,144; engine
  reports vLLM **v0.32.0** with `speculative_config=SpeculativeConfig(method='dflash',
  num_spec_tokens=3, …)`; KV **41.87 GiB → 1,413,525 tokens (5.39×)** vs 0.29.0's 41.56 GiB /
  1,403,263. Thinking on: `finish_reason=stop`, 4,675 chars of reasoning, correct answer
  ("18:05", 1,933 completion tokens). The engine-contract change above is the load-bearing part for a
  re-run; measured facts here are `/v1/models` 200 at 282 s and the KV pool. Receipt
  `head:~/benchmarks/vllm-032-20261022/RECEIPT-xs.md`.
- **Re-pin boot (2026-12-01, `.31`, `sparkrun_c46e1b83b268aeb7_1b8f9387298d_solo`):** `/v1/models`
  200 **341 s** after container start on vLLM **v0.33.0** (cold flashinfer-JIT for the xqa/spec-dec
  kernels, then CUDA-graph capture); served id and the 262,144 window unchanged; one chat completion
  with thinking on returned `finish_reason=stop` and `content` "PONG" after 656 chars of reasoning
  under `message.reasoning` (`reasoning_tokens` 0 — the 0.32.0 shape). Receipt
  `head:~/benchmarks/pin-cve-c-vllm-20261201/`: launch log, serve log carrying the `version 0.33.0`
  line, `/v1/models`, completion.
- **Measured:** C1 **57.4 t/s** @ d0 (σ 3.4) / 55.1 @ d8k; accept len 1.89 / 29.5%; quality 36/37 @4096.
- **Standard suite (2026-10-17, `bench_9b207347ec3b`):** ladder @ d0 pp2048 tg128 n=5 — C1 **55.3**
  (σ 2.4) / C2 83.1 (σ 2.1) / C5 133.7 (σ 8.4) / C10 141.3 (σ 3.3) t/s, the only ladder in the lane
  still rising at c10; `tools/eval-suite.py` 3 ok / 2 fail — house easy 19/19 + hard 16/18, needle
  2/3 @32k / 2/3 @131k / **3/3 @262k** (n=3 each), arc 66.0% (n=200) / gsm8k 90.5% (n=200), bfcl
  60.1% (745/1240); the two fails are **contract** (`finish=length`, all-empty reply at the 262,144
  window — the reasoning parser's empty-`content` shape, thinking burning `max_tokens`) and **needle**
  at the two smaller depths. TEB (`standard-suite.yaml`): 15 scenarios, 14 pass + 1 partial, score 97.
  Receipts `head:~/benchmarks/explore-laguna-xs-20261017/`; the tool's own per-scenario TEB report —
  the only copy — is `.scratch/explore/laguna-xs-teb-20261017/2026-10-17T06-02-24.493866Z_4070a159.md`.
- **Standard suite re-take (2026-10-20, `~/benchmarks/laguna-xs-suite-20261020/`), same boot, 3,273 s:**
  house **36/37** (easy 19/19, hard 17/18 — `hard-rev`), needle **3/3 at 32,768, 131,072 and 262,144**
  (683 s; the 2026-10-17 small-depth misses did not reproduce), hard **ARC 124/200 = 62.0 %** and
  **GSM8K 187/200 = 93.5 %** (694 s), tools **742/1240 = 59.8 %** (1,673 s, 0 transport errors).
  contract still fails with `finish=length`, `content_len 0`, `reasoning_len 0` over 64 completion
  tokens — the empty-`content` shape named above, reproduced on this boot.
- **Why the tools score is 59.8 %, and why it is not a re-run candidate.** The loss is concentrated and
  mechanical: **all 400 multi-call questions fail** — `parallel` 0/200 and `parallel_multiple` 0/200,
  every one `parallel_function_checker_no_order:wrong_count` — while `simple` is 369/400 and `multiple`
  189/200. The records show the cause is the **model**, not the harness: each of those 398 responses
  carries **exactly one** `calls` entry (call-count histogram over the two multi-call categories: 1 → 398,
  0 → 2) and `error: ['Wrong number of functions.']`, and the visible `content` acknowledges both
  requests ("I'll play songs from Taylor Swift and Maroon 5 on Spotify as requested") while emitting
  only the first call. Structured `tool_calls` do parse on this arm — 558 single-call questions passed —
  and the serve line carries the parsers (`--tool-call-parser poolside_v1`, `--reasoning-parser
  poolside_v1`, `--enable-auto-tool-choice`, `--default-chat-template-kwargs '{"enable_thinking":
  true}'`), so no flag is missing and a re-run would reproduce it. The remaining 98 failures are ordinary
  argument errors (`value_error:string` 7, `value_error:others` 9, `wrong_count` 6+3,
  `type_error:nested` 4) plus 56 `irrelevance_error:decoder_success` (it called where it should not).
  This is a capability result: the arm emits one tool call per turn.
- **Second ladder (2026-10-26, spares-lane, `.30`, pool-era route):** C1 **53.1 ± 2.3 · C2 81.1 ± 2.6 · C5 128.4 ± 1.0 · C10 131.4 ± 1.8 t/s** (`~/benchmarks/spares-20261026/laguna-xs-ladder/RECEIPT.md`, harness run, 5 rows of 5) — reproduces the 2026-10-17 suite ladder (55.3/83.1/133.7/141.3) within 1-7 %, still rising at c10. Logistics lesson from the first attempt: vLLM resolves `draft_model poolside/Laguna-XS-2.1-DFlash` by repo id and the drafter was absent from the pool — one governed prefill row (924,147,832 B, ledger `~/benchmarks/cache-prefill-20261026/QUEUE.md`) unblocked it. **A body preflight must `du`-check a recipe's draft/drafter repo too, not only the main model.**
- **License:** OpenMDW-1.1 (target and draft).

## [poolside-laguna-m1-nvfp4-vllm-tp2](poolside-laguna-m1-nvfp4-vllm-tp2.yaml)

vLLM · **2 nodes (TP=2)** · **the family's two-node ceiling reference**, booted 2026-10-20.

- **Model:** `poolside/Laguna-M.1-NVFP4` (225B total / 23B active agentic-coding MoE, 70 layers, 262,144
  native) pinned `e4f3ba80…`; engine pin **`vllm/vllm-openai:v0.33.0` (re-pinned 2026-12-01 for
  CVE-2026-130684/5/6, not re-booted on it — see below; the 2026-10-30 `v0.32.0` boot is the last
  verified engine).**
- **Engine pin: re-booted and verified 2026-10-30** on `.30`+`.35` under the `--fresh` runner — the
  outstanding item above is closed. Serve asserted before quoting: `/v1/models` = `poolside/Laguna-M.1-NVFP4`
  at `max_model_len` 262,144. Decode ladder **12.98 ± 0.03 · 22.18 ± 0.06 · 33.59 ± 0.78 · 34.96 ± 0.31 t/s**
  at c1/c2/c5/c10, i.e. within ~1.5 % of the `v0.29.0` row, so `v0.32.0` cost nothing measurable and the
  cells are quotable. Receipt `~/benchmarks/tp12-20261030/poolside-laguna-m1-nvfp4-vllm-tp2/`.
- **Engine pin (2026-10-22): BUMPED, NOT RE-BOOTED — the 2026-10-20 numbers remain `v0.29.0`
  measurements.** The recipe's `container:` moved to `vllm/vllm-openai:v0.32.0` (index `befccf0e…`)
  for the CVE reason only: 0.29.0 carried 23 OSV records / 16 CVEs, and the XS sibling boot-verifies
  0.32.0 on the same checkpoint family. The TP=2 boot on 0.32.0 is **outstanding** — no node pair was
  free on 2026-10-22 (`.30` is the production head, `.31`–`.33`/`.35` other workers' campaigns) — so
  nothing here was measured on the new engine. **Decision: keep the bump, labelled** (the recipe
  already ships an explicit engine caveat, so an unverified pin is in-convention *when stated*;
  reverting it would leave the CVE-bearing digest in the tree for an arm whose only blocker is a free
  pair). Verify first:
  `sparkrun run recipes/explore/poolside-laguna-m1-nvfp4-vllm-tp2.yaml -H <pair> --transfer-mode local`,
  then assert `/v1/models` = `poolside/Laguna-M.1-NVFP4` at `max_model_len` 262,144 before quoting
  any cell on 0.32.0.
- **Boot (2026-10-20, test pair):** 129.75 GiB downloaded at ~170 MiB/s and distributed as 259.51 GiB
  over four streams, then the TP=2 load — `/v1/models` **200 ≈43 min** after launch (sparkrun's own
  launch phase 1,076.6 s), served id `poolside/Laguna-M.1-NVFP4` with `max_model_len` 262,144.
- **Decode ladder (same boot, `bench_6ca06d393d60`):** **C1 12.85 ± 0.08 · C2 21.85 ± 0.26 ·
  C5 34.15 ± 0.20 · C10 34.64 ± 0.06 t/s** @ d0, pp 2048, tg 128, n=5, decode rows from the output file.
  It flattens past c5 — 2.7× from c1 to c10 on two GB10s.
- **Standard suite (same boot, 20,097 s):** house **37/37**; needle **3/3 at 32,768, 131,072 and
  262,144**; hard **ARC 178/200 (89.0 %)** and **GSM8K 188/200 (94.0 %)**, both with 0 empty replies;
  tools **750/1,240 = 60.5 %** with 0 transport errors. Suite verdict `fail` on **contract only**:
  `finish=length`, `ready=False`, all-empty reply — the same `enable_thinking` shape the XS sibling shows,
  not a serve failure.
- **Why the tools score is 60.5 %, and why it is not a parser bug.** The loss is one mechanical block:
  `parallel` **0/200** and `parallel_multiple` **0/200**, all 400 `parallel_function_checker_no_order:
  wrong_count`, while `simple` is 365/400 and `multiple` 189/200. The records show **one** captured call
  per response on those cells (`{1: 374, 0: 26}`) — the model names both requests in prose and emits the
  first call only. Structured calls parse fine (554 single-call questions passed), so this is a
  capability result for the arm, measured on the same instrument as every other lane arm.
- **License:** OpenMDW-1.1 (checkpoint family terms on its card).

## [flint-40b-a2.5b-ud-q3k-xl-llamacpp](flint-40b-a2.5b-ud-q3k-xl-llamacpp.yaml)

llama.cpp (registry build upstream `b80ec40`, 2026-12-08 CUDA 13.5.0 rebuild; the cells below are the
2026-11-07 `6023692` build) · **1 node (TP=1)** · **shipped 2026-11-07 — passes the
easy-traffic gate** (C1 >= 69.28, C10 >= 116.27, house >= 36/37 all cleared); a gate-passing alternative,
not the selected arm — Mellum2.1 keeps the SELECTED row.

- **Gate result (2026-11-07, one `.30` boot):** `benchmarking/concurrency-ladder.yaml` @ d0, pp 2048,
  tg 128, n=5, ten real slots reads **C1 73.0 / C2 119.5 / C5 173.2 / C10 133.7 t/s** (prefill 2297-2386
  t/s, ttfr 781 / 1474 / 3268 / 5537 ms); house **37/37** (easy 19/19 + hard 18/18) at
  `--max-tokens 4096` thinking-on; contract ok — `max_model_len` 262,144, `finish_reason` stop, content
  head `READY`. `E = C10 / (C1 x 10)` = **0.183**, reported and never gated. The shape peaks at five
  streams (C5 above C10), which the amended gate leg (2) allows because the ten-slot C10 clears the
  absolute bar.
- **Two boots, not two verdicts.** The gate number is the boot above (ladder plus house/contract on the
  same serve). A second, independent `tools/run-arm.sh` boot read **C1 73.7 / C2 119.9 / C5 176.4 /
  C10 132.1** and tool-eval-bench **97** (15 scenarios: 14 pass, 1 partial, 0 fail) — every cell inside
  the first boot's spread, so the arm's shape is 73-74 C1 into ~130 C10 either way. TTR was not carried
  in the operator's report, and no needle leg was run; the served window is 262,144 if one is wanted.
- **Thinking is the model's default, not a switch.** The GGUF template exposes no `enable_thinking`
  variable and emits a bare `<|assistant|>`, so the model opens its own `<think>` block and
  `--reasoning-format deepseek` is what moves it into `reasoning_content` (contract recorded content
  head `READY`, content length 5). Do not add a thinking toggle to this arm; there is nothing to toggle.
- **Risks checked on the boot:** `--load-mode none` showed no cold-copy stall, `--kv-unified` shared one
  cache across the ten slots (`n_slots` 10), `--flash-attn auto` raised no errors.
- **Four-arm comparison** (queue row `flint-four-arm-comparison`, owner 2026-10-27): one instrument, one
  window per arm, engine named beside every cell. The two A2.5B-active arms are the like pair; the 122B
  is the capability ceiling.

| arm | active / total | C1 | C2 | C5 | C10 | house @4096 thinking-on | tools |
|:--|:--|--:|--:|--:|--:|:--|--:|
| Flint 40B-A2.5B, llama.cpp UD-Q3_K_XL | 2.5B / 39.8B | **73.0** | 119.5 | 173.2 | **133.7** | **37/37** | 97 |
| Mellum2.1 12B-A2.5B, llama.cpp Q4_K_M (ten-slot window) | 2.5B / 12B | 110.52 ± 1.77 | 154.30 | 208.29 | 185.96 ± 2.31 | 36/37 | — |
| Ornith-1.5-35B-A3B, SGLang NVFP4 + DFlash2 | 3B / 35B | 101.8 ± 8.7 | 153.1 | 217.4 | 244.2 | 37/37 | 100 |
| Ornith-1.5-122B, vLLM NVFP4 TP=1 | ~8.9B / 125B | 27.11 | — | — | 73.91 | 37/37 | — |

- **What the comparison says.** Flint sits at 66 % of Mellum's C1 and 72 % of its C10 while carrying
  3.3x the total body at the same 2.5B active per token, and it scores one item higher on the house
  battery (37/37 against 36/37) — the same quality band as the two Ornith arms at a third of the 122B's
  body. So on this instrument it buys quality per active parameter, not throughput per node-second; its
  decode sits below both Ornith arms. The house battery is a 37-item tripwire, not a capability
  benchmark: the card's SWE-bench and Terminal-Bench figures remain vendor claims with no in-tree
  instrument, so nothing here speaks to them.
- **One trap, inherited from the arm's ancestors:** launch against `--cluster WOPR`. A bare `-H` launch
  builds an anonymous cluster whose GGUF matcher sees every quant in the repo (`UD-Q3_K_XL` among nine
  tiers) and can refuse the selection.
- **Receipts:** `head:~/benchmarks/tp12-20261107/flint-40b-a2.5b-ud-q3k-xl-llamacpp/` (gate boot: ladder,
  house, contract) and `...-house/` (the run-arm ladder + tool-eval-bench boot). Artifact: pool
  `models--unsloth--flint-GGUF@20468edf`, `flint-UD-Q3_K_XL.gguf`, 18,494,977,472 B, sha256
  `91b8d85a…`. Repin survey rowed it 2026-11-07 as `no change` at that revision.

## [mellum2.1-12b-a2.5b-q4km-thinking-llamacpp](mellum2.1-12b-a2.5b-q4km-thinking-llamacpp.yaml)

llama.cpp · **1 node (TP=1)** · **kept 2026-10-19 — fastest decode, best aggregate peak, smallest
weights**.

- **Model:** `JetBrains/Mellum2.1-12B-A2.5B-Thinking-GGUF` (Apache-2.0, ungated), quant `Q4_K_M` —
  8,067,705,856 B / 12,149,923,072 params (`/v1/models` meta: `ftype` `Q4_K - Medium`).
- **Engine:** `scitrera/dgx-spark-llama-cpp:b10549-cu131@sha256:ad140554…` (digest-pinned; llama.cpp
  `b2e5e9b`, CUDA 13.1); `n_ctx` 131,072 × 8 slots `kv_unified`; `--load-mode none` (no mmap; GB10
  forces it unless opted back in — the deprecated `--no-mmap` spelling warns, and its
  `--load-mode mmap` hint is the opposite policy); `--jinja`; `--reasoning-format deepseek` splits
  thinking into `reasoning_content` while tool calls keep `finish_reason: tool_calls`.
- **Boot:** 2026-10-17 on `.34`, TTR ≈ 100 s (launch → `/v1/models` 200); served id = the HF repo id
  (`--alias` renders from its own `served_model_name` key, not `{model}` — sparkrun rewrites
  `{model}` to a checkpoint path).
- **Measured (one boot, receipt `~/benchmarks/mellum-gguf-20261017/`):** decode ladder @ d0 pp2048
  tg128 n=5 → **C1 111.9 ± 0.3 / C2 151.1 ± 2.6 / C5 208.0 ± 2.8 / C10 146.4 ± 1.5 t/s**
  (`perf-ladder.yaml`, decode rows; `bench_4247926b7b9a`). Shape: the aggregate peaks at c5 and falls
  at c10 because the arm grants 8 slots and the c10 cell runs 10 streams — per-request decode spreads
  to 32.9 ± 16.1 t/s at c10 (vs 111.9 at c1) while the engine's peak window still reaches 202.2 t/s.
  House battery **37/37** (easy 19/19, hard 18/18); hard arc 77.0% / gsm8k 93.5% (n=200 each);
  `standard-suite` profile (tool-eval-bench) **97** — 15 scenarios, 14 pass, 1 partial; deployability
  84, responsiveness 54 (report — the only copy — `.scratch/explore/mellum-teb-20261017/2026-10-17T07-52-40.740345Z_e604d040.md`); bfcl **88.3%** (1095/1240, no transport errors — audited) at
  `--bfcl-max-tokens 4096`, the suite's new default (`ecddfd4`). This arm is why that flag exists: its
  first leg ran at the old 512 default and scored **73.5%** (911/1240), where **179 of the two
  parallel categories' 400 questions returned `calls: []`** — bare `content: ''` plus a think block
  (median ~2.0k chars against the valid records' 826), a no-call reply being scored FAIL by design
  (`tools/bfcl-eval.py:55-56`). The budget was the mechanism, and it is now measured rather than
  inferred: at 4096 only **6** of those 400 come back with no call, every one of them
  `finish_reason: length` (the field `4f78018` added). The residual parallel-category loss is
  **multi-call shape**: of the 65 failures there, 34 emit exactly one call and 25 emit two or more
  with a wrong set. Category read-out at 4096 — `simple` 94.5%, `multiple` 94.0%, `parallel` 87.5%,
  `parallel_multiple` 80.0%, `irrelevance` 80.8% (46 of 240 called when no call was expected, the
  arm's other loss center). Receipts: 512 leg `~/benchmarks/mellum-gguf-20261017/`, 4096 leg
  `~/benchmarks/mellum-gguf-tools4096-20261017/` (+ its `NOTE-budget-probe.md`, the three-budget probe).
- **Needle:** 131k rung **3/3 PASS** at `paced_target` 128,451 (completions 123–186). 32k rung: 1/3 at
  the suite's 256-token default — the two empty cells are the thinking-budget class below, not
  retrieval; re-probes reach **3/3 by union** (depth 50 PASS at `--max-tokens 4096` — 722 completion
  tokens; depth 90 PASS with `chat_template_kwargs: {"enable_thinking": false}` — 9 tokens, 0.74 s).
- **Ten-slot re-measure (2026-10-22, `.34`; receipt `~/benchmarks/mellum-c10-20261022/`).** The shipped
  recipe byte for byte except `parallel: 10`, `-c 131072 -np 10 --kv-unified`, with the engine logging
  `n_slots = 10, n_ctx_slot = 131072, kv_unified = 'true'` — the unified pool keeps the full 131,072
  per-slot ceiling, so a pp2048+tg128 cell (10 × 2176 ≈ 21.8k tokens) cannot truncate. Ladder @ d0
  pp2048 tg128 n=5 → **C1 110.5 ± 1.8 / C2 154.3 ± 1.6 / C5 208.3 ± 5.7 / C10 186.0 ± 2.3 t/s**. Two
  things this settles. (a) The ten-slot c10 is **39.6 t/s above the 8-slot c10** (186.0 vs 146.4) —
  that is the queue the eight slots imposed, recovered. (b) The aggregate **still falls from c5 to
  c10, −10.7 %**, so the dip was contention and not queueing: per-stream decode runs **41.7 t/s at c5
  vs 18.6 t/s at c10**, i.e. this arm's aggregate peak is five streams and adding more costs total
  tokens/s. Both numbers are right and they measure different things; the 146.4 was slot-limited, the
  186.0 is the real ten-stream figure, and neither is a monotone ladder. House battery at 4096
  thinking-on: easy 56/57 · hard 54/54 = **stable 36/37 tasks** — the one non-stable cell, `needle-1`,
  returned an **empty reply** in one of three repeats and `ZORBULON` in the other two, a serving-side
  empty-content event, not a retrieval miss. Thinking-off, recorded as extra: easy 54/57 · hard 42/54
  = **stable 31/37**, and it leaks raw `</think>` text into `content` — a separate defect.
- **`--no-mmap` is verified, not assumed (2026-10-19).** (Measured under that spelling; shipped today
  as its exact successor `--load-mode none`, common/arg.cpp:2672.) A variant recipe with the flag
  removed (the flag-map key is inert on a template arm, so only a variant can test it) measured
  **C1 108.80 vs 110.64, C2 151.78 vs 151.87, C5 196.48 vs 208.28, C10 143.45 vs 144.82** in a
  same-window pair, mmap ON vs the shipped OFF — the platform's forced default wins, worst at the peak
  cell where a mapped GGUF faults its expert pages through the unified pool. Probe archived
  (`attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap.yaml`); receipt
  `~/benchmarks/mellum-mmap-20261019/`.
  `n_ctx` 131,072 is honored end to end (contract check reads it after the fix below).
  SUPERSEDED 2026-10-29, retired 2026-11-20: a maintained copy stood in this lane from 2026-10-29
  (updated 2026-10-27 for the `--load-mode none` spelling) and now sits beside the original as
  [`attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml`](../../attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml);
  see its section below.
- **MTP is measured-rejected across draft lengths (2026-10-22).** The checkpoint's own BF16 MTP head needs
  the stock-upstream `a37cc4610` build (the shipped `b2e5e9b` pin has no `graph_mtp` for `mellum`), so it
  was swept there: `--spec-type draft-mtp --spec-draft-n-max 1…8` gives **103.4 ± 2.8 t/s at `n-max 1`**
  — the vendor's own recommended value, and only **+1.9 %** over that ref's 101.5 ± 0.7 no-MTP baseline —
  then **90.0 / 75.9 / 66.6 / 51.4 / 47.7 t/s** at 2 / 3 / 4 / 6 / 8, i.e. every longer draft is slower
  than plain decoding, with mean accepted length saturating at 2.0–2.3. MTP also doubles prefill (TTFT
  65 → 111–127 ms) and adds ~2 s of load. Do not re-add it, and do not re-test it by raising the draft
  length — 2–4 is the steepest part of the loss. Probe arm
  `zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp.yaml` (`-o spec_draft_n_max=<n>`); receipt
  `~/benchmarks/mellum-mtp-draft-20261022/`.
- **Disposition (owner, 2026-11-03): retained as the retest harness, not retired.** The mechanism
  stays measured-rejected — ~2-5 % at C1, a loss at every batched rung, across n=1…8, three
  quantised heads, KV quant and ubatch — but the arm is kept because its own contract is `-o
  spec_draft_n_max=<n>` plus a ladder at the next engine move, which is cheaper than re-authoring the
  harness. Two things a future retest must not repeat: the historical n-sweep was **single-stream
  only**, so draft length × concurrency was untested until the n=2/n=3 ladders run on 2026-11-03; and
  the c5→c10 fall is **not MTP's** — the plain Mellum GGUF arm shows the same shape with no drafter
  (c5 208.3, c10 186.0, measured 2026-10-22), so a retest that blames the drafter for it is measuring
  the model. Quality stays a standing refusal: 13 pass / 1 partial / 1 fail of 15 on the published
  pin (2026-11-03).
- **Draft length does NOT change the batched math (measured 2026-11-03, `.30`, published `a37cc46`
  engine, full ladders).** The historical n-sweep was single-stream only, so this axis was open; it
  is now closed. Decode `tg128` aggregate, n = 1 / 2 / 3: **c1 98.65 / 103.70 / 88.63**, c2 138.22 /
  134.18 / 113.57, c5 198.64 / 190.73 / 182.91, **c10 141.59 / 141.28 / 133.78**. The c5→c10 fall is
  −28.7 % / −25.9 % / −26.9 % — invariant in draft length — while n=3 is worst at every rung (c1
  −10 %), which matches the 2026-10-22 single-stream finding that longer drafts lose. n=1 (the recipe
  default and the vendor's recommended value) stays the setting.
  **The dip is mostly SLOT STARVATION, and with valid slots the drafter does steepen it.** Three recipes
  in this lane ship `parallel: 8`, so every c10 cell measured on them asks 10 streams of an 8-slot grant —
  the confound this lane already discarded once (146.4 at 8 slots → 186.0 at ten). Same engine, same arm
  pair, one hour apart, with the grant read back out of the serve log (`n_slots = 10`):

  | arm | c1 | c2 | c5 | c10 | c5→c10 | slots |
  |---|---|---|---|---|---|---|
  | plain (no drafter) | 95.30 | 137.02 | 185.13 | **176.30** | **−4.8 %** | 10 |
  | MTP n=1 | 106.90 | 143.61 | 194.85 | **169.85** | **−12.8 %** | 10 |
  | plain, earlier run | 97.48 | 136.32 | 188.40 | 135.97 | −27.8 % | **8** |
  | MTP n=1, earlier run | 98.65 | 138.22 | 198.64 | 141.59 | −28.7 % | **8** |

  Two corrections, and the second undoes the first. The 8-slot cells showed ~−28 % for both arms, which I
  read as the model dipping at concurrency; at ten real slots the plain arm falls only **−4.8 %**, so that
  reading was an artefact of the grant. But at ten slots the **drafter's fall is 2.7x the plain arm's**
  (−12.8 % against −4.8 %), so the amplification claim I had withdrawn is restored on valid cells. What the
  drafter buys on this build: +12.2 % at c1, +4.8 % at c2, +5.2 % at c5 and **−3.7 % at c10** — worth
  having at low concurrency, a loss at the top rung.

  With the grant valid, the draft-length axis closes on three rungs: MTP n=1 **−12.8 %**, n=2 **−13.2 %**,
  n=3 **−10.3 %** — invariant within noise, and all of them roughly double the plain arm's −4.8 %. So the
  earlier "invariant in draft length" reading survives the slot correction, but its *baseline* was wrong:
  the drafter is worth +12.2 % at c1 and costs 8 points of dip at c10, not the other way round.

  Owner decision the same session: **slots ≥ rung is the standard** (`mad-science/METHODOLOGY.md` §3), so
  every ladder containing c10 serves with `parallel >= 10` and states the grant beside the cell; an earlier
  c10 figure whose grant is unknown is treated as slot-limited, not as a concurrency cell.
  Repeatability datum from the same window: n=2 ran twice (17:21 and 17:33) and gave 97.53 vs 103.70
  at c1 — **5.9 % boot-to-boot at c1**, 2.9 % at c5 and 2.6 % at c10 — so single-stream cells on this
  arm carry several percent of noise and no ranking should rest on a <3 % difference at c1. Receipts
  `~/benchmarks/tp12-20261103/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp{,-n2,-n2.prev-173510,-n3}/`.
- **MTP n=1 retested on a current engine (2026-10-25, owner round-4 §7(c)): the rejection stands.**
  Upstream moved 86 commits past the swept `a37cc4610` (HEAD `d854d98bae`, 2026-10-25; touches
  `llama-graph`/`speculative`/ggml-cuda), so the probe arm was re-pinned *for the retest* to a fresh
  local build (`upstream-d854d98-cu130`, both gates green — never published, so the recipe cannot
  carry it: see the arm's own section for the pin it ships and the CI route that would publish this
  engine) and the n=1 cell re-run with the sweep's own geometry:
  **102.95 ± 3.20 t/s** against a same-window pooled baseline **98.44 ± 3.36** (+4.6 %) — and
  acceptance 0.701 / mean accepted length 1.70 byte-identical to the 2026-10-22 cell, i.e. the
  drafter behaves identically and n=1 remains the only non-worse length, still ~11 % under the
  shipped arm's 114 t/s class. n≥2 was not retested. Receipt
  `~/benchmarks/tp4-single-20261026/mellum-mtp-n1-retest/`. Logistics note: the main GGUF had to be
  re-fetched into the pool hub — the 2026-10-24 migration dedup dropped it fleet-wide (only the
  hand-staged mtp head survived).
- **Quantized MTP heads measured (2026-10-26, spares-lane, `.35`, current `d854d98bae` engine): the rejection stands; the family closes at Q8_0 n=1.** The checkpoint's own quantized heads (pool rev
  `4159d684`, bodies `du`-verified full) at the retest's geometry: Q8_0 n=1 **110.05 ± 3.31 t/s** (+6.9 % over the BF16 head's 102.95, +11.8 % over the same-window plain pooled baseline 98.44; acceptance
  0.701 byte-identical — the drafter behaves identically, only its verify-pass traffic shrank), Q6_K n=1 **107.28 ± 4.12** (less draft traffic is not monotone better — the Q6_K draft's own decode cost
  bites), Q8_0 n=2 **97.36 ± 8.43, acceptance 0.487** — at or below plain decoding, so **n=2 does not re-open with a quantized head** and the 2026-10-22 monotone decline stands at every quantization
  measured. Every cell remains ~9 % under the shipped arm's 121.27 class. Receipt
  `~/benchmarks/spares-20261026/mellum-mtp-head/RECEIPT.md` (receipt-local variants of the zz- probe arm serving the pool snapshot heads).
- **Lever-5 knobs all rejected (2026-10-26, spares-lane, `.35`, shipped arm, same window).** KV q5_1 (k+v) **111.35 ± 2.33** (−8.2 %; with q8_0's −5.3 % the KV-quant direction is monotone negative on this MoE decode — keep fp16); ubatch 2048 **118.12 ± 1.51** (−2.6 %, never above baseline in any run); flash-attn forced `on` **112.16 ± 1.78** (−7.5 % — `auto` does not resolve to the plain `on` path on this
  build, so do not pin it). The shipped configuration (fp16 KV, default ubatch, flash-attn auto) is the best measured configuration of this arm. Receipts `~/benchmarks/spares-20261026/mellum-{kv-q51,ubatch,fa}/`.
- **The thinking-budget trap, this engine's form:** with thinking on (the template's default) a hard
  32k prompt can spend an arbitrary budget inside the think block — empty `content` at
  `finish_reason: length`. Raise `max_tokens` or send `enable_thinking: false`. Found here: the needle
  leg scored that shape FAIL, and llama.cpp's window lives at `meta.n_ctx` (no top-level
  `max_model_len`), so the 2 % clamp never ran and the 131k rung overflowed the window. Both tool-side
  false-FAIL classes are fixed in `e13ccd5` (`tools/needle-haystack.py` records `finish_reason` and
  marks the shape TRUNCATED; both tools read the nested window) — receipt note
  `NOTE-needle-tool-fix.md`.
- **License:** Apache-2.0.
- **Details:** [`recipes/LLAMACPP-GGUF.md`](../LLAMACPP-GGUF.md) §5 (bring-up +
  suite) and §4 (standing policy: a GGUF sibling must beat the lane battery, not the uploader's table).

## [zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap](../../attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml)

**Retired 2026-11-20** to
[`attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml`](../../attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml)
— the A side of the GB10 mmap A/B lost on every measured axis, so `recipes/` keeps no copy. The frozen
bytes are the maintained revision (`4159d684`, the `--load-mode none` successor spelling plus
`--metrics`); the original 2026-10-19 archive stays beside it under the plain `-mmap.yaml` name. The
verdict and its same-window pair live in the parent section above; the receipt is
`~/benchmarks/mellum-mmap-20261019/`.

## [zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp](zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp.yaml)

llama.cpp (stock-upstream build) · **1 node (TP=1)** · **probe, not shippable — the MTP draft-length harness**.

The Mellum Q4_K_M arm plus the checkpoint's own MTP head — a full draft model in the same repo, served
from the pool snapshot — on the retained stock-upstream MTP build. What to watch:
`-o spec_draft_n_max=<n>` is the knob under test, and the arm is measured-rejected at every draft
length and quantization tried (parent section); its standing use is the retest harness for the next
upstream move.

**Engine pin (re-pinned 2026-12-22).** `container:` is
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210@sha256:c6eddf71…` — the
stock-upstream `b80ec40` build (2026-12-08 CUDA 13.5.0 rebuild), shared with the shipped Hy-MT3,
3D and cybersec llama.cpp arms and the `zz-llamacpp-cuda135-engine-bump` boot vehicle. The
same-model plain-decode control is
`attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-a37cc46.yaml`; launch it with the same
`container:` override (`-o container=ghcr.io/littlecedar/littlecedar-llamacpp:upstream-b80ec40-20261210@sha256:c6eddf71bac2a4f668c249d8a47fa4b490f84e5010dd079aa91ac0ad38147e71`)
so the MTP drafter is the only variable. The previous pin (2026-11-03) was
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…` — the stock-upstream
`a37cc4610` build, the engine every 2026-10-22 cell in the parent section ran on, and the one image
the tree's other stock-upstream arms already share. The pin it replaces,
`…:upstream-d854d98-cu130`, resolved to no registry at all: unqualified (so Docker Hub) and that tag
is absent there (5 tags, all `a37cc46`/`9df0b73` — read 2026-11-03) *and* in
the pre-consolidation GHCR package, whose only tag then was `upstream-a37cc46` (`sha256:09f8ec22…`,
a build this lane has never booted). The `d854d98bae` build was made locally on `.35` and never
pushed; it still sits there as a tag-only image (`upstream-d854d98-cu130`, id `47d3efa2b076`, seen
2026-11-03). Consequences, stated rather than implied: **the 2026-10-26 retest and quantized-head
cells in the parent section are that unpublished engine's**, not this pin's, and the acceptance
number reproduces across both (0.701 / mean len 1.70 byte-identical), so the rejection verdict is
unaffected; and moving the pin **drops the prune protection** the old tag gave that `.35` image.

To pin `d854d98` again, publish it through the existing CI route — no node and no local registry
credentials needed (Actions → `llamacpp-engine` → Run workflow, `llama_ref`
`d854d98bae598388ecea1ed84396587e5edc326d`), which builds
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-d854d98-<YYYYMMDD>` and prints the digest; pin it
qualified, `ghcr.io/littlecedar/littlecedar-llamacpp@sha256:…`. Verify anonymous pullability after
the push: a newly created package starts private and needs its visibility flipped by hand
(`AGENTS.md` §"Published artifacts must be public"). The local equivalent is the recorded build in
`attic/explore/AGENTS.md` §"engine bump" with `LLAMA_REF=d854d98bae…`, pushed as
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-d854d98-<YYYYMMDD>`.

- **Re-measured on the published pin (2026-11-03, `.35`, same recipe, no override).** The repin to
  `upstream-a37cc46-cu130@sha256:ef2d4bc8…` changed the *engine commit*, so the `d854d98` cells above
  are not carried forward and this is a new measurement, not a relabel. Decode `tg128`: **98.65 ± 6.50
  (c1) / 138.22 ± 2.84 (c2) / 198.64 ± 10.08 (c5) / 141.59 ± 0.75 (c10)**; prefill `pp2048`:
  **3458 / 3237 / 3134 / 2010** t/s. Effective streams (`aggregate / per-request`) are 1.93 / 4.23 /
  4.25 at c2/c5/c10, so unlike the 122B DFlash2 case this drafter *does* batch — and it still falls
  28 % from its own c5 peak at c10, which is the shape to explain before any of these numbers is
  called a setting. House: **13 pass / 1 partial / 1 fail** of 15 (`TC-13` did not adapt after an empty
  search response — `wrong_args`; `TC-14` recovered with `web_search` but did not acknowledge the
  error), so this arm is not shippable on quality regardless of its decode. Receipt
  `~/benchmarks/tp12-20261103/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mtp/` on the head.
  Engine identity verified from the image, not the tag: `sha256:a28fde60…` carries RepoDigest
  `…@sha256:ef2d4bc8…` with empty `RepoTags` (digest pulls store untagged) and was re-tagged
  `upstream-a37cc46-cu130` immediately, because an untagged image is what a peer's prune deletes.

- **Retest state (2026-12-22, prepared on `b80ec40-20261210`).** The owner retention stands, and the
  pin moved to `upstream-b80ec40-20261210@sha256:c6eddf71…` so the next single-node A/B measures the
  MTP arm against the same-model plain control on one engine. Both arms use the recipe geometry
  (ctx 131,072, `parallel: 10`, `--load-mode none`, `--kv-unified`); the probe keeps
  `spec_draft_n_max: 1`. The bounded ladder is c1/c2/c5/c10 at pp2048/tg128, with acceptance and
  mean-accepted-length recorded for the MTP side; receipts belong under
  `~/benchmarks/mellum-mtp-b80ec40-20261222/` (ladder JSON, serve-log capture, health/metadata,
  acceptance). A receipt has not yet been recorded in this checkout; the verdict remains
  **measured-rejected / watch** until the ladder data exists. **Standing retest trigger:** re-run
  this A/B when upstream llama.cpp publishes a commit after `b80ec40` touching
  `src/models/mellum.cpp`, `common/speculative.cpp` or `ggml-cuda`, or when a new published
  `littlecedar-llamacpp` `upstream-<ref>-<date>` digest supersedes `b80ec40-20261210`.

## [nemotron-3.5-lightning-30b-a3b-nvfp4-vllm](../../attic/explore/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml)

vLLM · **1 node (TP=1)** · **kept 2026-10-21 — fastest C1 of any single-node chat arm here; retired
2026-12-22** to
[`attic/explore/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml`](../../attic/explore/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml)
as the #2-ranked conservation retirement at base `62b34484` (score 43.5) for the two `recipes/muse/`
Muse-Glimmer 1.5 arms. The recipe is frozen provenance; the measurements below remain its record.

*Engine: the shipped `ghcr.io/spark-arena/dgx-vllm-eugr-nightly@sha256:cc47adc1…` (vLLM
0.32.0rc1.dev301+g1ac942555). No new image, no fork.*

- **Model:** `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4` — Nemotron-H hybrid (Mamba-2 + MoE +
  attention, 52 layers, 30B total / 3B active), **20.10 GiB** on the Hub, pinned `bee7596…`; OpenMDW-1.1,
  ungated. The checkpoint carries its own `quantization_config`, auto-detected as **`modelopt_mixed`**;
  NVFP4 GEMM runs on `MarlinNvFp4LinearKernel`, the MoE takes **MARLIN** out of the eight backends the
  engine offers, attention and the Mamba SSU both land on FlashInfer.
- **Boot:** TTR **≈ 6 min** including the 20.1 GiB first download (weights 17.82 GiB loaded in 228.6 s,
  51 piecewise + 2 full CUDA graphs). `/v1/models` → the repo id with **`max_model_len 32768`**, `/health`
  200. KV **10,703,667 tokens** (78.06 GiB at util 0.85) = 326.65× at the served window.
- **Serving traps (each costs an hour):** `--mamba-cache-mode align` from the vendor's flag line is
  **deprecated in this build and does nothing** — Mamba prefix caching follows `--enable-prefix-caching`,
  and the engine forces `mamba_ssm_cache_dtype=float32` for NemotronH itself. CUDA-graph memory profiling
  (default) makes `--gpu-memory-utilization 0.85` effectively **0.8263**; raise it to ~0.874 for a true
  0.85. `vllm/vllm-openai` images declare `ENTRYPOINT ["vllm","serve"]`; this one is NVIDIA's exec wrapper,
  but the recipe clears it so the serve line is the whole command.
- **Measured:** C1 **63.27 ± 0.65 t/s** (peak 65.67) at d0 pp2048/tg128, 3 runs/cell — above Laguna-XS-2.1
  (57.4), Kolibri-1 (47.3) and Laguna-M.1 TP=2 (12.85 C1) in this lane, at 20.1 GiB of weights.
  Ladder **63.27 / 90.81 / 122.27 / 144.15** t/s at c1/2/5/10 (still rising at c10); prefill flat
  **6,142 ± 34 → 6,235 ± 10** t/s; e2e ttft 335.8 → 2,048.3 ms.
- **Campaign ladder (2026-11-03, tp12, `.35`):** C1 **63.37 ± 1.60** · C2 **93.32 ± 1.83** · C5
  **122.71 ± 1.30** · C10 **145.01 ± 1.23 t/s** @ d0, pp2048/tg128, n=5 — reproduces the shipped
  row (63.27 / 90.81 / 122.27 / 144.15) within 3 %, still rising at c10; standard suite
  **87**/100 (15/15, `tool-eval-bench` 2.6.0; deployability 82, responsiveness 69). Receipt
  `~/benchmarks/tp12-20261103/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm/` (`ladder.json`,
  `house.json`).
- **Quality:** house **37/37** (easy 19/19, hard 18/18) with `--max-tokens 2048`. **The budget is part of
  the result:** the first pass at 1024 scored 36/37, missing only `big-1` (`11111` for `1111111110`) —
  re-asked at 2048 the same greedy request answers correctly after **1018 reasoning tokens** with
  `finish=stop`, so that miss was a truncation, not a capability gap. Thinking is on, so budget **≥ 1536**
  completion tokens for any reasoning arm on this instrument.
- **Tool calling:** PASS — `finish_reason: tool_calls` with `get_weather({"location": "Paris",
  "unit": "celsius"})` (populated arguments) under `--tool-call-parser qwen3_coder` and
  `--reasoning-parser nemotron_v3`.
- **Thinking-off, measured — and the number above is thinking-on.** Decode rate and TTFT are
  **mode-independent**: 62.74 t/s thinking-on vs 62.73 off, and on the recipe serve 63.85 vs 63.49, all
  inside each other's spread. Quality is not: house **37/37 thinking-on vs 32/37 off**, the five losses
  being `wp-3`, all three `hard-arith` items and `trick-3`. So the shipped **63.27 t/s and the 37/37 are
  both thinking-on**, the default — and the reasoning channel is **load-bearing for arithmetic and the
  trap items**. A caller must not turn thinking off to save time on this arm; it buys no throughput and
  costs five quality items.
- **First-boot fragility, seen once:** the very first `sparkrun` boot died inside PIECEWISE CUDA-graph
  capture with `CUDA error: an illegal instruction`. It did **not** reproduce across five further
  boots/variants on the same node and image (repo-id with and without `--mamba-cache-mode align`,
  local-path + `--revision`, and a fresh boot). **Retry once before debugging it** — and it is not a
  reason to set the deprecated mamba flag.
- **Not measured here:** needle, ARC/GSM8K, BFCL/TEB, and the vendor's DSpark/DFlash drafters (separate
  repos + `--speculative-algorithm` + block size). The ladder cells spend their 128 generated tokens
  inside reasoning.
- **Receipt:** `head:~/benchmarks/reasoning-candidates-20261021/` (`REPORT.md`, `house.json` @1024 =
  36/37, `house-2048.json` = 37/37, `ladder.json`, `serve.log`).

## Kolibri-1 1M constant-state (eval-only, not a recipe)

**Non-shipped, and must stay that way.** The `tfwnotops/Kolibri-1-78B-…-1M-ConstantKV` release is
**PolyForm-Noncommercial-1.0.0**: it was run from a scratch clone outside the registry, and **no
recipe or mod exists for it**. Measured 2026-10-18, receipt `~/benchmarks/kolibri-state-20261018/`.
*(The shipped Kolibri-1 FP8 base was archived 2026-10-19 — this eval predates that call and stays as
lane history; nothing here is shippable.)*

- **The SM121 question is closed:** the plugin patches FlashInfer for fp8 KV on this chip cleanly —
  FlashInfer's own resolver logs `arch=sm121, kv_cache_dtype=torch.float8_e4m3fn` after the plugin
  swaps its impl, and the boot log carries zero tracebacks.
- **A 1M request is answered with the state active:** a **999,155-token** needle PASSES in **829.7 s**
  (depth 10, `finish_reason: stop`) while `GPU KV cache usage: 0.2 %` of a 10,631,939-token /
  16.15 GiB pool — a native fp8 cache would need 9.5 % of it for the same request.
- **The real cost is the host archive, not attention state:** one 1M request measured **10.44 GiB** of
  host memory (4.76 → 15.20 GiB cgroup peak; host `MemAvailable` fell 11.08 GiB), against the
  release's billed **0.208 GB** — **~54× under**. So on a 121 GiB GB10 the 1M concurrency of this arm
  is **1**, not the 4 `state.rows: auto` assumes (four rows would need ~43 GB, and one request left
  3.9 GiB free).

## Kolibri-1.1 (2026-12-01 checkpoint census)

Lane **explore** — Kolibri's tracked home (the retired Kolibri-1 GGUF/vLLM arms sit in
`attic/explore/`). Paper decision from the 2026-12-01 checkpoint census; no boot ran.

- **New checkpoint, new architecture string**: repo id `Aleph-Alpha/Kolibri-1.1` at sha
  `bfc33150d363`, `model_type: kolibri1_1`, `Kolibri1_1ForCausalLM`; 50 layers (2 dense + 48 MoE),
  384 routed experts top-6 plus one shared, hidden 2,560, vocab 128,000, 262,144 native context
  (card: up to 1,048,576). The card states it continues from a Kolibri-1 mid-training checkpoint
  and adds 4:1 sliding-window-to-sparse attention. **VERIFIED.**
- **Weights**: 75,112,665,344 params; 72,721,367,040 FP8_E4M3 plus 2,391,298,304 BF16; 31 shards
  totalling 77,556,017,718 B. FP8 block 128×128 with gates and `lm_head` unconverted. **VERIFIED**
  (API + config).
- **Engine**: vLLM `main` registers `Kolibri1ForCausalLM` only, not `kolibri1_1`. The vendor plugin
  v2.0.0 (`pyproject`: `vllm>=0.33.0,<0.34.0`, sparse-attention kernels) postdates the resident vLLM
  0.32.0rc1, and the vendor GHCR image is recorded in `attic/explore/kolibri-1-78b-fp8-vllm.yaml`
  as amd64-only, so GB10 needs a stock arm64 vLLM 0.33 image plus the plugin. llama.cpp PR #32891
  (`kolibri1_1`) is **open** at head `5f4d2228`, so the shipped `b80ec40` llama.cpp image cannot
  load the GGUFs either. **VERIFIED** (vLLM doc, GitHub API).
- **Quantizations**: FP8 original; GGUF Q3_K_M 35.98 GB, Q4_K_M 45.51 GB, Q8_0 80.0 GB, plus
  1.75–2.25 bpw packs in `Aleph-Alpha/Kolibri-1.1-GGUF`. **VERIFIED** (tree sizes).
- **Overlap**: existing arms serve Kolibri-1, not 1.1 — `recipes/explore/kolibri-1-apex-24bpw-llamacpp.yaml`
  and the `attic/explore/` vLLM/GGUF set, pinned at `258cae8f`. That repo's head is now `59859a13`
  (2026-11-23), a drift in the retired arms only.
- **Fit**: 72.2 GiB of weights on a 128 GB node leaves roughly 45 GiB for KV, enough for the native
  262,144 window at low concurrency; 2 nodes for long context at higher concurrency.
- **Verdict: needs a build** — vLLM 0.33 arm64 image plus `aleph-alpha-inference` v2, or llama.cpp
  at PR #32891. Frozen queue row `explore-kolibri-1.1-fp8` (in the archived queue). Not verified:
  sm121 behavior of the Kolibri vendor plugin.

## [spark-x2.6-4b-bf16-sglang](spark-x2.6-4b-bf16-sglang.yaml)

SGLang · **1 node (TP=1)** · **measured control, 2026-10-22 — bf16 C1 20.38 fails its own ≥25 t/s bar**.

*Engine: stock upstream, no fork, no mod, nothing staged. `lmsysorg/sglang:v1.0.0-cu130@sha256:02dea624…`
ships `srt/models/spark2_5.py` (`Spark2_5ForCausalLM`, per-layer sliding-window RadixAttention, per-type
rope — full layers 5e6/0.25, sliding 1e4/1.0), registers the card's `--tool-call-parser spark25`, and the
checkpoint carries its own `chat_template.jinja`, so there is no `--chat-template` line. The 2026-10-22
measurement below ran on the superseded `v0.5.22-cu130@e3a4f060…`; the 2026-12-01 CVE re-pin moved the
lane to the digest above, where it booted PASS (`sglang 1.0.0`, chat `PONG`).*

- **Model:** `XHToken/Spark-X2.6-4B` — 4.11B dense, 36 layers of which **9 full-attention / 27
  sliding-window (window 512)**, GQA 16 heads / 4 KV heads, `head_dim 256`, `hidden 2560`, tied
  embeddings, Apache-2.0, pinned `66e3ae7b…`. Card window 1,048,576; shipped window **131,072**.
- **Boot:** TTR **167.4 s port-open / 252.5 s HTTP-ready** after a 7.67 GiB distribution (288.4 s);
  `/v1/models` → the repo id with **`max_model_len 131072`**; `server_args` carries `--revision
  66e3ae7b…`, `qwen3` reasoning and `spark25` tool parsers, `mem_fraction_static 0.85`; weights 9.27 GB
  in 48.7 s; default `flashinfer` attention backend.
- **Memory — the number an operator gets wrong:** sparkrun's estimator prints "KV demand 18.0 GiB at
  131,072", which is the *all-36-layers-full* arithmetic. The hybrid split makes it **84.48 GB of pooled
  KV**: full pool **723,730 tok (24.84 GB)** + sliding pool **578,984 tok (59.64 GB)**, 14.80 GB spare
  under util 0.85. So the shipped window holds **5.52×** concurrency, and the vendor's 1,048,576 would
  need ~8× that — a multi-node artifact, not a flag.
- **Measured (d0, pp 2048 / tg 128, n=5, decode rows only):** C1 **20.38 ± 0.09** t/s (20.24–20.51); ladder
  **20.38 / 46.38 / 99.27 / 156.20** at c1/2/5/10, still rising at the cap, where the ceiling is
  `max_num_seqs: 32`, not the pool. Prefill 5,259 → 7,499 t/s; TTFR 403 → 1,891 ms.
- **Concurrency knob, one knob, same window:** `--max-running-requests` **96 vs this 32** gave c1
  20.75 ± 0.40 / c2 48.46 ± 1.22 / c5 96.31 ± 6.57 / c10 156.94 ± 0.47 t/s — every delta inside one
  sigma (c10 +0.5 %), so **32 stays**. Ten streams never approached the clamp; the pool at 96 was
  743,780 tokens (7.7k per sequence at full occupancy), so the ladder's ceiling was never the clamp.
- **Falsifier, fired:** the recipe pre-registered "bf16 C1 < 25 t/s demotes bf16 to a control" against the
  8.22 GB weight-traffic roofline (~33 t/s at ~273 GB/s). 20.38 is **61 % of it**, so bf16 is not the
  tier candidate — it is the control that the **FP8/INT8 tiers (4.45 GB each, ≈2× that ceiling)** have to
  beat. That A/B has since run: the FP8 tier doubles C1 at every rung and ties the house score on its
  rerun, so this file is the **accuracy control** and the FP8 arm is the fast tier.
- **Quality:** house **37/37** (19/19 easy, 18/18 hard, 111/111 requests, no flaky) at `--max-tokens 4096`
  on the served default, which is **thinking-on**. Same instrument with
  `chat_template_kwargs {"enable_thinking": false}`: **90/111 = 81.1 %**, **30/37** stable tasks — the
  reasoning channel is load-bearing here too, so a caller must not turn it off to save time.
- **Contract, confirmed on the wire:** default → `reasoning_content` populated (`reasoning_tokens: 18`);
  `enable_thinking: false` → zero reasoning tokens, 2 completion tokens; `reasoning_effort: "low"`
  accepted (not raised); one tool definition returns `finish_reason: tool_calls` with
  `get_weather({"city":"Lisbon"})` parsed by `spark25`.
- **Instrument change:** `tools/quality-battery.py` gained `--thinking on|off`, which sends
  `chat_template_kwargs {"enable_thinking": bool}`; unset sends nothing, so every earlier lane's request
  bytes are unchanged. The thinking-on row above predates the flag and is the served default.
- **Not measured:** needle, ARC/GSM8K, BFCL/TEB, the INT8/INT4 tiers, and any decode-side knob.
- **Receipt:** `head:~/benchmarks/spark-x26-20261022/` (`README.md`, `boot.log`, `serve.log`,
  `ladder.{yaml,json,csv}`, `battery-thinking-{on,off}.json`). Task
  `sparkrun_31a011c489646cf6_2d38dfc4605e` on `.30`, 0 containers before and after.

### The main-image gate (2026-10-25, window 3) — this arm is the instrument

`sglang-main-arm64:6563312` (sglang `main` @ `65633129…`, built on the head 2026-10-24, image
`fe903216cd88`) was boot-gated with this recipe at `-o container=…` — the arm is single-node,
pool-resident, and carries the 2026-10-22 `.30` control, so it is the cheapest like-for-like probe
of a candidate base image. Attempt 1 failed at tokenizer load: the **pool snapshot for
`XHToken/Spark-X2.6-4B` held only `config.json`** — the body did not survive the BeeGFS migration
dedup; one `hf download` (8,239,287,315 B, rc=0) restored it. Gate 1 (C1 n=3): 21.3 t/s. The owner
then raised the bar to the full breakfast (2026-10-25): ladder n=5 decode rows **C1 20.88 / C2
49.53 / C5 99.30 / C10 159.43** vs the control's 20.38 / 46.38 / 99.27 / 156.20 — every delta
inside the run-to-run band (+2.5 / +6.8 / +0.0 / +2.1 %) — and **house 37/37** (134.1 s). Verdict:
**the main image is indistinguishable from the v0.5.22 pin on this arm and passes the adoption
bar**; both `.30` measurements carry the controller-load caveat, but the control carries it too, so
the comparison holds. Receipts `head:~/benchmarks/tp4-window3-20261024/`
(`gate-main-image-launch{,2}.log`, `gate-c1.*`, `gate-full-ladder.*`, `suite-gate-full/`,
`gate-full-node30-serve.log`), tasks `…_57452cfd0e37` / `…_d250d3ad4a0c`, 0 containers after.

## `zz-spark-x26-main-image-sglang` — retired 2026-10-30

The main-image boot-gate probe is **closed and moved to `attic/explore/`**: the gate is answered
(the main-tree image carries the shape indistinguishably from the pinned one — every ladder cell
within 0.3 %, suite 87 both) and its `container:` is a fleet-local tag with no registry behind it, so
no fresh node can pull it. The measurements, both windows and the disposition are in
[`attic/explore/AGENTS.md`](../../attic/explore/AGENTS.md#zz-spark-x26-main-image-sglang--main-image-boot-gate-probe-closed-retired-2026-10-30).

The arm itself — `spark-x2.6-4b-bf16-sglang` — is untouched, and the gate section above stays as the
record of how the probe was run.

## [zz-spark-x2.6-4b-fp8-ngram-sglang](../../attic/explore/zz-spark-x2.6-4b-fp8-ngram-sglang.yaml)

**Retired 2026-11-20** to
[`attic/explore/zz-spark-x2.6-4b-fp8-ngram-sglang.yaml`](../../attic/explore/zz-spark-x2.6-4b-fp8-ngram-sglang.yaml)
— **measured-rejected, 2026-10-25**: NGRAM spec decode is slower than plain decoding at every rung.
Paired, same node `.30`, same window, n=5: NGRAM **38.0 / 69.6 / 134.7 / 189.0** against plain
**40.3 / 75.7 / 143.8 / 214.8** t/s at c1/2/5/10 — **−5.7 % C1 to −12.0 % C10** — so the
pre-registered falsifier (spec C1 ≤ plain C1) fired and there was no breadth sweep: verify cost grew
faster than acceptance on a 4B dense whose plain decode is already at 5.3× its C1 by c10. The route
existed because the checkpoint carries no mtp/nextn/draft keys (config read 2026-10-25) and the
16-repo family census has no drafter. Receipt `head:~/benchmarks/tplt4-20261024/sparkx26/`
(`ladder-ngram.yaml`, `ladder-plain-ctl30.yaml`); serve stopped by literal task id, 0 containers after.

## [zz-spark-x2.6-4b-int8-sglang](../../attic/explore/zz-spark-x2.6-4b-int8-sglang.yaml)

**Retired 2026-11-20** to
[`attic/explore/zz-spark-x2.6-4b-int8-sglang.yaml`](../../attic/explore/zz-spark-x2.6-4b-int8-sglang.yaml)
— **measured-rejected, 2026-10-22 at the kernel level**: the engine has no INT8 GEMM for GB10.
`XHToken/Spark-X2.6-4B-INT8` (4.47 GB W8A8, quant auto-detected, no `--quantization` flag) loads in
**28.08 s / 5.47 GB** with 107.82 GB free, then dies **57 s in, before serving one request**, during
prefill CUDA-graph capture: `compressed_tensors_w8a8_int8.apply_weights` → `sgl_kernel/gemm.py::
int8_scaled_mm` → **`NotImplementedError: No implemented int8_scaled_mm for current compute
capability`**. GB10 is **sm_121** and the pinned `v0.5.22-cu130` build ships no INT8 GEMM kernel for
it, so no ladder or quality cell exists and no recipe knob reaches it — the only unlock is a newer
`sgl_kernel`. Do not re-boot INT8 on that image; the FP8 tier gives the same 4.47 GB footprint with a
working kernel at 2× the bf16 control's C1. Re-booted 2026-11-03 (21:46:01, one free node) and failed
identically at t=98 s, so the verdict stands. Receipt `head:~/benchmarks/spark-x26-20261022/`
(`boot-int8.log`, `serve-int8.log`); task `sparkrun_f30a2cdba68653a9_64af2f7668b6` on `.35`,
container removed, 0 containers after.

## [ternary-bonsai-2-9b-q2_0-llamacpp](ternary-bonsai-2-9b-q2_0-llamacpp.yaml)

llama.cpp (upstream `9df0b73-cu130` image, full `prism.hadamard.*` loader) · **1 node (TP=1)** ·
**shipped 2026-10-25 — passes the easy-traffic gate** (C1 ≥ 69.28, C10 ≥ 116.27, house ≥ 36/37
all cleared); a gate-passing alternative, not the selected arm — Mellum2.1 keeps the SELECTED row.

- **Gate result (2026-10-24/25, two boots):** the first ladder/house ran on `.30` (controller-load
  caveat: C1 80.6 PASS / house 36/37 PASS / **C10 107.6, 7.5 % short**); the deciding confirm on a
  quiet `.35` (n=5, `--fresh`, parallel 10, same recipe/image/pin) cleared it —
  **C1 75.51 ± 1.38 / C2 129.24 ± 0.76 / C5 151.95 ± 1.21 / C10 129.79 ± 0.90**, house **36/37** @4096
  thinking-on (miss: `hard-rev`). Bars: C1 ≥ 69.28, C10 ≥ 116.27, house ≥ 36/37 — all three PASS,
  and the `.30` C10 deficit is attributed to controller/mgmtd host load, not the arm. The ladder
  shape **peaks at five streams** (C5 151.95 > C10 129.79 > C2 129.24) — the same genuine
  five-stream peak Mellum2.1 showed, acceptable under the amended gate leg (2) (`QUESTIONS.md #1`)
  because the ten-slot C10 clears the absolute bar.
- **Why it matters:** 2.38 GiB of ternary Q2_0 weights (~1/5 of Mellum's resident footprint) at
  70 % of Mellum's C10 and 68 % of its C1 — the smallest resident footprint of any gate-passing
  arm. Vision (mmproj Q8_0) round-trips (solid-red PNG → "Red"); base64 data-URI images fail in
  this build, use an http URL. Thinking defaults on — budget ≥ 8,192 tokens.
- **Launch trap (recorded 2026-10-25):** a bare `-H` launch builds an anonymous cluster and runs
  sparkrun's GGUF quant matcher at preparation, which dies on `ambiguous GGUF selection` (the
  `*Q2_0*` glob hits `PQ2_0`/`PQ2_0-MTP` too). Launch against `--cluster WOPR`
  (`distribution.model.enabled: false`) — consistent with the recipe's own matcher warning and
  `AGENTS.md`'s anonymous-cluster caveat.
- **Receipts:** `head:~/benchmarks/tp4-lane-20261024/bonsai/` (boot1 functional, ladder/house on
  `.30`), `head:~/benchmarks/tplt4-20261024/bonsai/` (quiet-node ladder + house). TODO item:
  `mad-science/TODO.md` §explore.

## [zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm](../../attic/explore/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm.yaml)

**Retired to `attic/explore/` 2026-11-19** (with its second-boot twin
[`…-boot2.yaml`](../../attic/explore/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm-boot2.yaml)): the cells below are the
arm's whole record, and the lane query they answered is closed.

`reflection/Beam-1.0-501B-A23B-NVFP4` (501.3B-total / 23.4B-active sparse MoE, 1M window) on
the quartet, engine `vllm/vllm-openai:reflection-beam` (a non-release vendor dev build — the
only published runtime for `BeamForCausalLM`). A capability arm, never the easy-traffic
candidate. Boot-gate PASSED window 3 (kernel falsifier never fired; record `recipes/ds4/DEEPSEEK.md`
§18.4); the window-4 screen ran the pre-registered cells:

- **Parser engagement PASS (2026-10-26):** the card's `--reasoning-parser beam` /
  `--tool-call-parser beam` are in the recipe (commit 5141c20); `server_args` carries all
  three flags with `--enable-auto-tool-choice`, the smoke content is clean (17×23=391, no
  `<|channel|>` markers), and `reasoning_tokens` populate — the Harmony analysis channel
  parses into `reasoning_content`.
- **Cell (b) PASS:** house **37/37 @4096 thinking-on** (easy 19/19, hard 18/18) on boot 1;
  needle **20/20** at 32,768 and 131,072 (10 depths each) at `--max-tokens 512`. The first
  needle run (0/3) was a **budget-truncation artifact**, not a miss: `finish_reason: length`
  with 61 of 64 completion tokens spent reasoning — the model reasons at max effort (~512
  tokens), so the needle needs the 512 budget (receipts `beam-b1-needle-*.json`).
- **Cell (c) BFCL (partial, tool_choice auto, `--max-tokens 4096`):** the tool-call contract
  works end to end — `finish_reason: tool_calls` with structured arguments on clean probes.
  Scored per-question: simple ~360/400, multiple 115/200 scored-in-run, parallel-family
  misses concentrate in `parallel_function_checker_no_order` (wrong_count /
  cannot_find_match — multi-call formatting), irrelevance 26/30 sampled. The eval-suite
  wrapper stalled 52 min on the tools leg (0 requests served) while direct probes answered
  in 5–18 s — an instrument finding (`bfcl-eval` serial + a 4096-token reasoning budget on a
  max-effort model), not a serve defect. Full-category completion deferred (~30 min per
  category on this arm); receipts `beam-b1-bfcl*.log/json`.
- **Cell (d) DFlash2 A/B:** boot 1 is the no-spec baseline — decode ladder C1 26.20 / C2
  40.66 / C5 63.96 / C10 69.80 t/s aggregate (`beam-b1-ladder.json`). The treatment boot
  carries the vendor's DFlash2 line with window-4 fixes recorded in the recipe history:
  JSON must be inline in the folded `command:` (sparkrun `-o` strips double quotes — dry-run
  proven); comment lines inside the fold become literal arguments; the drafter is named by
  its POOL SNAPSHOT PATH (vLLM's SpeculativeConfig cannot resolve a repo id under
  `HF_HUB_OFFLINE`); and the drafter attention backend is a three-way bind — FLASH_ATTN
  rejects the serve's fp8 KV, FLASHINFER only rejects adaptive verification's device-cpu
  query lens, and unset selects neither, so the shipped pairing is **FLASHINFER + adaptive
  verification OFF** (full 7-token draft verified every step, the vendor's documented
  alternative). **Owner drafter policy 2026-10-26:** the drafter stays attached regardless
  of the measured delta — drafters are optimistically included, exempt from the delta bar.

Receipts: `head:~/benchmarks/tp4-window4-20261026/` (preregistrations, per-attempt serve
  logs, ladder/BFCL/needle JSON). TODO item: `mad-science/TODO.md` §Retry queue window 4.

## [zz-ernie-5.5-flash-base-tp4-sglang](../../attic/explore/zz-ernie-5.5-flash-base-tp4-sglang.yaml)

**Retired to `attic/explore/` 2026-11-19** — the boot below is a refused-boot record, and the
FlashInfer-sparse route arm carries the lane's live line.

SGLang (nightly `nightly-dev-cu13-20261110-4a5c6b8f`, arm64) · **4 nodes (TP=4)** · **DRAFT probe,
Control for the shipped route arm — body staged and image-proven 2026-11-10, boot refused by the engine
(FlashMLA has no SM12x sparse-decode kernel).**

`baidu/ERNIE-5.5-Flash-Base` — 280B-total / ~14B-active MoE, 43 layers at hidden 4096, top-10 of 512
routed experts, vocab 201,216, 1M `max_position_embeddings`, weights FP8 e4m3 with ue8m0 block scales
at 128×128. TP=4 is forced by size, not by taste: 128 shards measure 288,464,891,869 B = 268.65 GiB,
so TP=4 is 67.16 GiB per rank against 121.69 GiB unified, while TP=2 would need 134.3 GiB and could
not load.

**Engine route.** No release carries the arch. `srt/models/ernie55.py` (with `ernie55_nextn.py` and
`ernie55_dspark.py`) landed on SGLang `main` at `ed61eca1` (2026-11-06) with an import fix at
`6d1ce5b8` (2026-11-07); it is absent from v0.5.22, v0.5.23, the `dev-cu13` tag and the local
`sglang-main-arm64:6563312` build, and vLLM has no `ernie5_5_moe`. This arm therefore pins the
2026-11-10 nightly — main `4a5c6b8f`, arm64 manifest `sha256:59197db6…`, tag index
`sha256:d4a56f6f…`, resolved image id `97de25b1…`, 38 GB — which is a **pull, not a build**, and
public on Docker Hub so every rank can fetch it. Proven inside that container:
`python3 -c "import sglang.srt.models.ernie55"` prints `IMPORT OK
/sgl-workspace/sglang/python/sglang/srt/models/ernie55.py` (sglang `0.0.0.dev1+g4a5c6b8f6`), and
`sglang serve --help` carries both `--enable-metrics` and `--enable-cache-report` (both exist in the
pinned tree's `observability.py` / `serving.py`, which is what the metrics-rollout guard checks).

**Body.** Revision `028544b2ffceea189b2d8768ed2b9d09b06f2343` staged on the pool and verified against
the Hub's own `/tree/<sha>?recursive=1` listing by name+size: 139/139 files, 288,464,891,869 B on both
sides, missing=0, size mismatches=0. The pin is the identity — a SHA-keyed fetch writes no `refs/`
entry, and `refs/main` moves under the owner's cache-wide sweep, so a boot that resolved it could
serve a half-present tree.

**Window and KV.** `max_model_len: 131072` is the only context upstream's own e2e test validates
(`test/registered/e2e/models/test_ernie55_flash.py`: four B200s, GSM8K ≥ 0.93). The engine's own
sizing, read from the pinned tree: 6 full-context MLA layers cost 788 B/token each (656 B fp8 latent
via `fp8_ds_mla_row_width(512, 64)` + 132 B DSA index key), 37 HCA layers at compression ratio 128
cost 5.125 B each, and the 0.1 `swa_full_tokens_ratio` adds 2,427 B/token — about **7.2 KiB/token**.
At `mem_fraction_static 0.78` a 121.69 GiB device gives a 94.92 GiB static budget; minus 67.16 GiB of
weights that is **27.76 GiB for KV**, i.e. ~4.06M tokens. 131072 costs **0.90 GiB** of it (3.2 %) and
leaves ~29 more full windows; `max_running_requests` 64 (the ladder tops at C10). The checkpoint's 1M
is **unproven by fit here** and is not promised — only a winner re-checks it.

**No chat template.** `tokenizer_config.json` carries none and `chat_template.jinja` is 404, so
`/v1/chat/completions` has no prompt contract on this checkpoint; `/v1/completions` is the answering
endpoint until a template is staged (the ds4 template-overlay is the prior art). This is a finding
about the checkpoint, not a boot blocker.

**License: new class, shipped under obligations 2026-11-11.** ERNIE 5.5 Flash Base Model License
v1.0 — free non-commercial use; commercial use permitted only up to US$50 M annual revenue, with
attribution and a one-time written notice (§4.2), otherwise separate authorization (§4.3). That is
neither an Apache/MIT nor a non-commercial-only class; the owner ruled it shippable with those
obligations on 2026-11-11, and the promoted route arm below carries the banner, the caveats and the
index row. This control stays a `zz-` probe for the engine reason only (FlashMLA has no SM12x sparse
decode), not for licensing.

**Staging throughput (fleet fact).** HF caps one connection at ~1.5 MB/s from this head (two 12 s
`resolve` probes: 1.54 and 1.60 MB/s); the default 8 workers gave 12 MB/s (~6 h for this body) and
`--max-workers 32` gave **150.4 MB/s** over a 60 s window. A concurrent 37 GB docker pull shares the
2.5 GbE NIC and stalled on its last layers for ~60 min; killing and restarting it with the fetch
paused finished it in 130 s, so *pause the stage to unblock a pull*, not the reverse.

**Boot: BLOCKED at decode-graph capture — FlashMLA sparse decode has no SM121 build (2026-11-10).**
Task `sparkrun_e59088ba4d0f3858_3780b01ec8c1` on `.31`–`.34` loaded all 128 shards
(`Load weight begin avail mem=108.61 GB`, `Detected fp8 checkpoint.`, `Found local HF snapshot …
snapshots/028544b2…; skipping download` — the resolved path is the pinned snapshot, which is the
difference from the ds4 overlay launcher that follows `refs/main`), then died inside decode CUDA-graph
capture at `avail mem=23.34 GB`:

```
Exception: Capture cuda graph failed: sparse_attn_decode_interface,
/flashmla/csrc_legacy/api/sparse_decode.cpp:386,
Unsupported architecture for sparse decode fwd
```

**Corrected mechanism (desk audit 2026-11-10; the boot result above stands).** The pin is not a flag
and not the arg resolver: `--dsa-*` is resolved first, then `Ernie5_5MlaAttnBackend.__init__`
**assigns over it** after `super().__init__()` — `self.dsa_prefill_impl = self.dsa_decode_impl =
"flashmla_sparse"` (`srt/layers/attention/ernie55_backend.py:83-85`, comment "Learnable sinks are only
wired into flashmla_sparse"). So `--dsa-decode-backend flashinfer_sparse_mla` is refused by the
parent's GLM-only whitelist (`kernels/ops/attention/flash_mla_sm120.py:678-713`) and every other
value is silently discarded — no flag retry is warranted, and the reason is engine wiring, not the
chip. FlashMLA really has no SM12x build, twice over: `setup.py:29` builds `sm_100a`/`sm_103a` only at
HEAD `395cb3af` (2026-10-27), the shipped wheel's cubins are `sm_90a/100a/103a/107a` with no 12x, and
the gate is `is_sm100f() { return major == 10; }` (`csrc_legacy/api/common.h:94-96` at
`sgl-project/FlashMLA@46b6727a`, raise at `csrc_legacy/api/sparse_decode.cpp:386`). Patching that gate
would not be enough either: the decode kernel's plan is `static_assert(smem_size <= 227*1024)` with
`cudaFuncSetAttribute(MaxDynamicSharedMemorySize, …)` (`csrc/kernels/sm100/decode/sparse/head64/kernel.cuh:892-894`
at `ba89a3466`), and GB10's opt-in dynamic smem measures **101,376 B** (probe on `.30`, 2026-11-10),
the wall upstream's SM120 report hit at `kernel.cuh:729` (`FlashMLA#124`, 2026-10-01). The engine's
three suggested workarounds cannot help, so decode fails with or without a captured graph.
**FlashInfer is not the blocker it looked like:** the same image carries 0.7.3, whose
`mla/_sparse_mla_sm120` declares `@supported_compute_capability([120, 121])`, carries an `attn_sink`
contract and the envelope ERNIE lands in exactly (d_qk 576, d_v 512, 656 B/token, 16 heads at TP=4,
topk 2048 → the DSv3.2 family, `_sparse_mla_sm120/_policy.py:134`). What does not fit is the wiring:
the `top-k + last window` append lives only inside ERNIE's `_forward_flashmla_sparse`
(`ernie55_backend.py:180-189`), so an impl switch loses the window; `topk_length` never reaches
`_forward_flashinfer_sparse_mla` (`dsa_backend.py:3545-3572`); the sink gate raises for any other impl
(`:2815-2818`); and the adapter passes no `sinks`. **Verdict: no single flag exists on any public
image — the unlock is a five-site backend switch in SGLang, i.e. `sgl-project/sglang#31481` (open
since 2026-07-16, +864/−7), not a recipe change.** Per-rank `MemAvailable` minima over the boot were **14.79 / 14.98 / 14.98 / 15.04 GiB**
against the untouched 6.0 GiB floor, so the fit arithmetic was never contradicted — it was never
reached. Teardown verified `ctns=0 vols=0` on all four ranks. Receipt:
`head:~/benchmarks/ernie-tp4-20261110/` (`RECEIPT.md`, `serve-reaped-…node_0.log`, `mem-10_0_4_3*.log`).

**Instrument lesson (cost one boot).** The first attempt was killed by our own watchdog, not by the
engine: `boot-watchdog.py` builds `sparkrun_<task-id>_node_0`, and passing the id as `sparkrun status`
prints it (with the `sparkrun_` prefix) produced `sparkrun_sparkrun_…_node_0`, which never exists — the
tool armed anyway, sat in `dead_candidate` from t=0 and its 120 s `--dead-grace` fired `sparkrun stop`
at 09:43:44Z while the sampler's minimum was 37.3 GiB and shard load sat at 13/128. **A watchdog log
whose last lines are `nothing captured` + `sparkrun stop` is a failed instrument, not a dead boot** —
check the sampler and the kernel log before recording a verdict.

## [ernie-5.5-flash-base-tp4-flashinfer-sparse-sglang](ernie-5.5-flash-base-tp4-flashinfer-sparse-sglang.yaml)

SGLang 2026-11-10 nightly · **4 nodes (TP=4)** · **SHIPPED 2026-11-11 — booted and measured 2026-11-10
through the campaign runner's own quartet window: 0-shot GSM8K 95.0 %, window falsifier T-pass /
N-silent / C-pass (QA form)**.

The route arm for the FlashMLA-blocked control above: byte-identical image pin, revision, command
and readiness, plus the lane mod
[`mods/ernie55-flashinfer-sparse-sglang`](mods/ernie55-flashinfer-sparse-sglang/README.md), which
patches five engine sites so the six MLA layers run FlashInfer's SM120/121 sparse-MLA kernel with
the `top-k + last window` page set, its per-row length, and the per-head learnable sink. No flag can
do this: `Ernie5_5MlaAttnBackend.__init__` assigns `flashmla_sparse` after `super().__init__()`, and
the model override refuses every other `--dsa-*` value.

**Site 5 is the safety site.** The indexer's candidate range is `seq_len - window`, so the trailing
`window` (128) tokens are unreachable except through `append_window_to_topk`; a port that only
switches the impl drops them and produces wrong logits with no error. The mod keeps the engine's own
append call and passes its per-row length as the sparse route's `seq_lens`.

**Established before the boot** (desk audit 2026-11-10, VERIFIED; Boot B's own parameter lines
confirmed it): ERNIE's per-rank shape is inside
the kernel envelope — 16 q-heads at TP=4, topk 2176 (2048 + 128, aligned), 656 B/token, page 64,
decode at most 64 tokens, `supports_decode` true for 8/16/32/64 heads; the pool writes arbitrary
`amax/448` fp32 tile scales (`kv_scale_ue8m0` is false outside Kimi), which is the
`kv_scale_format="arbitrary_fp32"` route GLM DSA already runs on this board; the sink is the same
float32 `(num_heads,)` tensor whose contract both kernels document as
`lse' = log(exp(lse) + exp(sink))`. The mod's launch-time verify fails closed on all of it.

### Shipped 2026-11-11 — the license ruling and the serving contract

The checkpoint's class was the only thing holding this arm as a `zz-` probe. The owner ruled it
shippable 2026-11-11, and the obligations now travel with the arm everywhere it is documented
(recipe banner and `metadata.caveats`, this section, the root index row): **attribution** to Baidu
as the model's licensor, and a **one-time written notice** to the licensor before commercial use
(§4.2). Commercial use is permitted only up to US$50 M annual revenue; above that it needs separate
authorization (§4.3). The serving contract ships with it: **`/v1/completions` only** — the
checkpoint carries no chat template, so there is no `/v1/chat/completions` prompt contract — and the
window falsifier's **imperative form fails its control at 4,264 and 17,940 prompt tokens**
(`head:~/benchmarks/tp4-20261110b/ernie-gate2/trio_c2.json`), a known behaviour of the prompt form
recorded rather than gated; the QA form is the one that passes. Promotion evidence is the same
receipt: `Ready` **916 s** on task `sparkrun_e59088ba4d0f3858_e2a8839bcbe8`, `ernie55` backend,
`kv_cache_dtype=fp8_e4m3`, **190/200 0-shot GSM8K**.

**Measured 2026-11-10 (Boot B; receipt `head:~/benchmarks/tp4-20261110b/ernie-gate2/`).** `Ready`
about 1,230 s, `/v1/models` 200 at 131,072, the engine printing `Use ernie55 attention backend …
page_size=256, kv_cache_dtype=fp8_e4m3`, revision `028544b2`. Quality: **0-shot GSM8K 190/200 =
95.0 %** (200 rows, seed 1234, `--completions`, `finish_reasons {'stop': 200}`, one empty reply) —
the card's 93.0 is 8-shot, so this does not claim to beat it; the 0-shot gate passed. Window
falsifier: **T** answered the code from 25 tokens before the end of a 7,827-token prompt, **N**
(the same bytes without the code) stayed silent, and **C** answered with the code 400 and 3,000
tokens from the end. One caveat the ledger must carry: the same trio in imperative form failed its
control at two distances, so prompt style decides that falsifier — Boot B's QA form is the one these
numbers belong to. The single decode sample (16.80 tok/s over 128 steps) ran beside the accuracy
cell and is **not** a clean-window number. Ladder, mechanism and the arithmetic: the mod README.

## [zz-sage-a1.5-35b-a3b-fp8-sglang](zz-sage-a1.5-35b-a3b-fp8-sglang.yaml)

SGLang `v1.0.0` · **1 node (TP=1)** · **DRAFT — not in the selection record**.

`InternScience/Sage-A1.5-FP8`, the vendor's W8A8 compressed-tensors export of the 35.95B-A3B hybrid
linear-attention MoE VLM, at its native 262,144-token window, vision tower left BF16 and the
in-checkpoint MTP head carried. What to watch: `max_num_seqs: 32` is an **unmeasured admission cap** —
the granted concurrency is the hybrid state pool, so read `max_mamba_cache_size` out of the serve log
instead of trusting the literal. The gate plan, the falsifiers and every number this arm has are in
the `mad-science/TODO.md` item **Probe `InternScience/Sage-A1.5`**.

Re-pinned to `lmsysorg/sglang:v1.0.0@sha256:02dea624…` by the 2026-12-01 CVE pass; the fresh boot
on 2026-12-02 was PASS (`sglang 1.0.0`, ready, chat `finish_reason=length`).

## zz-sage-a1.5-35b-a3b-q4km-llamacpp — retired 2026-12-22

**Retired to [`attic/explore/zz-sage-a1.5-35b-a3b-q4km-llamacpp.yaml`](../../attic/explore/zz-sage-a1.5-35b-a3b-q4km-llamacpp.yaml) on 2026-12-22** ([manifest](../../attic/explore/ARMS-MANIFEST.md)): promotion fails the lane C10 bar (**85.2 < 116.27** t/s; C1 72.1 passes 69.28) and the house miss carries a deterministic model reasoning-loop defect. Retired sibling: [`attic/explore/zz-sage-a1.5-35b-a3b-fp8-sglang.yaml`](../../attic/explore/zz-sage-a1.5-35b-a3b-fp8-sglang.yaml).

llama.cpp · **1 node (TP=1)** · **Boot-verified 2026-11-20 at ten slots; receipt
`head:~/benchmarks/tp2-completion-20261120/sage-a1.5-35b/`**.

The recipe ships `parallel: 4`, which is how the earlier c10 cell ran ten streams over four slots, so
this boot carried `-o parallel=10` (`--ctx-size 262144 --kv-unified`) — the checked-in recipe never
carried the measured geometry. Ladder (5 runs/cell, depth 0, pp 2048 / tg 128): c1 **1971.2 / 72.1**,
c2 **1861.0 / 99.9**, c5 **1748.1 / 100.2**, c10 **1674.6 / 85.2** t/s, ttfr 939 / 1984 / 4714 /
8238 ms. House battery **36/37** (EASY 19/19, HARD 17/18) in 4 m 53 s; the single miss `hard/trick-1`
is a deterministic model reasoning loop, not a serve defect — 4/4 empty replies (3/3 on 2026-11-22 in
108/111 requests: 200 `finish_reason=length`, `content=""`, 16,063 chars of `reasoning_content` at
4096 tokens). Repeat receipt: `head:~/benchmarks/sage-20261122/run.md`.

The vendor's own Q4_K_M GGUF of Sage-A1.5 — trunk plus the bundled vision projector, architecture
`qwen35moe` — on the resident scitrera pin. What to watch: `entrypoint: ""` is load-bearing (the image
keeps `llama-server` as its ENTRYPOINT, which would swallow sparkrun's appended command), and this arm
runs **without** speculative decode, so the in-GGUF MTP block is untested here.

**Campaign measurement (2026-11-07).** First boot through the new campaign driver, `.30`, no
recipe change: prefill `pp2048` **1986.1 ± 53.8** t/s at c1, **1854.5** at c2 (941.4 per stream),
**1032.3** at c5 (426.7), **1025.7** at c10 (271.9); decode `tg128` **73.98 ± 0.67** t/s at c1,
**102.19 ± 0.94** at c2, **85.70 ± 0.87** at c5, **73.77 ± 0.44** at c10; house **15/15
scenarios, score 100**. The c10 cells are slot-limited, not a model result: the recipe ships
`parallel: 4` and the executor refuses a c10 rung under ten slots, so this run waived that gate
with `ARM_ALLOW_FEW_SLOTS=1` — ten streams over four slots, which makes **c5 the aggregate peak**
(prefill 1032.3, decode 85.70). Receipt
`head:~/benchmarks/tp12-campaign-20261107/receipts/zz-sage-a1.5-35b-a3b-q4km-llamacpp.json`;
window `head:~/benchmarks/tp12-20261107/zz-sage-a1.5-35b-a3b-q4km-llamacpp/` (`ladder.json`,
`house.json`, `ladder.yaml`, `serve-solo.log`, `docker-10_0_4_30.log`).

## `zz-kimi-k3.1-pro-superexpert-24b-q4p-ref-vllm`

**Artifact probe, boot-verified and unmeasured (2026-11-08).** Model
`shashanth-27xA9/Kimi-K3.1-Pro-SuperExpert-12GB` pinned `b88a90e8`. No engine loads it:
`architectures: [KimiK31SuperExpertForCausalLM]` exists only in the repo's own `auto_map`, so
vLLM/SGLang resolution fails, and the `gguf` tag points at a 623 B GGUF (v3 magic,
`tensor_count` 0, 11 metadata pairs, arch `kimi_k31_moe`). The only constructible route is the
transformers reference loader under `trust_remote_code`, which is what the arm runs: the mod
`mods/kimi-superexpert-ref-launcher` serves a small OpenAI-compatible surface over it. Full
claim-by-claim probe in
[`mods/kimi-superexpert-ref-launcher/README.md`](mods/kimi-superexpert-ref-launcher/README.md).

**The staged snapshot is the whole artifact and it is dense.** Verified 2026-11-08 in the pool:
33 files, 12,012,326,348 B, `hf cache verify` rc=0 (33/33 checksums match). Its own files say:
- **Dense, not MoE.** 581 tensors with llama-style names (`self_attn.{q,k,v,o}_proj`,
  `mlp.{gate,up,down}_proj`, `embed_tokens`, `lm_head`) and **no** expert/router tensors; the
  modeling code builds one dense `KimiSuperExpertMLP` per layer. Roughly **24 B dense
  parameters** — 36 layers at hidden 7168, MLP 18432, vocab 163840 — not a 2.8 T MoE consolidated
  into 12 GB.
- **~4 bpw storage.** F16 compute plus U8 packed-nibble pairs with one F16 scale per tensor
  (`12,008,815,872` U8 elements); the card's `8-bit` tag and `float16` dtype describe neither.
- **Standard SDPA causal attention, and no positional scheme anywhere in the modeling code** — no
  RoPE, no position ids, while `config.json` declares `max_position_embeddings: 1048576`. NoPE is
  a legitimate long-context design (the Ripple arm in this tree is NoPE at 1M), so the correct
  finding is that **the advertised 1M context is unverifiable from the shipped artifacts**, not
  that it is impossible.
- **The config still advertises MoE the code does not contain:** `moe_intermediate_size: 3072` is
  declared while the MLP path uses `intermediate_size` only. That is the cleanest card/code gap in
  the artifact, independent of how one reads the missing positional scheme.
- **Metadata drift inside the repo:** the config class defaults `compressed_footprint_gb` to
  **9.2** where `config.json` and the card say **12.0**; the `Modelfile` names
  `kimi-k3.1-pro-superexpert-q4_k_m.gguf`, a file that does not exist (the real stub has `-12gb`
  in the name), and claims sub-10 GB.
- **License:** no LICENSE file ships. The card's front-matter claims `apache-2.0`; the base
  `moonshotai/Kimi-K3.1-Pro` (`d9e99b07`, 2.78 T params) is `license: other`
  (`kimi-k3.1-pro`), so the license claim is defective. Quality claims (94.8 % retention, the
  benchmark table) have no harness, fixtures or receipt in the repo.

**Flag defect, then serving repair (2026-11-08 → 2026-12-18).** Both early launches failed in the
2026-11-08 `campaign-queue` window, and the retained attempt's log names the cause:
`serve.py: error: unrecognized arguments: --served-model-name
shashanth-27xA9/Kimi-K3.1-Pro-SuperExpert-12GB`. sparkrun's vllm runtime appends that flag to any
vllm command it renders, and the launcher's argparse did not accept it. `serve.py` now parses it and
reports it from `/v1/models` (then `SERVED_MODEL_NAME`, then the default). Receipts
`…prev-074303`, `…prev-075452` and the live directory each reached watchdog `verdict=healthy` with
`/v1/models` 200 (TTR 117.0 / 118.4 / 118.4 s), but those boots could not be scored: the launcher
refused `/v1/chat/completions` with 400 and its LOAD REPORT showed the packed scales unbound.

**Serving repair: scale binding, head geometry, and plain-text chat adapter (2026-12-18).**
- **Scale and q_proj fixes.** The checkpoint names scales `*.weight.scale`, while the remote
  modeling code declares `*.scale` parameters; the fast loader left the former UNEXPECTED and the
  latter MISSING (random init), and the modeling code reshaped q_proj with
  `hidden_size // num_attention_heads` = 7168 // 96 = 74 (losing 64 hidden dims) against a
  7168-wide checkpoint. The remote model's own `_load_from_state_dict` expects raw U8 `weight` +
  `weight.scale` keys, so passing pre-remapped `*.scale` keys into `from_config` +
  `load_state_dict` reported all 254 scales missing. `serve.py` now builds the model from
  `_fixed_config`'s config via `from_config`, passes the raw checkpoint state dict (including the
  paired `*.weight.scale` keys) to `load_state_dict(..., strict=False)` while failing closed on any
  missing/unexpected non-scale key, binds every raw checkpoint `*.weight.scale` tensor to the
  model's `*.scale` parameter (reshaping if needed, refusing to serve if any remains unbound), and
  overrides
  `num_attention_heads`/`num_key_value_heads` to 56 at `head_dim` 128 whenever `hidden_size` is
  not divisible by the configured head count. That 56×128 geometry is an unverified instrument
  shim for the artifact's 7168/96 inconsistency and needs the boot receipt to prove it. A boot
  must show scales bound (no unbound-scale error) and raw `/v1/completions` must decode at least
  one token (no prior q_proj shape 500).
- **Plain-text chat adapter contract.** Because the checkpoint still ships no chat template,
  `/v1/chat/completions` is now an explicit **instrument shim**, not the repo's missing template:
  it renders role-prefixed message content (and serialized `tools`/`tool_choice` schemas when
  present) into a deterministic plain-text prompt, runs the same locked tokenizer/`model.generate`
  path as `/v1/completions`, returns OpenAI `chat.completion` JSON, and parses a JSON function call
  into `tool_calls` only when tools were supplied and the emitted name matches one. Basic and
  tool-bearing requests return HTTP 200; the old no-chat-template 400 refusal is gone. The vLLM
  flags `--enable-auto-tool-choice`/`--tool-call-parser` are **not** added: the recipe runs this
  custom launcher, not vLLM's OpenAI server.
- **Post-repair acceptance (not yet receipted, 2026-12-22).** A boot-proofed run must show scales
  bound (no unbound-scale error), a decoded raw completion token, HTTP 200 chat JSON for basic and
  tool-bearing requests, and a route smoke against `serve.py`'s FastAPI app; re-running
  `performance_assessment` must then produce non-empty throughput cells and zero transport/HTTP
  errors, with any remaining quality failure naming a real model score rather than
  `quality_transport_error`. The repaired recipe now runs
  `mods/kimi-superexpert-ref-launcher/smoke.py` as a `post_exec` hook after readiness; it fails the
  boot unless `/v1/models`, raw `/v1/completions`, and basic plus tool-bearing
  `/v1/chat/completions` all return 200, and appends one `serving_smoke` JSON line to
  `/tmp/sparkrun_serve.log` for the boot receipt.
- **`ARM_EXTRA_CLIENT` stays out of the row.** Its 2026-11-08 hook wrote a house cell of 0/37 with
  37 HTTP 400 transport errors against the old completions-only refusal — an instrument-gap
  artifact, never a quality score. Do not "restore" it as a fix without a measured receipt.
- **What a boot must not be read as.** Whatever the house battery or tools leg reports is the dense
  ~24 B artifact's number (the weights are dense llama-style, not 2.8 T MoE), never a
  `moonshotai/Kimi-K3.1-Pro` result.

**Assessment receipt 2026-12-12 (recipe pinned at `3e992f`, receipt `run-b8c80d969fae`).** The
production `performance_assessment` legs a1/a2 both reached watchdog `verdict=healthy` at
118 s / 116 s and `/v1/models` returned 200 with the served id
`shashanth-27xA9/Kimi-K3.1-Pro-SuperExpert-12GB` (the `models_list` case in `receipt.json`
passed); `remote-stage/launch.log` records
`Image: vllm/vllm-openai:v0.33.0@sha256:d825baf9ce4b1b6bfc5ecc7b79880c7e6748c65a72d697ce3d47607aafa84c6e`.
The instruments then failed as recorded before the serving repair — llama-benchy stopped at
`[1/4] running d=0 c=1`, and every quality cell returned the old designed `HTTP 400` from
`/v1/chat/completions`; that receipt records the pre-repair behavior, not the current contract.
The same launch log also exposed the scale mismatch (`*.weight.scale` UNEXPECTED, `*.scale`
MISSING) fixed in the 2026-12-18 serving repair above. The boot is **not revision-attributed**:
`[1/6] Preparing` finished in 0.9 s, the serve command passes the repo id, and `serve.py` calls
`from_pretrained(repo_id)` under `HF_HUB_OFFLINE=1`, so transformers loads whatever `refs/main`
the node cache holds (the validator warning notes a SHA download writes no refs entry). The repair
does not change `model_revision`, `container`, or the launch command; re-running
`performance_assessment` now exercises the chat adapter and raw completions path and must produce
non-empty throughput cells with zero transport/HTTP errors.

**Post-repair retest status 2026-12-22 (item `item-e84f773752b5`): pending fresh boot and assessment
receipts; verdict unmeasured.** The 2026-12-18 serving repair is present in the recipe (`container`
and `model_revision` unchanged), but no post-repair boot or benchmark receipt exists yet. Support
authoring cannot lease nodes or boot the arm; it requested the verification boot and added the
`post_exec` serving smoke above. **Concrete blocker:** the ladder/quality cells (C1/C2/C5/C10 plus
the house battery) require the production benchmark harness on the repaired boot, which authoring
cannot run. **Outcome:** no promote or retire recommendation is asserted until those fresh receipts
land; the 2026-12-12 receipt `run-b8c80d969fae` stays pre-repair historical evidence only. Any future
number is the dense ~24 B artifact's, never a 2.8 T result.

**Read any future number as the dense ~24 B artifact's, never as a 2.8 T result.** The arm
registers `tp: 1` because the reference route is the only one constructible on one node; its
launch gate is the mod's `import transformers, fastapi, uvicorn, torch` check against the recipe's
pinned `vllm/vllm-openai:v0.33.0` image (the engine is a carrier for that Python stack, not a
loader for this checkpoint).

## kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4 and siblings retired 2026-11-21

**Three arms retired to `attic/explore/`; the engine refused the KV cache, not the model.**
`kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4`, `…-mxfp4-dspark-vllm-tp4` and `…-mxfp4-vllm-tp2-pp3` load
the same 442.85 GiB pruned body (`vllm-project/Kimi-K3.1-Pro-pruned75`, `fc72e5a1`, 75 % of the
routed experts removed per MoE layer) and every boot that reached the engine died while allocating
the KV cache: the model's indexer declares 64-token kernel blocks while the KDA page sizes the
manager block to 5,760, and the pinned nightly refuses to view one as the other. The mechanism with
its `file:line` citations, the fit arithmetic, the engine-lineage finding and the retry condition
are in
[`attic/explore/AGENTS.md` §Kimi K3.1 Pro pruned-75 retirement](../../attic/explore/AGENTS.md#kimi-k31-pro-pruned-75-retirement-2026-11-21).

Two findings from that block outlive the arms and stay here:

- **The answer form decides, not the distance (ERNIE control pair, 2026-11-11).** On the same control
  boot (`/v1/completions` only — no chat template; 128-shard load; `Ready`
  2026-11-11T09:48:25Z) the QA form **passes at 4,005 and 26,547 prompt tokens** (code `ZX81-4321`
  present, 37.7 s / 17.4 s), while the imperative form **fails at 4,264 and 17,940 tokens** (2.6 s /
  9.3 s, output `1.` and a repeated instruction). The shorter imperative prompt fails and the longer
  QA prompt answers, so distance is not the variable; the window-append port answers the QA form
  beyond both the 128-token window and the 2,048-token top-k cap. Receipts
  `head:~/benchmarks/tp4-20261110b/ernie-gate2/trio_c2.json` (beside `trio.json`),
  `head:~/benchmarks/tp4-20261111/zz-ernie-…-bare.3/`, and
  `.scratch/tp4-20261111/RECEIPT-boot-a-and-pool-census-20261111.md`.
- **Boot safety, not just fit.** A quartet attempt that overruns the unified pool takes the **host**
  down — the 2026-11-08 11:27 kernel OOM killed `ssh`, NetworkManager and a dashboard
  service on a loading node while earlyoom's swap term was unreachable. Until `QUESTIONS.md` **#67**
  (whether host memory policy may change on all nodes) is answered, an arm this close to the pool
  edge is an operator decision with a named risk, not a routine drain.

## Kimi-K3.1-Pro spinoffs: REAPs, drafters and the EXL3 2-bit

Surveyed 2026-11-08 through the Hub's tag filter
(`api/models?filter=base_model:finetune:moonshotai/Kimi-K3.1-Pro&sort=downloads`, 17 repos; the
free-text `other=` query returns unrelated popular models and was not used). Base for every row is
`moonshotai/Kimi-K3.1-Pro` at `d9e99b0792a5e93b78ea9bea62a68167e36ddd9e`, 2.78 T parameters,
license `other` / `kimi-k3.1-pro`. "Base revision" is the revision the uploader declares it
finetuned/quantised from — a row that declares none was trained against whatever `main` was, which is
why the target pin matters.

| Repo | Revision | Size / dtype | Base revision declared | Format our runtime takes |
|---|---|---|---|---|
| `vllm-project/Kimi-K3.1-Pro-pruned75` | `fc72e5a1` | 737.6 B: 680.7 B U8 MXFP4 elements + 56.9 B BF16 + 11.1 M F32 = 423.0 GiB | none (repo only) | **Yes** — vLLM `KimiK31ForConditionalGeneration` + compressed-tensors `mxfp4-pack-quantized`; shipped as the TP=4 arm above |
| `DaoCloud/Kimi-K3.1-Pro-pruned75` | `8b81479c` | identical parameter map to the row above (737,611,524,480; same dtype split) | none (repo only) | Yes, same path — a mirror of the vllm-project conversion, not authored separately |
| `nota-ai/Kimi-K3.1-Pro-Global-Pruned-30` | `ad8de3c5` | 1.95 T: 1.896 T U8 MXFP4 elements (948.1 GB) + 57.2 B BF16 (114.4 GB) ≈ 1.06 TB / 990 GiB | none | Engine-wise yes, fit-wise no: 990 GiB exceeds 4×~121 GiB; no arm |
| `RadixArk/Kimi-K3.1-Dflash2-Preview` | `ea257b38` | draft 2.7848 B BF16 = 5.57 GB, `DFlash2DraftModel`, MLA 5 layers, block 5, target layers [7,23,51,67,83,91] | **`535833b1b6099ea85659e047561ed0f22ab38db1`** — *not* the base `main` | Yes — vLLM `dflash` method + `qwen3_dflash2` (`DFlash2DraftModel`); higher reported acceptance (GSM8K 5.780 at width 8) but a Preview trained on a different base commit and carded for SGLang |
| `LithosAI/Kimi-K3.1-Pro-DSpark` | `d791d217` | draft 2.2493 B BF16 = 4.50 GB, `Qwen3DSparkModel`, block 5, target layers [7,23,67,83,91], rank-256 Markov + confidence head | none | **Yes, chosen** — vLLM `dspark` method + `Qwen3DSparkModel` registry; used by the DSpark sibling above |
| `lightseekorg/kimi-k3.1-pro-eagle3.1-mla` | `f79e4721` | draft 3.0156 B BF16 = 6.03 GB, `Eagle3DeepseekV2ForCausalLM`, `_torchspec_version 0.1.0`, aux layers [2,46,90] | none | **No** — the card is a pre-release 1/4-epoch checkpoint and validates only its own "K3.1 build" of vLLM (TorchSpec); our image carries neither that build nor the EAGLE class |
| `audnai/penclaw-Kimi-K3.1-pro-unrestricted` | `4ea2457a` | full 2.78 T body (2.7227 T U8 MXFP4 elements + 57.36 B BF16), abliterated | none (base repo) | Engine-wise yes, fit-wise no — the unpruned body cannot fit TP≤4; no arm |

**Recommended drafter: DSpark.** Both DSpark and DFlash2 are taken by the tree's runtime
(`--speculative-config` with `method` `dspark`/`dflash`, pinned in `defaults`), but DSpark's card
declares no competing base revision, its head is the smaller of the two (4.50 GB vs 5.57 GB), and its
config's `block_size: 5` is what the arm ships; DFlash2 is the fallback if first-boot acceptance on
the pruned body disappoints, with its declared `base_model_revision` (`535833b1`, not the base
`main`) on record. Neither
card's acceptance number was measured on a 75 %-pruned target: that measurement is the arm's job.

**EXL3 2-bit: recorded as not bootable, no recipe file.** `local-inference-lab/Kimi-K3.1-Pro-EXL3-2bit`
is an `exl3-v1` (`lut_e4m3`) export: 82,432 routed experts uniformly 2-bit, the 2,748 tensors outside
routed experts at their source bytes, `quant_method: exl3`, `dense_format: bf16`, and — per its card —
**742.235 GiB ≈ 797 GB** of weights, converted from base revision `6d0a0202` (again not the base
`main`). Measured against the Hub tree 2026-11-08: **210 files, 796,971,801,399 B = 742.24 GiB =
796.97 GB**, and **none of it is staged** — the pool has no
`models--local-inference-lab--Kimi-K3.1-Pro-EXL3-2bit` directory, so the download is 0 bytes and the
fit arithmetic below is all that stands between it and an attempt. Two independent walls:

- **Fit, before any engine question.** The fleet's raw aggregate is 6 × 128 GB = 768 GB, and a
  TP=4 launch has 512 GB. Even at six ranks the raw sum is 16 GB short of 797 GB, before the usable
  discount (~121 GiB/node, i.e. ~726 GiB over six) and before KV/activations. No TP≤6
  configuration holds this checkpoint — arithmetic, not a scheduling preference, so it is
  authored-not-booted with that reason and gets no queue row.
- **Runtime.** The card requires an EXL3-aware runtime with Kimi-K3.1 architecture support and says
  Flare/FlashInfer integration "is being developed". Our tree has no such engine: the EXL3 route in
  this registry is TensorFold, whose only shipped family is `deepseek_v41`, and no vLLM/SGLang image
  here implements `quant_method: exl3` for `kimi_k31`. There is nothing to launch, so there is no
  `zz-` recipe pretending otherwise.

Licenses in this section are the base's `kimi-k3.1-pro` (`other`) except `RadixArk`'s draft, which is
Apache-2.0, and `lightseekorg`'s, which is `other` with no license name.

## Ripple-65B Preview (2026-11-08 trial)

`ricursiveAI/Ripple-65B-Preview` is a **65B dense** (not MoE) thin-and-deep model: 80 layers at
d_model 5120 / FFN 40960, 80 Q / 8 KV heads at head_dim 128, gated attention, value residuals,
global NoPE, **16 full-attention layers** among four 1024-token sliding ones, 2,097,152 positions,
vocab 100,352, Apache-2.0 and `gated: false`. The card claims 80.52 on TerminalBench 2.1 and that
it "can fit on consumer hardware such as the NVIDIA DGX Spark". Three `zz-` probes are authored;
**all three were measured on 2026-11-20** (§Measured 2026-11-20 below), superseding the 2026-11-08
BF16 attempt that booted and produced no measurement.

**Engine decision, on evidence.** vLLM, and only its **nightly**: `ricursive` support is
[vllm-project/vllm#65745](https://github.com/vllm-project/vllm/pull/65745), which the official
[recipe index](https://recipes.vllm.ai/ricursiveAI/Ripple-65B-Preview) serves as
`vLLM >= 0.33.0 (unreleased — nightly wheel, cu130 only)`, including the `ripple` reasoning/tool
parsers and a native `dflash` speculative method. The fleet's release pin
(`vllm-openai:v0.32.0`) predates the PR and cannot load this architecture at all. The no-drafter
TP=1 cell now pins the re-resolved registry digest `vllm/vllm-openai:nightly@sha256:ce30ed09…`
(manifest list, 2026-12-13; it supersedes the 2026-11-08 digest `sha256:390a656b…` whose
linux/arm64 child was `sha256:0d69205f…`). The DFlash2 cell now pins
`vllm/vllm-openai:nightly@sha256:201cdf35…`, re-resolved from Docker Hub on 2026-12-13
(manifest list); it was parity-checked on the 2026-12-12 digest `sha256:61491ab1…`
(A/B receipt `rcpt-f3b51e44e59f`, footnote below). The BF16 cell that actually booted
pins the fleet-local relayed copy of the `390a656b` arm64 child instead, with the trade stated
below — its engine bytes are the superseded 2026-11-08 nightly, so a C1 on one stays comparable
with a C5 on the other through the 2026-12-13 parity A/B that moved the no-drafter cell.

**Local-only image pin: a deliberate trade (2026-11-08).** No node holds the registry form
(`docker images --digests` on `.30`–`.35`: no `390a656b`, no `0d69205f`), so the only bootable copy
on the head is the one the serve ran: `oci-relay/pinned:4856ba8c07d52fa0…` (image ID
`sha256:e84c490d39a5…`, 26.96 GB, relayed 06:34 UTC). The arm pins that tag with
`distribution_config.containers.enabled: false`, the same shape the SM121 survey arms use, because
sparkrun's distribution would otherwise try to pull a local tag from a registry. **This buys
bootability on the head and gives up runnability from another host** until the image is published
with a RepoDigest: a third party cloning this registry cannot run the arm, and a repin by digest is
impossible while only the local ID exists. Publishing it to GHCR and repinning by the resulting
RepoDigest restores both. Identity is not lost meanwhile — the image ID equals the registry arm64
child's config digest (manifest `0d69205f…` → config `e84c490d…`), so a publish ships the
byte-identical artifact. Note the tag's suffix is the relay's full 64-hex name: there is no short
`:4856ba8c` tag (verified — `docker image inspect` answers no such image), which is exactly the
phantom-tag failure the llama.cpp arms already paid for. The recipe comment carries the tag chain,
the ID and the `docker save … | ssh red@<node> 'docker load'` carry command.

**The two `sleep infinity` containers seen in that window are not strays.** They were this arm's
oci-relay staging pair — the local image had to be relayed onto both rank nodes before the TP=2
boot — and they were gone after the run. Do not re-diagnose them as a leak.

The vendor's SGLang route is real but not servable here as-is: `inference/server/serve.py` pins
`sglang==0.5.19`, registers `RicursiveForCausalLM` into `ModelRegistry` from its own `model.py`,
and runs TRT-LLM attention at TP=2 on B200s; the GB10 path (`inference/local/spark.py`) is an
in-process `Engine` (no HTTP, no port) that monkey-patches the SGLang scheduler for sm_121, and the
fleet's SGLang pins are `v1.0.0` — a version the vendor's export does not claim. Serving that
would be a fork plus a mod, so vLLM wins on evidence, not on the card.

| cell | recipe | weights | TP | engine support | why |
|---|---|---|---|---|---|
| NVFP4 | `zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml` | 57.2 GB (6 shards) → ~53.3 GiB | 1 | vLLM nightly, `modelopt` NVFP4 | the card's own local-serving suggestion; the smallest footprint that fits one Spark |
| NVFP4 + DFlash2 | `ripple-65b-preview-nvfp4-tp1-dflash2-vllm.yaml` | 57.2 GB + 8.07 GB draft | 1 | same, `speculative_config.method: dflash` | drafting is where TP=1 bandwidth-bound decode can gain most |

**Staged bytes, verified 2026-11-08:** snapshot `da94cc01` holds **27 files, 129,572,840,679 B =
129.57 GB = 120.67 GiB** — the BF16 cell is fully pool-ready. The NVFP4 repos
(`ricursiveAI/Ripple-65B-Preview-NVFP4`, and its DFlash2 draft) were **absent** from the pool on
2026-11-08, which is why the two TP=1 cells sat held then; both are present now — NVFP4 at snapshot
`99eea447` (all six shards and the index), the drafter at `35609b3b` — and both cells booted on
2026-11-20.

**Fit arithmetic** (not measurement). 129.57 GB of BF16 does not fit one GB10's ~109 GiB budget at
util 0.90, so **TP=2 is the floor for BF16**; NVFP4 fits TP=1, which is also the user's lower-TP
preference. KV is **64 KiB/token** — 16 global layers × 8 KV heads × 128 head_dim × 2 (K,V) × 2 B —
split to 32 KiB/rank at TP=2; the 64 sliding layers add only ~256 MiB total. At util 0.90 (108.9
GiB) minus 53.3 GiB of NVFP4 weights, ~55 GiB remains, i.e. ~880k tokens → the NVFP4 probe carries
`max_model_len 524288`; with the 7.5 GiB drafter, ~760k. The BF16 TP=2 arm at util 0.85 leaves ~42
GiB/rank → ~1.36M tokens, so it carries the card's `1048576`. **The card's 1M claim is therefore a
TP=2 cell, not a one-Spark one**, and TP=4 would only split 60 GiB into 30 GiB ranks for no
bandwidth gain past two nodes.

**Measured 2026-11-08, BF16 TP=2 boot** (engine `v0.33.0rc1.dev1030+gcf5cea2da` from the relayed
copy of the pinned nightly; source: the arm's `launch.log`): the card's 1M context is **real at TP=2** —
`Available KV cache memory: 41.3 GiB` on the TP0 worker, `GPU KV cache size: 1,281,286 tokens`,
`Maximum concurrency 1,048,576 tokens per request: 1.22x`, `kv cache group sizes (64, 64, 64, 64,
64)`. The ~1.36M estimate above was 6 % optimistic, not wrong. **The launcher's own fit block is a
false negative on this model**: it printed `KV demand 160.0 GiB bfloat16 at max_model_len
1,048,576`, `KV space 42.9 GiB ~281,208 tokens (0.3x max_model_len)`, `Fit … EXCEEDS` and
`Warning: max_model_len 1,048,576 exceeds KV space (27% fits)`, because it charges all 80 layers as
full attention while 64 of them are 1024-token sliding. Boot it anyway — the warning is not a
refusal, and the engine's own group sizing is what governs. Timings on that boot: containers at
05:32:47, `TTR HTTP-ready 409.948 s` inside a 749.2 s launch, `/v1/models` 200 naming
`max_model_len 1048576`. It measured no cell: the runner closed the arm `rc=1 no container
appeared` 26 s before its containers existed and the serve then ran unguarded and unleased until
~06:09, so the 1M cell still owes its first ladder.

**What the first boot must print to count** (the discriminators, in order): (1) the parser names are
accepted — `--reasoning-parser ripple` / `--tool-call-parser ripple` fail closed with "unknown
reasoning parser" if the nightly lost them; (2) architecture registration — no
`Unsupported model architecture: RicursiveForCausalLM` (nor a `KeyError: 'ricursive'`), and the
config resolves without `--trust-remote-code`; (3) the NVFP4 path — the quantisation log line naming
ModelOpt NVFP4 and the backend it chose (`cutlass_fp4`/`marlin`; a marlin fallback is valid and
slower, a "no kernel image is available for execution on the device" is the rejection); (4) the
drafter cell — `dflash` accepted, the draft's acceptance stats in the log, and the KV/positions
check passing at `max_model_len 131072` (the draft's configured cap).

**Unverified, named.** GB10/sm_121 is in none of the recipe index's hardware rows
(`b200`/`gb200`/`b300`/`gb300`), so the NVFP4 GEMM path on this arch was the single biggest unknown
until the 2026-11-20 boots ran it (both TP=1 cells served and laddered); the TP=2 1M-token cell is
now measured (1,281,286 tokens above), while the NVFP4 cells' capacity is measured at boot
(524288 configured) but not laddered at depth; vLLM caps nothing on the draft's own position limit
but the drafter probe stays at 131072 rather than rely on an override the way the vendor's SGLang
launcher does (`SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN=1`); and the engine itself is a nightly
pinned by digest — a moving target we froze, not a release.

**Recommended pair.** Boot the NVFP4 TP=1 no-drafter cell first (one node, smallest bytes, the
card's own claim), then its DFlash2 twin on the same node to price the drafter; the BF16 TP=2 arm is
the quality control and the only long-context cell. That is three boots, two node-shapes, and two
engine builds — the DFlash2 twin's newer nightly measured behavior-neutral against the twin
(2026-12-12 parity A/B, receipt `rcpt-f3b51e44e59f`), and the BF16 cell relays the twin's arm64 child.

### Measured 2026-11-20 — all three cells

Three boots, one engine digest, each `rc=0 -> measured` with a four-cell ladder (5 runs/cell) and
the house battery **15/15**. The pp/tg columns are **aggregate tok/s across streams** (llama-benchy
at `depth 0`), not per-stream; ttfr is the first-token time at that concurrency.

**NVFP4 TP=1, no drafter** — task `ed290cbd6792ca7c_3cda3b6e7f37`, TTR **375 s**, image
`sha256:e84c490d39a5…`, receipt
`head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-vllm/`:

| conc | pp t/s | tg t/s | ttfr ms |
|---|---|---|---|
| 1 | 1036.4 | 4.0 | 1978.7 |
| 2 | 831.4 | 7.7 | 3221.8 |
| 5 | 931.5 | 17.2 | 7364.2 |
| 10 | 964.0 | 25.3 | 12830.8 |

**NVFP4 TP=1 + DFlash2** — task `ed290cbd6792ca7c_ccd64b934025`, TTR **520 s** (536.7 s launch),
receipt `head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-dflash2-vllm/`:

| conc | pp t/s | tg t/s | ttfr ms |
|---|---|---|---|
| 1 | 973.0 | 9.9 | 2114.4 |
| 2 | 860.9 | 16.5 | 3519.9 |
| 5 | 953.7 | 24.2 | 7484.9 |
| 10 | 968.4 | 34.5 | 13006.3 |

**BF16 TP=2** — task `ffc58fd9542b6171_dfdce5ad1600`, TTR **354 s**, receipt
`head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-bf16-tp2-vllm/`:

| conc | pp t/s | tg t/s | ttfr ms |
|---|---|---|---|
| 1 | 935.6 | 3.6 | 2195.5 |
| 2 | 725.9 | 6.9 | 3470.6 |
| 5 | 859.1 | 15.0 | 7826.9 |
| 10 | 345.2 | 14.0 | 20691.1 |

The drafter pays for itself in decode: against the plain NVFP4 arm it roughly **doubles** tg at c1
(4.0 → 9.9 t/s) and adds **~36 %** at c10 (25.3 → 34.5 t/s), with prefill flat (1036 → 973 at c1,
964 → 968 at c10). The BF16 pair is the quality control and the slowest c10 cell (345.2 pp / 14.0
tg).

**Second pass, 2026-11-20 — the 37-case battery, the KV grant, and a needle at the shipped window.**
Receipts `head:~/benchmarks/tp2-completion-20261120/ripple-nvfp4-tp1/` and `.../ripple-dflash2-tp1/`.
The grants the 2026-11-08 boots did not capture: the NVFP4 arm reads **52.46 GiB** of KV,
`GPU KV cache size: 796,898 tokens` = **1.52×** at 524,288 (init 171.30 s); the DFlash2 arm reads
**45.0 GiB** → **496,197 tokens** = **3.79×** at 131,072 (init 154.40 s). House battery at
`--max-tokens 4096`: both **36/37** (EASY 19/19, HARD 17/18) and both miss the same case,
`hard-arith-1`; the drafter is faster on the same battery (1 m 11 s against 3 m 05 s). Needle: the
DFlash2 arm at its shipped **131,072** retrieves **3/3** (depths 10/50/100, 128k-token prompts, ~197 s
each); the NVFP4 arm at its shipped **524,288** returned **0/3** — empty content at depths 10 and 50
(the needle tool's 64-token default budget on a thinking model, a confound, not a verdict) and an
HTTP 500 at depth 100, where the EngineCore logged `trigger received signal=SIGTERM` at 19:04:39 and
the endpoint died while the container stayed Up. A retest boot with **no traffic at all** got SIGTERM
1 s after `init engine ... took 81.05 s` and never reached readiness. The SIGTERM source is now
**attributed: earlyoom**, not the launcher, the watchdog or the window. `/var/log/syslog` on `.30`
names it for every kill that day — `2026-11-20T14:04:39` (pid 3492306, the needle-leg death),
`14:15:23` (pid 3704163, the retest boot), `16:39:51` (pid 556007, task `…_6cf4ae334127`) and
`16:57:28` (pid 637844, task `…_b6b6871fabd8`) — each reading `low memory! at or below SIGTERM
limits: mem 4.00%` followed by `sending SIGTERM to process … "VLLM::EngineCor"`. earlyoom runs
`-m 4,1 -s 100,95 --prefer (vllm|…|python3|python)`, and at `gpu_memory_utilization: 0.90` the engine
reserves ~109 of the node's 121.69 GiB, so the 4% MemAvailable line is crossed by ordinary benchmark
traffic and the engine is killed **by host policy**. `OOMKilled=false`, no kernel OOM line and an
empty `journalctl -t earlyoom` are all consistent with that — earlyoom writes to syslog, not journald,
which is why the first pass read it as "silent". **The 524,288-versus-131,072 window was a red
herring**: the DFlash2 arm survived only because its cells ran before the pool tightened, and it died
the same way once the quality suite ran (2026-11-20, task `…_b6b6871fabd8`). The drafter arm now
defaults to `gpu_memory_utilization: 0.75` (~30 GiB of host headroom) and the plain arm to **0.78**,
the floor at which its own engine still grants the 524,288 window: at 0.75 vLLM answers "33.09 GiB KV
available, 33.27 needed, estimated max model length 521,408" and refuses to start; the depth cells
below were taken at those settings.

**Third pass, 2026-11-20 (thread t1) — the four quality cells, on the DFlash2 arm.** Receipt
`head:~/benchmarks/tp2-depth-20261120/ripple-dflash2-tp1/`. Task `ed290cbd6792ca7c_5bc279bf1e88` at the new
default 0.75 held **23 GiB available (19 %)** through the whole suite. **GSM8K 94.0 % (188/200)**,
**ARC 94.0 % (188/200)**, **BFCL 91.2 % (114/125)**, **TEB 100 (15/15, 0 partial, 326 s)**. The hard tier is
the lane's own instrument (`recipes/ds4/benchmarks/run_benchmarks.py`, n=200, seed 1234, thinking off): 0
errors on both benches, 6 empty replies each, `finish=length` 7 (GSM8K) and 6 (ARC) — the same truncation
class the tool documents, not a miss. BFCL is a **reduced shape**: `tools/bfcl-eval.py --limit 25` over the
five v3 categories (125 questions, `--max-tokens 4096`), because the full 1240-question run costs ~2 min per
question on this arm; per category simple 23/25, multiple 21/25, parallel 23/25, parallel_multiple 24/25,
irrelevance 23/25. TEB is the standard 15-scenario profile against the same boot
(`sparkrun benchmark tools --profile benchmarking/standard-suite.yaml --skip-run`). The plain NVFP4 twin
ran the same TEB profile at its own 0.78 boot (task `ed290cbd6792ca7c_3678f27a9eb1`, receipt
`head:~/benchmarks/tp2-depth-20261120/ripple-nvfp4-tp1/`): **TEB 100 (15/15, 0 partial, 1106 s)** against
the drafter's 326 s, and **no hard tier** — GSM8K/ARC run at 90–120 s per case here, so n=200 is a 6–7 h
run and even n=50 passed 100 min before it was stopped; BFCL would be ~2–3× the twin's 27 min for 125
questions. The partial attempts stay in the receipt as evidence (`suite-078-n100-partial/`, `suite-078/hard-gsm8k.log`),
not as results. 0.75 cannot serve this arm at all — vLLM grants 33.09 GiB of KV where 524,288 tokens need
33.27 and refuses to start — so its default is 0.78, which grants 39.62 GiB and leaves 18 GiB of host
memory free at ready.

The nine `rc=9` attempts each NVFP4 arm made at 02:51–02:52 ET are the recorded evidence for a dead
`.35` sparkrun daemon — `daemon-preflight.txt` reads `false`, the executor's inactive-daemon refusal
— and are superseded by these runs; they are not measurements.

**Promotion (2026-12-22).** The NVFP4 + DFlash2 arm promotes to the shipped lane as
`ripple-65b-preview-nvfp4-tp1-dflash2-vllm.yaml` on the measured 2026-11-20 evidence: C1 9.9 /
C2 16.5 / C5 24.2 / C10 34.5 t/s, house 36/37 @4096, needle 3/3 @131072, GSM8K 94.0 %, ARC
94.0 %, BFCL 91.2 % (reduced shape), TEB 100, rank 33.0 verdict healthy, Apache-2.0 and
`gated: false`. Its no-drafter NVFP4 TP=1 twin and the BF16 TP=2 control remain `zz-` probes.

## zz-ripple-65b-preview-nvfp4-tp1-vllm — retired 2026-12-22

**Retired to [`attic/explore/zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml`](../../attic/explore/zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml) on 2026-12-22** ([manifest](../../attic/explore/ARMS-MANIFEST.md)) as a measured rejection: ladder **4.0 / 7.7 / 17.2 / 25.3 t/s** at c1/c2/c5/c10, house **36/37** at 4096 (misses `hard-arith-1`), **TEB 100 (15/15, 0 partial)**, KV grant **796,898 tokens = 1.52×** at 524,288, shipped util **0.78**. It leads no lane axis against the much faster 37/37 arms, and its two remaining gaps cannot reverse that result: **the hard tier (n=200) is unmeasured** because GSM8K/ARC run 90–120 s per case here (6–7 h per arm; partial attempts were stopped after 100 min), and **the needle at 524,288 was 0/3** with the confound fully attributed — depths 10/50 used the needle tool's 64-token default budget on a thinking model, and depth 100 died on earlyoom SIGTERM at util 0.90, now fixed to 0.78 — so no retest is needed to justify retirement. Receipts: `head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-vllm/`, `head:~/benchmarks/tp2-completion-20261120/ripple-nvfp4-tp1/`, and `head:~/benchmarks/tp2-depth-20261120/ripple-nvfp4-tp1/`.

## zz-edge0-145b-nvfp4-latentmoe-strata — retired 2026-12-23

**Retired to [`attic/explore/zz-edge0-145b-nvfp4-latentmoe-strata.yaml`](../../attic/explore/zz-edge0-145b-nvfp4-latentmoe-strata.yaml) on 2026-12-23** ([manifest](../../attic/explore/ARMS-MANIFEST.md)): the full serving assessment measured the arm far below the lane's single-node bar (C1 **24.40 ± 3.65** t/s against **69.28**, C10 **29.23 ± 0.16** t/s against **116.27**).

**Full assessment 2026-12-23, one node `.35` via the autofactory lease path (lease
`lease-d51b4158ce6f`, cluster `98577d6426e2881f_43f3513cda2b`, head recipe at `0ddd5f10`; receipt
`head:~/benchmarks/edge0-145b-assessment-20261223/`).** Ready at 2026-12-23T04:11:32Z with
`/v1/models` HTTP 200 and `n_ctx` 131072 (`models.json`); no OOM (`poststop.txt`). Ladder (5 runs per
cell, `ladder.json`): **C1 24.40 ± 3.65, C2 27.61 ± 0.99, C5 28.20 ± 0.21, C10 29.23 ± 0.16 t/s**,
E = C10/(C1·10) = **0.120** (reported, not gated). House battery at 4096 thinking-on
(`house-4096-thinking-on.json`): **37/37** (19/19 easy, 18/18 hard). Tool-call/thinking
(`bfcl.json`, 3 cases per category, thinking on): **15/15 = 100 %**, no transport errors. Context
needle at 131072 (`needle-131072.json`): **3/3 PASS** (depths 10/50/90; prompt tokens
127,979 / 128,340 / 128,655; 119.0 / 119.8 / 123.4 s). Serve stopped cleanly (`stop.log`,
`poststop.txt`: 120,013 MiB available, no OOM).

**First boot 2026-11-22.** **Authored 2026-11-20; booted 2026-11-22 on `.35` only** (`.31`–`.34` carry the production serve and
`.30` is the BeeGFS metadata server). Boot `98577d6426e2881f_44faaa3a7b3d`: watchdog healthy at
t=530 s, `/v1/models` 200 with `n_ctx` 131072, and one C1 chat cell — 128 tokens in 6.218 s =
**20.59 t/s**, `finish_reason` `length`, coherent on-task output (receipt
`head:~/benchmarks/campaign-20261122/edge0-145b-latentmoe-strata-first-boot/run.md`). The 106 GiB
pack fits one node because the experts are mmapped, not resident (24,576 experts, 44.30 GiB VRAM).

The lane's first arm whose engine is neither llama.cpp nor a vLLM/SGLang family: the pack is Edge0's
`strata`, built from source inside the container by `mods/edge0-strata-build`.

**The artifact is a rebuild, not a packing.** `Edge0/Edge0-145B-NVFP4` at `17bb271c…`, ungated,
`license: other` (`edge0-community-model-1.0` over the Qwen Community License 1.0): 30 files,
**113,778,575,828 B = 106.0 GiB**. 145B total / 10.12B active, 48 layers, 512 experts (10 routed + 1
shared, SwiGLU width 640), latent width ℓ = 1792, 256K context. The card's own framing — "rebuilt, not
converted" — is what the bytes say: the routed MoE experts were replaced by a latent MoE and the model
re-post-trained afterwards, so this is not a re-quantization of the base and cannot be read as one.

| file | bytes | what it is |
|---|---:|---|
| `experts.bin` | 47,563,800,576 | 512 × 48 latent expert records, 1,630,720 B each, `strata pack index v3` |
| `ple-fp8.gguf` | 51,200,246,112 | 51.2 B n-gram table, fp8, read through the pack |
| `model-skeleton.gguf` | 5,991,569,248 | arch `qwen4exp`, 1,079 tensors, **no routed-expert tensor** |
| `latent_dense_q8.bin` | 3,743,416,320 | per-layer D/U projections (`STRATA_LATENT_DENSE`) |
| `latent_dense_q4.bin` | 1,981,808,640 | the Q4 alternative, unreferenced by `model.json` |
| `dense.bin` | 1,538,625,024 | |
| `mmproj-BF16.gguf` | 907,543,008 | vision encoder — needs `strata-vision`, not built here |
| `mtp/{experts,dense}.bin` | 823,887,872 | 1.26 B draft head, same latent format |
| `profile.bin` | 196,632 | static expert profile |
| `model.json`, `index.txt`, `labels.bin`, `release-scope.json`, `start.sh` | 240,891 | run contract, pack index, router labels, license scope record, launcher |
| `tokenizer/` | 9,495,724 | |
| `assets/` | 16,782,406 | card art and the demo video |

`model.json` is the run contract, not a model config: `"exe": "strata"`,
`"pack_format": "strata pack index v3"`, 20 native args (`--max-context 131072`, `--kv int8`,
`--kv-resident 32768`, `--spec 4`, `--pcie-mode dma`) and eight `STRATA_LATENT_*` env settings.

**Why neither fleet engine family can serve it.** *llama.cpp: rejected.* The skeleton's arch
`qwen4exp` **is** mapped by the lane's pinned image (`upstream-b80ec40`), so the arch string proves
nothing — the 1,079 tensors are attention, GDN/SSM, hyper-connections (`hc_*`), sparse indexer, shared
expert (`ffn_*_shexp`) and routers (`ffn_gate_inp*`), and the 512 latent experts exist solely in
`experts.bin`. There is no external-pack reader and no expert tensors to find. *vLLM/SGLang: rejected,
and not convertible.* No `config.json`, no safetensors, no `auto_map`, no modeling code (only
`tokenizer/` is HF-shaped). The base lane's SGLang arm serves Qwen's full-width 2560 experts; here
every expert is rank-1792 with per-layer D/U projections, so the full-width weights are unrecoverable
by construction — a dead end, not a packing question.

**The engine this arm builds.** Edge0's GitHub releases carry no Linux asset (Windows x64/arm64,
macOS arm64, Android), and the `linux-aarch64` engine on Niko1221/Strata's signed feed is upstream
Strata **without** latent-MoE — so `mods/edge0-strata-build` compiles `strata` at the pinned commit
with the documented Linux CUDA build (`-DCMAKE_CUDA_ARCHITECTURES=native -DSTRATA_ENABLE_CUDA=ON`,
ggml from llama.cpp `3cf03257…`), keyed by a hash of both pins, gated on `src/core/latent_dense.cpp`,
sm_121 device code and the `STRATA_LATENT_DENSE` literal, then serves through their `serve/server.py`
(pure Python: numpy/jinja2/regex/yaml, no torch). `launch.sh` rewrites the run config to absolute
`exe`/`cwd`/`tokenizer`/`log` under `/cache/runtime` — their `start.sh` would log into the snapshot —
and adds exactly one arg, `--mmap-experts`, because a GB10 would otherwise pin a second 44.3 GiB copy
of the expert pool in host RAM.

**Known risks, named.** `EDGE0.md` records that their DGX Spark build script (`spark/`) and
`packaging/` are *not* in the published snapshot, so the generic Linux build is a hypothesis for this
part rather than their measured path; the all-resident verify path is opt-in because it hung on an RTX
Spark N1X with every expert resident; and the pack's own `--max-context 131072` exceeds the 128K the
vendor documents as untested. The vendor's own Spark row for the base Qwen NVFP4 pack (42.8/40.5/40.1
decode at 4K/16K/32K) is the only performance evidence on this hardware, and it is another pack.

**License — settled (`#87`): the terms do not apply to our use, not a lane decision.** Edge0 Community
Model License 1.0 over the Qwen Community License 1.0, both binding (`§2` "Permission from Edge0 is not
permission from Qwen, and permission from Qwen is not permission from Edge0"). §3(b) puts benchmarking
and publication of findings inside the grant with no prior approval, §4(b)/(c) reserve commercial
inference services and independent coding/office assistants to a separate written Edge0 license. The
owner ruled on 2026-11-20 that the license terms do not apply to our use case, so the license does
not block; the 2026-12-23 serving assessment retired the arm to `attic/explore/` on measured
throughput, not license.

## zz-sensenova-loop-9b-bf16-thinking-ref-vllm — retired 2026-12-22

**Retired to [`attic/explore/zz-sensenova-loop-9b-bf16-thinking-ref-vllm.yaml`](../../attic/explore/zz-sensenova-loop-9b-bf16-thinking-ref-vllm.yaml) on 2026-12-22** ([manifest](../../attic/explore/ARMS-MANIFEST.md)): the reference route was a correctness probe only, and the model still has no production engine support (llama.cpp registers no `sensenova_loop`, vLLM PR #64832 and SGLang PR #47281 were unmerged). The bring-up record stays below.

**Boot-verified 2026-11-20 (reference route, TP=1 on `.30`); receipt
`head:~/benchmarks/tp2-completion-20261120/sensenova-loop-9b/`.** Staged 19.3 GB in 2 m 39 s; the
mod's fail-closed gate passed in-container (`transformers 5.19.0` carrying `create_causal_mask`,
`create_recurrent_attention_mask` and `Qwen3_5ForConditionalGeneration`); ready **3 m 12 s** after
container start; one `/v1/chat/completions` answered 200 with 331 completion tokens in 85.9 s and both
`content` and `reasoning_content` populated. One launch defect surfaced first: a SHA-only download
writes no `refs/` entry and the container runs `HF_HUB_OFFLINE=1`, so the first attempt died
`LocalEntryNotFoundError`; `hf download sensenova/SenseNova-Loop-9B` wrote `refs/main = 3cc220e9`
(metadata only) and the relaunch was clean — the validator's `unpinned-model-revision` warning,
confirmed.

**Authored 2026-11-20.** `sensenova/SenseNova-Loop-9B` is a 9.66B-parameter BF16 looped
multimodal checkpoint: 19,318,812,640 B in 11 shards plus a 15-tensor `mtp.safetensors` MTP head. Every
shard header was re-read from the Hub and matched against `model.safetensors.index.json` — 872
tensors, no missing and no extra keys, each shard's largest tensor end offset equal to its file size.

**The architecture is the reason.** `architectures: [SenseNovaLoopForConditionalGeneration]`,
`model_type sensenova_loop`, `auto_map` for all four auto classes, code in
`modeling_sensenova_loop.py`. `loop_settings {start 4, end 28, eval_count 2}` replays physical layers
4..28 a second time — 56 layer executions over 32 weight sets, each visit with its own DynamicCache
slot — and `mhc {start 4, end 28, streams 2, iterations 20}` expands the residual into two
Sinkhorn-routed streams backed by 96 trained `mhc_attn`/`mhc_ffn` tensors. Text tower `qwen3_5_text`
(24 linear-attention + 8 full-attention of 32 layers, head_dim 256, 16 q / 4 kv, vocab 248,320, YaRN
2.0 over 262,144 to 524,288); vision tower `qwen3_5_vision`, 27 blocks at hidden 1,152.

**Engine choice is a set of rejections.** llama.cpp: upstream `src/llama-arch.cpp` registers no
`sensenova_loop` (only `sensenova_u1`), and the official GGUF is published for the OpenSenseNova fork
at `24ea7bb7`, so every pinned llama.cpp image rejects the file at load. vLLM: the pinned image's
registry has `Qwen3_5ForConditionalGeneration` and no SenseNova entry; the card points at unmerged PR
#64832. SGLang: unmerged PR #47281, absent from `v0.5.22`. transformers: loads it, which is this arm —
`vllm/vllm-openai:v0.32.0` is a carrier only, and its transformers pin (`>=5.16.1, <5.20.0`) contains
the card's checked 5.18.0.

**Reference route and its limits.** `mods/sensenova-loop-ref-launcher` fails closed unless the image
carries the `qwen3_5` symbols the remote code subclasses, then serves `/health`, `/v1/models` and a
non-streaming `/v1/chat/completions` over `apply_chat_template`, splitting the thinking block into
`reasoning_content`. One request at a time, no batching, no paged KV, greedy, 32,768-token prompt cap
(~1 GiB of KV at the cap). Every number it produces is a correctness probe, never a serving benchmark.

**License: apache-2.0.** The base repo ships no `LICENSE` file; the Apache-2.0 text is in the GGUF
sibling. Gating is `auto` with no personal fields.

**Unmeasured, all of it.** No C1–C10, no Mem%, no accuracy, no tool-call or thinking-budget figure.
The card's 2.9x loop scaling, MTP/DSpark spec decode and 15 GiB multimodal at 256K are vendor claims.
First boot gate: the mod gate plus one chat completion, on a node clear of the protected serve.

## [twil-8b-bf16-reasoning-sglang](../../attic/explore/twil-8b-bf16-reasoning-sglang.yaml)

**Retired 2026-12-22** to
[`attic/explore/twil-8b-bf16-reasoning-sglang.yaml`](../../attic/explore/twil-8b-bf16-reasoning-sglang.yaml)
as the #1-ranked conservation retirement at base `62b34484` (score 43.6) for the two `recipes/muse/`
Muse-Glimmer 1.5 arms. It was eval-only and never measured; the record below is frozen provenance.

**Authored 2026-11-16, booted 2026-12-01 on `v1.0.0-cu130`, and the lane's second eval-only arm.** `webAI-Official/TwIL-8B`
is an 8.79B dense **Granite-4.2** derivative (`base_model: ibm-granite/granite-4.2-8b`, 40 layers,
8 KV heads, `max_position_embeddings: 131072`), post-trained for reasoning/math/code. It ships two
bf16 variants on one arch and tokenizer — `model-balanced.safetensors` at the repo root (16.38 GiB)
and `verbose/model-verbose.safetensors` — plus GGUF F16/Q8_0/Q4_K_M builds; this arm serves the root
checkpoint only and does not use the GGUFs.

**Engine choice is measured, not assumed.** `lmsysorg/sglang:v1.0.0-cu130@sha256:02dea624…` is the
fleet-resident, publicly pullable digest of the 2026-12-01 CVE re-pin, and `models/granite.py` implements
`GraniteForCausalLM` including the family's `attention_multiplier` — checked *inside* the superseded
`v0.5.22-cu130` on 2026-11-16; the lane then booted PASS on the pinned `v1.0.0-cu130` on 2026-12-01
(`sglang 1.0.0`, chat `finish_reason=stop`). vLLM 0.32.0 also registers `GraniteForCausalLM`, so the pair is a tie on architecture
support and the lane's bf16 text convention (`spark-x2.6-4b-bf16-sglang`) decides it. No
`--trust-remote-code` (stock granite code), no reasoning or tool parser (unmeasured on this
checkpoint, and a wrong parser reshapes output silently), no `--chat-template` (the snapshot carries
`chat_template.jinja`).

**Fit arithmetic.** 8.79B x 2 B = 17.58 GB = **16.38 GiB** of weights. KV is
40 layers x 8 KV heads x 128 head-dim x 2 (K,V) x 2 B = **160 KiB/token**, i.e. **20.0 GiB** at the
full 131,072-token window, so the arm sits near **40 GiB of the ~109 GB** usable on one GB10 —
comfortably inside, which is why the shipped `max_model_len` is the card's own 131,072 and not a
reduced window.

**License: non-commercial, eval-only.** The card is `license: other` and the checkout's `LICENSE.md`
is the **webAI Non-Commercial License ver. 1.0**: §3.3 limits the Work and any derivative to
non-commercial research and education, §3.1 makes redistribution carry a complete copy of the license
plus the retained notices, §3.5 forbids implying webAI's endorsement, §3.6 terminates on violation.
The recipe banner carries those terms and the attribution, and the arm is presented **eval-only**,
never as a production default; an operator needing a commercial arm swaps the checkpoint, because the
serving path is checkpoint-agnostic.

**Booted, still unmeasured.** No C1–C10, no Mem%, no accuracy, no tool-call or thinking-budget
measurement — the card's own benchmark claims and `arxiv:2607.02770` are the only quality evidence.
The 2026-11-10 survey read produced the class and the file sizes, and the 2026-12-01 boot on
`v1.0.0-cu130` (above) reached readiness and answered a chat, but no throughput or quality cell exists.

## [muse-glimmer-30b-q4km-thinking-tools-llamacpp](muse-glimmer-30b-q4km-thinking-tools-llamacpp.yaml)

**Boot-verified 2026-11-20 (TP=1 on `.30`); receipt
`head:~/benchmarks/tp2-completion-20261120/muse-glimmer-30b/`.** Ten slots (`n_slots = 10`,
`n_ctx_slot = 131072`, `kv_unified false`), ready at once from the pool; ladder (5 runs/cell, depth 0,
pp 2048 / tg 128): c1 **882.4 / 12.5**, c2 **813.4 / 24.6**, c5 **812.7 / 29.4**, c10 **839.1 / 61.3**
t/s with ttfr 2136 / 4195 / 9680 / 15976 ms; one tool round trip returned
`get_weather {"city":"Berlin"}`. Quality was **not** re-scored — the lane already rejected this
checkpoint on quality, and this boot measures speed and the tool surface only.

**Shipped 2026-11-22 (owner, ViBoard thread t26); authored 2026-11-20.** `meta-models/Muse-Glimmer-30B` (29.78B BF16) in the
house 4-bit class, served from the **author org's own GGUF**: `meta-models/Muse-Glimmer-30B-GGUF` @
`b44f1072`, `Muse-Glimmer-30B-KQuant-17GB-Q4_K_M.gguf`, **16,756,683,904 B**. Header read from the
file: `general.architecture = muse-glimmer`, Q4_K_M (365 Q4_K, 52 Q6_K, 1 Q5_K, 313 F32 = 731
tensors), 52 blocks, 131,072 ctx, hidden 6,656, ffn 19,968, 32 q / 2 kv at 128, sliding window 2,048
over a 3-sliding-to-1-full pattern — every value equal to the BF16 `config.json`.

**Engine — llama.cpp `a37cc46` registers the arch and the parser.** The pinned
`ghcr.io/littlecedar/littlecedar-llamacpp:upstream-a37cc46-cu130@sha256:ef2d4bc8…` carries
`LLM_ARCH_MUSE_GLIMMER` and `src/models/muse-glimmer.cpp`, and a37cc46 detects this checkpoint's own
ATEM template (`<atem:function_calls>` + `<|eom|>`) into `common_chat_params_init_muse_glimmer`, which
routes the `to=self` channel to `reasoning_content` and converts `to=<tool>` channels into
`tool_calls`. Text-only: the perception encoder is a separate `mmproj` file and is not staged.

**It measures decode, not quality.** This is the checkpoint the lane already rejected on 2026-10-21:
the two shard LFS oids, `config.json`, `generation_config.json` and the tokenizer are byte-identical
from `7af58019` through `1297fd7` (only the chat template moved), and the control measured house
**36/37** (`hard-rev` → `nurkrpas`, four of four at temperature 0) at C1 **12.1 t/s bf16** against
20.2 t/s for the NVFP4 pack. So the open questions are the 4-bit llama.cpp decode rate, the ATEM tool
round trip through a second parser, and the vendor's per-slot context arithmetic — not quality.

**Usage policy: Apache-2.0 plus obligations carried, not a gate — `#88`, settled 2026-11-22.**
`LICENSE` is verbatim Apache-2.0, and a separate `USAGE_POLICY.md` layers prohibited uses
(military/warfare/nuclear/espionage, ITAR, biological and chemical weapons conventions, under-18) on
top. Owner decision (ViBoard thread t26): ship it as a normal explore arm, with the policy's activity
reservations carried as obligations on any use — the `#84` precedent, a permissive grant plus an
obligation rather than a license class. The obligations travel with the arm to whoever runs it. Fit TP=1: 16.76 GB of
weights; 13,312 B/token on the 13 full layers with the 39 sliding layers capped at 2,048, so one
131,072-token slot costs 1.74 GB and `-c 1310720 -np 10` is 17.4 GB of KV, ~34 GB plus buffers against
~119 GiB usable.

## [flung-8b-bf16-language-flow-transformers](flung-8b-bf16-language-flow-transformers.yaml)

**Re-pinned 2026-12-16 to the OCP MXFP4 quantisation `IteraCompute/flung-8b-MXFP4` @
`62d98b133b7cc47304e36813eaa4270be5c0548d`** (6.05 GiB / 6.50 GB over two shards, compressed-tensors
`mxfp4-pack-quantized` 4-bit weights with ~2.15 GiB BF16-preserved flow/time/embed/output heads;
IteraCompute quantiser, Black Forest Labs upstream, quantisation inherits CC BY-NC 4.0 eval-only).
The carrier is unchanged: vLLM 0.33.0 pins compressed-tensors 0.17.0 and the image pins transformers
5.13.0. Note the MXFP4 export's `quantization-run.json` records transformers 5.24.1 / safetensors
0.8.0 (config.json's `transformers_version: 5.13.0` is inherited from the source checkpoint), so the
boot-proof is the 5.13.0-compatibility check; no receipt exists for the MXFP4 pin yet. The
measurements below are the **BF16** checkpoint's 2026-12-08 boot.

**BF16 checkpoint booted 2026-12-08 on `.34` (TP=1): watchdog healthy at t=173 s, `/v1/models` 200;
receipt `rcpt-5226856c9749` (`run-71ffe9ae0b02`, serve logs under
`~/.local/share/autofactory/receipts/item-323a6ad379e6/`). Prefill only: pp 200.61 / 204.67 tok/s at
c2 / c5. Decode is unmeasurable by construction on this harness — a 128-token reply is one 128-token
sampler block, every content delta of that block shares one arrival time, and llama-benchy times
decode from last-minus-first content-chunk timestamps, so a single block leaves no inter-token gaps
to time.**

The arm is IteraCompute's MXFP4 quantisation of Black Forest Labs' FLUNG-8B, a non-autoregressive
language-flow model whose text comes from 128-token blocks of a flow-matching sampler in the
checkpoint's own `modeling_flung.py` (`auto_map`, `trust_remote_code`). No pinned engine loads it
(vLLM/SGLang have no `FlungModel` architecture, upstream llama.cpp has no `flung` arch), so the arm
ships a reference FastAPI serve (`mods/flung-8b-ref-launcher`) that streams one content delta per
token as each sampler block lands. Every number here is a correctness probe, not a serving rate.

**Measured, VERIFIED (receipt `rcpt-5226856c9749`, re-parsed under the throughput evidence guards,
PR #71 `autofactory/benchmarks/throughput.py`).** Prefill survives only where the first-content-token
bound admits it: pp **200.61 tok/s at c2** and **204.67 at c5**. Refused with the guard's own
reasons: c1 pp 760,479 tok/s "came from a pre-generation chunk: prompt 2048 / e2e_ttft 9651.2 ms =
212.20 tok/s at the first content token (3584x the bound)"; c10 pp 200.39 the same (36.31 tok/s at
the first content token, 6x the bound); decode on every rung — "decode rate not measurable: no
content-delta evidence (llama-benchy --emit-progress tokens events absent)", and at c1 also "decode
rate 6610.85 tok/s exceeds the GB10 physical roof 1000 tok/s". The receipt's raw tg column (4,138 /
17.1 / 11.7 / 10.0 tok/s at c1/c2/c5/c10) predates those guards and is **not** a decode rate: c1 is
intra-block emission spread (above the 1,000 tok/s physical roof), and at c2+ the serve's
single-request lock dominates the window, so the values time queueing, not tokens. The guards are
`TG_ROOF_TOKENS_PER_SEC` (names FLUNG c1 by value), `PP_ROOF_TOKENS_PER_SEC` (names FLUNG c1's
760,479), `PP_PREGEN_TOLERANCE` 4x (names FLUNG c2's 200.6 against a 134.8 bound) and
`MIN_CONTENT_DELTAS_FOR_DECODE` 3 (a decode rate needs two real emission gaps).

**Record correction (2026-12-08).** The autofactory item (`item-323a6ad379e6`, retired 2026-12-08)
was assessed by inclusion while only the unguarded receipt existed; its inclusion text calls the
c2/c5/c10 cells "credible decode". Board item fields are append-only with no supported correction
path, so this section carries the corrected claim: **pp-only, decode unmeasurable by construction,
on receipt `rcpt-5226856c9749`**. Do not cite a FLUNG decode or TTFT number.

## [nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm](nemotron-3.5-super-vl-120b-a12b-nvfp4-vllm.yaml)

vLLM · **2 nodes (TP=2)** · **authored, first boot 2026-12-08 on the staged two-node copy**.

- **Model:** `nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4` — the Nemotron 3.5 Super omni
  reasoning checkpoint (120B total, 12B active) at NVFP4, text plus image input, pinned
  `ae136832…`; the hub configs carry `auto_map`, so the serve line passes `--trust-remote-code`.
  69.9 GiB of weights over two ranks (~35 GiB each) against the ~121 GiB unified pool per node
  leave ~56 GiB per node at util 0.75 for KV, CUDA graphs and the vision encoder; the
  262,144-token window costs ~4.8 KiB/token (~1.3 GiB over the pair). Util and seq count blend the
  vendor's VL profile (0.75 util at max-num-seqs 1) with its text profile (0.70 util, 2 seqs), so
  the combination is authored, not vendor verified.
- **Nodes reconciled to what ran (2026-12-08).** The shipped file was stale at `min_nodes: 1` and
  TP=1 while the performance run staged and booted the two-node copy; the recipe now carries
  `min_nodes: 2`, `max_nodes: 2` and `defaults.tensor_parallel: 2`.
- **c10 is slot-limited, grant 2 — footnoted, never overridden (METHODOLOGY §3).** vLLM's grant is
  `max_num_seqs`, and this serve keeps the vendor-blended `max_num_seqs: 2`, because raising it
  trades the measurement for state-pool memory. The 2026-12-08 ladder's c10 rung recorded aggregate
  **pp 794.84 tok/s** at e2e ttft **13,256.2 ms** — 10 streams over 2 slots — so the harness divides
  that aggregate by its effective slot count (2) before applying `PP_PREGEN_TOLERANCE`; the receipt
  keeps the aggregate and the cell carries `slot_cap: 2`.
- **Not measured yet:** vision-encoder behavior on real images, the `nemotron_v3` reasoning split
  against this checkpoint's reply shape (readiness gates on port and `/health` only), thinking-on
  quality, and a quotable ladder — the first pass stopped at the c10 pp guard. Allow **>= 1536
  completion tokens** on a thinking harness or a short answer budget reads as a capability miss.
  The LiLiCorr MTP drafter (~4.9 GB) is not wired.

## [minicpm5-15b-a2.5b-nvfp4-longctx-tools-vllm](minicpm5-15b-a2.5b-nvfp4-longctx-tools-vllm.yaml)

vLLM · **1 node (TP=1)** · **authored 2026-12-16 — the 4-bit arm of MiniCPM5-15B-A2.5B.**

- **Model:** `Xylolabs/MiniCPM5-15B-A2.5B-NVFP4` @ `a6e287a2…` — the public, ungated
  Apache-2.0 compressed-tensors `nvfp4-pack-quantized` 4-bit checkpoint of
  `openbmb/MiniCPM5-15B-A2.5B`, same `minicpm5_moe` arch and 524,288-token
  `max_position_embeddings`. Apache-2.0, no remote code.
- **Container:** `vllm/vllm-openai:nightly` pinned at digest
  `sha256:f86e0006…` (post-v0.34.0 `minicpm5_moe` arch and `minicpm5` tool parser).
- **Sibling:** [`minicpm5-15b-a2.5b-bf16-longctx-tools-vllm`](minicpm5-15b-a2.5b-bf16-longctx-tools-vllm.yaml)
  stays as the explicit BF16 quality control at revision `7fb38b9e…`; the BF16 arm's
  receipts are the comparison baseline (`rcpt-1074b4a64fe9`, `rcpt-1ae224e1ffa5`).
- **Not yet measured:** the NVFP4 arm is authored, not booted; it needs a first
  boot and concurrency/quality ladder before any throughput number is quoted.

## [muse-glimmer-1.5-30b-nvfp4-longctx-vllm](muse-glimmer-1.5-30b-nvfp4-longctx-vllm.yaml)

vLLM · **1 node (TP=1)** · **authored 2026-12-21 — the 4-bit NVFP4 arm of Muse-Glimmer 1.5 30B.**

- **Model:** `meta-models/Muse-Glimmer-1.5-30B-NVFP4` @ `10be8b0a…` — the ModelOpt
  mixed-precision NVFP4 checkpoint of the 30B multimodal model, about 16.21 GiB of weights
  over the Hub config's 1,048,576-token window and 3:1 sliding/full attention pattern
  (sliding window 2,048). Apache-2.0, ungated, no remote code.
- **Container:** `vllm/vllm-openai:muse-glimmer-15` — the Muse Glimmer 1.5 image
  (PR #75696, minimum vLLM 0.36.0) with the quantized vision encoder and 4-bit embeddings.
  The checkpoint auto-detects `modelopt_mixed`, so no `--quantization` override is passed.
- **Not yet measured:** the arm is authored, not booted; it needs a performance-assessment
  boot before any throughput number is quoted.

## Lumine2 — retired 2026-12-17

**Retired 2026-12-17** to
[`attic/explore/lumine2-9.65b-bf16-vision-tools-vllm.yaml`](../../attic/explore/lumine2-9.65b-bf16-vision-tools-vllm.yaml)
— **deterministic llama-benchy coherence-gate failure, not transient and not an engine fault**:
four healthy boots (`perf:healthy:clean`, oom clean, TTR ~260 s, quality battery mostly passing)
all failed llama-benchy v0.4.0's hard coherence gate at the first cell (d0 c1) with
`Coherence test FAILED: Expected 'Paris'. Got: The capital of France反过来...`, leaving
`throughput.cells` empty. The checkpoint's BC `chat_template.jinja` adds no implicit thinking
prefix (it emits a think marker only when `enable_thinking` is truthy, and the config sets no
default), so the mixed-language answer is the model's direct content rather than an unparsed
reasoning channel — a reasoning parser or `enable_thinking: false` does not change it, and
llama-benchy grades `content` + `reasoning` + `reasoning_content` anyway. No recipe knob reaches
the behavior, so the arm is retired rather than re-booted or bounced to the owner. Full outcome:
[`LUMINE2-SNAPSHOT.md` §Assessment outcome — retired 2026-12-17](LUMINE2-SNAPSHOT.md#assessment-outcome--retired-2026-12-17);
receipt `run-fd509c81bcb8` (source item `item-99b0aca74d73`). The recipe was never present under
`recipes/explore/` at `main` HEAD; it is archived in `attic/explore/` with revision
`64536d015fde3c5b519b05b314ada4c64beb646f` and Apache-2.0 provenance.

## Attic index

Everything that is not a shipped recipe lives in [`attic/explore/`](../../attic/explore/) — lane working
state, measured histories, selection receipts, serving traps, the candidate research, and the
archived recipes (4 Nemotron, 10 from the 2026-10-19 sweep, the main-image probe, 4 retired probes
2026-11-19, 4 retired 2026-11-20, 1 retired 2026-12-17, and the 2026-12-22 retirements: 2 probes
(`zz-sensenova-loop-9b-bf16-thinking-ref-vllm` and `zz-ripple-65b-preview-nvfp4-tp1-vllm`), the
four ranked conservation arms `kolibri-1-apex-24bpw-llamacpp`,
`mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm`, `twil-8b-bf16-reasoning-sglang`, and
`nemotron-3.5-lightning-30b-a3b-nvfp4-vllm`, MiMo's diagnosis + lane-local mods, and
`zz-sage-a1.5-35b-a3b-q4km-llamacpp`).



| file | what it holds / the question it answers |
|---|---|
| [`AGENTS.md`](../../attic/explore/AGENTS.md) | The lane's working notes: the full previous README — per-arm measured histories (Ling, Kolibri, Nemotron, the Laguna pair, humanizer, Qwen-Image, LTX-2.5), the selection record, and the serving/measurement traps 1–6. Start here for "why did this lane pick what it picked?" |
| [`ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md) | The 2026-10-19 Pareto selection, the 14-row tie-break record, the archived-arm manifest with one receipt per arm, the archived mods/Dockerfile, and the unmeasured-tier classification. |
| [`EXPLORE-MODELS-RESEARCH.md`](../../attic/explore/EXPLORE-MODELS-RESEARCH.md) | The read-only research pass: 8 candidate families (§1), top-3 sequencing (§2), corrections to `attic/explore/EXPLORE-CANDIDATES.md` (§3), the battery note (§4), per-arm GB10 evidence + verification checklists for the Laguna family (§5), the media-gen arms (§6) and `humanizer` (§7), and the 2026-10-16 `tfwnotops/…-ConstantKV` Kolibri-1M research queue entry (§8). Answers "what else could this lane serve, and on what precedent?" |
| [`LTX-25.md`](../../attic/explore/LTX-25.md) | LTX-2.5 bring-up notes: access/prerequisite, the pinned ComfyUI unit, weights, the two-stage measurement table, the traps re-learned. Answers "how was the LTX-2.5 runbook measured, and what did it cost?" |
| [`QWEN-IMAGE.md`](../../attic/explore/QWEN-IMAGE.md) | Qwen-Image-2.1-Turbo bring-up notes: the license banner, engine/venv design decisions, the §6 acceptance table, the two mod defects found, and the faster **vLLM-OMNI route** (measured, not shipped). Answers "how was the eval-only image arm built and verified, and what is the alternative?" |
| [`MELLUM-21.md`](../../attic/explore/MELLUM-21.md) | Mellum2.1-12B bring-up: the owner-added collection provenance, the checkpoint/chat-template facts read at the pin, why vLLM 0.29 needs no mod, the revision resolution, the **GGUF/llama.cpp route decision** and the six open boot questions. |
| [`mods/install-kolibri-plugin/`](../../attic/explore/mods/install-kolibri-plugin) | Archived with its only users (the FP8 base and three 4-bit packs); run an archived arm by path and it resolves adjacent to the recipe. |
| [`mods/kolibri-drafter-launcher/`](../../attic/explore/mods/kolibri-drafter-launcher) | Archived with the TensorFold drafter arm. |
| [`test_kolibri_plugin_mod.py`](../../attic/explore/test_kolibri_plugin_mod.py) | The archived mod's guard (no longer auto-discovered): `uv run python -B -m unittest attic.explore.test_kolibri_plugin_mod`. |
| [`kolibri-1-78b-fp8-vllm.yaml`](../../attic/explore/kolibri-1-78b-fp8-vllm.yaml) | Archived 2026-10-19 — the 2026-10-13 rank-2 pick; 47.2 t/s, 74 GB FP8, superseded by its 4-bit re-packs and Ling. Frozen provenance. |
| [`kolibri-1-nvfp4-experts-vllm.yaml`](../../attic/explore/kolibri-1-nvfp4-experts-vllm.yaml) | Archived 2026-10-19 — the best 4-bit pack (52.4 t/s, 105.6 c10, 37/37), lost the tie to APEX-24bpw on speed and size. |
| [`kolibri-1-nvfp4a16-fp8-vllm.yaml`](../../attic/explore/kolibri-1-nvfp4a16-fp8-vllm.yaml) | Archived 2026-10-19 — 36/37, same speed class as the other packs. |
| [`kolibri-1-mxfp4-mxwave-vllm.yaml`](../../attic/explore/kolibri-1-mxfp4-mxwave-vllm.yaml) | Archived 2026-10-19 — failed its own strict KL screen (0.0551 > 0.030). |
| [`kolibri-1-apex-q4k-llamacpp.yaml`](../../attic/explore/kolibri-1-apex-q4k-llamacpp.yaml) | Archived 2026-10-19 — the 4.50 bpw tier; the 2.4bpw pack wins size and every ladder cell. |
| [`kolibri-1-apex-24bpw-llamacpp.yaml`](../../attic/explore/kolibri-1-apex-24bpw-llamacpp.yaml) | Retired 2026-12-22 — #1-ranked conservation retirement at base `13a01806`; the kept 2026-10-19 smallest-262k arm (C1 63.24, c2 113.4, c10 78.6, house 37/37, needle 3/3 at 32k/131k/262k). Frozen provenance. |
| [`mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml`](../../attic/explore/mimo-v2.6-flash-rl-309b-a15b-nvfp4-vllm.yaml) | Retired 2026-12-22 — #2-ranked conservation retirement at base `13a01806`; TP=2 309B/15B NVFP4 trial, text-only 131k cell; never produced a ladder or quality receipt (zero-attention diffkv loop, `rcpt-93ca985f7032`). Frozen provenance. |
| [`MIMO-NVFP4-QKV-DIAGNOSIS.md`](../../attic/explore/MIMO-NVFP4-QKV-DIAGNOSIS.md) | The MiMo-V2.6 NVFP4 fused-QKV / zero-attention diagnosis, archived beside its retired recipe. |
| [`mods/vllm-fused-qkv-per-shard-scale/`](../../attic/explore/mods/vllm-fused-qkv-per-shard-scale) | Archived 2026-12-22 with its only user, the MiMo-V2.6 trial; patches the ModelOpt per-shard fused-QKV scales. |
| [`mods/vllm-mimo-diffkv-segment-guard/`](../../attic/explore/mods/vllm-mimo-diffkv-segment-guard) | Archived 2026-12-22 with the MiMo-V2.6 trial; forces the 2D tile-loop path on sm_121. |
| [`mods/vllm-mimo-content-probe/`](../../attic/explore/mods/vllm-mimo-content-probe) | Archived 2026-12-22 with the MiMo-V2.6 trial; rank-0 content/reasoning probe. |
| [`mods/vllm-mimo-diffkv-forward-diag/`](../../attic/explore/mods/vllm-mimo-diffkv-forward-diag) | Archived 2026-12-22 with the MiMo-V2.6 trial; read-only forward-attention diagnostic. |
| [`kolibri-1-78b-fp8-tensorfold-drafter-sglang.yaml`](../../attic/explore/kolibri-1-78b-fp8-tensorfold-drafter-sglang.yaml) | Archived 2026-10-19 — +18 % C1 over FP8 but no ladder, a 4-slot cap and a fork JIT landmine. |
| [`poolside-laguna-s-2.1-nvfp4-dflash-vllm.yaml`](../../attic/explore/poolside-laguna-s-2.1-nvfp4-dflash-vllm.yaml) | Archived 2026-10-19 — 95.61 GiB, 20.3 t/s, 33/37; dominated by Laguna-XS on every axis. |
| [`humanizer-12b-vllm.yaml`](../../attic/explore/humanizer-12b-vllm.yaml) | Archived 2026-10-19 — off-brief `/v1/completions` rewriter; 7.6 t/s, no comparable accuracy cells. |
| [`mellum2.1-12b-a2.5b-bf16-thinking-vllm.yaml`](../../attic/explore/mellum2.1-12b-a2.5b-bf16-thinking-vllm.yaml) | Archived 2026-10-19 — the BF16 parent of the kept Q4_K_M arm; dominated on speed, size and measured accuracy. |
| [`mistral-small-4-119b-nvfp4-vllm.yaml`](../../attic/explore/mistral-small-4-119b-nvfp4-vllm.yaml) | Archived 2026-10-19 as measured-rejected — 28.94 t/s, 89,216-token ceiling at 1.01× concurrency. Frozen provenance. |
| [`Dockerfile.kolibri1-tensorfold-drafter`](../../attic/explore/Dockerfile.kolibri1-tensorfold-drafter) | Build provenance for the retired TensorFold drafter image. |
| [`nemotron-3.5-lightning-30b-nvfp4-dspark-vllm.yaml`](../../attic/explore/nemotron-3.5-lightning-30b-nvfp4-dspark-vllm.yaml) | Archived recipe — the lane's original shipped default (262k, util 0.80), the fastest measured arm of its day (77.7 t/s) and the smallest (21 GB), but the lane's lowest accuracy (33/37). Frozen provenance — do not retune. |
| [`nemotron-3.5-lightning-30b-nvfp4-dspark-1m-vllm.yaml`](../../attic/explore/nemotron-3.5-lightning-30b-nvfp4-dspark-1m-vllm.yaml) | Archived recipe — a variant of the 262k arm testing the card's 1M-context claim at util 0.91. Frozen provenance — do not retune. |
| [`nemotron-3-super-120b-a12b-nvfp4-vllm.yaml`](../../attic/explore/nemotron-3-super-120b-a12b-nvfp4-vllm.yaml) | Archived recipe — the 123.6B/12.2B-active NVFP4 trial: house 37/37 and a unique one-node 262k window, but 15.9 t/s C1. Boots only after deleting `--swap-space 0` (unrecognized in vLLM 0.29.0). Frozen provenance — do not retune. |
| [`zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm.yaml`](../../attic/explore/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm.yaml) | Retired 2026-11-19, TP=4 — measured: ladder 26.20/40.66/63.96/69.80 t/s, house **37/37**, needle 20/20 at 32k and 131k, BFCL **1112/1240 = 89.68 %**. Receipt `head:~/benchmarks/h2h-20261107/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm/` (`ladder.json`, `client/{house,bfcl}.json`). |
| [`zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm-boot2.yaml`](../../attic/explore/zz-beam-1.0-501b-a23b-nvfp4-tp4-vllm-boot2.yaml) | Retired 2026-11-19, TP=4 — second-boot twin (comment-only copy, so one recipe name cannot hold two queue rows): ladder **33.09±2.50 / 44.91±3.50 / 59.71±10.50 / 69.86±7.41 t/s** (C1 +26.3 %, C5 −6.7 % vs boot 1). Receipts `…/zz-beam-…-boot2/ladder.json`, `…/receipts/zz-beam-…-boot2.json`. |
| [`zz-ernie-5.5-flash-base-tp4-sglang.yaml`](../../attic/explore/zz-ernie-5.5-flash-base-tp4-sglang.yaml) | Retired 2026-11-19, TP=4 — **refused boot**, task `sparkrun_e59088ba4d0f3858_3780b01ec8c1`: all 128 shards loaded from the pinned snapshot, then `Capture cuda graph failed: … Unsupported architecture for sparse decode fwd` (FlashMLA builds `sm_100a`/`sm_103a` only; the GB10 dynamic-smem probe reads 101,376 B against the kernel's 227 KiB `static_assert`). Per-rank `MemAvailable` minima 14.79–15.04 GiB. |
| [`zz-kimi-k3.1-pro-pruned75-load-format-dummy-vllm-tp4.yaml`](../../attic/explore/zz-kimi-k3.1-pro-pruned75-load-format-dummy-vllm-tp4.yaml) | Retired 2026-11-19, TP=4 — measured parameter-floor isolator: `--load-format dummy` dive **112.05/109.84/108.20/109.46 GiB** (inside the 110.7 ± 10 % gate), floors **5.012/7.565/9.170/7.856 GiB**; the ≥6 GiB falsifier is not met, so the parameter set alone sits at five to nine GiB per rank. Receipt `head:~/benchmarks/tp4-20261111/zz-kimi-k3.1-pro-pruned75-load-format-dummy-vllm-tp4/mem-floor.json`. |
| [`kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4.yaml`](../../attic/explore/kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4.yaml) | Retired 2026-11-21, TP=4 — fit rejection, then the engine's KV-init contract: 442.85 GiB body = **110.71 GiB/rank**, and the weight-tensor allocation alone took host `MemAvailable` to **0.79 / 1.79 / 2.03 / 4.07 GiB**. Never served. Receipts `head:~/benchmarks/fit-kimi-eager-20261110/`, `head:~/benchmarks/h2h-20261107/kimi-k3.1-pro-pruned75-mxfp4-vllm-tp4/`. |
| [`kimi-k3.1-pro-pruned75-mxfp4-dspark-vllm-tp4.yaml`](../../attic/explore/kimi-k3.1-pro-pruned75-mxfp4-dspark-vllm-tp4.yaml) | Retired 2026-11-21, TP=4 — the same body plus `LithosAI/Kimi-K3.1-Pro-DSpark` (`d791d217`) as a `dspark` speculator: drafter config bind proven (4,598,107,009 params, `model.layers.93`), **no serve** — rank 0 carried 4.19 GiB more on top of a body that already did not fit. Receipt `head:~/benchmarks/h2h-20261107/kimi-k3.1-pro-pruned75-mxfp4-dspark-vllm-tp4/`. |
| [`kimi-k3.1-pro-pruned75-mxfp4-vllm-tp2-pp3.yaml`](../../attic/explore/kimi-k3.1-pro-pruned75-mxfp4-vllm-tp2-pp3.yaml) | Retired 2026-11-21, six nodes TP=2 x PP=3 — the memory question answered (**75.25-76.31 GiB/rank**, six distinct stages loaded, KV 20.1-22.8 GiB/rank at util 0.82, rank minima 19.9-29.4 GiB, no guard trip) and the serve refused in KV-cache init. Receipt `head:~/benchmarks/tp4-20261111/kimi-six/` (`receipt-boot5.md`, `receipt-boot6.md`). |
| [`zz-spark-x2.6-4b-int8-sglang.yaml`](../../attic/explore/zz-spark-x2.6-4b-int8-sglang.yaml) | Retired 2026-11-20 — **kernel refusal**: loads (5.47 GB in 28.08 s), dies 57 s in during prefill CUDA-graph capture, `NotImplementedError: No implemented int8_scaled_mm for current compute capability` (GB10 is sm_121, the pinned `v0.5.22-cu130` has no INT8 GEMM). No ladder or quality cell. Receipt `head:~/benchmarks/spark-x26-20261022/` (`boot-int8.log`, `serve-int8.log`). |
| [`zz-spark-x2.6-4b-fp8-ngram-sglang.yaml`](../../attic/explore/zz-spark-x2.6-4b-fp8-ngram-sglang.yaml) | Retired 2026-11-20 — **measured-rejected 2026-10-25**: NGRAM **38.0 / 69.6 / 134.7 / 189.0** vs plain **40.3 / 75.7 / 143.8 / 214.8** t/s at c1/2/5/10, same node and window, n=5 (−5.7 % C1 to −12.0 % C10). Receipt `head:~/benchmarks/tplt4-20261024/sparkx26/` (`ladder-ngram.yaml`, `ladder-plain-ctl30.yaml`). |
| [`zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml`](../../attic/explore/zz-mellum2.1-12b-a2.5b-q4km-thinking-llamacpp-mmap-loadmode.yaml) | Retired 2026-11-20 — the maintained copy of the mmap A side (revision `4159d684`, `--load-mode none` spelling); mmap ON vs the shipped OFF: **108.80 vs 110.64 / 151.78 vs 151.87 / 196.48 vs 208.28 / 143.45 vs 144.82** t/s, worst cell C5 −5.7 %. Receipt `~/benchmarks/mellum-mmap-20261019/`. |
| [`lumine2-9.65b-bf16-vision-tools-vllm.yaml`](../../attic/explore/lumine2-9.65b-bf16-vision-tools-vllm.yaml) | Retired 2026-12-17 — **deterministic llama-benchy coherence-gate failure**: four healthy boots (`perf:healthy:clean`, oom clean, TTR ~260 s, quality battery mostly passing) all failed at d0 c1 with `Coherence test FAILED: Expected 'Paris'. Got: The capital of France反过来...`, leaving `throughput.cells` empty; the BC chat template adds no implicit thinking prefix and no recipe knob changes the answer. Evidence: [`LUMINE2-SNAPSHOT.md`](LUMINE2-SNAPSHOT.md#assessment-outcome--retired-2026-12-17); receipt `run-fd509c81bcb8`. |
| [`zz-sensenova-loop-9b-bf16-thinking-ref-vllm.yaml`](../../attic/explore/zz-sensenova-loop-9b-bf16-thinking-ref-vllm.yaml) | Retired 2026-12-22 — boot-verified reference route only (receipt `head:~/benchmarks/tp2-completion-20261120/sensenova-loop-9b/`), no serving measurement path; llama.cpp registers no `sensenova_loop`, vLLM PR #64832 and SGLang PR #47281 were unmerged. |
| [`zz-sage-a1.5-35b-a3b-q4km-llamacpp.yaml`](../../attic/explore/zz-sage-a1.5-35b-a3b-q4km-llamacpp.yaml) | Retired 2026-12-22 — **promotion fails the lane C10 bar (85.2 < 116.27)**; 2026-11-20 ten-slot ladder C1 **72.1** / C2 **99.9** / C5 **100.2** / C10 **85.2** t/s (prefill 1971.2 / 1861.0 / 1748.1 / 1674.6), house **36/37** (EASY 19/19, HARD 17/18). The one miss `hard/trick-1` is a deterministic model reasoning loop, not a serve defect: **4/4** empty replies across 2026-11-20 and 2026-11-22 (3/3 in 108/111; 200 `finish_reason=length`, `content=""` with 16,063 chars of `reasoning_content` at 4096 tokens). The recipe shipped `parallel: 4` while the measured ten-slot ladder ran `-o parallel=10`, so the checked-in geometry was never the measured one. Receipts `head:~/benchmarks/tp2-completion-20261120/sage-a1.5-35b/` and `head:~/benchmarks/sage-20261122/run.md`. Retired sibling: [`attic/explore/zz-sage-a1.5-35b-a3b-fp8-sglang.yaml`](../../attic/explore/zz-sage-a1.5-35b-a3b-fp8-sglang.yaml). |
| [`zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml`](../../attic/explore/zz-ripple-65b-preview-nvfp4-tp1-vllm.yaml) | Retired 2026-12-22 — measured-rejected: ladder **4.0 / 7.7 / 17.2 / 25.3 t/s** at c1/c2/c5/c10, house **36/37** @4096 (miss `hard-arith-1`), TEB 100 (15/15, 0 partial), KV **796,898 tok = 1.52×** at 524,288, util 0.78. Hard tier (n=200) unmeasured (GSM8K/ARC 90–120 s/case, 6–7 h/arm, partial attempts stopped after 100 min) and needle 0/3 at 524,288 confounded (64-token default budget at depths 10/50; earlyoom SIGTERM at depth 100 under util 0.90). Receipts `head:~/benchmarks/h2h-20261107/zz-ripple-65b-preview-nvfp4-tp1-vllm/`, `head:~/benchmarks/tp2-completion-20261120/ripple-nvfp4-tp1/`, `head:~/benchmarks/tp2-depth-20261120/ripple-nvfp4-tp1/`. |
| [`twil-8b-bf16-reasoning-sglang.yaml`](../../attic/explore/twil-8b-bf16-reasoning-sglang.yaml) | Retired 2026-12-22 — **#1 ranked conservation retirement** at base `62b34484` (score 43.6) for the two `recipes/muse/` Muse-Glimmer 1.5 arms; eval-only Granite-4.2-8B-derivative SGLang arm, authored 2026-11-16 and booted 2026-12-01 on `v1.0.0-cu130` (chat PASS), never measured for throughput or quality. |
| [`nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml`](../../attic/explore/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml) | Retired 2026-12-22 — **#2 ranked conservation retirement** at base `62b34484` (score 43.5) for the two `recipes/muse/` Muse-Glimmer 1.5 arms; was KEEP 2026-10-21. C1 **63.27 ± 0.65**, ladder 63.27 / 90.81 / 122.27 / 144.15 t/s at c1/2/5/10, house **37/37** @2048, 20.10 GiB weights, 32,768-token window; receipts `~/benchmarks/reasoning-candidates-20261021/`, `~/benchmarks/tp12-20261103/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm/`. |


---

## Footnotes from root README

_These footnotes were moved here from the root [README.md](../../README.md) to keep the main index concise. They document arm-specific measurement provenance._

* _The **Nemotron-3.5-Lightning** row is its first boot (2026-10-21, `.35`, manual docker, no new image):
  TTR ≈ 6 min in, 20.10 GiB of NVFP4 weights, `max_model_len 32768`, KV 10,703,667 tokens = 326.65×, C1 63.27 ± 0.65
  at d0 pp2048/tg128. House **37/37** — the first pass at `--max-tokens 1024` read 36/37 because the greedy `big-1`
  answer was truncated mid-number; at 2048 the same request answers `1111111110` after 1,018 reasoning tokens. Budget
  ≥1536 completion tokens for any thinking arm on this instrument. Tool calling passes
  (`get_weather` with populated arguments). Receipt `~/benchmarks/reasoning-candidates-20261021/`; retired
  2026-12-22 to `attic/explore/nemotron-3.5-lightning-30b-a3b-nvfp4-vllm.yaml` as a ranked conservation
  retirement; lane section
  [`recipes/explore/README.md`](recipes/explore/README.md#nemotron-35-lightning-30b-a3b-nvfp4-vllm)._
* _The two llama.cpp rows render no util, so their Mem% is `—`: llama.cpp sizes its own pool from `--ctx-size`/`--parallel`. **The Mellum row's bfcl cell is the 4096-budget leg** (`--bfcl-max-tokens 4096`, `~/benchmarks/mellum-gguf-tools4096-20261017/`): at the pre-`ecddfd4` 512 default the same arm scored 73.5 %, with 179 of the two parallel categories' 400 questions cut to no call at all; at 4096 only six are cut and the residual loss there is multi-call shape, not budget._
* _The **Muse-Glimmer** row is the author org's own GGUF (`meta-models/Muse-Glimmer-30B-GGUF`, Q4_K_M 16.76 GB) booted 2026-11-20 on `.30` (`head:~/benchmarks/tp2-completion-20261120/muse-glimmer-30b/`): ten slots, ladder @ d0 pp2048 tg128 n=5, and one ATEM tool round trip; quality was not re-scored, because the lane already rejected this checkpoint on 2026-10-21. Shipped 2026-11-22 (owner, ViBoard thread t26) with the checkpoint's Apache-2.0 grant plus its separate `USAGE_POLICY.md` obligations carried, not waived — the `#88` decision._
* _The **APEX-24bpw** row is one boot, decode rows only (`is_context_prefill_phase: false`): ladder `bench_d165fa4b0bea` + triage `bench_a0ecb791dfe6` in `~/benchmarks/kolibri-gguf-20261018/`, whose same-boot C1s are 63.83 / 63.24. Retired 2026-12-22 to `attic/explore/kolibri-1-apex-24bpw-llamacpp.yaml` as a ranked conservation retirement._
* _**2026-10-19 selection:** five measured chat arms were selected — accuracy leader (ling; now in [`recipes/ling/`](../ling/)), smallest 262k with measured headroom (APEX-24bpw; retired 2026-12-22), best 262k aggregate at c10 (Laguna-XS), fastest/smallest GGUF (Mellum Q4_K_M), and the 2026-10-21 Lightning boot (fastest single-node C1 in the lane at 20.1 GiB; retired 2026-12-22). Ten measured arms were retired to [`attic/explore/`](../../attic/explore/) with one receipt per arm in [`ARMS-MANIFEST.md`](../../attic/explore/ARMS-MANIFEST.md); the media-gen, TTS and text-rewriter arms moved to the [Media](../media/README.md) lane on 2026-10-22; the lane's full 17-row decision table is in [`recipes/explore/README.md`](README.md#selection-2026-10-19)._
* _A **Kolibri-1 1M constant-state** arm was measured 2026-10-18 (`~/benchmarks/kolibri-state-20261018/`) and gets **no row**: it is not a recipe. That release is PolyForm-Noncommercial-1.0.0, so the arm was eval-only — nothing entered `recipes/` or `mods/`. Result: a 999,155-token needle passes in 829.7 s with GPU KV at 0.2 % of a 10.63 M-token pool (the plugin patches FlashInfer fp8 KV on SM121 cleanly), but the real per-request cost is a **10.44 GiB host archive per 1M request** — ~54× the release's billed 0.208 GB — so concurrency at 1M is 1._
* _The **Ternary-Bonsai** row is a gate-passing alternative, not the selected arm (Mellum2.1 keeps the SELECTED row): the easy-traffic bar (C1 ≥ 69.28 / C10 ≥ 116.27 / house ≥ 36/37) cleared on a quiet node — C1 **75.51 ± 1.38** / C10 **129.79 ± 0.90**, house 36/37 @4096 thinking-on — at **2.38 GiB** resident, ~1/5 of Mellum's footprint. A bare `-H` launch dies in sparkrun's GGUF quant matcher; launch against `--cluster WOPR`. Vision round-trips on an http-URL image (base64 data-URIs fail in this build). Receipts `head:~/benchmarks/tplt4-20261024/bonsai/`; lane section [`recipes/explore/README.md`](recipes/explore/README.md#ternary-bonsai-2-9b-q2_0-llamacpp)._
* _The **Laguna-M.1** row is the family's **two-node ceiling reference** (2026-10-20 test pair, `bench_6ca06d393d60`, 129.75 GiB staged, 259.51 GiB distributed): C1 **12.85 ± 0.08** → C10 **34.64 ± 0.06** t/s, flattening past c5; house 37/37, needle 3/3 at 262,144, tools 60.5 % (the whole loss is `parallel`/`parallel_multiple` emitting one call per response). The recipe's `container:` was bumped to `vllm-openai:v0.32.0` on 2026-10-22 for a CVE and has **not** been re-booted on it — every cell here is the `v0.29.0` boot. Receipt `~/benchmarks/laguna-m1-20261020/`; lane section [`recipes/explore/README.md`](recipes/explore/README.md#poolside-laguna-m1-nvfp4-vllm-tp2)._
* _The **Spark-X2.6** rows are the lane's 2026-10-22 tier A/B (`~/benchmarks/spark-x26-20261022/`): bf16 is the accuracy control (house **37/37** thinking-on, 30/37 thinking-off) and FP8 the shipped fast tier (C1 +100 % / C10 +39 % over it, house 37/37 on the rerun). The FP8 recipe carries no `metadata.tags`, so its Flags cell stays `—`. Its one rated risk: `trick-2` runs away at a 4096-token cap (`max_tokens` ≥ 8192 answers 3/3, 0 empty)._
* _**Ripple-65B Preview** (dense 65B, 80 layers, 2M positions, card claim 80.52 TerminalBench 2.1): the **NVFP4 + DFlash2** arm is promoted to the shipped lane as `recipes/explore/ripple-65b-preview-nvfp4-tp1-dflash2-vllm.yaml` on the 2026-11-20 measurements (C1 9.9 / C2 16.5 / C5 24.2 / C10 34.5 t/s, house 36/37 @4096, needle 3/3 @131072, GSM8K 94.0 %, ARC 94.0 %, BFCL 91.2 % reduced shape, TEB 100; rank 33.0, verdict healthy; Apache-2.0, `gated: false`). Flags: ✨🐢🧠🦾🔧 (C1 < 40 t/s; shipped `max_model_len` 131072 is below the large-context threshold). Its no-drafter NVFP4 TP=1 twin and the BF16 TP=2 control remain `zz-` probes, measured on 2026-11-20 on the `vllm/vllm-openai:nightly@sha256:390a656b…` digest (vLLM ≥ 0.33.0 is the only build with `ricursive`), with the DFlash2 cell since re-pinned to `sha256:201cdf35…` (Docker Hub manifest list, 2026-12-13) after the 2026-12-12 parity A/B on `sha256:61491ab1…` (receipt `rcpt-f3b51e44e59f`) and the BF16 cell on the relayed copy of the 390a656b arm64 child. Quant matrix, fit arithmetic, the boot discriminators and the named unknowns: [`recipes/explore/README.md`](recipes/explore/README.md#ripple-65b-preview-2026-11-08-trial)._

**Ripple-65B Preview DFlash2 pin bump (2026-12-11).** The model repo revision moved `99eea447` → `b4b4e36` with only non-weight files changed (README.md, generation_config.json, inference/local/model.py), so this is a parity check, not a new arm. ABBA pair on one image digest (`sha256:390a656b…`; a1/b1/b2/a2, two legs per side, 10 samples per rung, d0 pp2048/tg128): the candidate measured C1 **9.41** / C2 **16.83** / C5 **24.55** / C10 **35.38** t/s against the baseline's 9.56 / 16.28 / 24.11 / 34.56 — every rung inside the 5 % tolerance band (worst 3.4 % at C2; 1.5 % below baseline at C1) — and identical quality at **12/12** on the paired instrument (contract 2/2, house 4/4, hard 2/2, needle 2/2, BFCL 2/2), with both boots healthy and `oom_verdict: clean`. Candidate TTR 578 s at `gpu_memory_utilization: 0.75`. The earlier full battery on the same weights stands unchanged (house 36/37; GSM8K 94.0 %, ARC 94.0 %, BFCL 91.2 % reduced shape, TEB 100). The bump is behavior-neutral; the new pin is adopted.

**Mellum2.1 Q4_K_M pin bump (2026-12-11).** The model repo revision moved `4159d684` → `42f68c5f` with only non-weight files changed (README.md), so this is a parity check, not a new arm. ABBA pair on one image digest (`sha256:ad140554…`; a1/b1/b2/a2, two legs per side, 10 samples per rung, d0 pp2048/tg128): the candidate measured C1 **113.0** / C2 **152.0** / C5 **207.1** / C10 **186.0** t/s against the baseline's 112.6 / 151.1 / 205.4 / 185.8 — every rung inside the 5% tolerance band (worst 0.8% at C5, all four above baseline) — and identical quality at **11/12** on the paired instrument (contract 2/2, house 3/4, hard 2/2, needle 2/2, BFCL 2/2), with both boots healthy and `oom_verdict: clean`. Candidate TTR 23.7 s. The earlier full battery on the same weights stands unchanged (house 36/37 stable; BFCL 88.3%; TEB 97). Receipts `rcpt-da35c0ef39a2` (candidate) and `rcpt-bb03b3239410` (baseline), run `run-42533d5f812b`. The bump is behavior-neutral; the new pin is adopted, and the retained `zz-…-a37cc46` plain-decode control stays in the lane.

**Mellum2.1 pin bump (2026-12-11).** The model repo revision moved `4159d684` → `42f68c5f` with only non-weight files changed (README.md), so this is a parity check, not a new arm. ABBA pair on one image digest (`sha256:ad140554…`; a1/b1/b2/a2, two legs per side, 10 samples per rung, d0 pp2048/tg128): the candidate measured C1 **113.0** / C2 **152.0** / C5 **207.1** / C10 **186.0** t/s against the baseline's 112.6 / 151.1 / 205.4 / 185.8 — every rung inside the 5 % tolerance band (worst 0.8 % at C5, candidate +0.1–0.8 % across the ladder) — and identical quality on the paired instrument (BFCL 2/2, contract 2/2, hard 2/2, needle 2/2, house 3/4 on both sides, the same `house_hard_reverse` miss), with both boots healthy and `oom_verdict: clean`. Candidate TTR 23.7 s. The earlier ten-slot window (110.5 / 154.3 / 208.3 / 186.0 t/s) and the MTP rejection stand unchanged, and `zz-mellum…-mtp` stays the owner-retained retest harness. The bump is behavior-neutral; the new pin is adopted.

**Ripple-65B Preview NVFP4 TP=1 pin bump (2026-12-11).** The model repo revision moved `99eea447` → `b4b4e36` with only non-weight files changed (`README.md`, `generation_config.json`, `inference/local/model.py`), so this is a parity check, not a new arm. ABBA pair on one image digest (`sha256:390a656b…`; a1/b1/b2/a2, two legs per side, 10 samples per rung, d0 pp2048/tg128): the candidate DFlash2 cell measured C1 **9.41** / C2 **16.83** / C5 **24.55** / C10 **35.38** t/s against the baseline's 9.56 / 16.28 / 24.11 / 34.56 — every rung inside the 5% tolerance band (worst 3.4% at C2, 1.5% below baseline at C1) — and identical quality at **12/12** on the paired instrument (contract 2/2, house 4/4, hard 2/2, needle 2/2, BFCL 2/2), with both boots healthy and `oom_verdict: clean`. Candidate TTR **578 s** at `gpu_memory_utilization: 0.75`; the earlier full battery on the same weights (house 36/37, GSM8K 94.0%, ARC 94.0%, BFCL 91.2% reduced shape, TEB 100) stands unchanged. The bump is behavior-neutral; the new pin is adopted and covers the plain NVFP4 TP=1 sibling as well. Receipts `rcpt-9409154e8e63` (candidate) and `rcpt-67fd764a5e09` (baseline), run `run-2195a560c1f3`.

**Ripple-65B Preview DFlash2 container pin bump (2026-12-12).** `vllm/vllm-openai:nightly` resolved to a newer digest (`sha256:390a656b…` → `sha256:61491ab1…`), so this is a parity check, not a new arm. ABBA pair on one Spark node (a1/b1/b2/a2, two legs per side, 10 samples per cell, d0 pp2048/tg128): decode parity inside the 5 % band at C1–C5 and **+18 % at C10** — 9.82 / 16.47 / 25.18 / **36.21** t/s against the baseline's 9.92 / 16.46 / 25.41 / **30.59** t/s; prefill 999 / 897 / 974 / 982 t/s; TTR **541 s**; `oom_verdict: clean` on both sides. Quality is identical and perfect on both sides — contract 2/2, BFCL 2/2, hard 2/2, house 4/4, needle 2/2 (2,048 and 8,192 depths), all axes 1.0. The recipe now pins the newer digest; receipt `rcpt-f3b51e44e59f` (pair baseline `rcpt-af10a05e620a`).

**Ripple-65B Preview DFlash2 container pin bump (2026-12-12, follow-up re-resolution).** `vllm/vllm-openai:nightly` re-resolved after the shipped `sha256:61491ab1…` pin (receipt `rcpt-f3b51e44e59f`) to `sha256:a1773c22…`, so this is a parity check, not a new arm. The ABBA pair (a1/b1/b2/a2, two legs per side, 10 samples per cell, d0 pp2048/tg128) compared the new digest against the prior stable `sha256:390a656b…` baseline on the same weights revision (`99eea447`; the later `b4b4e36` revision changed only non-weight files): C1 9.47 / C2 17.13 / C5 24.15 / C10 34.98 t/s versus 9.49 / 15.82 / 24.27 / 29.45 — parity at C1 and C5, faster at C2 (+8%) and C10 (+19%); prefill 1,014 / 873 / 960 / 972 t/s; TTR **465 s**; `oom_verdict: clean` on both sides. Quality is identical and perfect on both sides — contract 2/2, BFCL 2/2, hard 2/2, house 4/4, needle 2/2 (2,048 and 8,192 depths), all axes 1.0. Against the shipped `61491ab1` measurement (9.82 / 16.47 / 25.18 / 36.21) every rung stays inside 5% (worst 4.1% at C5), so the re-resolution is behavior-neutral and the newer digest was adopted on 2026-12-12, superseded on 2026-12-13 by the `201cdf35…` re-resolution above; receipt `rcpt-6a4d0a05c84f` (pair baseline `rcpt-fb321abfd67a`).

**Ripple-65B Preview NVFP4 TP=1 container pin bump (2026-12-13).** `vllm/vllm-openai:nightly` resolved to a newer digest (`sha256:390a656b…` → `sha256:ce30ed09…`) with the model revision unchanged at `b4b4e36…`, so this is a parity check, not a new arm. ABBA pair on one Spark node (a1/b1/b2/a2 all healthy, two legs per side, 10 samples per cell, d0 pp2048/tg128): every decode rung is inside the 5% band — 3.93 / 7.59 / 17.03 / 25.44 t/s against the baseline's 3.92 / 7.58 / 16.98 / 25.40 t/s (worst 0.3% at C5) — with prefill at 1,076 / 843 / 963 / 999 t/s against 1,088 / 860 / 970 / 1,007 t/s; TTR 416 s; `oom_verdict: clean` on both sides. Quality is identical and perfect on both sides — contract 2/2, BFCL 2/2, hard 2/2, house 4/4, needle 2/2 (2,048 and 8,192 depths), every axis 1.0. The bump is behavior-neutral; the recipe now pins the newer digest and keeps its 57.2 GB TP=1 / `max_model_len` 524,288 shape at `gpu_memory_utilization: 0.78`. Receipt `rcpt-97255abe4f4d` (pair baseline `rcpt-262cbe16f467`), run `run-386cec242521`.

**MiniCPM5-15B-A2.5B deep-context measurement (2026-12-13).** One boot on one node, `vllm/vllm-openai:nightly` pinned at digest `sha256:f86e0006…`, model revision `7fb38b9e…`, `oom_verdict: clean`, TTR 232 s. Ladder at d0 pp2048/tg128, 5 samples per cell: **38.23 / 56.04 / 82.30 / 110.50 t/s** decode at C1/C2/C5/C10 (still rising at C10) against ~5.9k t/s prefill at every rung. The needle ladder passes 32k, 131k, 262k and the deepest rung, which targets 524,288 tokens and was served 426,035 counted prompt tokens; contract, hard, house (4/4) and BFCL (2/2) are perfect, every axis 1.0. Receipt `rcpt-1ae224e1ffa5`; recipe `recipes/explore/minicpm5-15b-a2.5b-bf16-longctx-tools-vllm.yaml` (Apache-2.0, ungated).

**2026-12-11 digest re-pin (`sha256:a1b09d85…` → `sha256:72ff107b…`).** An ABBA pair (`a1 → b1 → b2 → a2`, all four legs healthy, `oom_verdict: clean`) compared container tag `kolibri1-0.4.0-68fa28b-cu135` at the old digest against the resolved newer digest. Throughput is flat within ±1% at every rung — C1 64.54 vs 64.63, C2 111.87 vs 111.63, C5 173.61 vs 175.15, C10 113.06 vs 112.50 t/s — and the five quick axes score identically (BFCL 1.0, contract 1.0, hard 1.0, house 0.75, needle 1.0); the house reverse cell truncates at 4,096 tokens on both legs, which the 0.7125 paired band tolerates. The c5/c10 cells sit well above the shipped 4-slot ladder (98.30/78.62), but the old-digest baseline leg reproduces the same lift (175.15/112.50), so it is a harness/ladder difference, not a digest effect; the shipped row keeps its 2026-10-18 five-run ladder. Single-boot TTR 49.6 s (the 2026-10-18 boot's 22.2 s is not a paired control). Receipts `rcpt-36343a4594d6` (candidate) and `rcpt-e0eeb52ae19a` (baseline).

**MiniCPM5-15B-A2.5B long-context/tools measurement (2026-12-14).** One boot on one node, `vllm/vllm-openai:nightly` pinned at digest `sha256:f86e0006…`, model revision `7fb38b9e…`, `oom_verdict: clean`, TTR 220 s. Ladder at d0 pp2048/tg128, 5 samples per cell: **37.82 / 55.96 / 82.14 / 109.60 t/s** decode at C1/C2/C5/C10 (still rising at C10) against ~5.9k t/s prefill at every rung. Contract, hard, house (4/4), needle (2/2 at 2,048/8,192; `max_model_len` 524,288) and BFCL (2/2) are perfect, every axis 1.0. The separate 2026-12-13 deep-context run (`rcpt-1ae224e1ffa5`) passed the 32k, 131k, 262k and 524k-target needle rungs. Receipt `rcpt-1074b4a64fe9`; recipe `recipes/explore/minicpm5-15b-a2.5b-bf16-longctx-tools-vllm.yaml` (Apache-2.0, ungated).

**MiniCPM5-15B-A2.5B GGUF quant update suppressed (2026-12-16).** The D:newer-quantisation finding for `Ninnix96/MiniCPM5-15B-A2.5B-GGUF` @ `629f6321c8b7a2bc6a01b1288233809232ebe3c1` is a false positive for the BF16 vLLM arm: the repo's sole artifact is `MiniCPM5-15B-A2.5B-Q4K-MXFP4-Q8.gguf` (8.41 GiB, mixed Q4_K/MXFP4/Q8_0 for mainline llama.cpp; card KL 0.03343, 91.52% top-token match), not a vLLM-loadable checkpoint. The pinned `vllm/vllm-openai:nightly` digest `sha256:f86e0006…` has no in-tree GGUF loader (GGUF support is the OOT `vllm-gguf-plugin`, absent from the image, and it does not dequantize MXFP4 tensors), so the BF16 `openbmb/MiniCPM5-15B-A2.5B` arm is unchanged; suppression recorded in `tools/recipe-updates-accepted.json` (`class: quant`). The separate llama.cpp sibling is `attic/explore/minicpm5-15b-a2.5b-q4k-mxfp4-q8-llamacpp.yaml`; it requires a new `littlecedar-llamacpp` image built at llama.cpp `e18d1b21505423004e48b85403e3c699407e97c1` (MiniCPM5 MoE support), because every existing digest predates it.

**MiniCPM5-15B-A2.5B VeloQ1-4.00bpw quant update suppressed (2026-12-17).** The D:newer-quantisation finding for `doth4580/MiniCPM5-15B-A2.5B-VeloQ1-4.00bpw` @ `ef87f3b47a6fa6835592ed25b2686494a433db9a` is a false positive for the BF16 vLLM arm: the repo is a 4.00 bpw custom Trellis/TFP5 v5 quant pack (9.04 GiB; `library_name: custom`, `quantization_config: {quant_method: asym_tfq5_chalice_v1, format: tfp5-v5}`, 27 per-layer `.tffp5` MoE files plus a `pw_v5_tables.bin`; Apache-2.0 and ungated) served by the custom `veloGB10`/`gb10_inference` engine with `--minicpm5-dense-dtype bf12`. It is neither BF16 nor loadable by the pinned `vllm/vllm-openai:nightly` digest `sha256:f86e0006…`, and replacing the BF16 quality-control arm with a lossy 4-bit pack would defeat that arm's purpose (the lane already has the NVFP4 and GGUF 4-bit siblings), so the BF16 `openbmb/MiniCPM5-15B-A2.5B` arm is unchanged; suppression recorded in `tools/recipe-updates-accepted.json` (`class: quant`).

**MiniCPM5-15B-A2.5B NVFP4-experts quant update suppressed (2026-12-17).** The D:newer-quantisation finding for `ThinkOff/MiniCPM5-15B-A2.5B-NVFP4-experts` @ `957bde59a6bcebacba1c597597d8c6dffd5dc9d1` is a false positive for the BF16 vLLM quality-control arm and the existing NVFP4 sibling: the repo is an experts-only partial conversion (layers 1-27 experts in ModelOpt NVFP4, all dense weights left in BF16, 10.5 GB) built for the TensorFold engine in LocalFrontier on phones, and its card explicitly states the files have not been tried in Transformers, vLLM or SGLang. It cannot load or replace the BF16 `openbmb/MiniCPM5-15B-A2.5B` arm (`recipes/explore/minicpm5-15b-a2.5b-bf16-longctx-tools-vllm.yaml`, revision `7fb38b9e…`, unchanged), and the lane already ships a compressed-tensors NVFP4 sibling at `recipes/explore/minicpm5-15b-a2.5b-nvfp4-longctx-tools-vllm.yaml` (`Xylolabs/MiniCPM5-15B-A2.5B-NVFP4`). Suppression recorded in `tools/recipe-updates-accepted.json` (`class: quant`).

## Declined updates

### Update finding `f7504aafa98e` — `jongstra/Spark-X2.6-4B-Sharp-oQ8-fp16` (declined 2026-12-22)

The `D:newer-quantisation` finding is a **false positive** and its proposal is not adopted.
`jongstra/Spark-X2.6-4B-Sharp-oQ8-fp16` is an Apple MLX 8-bit (oQ8) conversion of the base model
(HF API: `library_name=mlx`, `quantization_config` bits 8, ~4.37 GB, tags include `mlx`, `omlx`,
`apple-silicon`; observed HF sha `ffe2cd251e1e42fa323e3e41cf1c4ebcb3701e3a`, Apache-2.0), which the
lane's CUDA/SGLang runtime cannot load. The pinned
`recipes/explore/spark-x2.6-4b-bf16-sglang.yaml` arm is also the lane's deliberate bf16 accuracy
control, so `XHToken/Spark-X2.6-4B` at `e37ab0fa41e1215bb676f4558168ba73ec6feb4c` is unchanged.
An archival tombstone at
[`attic/explore/zz-declined-jongstra-spark-x2.6-4b-sharp-oq8-fp16.yaml`](../../attic/explore/zz-declined-jongstra-spark-x2.6-4b-sharp-oq8-fp16.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `03395385193e` — `ElectricGoal/flung-8b-engine` (declined 2026-12-16)

The `D:newer-quantisation` finding proposes swapping the FLUNG 8B arm for
`ElectricGoal/flung-8b-engine`. It is **not adopted**: the repo carries only custom FLUNGENG engine
binaries (`flung8b_gptq.eng`, `flung8b_w8.eng`), `gptq/*.safetensors` shards and tokenizer files,
with no `config.json`, `modeling_flung.py` or `FlungModel` auto_map, so the transformers reference
launcher cannot load it and it is not a newer quantization of the pinned arm. The base license
matches CC-BY-NC-4.0. `recipes/explore/flung-8b-bf16-language-flow-transformers.yaml` is unchanged.
An archival tombstone at
[`attic/explore/zz-declined-flung-8b-engine.yaml`](../../attic/explore/zz-declined-flung-8b-engine.yaml)
records the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

### Update finding `7382561d01e8` — `goodmai/Spark-X2.6-4B-MLX-MACaQ-Hadamard-4.25bpw` (declined 2026-12-22)

The `D:newer-quantisation` finding proposes swapping the Spark-X2.6 bf16 control arm for
`goodmai/Spark-X2.6-4B-MLX-MACaQ-Hadamard-4.25bpw`. It is **not adopted**: the repo is an Apple
Silicon MLX build (`library_name: mlx-lm`, tags `mlx`/`mxfp4`/`apple-silicon`, shipped
`macaq_model.py` with online Hadamard rotation, Basalt/MLX serving only), so it has no loadable
path in this lane's CUDA/sm_121 `lmsysorg/sglang:v1.0.0-cu130@sha256:02dea624d027bf1ecd8bbab4638b7c8481f8bb90a882c5b187e609c6b7110c97`
runtime. `recipes/explore/spark-x2.6-4b-bf16-sglang.yaml` (model `XHToken/Spark-X2.6-4B` @
`e37ab0fa41e1215bb676f4558168ba73ec6feb4c`) is the deliberately bf16 measured control for the
FP8/INT8 tier A/B, so swapping in a lossy 4.25bpw third-party pack would invalidate the control
and its 2026-10-22 receipt; the live recipe is unchanged. The finding also carries no resolved
40-character `model_revision`, so none is pinned. The base model's Apache-2.0 license is recorded
and is not a blocker. An archival tombstone at
[`attic/explore/zz-declined-goodmai-spark-x2.6-4b-mlx-macaq-hadamard-4.25bpw.yaml`](../../attic/explore/zz-declined-goodmai-spark-x2.6-4b-mlx-macaq-hadamard-4.25bpw.yaml)
records the declined repo so the update census skips it; it is archival-only, not a runnable arm
and must not be booted.
