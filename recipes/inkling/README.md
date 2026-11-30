# Inkling lane — `recipes/inkling/`

Serving recipes for **Inkling 2 Mini** from Thinking Machines Lab on NVIDIA DGX Spark (GB10,
SM121, 128 GB unified LPDDR5X per node). This directory is the `inkling` lane; it ships **two**
single-node recipes, one per engine route, and both were **boot-verified on 2026-11-29**.

| Recipe                                          | Runtime  | Nodes (TP) | C1 t/s |             Size | Mem | Flags | Model                                                   |
|:------------------------------------------------|:---------|:-----------|-------:|-----------------:|----:|:------|:--------------------------------------------------------|
| `inkling-2-mini-nvfp4-dspark-sglang.yaml`       | SGLang   | 1 (TP=1)   |     94 | 19.5GB + 0.6GB draft | 45% | ✨     | [Model][thinkingmachines/Inkling-2-Mini]                |
| `inkling-2-mini-q4km-llamacpp.yaml`             | llama.cpp| 1          |     43 |           16.61GB |   — | —     | [Model][unsloth/Inkling-2-Mini-GGUF]                    |

`C1 t/s` is single-stream decode. The SGLang cell is **measured** — median of seven flushed-cache
samples on a quiet `.30` (§SGLang); the llama.cpp cell is still a contended single sample (§Caveats).
A dash is an **unmeasured** cell, not a zero.
Flags are defined in [Recipe Flags](../../README.md#recipe-flags); the llama.cpp row carries none
because no capability claim has been measured, and the SGLang row carries only ✨ for official
weights. Both recipes are `sparkrun recipe validate`-clean.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## The model

Inkling 2 Mini is a **looped sparse MoE**: **26.4B total / 3.4B active**, 24 layers, 128 routed
experts top-8, and the core layers **6–17 run three times** per token — 48 layer visits — through a
**rank-64 cross-pass gate**. Apache-2.0 and ungated. The checkpoint is trained at a 1M-token context;
both arms serve **131,072** of it (§Context). Vocab is 201,024 on a tiktoken tokenizer.

The official release is the only tier: **one 19,526,019,168 B mixed-quantisation safetensors**
(routed experts NVFP4 in layers 0–19, MXFP8 in layers 20–23) plus a bundled **635,801,416 B DSpark
MTP draft head** (`mtp.safetensors`). There is no bf16 release. The model is multimodal — a
`mmproj-F16.gguf` projector (0.639 GB) exists — but no arm here wires vision (§Not yet measured).

## Routes

### SGLang — `inkling-2-mini-nvfp4-dspark-sglang.yaml`

| | |
|---|---|
| engine | `lmsysorg/sglang:inkling-2-mini@sha256:bc811ac7ac68c6fca116a49750baca817b8613a30abface8a347682b55d132e3` — the vendor's prebuilt **day-0** image; Inkling support is on SGLang `main` only (sgl-project/sglang#51926) and no release carries it |
| model | `thinkingmachines/Inkling-2-Mini` at `model_revision: c9d02830…`; `served_model_name` is the literal repo id |
| shape | TP1 / EP1, `--attention-backend fa4`, `--page-size 128`, `--dtype bfloat16`, `--mem-fraction-static 0.45` |
| draft | bundled DSpark MTP head, `--speculative-algorithm DSPARK --speculative-num-draft-tokens 8` |
| context | `max_model_len: 131072` |
| boot | **`.35`, 2026-11-29**: **TTR 516 s** launch→`/v1/models` (first start, JIT kernel work included; `MAX_JOBS=4`); **`.30`, 2026-11-29**: TTR 383 s on a warm image and runtime cache; both answered a keyless chat completion |
| draft evidence | engaged: **accept length 2.08 over 225 verifies** at 8 draft tokens |
| KV grant | **464,256 full-attention + 46,336 SWA tokens** at mem-fraction 0.45 on `.30`; the earlier `.35` boot reported 1,021,184 + 102,016, and the pool is sized from memory free at startup |

**Context is a memory budget, not a trained-window limit.** With 48 layer visits per token, 8 KV heads
x 128 `head_dim` in bf16, one token costs ~192 KiB, so the full 1M window would need ~192 GB of KV.
The granted pool already covers 131,072 with headroom, so raising `max_model_len` is a knob, not a
re-size — but any value above 131,072 is unmeasured here.

**The loop knobs are refused by this checkpoint.** `--inkling2-loop-num-passes` /
`--inkling2-loop-share-cache` are not usable: the checkpoint's `loop_config` is fixed
(`is_varloop=false`), so the three passes are not tunable on this release.

**Serving notes.** `--reasoning-parser inkling` splits the thinking block into `reasoning_content`;
`--tool-call-parser inkling2` is wired but has not been exercised by a battery. The four
`SGLANG_OPT_*` env knobs are the vendor's DGX Spark DSpark set, not house tuning.

### Measured rates — `.30`, 2026-11-29

One boot on a **quiet** node (no other container; `nvidia-smi` showed only this engine), driven
through `/generate` with `temperature 0`, `ignore_eos`, 256-token outputs, a fixed **1,006-token**
prompt, and a `/flush_cache` before **every** sample. `cached_tokens` was **0 on every ladder and
prefill sample**, so none of these is a warm-prefix hit. Cells are medians of seven runs.

| | C1 | C2 | C5 | C10 | C16 |
|:--|--:|--:|--:|--:|--:|
| per-stream decode t/s (median) | 93.6 | 73.8 | 56.0 | 46.7 | 32.9 |
| aggregate decode t/s (median) | 93.9 | 139 | 224 | 317 | 249 |
| aggregate range over the seven runs | 40–106 | 104–151 | 128–241 | 203–332 | 228–358 |
| DSPARK accept length, of 8 drafts (median) | 6.2 | 6.6 | 6.7 | 6.7 | 6.6 |

**The spread is DSPARK acceptance, not node contention.** Even at temperature 0 the streams diverge
after the first token; a stream whose drafts are accepted **2.5/8** decodes at ~40 t/s where **6.9/8**
decodes at ~104 t/s. C16 is bimodal for the same reason — one low-acceptance stream stretches the
wave, so the run aggregates split ~355 vs ~245. The earlier contended C1 sample read 40; that sits at
the tail of this distribution, not at its rate.

**Prefill** (median of three, `max_new_tokens: 8`, `/flush_cache` before each; engine
`meta_info.prefill_latency`, cached 0):

| prompt | engine prefill latency | rate |
|:--|--:|--:|
| 1,006 tokens | 0.369 s | **2,730 tok/s** |
| 7,974 tokens | 2.217 s | **3,597 tok/s** |

The engine log's per-batch `input throughput (token/s)` line read **1,411–1,440** at 1k and
**3,097–3,269** at 8k for these samples. It is a scheduler-iteration rate covering inter-request gaps
as well (the first cold 1k line read 73), so it is not the forward-pass rate; the table uses
`prefill_latency`.

**Same-shape comparison.** Asunaro measured **2,363 tok/s at 1k**, **1,649 at 8k** and **40.7 decode**
on its harness; this boot reads 2,730 at 1k and a 94 C1 decode median. The earlier `.35` SGLang
measurement (**2,590 at 1.1k**, **3,402 at 5.3k**) agrees with this boot's 1k cell within ~5%; this
boot's 8k cell is longer than that 5.3k cell, so part of its higher 3,597 is prompt length. Harness
differences beyond the request shape are not controlled for.

**Memory floor.** `MemAvailable` was **94.8%** (~115 GiB of 121.7 GiB) before the serve and **46.7%**
(~57 GiB) once ready, and the ladder samples held it at 57.0 GiB. Engine log: 20.34 GB weights +
1.13 GB draft; `max_total_num_tokens=464,256`, `available_gpu_mem=57.46 GB`. Achieved SM clock during
the cells was **2,405–2,515 MHz** of a 3,003 MHz maximum; temperature 55–61 °C.

### llama.cpp — `inkling-2-mini-q4km-llamacpp.yaml`

| | |
|---|---|
| engine | `ghcr.io/littlecedar/dgx-spark-llama-cpp:upstream-b80ec40@sha256:629de834a1f6a9608a889a06ac2df0f1a80412561ff222bd6a5e9d9900854212` — rebuilt **2026-11-29** through `.github/workflows/llamacpp-engine.yml` on GitHub's arm64 runner; tag and digest are the same manifest |
| model | `unsloth/Inkling-2-Mini-GGUF:UD-Q4_K_M` at `model_revision: 8078d149…`, 16.61 GB; GGUF header reads `general.architecture = inkling2_loop` |
| shape | `llama-server`, `--ctx-size 131072`, `--parallel 4`, all layers on GPU, `--jinja`, `--load-mode none` |
| draft | none — llama.cpp decodes the target directly |
| boot | **`.30`, 2026-11-29**: **TTR 35 s** to `/v1/models` |
| rate | one sample **≈43 tok/s**, contended (§Caveats) |

**The route depends on an architecture commit, not just an image tag.** `inkling2_loop` is recent
llama.cpp: the pinned build is upstream commit `b80ec40d09` (master head at dispatch), **234 commits
past PR ggml-org/llama.cpp#32704** — the `inkling2_loop` change that re-shares the loop slots after the
scale pass (merged 2026-11-21) — and its `b12611` floor, so per-expert NVFP4 scales apply on every
pass through the loops. **Every earlier registry llama.cpp build predates the architecture** and
would die in model load; do not re-point this arm at the resident pin without checking the
architecture exists in it.

**Serving notes.** The GGUF embeds its chat template (6,868 B) and is served with `--jinja`. Thinking
is on by default with effort 0.9 set in-template; `--reasoning-format deepseek` splits the template's
`<|content_thinking|>` block into `reasoning_content`. Sampling follows the card: `temperature 1.0`,
`top_p 1.0`, `top_k 0`. The card warns of long reasoning loops, so output and turn limits belong at
the client (see the budget caveat below).

## Caveats

**Thinking tokens can consume a short `max_tokens` entirely.** Both arms default thinking on. A
request whose `max_tokens` is small can return **200 with empty or partial `content` and the whole
budget spent in `reasoning_content`**. That is a **client budget behaviour, not a serve defect**:
raise `max_tokens`, or read the reasoning channel, rather than blaming the arm.

**The llama.cpp rate remains a contended floor.** The 2026-11-29 llama.cpp sample ran while the
operator's shared pool refresh was writing; its **≈43 tok/s at C1** is a floor, not a rate, and not an
A/B against the SGLang ladder (separate route, separate window). The SGLang arm was re-measured on a
quiet `.30` (§SGLang) and its cells are rates; even so, the two routes are not a same-harness
comparison.

**Third-party numbers stay third-party.** Single-GB10 SGLang figures of **≈66.5 tok/s** (knapcio) and
**≈59.3 tok/s** (MiaAI TensorFold) are quoted as third-party calibration, not reproduced here. The
measured C1 median of 94 sits above both; that comparison crosses harnesses, prompts and sampling, so
it is context, not a claim of superiority.

**Context is capped, not exercised.** Both arms configure 131,072 of the 1M trained window. Nothing has
been measured near that boundary on either route, and the SGLang KV grant is the only evidence that a
longer window would fit.

## Not yet measured

- **Uncontended llama.cpp rates** — the SGLang arm now has a flushed C1–C16 ladder; llama.cpp still has
  no C1 cell outside a pool write and no C2–C10 ladder.
- **Long context** — 131,072 is configured, not tested; no needle/haystack, no long-prefill probe.
- **Tool-call battery** — parsers are wired (`inkling2` / `inkling` on SGLang, `--jinja` on
  llama.cpp), but no BFCL, tool-eval-bench or house battery has run.
- **Quality** — no house battery, gsm8k or arc pass.
- **Vision** — the projector exists (0.639 GB `mmproj-F16.gguf`) but neither arm wires it; no image
  request has been served, and the SGLang `--enable-multimodal` flag alone is not evidence.
- **Concurrency** — llama.cpp `parallel: 4` and the SGLang admission cap are configured, not
  measured.

[thinkingmachines/Inkling-2-Mini]: https://huggingface.co/thinkingmachines/Inkling-2-Mini
[unsloth/Inkling-2-Mini-GGUF]: https://huggingface.co/unsloth/Inkling-2-Mini-GGUF
