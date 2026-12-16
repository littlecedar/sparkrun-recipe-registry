# Inkling lane — `recipes/inkling/`

Serving recipes for **Inkling** from Thinking Machines Lab on NVIDIA DGX Spark (GB10, SM121,
128 GB unified LPDDR5X per node). The lane holds the whole family: **Inkling 2 Mini** (26.4B
total / 3.4B active) on three engines, its **pi RL adapter**, and **Inkling 2 Small** (594B), which
needs four ranks. The checkpoint survey behind the recent arms — shape, bytes, license, engine
support and node fit — is [`mad-science/MODEL-CENSUS-20261201.md`](../../mad-science/MODEL-CENSUS-20261201.md);
the lane's own measurements are below.

## Arms

| Recipe                                                  | Runtime  | Nodes (TP) | State                                    | Size                     | Flags | Model                                                    |
|:--------------------------------------------------------|:---------|:-----------|:-----------------------------------------|-------------------------:|:------|:---------------------------------------------------------|
| `inkling-2-mini-nvfp4-dspark-sglang.yaml`               | SGLang   | 1 (TP=1)   | boot-verified + measured 2026-11-29      | 19.5GB + 0.6GB draft     | ✨     | [Model][thinkingmachines/Inkling-2-Mini]                 |
| `inkling-2-mini-q4km-llamacpp.yaml`                     | llama.cpp| 1          | boot-verified 2026-11-29, contended rate | 16.61GB                  | —     | [Model][unsloth/Inkling-2-Mini-GGUF]                     |
| `inkling-2-mini-nvfp4-dflash2-vllm.yaml`                | vLLM     | 1          | authored, A/B pending                    | 19.5GB + 0.99GB draft    | 🧠    | [Model][thinkingmachines/Inkling-2-Mini]                 |
| `inkling-2-mini-nvfp4-dflash2-sglang.yaml`              | SGLang   | 1 (TP=1)   | boot-verified + measured 2026-12-12      | 19.5GB + 0.99GB draft    | 🚀🧠  | [Model][thinkingmachines/Inkling-2-Mini]                 |
| `inkling-2-mini-pi-adapted-lora.yaml`                   | llama.cpp| 1          | booted 2026-12-01, quality unmeasured    | 27.82GB (merged Q8_0)    | 🧠    | [Adapter][harness-hub/Inkling-2-Mini-pi-adapted]         |
| `inkling-2-mini-rightnow-dflash2-vllm.yaml`             | vLLM     | 1          | booted 2026-12-02, C1 99.3 t/s           | 19.5GB + 1.9GB prepared  | 🧠    | [Engine][RightNowAI/RightNow-Mini]                       |
| `zz-inkling-2-small-nvfp4-thinking-tools-tp4-vllm.yaml` | vLLM     | 4 (TP=4)   | authored 2026-11-20, not booted          | 366.47GB (363.30 served) | 🧠    | [Model][thinkingmachines/Inkling-2-Small]                |

`zz-` keeps its explore-lane meaning here: a trial probe whose route is authored from source and
card evidence but has no boot receipt. Flags are defined in [Recipe Flags](../../README.md#recipe-flags);
🧠 marks a thinking channel on every unmeasured arm, not a capability battery that passed.

The **IncoAI DFlash2 A/B pair** is the same drafter *as published*: one vLLM arm, one SGLang arm
(the SGLang one applies the drafter repo's own `sglang_inkling_dflash2.py` at `pre_exec`), both on
the lane's `c9d02830` pin at 7 and 8 draft tokens. The SGLang leg is boot-verified and measured
2026-12-12 — its C1–C10 cells are in the DFlash2 measurement below, with no regression against the
previous `bc811ac7` digest; only the vLLM sibling is still authored and unmeasured. The RightNow
arm below is the third leg — the *prepared* drafter, which RightNow measures at +79.3 t/s over the
unprepared cell (729.6 vs 650.3). That arm booted on `.34` 2026-12-02 at C1 99.3 t/s.

**Instrumented numbers are not comparable with uninstrumented ones:** a metrics-enabled boot may be
compared only with another instrumented boot of the identical recipe, never with a pre-2026-11-08
baseline — see [benchmarking/README.md §Instrumentation and comparability](../benchmarking/README.md#instrumentation-and-comparability).

## The model

Inkling 2 Mini is a **looped sparse MoE**: **26.4B total / 3.4B active**, 24 layers, 128 routed
experts top-8, and the core layers **6–17 run three times** per token — 48 layer visits — through a
**rank-64 cross-pass gate**. Apache-2.0 and ungated. The checkpoint is trained at a 1M-token context;
every Mini arm serves **131,072** of it (§Context). Vocab is 201,024 on a tiktoken tokenizer.

The official release is the only tier: **one 19,526,019,168 B mixed-quantisation safetensors**
(routed experts NVFP4 in layers 0–19, MXFP8 in layers 20–23) plus a bundled **635,801,416 B DSpark
MTP draft head** (`mtp.safetensors`). There is no bf16 release. The model is multimodal — a
`mmproj-F16.gguf` projector (0.639 GB) exists — but no arm here wires vision (§Not yet measured).

Inkling 2 Small is the same family at 594.05B text+vision plus a 1.71B MTP head, 48 layers at hidden
4608, 384 routed experts top-8, 1M positions; its vendor ModelOpt mix is 366.47 GiB of files. It is
the only arm here that does not fit one node.

## Revision pins

| Repo | Pin | Why |
|---|---|---|
| `thinkingmachines/Inkling-2-Mini` | `c9d02830` | every boot receipt, the RightNow arm included; the shared pool carries it |
| `thinkingmachines/Inkling-2-Mini` | `fcd43a42` | current head (moved 2026-11-30 22:50 UTC) and RightNow's own pin; differs from `c9d02830` only in `README.md` — all 14 other blobs, weights and tokenizer included, share LFS oids |
| `unsloth/Inkling-2-Mini-GGUF` | `8078d149` | `UD-Q4_K_M`, 16.61 GB |
| `harness-hub/Inkling-2-Mini-pi-adapted-GGUF` | `610e917b` | merged Q8_0, 27.82 GB |
| `harness-hub/Inkling-2-Mini-pi-adapted` | — | adapter repo 116,065,714 B; the arm does not load it (see below) |
| `incoai/Inkling-2-Mini-DFlash2` | `4f9088ea` | the DFlash2 drafter; RightNow's config pin |
| `RedHatAI/Inkling-2-Mini-speculator.dflash2` | `c7850bd1` | `DFlash2DraftModel` speculator package, 385.8M BF16 params (771,644,320 B); no arm loads it yet |
| `thinkingmachines/Inkling-2-Small` | `4d564489` | the 24-shard body the TP4 fit math is built on |

The base drift is real: the lane's two boot-verified Mini arms are **not** on the current head. Do
not re-point them without a re-boot — and note the adapter card names no base revision, which is
why the PI arm serves the adapter repo's merged GGUF instead of binding a PEFT adapter to a pin.

**The speculator package is a second DFlash2 draft, not a copy of the `incoai` one.**
`RedHatAI/Inkling-2-Mini-speculator.dflash2@c7850bd1` declares
`architectures: ["DFlash2DraftModel"]` with `auto_map` `config.DFlash2SpeculatorConfig`
custom code, and its single BF16 safetensors shard is 771,644,320 B of 385.8M-parameter
draft weights — against the 989,975,616 B, block-8 draft the shipped arms prepare from
`incoai`. No recipe references it yet, so the vocab clamp recorded below still describes
the `incoai` drafter and the speculator arm owns its own first boot (including the
201,024-vs-200,058 clamp check). Any new arm resolves it, like the rest of the lane, from
the shared pool (`models--RedHatAI--Inkling-2-Mini-speculator.dflash2` under
`/mnt/beegfs/huggingface/hub`) at `c7850bd1d133a5cf04af153df9c631ced4a838ee`. License
evidence comes from the files themselves: `licenses/Speculators-Apache-2.0.txt` carries the
verbatim Apache-2.0 body and the speculator repo's `README.md` states no license, so record
the finding as evidence only — do not tag the drafter metadata `apache-2.0`.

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

#### Measured rates — `.30`, 2026-11-29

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
| engine | `ghcr.io/littlecedar/dgx-spark-llama-cpp:upstream-b80ec40@sha256:54a20333414647e0adc8b70020c675c13941f26e2b930e43713f98ab923dc310` — rebuilt **2026-12-08** on CUDA 13.5.0 through `.github/workflows/llamacpp-engine.yml` on GitHub's arm64 runner (the boot and rate rows below are the 2026-11-29 CUDA 13.0.1 build); tag and digest are the same manifest |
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

### PI adapter — `inkling-2-mini-pi-adapted-lora.yaml`

`harness-hub/Inkling-2-Mini-pi-adapted` is a **PEFT LoRA** on Inkling-2-Mini: `adapter_model.safetensors`
53,507,400 B plus an identical `vllm/` copy, repo 116,065,714 B, Apache-2.0. The card reports +14.6
points pass@3 on Terminal-Bench 2.1 at a 1 h budget; nothing in this lane has reproduced that.

**What the arm serves, and why.** The adapter repo publishes no base revision, and the lane's arms are
pinned to `c9d02830` while the head is `fcd43a42` — a PEFT adapter bound to either would be a guess.
So the arm serves the repo's **merged Q8_0 GGUF** (27,820,099,264 B, `harness-hub/Inkling-2-Mini-pi-adapted-GGUF:Q8_0`):
the merge baked in whatever base the adapter was trained on, and there is no `--lora` flag or PEFT
load to get wrong. The other route — vLLM `--enable-lora` against a staged base — is open (vLLM's
`inkling2` package carries a LoRA path, and the base's `Inkling2LoopForConditionalGeneration` is on the
supported roster) but has no recipe here yet.

**State.** Booted **2026-12-01 on `.34`** in the `sparkrun-t1-20261201` window: the merged GGUF and the
adapter repo were staged on the pool and the serve answered a chat turn from the cached `-hf`
(receipt `~/benchmarks/model-arms-20261201/inkling-2-mini-pi-adapted-lora-boot2/`). llama.cpp logs
`get_repo_commit: HTTPS is not supported` on `-hf` and still resolves from the cache; the first
attempt on `.31` failed on an unstaged GGUF, which is the same message.

**Measured 2026-12-02 on `.33`** (idle-fill window, one graduation of the 2026-12-01 boot): the
concurrency ladder at 131,072 ctx gives **pp2048 832.1 · 762.2 · 631.2 · 545.6 t/s** and
**tg128 32.1 · 40.6 · 45.3 · 34.4 t/s** at c1/2/5/10, and the standard 15-scenario tool-eval-bench
(temperature 0, 8 turns) scored **30/30, 100%, five stars** — every category A–E clean, median turn
3.87 s. Ten slots are served, not just admitted: tg peaks at c5 and the c10 cell still holds 34.4.
Receipt `~/benchmarks/idle-fill-20261202/inkling-2-mini-pi-adapted-lora/`; the arm's own `parallel: 10`
lands the ladder's c10 cell. The adapter-vs-base **delta** is still open — the base arm has no suite
number to subtract from — and the card's Terminal-Bench claim is untested.

### RightNow engine — `inkling-2-mini-rightnow-dflash2-vllm.yaml`

`RightNowAI/RightNow-Mini` is a **config wrapper, not an adapter and not a checkpoint** — a
config/chat-template wrapper over `thinkingmachines/Inkling-2-Mini@fcd43a42` whose weights are the
base's, unchanged and absent from the repo. It contributes engine arguments (the `inkling` reasoning
and tool parsers, dflash speculative decode), the base template's `reasoning_effort` kwarg (0.3) in
its deep-mode server, and the drafter preparation — there is nothing to load and no `--enable-lora`.
The arm is that wrapper over base `c9d02830` (blob-identical to `fcd43a42`: all 14 non-README blobs
share LFS oids), vLLM `nightly-94e09ea8` (arm64 child of the pinned manifest list),
`incoai/Inkling-2-Mini-DFlash2@4f9088ea` prepared by `engine/build_drafter.py`, and
`--speculative-config '{"method":"dflash","num_speculative_tokens":7,"draft_sample_method":"probabilistic"}'`.

**The preparation is the speed.** The published drafter proposes few accepted tokens on a stock vLLM;
the vendored script writes the base's normalized embedding table into the drafter, points the engine at
the drafter's own layer list and switches off the logit cap the drafter was trained with after
correction. RightNow measures **729.6 t/s** one stream prepared, **650.3** unprepared, **257.7** with no
drafting, same GPU and client. The lane-local mod
[`mods/rightnow-drafter-prep`](mods/rightnow-drafter-prep/README.md) builds the prepared copy into
`/cache/runtime` at `pre_exec` and fails the launch if either snapshot is missing.

**Deep mode is not a serve flag.** The 92/100 SWE-bench Verified number is 32 client attempts with an
agreement vote (`deep/select.py`), at temperature 0.8; the server side is the same arm. One attempt
scores 75, the same as the base.

**Text changes under drafting.** RightNow measured 6 of 200 fixed prompts token-identical with the
drafter against no drafting (their own draft-head recipe gives the same 6); start with `DRAFT=0`-style
no-drafting only by removing the speculative config, which drops the arm to the stock line's rate.

**State.** Booted **2026-12-02 on `.34`** (receipt `~/benchmarks/dual-adapter-20261202/`): vLLM
`nightly-94e09ea8`, base `c9d02830` (weight blobs identical to RightNow's `fcd43a42`, which the pool
does not carry), drafter prepared from `4f9088ea`, `--max-model-len 131072`. The boot used
`--gpu-memory-utilization 0.65` for headroom on a shared unified node, and that is now the recipe's
default: 53.77 GiB of KV, 746,717 tokens, 5.70× at 131,072. TTR **8m03s** on a first boot in
this image. Single-stream decode **99.3 t/s** (three samples, 256 tokens, `ignore_eos`, temperature
0), drafter accept length **3.43 of 7** over the run (2,915 accepted of 5,943 drafted). No ladder,
no prefill cell.

**Drafter vocab clamp for the 0.35.0rc1.dev597+ nightly.** The card's
`vllm/vllm-openai:nightly@sha256:2b0f027f…` asserts `draft_vocab_size <= vocab_size` in its
probabilistic dflash path. This base declares `text_config.vocab_size` 201024 but
`unpadded_vocab_size` 200058, and the prepared drafter was 201024 rows wide, so both legs died in
EngineCore warmup on that digest (the previous nightly, `3f80650e…`, booted this recipe). The mod
now clamps the prepared drafter's vocab-shaped tensors and `config.json` to 200058 and stamps
`.complete` with `prep_version: 2` and `target_vocab: 200058`, so a node holding a pre-clamp
directory rebuilds it on the next launch instead of serving the stale 201024-wide drafter.

**It composes with the PI LoRA — and the two numbers are different mechanisms.** The same boot also
registered `harness-hub/Inkling-2-Mini-pi-adapted@4e775038/vllm` as a LoRA (`--enable-lora
--max-lora-rank 32 --lora-modules inkling-pi=…`): `/v1/models` listed `rightnow-mini` and its child
`inkling-pi`, both answered, and the drafter drafted for the LoRA variant too (2.51 accepted of 7 on
one 256-token request). The 99.3 vs 90.5 t/s C1 pair is therefore **config wrapper + DFlash2 vs PI
LoRA**, not two adapters: RightNow contributes no weights, the PI LoRA writes the attention
projections, and the drafter is a separate 1.9 GB model, so the mechanisms never touch the same
tensors. The LoRA cost ~9% at C1 in that boot (three samples each).

### Inkling 2 Small — `zz-inkling-2-small-nvfp4-thinking-tools-tp4-vllm.yaml`

**Authored 2026-11-20, never booted.** 594.05B text+vision body plus a 1.71B MTP head (595.76B
logical), 48 layers at hidden 4608, 48 Q / 8 KV heads, 40 sliding-window-1024 layers with 8 global,
MoE 384 routed / 8 active at intermediate 2304, 201,024 vocab, 1,048,576 positions, a 0.33B vision
tower. The vendor's own ModelOpt mix is read from `hf_quant_config.json`, not a card: routed experts
only, 40 of 48 layers NVFP4 (uint8-packed, FP8 scales per 16) and layers 40–47 MXFP8, everything else
BF16 — 83 % of the expert body is 4-bit-class, and **366.47 GiB of files** carry a 594B model.

**Fit — four nodes with 18.70 GiB headroom.** 390.09 GB = **363.30 GiB** excluding the MTP shard, so
**90.82 GiB of weights per rank** against a 109.52 GiB budget (0.90 × 121.69 GiB). After a 4 GiB
activation/graph reserve, **~14.7 GiB is KV**: 8 KiB/token per rank over the 8 global layers plus
40 MiB per sequence of sliding-window cache, so 65,536 × 4 is 2.16 GiB window-aware and 12.0 GiB if
every layer takes the full context — both inside. 131,072 is the next rung; the card's 1M is not
reachable. TP=2 is 181.65 GiB/rank and TP=1 is 363.30 GiB, so 4 is the only shape.

**Engine — vLLM main only, and the nightly is not in the fleet.** No release tag carries
`Inkling2ForConditionalGeneration` (v0.32.0/v0.33.0/v0.34.0 have zero registry entries; it landed in
main 2026-11-18), so the arm pins `vllm/vllm-openai:nightly@sha256:c17e9d88…` (arm64 child
`sha256:2d900bd3…`) and **no node holds that digest** — the first boot includes the pull. GB10 is
`sm_121` and the Blackwell path gates on capability family 100, so a Spark runs the Hopper/Triton half
(`attention_sm90.py` plus the Humming expert GEMMs), not `tml_fa4`/tcgen05; that path is unproven on
`sm_121` and is the single largest boot risk. The MTP shard is staged but not loaded.

**State.** A TP4 window was declared 2026-11-23 and the boot was **skipped**: the 24-shard body was
absent from the shared pool (`/mnt/beegfs/huggingface/hub` has no
`models--thinkingmachines--Inkling-2-Small`), and the cluster profile skips fetching 363 GiB. The
arm needs the body staged before it can be attempted; a quartet means `.31`–`.34`, which carry the
production ds4 serve, so it also waits for a window with the ring free. License is Apache-2.0 with no
usage-policy file. The only two-node route is a third-party EXL3 pack,
`kortexa-ai/Inkling-2-Small-EXL3-2.59bpw` (208.47 GB / 194.2 GiB, two-rank split; the author's 2-Spark
trial peaks 92.2/98.2 GiB at 8k), and it needs an unproven custom runtime — not vLLM or SGLang,
text-only, 8k validated — so it is not a fallback today.

## Declined updates

### Update finding `6f54f81cd9eb` — `SourceHat-Labs/Inkling-2-Mini-EXL3-3.03bpw-abliterated` (declined 2026-12-16)

The `D:newer-quantisation` finding proposes swapping this lane's NVFP4+MXFP8 target on
`inkling-2-mini-nvfp4-dflash2-sglang.yaml` for the third-party EXL3 pack
`SourceHat-Labs/Inkling-2-Mini-EXL3-3.03bpw-abliterated`. It is **not adopted**:

| item | evidence |
|---|---|
| runtime | the Hugging Face card calls the pack a weight-only checkpoint and requires an Inkling-aware runtime for the fixed three-pass decoder, EXL3 experts, vision, and native DSpark; the runtime is not included, and stock Transformers and ExLlamaV3 cannot load it directly. No CUDA/SGLang Inkling EXL3 path exists in this tree: the only in-tree EXL3 engine is the GLM-specific TensorFold image, and the Small route above already notes that third-party EXL3 Inkling packs need an unproven custom runtime, not vLLM or SGLang (compare the Ornith ExLlamaV3 rejection: no CUDA/SGLang path on this stack). |
| base revision | it is an abliterated derivative of base revision `ed40e7da…`, not the lane's boot-verified pin `thinkingmachines/Inkling-2-Mini@c9d028302cd0f035fdf8e7e91f089a4ce94d2195`, so it would break the `incoai/Inkling-2-Mini-DFlash2` drafter pairing and the 2026-12-12 boot and measurement receipt for this arm. |
| revision pin | the finding carries no resolved 40-character `model_revision`. |
| quantisation | the proposal replaces the vendor NVFP4+MXFP8 target on an `nvfp4` SGLang recipe with a different quantisation format. |
| license | Apache-2.0 with the Thinking Machines Acceptable Use Policy cited on the source — recorded, not a blocker. |

`recipes/inkling/inkling-2-mini-nvfp4-dflash2-sglang.yaml` is unchanged. An archival
tombstone at `attic/inkling/zz-declined-inkling-2-mini-exl3-3.03bpw-abliterated.yaml` records
the declined repo so the update census skips it; it is not a runnable arm and must not be
booted.

## Caveats

**Thinking tokens can consume a short `max_tokens` entirely.** Every Mini arm defaults thinking on. A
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
it is context, not a claim of superiority. RightNow's 729.6 t/s is likewise their measurement on
their GPU with their client, not a house number.

**Context is capped, not exercised.** Every Mini arm configures 131,072 of the 1M trained window.
Nothing has been measured near that boundary on any route, and the SGLang KV grant is the only
evidence that a longer window would fit.

## Not yet measured

- **Uncontended llama.cpp rates** — the SGLang arm has a flushed C1–C16 ladder; on llama.cpp only
  the PI-adapted arm has one (C1–C10, 2026-12-02) and the Q4_K_M arm still has no C1 cell outside a
  pool write.
- **Long context** — 131,072 is configured, not tested; no needle/haystack, no long-prefill probe.
- **Tool-call battery** — parsers are wired on every route (`inkling` / `inkling2` on SGLang and
  vLLM, `--jinja` on llama.cpp); the PI-adapted llama.cpp arm scored 30/30 on tool-eval-bench's
  standard 15-scenario suite (2026-12-02) and every other arm and route is still unrun — no BFCL and
  no house battery anywhere.
- **Quality** — no house battery, gsm8k or arc pass; the PI adapter's Terminal-Bench delta and the
  RightNow deep-mode score are the authors' numbers.
- **Vision** — the projector exists (0.639 GB `mmproj-F16.gguf`) but no arm wires it; no image
  request has been served, and the SGLang `--enable-multimodal` flag alone is not evidence.
- **Concurrency** — llama.cpp's ladder exists on the PI-adapted arm only (`parallel: 10`, C1–C10);
  the SGLang admission cap is configured, not measured, and the RightNow arm has no ladder at all.
- **The DFlash2 A/B** — the prepared (RightNow) route against the plain drafter on both engines. The
  plain-drafter SGLang leg now has its C1–C10 cells (2026-12-12, below); the prepared RightNow route
  and the vLLM sibling remain open, so the comparison is still incomplete.

[thinkingmachines/Inkling-2-Mini]: https://huggingface.co/thinkingmachines/Inkling-2-Mini
[thinkingmachines/Inkling-2-Small]: https://huggingface.co/thinkingmachines/Inkling-2-Small
[unsloth/Inkling-2-Mini-GGUF]: https://huggingface.co/unsloth/Inkling-2-Mini-GGUF
[harness-hub/Inkling-2-Mini-pi-adapted]: https://huggingface.co/harness-hub/Inkling-2-Mini-pi-adapted
[RightNowAI/RightNow-Mini]: https://huggingface.co/RightNowAI/RightNow-Mini

**DFlash2 SGLang measured 2026-12-12 on `.35`** — ABBA pin A/B of `lmsysorg/sglang:inkling-2-mini` `sha256:bc811ac7` (old) against `sha256:efac853b` (shipped), two legs per side, 2048-token prompt / 128-token decode, ten samples per rung: C1 52.6, C2 79.4, C5 136.1, C10 190.7 t/s, i.e. −2.5% to +5.2% against the old digest (C2 marginally over the 5% pair tolerance in the candidate's favor; decode-only, no regression). Quality 12/12 with a 1.0 score on contract, BFCL, hard, house and needle, OOM clean, TTR 223 s. This is the measured plain-drafter SGLang leg of the lane's DFlash2 A/B; the vLLM sibling of the pair is still authored.

**Q4_K_M llama.cpp measured 2026-12-13** — ABBA pin A/B of the `upstream-b80ec40` image, `sha256:54a20333` (old, receipt `rcpt-a426bfedfe6f`) against `sha256:e0eb69dc` (shipped, receipt `rcpt-270594b1be08`), two legs per side, 2048-token prompt / 128-token decode, ten samples per rung: C1 39.8, C2 55.1, C5 65.0, C10 43.0 t/s, within the 5% pair tolerance of the old digest at every rung (decode-only, no regression). Quality 12/12 with a 1.0 score on contract, BFCL, hard, house and needle; OOM clean; TTR 49 s. The arm is now boot-verified + measured 2026-12-13, and this ladder supersedes the contended 2026-11-29 C1 floor.
